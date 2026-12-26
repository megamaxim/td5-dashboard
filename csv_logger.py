"""
csv_logger.py — logs every reading to a CSV file on a USB stick.

The stick must be formatted FAT32 (or exFAT if exfat-fuse is installed).
Bookworm auto-mounts removable media under /media/<user>/<LABEL>.
Logging starts the moment a stick appears and stops when it is pulled.

Each row carries the timestamp, elapsed seconds, every scaled value and
every raw integer, so the file is enough on its own to work out formulas.
"""

import csv
import os
import threading
import time
from datetime import datetime

LOG_INTERVAL = 0.5          # seconds between rows

# /media/td5usb is where the installer's udev rule mounts a stick on
# Raspberry Pi OS Lite. The rest cover desktop images and manual mounts.
PREFERRED_MOUNT = "/media/td5usb"
SEARCH_ROOTS = ["/media", "/mnt", "/run/media"]


def find_usb_mount():
    """First removable mount point we can write to, else None."""
    if os.path.ismount(PREFERRED_MOUNT) and os.access(PREFERRED_MOUNT, os.W_OK):
        return PREFERRED_MOUNT
    for root in SEARCH_ROOTS:
        if not os.path.isdir(root):
            continue
        for entry in sorted(os.listdir(root)):
            path = os.path.join(root, entry)
            if os.path.ismount(path) and os.access(path, os.W_OK):
                return path
            # Bookworm nests one level: /media/<user>/<LABEL>
            if os.path.isdir(path):
                for sub in sorted(os.listdir(path)):
                    spath = os.path.join(path, sub)
                    if os.path.ismount(spath) and os.access(spath, os.W_OK):
                        return spath
    return None


class CSVLogger:
    def __init__(self, sensor_names, extra_names=()):
        self._names = list(sensor_names)
        self._extra = list(extra_names)
        self._lock = threading.Lock()
        self._pending = None
        self._usb = None
        self._path = None
        self._fh = None
        self._writer = None
        self._rows = 0
        self._t0 = time.monotonic()
        self._stop = threading.Event()
        threading.Thread(target=self._run, daemon=True).start()

    # ---- public ---------------------------------------------------------
    def update(self, data):
        with self._lock:
            self._pending = dict(data)

    def stop(self):
        self._stop.set()
        self._close()

    @property
    def usb_present(self):
        return self._usb is not None

    @property
    def active(self):
        return self._fh is not None

    @property
    def rows(self):
        return self._rows

    @property
    def filename(self):
        return os.path.basename(self._path) if self._path else ""

    # ---- worker ---------------------------------------------------------
    def _run(self):
        last = 0.0
        while not self._stop.is_set():
            usb = find_usb_mount()
            if usb != self._usb:
                self._usb = usb
                if usb:
                    print("[csv] USB found at %s" % usb)
                    self._open(usb)
                else:
                    print("[csv] USB removed")
                    self._close()

            now = time.monotonic()
            if self._fh and self._pending and now - last >= LOG_INTERVAL:
                with self._lock:
                    data = dict(self._pending)
                self._write(data)
                last = now
            time.sleep(0.1)

    def _open(self, usb):
        self._close()
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        self._path = os.path.join(usb, "td5_log_%s.csv" % stamp)
        try:
            self._fh = open(self._path, "w", newline="", buffering=1)
            self._writer = csv.writer(self._fh)
            header = (["timestamp", "elapsed_s"]
                      + self._names
                      + [n + "_raw" for n in self._names]
                      + self._extra)
            self._writer.writerow(header)
            self._fh.flush()
            self._t0 = time.monotonic()
            self._rows = 0
            print("[csv] logging to %s" % self._path)
        except Exception as exc:
            print("[csv] cannot open file: %s" % exc)
            self._fh = None

    def _close(self):
        if self._fh:
            try:
                self._fh.close()
            except Exception:
                pass
        self._fh = None
        self._writer = None

    def _write(self, data):
        try:
            row = ([datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
                    round(time.monotonic() - self._t0, 3)]
                   + [data.get(n, "") for n in self._names]
                   + [data.get(n + "_raw", "") for n in self._names]
                   + [data.get(n, "") for n in self._extra])
            self._writer.writerow(row)
            self._fh.flush()
            self._rows += 1
        except Exception as exc:
            print("[csv] write failed: %s" % exc)
            self._close()
