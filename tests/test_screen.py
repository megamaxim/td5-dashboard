"""Main loop, touch, framebuffer output and what happens when the link drops."""
import os
import struct
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
os.environ.setdefault("SDL_VIDEODRIVER", "dummy")

import pygame                                       # noqa: E402

import csv_logger                                   # noqa: E402
import fb_output                                    # noqa: E402
import td5_dashboard as D                           # noqa: E402

os.environ["SDL_VIDEODRIVER"] = "dummy"
LIVE, LOST = D.ConnectionState.CONNECTED, D.ConnectionState.DISCONNECTED


def dashboard():
    d = D.Dashboard(preview=True)
    d.in_splash = False
    return d


class LinkLost(unittest.TestCase):
    def test_old_readings_go(self):
        d = dashboard()
        d._on_state(LIVE)
        d._on_data({"rpm": 2200, "speed": 50})
        self.assertEqual(d._data["rpm"], 2200)
        d._on_state(LOST)
        self.assertEqual(d._data, {})
        d._draw(dict(d._data), d._state)

    def test_recording_pauses(self):
        d, old = dashboard(), csv_logger.LOG_INTERVAL
        csv_logger.LOG_INTERVAL = 0.05
        d.logger = csv_logger.CSVLogger(["rpm"])
        try:
            with tempfile.TemporaryDirectory() as folder:
                self.assertTrue(d.logger.start(folder, "x"))
                d._on_state(LIVE)
                d._on_data({"rpm": 2200})
                time.sleep(0.3)
                d._on_state(LOST)
                time.sleep(0.1)
                rows = d.logger.rows
                self.assertGreater(rows, 0)
                time.sleep(0.3)
                self.assertEqual(d.logger.rows, rows)
                d._on_data({"rpm": 900})
                time.sleep(0.3)
                self.assertGreater(d.logger.rows, rows)
                d.logger.shutdown()
        finally:
            csv_logger.LOG_INTERVAL = old


class Touch(unittest.TestCase):
    def tap(self, *events):
        d, seen = dashboard(), []
        d._on_touch = seen.append
        pygame.event.clear()
        for kind, fields in events:
            pygame.event.post(pygame.event.Event(kind, fields))
        d._handle_events()
        return seen

    def test_finger_counts_once(self):
        at = (512, 300)
        self.assertEqual(self.tap(
            (pygame.FINGERDOWN, {"x": 0.5, "y": 0.5}),
            (pygame.MOUSEBUTTONDOWN, {"pos": at, "button": 1, "touch": True})), [at])

    def test_our_own_reader_and_a_mouse(self):
        for extra in ({}, {"touch": False}):
            self.assertEqual(self.tap((pygame.MOUSEBUTTONDOWN, dict(
                pos=(5, 6), button=1, **extra))), [(5, 6)])

    def test_wheel_is_no_tap(self):
        self.assertEqual(self.tap(
            (pygame.MOUSEBUTTONDOWN, {"pos": (5, 6), "button": 4})), [])


class Redraw(unittest.TestCase):
    def test_glide_does_not_depend_on_frame_rate(self):
        clock, real = [100.0], D.time.monotonic
        D.time.monotonic = lambda: clock[0]
        try:
            ends = []
            for rate in (30, 60):
                d = dashboard()
                d.smooth_rpm, d._followed = 1000.0, clock[0]
                for _ in range(rate // 10):
                    clock[0] += 1.0 / rate
                    d._follow(2000)
                ends.append(d.smooth_rpm)
            self.assertAlmostEqual(*ends, delta=1)
            for _ in range(60):
                clock[0] += 1.0 / 60
                d._follow(2000)
            self.assertEqual(d.smooth_rpm, 2000.0)
        finally:
            D.time.monotonic = real

    def test_only_when_needed(self):
        d = dashboard()
        d.smooth_rpm = 2000.0
        d._draw({"rpm": 2000}, LIVE)
        d._drawn = time.monotonic()
        self.assertFalse(d._stale())
        d.smooth_rpm = 2010.0                       # same segments lit
        self.assertFalse(d._stale())
        d.smooth_rpm = 2600.0
        self.assertTrue(d._stale())
        d.page = D.Page.RAW                         # no band on this page
        self.assertFalse(d._stale())
        d._drawn -= 1
        self.assertTrue(d._stale())

    def test_flash(self):
        d = dashboard()
        d.smooth_rpm = float(D.RPM_MAX)
        clock, real = [0.0], D.time.monotonic
        D.time.monotonic = lambda: clock[0]
        try:
            seen = []
            for i in range(60):
                clock[0] = 50 + i / 60.0
                seen.append(d._lit())
        finally:
            D.time.monotonic = real
        self.assertEqual(set(seen), {(0, 0), (9, D.N_SEG)})
        changes = sum(a != b for a, b in zip(seen, seen[1:]))
        self.assertIn(changes, (9, 10))             # 5 flashes a second

    def test_map_picture_follows_the_map(self):
        d = dashboard()
        d.page = D.Page.MAPS
        d._draw({}, LIVE)
        first = d.grid[2]
        d._draw({}, LIVE)
        self.assertIs(d.grid[2], first)
        d.show_lambda = True
        d._draw({}, LIVE)
        self.assertIsNot(d.grid[2], first)
        d.show_lambda, d.maps = False, D.demo_maps()    # another template
        d._draw({}, LIVE)
        self.assertIs(d.grid[0], d.maps["smoke"])


class Formula(unittest.TestCase):
    def test_nonsense_while_typing(self):
        d = dashboard()
        d._edit_formula("rpm")
        for text in ("()", "(0-raw)^0.5", "((raw^8)^8)*10^8", "raw/0", "(", "",
                     "raw / 10"):
            d.edit_text = text
            d._draw({"rpm": 2200, "rpm_raw": 2200}, LIVE)
        self.assertEqual(d._preview_formula(2200), (220.0, ""))


class SlowStick(unittest.TestCase):
    def test_stop_does_not_hold_the_screen(self):
        d, gate, stopped = dashboard(), threading.Event(), []

        class Slow(D._NullLogger):
            recording = True

            def stop(self):
                gate.wait(5)
                stopped.append(1)

        d.logger = Slow()
        began = time.monotonic()
        d._record_button()
        d._record_button()                          # an impatient second tap
        self.assertLess(time.monotonic() - began, 0.5)
        self.assertTrue(d.saving)
        d._draw({}, LIVE)
        gate.set()
        for _ in range(100):
            if not d.saving:
                break
            time.sleep(0.02)
        self.assertFalse(d.saving)
        self.assertEqual(stopped, [1])


class Framebuffer(unittest.TestCase):
    """fb_output on an ordinary file standing in for /dev/fb0."""

    def screen(self, bpp, stride, fields, vsync=True):
        self.waits = 0

        def ioctl(fd, request, arg):
            if request == fb_output.FBIOGET_FSCREENINFO:
                arg.line_length = stride
            elif request == fb_output.FBIOGET_VSCREENINFO:
                arg.xres_virtual, arg.yres = 1024, 600
                arg.bits_per_pixel = bpp
                for name, (offset, length) in zip(("red", "green", "blue"), fields):
                    getattr(arg, name).offset = offset
                    getattr(arg, name).length = length
            else:
                self.waits += 1
                if not vsync:
                    raise OSError(25, "Inappropriate ioctl")
            return 0

        real = fb_output.fcntl.ioctl
        self.addCleanup(setattr, fb_output.fcntl, "ioctl", real)
        fb_output.fcntl.ioctl = ioctl
        fh = tempfile.NamedTemporaryFile()
        self.addCleanup(fh.close)
        fh.write(b"\x00" * stride * 600)
        fh.flush()
        self.file = fh.name
        return fb_output.FramebufferScreen(1024, 600, fh.name)

    def pixel(self, x, y, stride, size):
        with open(self.file, "rb") as fh:
            fh.seek(y * stride + x * size)
            return fh.read(size)

    XRGB = ((16, 8), (8, 8), (0, 8))
    RGB565 = ((11, 5), (5, 6), (0, 5))

    def check(self, fb, stride, size, red):
        fb.surface.fill((0, 0, 0))
        fb.surface.fill((255, 0, 0), (1000, 590, 24, 10))
        fb.flip()
        fb._map.flush()
        used = min(size, 3)                         # the fourth byte is unused
        self.assertEqual(self.pixel(1023, 599, stride, size)[:used], red)
        self.assertEqual(self.pixel(999, 599, stride, size)[:used], b"\x00" * used)
        # nothing may keep the surface locked for the next frame
        fb.surface.blit(pygame.Surface((5, 5)), (0, 0))

    def test_layouts(self):
        red32, red16 = b"\x00\x00\xff", struct.pack("<H", 0xF800)
        for bpp, stride, fields, red in (
                (32, 4096, self.XRGB, red32), (32, 4224, self.XRGB, red32),
                (16, 2048, self.RGB565, red16), (16, 2112, self.RGB565, red16)):
            with self.subTest(bpp=bpp, stride=stride):
                fb = self.screen(bpp, stride, fields)
                self.check(fb, stride, bpp // 8, red)
                self.assertEqual(self.waits, 1)

    def test_colours_when_converted(self):
        fb = self.screen(32, 4096, self.XRGB)
        fb.surface, fb._direct = pygame.Surface((1024, 600), 0, 32), False
        self.check(fb, 4096, 4, b"\x00\x00\xff")

    def test_driver_without_vsync(self):
        fb = self.screen(32, 4096, self.XRGB, vsync=False)
        fb.flip()
        fb.flip()
        self.assertEqual(self.waits, 1)     # asked once, then left alone


if __name__ == "__main__":
    unittest.main()
