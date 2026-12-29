"""
Dyno sums checked against an invented truck whose torque is known.

    python3 -m unittest discover tests
"""

import os
import random
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import dyno as DY                                                  # noqa: E402

# One request takes about this long on the K-line, so readings of one PID are
# several of these apart, as in the truck
TICK = 0.075
ORDER = [0x09, 0x1D, 0x0D, 0x09, 0x1D, 0x09, 0x0D, 0x1C, 0x0B]


def drive(rec, truck, seconds=120, seed=1, order=ORDER, stop=None):
    """Feed a Recorder what the ECU would say, one PID at a time."""
    rnd, t, i = random.Random(seed), 0.0, 0
    vals = {"torque_limit": 69.0, "smoke_limit": 88.0, "air_temp": 20.0,
            "atm_pressure": 1.0}
    while t < seconds:
        dt = TICK * rnd.uniform(0.85, 1.25)
        for _ in range(10):
            truck.step(dt / 10)
        t += dt
        pid = order[i % len(order)]
        i += 1
        if pid == 0x09:
            vals["rpm"] = int(truck.rpm)
        elif pid == 0x0D:
            vals["speed"] = int(round(truck.kmh))
        elif pid == 0x1D:
            vals.update(driver_demand=truck.pedal / 10000.0 * 70, inj_qty=60.0,
                        air_mass_map=1300.0)
            vals["lambda"] = 1.45
        rec.feed(dict(vals, pid=pid), t)
        if stop and stop():
            return


def worst(run, truck, low=1800, high=3800):
    return max(abs(p["nm"] / truck.nm(p["rpm"]) - 1) for p in run["points"]
               if low <= p["rpm"] <= high)


def settings(**kw):
    return dict(DY.DEFAULTS, weight_kg=2200, coast={"a": 0.17, "b": 0.00055}, **kw)


class Pull(unittest.TestCase):
    def run_one(self, truck=None, seed=1, **kw):
        truck, rec = truck or DY.DemoTruck(), DY.Recorder(settings(**kw))
        rec.arm()
        drive(rec, truck, seed=seed, stop=lambda: rec.result or rec.message)
        self.assertEqual(rec.message, "")
        return rec.result, truck

    def test_finds_the_torque_that_was_put_in(self):
        for seed in range(12):
            run, truck = self.run_one(seed=seed)
            self.assertLess(worst(run, truck), 0.05)
            self.assertAlmostEqual(run["kmh_per_1000"], 34.0, delta=0.3)
            self.assertAlmostEqual(run["peak_nm"], 290, delta=12)
            self.assertLess(abs(run["peak_nm_rpm"] - 2000), 350)

    def test_heavier_truck_same_engine(self):
        truck = DY.DemoTruck(weight=3000)
        rec = DY.Recorder(dict(settings(), weight_kg=3000))
        rec.arm()
        drive(rec, truck, stop=lambda: rec.result)
        self.assertLess(worst(rec.result, truck), 0.05)

    def test_without_a_coast_it_reads_low_and_says_so(self):
        rec = DY.Recorder(dict(settings(), coast=None))
        rec.arm()
        truck = DY.DemoTruck()
        drive(rec, truck, stop=lambda: rec.result)
        self.assertFalse(rec.result["losses"])
        self.assertLess(rec.result["peak_kw"], 70)

    def test_both_ways_cancels_a_slope(self):
        up, truck = self.run_one(DY.DemoTruck(slope=0.01))
        down, _ = self.run_one(DY.DemoTruck(slope=-0.01), seed=2)
        self.assertGreater(worst(up, truck), 0.08)
        self.assertLess(worst(DY.average(up, down), truck), 0.05)

    def test_drive_loss_scales_to_the_flywheel(self):
        wheel, _ = self.run_one()
        fly, _ = self.run_one(drive_loss_pct=20)
        self.assertAlmostEqual(fly["peak_kw"], wheel["peak_kw"] / 0.8, delta=0.2)
        self.assertTrue(fly["flywheel"])

    def test_lifting_early_gives_no_curve(self):
        rec = DY.Recorder(settings())
        rec.arm()
        for i in range(30):         # 1.5 s flat out, then off the pedal
            rec.feed({"rpm": 1500 + i * 8, "speed": 52,
                      "driver_demand": 70.0 if i < 15 else 5.0,
                      "torque_limit": 69.0, "smoke_limit": 88.0}, i * .1)
        self.assertEqual(rec.state, "idle")
        self.assertIsNone(rec.result)
        self.assertTrue(rec.message)

    def test_a_gear_change_is_refused(self):
        rpm = [(i * .2, 1500 + i * 40.0) for i in range(60)]
        speed = [(t + .05, n * (.026 if t < 6 else .034)) for t, n in rpm]
        with self.assertRaises(ValueError):
            DY.analyse({"rpm": rpm, "speed": speed, "lambda": [], "boost": [],
                        "iq": []}, settings())

    def test_no_weight_no_run(self):
        with self.assertRaises(ValueError):
            DY.analyse({"rpm": []}, dict(settings(), weight_kg=None))

    def test_light_throttle_never_starts(self):
        rec = DY.Recorder(settings())
        rec.arm()
        for i in range(200):
            rec.feed({"rpm": 1500 + i * 5, "speed": 50, "driver_demand": 40.0,
                      "torque_limit": 69.0, "smoke_limit": 88.0}, i * .1)
        self.assertEqual(rec.state, "armed")


class Coast(unittest.TestCase):
    def test_finds_the_losses(self):
        for seed in range(12):
            rec, truck = DY.Recorder(settings()), DY.DemoTruck()
            rec.arm_coast()
            drive(rec, truck, seconds=200, seed=seed,
                  stop=lambda: rec.coast_result or rec.message)
            self.assertEqual(rec.message, "")
            c = rec.coast_result
            for kmh in (50, 80, 110):
                v = kmh / 3.6
                self.assertAlmostEqual((c["a"] + c["b"] * v * v) /
                                       (0.17 + 0.00055 * v * v), 1.0, delta=0.12)

    def test_braking_or_a_short_roll_is_refused(self):
        with self.assertRaises(ValueError):
            DY.fit_coast([(i * .5, 80 - i) for i in range(10)])
        with self.assertRaises(ValueError):       # slowing harder when slower
            DY.fit_coast([(i * .5, 90 - .05 * i * i) for i in range(33)])


class Keeping(unittest.TestCase):
    def test_settings_runs_and_reference_survive(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.json")
            s = DY.load_settings(p)
            self.assertIsNone(s["weight_kg"])
            DY.change(s, "weight_kg", 10)
            DY.change(s, "speed_pct", -0.5)
            DY.save_settings(s, p)
            self.assertEqual(DY.load_settings(p)["speed_pct"], 99.5)
            self.assertEqual(DY.load_settings(p)["weight_kg"], 2000)
            with open(p, "w") as fh:
                fh.write("not json")
            self.assertEqual(DY.load_settings(p), DY.DEFAULTS)
            rec = DY.Recorder(settings())
            rec.arm()
            drive(rec, DY.DemoTruck(), stop=lambda: rec.result)
            with open(DY.save_run(rec.result, d)) as fh:
                self.assertEqual(len(fh.readlines()), len(rec.result["points"]) + 1)
            DY.save_reference(rec.result, d)
            self.assertEqual(DY.load_reference(d)["peak_kw"], rec.result["peak_kw"])
            DY.save_reference(None, d)
            self.assertIsNone(DY.load_reference(d))


try:
    os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
    import pygame
except ImportError:
    pygame = None


@unittest.skipIf(pygame is None, "needs pygame")
class Page(unittest.TestCase):
    """Setup, coast both ways, two runs, compare and copy, all by touch."""

    def setUp(self):
        import td5_dashboard as D
        self.D = D
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = self.tmp.name
        keep = {n: getattr(DY, n) for n in
                ("load_settings", "save_settings", "save_run", "save_reference",
                 "load_reference")}
        path = os.path.join(d, "dyno.json")
        DY.load_settings = lambda: keep["load_settings"](path)
        DY.save_settings = lambda s: keep["save_settings"](s, path)
        self.n = 0

        def save_run(run):
            self.n += 1
            return keep["save_run"](run, os.path.join(d, "runs"), "run%d" % self.n)
        DY.save_run = save_run
        DY.save_reference = lambda r: keep["save_reference"](r, d)
        DY.load_reference = lambda: keep["load_reference"](d)
        self.addCleanup(lambda: [setattr(DY, n, f) for n, f in keep.items()])
        self.d = self.fresh()
        self.t = 0.0

    def fresh(self):
        d = self.D.Dashboard(preview=True)
        d.in_splash, d.page = False, self.D.Page.DYNO
        d._state = self.D.ConnectionState.CONNECTED
        return d

    def draw(self, **data):
        self.d._dyno_collect()
        self.d._draw(data, self.d._state)

    def tap(self, rects, key):
        self.draw()
        self.d._on_touch(getattr(self.d, rects)[key].center)
        self.draw()

    def drive(self, truck, seed, done):
        drive(self.d.dyno, truck, seconds=200, seed=seed, stop=done)
        self.draw(rpm=2000, speed=60)

    def test_whole_session(self):
        d, D = self.d, self.D
        self.tap("dyno_rects", "start")         # no weight yet: asks for it
        self.assertIs(d.modal, D.Modal.DYNO)
        self.assertEqual(d.dyno.state, "idle")
        for _ in range(3):
            self.tap("modal_rects", ("weight_kg", 100))
        self.assertEqual(d.dyno_set["weight_kg"], 2200)
        for i, slope in enumerate((0.004, -0.004)):
            self.tap("modal_rects", "coast")
            self.assertEqual(d.dyno.state, "coast_wait")
            self.drive(DY.DemoTruck(slope=slope), i, lambda: d.dyno.coast_result)
            self.assertEqual(d.dyno.state, "idle")
            self.tap("dyno_rects", "setup")
        self.assertTrue(d.dyno_set["coast"]["both"])
        self.tap("modal_rects", "done")
        for i, slope in enumerate((0.004, -0.004)):
            self.tap("dyno_rects", "start")
            self.assertEqual(d.dyno.state, "armed")
            self.assertNotIn("setup", d.dyno_rects)
            self.drive(DY.DemoTruck(slope=slope), 5 + i, lambda: d.dyno.result)
            self.assertEqual(d.dyno_msg, "")
        self.tap("dyno_rects", "both")
        self.assertEqual(d.dyno_run["runs"], 2)
        self.assertLess(worst(d.dyno_run, DY.DemoTruck()), 0.05)
        self.tap("dyno_rects", "compare")
        self.assertEqual(self.fresh().dyno_ref["peak_kw"], d.dyno_run["peak_kw"])

        old = D.list_drives
        self.addCleanup(lambda: setattr(D, "list_drives", old))
        stick = os.path.join(self.tmp.name, "stick")
        os.mkdir(stick)
        D.list_drives = lambda: [{"path": stick, "label": "USB stick",
                                  "kind": "usb", "free_mb": 9000}]
        self.tap("dyno_rects", "usb")
        d._on_touch(d.drive_rects[0].center)
        self.draw()
        for _ in range(100):            # it is copied in the background
            if not d.saving:
                break
            time.sleep(0.02)
        self.assertEqual(os.listdir(stick), ["run3.csv"])
        self.assertIs(d.modal, D.Modal.NONE)
        # and RECORD still asks for a name afterwards
        self.tap_status(d.r_rec)
        d._on_touch(d.drive_rects[0].center)
        self.assertIs(d.modal, D.Modal.KEYBOARD)

    def tap_status(self, rect):
        self.draw()
        self.d._on_touch(rect.center)
        self.draw()

    def test_cancel_and_leaving_the_page(self):
        self.d.dyno_set["weight_kg"] = 2200
        self.tap("dyno_rects", "start")
        self.tap("dyno_rects", "start")
        self.assertEqual(self.d.dyno.state, "idle")
        self.tap("dyno_rects", "start")
        self.d._toggle_page()
        self.assertEqual(self.d.dyno.state, "idle")

    def test_losing_the_ecu_ends_the_run(self):
        self.d.dyno_set["weight_kg"] = 2200
        self.tap("dyno_rects", "start")
        self.d._on_state(self.D.ConnectionState.DISCONNECTED)
        self.draw()
        self.assertEqual(self.d.dyno.state, "idle")
        self.assertEqual(self.d.dyno_msg, "Lost the ECU")

    def test_every_page_in_turn(self):
        seen = []
        for _ in range(4):
            self.draw(rpm=1500, speed=50)
            seen.append(self.d.page.name)
            self.d._toggle_page()
        self.assertEqual(seen, ["DYNO", "RAW", "GAUGE", "MAPS"])


if __name__ == "__main__":
    unittest.main()
