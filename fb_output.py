"""
fb_output.py — draw straight to the Linux framebuffer.

SDL's kmsdrm backend needs DRM mastership and a virtual terminal in
graphics mode. Under systemd on a headless Pi those are awkward to get,
and when SDL cannot get them it fails silently: correct driver, no
error, blank screen.

/dev/fb0 has none of those requirements. The kernel's DRM fbdev
emulation (vc4drmfb) gives us a plain memory-mapped buffer that always
scans out, so this module renders to an off-screen pygame Surface and
copies it there every frame.

Cost is one memcpy per frame. At 1024x600x32bpp that is 2.4 MB, about
70 MB/s at 30 fps, which a Pi 5 does not notice.

Used automatically when SDL cannot open a real display, or forced with
    TD5_VIDEO=fb
"""

import ctypes
import fcntl
import mmap
import os
import struct

import pygame

FBIOGET_VSCREENINFO = 0x4600
FBIOGET_FSCREENINFO = 0x4602


class _FixInfo(ctypes.Structure):
    _fields_ = [
        ("id", ctypes.c_char * 16),
        ("smem_start", ctypes.c_ulong),
        ("smem_len", ctypes.c_uint32),
        ("type", ctypes.c_uint32),
        ("type_aux", ctypes.c_uint32),
        ("visual", ctypes.c_uint32),
        ("xpanstep", ctypes.c_uint16),
        ("ypanstep", ctypes.c_uint16),
        ("ywrapstep", ctypes.c_uint16),
        ("line_length", ctypes.c_uint32),
        ("mmio_start", ctypes.c_ulong),
        ("mmio_len", ctypes.c_uint32),
        ("accel", ctypes.c_uint32),
        ("capabilities", ctypes.c_uint16),
        ("reserved", ctypes.c_uint16 * 2),
    ]


class _Bitfield(ctypes.Structure):
    _fields_ = [("offset", ctypes.c_uint32),
                ("length", ctypes.c_uint32),
                ("msb_right", ctypes.c_uint32)]


class _VarInfo(ctypes.Structure):
    _fields_ = [
        ("xres", ctypes.c_uint32), ("yres", ctypes.c_uint32),
        ("xres_virtual", ctypes.c_uint32), ("yres_virtual", ctypes.c_uint32),
        ("xoffset", ctypes.c_uint32), ("yoffset", ctypes.c_uint32),
        ("bits_per_pixel", ctypes.c_uint32), ("grayscale", ctypes.c_uint32),
        ("red", _Bitfield), ("green", _Bitfield), ("blue", _Bitfield),
        ("transp", _Bitfield),
        ("nonstd", ctypes.c_uint32), ("activate", ctypes.c_uint32),
        ("height", ctypes.c_uint32), ("width", ctypes.c_uint32),
        ("accel_flags", ctypes.c_uint32),
        ("pixclock", ctypes.c_uint32),
        ("left_margin", ctypes.c_uint32), ("right_margin", ctypes.c_uint32),
        ("upper_margin", ctypes.c_uint32), ("lower_margin", ctypes.c_uint32),
        ("hsync_len", ctypes.c_uint32), ("vsync_len", ctypes.c_uint32),
        ("sync", ctypes.c_uint32), ("vmode", ctypes.c_uint32),
        ("rotate", ctypes.c_uint32), ("colorspace", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32 * 4),
    ]


class FramebufferScreen:
    """
    Quacks like the Surface returned by pygame.display.set_mode().

    Draw on it exactly as normal, then call flip() instead of
    pygame.display.flip().
    """

    def __init__(self, width, height, device="/dev/fb0"):
        self.device = device
        self._fd = os.open(device, os.O_RDWR)

        fix = _FixInfo()
        var = _VarInfo()
        fcntl.ioctl(self._fd, FBIOGET_FSCREENINFO, fix)
        fcntl.ioctl(self._fd, FBIOGET_VSCREENINFO, var)

        self.fb_w = var.xres_virtual
        self.fb_h = var.yres
        self.bpp = var.bits_per_pixel
        self.stride = fix.line_length
        self.red_off = var.red.offset
        self.blue_off = var.blue.offset

        if self.bpp != 32:
            raise RuntimeError(
                "framebuffer is %d bpp; only 32 bpp is supported" % self.bpp)

        self._map = mmap.mmap(self._fd, self.stride * self.fb_h,
                              mmap.MAP_SHARED,
                              mmap.PROT_READ | mmap.PROT_WRITE)

        # The visible area we actually draw
        self.width = min(width, self.fb_w)
        self.height = min(height, self.fb_h)

        # Byte order of a 32-bit pixel in memory. On the Pi's vc4drmfb this
        # is XRGB8888 little-endian, i.e. B,G,R,X on disk.
        self._swap_rb = (self.red_off < self.blue_off)

        self.surface = pygame.Surface((self.width, self.height), 0, 32)

        print("[fb] %s  %dx%d  %dbpp  stride=%d  %s"
              % (device, self.fb_w, self.fb_h, self.bpp, self.stride,
                 "BGRX" if self._swap_rb else "RGBX"))

    # -- make it usable anywhere a Surface is expected --------------------
    def __getattr__(self, name):
        return getattr(self.surface, name)

    def get_size(self):
        return (self.width, self.height)

    # -- output -----------------------------------------------------------
    def flip(self):
        fmt = "BGRX" if self._swap_rb else "RGBX"
        try:
            raw = pygame.image.tostring(self.surface, fmt)
        except ValueError:
            # Older pygame may not know BGRX; fall back and swap by hand
            raw = pygame.image.tostring(self.surface, "RGBX")
            if self._swap_rb:
                buf = bytearray(raw)
                buf[0::4], buf[2::4] = buf[2::4], buf[0::4]
                raw = bytes(buf)

        row_bytes = self.width * 4
        if self.stride == row_bytes and self.height == self.fb_h:
            self._map.seek(0)
            self._map.write(raw)
        else:
            for y in range(self.height):
                start = y * self.stride
                self._map[start:start + row_bytes] = \
                    raw[y * row_bytes:(y + 1) * row_bytes]

    def clear(self):
        self._map.seek(0)
        self._map.write(b"\x00" * (self.stride * self.fb_h))

    def close(self):
        try:
            self.clear()
            self._map.close()
            os.close(self._fd)
        except Exception:
            pass


def available(device="/dev/fb0"):
    return os.path.exists(device) and os.access(device, os.W_OK)
