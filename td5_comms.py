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

from sensor_config import load_sensors, group_by_pid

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
PID_GAP = 0.050          # 50 ms between requests (spec minimum ~29 ms)
READ_TIMEOUT = 0.080     # 80 ms to receive one response
SLOW_EVERY = 5           # slow PIDs polled every Nth fast cycle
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
PID_LEN = {0x09: 6, 0x0D: 5, 0x10: 8, 0x1A: 20, 0x1C: 12, 0x1D: 22, 0x23: 8}
DEFAULT_LEN = 8

# PIDs polled every cycle; everything else every SLOW_EVERY cycles
FAST_PIDS = {0x09, 0x0D, 0x1C, 0x1D}

TD5_CYLINDERS = 5
DIESEL_DENSITY = 832.0     # g/L
UK_GALLON = 4.54609        # litres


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
        self._cycle = 0
        self._slow_cache = {}

        self.sensors = load_sensors()
        self.pid_groups = group_by_pid(self.sensors)
        print("[comms] %d sensors across %d PIDs"
              % (len(self.sensors), len(self.pid_groups)))

    # ---- lifecycle ------------------------------------------------------
    def stop(self):
        self._stop.set()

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
            self._slow_cache = {}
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

            if not self._open():
                self._sleep(5)
                continue
            if not self._fast_init():
                self._close()
                self._sleep(RETRY_GAP)
                continue

            self._state_cb(ConnectionState.CONNECTED)
            self._slow_cache = {}
            self._cycle = 0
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
        fails = 0
        while not self._stop.is_set():
            data = self._poll_once()
            if data:
                self._data_cb(data)
                fails = 0
                self._cycle += 1
            else:
                fails += 1
                if fails > 10:
                    print("[comms] too many failures - reconnecting")
                    return

    def _poll_once(self):
        out = {}
        slow_turn = (self._cycle % SLOW_EVERY == 0)
        try:
            for pid_int, defs in self.pid_groups.items():
                if pid_int not in FAST_PIDS and not slow_turn:
                    continue
                resp = self._get(_request_for(pid_int))
                if not resp:
                    continue
                for sd in defs:
                    val, raw = sd.apply(resp)
                    out[sd.name] = val
                    out[sd.name + "_raw"] = raw
                    if pid_int not in FAST_PIDS:
                        self._slow_cache[sd.name] = val
                        self._slow_cache[sd.name + "_raw"] = raw

            for k, v in self._slow_cache.items():
                out.setdefault(k, v)

            self._derive(out)
        except Exception as exc:
            print("[comms] poll error: %s" % exc)
        return out

    @staticmethod
    def _derive(out):
        """Boost, fuel economy and AFR from the raw channels."""
        mapb = out.get("map_pressure")
        atm = out.get("atm_pressure")
        if mapb is not None and atm is not None:
            out["boost_bar"] = round(mapb - atm, 3)

        rpm = out.get("rpm") or 0
        inj = out.get("inj_qty") or 0
        spd = out.get("speed") or 0
        maf = out.get("maf") or 0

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

            if maf > 0:
                # airmass mg/stroke = (MAF_raw x 33333) / (rpm x cylinders)
                raw_maf = out.get("maf_raw") or (maf * 10)
                airmass = (raw_maf * 33333.0) / (rpm * TD5_CYLINDERS)
                out["afr"] = round(min(200.0, max(5.0, (airmass / 10.0) / inj)), 1)

    # ---- transaction ----------------------------------------------------
    def _get(self, pid):
        req = bytearray(pid.request)
        req[-1] = _checksum(req)
        if pid is not INIT_FRAME:
            self._sleep(PID_GAP)
        self._uart.write_data(req)
        raw = self._read(pid.response_len + len(req))
        resp = raw[len(req):]          # strip the ECU's echo of our request
        if len(resp) > 1 and resp[-1] == _checksum(resp) and resp[1] != 0x7F:
            return resp
        return None

    def _read(self, size):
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
        while not self._stop.is_set():
            t = time.monotonic() - t0
            # slow sweep that dwells at both ends so the redline flash shows
            s = math.sin(t * 0.22)
            shaped = math.copysign(abs(s) ** 0.55, s)
            rpm = int(600 + 3800 * (0.5 + 0.5 * shaped))
            spd = int(abs(math.sin(t * 0.08)) * 120)
            inj = abs(math.sin(t * 0.30)) * 35 + 3
            maf_raw = int(rpm * 0.7 + abs(math.sin(t * 0.07)) * 200)
            atm = 1.013
            boost = abs(math.sin(t * 0.5)) * 0.45 - 0.05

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
                "inj_qty": round(inj, 2), "inj_qty_raw": int(inj * 100),
            }
            self._derive(out)
            self._data_cb(out)
            time.sleep(0.05)

    def _sleep(self, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if self._stop.is_set():
                return
            time.sleep(0.005)
