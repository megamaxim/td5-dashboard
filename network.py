"""
network.py — WiFi control through NetworkManager.

Wraps nmcli so the dashboard can show the current connection and join a
network from the touchscreen. That matters because of a chicken-and-egg
problem: away from home you need SSH to add a network, but you cannot
SSH until the Pi is on one. The screen is the only way in.

Connection changes need root, so install.sh adds a sudoers rule scoped
to the nmcli binary alone.
"""

import os
import subprocess

NMCLI = "/usr/bin/nmcli"
IFACE = os.environ.get("TD5_WIFI_IFACE", "wlan0")


def _run(args, timeout=20, root=False):
    cmd = (["sudo", "-n", NMCLI] if root else [NMCLI]) + args
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return res.returncode, res.stdout.strip(), res.stderr.strip()
    except subprocess.TimeoutExpired:
        return 124, "", "timed out"
    except OSError as exc:
        return 1, "", str(exc)


def available():
    return os.path.exists(NMCLI)


def status():
    """Current connection: ssid, ip, signal, plus every address we hold."""
    info = {"ssid": None, "ip": None, "signal": None,
            "state": "unknown", "addresses": []}

    rc, out, _ = _run(["-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device"])
    if rc == 0:
        for line in out.splitlines():
            parts = line.split(":")
            if len(parts) >= 4 and parts[1] == "wifi":
                info["state"] = parts[2]
                if parts[3] and parts[3] != "--":
                    info["ssid"] = parts[3]
                break

    rc, out, _ = _run(["-t", "-f", "IP4.ADDRESS", "device", "show", IFACE])
    if rc == 0:
        for line in out.splitlines():
            if ":" in line:
                addr = line.split(":", 1)[1].strip()
                if addr and addr != "--":
                    info["addresses"].append(addr.split("/")[0])
    if info["addresses"]:
        info["ip"] = info["addresses"][0]

    if info["ssid"]:
        rc, out, _ = _run(["-t", "-f", "IN-USE,SIGNAL", "device", "wifi", "list"])
        if rc == 0:
            for line in out.splitlines():
                if line.startswith("*"):
                    try:
                        info["signal"] = int(line.split(":")[1])
                    except (IndexError, ValueError):
                        pass
                    break
    return info


def saved_networks():
    rc, out, _ = _run(["-t", "-f", "NAME,TYPE", "connection", "show"])
    if rc != 0:
        return []
    return [l.split(":")[0] for l in out.splitlines()
            if l.endswith(":802-11-wireless") or ":wifi" in l]


def scan(rescan=False):
    """
    Networks in range, strongest first, one entry per SSID.
    Each: ssid, signal, secure, saved, active.
    """
    if rescan:
        _run(["device", "wifi", "rescan"], timeout=25, root=True)

    rc, out, _ = _run(["-t", "-f", "IN-USE,SSID,SIGNAL,SECURITY",
                       "device", "wifi", "list"], timeout=25)
    if rc != 0:
        return []

    known = set(saved_networks())
    best = {}
    for line in out.splitlines():
        # SSIDs may contain ':' escaped as '\:' - split on unescaped ones
        parts, buf, esc = [], "", False
        for ch in line:
            if esc:
                buf += ch
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == ":":
                parts.append(buf)
                buf = ""
            else:
                buf += ch
        parts.append(buf)
        if len(parts) < 4:
            continue

        in_use, ssid, signal, security = parts[0], parts[1], parts[2], parts[3]
        if not ssid:
            continue
        try:
            signal = int(signal)
        except ValueError:
            signal = 0
        entry = {
            "ssid": ssid,
            "signal": signal,
            "secure": security not in ("", "--"),
            "saved": ssid in known,
            "active": in_use.strip() == "*",
        }
        if ssid not in best or signal > best[ssid]["signal"]:
            best[ssid] = entry

    return sorted(best.values(), key=lambda e: (-e["active"], -e["signal"]))


def connect_saved(ssid):
    rc, out, err = _run(["connection", "up", ssid], timeout=45, root=True)
    return (rc == 0), (err or out or "connected")


def connect_new(ssid, password):
    """Join a network, saving it so it reconnects by itself later."""
    args = ["device", "wifi", "connect", ssid]
    if password:
        args += ["password", password]
    args += ["ifname", IFACE]
    rc, out, err = _run(args, timeout=60, root=True)
    if rc == 0:
        return True, out or "connected"
    # a stale profile with a wrong password blocks a retry, so clear it
    if "Secrets were required" in err or "no secrets" in err.lower():
        _run(["connection", "delete", ssid], root=True)
    return False, (err or "failed").splitlines()[-1][:90]


def forget(ssid):
    rc, out, err = _run(["connection", "delete", ssid], root=True)
    return (rc == 0), (err or out)
