"""
csv_logger.py — records sensor data to a CSV file on demand.

Recording is started and stopped from the dashboard's RECORD button
rather than happening automatically, so you choose where the file goes
and what it is called.

The first column, time_s, is a stopwatch: seconds since RECORD was pressed,
with no date or clock time. Then come every scaled value, every raw integer
and the derived figures. The file is flushed after
every write, so pulling the stick or losing power costs at most one row.
"""

import csv
import os
import re
import shutil
import threading
import time
from datetime import datetime

LOG_INTERVAL = 0.5          # seconds between rows

# Where the udev rule mounts a stick on Raspberry Pi OS Lite
PREFERRED_MOUNT = "/media/td5usb"
SEARCH_ROOTS = ["/media", "/mnt", "/run/media"]

LOCAL_DIR = os.path.join(os.path.expanduser("~"), "td5_logs")


def _free_mb(path):
    try:
        return shutil.disk_usage(path).free // (1024 * 1024)
    except OSError:
        return 0


def list_drives():
    """
    Everywhere a log could be written, newest-looking first.

    Always includes the Pi's own storage so recording works with no
    stick present.
    """
    drives = []
    seen = set()

    def add(path, label, kind):
        real = os.path.realpath(path)
        if real in seen or not os.path.isdir(path):
            return
        if not os.access(path, os.W_OK):
            return
        seen.add(real)
        drives.append({
            "path": path,
            "label": label,
            "kind": kind,
            "free_mb": _free_mb(path),
        })

    # USB sticks first - that is normally what you want
    if os.path.ismount(PREFERRED_MOUNT):
        add(PREFERRED_MOUNT, "USB stick", "usb")

    for root in SEARCH_ROOTS:
        if not os.path.isdir(root):
            continue
        try:
            entries = sorted(os.listdir(root))
        except OSError:
            continue
        for entry in entries:
            path = os.path.join(root, entry)
            if os.path.ismount(path):
                add(path, "USB  %s" % entry, "usb")
            elif os.path.isdir(path):
                try:
                    for sub in sorted(os.listdir(path)):
                        spath = os.path.join(path, sub)
                        if os.path.ismount(spath):
                            add(spath, "USB  %s" % sub, "usb")
                except OSError:
                    pass

    # The Pi's own card, created on demand
    try:
        os.makedirs(LOCAL_DIR, exist_ok=True)
    except OSError:
        pass
    add(LOCAL_DIR, "Pi internal storage", "local")

    return drives


def safe_filename(name):
    """Make a user-typed name safe, and ensure it ends in .csv"""
    name = (name or "").strip()
    if not name:
        name = datetime.now().strftime("log_%Y-%m-%d_%H-%M-%S")
    name = re.sub(r"[^A-Za-z0-9 ._-]", "", name).strip()
    if not name:
        name = datetime.now().strftime("log_%Y-%m-%d_%H-%M-%S")
    if not name.lower().endswith(".csv"):
        name += ".csv"
    return name


class CSVLogger:
    """
    Buffers the latest reading and writes a row every LOG_INTERVAL
    while recording. Start and stop are driven by the dashboard.
    """

    def __init__(self, sensor_names, extra_names=()):
        self._names = list(sensor_names)
        self._extra = list(extra_names)
        self._lock = threading.Lock()
        self._io = threading.RLock()    # the file, shared by UI and worker
        self._pending = None

        self._fh = None
        self._writer = None
        self._path = None
        self._rows = 0
        self._t0 = 0.0
        self._error = None

        self._stop = threading.Event()
        threading.Thread(target=self._run, daemon=True).start()

    # ---- state ----------------------------------------------------------
    @property
    def recording(self):
        return self._fh is not None

    @property
    def rows(self):
        return self._rows

    @property
    def path(self):
        return self._path

    @property
    def filename(self):
        return os.path.basename(self._path) if self._path else ""

    @property
    def error(self):
        return self._error

    @property
    def elapsed(self):
        return time.monotonic() - self._t0 if self.recording else 0.0

    # ---- control --------------------------------------------------------
    def start(self, directory, filename):
        """Begin recording. Returns True on success."""
        self.stop()
        self._error = None
        name = safe_filename(filename)
        path = os.path.join(directory, name)

        # never silently overwrite an existing log
        if os.path.exists(path):
            stem, ext = os.path.splitext(name)
            path = os.path.join(
                directory, "%s_%s%s" % (stem, datetime.now().strftime("%H%M%S"), ext))

        try:
            fh = open(path, "w", newline="", buffering=1)
            writer = csv.writer(fh)
            writer.writerow(["time_s"]
                            + self._names
                            + [n + "_raw" for n in self._names]
                            + self._extra)
            fh.flush()
        except OSError as exc:
            self._error = str(exc)
            print("[csv] cannot start: %s" % exc)
            return False

        with self._io:
            self._writer = writer
            self._path = path
            self._rows = 0
            self._t0 = time.monotonic()     # the stopwatch starts here
            self._fh = fh
        print("[csv] recording to %s" % path)
        return True

    def stop(self):
        """Finish the current recording. Safe to call when not recording."""
        with self._io:
            if self._fh is None:
                return
            try:
                self._fh.flush()
                os.fsync(self._fh.fileno())
                self._fh.close()
                print("[csv] saved %s (%d rows)" % (self._path, self._rows))
            except OSError as exc:
                print("[csv] error closing: %s" % exc)
            self._fh = None
            self._writer = None

    def shutdown(self):
        self._stop.set()
        self.stop()

    # ---- data -----------------------------------------------------------
    def update(self, data):
        """Called from the comms thread with every fresh reading."""
        with self._lock:
            self._pending = dict(data)

    # ---- worker ---------------------------------------------------------
    def _run(self):
        last = 0.0
        while not self._stop.is_set():
            now = time.monotonic()
            if self._fh and self._pending and now - last >= LOG_INTERVAL:
                with self._lock:
                    data = dict(self._pending)
                self._write(data)
                last = now
            time.sleep(0.05)

    def _write(self, data):
        with self._io:
            if self._fh is not None:        # may have been stopped just now
                self._write_row(data)

    def _write_row(self, data):
        try:
            row = (["%.3f" % (time.monotonic() - self._t0)]
                   + [data.get(n, "") for n in self._names]
                   + [data.get(n + "_raw", "") for n in self._names]
                   + [data.get(n, "") for n in self._extra])
            self._writer.writerow(row)
            self._fh.flush()
            self._rows += 1
        except (OSError, ValueError) as exc:
            self._error = str(exc)
            print("[csv] write failed: %s" % exc)
            self.stop()
