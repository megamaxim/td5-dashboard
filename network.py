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


def profile_exists(ssid):
    rc, out, _ = _run(["-t", "-f", "NAME", "connection", "show"])
    return rc == 0 and ssid in out.splitlines()


def connect_new(ssid, password, priority=None, hidden=False):
    """
    Join a network and keep it.

    The profile is built explicitly instead of letting
    'nmcli device wifi connect' create one as a side effect. That matters:
    done the other way the saved profile depended on how the join went, so
    a network could be joined and then not be there next time.

    Everything that makes it persistent - autoconnect, unlimited retries,
    priority - is written into the profile BEFORE it is activated, so the
    network is remembered whether or not the first attempt succeeds.

    A profile is only deleted if activation failed AND this call created
    it. An already-saved network is never destroyed by a failed attempt,
    which previously meant one mistyped character lost the whole entry.
    """
    existed = profile_exists(ssid)

    if existed:
        if password:
            _run(["connection", "modify", ssid,
                  "wifi-sec.key-mgmt", "wpa-psk",
                  "wifi-sec.psk", password], root=True)
    else:
        args = ["connection", "add", "type", "wifi",
                "con-name", ssid, "ifname", IFACE, "ssid", ssid,
                "connection.autoconnect", "yes",
                "connection.autoconnect-retries", "0"]
        if hidden:
            args += ["802-11-wireless.hidden", "yes"]
        if password:
            args += ["wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password]
        rc, _, err = _run(args, timeout=30, root=True)
        if rc != 0:
            return False, (err or "could not save network").splitlines()[-1][:90]

    if priority is None:
        priority = _next_priority()
    _run(["connection", "modify", ssid,
          "connection.autoconnect", "yes",
          "connection.autoconnect-retries", "0",
          "connection.autoconnect-priority", str(priority)], root=True)

    rc, out, err = _run(["connection", "up", ssid], timeout=60, root=True)
    if rc == 0:
        return True, "connected and saved"

    detail = (err or out or "failed").splitlines()[-1][:90]
    if "secrets" in detail.lower():
        detail = "wrong password"

    if not existed:
        # clean up only the profile this call created
        _run(["connection", "delete", ssid], root=True)
    return False, detail


def _next_priority():
    """One above the highest priority already in use, capped sensibly."""
    rc, out, _ = _run(["-t", "-f", "NAME,TYPE,AUTOCONNECT-PRIORITY",
                       "connection", "show"])
    highest = 0
    if rc == 0:
        for line in out.splitlines():
            parts = line.rsplit(":", 2)
            if len(parts) == 3 and ("wireless" in parts[1] or parts[1] == "wifi"):
                try:
                    highest = max(highest, int(parts[2]))
                except ValueError:
                    pass
    return min(highest + 10, 999)


def set_priority(ssid, priority):
    rc, out, err = _run(["connection", "modify", ssid,
                         "connection.autoconnect-priority", str(priority)],
                        root=True)
    return (rc == 0), (err or out)


def saved_details():
    """Saved wifi profiles with their priorities, most preferred first."""
    rc, out, _ = _run(["-t", "-f", "NAME,TYPE,AUTOCONNECT,AUTOCONNECT-PRIORITY",
                       "connection", "show"])
    if rc != 0:
        return []
    rows = []
    for line in out.splitlines():
        parts = line.rsplit(":", 3)
        if len(parts) != 4:
            continue
        name, ctype, auto, prio = parts
        if "wireless" not in ctype and ctype != "wifi":
            continue
        try:
            prio = int(prio)
        except ValueError:
            prio = 0
        rows.append({"ssid": name, "auto": auto == "yes", "priority": prio})
    return sorted(rows, key=lambda r: -r["priority"])


def forget(ssid):
    rc, out, err = _run(["connection", "delete", ssid], root=True)
    return (rc == 0), (err or out)
