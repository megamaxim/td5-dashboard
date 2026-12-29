"""
td5_comms.py — Land Rover TD5 ECU communication (ISO 14230 / KWP2000)

Hardware : VAG KKL cable with a genuine FTDI FT232R (VID 0403, PID 6001)
Link     : K-line, 10400 baud, fast init
Source   : init sequence + security key from hairyone/pyTD5Tester (Apache-2.0)
           PID map cross-checked with EA2EGA/Ekaitza_Itzali (BSD-2)

Every callback dict carries BOTH values for each sensor:
    '<name>'      scaled through the sensors.cfg formula
    '<name>_raw'  the untouched integer from the ECU
"""

import glob
import math
import subprocess
import threading
import time
from collections import namedtuple
from enum import Enum, auto

from dyno import DemoTruck
from sensor_config import load_sensors, group_by_pid
from engine_maps import (ADDRESSES, KINDS, EngineMap, MapError, check_kind,
                         demo_maps, load_active, map_size)

try:
    from pyftdi.ftdi import Ftdi
    FTDI_AVAILABLE = True
except ImportError:
    FTDI_AVAILABLE = False
    print("[comms] pyftdi not installed - demo mode only")


class ConnectionState(Enum):
    DISCONNECTED = auto()
    CONNECTING = auto()
    CONNECTED = auto()
    TIMEOUT = auto()
    DEMO = auto()


Pid = namedtuple("Pid", ["request", "response_len"])

# ---- timing -------------------------------------------------------------
PID_GAP = 0.050          # pause before each request, to start with
PID_GAP_MIN = 0.030      # shortened towards this while the ECU keeps up
READ_TIMEOUT = 0.250     # give up on a reply after this; a normal one takes 50 ms
LINK_LOST = 4.0          # reconnect after this long with no good reply
MISSES = 3               # blank a value after this many failed reads
RETRY_SILENT = 3.0       # then ask for it only this often
MAX_ATTEMPTS = 5
RETRY_GAP = 3.0          # spec says >= 2.6 s between init attempts

FTDI_VID, FTDI_PID = 0x0403, 0x6001
HI = bytearray([0x01])
LO = bytearray([0x00])

# ---- init frames (checksums pre-calculated) -----------------------------
INIT_FRAME = Pid(bytearray([0x81, 0x13, 0xF7, 0x81, 0x0C]), 7)
START_DIAG = Pid(bytearray([0x02, 0x10, 0xA0, 0xB2]), 3)
REQ_SEED = Pid(bytearray([0x02, 0x27, 0x01, 0x2A]), 6)
KEY_RETURN = Pid(bytearray([0x04, 0x27, 0x02, 0x00, 0x00, 0x00]), 4)

# ---- response lengths per PID ------------------------------------------
PID_LEN = {0x09: 6, 0x0D: 5, 0x10: 8, 0x1A: 20, 0x1B: 12, 0x1C: 12, 0x1D: 22,
           0x23: 8}
DEFAULT_LEN = 8

# What to ask for, in order, round and round. SLOW is the next of the rest in
# turn, so nothing ever waits behind a burst of them.
SLOW = None
ORDER = [0x09, 0x1D, 0x1C, 0x09, 0x0D, SLOW]
# While a map is showing: mostly the two that move its live cell
MAP_ORDER = [0x09, 0x1D, 0x09, 0x1D, SLOW]
# On the dyno page: rpm and road speed, which the sums are made of
DYNO_ORDER = [0x09, 0x1D, 0x0D, 0x09, 0x1D, 0x09, 0x0D, 0x1C, SLOW]

# ---- reading the maps (service 0x23, read only) -------------------------
MEM_CHUNK = 60             # bytes per read; short replies carry up to 62
MEM_LOW, MEM_HIGH = 0x110000, 0x13FFFF

TD5_CYLINDERS = 5
DIESEL_DENSITY = 832.0     # g/L
UK_GALLON = 4.54609        # litres
STOICH_AFR = 14.5          # diesel
LIMIT_TOL = 5              # raw counts (0.05 mg) for "this limiter is active"


def memory_request(address, length):
    req = bytearray([0x05, 0x23, address >> 16 & 0xFF, address >> 8 & 0xFF,
                     address & 0xFF, length, 0x00])
    req[-1] = sum(req[:-1]) % 256
    return Pid(req, length + 3)


def active_limiter(iq, driver, torque, smoke, idle):
    """
    Name whichever input is setting the injection quantity.

    Takes the raw 0x1D integers. The ECU injects the lowest of driver
    demand, torque limit and smoke limit, or idle demand if that is higher.
    """
    if iq is None:
        return None
    if iq == 0:
        return "CUT"
    for name, value in (("SMOKE", smoke), ("TORQUE", torque),
                        ("DRIVER", driver), ("IDLE", idle)):
        if value is not None and abs(iq - value) <= LIMIT_TOL:
            return name
    return "OTHER"


def simulated_fuelling(rpm, pedal_raw, map_bar, air_c, maps=None):
    """Invented but self-consistent fuelling values for demo and preview."""
    maps = dict(demo_maps(), **(maps or {}))
    air_map = map_bar * 100.0 * 498 * 28980 / ((air_c + 273.2) * 8314)
    driver = maps["driver"].lookup(pedal_raw, rpm)
    torque = maps["torque"].lookup(rpm)
    smoke = maps["smoke"].lookup(air_map * 10, rpm)
    idle = 0.0 if rpm > 1000 else 900.0
    raws = {"driver_demand": driver, "torque_limit": torque,
            "smoke_limit": smoke, "idle_demand": idle,
            "inj_qty": max(min(driver, torque, smoke), idle),
            "air_mass_maf": air_map * 9, "air_mass_map": air_map * 10,
            # three tracks and their supply, in mV; 2 and 3 fall as 1 rises
            "pedal_1": 300 + pedal_raw * 0.44, "pedal_2": 4700 - pedal_raw * 0.44,
            "pedal_3": 4600 - pedal_raw * 0.44, "pedal_supply": 5000}
    out = {}
    for name, raw in raws.items():
        scale = {"air": 10.0, "ped": 1000.0}.get(name[:3], 100.0)
        out[name + "_raw"] = int(round(raw))
        out[name] = out[name + "_raw"] / scale
    return out


def _checksum(data):
    return sum(data[:-1]) % 256


def _request_for(pid_int):
    req = bytearray([0x02, 0x21, pid_int & 0xFF, 0x00])
    req[-1] = _checksum(req)
    return Pid(req, PID_LEN.get(pid_int, DEFAULT_LEN))


def detect_devices():
    """List FTDI and USB-serial devices currently attached."""
    found = []
    try:
        res = subprocess.run(["lsusb"], capture_output=True, text=True, timeout=3)
        for line in res.stdout.splitlines():
            if "0403:6001" in line or "0403:6014" in line:
                found.append({"label": "VAG KKL FTDI  " + line.strip()[-24:],
                              "type": "ftdi"})
    except Exception:
        pass
    for path in sorted(glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*")):
        found.append({"label": path, "type": "serial"})
    return found


class TD5Comms:
    """Background thread that polls the ECU and fires callbacks."""

    def __init__(self, data_cb, state_cb, connect_timeout=60.0):
        self._data_cb = data_cb
        self._state_cb = state_cb
        self._timeout = connect_timeout
        self._stop = threading.Event()
        self._uart = Ftdi() if FTDI_AVAILABLE else None
        self._gap_floor = PID_GAP_MIN
        self._last_rx = 0.0
        self.focus = None           # map on screen, "dyno", or None
        self.maps_cb = None         # called as maps_cb(maps, message, busy)
        self._maps_due = False      # set by request_maps()
        self.fault = ""             # what the last failed request got back
        self._refused = False
        self.sim_maps = None        # maps for demo mode to imitate

        self.sensors = load_sensors()
        self.pid_groups = group_by_pid(self.sensors)
        print("[comms] %d sensors across %d PIDs"
              % (len(self.sensors), len(self.pid_groups)))
        self._reset()

    def _reset(self):
        """Forget every reading. For a new connection or new definitions."""
        self._values = {}
        self._missed = {}                       # failed reads in a row
        self._failed_at = {}
        self._answers = set()                   # PIDs that have ever replied
        self._first = list(self.pid_groups)     # ask for each once at first
        self._step = self._slow_step = 0
        self._gap, self._good = PID_GAP, 0
        self._last_fuel = self._hz = None

    # ---- lifecycle ------------------------------------------------------
    def stop(self):
        self._stop.set()

    def request_maps(self):
        """Read the three maps. Only ever done when the user asks."""
        self._maps_due = True

    def reload_sensors(self):
        """
        Re-read sensors.cfg and swap the definitions in, without dropping
        the ECU connection. Called after a formula is edited on screen.
        Rebinding the two attributes is atomic enough for the poll loop,
        which only ever reads them.
        """
        try:
            sensors = load_sensors()
            self.sensors = sensors
            self.pid_groups = group_by_pid(sensors)
            self._values = {}
            print("[comms] sensor definitions reloaded")
            return True
        except Exception as exc:
            print("[comms] reload failed: %s" % exc)
            return False

    @property
    def sensor_names(self):
        return [n for n, s in self.sensors.items() if s.enabled]

    def run(self):
        self._state_cb(ConnectionState.DISCONNECTED)

        if self._timeout == 0 or not FTDI_AVAILABLE:
            self._state_cb(ConnectionState.DEMO)
            self._demo()
            return

        deadline = time.monotonic() + self._timeout
        while not self._stop.is_set():
            if time.monotonic() > deadline:
                print("[comms] no ECU after %.0fs - switching to demo"
                      % self._timeout)
                self._state_cb(ConnectionState.TIMEOUT)
                self._sleep(1.5)
                self._state_cb(ConnectionState.DEMO)
                self._demo()
                return

            self._state_cb(ConnectionState.CONNECTING)
            remaining = max(0, deadline - time.monotonic())
            print("[comms] connecting, %.0fs left" % remaining)

            self._reset()
            if not self._open():
                self._sleep(5)
                continue
            if not self._fast_init():
                self._close()
                self._sleep(RETRY_GAP)
                continue

            self._state_cb(ConnectionState.CONNECTED)
            self._poll_loop()
            self._state_cb(ConnectionState.DISCONNECTED)
            self._close()
            deadline = time.monotonic() + self._timeout
            if not self._stop.is_set():
                self._sleep(3)

    # ---- FTDI -----------------------------------------------------------
    def _open(self):
        try:
            self._uart.open(FTDI_VID, FTDI_PID)
            self._uart.set_baudrate(10400)
            self._uart.set_line_property(8, 1, "N")
            return True
        except Exception as exc:
            print("[comms] cannot open FTDI: %s" % exc)
            return False

    def _close(self):
        try:
            self._uart.close()
        except Exception:
            pass

    def _fast_init(self):
        bang = Ftdi.BitMode(0x01)
        reset = Ftdi.BitMode(0x00)
        for attempt in range(1, MAX_ATTEMPTS + 1):
            if self._stop.is_set():
                return False
            print("[comms] fast-init %d/%d" % (attempt, MAX_ATTEMPTS))
            try:
                self._uart.set_bitmode(0x01, bang)
                self._uart.write_data(HI); self._sleep(0.500)
                self._uart.write_data(LO); self._sleep(0.0245)
                self._uart.write_data(HI); self._sleep(0.0245)
                self._uart.set_bitmode(0x00, reset)
                self._uart.purge_buffers()

                if (self._get(INIT_FRAME) and self._get(START_DIAG)):
                    seed_resp = self._get(REQ_SEED)
                    if seed_resp and len(seed_resp) >= 5:
                        seed = seed_resp[3] << 8 | seed_resp[4]
                        hi, lo = self._key(seed)
                        kr = bytearray(KEY_RETURN.request)
                        kr[3], kr[4] = hi, lo
                        if self._get(Pid(kr, KEY_RETURN.response_len)):
                            print("[comms] ECU authenticated")
                            return True
            except Exception as exc:
                print("[comms] init error: %s" % exc)
            self._sleep(RETRY_GAP)
        return False

    # ---- polling --------------------------------------------------------
    def _poll_loop(self):
        heard = time.monotonic()
        self._maps_due = False
        while not self._stop.is_set():
            if self._maps_due:
                self._serve_maps()
            data = self._poll_once()
            if data:
                self._data_cb(data)
                heard = time.monotonic()
            elif time.monotonic() - heard > LINK_LOST:
                print("[comms] link lost, reconnecting. Last fault: %s"
                      % (self.fault or "none"))
                self._gap_floor = PID_GAP       # take no more chances
                return

    # ---- maps -----------------------------------------------------------
    def _tell(self, maps, message, busy=False):
        print("[comms] maps: %s" % message)
        if self.maps_cb:
            self.maps_cb(maps, message, busy)

    def _serve_maps(self):
        """Read all three maps, or none: a part set is never handed over."""
        self._maps_due = False
        maps = {}
        kind = ""
        try:
            for i, kind in enumerate(KINDS):
                self._tell(None, "Reading maps %d of %d" % (i + 1, len(KINDS)), True)
                at = ADDRESSES[kind]
                head = self._read_memory(at, 4)
                data = head + self._read_memory(at + 4, map_size(head) - 4)
                maps[kind] = check_kind(kind, EngineMap.from_bytes(data, at, "ECU"))
        except MapError as exc:
            self._tell(None, "Could not read %s map: %s" % (kind, exc))
        except Exception as exc:
            print("[comms] memory read: %s" % exc)
            self._tell(None, "Could not read %s map: cable error" % kind)
        else:
            self._tell(maps, "Maps read from ECU")

    def _read_memory(self, address, length):
        """Read calibration memory. This never writes anything."""
        if address < MEM_LOW or address + length - 1 > MEM_HIGH:
            raise MapError("address out of range")
        out = bytearray()
        while len(out) < length:
            n = min(MEM_CHUNK, length - len(out))
            pid = memory_request(address + len(out), n)
            for _ in range(3):
                if self._stop.is_set():
                    raise MapError("stopped")
                resp = self._get(pid)
                # the length is one byte, or 00 and then the length
                at = 2 if resp and resp[0] else 3
                if resp and len(resp) == at + n + 1 and resp[at - 1] == 0x63:
                    break
                if self._refused:
                    raise MapError("refused by ECU")
            else:
                raise MapError("no reply")
            out += resp[at:-1]
        return bytes(out)

    def _next_pid(self):
        """Whose turn it is. One that never answers gets only a rare turn."""
        if self._first:
            return self._first.pop(0)
        order = DYNO_ORDER if self.focus == "dyno" else \
            MAP_ORDER if self.focus else ORDER
        rest = [p for p in self.pid_groups if p not in order]
        for _ in range(2 * len(order)):
            pid = order[self._step % len(order)]
            self._step += 1
            if pid is SLOW and rest:
                pid = rest[self._slow_step % len(rest)]
                self._slow_step += 1
            if pid in self.pid_groups and (
                    self._missed.get(pid, 0) < MISSES or
                    time.monotonic() - self._failed_at[pid] > RETRY_SILENT):
                return pid
        return next(iter(self.pid_groups))

    def _poll_once(self):
        """
        Ask for one PID. Returns every value as it now stands, so the screen
        moves with each reply, or {} if there was no good reply.
        """
        try:
            pid = self._next_pid()
            resp = self._get(_request_for(pid))
            self._pace(pid, resp is not None)
            if resp is None:
                self._missed[pid] = self._missed.get(pid, 0) + 1
                self._failed_at[pid] = time.monotonic()
                if self._missed[pid] == MISSES:
                    # blank it: an old value must not look live
                    for sd in self.pid_groups[pid]:
                        self._values[sd.name] = None
                        self._values[sd.name + "_raw"] = None
                return {}
            self._missed[pid] = 0
            self._answers.add(pid)
            for sd in self.pid_groups[pid]:
                self._values[sd.name], self._values[sd.name + "_raw"] = \
                    sd.apply(resp)
            out = dict(self._values, pid=pid)
            self._derive(out)
            self._stamp_rate(out)
            return out
        except Exception as exc:
            print("[comms] poll error: %s" % exc)
            self._sleep(0.1)
            return {}

    def _pace(self, pid, ok):
        """
        Shorten the pause between requests while replies stay good. After a
        failure go back to the full pause, and do not go as short again.
        """
        if ok:
            self._good += 1
            if self._good >= 20 and self._gap > self._gap_floor:
                self._gap = max(self._gap_floor, self._gap - 0.004)
                self._good = 0
        elif pid in self._answers and self._missed[pid] < MISSES:
            if self._gap < PID_GAP:
                self._gap_floor = min(PID_GAP, self._gap_floor + 0.005)
            self._gap, self._good = PID_GAP, 0

    def _stamp_rate(self, data):
        """Fuelling readings per second, so the page shows it is live."""
        if data.get("pid") in (None, 0x1D):
            now = time.monotonic()
            if self._last_fuel is not None and now > self._last_fuel:
                hz = 1.0 / (now - self._last_fuel)
                self._hz = hz if self._hz is None else \
                    self._hz + 0.2 * (hz - self._hz)
            self._last_fuel = now
        if self._hz is not None:
            data["sample_hz"] = round(self._hz, 1)

    @staticmethod
    def _derive(out):
        """Boost, fuel flow, economy, AFR, lambda, VE and active limiter."""
        mapb = out.get("map_pressure")
        atm = out.get("atm_pressure")
        if mapb is not None and atm is not None:
            out["boost_bar"] = round(mapb - atm, 3)

        rpm = out.get("rpm") or 0
        inj = out.get("inj_qty") or 0
        spd = out.get("speed") or 0
        air = out.get("air_mass_maf") or 0

        # Always present, so a value from an earlier reading never lingers
        for name in ("afr", "lambda", "fuel_lph", "fuel_econ",
                     "fuel_econ_unit", "ve"):
            out[name] = None
        out.setdefault("boost_bar", None)
        # The ECU's MAP air mass is what a full cylinder would hold, so the
        # share the MAF saw go in is volumetric efficiency. Same reply again.
        full = out.get("air_mass_map") or 0
        if full > 0 and air > 0:
            out["ve"] = round(100.0 * air / full, 1)
        out["limiter"] = active_limiter(
            out.get("inj_qty_raw"), out.get("driver_demand_raw"),
            out.get("torque_limit_raw"), out.get("smoke_limit_raw"),
            out.get("idle_demand_raw"))

        if rpm > 0 and inj > 0:
            # litres/hour = mg/stroke x rpm x cylinders x 60
            #               / (2 strokes x 1000 mg/g x density g/L)
            lph = (inj * rpm * TD5_CYLINDERS * 60.0) / (2 * 1000.0 * DIESEL_DENSITY)
            out["fuel_lph"] = round(lph, 2)
            if spd > 2 and lph > 0:
                mph = spd / 1.60934
                out["fuel_econ"] = round(mph / (lph / UK_GALLON), 1)
                out["fuel_econ_unit"] = "MPG"
            else:
                out["fuel_econ"] = round(lph, 2)
                out["fuel_econ_unit"] = "L/hr"

            if air > 0:
                # both from the same 0x1D reply, so they match in time
                out["afr"] = round(min(200.0, air / inj), 1)
                out["lambda"] = round(min(15.0, air / inj / STOICH_AFR), 2)

    # ---- transaction ----------------------------------------------------
    def _get(self, pid):
        req = bytearray(pid.request)
        req[-1] = _checksum(req)
        if pid is not INIT_FRAME:
            self._sleep(self._last_rx + self._gap - time.monotonic())
        # Anything still waiting belongs to an earlier request. Left there it
        # would shift this reply and every one after it, for good.
        self._uart.purge_rx_buffer()
        self._uart.write_data(req)
        raw = self._read_frame(len(req), pid.response_len)
        self._last_rx = time.monotonic()
        resp = raw[len(req):]          # strip the ECU's echo of our request
        self._refused = len(resp) > 2 and resp[1] == 0x7F
        if len(resp) > 1 and resp[-1] == _checksum(resp) and resp[1] != 0x7F:
            return resp
        self._note_fault(req, raw, resp)
        return None

    def _note_fault(self, req, raw, resp):
        """Keep, and log once, what came back in place of a good reply."""
        sent = " ".join("%02X" % b for b in req)
        got = " ".join("%02X" % b for b in resp)
        if self._refused:
            text = "%s refused: %s" % (sent, got)
        elif resp:
            text = "%s bad reply: %s" % (sent, got)
        elif raw:
            text = "%s no reply" % sent
        else:
            text = "%s silence, not even an echo" % sent
        if text != self.fault:
            print("[comms] %s" % text)
        self.fault = text

    def _read_frame(self, skip, expected):
        """
        Our echo (skip bytes), then one whole reply. The reply says how long
        it is, so one longer or shorter than expected cannot upset the next.
        """
        buf = bytearray()
        start = time.monotonic()
        while True:
            want = skip + 1
            if len(buf) > skip:
                size = buf[skip]
                if size == 0:
                    want = skip + 2
                    if len(buf) > skip + 1:
                        want = skip + buf[skip + 1] + 3
                elif size < 0x40:
                    want = skip + size + 2
                else:
                    want = skip + expected
                if len(buf) >= want:
                    return buf
            buf += self._uart.read_data(want - len(buf))
            if time.monotonic() - start > READ_TIMEOUT:
                return buf
            time.sleep(0.002)

    def _read(self, size):
        """Plain read of size bytes. Used by ecu-test.py."""
        buf = bytearray()
        start = time.monotonic()
        while len(buf) < size:
            buf += self._uart.read_data(size - len(buf))
            if time.monotonic() - start > READ_TIMEOUT:
                break
            time.sleep(0.002)
        return buf

    @staticmethod
    def _key(seed):
        """TD5 security access LFSR (from pyTD5Tester)."""
        count = ((seed >> 0xC & 0x8) + (seed >> 0x5 & 0x4) +
                 (seed >> 0x3 & 0x2) + (seed & 0x1)) + 1
        for _ in range(count):
            tap = ((seed >> 1) + (seed >> 2) + (seed >> 8) + (seed >> 9)) & 1
            tmp = (seed >> 1) | (tap << 0xF)
            seed = (tmp & ~1) if ((seed >> 3 & 1) and (seed >> 0xD & 1)) else (tmp | 1)
        return seed >> 8, seed & 0xFF

    # ---- demo -----------------------------------------------------------
    def _demo(self):
        print("[comms] demo mode running")
        t0 = time.monotonic()
        maps = load_active()[1]
        truck, last = DemoTruck(), t0
        while not self._stop.is_set():
            if self._maps_due:
                self._maps_due = False
                self._tell(None, "Connect to the ECU first")
            t = time.monotonic() - t0
            # slow sweep that dwells at both ends so the redline flash shows
            s = math.sin(t * 0.22)
            shaped = math.copysign(abs(s) ** 0.55, s)
            rpm = int(600 + 3800 * (0.5 + 0.5 * shaped))
            spd = int(abs(math.sin(t * 0.08)) * 120)
            pedal = int(abs(math.sin(t * 0.30)) * 10000)
            maf_raw = int(rpm * 0.7 + abs(math.sin(t * 0.07)) * 200)
            atm = 1.013
            boost = abs(math.sin(t * 0.5)) * 0.45 - 0.05
            now, step = time.monotonic(), 0.0
            step, last = min(0.2, now - last), now
            if self.focus == "dyno":        # something to practise a run on
                for _ in range(5):
                    truck.step(step / 5)
                rpm, spd, pedal = int(truck.rpm), int(truck.kmh), truck.pedal
                boost = 0.02 if pedal < 5000 else min(1.2, (rpm - 1200) / 900.0)

            out = {
                "rpm": rpm, "rpm_raw": rpm,
                "speed": spd, "speed_raw": spd,
                "battery": round(13.2 + math.sin(t * 0.4) * 0.4, 2),
                "battery_raw": int((13.2 + math.sin(t * 0.4) * 0.4) * 1000),
                "coolant_temp": round(82 + math.sin(t * 0.07) * 10, 1),
                "coolant_temp_raw": int((82 + math.sin(t * 0.07) * 10 + 273.2) * 10),
                "air_temp": round(18 + math.sin(t * 0.05) * 6, 1),
                "air_temp_raw": int((18 + math.sin(t * 0.05) * 6 + 273.2) * 10),
                "fuel_temp": round(32 + math.sin(t * 0.06) * 4, 1),
                "fuel_temp_raw": int((32 + math.sin(t * 0.06) * 4 + 273.2) * 10),
                "map_pressure": round(atm + boost, 4),
                "map_pressure_raw": int((atm + boost) * 10000),
                "atm_pressure": atm, "atm_pressure_raw": int(atm * 10000),
                "maf": round(maf_raw / 10.0, 1), "maf_raw": maf_raw,
            }
            out.update(simulated_fuelling(rpm, pedal, atm + boost,
                                          out["air_temp"], self.sim_maps or maps))
            self._derive(out)
            self._stamp_rate(out)
            self._data_cb(out)
            time.sleep(0.05)

    def _sleep(self, seconds):
        end = time.monotonic() + seconds
        while not self._stop.is_set():
            left = end - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(0.005, left))
