"""
sensor_config.py — parses sensors.cfg into sensor definitions.

Each sensor knows its PID, which response bytes to read, and a
compiled formula.  Formulas are restricted to + - * / ^ ( ) digits
and the word 'raw', so nothing unsafe can be executed.
"""

import configparser
import math
import os
import re
import shutil

_HERE = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(_HERE, "sensors.cfg")
DEFAULT_PATH = os.path.join(_HERE, "sensors.default.cfg")


def ensure_config(path=CFG_PATH, template=DEFAULT_PATH):
    """
    Create sensors.cfg from the template on first run.

    sensors.cfg holds your calibration and is deliberately NOT tracked by
    git, so 'git pull' can never overwrite or conflict with your formulas.
    """
    if os.path.exists(path):
        return path
    if os.path.exists(template):
        shutil.copyfile(template, path)
        print("[sensor_config] created %s from template" % os.path.basename(path))
    else:
        print("[sensor_config] WARNING: no %s and no template found" % path)
    return path

_SAFE = re.compile(r'^[\d\s\.\+\-\*\/\(\)\^]*(?:raw[\d\s\.\+\-\*\/\(\)\^]*)*$')


_BIG_POWER = re.compile(r'(?:\^|\*\*)\s*(\d+)')


def _compile(formula: str):
    """Compile an Excel-style formula into a callable f(raw) -> float."""
    expr = formula.strip()
    if not _SAFE.match(expr.replace("raw", "")):
        raise ValueError("unsafe formula: %r" % formula)
    # '^' becomes Python's power operator, so a formula like 9^9^9 would
    # tie the process up computing an enormous integer. Scaling never needs
    # an exponent above a handful.
    if expr.count("^") + expr.count("**") > 2:
        raise ValueError("too many powers in formula")
    for exponent in _BIG_POWER.findall(expr):
        if int(exponent) > 8:
            raise ValueError("exponent %s is too large" % exponent)
    code = compile(expr.replace("^", "**"), "<formula>", "eval")

    def run(raw):
        try:
            value = eval(code, {"__builtins__": {}}, {"raw": raw})
            # "()" gives a tuple, a root of a negative a complex number, and
            # some powers a number too big to show: none of them is a reading
            return value if math.isfinite(value) else None
        except Exception:
            return None

    return run


class SensorDef:
    __slots__ = ("name", "pid", "b0", "b1", "fn", "unit", "label",
                 "enabled", "formula_text", "signed")

    def __init__(self, name, pid, b0, b1, fn, unit, label, enabled, formula_text,
                 signed=False):
        self.name = name
        self.pid = pid
        self.b0 = b0
        self.b1 = b1
        self.fn = fn
        self.unit = unit
        self.label = label
        self.enabled = enabled
        self.formula_text = formula_text
        self.signed = signed

    def apply(self, resp):
        """Return (scaled_value, raw_int) from a PID response bytearray."""
        try:
            if self.b1 > self.b0:
                raw = 0
                if len(resp) < self.b1:
                    return None, None
                for b in resp[self.b0:self.b1]:
                    raw = (raw << 8) | b
                bits = 8 * (self.b1 - self.b0)
                if self.signed and raw >> (bits - 1):
                    raw -= 1 << bits
            else:
                raw = resp[self.b0]
        except (IndexError, TypeError):
            return None, None
        return self.fn(raw), raw


def _fix_old_inj_qty(cfg):
    """
    Releases before the PID 0x1D work read inj_qty from bytes 7,9. That
    field is the MAP-based air mass, so injection quantity, AFR and fuel
    economy were all wrong. Correct that exact setting in memory; any
    other value is your own calibration and is left alone.
    """
    if not cfg.has_section("inj_qty"):
        return
    sec = cfg["inj_qty"]
    if (int(sec.get("pid", "0"), 16) == 0x1D
            and sec.get("bytes", "").replace(" ", "") == "7,9"):
        sec["bytes"] = "9,11"
        print("[sensor_config] inj_qty: using bytes 9,11 instead of 7,9 "
              "(7,9 is air mass). Update sensors.cfg to silence this.")


def _drop_old_pedal(cfg):
    """
    An earlier release showed bytes 7,9 of PID 0x1B as pedal %. With a
    three-track pedal that is a voltage which falls as you press.
    """
    if cfg.has_section("pedal"):
        sec = cfg["pedal"]
        if (int(sec.get("pid", "0"), 16) == 0x1B
                and sec.get("bytes", "").replace(" ", "") == "7,9"
                and sec.get("formula", "").replace(" ", "") == "raw/100.0"):
            cfg.remove_section("pedal")


def load_sensors(path=CFG_PATH, template=DEFAULT_PATH):
    """
    Template first, then your sensors.cfg on top: your settings always win,
    and sensors added by a new release appear without editing anything.
    To hide one, copy its section across and set enabled = false.
    """
    ensure_config(path, template)
    cfg = configparser.ConfigParser(interpolation=None)   # "%" is a unit
    cfg.read([template, path])
    try:
        _fix_old_inj_qty(cfg)
        _drop_old_pedal(cfg)
    except ValueError:
        pass
    out = {}
    for sec in cfg.sections():
        try:
            enabled = cfg.get(sec, "enabled", fallback="true").strip().lower() == "true"
            pid = int(cfg.get(sec, "pid"), 16)
            b0, b1 = [int(x) for x in cfg.get(sec, "bytes").split(",")]
            ftext = cfg.get(sec, "formula", fallback="raw").strip()
            out[sec] = SensorDef(
                name=sec, pid=pid, b0=b0, b1=b1,
                fn=_compile(ftext),
                unit=cfg.get(sec, "unit", fallback=""),
                label=cfg.get(sec, "label", fallback=sec),
                enabled=enabled,
                formula_text=ftext,
                signed=cfg.get(sec, "signed", fallback="false").strip().lower() == "true",
            )
        except Exception as exc:
            print("[sensor_config] skipping [%s]: %s" % (sec, exc))
    print("[sensor_config] loaded %d sensors" % len(out))
    return out


def _template_section(name, template=DEFAULT_PATH):
    """The lines of one section of sensors.default.cfg."""
    out = []
    try:
        with open(template) as fh:
            for line in fh:
                if line.strip().startswith("["):
                    if out:
                        break
                    if line.strip() != "[%s]" % name:
                        continue
                elif not out or line.lstrip().startswith("#"):
                    continue
                out.append(line)
    except OSError:
        return []
    while out and not out[-1].strip():
        out.pop()
    return out


def save_formula(name, formula, path=CFG_PATH):
    """
    Rewrite one sensor's formula in sensors.cfg, in place.

    Edited line by line rather than through configparser, because
    configparser discards the comments and the file is meant to stay
    readable and hand-editable.

    Returns (ok, message).
    """
    formula = (formula or "").strip() or "raw"
    try:
        _compile(formula)          # refuse to save something that will not run
    except Exception as exc:
        return False, "invalid formula: %s" % exc

    try:
        with open(path) as fh:
            lines = fh.readlines()
    except OSError as exc:
        return False, str(exc)

    target = "[%s]" % name
    in_section = False
    written = False
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("["):
            if in_section and not written:
                break                      # section ended without a formula line
            in_section = (stripped == target)
            continue
        if in_section and stripped.lower().startswith("formula"):
            lines[i] = "formula = %s\n" % formula
            written = True
            break

    if not written:
        # a sensor that so far only exists in sensors.default.cfg
        extra = None if in_section else _template_section(name)
        if not extra:
            return False, "no formula line found for [%s]" % name
        lines += ["\n"] + [("formula = %s\n" % formula)
                           if l.strip().lower().startswith("formula") else l
                           for l in extra]

    try:
        tmp = path + ".tmp"
        with open(tmp, "w") as fh:
            fh.writelines(lines)
        os.replace(tmp, path)
    except OSError as exc:
        return False, str(exc)

    return True, "saved"


def group_by_pid(sensors):
    """{pid_int: [SensorDef, ...]} for enabled sensors only."""
    groups = {}
    for sd in sensors.values():
        if sd.enabled:
            groups.setdefault(sd.pid, []).append(sd)
    return groups
