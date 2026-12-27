#!/usr/bin/env python3
"""
ecu-test.py — find out why the ECU will not talk.

    ./venv/bin/python ecu-test.py

Checks the cable, then performs the fast-init by hand and prints every
byte sent and received. Silence and a refusal look identical from the
dashboard; here they do not.

    --loop     keep retrying until Ctrl+C
    --pid 1A   send one PID after connecting and dump the reply
"""

import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import td5_comms as T                                     # noqa: E402


def hx(data):
    return " ".join("%02X" % b for b in data) if data else "(nothing)"


def check_cable():
    print("=" * 62)
    print(" CABLE")
    print("=" * 62)

    ok = True
    try:
        out = subprocess.run(["lsusb"], capture_output=True, text=True,
                             timeout=5).stdout
    except Exception as exc:
        print("  lsusb failed: %s" % exc)
        out = ""

    ftdi = [l for l in out.splitlines() if "0403:" in l]
    clone = [l for l in out.splitlines()
             if "1a86:" in l or "067b:" in l or "10c4:" in l]

    if ftdi:
        for line in ftdi:
            print("  FTDI found: %s" % line.strip())
    elif clone:
        print("  A CLONE chip is plugged in, not FTDI:")
        for line in clone:
            print("    %s" % line.strip())
        print("  These cannot bit-bang the K-line. A genuine FT232R is needed.")
        ok = False
    else:
        print("  No FTDI device. Is the cable plugged into the Pi?")
        ok = False

    try:
        mods = subprocess.run(["lsmod"], capture_output=True, text=True,
                              timeout=5).stdout
        if "ftdi_sio" in mods:
            print("  WARNING: the ftdi_sio kernel module is loaded and will")
            print("           hold the cable so pyftdi cannot open it.")
            print("           Fix:  sudo rmmod ftdi_sio")
            ok = False
        else:
            print("  ftdi_sio not loaded - good, pyftdi can claim the cable")
    except Exception:
        pass

    if not T.FTDI_AVAILABLE:
        print("  pyftdi is not installed in this environment")
        ok = False

    return ok


def try_init(verbose=True):
    print()
    print("=" * 62)
    print(" FAST INIT")
    print("=" * 62)

    comms = T.TD5Comms(lambda d: None, lambda s: None, connect_timeout=1)

    if not comms._open():
        print("  Could not open the FTDI device.")
        print("  Usually ftdi_sio holding it, or missing permissions.")
        return False

    print("  FTDI opened, 10400 baud 8N1")

    # Reproduce _fast_init with the bytes shown
    from pyftdi.ftdi import Ftdi
    bang, reset = Ftdi.BitMode(0x01), Ftdi.BitMode(0x00)

    frames = [("init frame", T.INIT_FRAME),
              ("start diagnostics", T.START_DIAG),
              ("request seed", T.REQ_SEED)]

    for attempt in range(1, 4):
        print()
        print("  --- attempt %d ---" % attempt)
        try:
            comms._uart.set_bitmode(0x01, bang)
            comms._uart.write_data(T.HI); time.sleep(0.500)
            comms._uart.write_data(T.LO); time.sleep(0.0245)
            comms._uart.write_data(T.HI); time.sleep(0.0245)
            comms._uart.set_bitmode(0x00, reset)
            comms._uart.purge_buffers()
            print("  wake-up pulse sent (500ms high, 25ms low, 25ms high)")
        except Exception as exc:
            print("  bit-bang failed: %s" % exc)
            comms._close()
            return False

        seed_resp = None
        for label, pid in frames:
            req = bytearray(pid.request)
            req[-1] = T._checksum(req)
            if pid is not T.INIT_FRAME:
                time.sleep(T.PID_GAP)
            comms._uart.write_data(req)
            raw = comms._read(pid.response_len + len(req))
            echo, resp = raw[:len(req)], raw[len(req):]

            print("    %-20s tx %s" % (label, hx(req)))
            print("    %-20s echo %s" % ("", hx(echo)))
            print("    %-20s rx %s" % ("", hx(resp)))

            if not raw:
                print("      -> total silence on the K-line")
                break
            if not resp:
                print("      -> our own bytes echoed back, but no reply")
                break
            if resp[-1] != T._checksum(resp):
                print("      -> checksum mismatch (got %02X want %02X)"
                      % (resp[-1], T._checksum(resp)))
                break
            if resp[1] == 0x7F:
                print("      -> ECU refused this request (negative response)")
                break
            if label == "request seed":
                seed_resp = resp

        if seed_resp and len(seed_resp) >= 5:
            seed = seed_resp[3] << 8 | seed_resp[4]
            hi, lo = comms._key(seed)
            kr = bytearray(T.KEY_RETURN.request)
            kr[3], kr[4] = hi, lo
            kr[-1] = T._checksum(kr)
            print("    seed %04X -> key %02X%02X" % (seed, hi, lo))
            time.sleep(T.PID_GAP)
            comms._uart.write_data(kr)
            raw = comms._read(T.KEY_RETURN.response_len + len(kr))
            resp = raw[len(kr):]
            print("    %-20s tx %s" % ("key return", hx(kr)))
            print("    %-20s rx %s" % ("", hx(resp)))
            if resp and resp[-1] == T._checksum(resp) and resp[1] != 0x7F:
                print()
                print("  CONNECTED - the ECU accepted the key")
                comms._close()
                return True
            print("      -> key rejected")

        time.sleep(1.0)

    comms._close()
    return False


def diagnose():
    print()
    print("=" * 62)
    print(" WHAT TO CHECK")
    print("=" * 62)
    print("""
  Total silence, no echo at all
      The cable is not reaching the K-line. Check the OBD plug is
      fully seated, and that this cable is wired for K-line on pin 7
      (some cheap ones only wire CAN).

  Our bytes echo back but the ECU never replies
      The K-line is connected - you are seeing your own transmission
      on the shared wire - but nothing is answering. Almost always
      the ignition. The TD5 ECU is unpowered until the key is at
      position II. The engine does not need to be running.

  Checksum mismatches or garbage
      Baud rate or a noisy connection. Check the cable is not run
      beside the ignition leads, and try a different USB port.

  Negative response (7F)
      The ECU is alive and talking, but rejected that request. The
      init sequence may need adjusting for your ECU revision - send
      me this output and I will look at it.
""")


if __name__ == "__main__":
    loop = "--loop" in sys.argv
    if not check_cable():
        print()
        print("Fix the above first - the init cannot work until then.")
        sys.exit(1)

    try:
        while True:
            if try_init():
                sys.exit(0)
            diagnose()
            if not loop:
                sys.exit(1)
            print("retrying in 3s, Ctrl+C to stop")
            time.sleep(3)
    except KeyboardInterrupt:
        print("\nstopped")
