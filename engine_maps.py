"""
engine_maps.py — the three maps that set the fuel, and where the engine is
in each of them.

    smoke    air mass (/10 mg) across, rpm down, fuel (/100 mg)
    driver   pedal (/100 %) across,    rpm down, fuel (/100 mg)
    torque   one row: rpm across,                fuel (/100 mg)

td5_comms.py reads them from the ECU. They are kept as templates, one file
each in map_templates/, which git ignores. If your ECU will not allow the
read, make a template from hex editor listings instead, one
"$ADDRESS $BYTE" pair per line:

    python3 engine_maps.py NAME smoke.txt driver.txt torque.txt

Layout, 16-bit values, high byte first: columns, rows, across axis, rpm
axis (left out when there is one row), then the values row by row.
"""

import json
import os
import re
import sys
from bisect import bisect_right
from datetime import datetime

_HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATE_DIR = os.path.join(_HERE, "map_templates")

KINDS = ("smoke", "driver", "torque")

# Where an NNN000120 keeps them. For another ECU, change these.
ADDRESSES = {"smoke": 0x13CCD6, "driver": 0x13CAA0, "torque": 0x13CE44}
MAX_SIDE = 24
STOICH_AFR = 14.5


class MapError(ValueError):
    pass


def map_size(header):
    """Total bytes in a map, from its first four bytes."""
    if len(header) < 4:
        raise MapError("no map found")
    cols, rows = header[0] << 8 | header[1], header[2] << 8 | header[3]
    if not (2 <= cols <= MAX_SIDE and 1 <= rows <= MAX_SIDE):
        raise MapError("no map at that address")
    return 2 * (2 + cols + (rows if rows > 1 else 0) + cols * rows)


class EngineMap:
    """x is the across axis; y is the rpm axis, or None for a single row."""

    def __init__(self, x, y, z, address=None, source=""):
        self.x = list(x)
        self.y = list(y) if y else None
        self.z = [list(row) for row in z]      # [row][column]
        self.address = address
        self.source = source
        for axis in (self.x, self.y or [0, 1]):
            if len(axis) < 2 or any(b <= a for a, b in zip(axis, axis[1:])):
                raise MapError("axis values do not rise")
        if len(self.z) != (len(self.y) if self.y else 1) or \
                any(len(row) != len(self.x) for row in self.z):
            raise MapError("wrong number of values")

    # ---- making one -----------------------------------------------------
    @classmethod
    def from_bytes(cls, data, address=None, source="file"):
        size = map_size(data)
        if len(data) != size:
            raise MapError("expected %d bytes, got %d" % (size, len(data)))
        words = [data[i] << 8 | data[i + 1] for i in range(0, len(data), 2)]
        cols, rows = words[0], words[1]
        ny = rows if rows > 1 else 0
        z = [w - 65536 if w > 32767 else w for w in words[2 + cols + ny:]]
        return cls(words[2:2 + cols], words[2 + cols:2 + cols + ny],
                   [z[r * cols:(r + 1) * cols] for r in range(rows)],
                   address, source)

    @classmethod
    def from_listing(cls, text):
        """From "$13CCD6 $00" lines. Gaps or repeats are refused."""
        pairs = [(int(a, 16), int(b, 16)) for a, b in
                 re.findall(r"\$([0-9A-Fa-f]+)\s+\$([0-9A-Fa-f]{2})\b", text)]
        if not pairs:
            raise MapError("no $ADDRESS $BYTE lines found")
        first = pairs[0][0]
        for i, (address, _) in enumerate(pairs):
            if address != first + i:
                raise MapError("listing breaks at $%06X" % (first + i))
        return cls.from_bytes(bytes(b for _, b in pairs), first, "listing")

    def as_dict(self):
        return {"address": self.address, "source": self.source,
                "x": self.x, "y": self.y, "z": self.z}

    # ---- lookup ---------------------------------------------------------
    @staticmethod
    def _place(axis, value):
        """(lower index, fraction towards the next), held at the ends."""
        value = max(axis[0], min(axis[-1], value))
        i = min(bisect_right(axis, value) - 1, len(axis) - 2)
        return i, (value - axis[i]) / float(axis[i + 1] - axis[i])

    def weights(self, x, rpm=None):
        """{(row, column): share} for the cells in use. Shares total 1."""
        c, u = self._place(self.x, x)
        r, w = self._place(self.y, rpm) if self.y else (0, 0.0)
        out = {(r, c): (1 - u) * (1 - w), (r, c + 1): u * (1 - w),
               (r + 1, c): (1 - u) * w, (r + 1, c + 1): u * w}
        return {k: v for k, v in out.items() if v > 0}

    def lookup(self, x, rpm=None):
        """Fuel in mg x 100."""
        return sum(self.z[r][c] * share
                   for (r, c), share in self.weights(x, rpm).items())

    def locate(self, fuel, rpm):
        """
        The other way round: (lowest, highest) place on the x axis that gives
        this fuel at this rpm. The two differ where the map is flat. Fuel the
        map cannot give is held at the nearest it can.
        """
        r, w = self._place(self.y, rpm) if self.y else (0, 0.0)
        low = self.z[r]
        high = self.z[r + 1] if w else low
        row = [int(round(a + (b - a) * w)) for a, b in zip(low, high)]
        fuel = max(min(row), min(max(row), fuel))
        found = []
        for i in range(len(row) - 1):
            a, b = row[i], row[i + 1]
            if min(a, b) <= fuel <= max(a, b):
                x, step = self.x[i], self.x[i + 1] - self.x[i]
                found += [x, x + step] if a == b else \
                    [x + step * (fuel - a) / float(b - a)]
        return min(found), max(found)

    def cell_lambda(self, r, c):
        """Smoke map only: lambda at this cell, from the air axis."""
        fuel = STOICH_AFR * self.z[r][c] / 100.0
        return self.x[c] / 10.0 / fuel if fuel > 0 else None


def check_kind(kind, m):
    if (m.y is None) != (kind == "torque"):
        raise MapError("not a %s map" % kind)
    return m


def same_maps(a, b):
    return all(k in a and k in b and
               (a[k].x, a[k].y, a[k].z) == (b[k].x, b[k].y, b[k].z)
               for k in KINDS)


# ---- templates ------------------------------------------------------------
def _path(name, folder):
    return os.path.join(folder, name + ".json")


def safe_name(text):
    """A template name that is also a safe file name."""
    name = re.sub(r"[^A-Za-z0-9 _-]", "", text or "").strip()[:32].strip()
    return name or datetime.now().strftime("ecu_%Y-%m-%d_%H%M")


def save_template(name, maps, folder=TEMPLATE_DIR):
    """Save all three maps and make them the ones in use. Returns the name."""
    if any(k not in maps for k in KINDS):
        raise MapError("all three maps are needed")
    os.makedirs(folder, exist_ok=True)
    base = name = safe_name(name)
    n = 2
    while os.path.exists(_path(name, folder)):      # never replace one
        name = "%s_%d" % (base, n)
        n += 1
    tmp = _path(name, folder) + ".tmp"
    with open(tmp, "w") as fh:
        json.dump({"saved": datetime.now().strftime("%Y-%m-%d %H:%M"),
                   "maps": {k: maps[k].as_dict() for k in KINDS}}, fh)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, _path(name, folder))
    set_active(name, folder)
    return name


def load_template(name, folder=TEMPLATE_DIR):
    """{kind: EngineMap}, or None if it cannot be used."""
    try:
        with open(_path(name, folder)) as fh:
            stored = json.load(fh)["maps"]
        return {k: check_kind(k, EngineMap(
                    stored[k]["x"], stored[k]["y"], stored[k]["z"],
                    stored[k].get("address"), stored[k].get("source", "")))
                for k in KINDS}
    except (OSError, KeyError, TypeError, ValueError) as exc:
        print("[maps] cannot use template %s: %s" % (name, exc))
        return None


def list_templates(folder=TEMPLATE_DIR):
    """[(name, when saved)], newest first."""
    out = []
    try:
        files = os.listdir(folder)
    except OSError:
        return out
    for f in files:
        if f.endswith(".json"):
            try:
                with open(os.path.join(folder, f)) as fh:
                    out.append((f[:-5], str(json.load(fh).get("saved", ""))))
            except (OSError, ValueError, AttributeError):
                continue
    return sorted(out, key=lambda t: (t[1], t[0]), reverse=True)


def set_active(name, folder=TEMPLATE_DIR):
    with open(os.path.join(folder, "active.txt"), "w") as fh:
        fh.write(name)


def load_active(folder=TEMPLATE_DIR):
    """(name, maps) of the template last used, or (None, None)."""
    try:
        with open(os.path.join(folder, "active.txt")) as fh:
            name = fh.read().strip()
    except OSError:
        return None, None
    maps = load_template(name, folder) if name else None
    return (name, maps) if maps else (None, None)


def find_template(maps, folder=TEMPLATE_DIR):
    """Name of a saved template identical to these maps, or None."""
    for name, _ in list_templates(folder):
        stored = load_template(name, folder)
        if stored and same_maps(stored, maps):
            return name
    return None


def demo_maps():
    """Made-up maps so every page works with no file."""
    air = [3000 + 800 * i for i in range(8)]
    rpm = [700, 850, 1000, 1250, 1500, 1750, 2000, 2250, 2500, 3000,
           3500, 4000, 4300, 4500]
    smoke = [[int(a * 10 / (STOICH_AFR * (1.45 + abs(n - 2200) / 9000.0)))
              for a in air] for n in rpm]
    pedal = [0, 100, 1500, 3000, 4500, 6000, 7500, 9000]
    speeds = [700, 1000, 1500, 2000, 2500, 3000, 3500, 4000, 4400]
    driver = [[int(p * (0.62 - n / 22000.0)) for p in pedal] for n in speeds]
    curve = [600, 1000, 1500, 2000, 2500, 3000, 3500, 4000, 4400, 5000]
    torque = [2400, 2600, 3500, 4100, 4200, 3900, 3700, 3500, 3200, 0]
    return {"smoke": EngineMap(air, rpm, smoke, None, "demo"),
            "driver": EngineMap(pedal, speeds, driver, None, "demo"),
            "torque": EngineMap(curve, None, [torque], None, "demo")}


# ---- is this the map in the car? ----------------------------------------
class MatchCheck:
    """
    Compares what a map gives with what the ECU reports. With two possible
    inputs (MAP or MAF air mass) it also finds which one the ECU uses.
    """
    GOOD = 50       # raw counts, 0.5 mg

    def __init__(self, names=("",)):
        self.names = names
        self.reset()

    def reset(self):
        self.err = {n: None for n in self.names}
        self.count = 0

    def update(self, expected, reported):
        """expected: {name: raw value from the map}"""
        for name in self.names:
            e = abs(expected[name] - reported)
            old = self.err[name]
            self.err[name] = e if old is None else old + 0.05 * (e - old)
        self.count += 1

    @property
    def best(self):
        if self.count == 0:
            return self.names[0]
        return min(self.names, key=lambda n: self.err[n])

    @property
    def matches(self):
        """True / False once enough readings are in, otherwise None."""
        if self.count < 20:
            return None
        return self.err[self.best] <= self.GOOD


if __name__ == "__main__":
    if len(sys.argv) != 5:
        sys.exit("usage: python3 engine_maps.py NAME smoke.txt driver.txt torque.txt")
    _maps = {}
    for _kind, _file in zip(KINDS, sys.argv[2:]):
        try:
            with open(_file) as _fh:
                _maps[_kind] = check_kind(_kind, EngineMap.from_listing(_fh.read()))
        except (OSError, ValueError) as _exc:
            sys.exit("Not saved. %s: %s" % (_file, _exc))
    print("Saved template: %s" % save_template(sys.argv[1], _maps))
