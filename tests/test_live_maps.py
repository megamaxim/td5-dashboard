"""
Fuelling and map checks that need no car, cable or screen.

    python3 -m unittest discover tests

The 0x1D frames are real replies from a TD5 ECU, taken from the sample
log in hairyone/TD5Tester (Apache-2.0). The table is invented.
"""
import csv
import os
import struct
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import td5_comms
from csv_logger import CSVLogger
from engine_maps import (ADDRESSES, EngineMap, MapError, MatchCheck,
                         demo_maps, find_template, list_templates, load_active,
                         load_template, safe_name, same_maps, save_template)
from sensor_config import DEFAULT_PATH, group_by_pid, load_sensors, save_formula

DRIVING = "14 61 1D 0B 5E 29 EB 24 2F 0B 5E 06 2A 12 C0 12 78 00 00 00 18 6F"
OVERRUN = "14 61 1D FE 0C 1E D3 1A 67 00 00 00 00 0B ED 0C E6 00 00 00 0F 07"
IDLING = "14 61 1D FE 0C 17 FE 16 EB 01 30 04 CE 08 75 0B 6A 01 30 00 0F E7"
ADDR = 0x13CCD6


def frame(text):
    return bytearray(int(b, 16) for b in text.split())


def sensors_with(user_text):
    with tempfile.NamedTemporaryFile("w", suffix=".cfg", delete=False) as fh:
        fh.write(user_text)
    try:
        return load_sensors(fh.name, DEFAULT_PATH)
    finally:
        os.unlink(fh.name)


def decode(text, rpm=2201, user=""):
    resp = frame(text)
    out = {"rpm": rpm}
    for sd in group_by_pid(sensors_with(user))[0x1D]:
        out[sd.name], out[sd.name + "_raw"] = sd.apply(resp)
    td5_comms.TD5Comms._derive(out)
    return out


def to_bytes(t):
    words = [len(t.x), len(t.z)] + t.x + (t.y or []) + sum(t.z, [])
    return struct.pack(">%dH" % len(words), *[w & 0xFFFF for w in words])


class Fuelling(unittest.TestCase):
    def test_driving(self):
        d = decode(DRIVING)
        self.assertAlmostEqual(d["inj_qty"], 29.10)
        self.assertAlmostEqual(d["smoke_limit"], 48.00)
        self.assertAlmostEqual(d["torque_limit"], 47.28)
        self.assertAlmostEqual(d["air_mass_maf"], 1073.1)
        self.assertAlmostEqual(d["air_mass_map"], 926.3)
        self.assertEqual(d["limiter"], "DRIVER")
        self.assertAlmostEqual(d["lambda"], 2.54)
        self.assertAlmostEqual(d["ve"], 115.8)      # MAF air / MAP air

    def test_overrun_and_idle(self):
        d = decode(OVERRUN)
        self.assertAlmostEqual(d["driver_demand"], -5.00)
        self.assertEqual(d["limiter"], "CUT")
        self.assertIsNone(d["lambda"])
        self.assertEqual(decode(IDLING, 825)["limiter"], "IDLE")

    def test_old_wrong_iq_bytes_are_corrected(self):
        old = "[inj_qty]\npid=0x1D\nbytes=%s\nformula=raw / 100.0\n"
        self.assertAlmostEqual(decode(DRIVING, user=old % "7,9")["inj_qty"], 29.10)
        s = sensors_with(old % "13,15")["inj_qty"]
        self.assertEqual((s.b0, s.b1), (13, 15))


class Pedal(unittest.TestCase):
    OLD = "[pedal]\npid=0x1B\nbytes=7,9\nformula=%s\n"

    def test_tracks_are_volts(self):
        # 0.90 V, 4.10 V, 4.00 V on a 5 V supply
        resp = frame("0A 61 1B 03 84 10 04 0F A0 13 88 00")
        got = {sd.name: sd.apply(resp)[0]
               for sd in group_by_pid(sensors_with(""))[0x1B]}
        self.assertEqual(got, {"pedal_1": 0.9, "pedal_2": 4.1,
                               "pedal_3": 4.0, "pedal_supply": 5.0})

    def test_old_percent_reading_is_dropped(self):
        self.assertNotIn("pedal", sensors_with(self.OLD % "raw / 100.0"))
        self.assertIn("pedal", sensors_with(self.OLD % "raw / 50.0"))


class Maps(unittest.TestCase):
    def setUp(self):
        self.t = EngineMap([5000, 6000, 7000], [1000, 2000],
                           [[2000, 3000, 4000], [-500, 3200, 4600]])
        self.curve = EngineMap([600, 1000, 2000], None, [[4000, 2500, 4300]])

    def test_corner_blend_and_ends(self):
        t = self.t
        self.assertEqual(t.lookup(6000, 1000), 3000)
        self.assertEqual(t.weights(6000, 1000), {(0, 1): 1.0})
        self.assertAlmostEqual(t.lookup(6500, 1500), 3700)
        self.assertAlmostEqual(sum(t.weights(5300, 1200).values()), 1.0)
        self.assertEqual(t.lookup(12000, 9000), 4600)
        self.assertEqual(t.lookup(100, 9000), -500)

    def test_single_row(self):
        self.assertAlmostEqual(self.curve.lookup(1500), 3400)
        self.assertEqual(self.curve.lookup(5000), 4300)
        self.assertEqual(self.curve.weights(1000), {(0, 1): 1.0})

    def test_position_from_fuel(self):
        t = EngineMap([0, 10, 5000, 9000], [1000, 2000],
                      [[-500, 0, 2000, 2000], [-500, 0, 1000, 4000]])
        for x in (3, 700, 4999):
            for rpm in (1000, 1300, 2000):
                lo, hi = t.locate(t.lookup(x, rpm), rpm)
                self.assertLessEqual(hi - lo, 1e-6)
                self.assertAlmostEqual(lo, x, delta=6)
        self.assertEqual(t.locate(2000, 900), (5000, 9000))     # flat
        self.assertEqual(t.locate(9999, 2000), (9000, 9000))    # out of reach
        self.assertEqual(t.locate(-900, 2000), (0, 0))

    def test_bytes_round_trip(self):
        for m in (self.t, self.curve):
            got = EngineMap.from_bytes(to_bytes(m))
            self.assertEqual((got.x, got.y, got.z), (m.x, m.y, m.z))

    def test_hex_listing(self):
        lines = ["$%06X\t$%02X" % (ADDR + i, b)
                 for i, b in enumerate(to_bytes(self.t))]
        self.assertEqual(EngineMap.from_listing("\n".join(lines)).z, self.t.z)
        for broken in (lines[:10] + lines[11:], lines[:-2], lines[2:], []):
            with self.assertRaises(MapError):
                EngineMap.from_listing("\n".join(broken))

    def test_templates(self):
        maps = demo_maps()
        with tempfile.TemporaryDirectory() as top:
            d = os.path.join(top, "t")
            self.assertEqual((list_templates(d), load_active(d)), ([], (None, None)))
            self.assertEqual(save_template("stock", maps, d), "stock")
            other = dict(maps, torque=self.curve)
            # a second one with the same name must not replace the first
            self.assertEqual(save_template("stock", other, d), "stock_2")
            self.assertEqual(sorted(n for n, _ in list_templates(d)), ["stock", "stock_2"])
            self.assertEqual(load_active(d)[0], "stock_2")
            self.assertEqual(find_template(maps, d), "stock")
            self.assertIsNone(find_template(dict(maps, smoke=self.t), d))
            with self.assertRaises(MapError):
                save_template("part", {"smoke": self.t}, d)
            with open(os.path.join(d, "stock.json"), "w") as fh:
                fh.write("{broken")
            self.assertIsNone(load_template("stock", d))
            self.assertEqual([n for n, _ in list_templates(d)], ["stock_2"])

    def test_names_stay_inside_the_folder(self):
        self.assertEqual(safe_name("../../etc/passwd"), "etcpasswd")
        self.assertTrue(safe_name(" .. ").startswith("ecu_"))

    def test_match_check(self):
        c = MatchCheck(("map", "maf"))
        self.assertIsNone(c.matches)
        for _ in range(60):
            c.update({"map": 3000, "maf": 2000}, 2010)
        self.assertEqual((c.best, c.matches), ("maf", True))
        c.reset()
        for _ in range(60):
            c.update({"map": 3000, "maf": 2000}, 900)
        self.assertFalse(c.matches)


class FakeCable:
    """Echoes each request, then replies as the ECU does."""
    def __init__(self, maps=None, rpm=0x0899, refuse=False, drop=0,
                 longform=False):
        self.asked, self.buf = [], bytearray()
        self.memory = {}
        self.rpm, self.refuse, self.drop = rpm, refuse, drop
        self.longform = longform
        for kind, m in (maps or {}).items():
            for i, b in enumerate(to_bytes(m)):
                self.memory[ADDRESSES[kind] + i] = b

    def write_data(self, req):
        self.asked.append((req[1], req[2]))
        if req[1] == 0x23:
            at = int.from_bytes(req[2:5], "big")
            body = [0x03, 0x7F, 0x23, 0x12] if self.refuse else \
                [req[5] + 1, 0x63] + [self.memory.get(at + i, 0xFF)
                                      for i in range(req[5])]
            if self.longform and not self.refuse:
                body = [0x00] + body
        elif req[2] == 0x09:
            body = [0x04, 0x61, 0x09, self.rpm >> 8, self.rpm & 0xFF]
        elif req[2] == 0x1D:
            body = list(frame(DRIVING)[:-1])
        else:
            n = td5_comms.PID_LEN[req[2]]
            body = ([n - 2, 0x61, req[2]] + [0x08, 0x99] * 20)[:n - 1]
        reply = bytearray(body) + bytearray([sum(body) % 256])
        if req[1] == 0x23 and self.drop:
            self.drop -= 1
            reply = reply[:4]
        self.buf = bytearray(req) + reply

    def purge_rx_buffer(self):
        self.buf = bytearray()

    def read_data(self, n):
        out, self.buf = self.buf[:n], self.buf[n:]
        return out


class Polling(unittest.TestCase):
    def setUp(self):
        self.c = td5_comms.TD5Comms(lambda d: None, lambda s: None)
        self.c.pid_groups = group_by_pid(sensors_with(""))
        self.c._uart = FakeCable()

    def cycles(self, n):
        self.c._uart.asked = []
        rows = [self.c._poll_once() for _ in range(n)]
        return rows, [p for _, p in self.c._uart.asked]

    def warm(self):
        """The first round asks for everything once."""
        _, asked = self.cycles(len(self.c.pid_groups))
        self.assertEqual(sorted(asked), sorted(self.c.pid_groups))

    def gaps(self, asked, pid):
        at = [i for i, p in enumerate(asked) if p == pid]
        return max(b - a for a, b in zip(at, at[1:]))

    def test_every_reply_is_passed_on(self):
        self.warm()
        rows, asked = self.cycles(12)
        self.assertEqual([r["pid"] for r in rows], asked)
        self.assertTrue(all(r["inj_qty"] is not None for r in rows))

    def test_nothing_waits_behind_a_burst(self):
        for focus in (None, "smoke", "driver", "torque"):
            self.c.focus = focus
            self.c._reset()
            self.warm()
            _, asked = self.cycles(120)
            self.assertEqual(set(asked), set(self.c.pid_groups))
            order = td5_comms.MAP_ORDER if focus else td5_comms.ORDER
            self.assertLessEqual(self.gaps(asked, 0x09), 3)
            self.assertLessEqual(self.gaps(asked, 0x1D), len(order))

    def test_a_silent_pid_is_blanked_and_the_rest_carry_on(self):
        self.warm()
        normal = self.c._uart.write_data
        self.c._uart.write_data = \
            lambda req: None if req[2] == 0x1C else normal(req)
        rows, _ = self.cycles(40)
        self.assertIsNone(rows[-1]["maf"] if rows[-1] else rows[-2]["maf"])
        last = [r for r in rows if r][-1]
        self.assertIsNone(last["boost_bar"])
        self.assertIsNotNone(last["inj_qty"])
        self.assertEqual(sum(1 for r in rows if not r), td5_comms.MISSES)
        self.c._uart.write_data = normal
        self.c._failed_at[0x1C] -= 60               # comes back by itself
        rows, _ = self.cycles(8)
        self.assertIsNotNone(rows[-1]["maf"])

    def test_pause_shortens_and_backs_off(self):
        c = self.c
        c._answers.add(0x09)
        for _ in range(400):
            c._pace(0x09, True)
        self.assertEqual(c._gap, td5_comms.PID_GAP_MIN)
        for _ in range(6):
            c._missed[0x09] = 0
            c._pace(0x09, False)
            self.assertEqual(c._gap, td5_comms.PID_GAP)
            for _ in range(400):
                c._pace(0x09, True)
        self.assertEqual(c._gap, td5_comms.PID_GAP)
        c._reset()                                   # learnt for the session
        self.assertEqual(c._gap_floor, td5_comms.PID_GAP)

    def test_silence_is_noticed(self):
        self.cycles(3)
        self.c._uart.write_data = lambda req: None
        rows, _ = self.cycles(2)
        self.assertEqual(rows, [{}, {}])

    def test_only_live_data_requests_are_sent(self):
        self.c.focus = "driver"
        self.cycles(20)
        self.assertEqual({service for service, _ in self.c._uart.asked}, {0x21})


class StickyCable(FakeCable):
    """Like the real one: unread bytes stay, and replies can be the wrong size."""
    def __init__(self, extra=None, **kw):
        super().__init__(**kw)
        self.extra = extra or {}

    def write_data(self, req):
        left = self.buf
        super().write_data(req)
        more = self.extra.get(req[2], 0)
        if more:
            body = self.buf[len(req):-1]
            body = body + bytearray(more) if more > 0 else body[:more]
            body[0] += more
            self.buf = self.buf[:len(req)] + body + bytearray([sum(body) % 256])
        self.buf = left + self.buf


class OddReplies(unittest.TestCase):
    def poll(self, cable, n=40):
        c = td5_comms.TD5Comms(lambda d: None, lambda s: None)
        c.pid_groups = group_by_pid(sensors_with(""))
        c._uart = cable
        rows = []
        for _ in range(n):
            rows.append(c._poll_once())
        return c, rows[len(c.pid_groups):]

    def test_a_longer_or_shorter_reply_does_not_break_the_rest(self):
        for extra in ({0x1B: 2}, {0x1B: -2}, {0x10: 4, 0x23: 2}):
            c, rows = self.poll(StickyCable(extra))
            self.assertTrue(all(r and abs(r["inj_qty"] - 29.10) < 0.01 and
                                r["rpm"] == 0x0899 for r in rows), extra)

    def test_leftover_bytes_are_dropped(self):
        cable = StickyCable()
        cable.buf = bytearray(b"\x0c\x80\x55")
        _, rows = self.poll(cable, 20)
        self.assertTrue(all(r["rpm"] == 0x0899 for r in rows))

    def test_fault_says_what_happened(self):
        c, _ = self.poll(FakeCable(), 1)
        self.assertEqual(c.fault, "")
        c._uart.refuse = True
        c._get(td5_comms.memory_request(0x13CCD6, 4))
        self.assertIn("refused: 03 7F 23 12", c.fault)


class ReadingMaps(unittest.TestCase):
    def read(self, cable):
        c = td5_comms.TD5Comms(lambda d: None, lambda s: None)
        c._uart, got = cable, []
        c.maps_cb = lambda maps, message, busy: got.append((maps, message, busy))
        c.request_maps()
        c._serve_maps()
        self.assertFalse(got[-1][2])                  # always says it has finished
        self.assertFalse(c._maps_due)
        return got[-1][:2]

    def test_request_matches_the_captured_one(self):
        self.assertEqual(bytes(td5_comms.memory_request(0x111D00, 0x40).request),
                         bytes.fromhex("0523111d004096"))

    def test_reads_all_three(self):
        cable = FakeCable(demo_maps(), rpm=0)
        maps, message = self.read(cable)
        self.assertTrue(same_maps(maps, demo_maps()), message)
        self.assertEqual({s for s, _ in cable.asked}, {0x23})

    def test_never_read_without_being_asked(self):
        cable = FakeCable(demo_maps())
        c = td5_comms.TD5Comms(lambda d: c.stop(), lambda s: None)
        c._uart = cable
        c._poll_loop()
        self.assertNotIn(0x23, {s for s, _ in cable.asked})

    def test_long_length_form(self):
        maps, message = self.read(FakeCable(demo_maps(), longform=True))
        self.assertTrue(maps and same_maps(maps, demo_maps()), message)

    def test_garbled_replies_are_read_again(self):
        self.assertIsNotNone(self.read(FakeCable(demo_maps(), drop=2))[0])

    def test_failures_hand_over_nothing(self):
        maps, message = self.read(FakeCable(demo_maps(), refuse=True))
        self.assertIsNone(maps)
        self.assertIn("refused", message)
        part = demo_maps()
        del part["torque"]
        maps, message = self.read(FakeCable(part))
        self.assertIsNone(maps)
        self.assertIn("torque", message)
        self.assertIsNone(self.read(FakeCable(demo_maps(), drop=99))[0])


class Stopwatch(unittest.TestCase):
    def test_time_counts_from_zero_with_no_date(self):
        log = CSVLogger(["rpm"], ["limiter"])
        with tempfile.TemporaryDirectory() as folder:
            for name in ("one", "two"):         # the second must restart at zero
                log.update({"rpm": 900, "limiter": "IDLE"})
                self.assertTrue(log.start(folder, name))
                time.sleep(1.3)
                log.stop()
                with open(os.path.join(folder, name + ".csv")) as fh:
                    rows = list(csv.reader(fh))
                self.assertEqual(rows[0], ["time_s", "rpm", "rpm_raw", "limiter"])
                times = [float(r[0]) for r in rows[1:]]
                self.assertEqual(len(times), 3)
                self.assertLess(times[0], 0.6)
                self.assertEqual(times, sorted(times))
                self.assertLess(times[-1], 1.4)
            for _ in range(200):                # quick presses must not break it
                log.start(folder, "quick")
                log.stop()
            self.assertTrue(log.start(folder, "after"))
            time.sleep(0.7)
            self.assertGreater(log.rows, 0)
            log.shutdown()


class SensorEditor(unittest.TestCase):
    def test_sensor_only_in_the_template_can_be_edited(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "s.cfg")
            with open(path, "w") as fh:
                fh.write("# mine\n[rpm]\npid = 0x09\nbytes = 3,5\nformula = raw\n")
            self.assertEqual(save_formula("pedal_1", "raw / 50.0", path), (True, "saved"))
            self.assertEqual(save_formula("rpm", "raw * 2", path), (True, "saved"))
            self.assertFalse(save_formula("nothing", "raw", path)[0])
            s = load_sensors(path, DEFAULT_PATH)
            self.assertEqual((s["pedal_1"].formula_text, s["pedal_1"].b0, s["rpm"].formula_text),
                             ("raw / 50.0", 3, "raw * 2"))
            with open(path) as fh:
                self.assertIn("# mine", fh.read())


try:
    os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
    import pygame
except ImportError:
    pygame = None


@unittest.skipIf(pygame is None, "needs pygame")
class RecordButton(unittest.TestCase):
    """RECORD, pick a drive, START - whatever the keyboard was used for before."""

    def setUp(self):
        import td5_dashboard as D
        self.D, self.d = D, D.Dashboard(preview=True)
        self.d.in_splash = False
        self.d._state = D.ConnectionState.CONNECTED
        self.started = []
        self.d.logger.start = lambda *a: self.started.append(a) or True
        self.old = D.list_drives
        D.list_drives = lambda: [{"path": "/tmp", "label": "USB stick",
                                  "kind": "usb", "free_mb": 9000}]
        self.addCleanup(lambda: setattr(D, "list_drives", self.old))

    def tap(self, rect):
        self.d._on_touch(rect.center)
        self.d._draw({}, self.d._state)

    def record(self):
        d = self.d
        d._draw({}, d._state)
        self.tap(d.r_rec)
        self.tap(d.drive_rects[0])
        self.tap(d.kb_rects["__ok__"])
        self.assertEqual(len(self.started), 1)
        self.assertEqual(self.started[0][0], "/tmp")
        self.assertIs(d.modal, self.D.Modal.NONE)

    def test_first_use(self):
        self.record()

    def test_after_naming_a_template(self):
        self.d._open_keyboard("template", "Name for this template", "stage2")
        self.d._keyboard_key("__cancel__")
        self.d.modal = self.D.Modal.NONE
        self.record()

    def test_after_a_wifi_password(self):
        self.d._open_keyboard("wifi", "Password", "", mask=True)
        self.d.modal = self.D.Modal.NONE
        self.record()
        self.assertFalse(self.d.kb_mask)


@unittest.skipIf(pygame is None, "needs pygame")
class MapColours(unittest.TestCase):
    """Cells run green to red, lambda reversed; those in use get a white border."""

    def cells(self, lam):
        import td5_dashboard as D
        d = D.Dashboard(preview=True)
        d.in_splash, d.page, d.show_lambda = False, D.Page.MAPS, lam
        table = EngineMap([5000, 7000, 9000], [1000, 2000, 3000],
                          [[2800, 4000, 6600]] * 2 + [[2800, 4000, 0]], 0, "ecu")
        d.maps = dict(d.maps, smoke=table)
        data = {"rpm_raw": 1000, "air_mass_map_raw": 5000, "air_mass_maf_raw": 5000}
        d._draw(data, D.ConnectionState.CONNECTED)
        cw, ch = D.GRID_W / 3.0, D.GRID_H / 3.0
        return lambda r, c, inset=12: tuple(d.screen.get_at(
            (int(D.GRID_X + c * cw + inset), int(D.GRID_Y + r * ch + inset))))[:3]

    def test_fuel(self):
        at = self.cells(False)
        self.assertEqual(at(0, 0, 1), (255, 255, 255))      # in use: border only
        self.assertEqual(at(0, 0), at(1, 0))
        self.assertNotEqual(at(1, 0, 1), (255, 255, 255))
        self.assertGreater(at(1, 0)[1], at(1, 0)[0])        # low is green
        self.assertGreater(at(1, 2)[0], 2 * at(1, 2)[1])    # high is red

    def test_lambda(self):
        at = self.cells(True)       # 1.23, 1.21, 0.94; a cell with no fuel too
        self.assertEqual(at(0, 0, 1), (255, 255, 255))
        self.assertEqual(at(0, 0), at(1, 0))
        self.assertGreater(at(1, 2)[0], 2 * at(1, 2)[1])    # rich is red


if __name__ == "__main__":
    unittest.main()
