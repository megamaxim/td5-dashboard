"""
dyno.py - power and torque from a full-throttle pull on the road.

    wheel power = weight x speed x (acceleration + road losses)

Acceleration comes from engine rpm, which the ECU gives to 1 rpm, turned into
road speed with the ratio measured during the pull itself. Road losses (tyres
and air) come from a coast test: rolling in neutral on the same road. Until
that is done they are missing, and the result says so rather than guess.

No drawing and no ECU access in here, so all of it can be tested on a desk.
docs/DYNO.md explains how to do a run and what the result is worth.
"""

import csv
import json
import math
import os
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
SETTINGS_PATH = os.path.join(_HERE, "dyno.json")
RUNS_DIR = os.path.join(_HERE, "dyno_runs")

ROTATING = 1.04            # wheels and tyres speed up too: 4 % on the weight
KW_PER_HP = 0.745700

FULL_SHARE = 0.95          # demand this close to the limiters is full throttle
FULL_HOLD = 0.3            # s of full throttle before a pull counts
LIFT_HOLD = 0.4            # s off it before the pull is over
MIN_SPAN = 600             # rpm a pull has to cover
MIN_TIME = 2.0             # s
MAX_TIME = 60.0            # s
SETTLE = 0.4               # s dropped at the start while the driveline winds up
STEP = 50                  # rpm between points of the finished curve
MAX_SLIP = 0.03            # spread of speed / rpm that still counts as one gear

COAST_FROM, COAST_TO = 80, 35     # km/h
COAST_MIN = 25                    # km/h a coast has to cover
COAST_RPM = 1050                  # above this it is not in neutral

DEFAULTS = {"weight_kg": None, "drive_loss_pct": 0, "speed_pct": 100.0,
            "coast": None}
LIMITS = {"weight_kg": (1000, 4500), "drive_loss_pct": (0, 30),
          "speed_pct": (85.0, 115.0)}


# ---- settings -------------------------------------------------------------
def load_settings(path=SETTINGS_PATH):
    out = dict(DEFAULTS)
    try:
        with open(path) as fh:
            saved = json.load(fh)
        out.update({k: saved[k] for k in DEFAULTS if k in saved})
    except (OSError, ValueError, TypeError):
        pass
    return out


def save_settings(settings, path=SETTINGS_PATH):
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump({k: settings.get(k) for k in DEFAULTS}, fh, indent=1)
    os.replace(tmp, path)


def change(settings, name, step):
    """Nudge a setting, inside its limits. The first weight starts at 2000."""
    low, high = LIMITS[name]
    now = settings.get(name)
    now = 2000 if now is None else now + step
    settings[name] = round(min(high, max(low, now)), 1)


# ---- small least-squares helpers (no numpy on the Pi) ---------------------
def _solve(rows, rhs):
    """Least squares by normal equations; None if it has no single answer."""
    n = len(rows[0])
    m = [[sum(r[i] * r[j] for r in rows) for j in range(n)] +
         [sum(r[i] * y for r, y in zip(rows, rhs))] for i in range(n)]
    for i in range(n):
        p = max(range(i, n), key=lambda k: abs(m[k][i]))
        if abs(m[p][i]) < 1e-12:
            return None
        m[i], m[p] = m[p], m[i]
        for k in range(n):
            if k != i:
                f = m[k][i] / m[i][i]
                m[k] = [a - f * b for a, b in zip(m[k], m[i])]
    return [m[i][n] / m[i][i] for i in range(n)]


def _interp(points, x):
    """Straight line between (x, y) points in rising x, held at the ends."""
    if x <= points[0][0]:
        return points[0][1]
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        if x <= x1:
            return y1 if x1 == x0 else y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return points[-1][1]


# ---- the pull -------------------------------------------------------------
def is_full(data):
    """The driver is asking for at least what the limiters allow."""
    want = data.get("driver_demand")
    caps = [data.get(n) for n in ("torque_limit", "smoke_limit")]
    caps = [c for c in caps if c is not None]
    return bool(want and caps and want >= FULL_SHARE * min(caps))


def fast_boost(data):
    """
    Boost from the MAP air mass, which comes with every fuelling reply. The
    pressure itself is asked for less often and trails during a pull.
    """
    air, temp, atm = (data.get(n) for n in
                      ("air_mass_map", "air_temp", "atm_pressure"))
    if None in (air, temp, atm):
        return data.get("boost_bar")
    return air * (temp + 273.15) / 1735.7 / 100.0 - atm


def gear_ratio(rpms, speeds):
    """(km/h per rpm, spread) over a pull, or None with too little to go on."""
    got = []
    for t, v in speeds:
        if rpms[0][0] <= t <= rpms[-1][0] and v > 10:
            got.append(v / _interp(rpms, t))
    if len(got) < 4:
        return None
    mid = sum(got) / len(got)
    return mid, math.sqrt(sum((g - mid) ** 2 for g in got) / len(got)) / mid


def _slope(rpms, rpm):
    """rpm per second at this rpm: a quadratic through the readings around it."""
    centre = min(rpms, key=lambda p: abs(p[1] - rpm))[0]
    for half in (0.5, 0.7, 1.0, 1.4, 2.0):
        near = [(t - centre, n) for t, n in rpms if abs(t - centre) <= half]
        if len(near) >= 7 and near[-1][1] - near[0][1] >= 150:
            break
    if len(near) < 5:
        return None
    fit = _solve([[1.0, t, t * t] for t, _ in near], [n for _, n in near])
    if fit is None:
        return None
    a, b, c = fit
    # where on the fitted curve this rpm sits, not where one reading was
    disc = b * b - 4 * c * (a - rpm)
    if disc > 0 and b > 0:
        return math.sqrt(disc)
    return b


def analyse(pull, settings):
    """
    Curve from a finished pull: {"points": [...], "peak_kw": ..., ...}.
    Raises ValueError with a message for the screen if it cannot be used.
    """
    weight = settings.get("weight_kg")
    if not weight:
        raise ValueError("Set the weight first")
    start = pull["rpm"][0][0] + SETTLE if pull["rpm"] else 0
    rpms = [p for p in pull["rpm"] if p[0] >= start]
    if len(rpms) < 8 or rpms[-1][0] - rpms[0][0] < MIN_TIME:
        raise ValueError("Too short. Hold full throttle for longer")
    low, high = rpms[0][1], max(n for _, n in rpms)
    if high - low < MIN_SPAN:
        raise ValueError("Only %d rpm covered. Start lower, or go on for longer"
                         % (high - low))
    ratio = gear_ratio(rpms, pull["speed"])
    if ratio is None:
        raise ValueError("No road speed from the ECU during the pull")
    per_rpm, spread = ratio
    if spread > MAX_SLIP:
        raise ValueError("Speed and rpm drifted apart: gear change or clutch slip")

    per_rpm *= settings.get("speed_pct", 100.0) / 100.0
    coast = settings.get("coast")
    keep = 1.0 - (settings.get("drive_loss_pct") or 0) / 100.0
    points = []
    for rpm in range(int(math.ceil((low + 25) / STEP) * STEP), int(high) - 24, STEP):
        rate = _slope(rpms, rpm)
        if rate is None:
            continue
        speed = rpm * per_rpm / 3.6                         # m/s
        accel = rate * per_rpm / 3.6                        # m/s2
        losses = coast["a"] + coast["b"] * speed * speed if coast else 0.0
        kw = weight * ROTATING * speed * (accel + losses) / 1000.0 / keep
        when = min(rpms, key=lambda p: abs(p[1] - rpm))[0]
        point = {"rpm": rpm, "kw": round(kw, 1),
                 "nm": round(kw * 1000.0 / (rpm * math.pi / 30.0), 1)}
        for name in ("lambda", "boost", "iq"):
            series = pull[name]
            point[name] = round(_interp(series, when), 2) if series else None
        points.append(point)
    if len(points) < 5:
        raise ValueError("Not enough readings to draw a curve")

    kw = max(points, key=lambda p: p["kw"])
    nm = max(points, key=lambda p: p["nm"])
    lams = [p["lambda"] for p in points if p["lambda"] is not None]
    boosts = [p["boost"] for p in points if p["boost"] is not None]
    return {"points": points, "peak_kw": kw["kw"], "peak_kw_rpm": kw["rpm"],
            "peak_nm": nm["nm"], "peak_nm_rpm": nm["rpm"],
            "min_lambda": min(lams) if lams else None,
            "max_boost": max(boosts) if boosts else None,
            "kmh_per_1000": round(per_rpm * 1000.0, 1),
            "losses": bool(coast), "flywheel": keep < 1.0, "runs": 1,
            "seconds": round(rpms[-1][0] - rpms[0][0], 1),
            "weight_kg": weight}


def average(first, second):
    """Two runs, one each way along the road: slope and wind cancel."""
    other = {p["rpm"]: p for p in second["points"]}
    points = []
    for p in first["points"]:
        q = other.get(p["rpm"])
        if q:
            points.append({k: p[k] if k == "rpm" else
                           None if None in (p[k], q[k]) else
                           round((p[k] + q[k]) / 2.0, 2) for k in p})
    if len(points) < 5:
        raise ValueError("The two runs do not cover the same rpm")
    kw = max(points, key=lambda p: p["kw"])
    nm = max(points, key=lambda p: p["nm"])
    out = dict(first, points=points, peak_kw=kw["kw"], peak_kw_rpm=kw["rpm"],
               peak_nm=nm["nm"], peak_nm_rpm=nm["rpm"], runs=2)
    for name, pick in (("min_lambda", min), ("max_boost", max)):
        both = [r[name] for r in (first, second) if r[name] is not None]
        out[name] = pick(both) if both else None
    return out


# ---- the coast test -------------------------------------------------------
def fit_coast(speeds, speed_pct=100.0):
    """
    Slowing down in neutral: a + b v2 in m/s2, from (time, km/h) readings.
    Fitted to the speed itself, v = v0 - a t - b x (sum of v2), because
    speed comes in whole km/h and its slope would be mostly noise.
    """
    if len(speeds) < 8 or speeds[0][1] - speeds[-1][1] < COAST_MIN:
        raise ValueError("Roll for longer: %d km/h or more" % COAST_MIN)
    k = speed_pct / 100.0 / 3.6
    t0, rows, rhs, area = speeds[0][0], [], [], 0.0
    last = None
    for t, kmh in speeds:
        v = kmh * k
        if last:
            area += (v * v + last[1] * last[1]) / 2.0 * (t - last[0])
        last = (t, v)
        rows.append([1.0, -(t - t0), -area / 100.0])
        rhs.append(v)
    fit = _solve(rows, rhs)
    if fit is None or fit[1] <= 0 or fit[2] < 0:
        raise ValueError("Slope or brakes spoiled it. Try again on the level")
    return {"a": round(fit[1], 5), "b": round(fit[2] / 100.0, 8)}


def average_coast(first, second):
    return {k: (first[k] + second[k]) / 2.0 for k in ("a", "b")}


# ---- watching the live data -----------------------------------------------
class Recorder:
    """
    Follows the ECU data after START or COAST is tapped, and works out by
    itself when a pull or a coast begins and ends.

    state: "idle" | "armed" | "pull" | "coast_wait" | "coast"
    """

    def __init__(self, settings):
        self.settings = settings
        self.state = "idle"
        self.message = ""
        self.result = None          # newest finished run, taken by the screen
        self.coast_result = None
        self._clear()

    def _clear(self):
        self.pull = {"rpm": [], "speed": [], "lambda": [], "boost": [], "iq": []}
        self._since = self._off = None
        self._coast = []

    def arm(self):
        self._clear()
        self.message, self.state = "", "armed"

    def arm_coast(self):
        self._clear()
        self.message, self.state = "", "coast_wait"

    def cancel(self, message=""):
        self._clear()
        self.message, self.state = message, "idle"

    def feed(self, data, now=None):
        if self.state == "idle":
            return
        now = time.monotonic() if now is None else now
        if self.state in ("armed", "pull"):
            self._feed_pull(data, now)
        else:
            self._feed_coast(data, now)

    @staticmethod
    def _fresh(data, pid):
        """True if this callback carries a new reading of that PID."""
        return data.get("pid") in (None, pid)

    # ---- pull
    def _feed_pull(self, data, now):
        rpm, speed = data.get("rpm"), data.get("speed")
        if rpm is None:
            if self.state == "pull":
                self.cancel("Lost the ECU during the pull")
            return
        if self._fresh(data, 0x1D):
            if is_full(data):
                self._off = None
                self._since = now if self._since is None else self._since
            else:
                self._off = now if self._off is None else self._off
                if self.state == "armed":
                    self._clear()
                    return
        if self._since is None:
            return
        if self._off is None:
            if self._fresh(data, 0x09):
                self.pull["rpm"].append((now, float(rpm)))
            if self._fresh(data, 0x0D) and speed is not None:
                self.pull["speed"].append((now, float(speed)))
            if self._fresh(data, 0x1D):
                for name, value in (("lambda", data.get("lambda")),
                                    ("boost", fast_boost(data)),
                                    ("iq", data.get("inj_qty"))):
                    if value is not None:
                        self.pull[name].append((now, float(value)))
        if self.state == "armed":
            if now - self._since >= FULL_HOLD:
                self.state = "pull"
            return
        peak = max((n for _, n in self.pull["rpm"]), default=0)
        if (self._off is not None and now - self._off >= LIFT_HOLD) or \
                rpm < peak - 200 or now - self._since > MAX_TIME:
            self._finish_pull()

    def _finish_pull(self):
        pull = self.pull
        # drop readings after the throttle was lifted
        top = max(range(len(pull["rpm"])), key=lambda i: pull["rpm"][i][1],
                  default=None)
        if top is not None:
            pull["rpm"] = pull["rpm"][:top + 1]
        try:
            result = analyse(pull, self.settings)
        except ValueError as exc:
            self.cancel(str(exc))
            return
        self.cancel()
        self.result = result

    # ---- coast
    def _feed_coast(self, data, now):
        rpm, speed = data.get("rpm"), data.get("speed")
        if rpm is None or speed is None:
            if self.state == "coast":
                self.cancel("Lost the ECU during the coast")
            return
        if self.state == "coast_wait":
            if rpm < COAST_RPM and speed > COAST_TO + COAST_MIN:
                self.state = "coast"
            else:
                return
        if self._fresh(data, 0x0D):
            self._coast.append((now, float(speed)))
        if speed <= COAST_TO or rpm > COAST_RPM + 150 or (
                len(self._coast) > 2 and speed > self._coast[-3][1] + 1):
            try:
                self.coast_result = fit_coast(
                    self._coast, self.settings.get("speed_pct", 100.0))
                self.cancel()
            except ValueError as exc:
                self.cancel(str(exc))


# ---- keeping runs ---------------------------------------------------------
def save_run(run, folder=RUNS_DIR, name=None):
    """One CSV per run: the figures as comments, then the curve."""
    os.makedirs(folder, exist_ok=True)
    name = name or time.strftime("dyno_%Y-%m-%d_%H%M%S")
    path = os.path.join(folder, name + ".csv")
    with open(path, "w", newline="") as fh:
        out = csv.writer(fh)
        out.writerow(["rpm", "power_kw", "power_hp", "torque_nm", "lambda",
                      "boost_bar", "inj_qty", "", "about"])
        about = [
            "at the flywheel, estimated" if run["flywheel"] else "at the wheels",
            "road losses included" if run["losses"]
            else "ROAD LOSSES NOT INCLUDED: reads low",
            "weight %s kg" % run["weight_kg"],
            "%s km/h per 1000 rpm" % run["kmh_per_1000"],
            "%d run(s) averaged" % run["runs"]]
        for i, p in enumerate(run["points"]):
            out.writerow([p["rpm"], p["kw"], round(p["kw"] / KW_PER_HP, 1),
                          p["nm"], p["lambda"], p["boost"], p["iq"], "",
                          about[i] if i < len(about) else ""])
        fh.flush()
        os.fsync(fh.fileno())
    return path


def save_reference(run, folder=RUNS_DIR):
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "compare.json")
    if run is None:
        if os.path.exists(path):
            os.remove(path)
        return
    with open(path + ".tmp", "w") as fh:
        json.dump(run, fh)
    os.replace(path + ".tmp", path)


def load_reference(folder=RUNS_DIR):
    try:
        with open(os.path.join(folder, "compare.json")) as fh:
            run = json.load(fh)
        return run if run["points"] and run["peak_kw"] else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


# ---- a truck to practise on -----------------------------------------------
class DemoTruck:
    """Invented truck for demo mode and the tests: pull, coast, repeat."""

    PER_RPM = 0.034                         # km/h per rpm, 4th gear

    def __init__(self, weight=2200.0, a=0.17, b=0.00055, slope=0.0, nm=None):
        self.weight, self.a, self.b, self.slope = weight, a, b, slope
        self.nm = nm or (lambda n: _interp(
            [(1000, 170), (1600, 250), (2000, 290), (2800, 270), (3600, 215),
             (4300, 160)], n))
        self.v = 1500 * self.PER_RPM / 3.6
        self.phase, self.t = "steady", 0.0

    def step(self, dt):
        g = self.a + self.b * self.v ** 2 + 9.81 * self.slope / ROTATING
        self.t += dt
        rpm = self.v * 3.6 / self.PER_RPM
        if self.phase == "steady":
            if self.t > 3:
                self.phase, self.t = "pull", 0.0
        elif self.phase == "pull":
            watts = self.nm(rpm) * rpm * math.pi / 30.0
            self.v += (watts / (self.weight * ROTATING * self.v) - g) * dt
            if rpm > 4000 or self.t > 45:
                self.phase, self.t = "coast", 0.0
        elif self.phase == "coast":
            self.v -= g * dt
            if self.v * 3.6 < 30:
                self.phase, self.t = "steady", 0.0
                self.v = 1500 * self.PER_RPM / 3.6

    @property
    def rpm(self):
        return 760 if self.phase == "coast" else self.v * 3.6 / self.PER_RPM

    @property
    def kmh(self):
        return self.v * 3.6

    @property
    def pedal(self):
        """In the ECU's own units, 0 to 10000."""
        return {"steady": 3000, "pull": 10000, "coast": 0}[self.phase]
