"""
touch_input.py — read a USB touchscreen straight from /dev/input.

When the dashboard draws to the framebuffer it runs SDL on the dummy
video driver, and the dummy driver delivers no input events whatsoever.
So we read the evdev device ourselves and post ordinary pygame mouse
events, which means the rest of the dashboard needs no changes.

No external packages: the kernel's input_event struct is read directly
and the axis ranges come from the EVIOCGABS ioctl.

Orientation can be corrected without touching code:
    TD5_TOUCH_DEVICE=/dev/input/event3   pick the device by hand
    TD5_TOUCH_SWAP_XY=1                  portrait/landscape mismatch
    TD5_TOUCH_INVERT_X=1                 mirrored horizontally
    TD5_TOUCH_INVERT_Y=1                 mirrored vertically
"""

import ctypes
import fcntl
import glob
import os
import re
import struct
import threading

import pygame

# struct input_event on 64-bit: two 64-bit timeval fields, then type,
# code and value.
_EVENT_FMT = "llHHi"
_EVENT_SIZE = struct.calcsize(_EVENT_FMT)

EV_SYN, EV_KEY, EV_ABS = 0x00, 0x01, 0x03
SYN_REPORT = 0
BTN_TOUCH = 0x14A
ABS_X, ABS_Y = 0x00, 0x01
ABS_MT_POSITION_X, ABS_MT_POSITION_Y = 0x35, 0x36


class _AbsInfo(ctypes.Structure):
    _fields_ = [("value", ctypes.c_int32),
                ("minimum", ctypes.c_int32),
                ("maximum", ctypes.c_int32),
                ("fuzz", ctypes.c_int32),
                ("flat", ctypes.c_int32),
                ("resolution", ctypes.c_int32)]


def _eviocgabs(axis):
    # _IOR('E', 0x40 + axis, struct input_absinfo)
    return (2 << 30) | (ctypes.sizeof(_AbsInfo) << 16) | (0x45 << 8) | (0x40 + axis)


def find_touch_device():
    """
    Return the event device of the first absolute-pointing device found,
    by parsing /proc/bus/input/devices.
    """
    forced = os.environ.get("TD5_TOUCH_DEVICE")
    if forced:
        return forced, "forced by TD5_TOUCH_DEVICE"

    try:
        with open("/proc/bus/input/devices") as fh:
            blocks = fh.read().split("\n\n")
    except OSError:
        return None, None

    fallback = None
    for block in blocks:
        name = ""
        handler = None
        abs_mask = 0
        for line in block.splitlines():
            if line.startswith("N: Name="):
                name = line.split("=", 1)[1].strip().strip('"')
            elif line.startswith("H: Handlers="):
                match = re.search(r"(event\d+)", line)
                if match:
                    handler = "/dev/input/" + match.group(1)
            elif line.startswith("B: ABS="):
                try:
                    abs_mask = int(line.split("=", 1)[1].strip().replace(" ", ""), 16)
                except ValueError:
                    abs_mask = 0
        if not handler or not abs_mask:
            continue
        # multitouch position reported?
        if abs_mask & (1 << ABS_MT_POSITION_X):
            return handler, name
        # plain absolute pointer, keep as a second choice
        if abs_mask & (1 << ABS_X) and fallback is None:
            fallback = (handler, name)
    return fallback if fallback else (None, None)


class TouchReader:
    """
    Reads the touchscreen in a background thread and posts pygame
    MOUSEBUTTONDOWN / MOUSEBUTTONUP events with screen coordinates.
    """

    def __init__(self, screen_w, screen_h):
        self.w = screen_w
        self.h = screen_h
        self.swap = os.environ.get("TD5_TOUCH_SWAP_XY", "") == "1"
        self.invert_x = os.environ.get("TD5_TOUCH_INVERT_X", "") == "1"
        self.invert_y = os.environ.get("TD5_TOUCH_INVERT_Y", "") == "1"

        self.path, name = find_touch_device()
        self._fd = None
        self._stop = threading.Event()

        if not self.path:
            print("[touch] no touchscreen found in /proc/bus/input/devices")
            return

        try:
            self._fd = os.open(self.path, os.O_RDONLY | os.O_NONBLOCK)
        except OSError as exc:
            print("[touch] cannot open %s: %s" % (self.path, exc))
            self._fd = None
            return

        self.x_min, self.x_max = self._range(ABS_MT_POSITION_X, ABS_X)
        self.y_min, self.y_max = self._range(ABS_MT_POSITION_Y, ABS_Y)

        print("[touch] %s (%s)  x:%d-%d  y:%d-%d%s"
              % (self.path, name, self.x_min, self.x_max,
                 self.y_min, self.y_max,
                 "  swapped" if self.swap else ""))

        self._x = None
        self._y = None
        self._down = False
        threading.Thread(target=self._run, daemon=True).start()

    @property
    def active(self):
        return self._fd is not None

    def _range(self, primary, secondary):
        for axis in (primary, secondary):
            info = _AbsInfo()
            try:
                fcntl.ioctl(self._fd, _eviocgabs(axis), info)
            except OSError:
                continue
            if info.maximum > info.minimum:
                return info.minimum, info.maximum
        return 0, 4095

    def _to_screen(self, raw_x, raw_y):
        fx = (raw_x - self.x_min) / float(max(1, self.x_max - self.x_min))
        fy = (raw_y - self.y_min) / float(max(1, self.y_max - self.y_min))
        if self.invert_x:
            fx = 1.0 - fx
        if self.invert_y:
            fy = 1.0 - fy
        if self.swap:
            fx, fy = fy, fx
        x = int(max(0.0, min(1.0, fx)) * (self.w - 1))
        y = int(max(0.0, min(1.0, fy)) * (self.h - 1))
        return x, y

    def _run(self):
        import select
        buf = b""
        try:
            while not self._stop.is_set():
                fd = self._fd
                if fd is None:
                    break
                try:
                    ready, _, _ = select.select([fd], [], [], 0.2)
                    if not ready:
                        continue
                    chunk = os.read(fd, _EVENT_SIZE * 32)
                except (OSError, ValueError):
                    # fd closed from under us during shutdown, or a
                    # transient read error - either way, re-check the flag
                    if self._stop.is_set():
                        break
                    continue
                if not chunk:
                    continue

                buf += chunk
                while len(buf) >= _EVENT_SIZE:
                    packet, buf = buf[:_EVENT_SIZE], buf[_EVENT_SIZE:]
                    _, _, etype, code, value = struct.unpack(_EVENT_FMT, packet)
                    self._handle(etype, code, value)
        finally:
            self._close_fd()

    def _handle(self, etype, code, value):
        if etype == EV_ABS:
            if code in (ABS_MT_POSITION_X, ABS_X):
                self._x = value
            elif code in (ABS_MT_POSITION_Y, ABS_Y):
                self._y = value
        elif etype == EV_KEY and code == BTN_TOUCH:
            self._down = bool(value)
            if not value:
                self._post(pygame.MOUSEBUTTONUP)
        elif etype == EV_SYN and code == SYN_REPORT:
            if self._down and self._x is not None and self._y is not None:
                self._post(pygame.MOUSEBUTTONDOWN)
                self._down = False      # one tap per press

    def _post(self, kind):
        if self._x is None or self._y is None:
            return
        pos = self._to_screen(self._x, self._y)
        try:
            pygame.event.post(pygame.event.Event(kind, {"pos": pos, "button": 1}))
        except Exception:
            pass

    def _close_fd(self):
        fd, self._fd = self._fd, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def stop(self):
        """Ask the reader to finish; it closes its own descriptor."""
        self._stop.set()
