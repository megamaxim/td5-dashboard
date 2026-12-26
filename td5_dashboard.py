"""
td5_dashboard.py — Land Rover TD5 touchscreen dashboard
Raspberry Pi 5, Debian Bookworm Lite 64-bit, 800x480 DSI panel.

Two pages, toggled by the PAGE button:
  1  Gauge view  - RPM band, 9 shift lights, eight data cells
  2  Raw view    - every sensor with its formula, scaled value and raw int

At maximum RPM the band segments and the lights flash in their own
zone colours (green stays green, amber stays amber, red stays red).
"""

import math
import os
import subprocess
import sys
import threading
import time
from enum import Enum, auto

import pygame

from csv_logger import CSVLogger
from sensor_config import load_sensors
from td5_comms import ConnectionState, TD5Comms, detect_devices

# ---- screen -------------------------------------------------------------
W, H = 1024, 600
FPS = 30

RPM_MIN, RPM_MAX = 600, 4400
FLASH_HZ = 5.0

# ---- palette ------------------------------------------------------------
BG = (7, 7, 14)
PANEL = (13, 13, 24)
CELL = (10, 10, 21)
LINE = (28, 28, 52)
WHITE = (238, 240, 250)
DIM = (74, 74, 104)
DARK = (34, 34, 56)

G_LIT, G_DIM = (0, 232, 72), (4, 24, 10)
Y_LIT, Y_DIM = (240, 200, 0), (26, 21, 0)
R_LIT, R_DIM = (240, 24, 40), (28, 3, 6)

OK_C = (38, 185, 72)
WARN_C = (200, 128, 0)
ERR_C = (190, 32, 32)
DEMO_C = (86, 86, 190)
CYAN = (0, 198, 224)

# ---- band geometry ------------------------------------------------------
BX0, BX1 = 44, 980          # left and right ends of the band
CORNER = 344                # x where the rise flattens out
TOP_FLAT, BOT_FLAT = 106, 202
TOP_START, BOT_START = 258, 322
SKEW_MAX = 52               # lean of the left-hand segments
N_SEG = 20

# ---- layout -------------------------------------------------------------
LIGHT_CY, LIGHT_R = 48, 26
LIGHT_XS = [130, 218, 306, 424, 512, 600, 718, 806, 894]
BAND_LABEL_Y = 274          # RPM / speed overlay baseline
CELL_Y0, CELL_H = 332, 98
CELL_COLS = 4
STATUS_Y = 532


def smoothstep(v):
    return v * v * (3.0 - 2.0 * v)


def band_top(x):
    if x >= CORNER:
        return TOP_FLAT
    return TOP_START + (TOP_FLAT - TOP_START) * smoothstep((x - BX0) / (CORNER - BX0))


def band_bottom(x):
    if x >= CORNER:
        return BOT_FLAT
    return BOT_START + (BOT_FLAT - BOT_START) * smoothstep((x - BX0) / (CORNER - BX0))


def band_skew(x):
    if x >= CORNER:
        return 0.0
    return SKEW_MAX * (1.0 - smoothstep((x - BX0) / (CORNER - BX0)))


def zone_colours(frac):
    if frac < 1.0 / 3.0:
        return G_LIT, G_DIM
    if frac < 2.0 / 3.0:
        return Y_LIT, Y_DIM
    return R_LIT, R_DIM


def rpm_fraction(rpm):
    return max(0.0, min(1.0, (rpm - RPM_MIN) / float(RPM_MAX - RPM_MIN)))


def fmt(value, spec="{:.1f}"):
    if value is None:
        return "--"
    try:
        return spec.format(value)
    except (ValueError, TypeError):
        return str(value)


class Page(Enum):
    GAUGE = auto()
    RAW = auto()


class Modal(Enum):
    NONE = auto()
    POWER = auto()
    CONNECT = auto()


class _NullLogger:
    """Stand-in for CSVLogger when running under preview.py."""
    active = False
    usb_present = False
    rows = 0
    filename = ""

    def update(self, data):
        pass

    def stop(self):
        pass


def _demo_requested():
    """
    Start straight in demo mode, skipping the 60 second ECU wait.
        TD5_DEMO=1 python td5_dashboard.py
        python td5_dashboard.py --demo
    Handy for bench testing with no cable attached.
    """
    if os.environ.get("TD5_DEMO", "").strip().lower() in ("1", "true", "yes", "on"):
        return True
    return "--demo" in sys.argv


class Dashboard:
    SPLASH_SECONDS = 3.5
    CONNECT_TIMEOUT = 60.0

    # ---- setup ----------------------------------------------------------
    def __init__(self, preview=False):
        """
        preview=True builds the interface without touching hardware:
        no ECU thread and no USB logging. Used by preview.py so the
        simulator renders exactly the same code the Pi runs.
        """
        self.preview = preview
        self.fb = None
        self.touch = None
        self._init_display()
        self._init_fonts()
        self._load_logo()
        self._build_segments()

        self.sensors = load_sensors()
        self.sensor_names = [n for n, s in self.sensors.items() if s.enabled]

        self.page = Page.GAUGE
        self.modal = Modal.NONE
        self.modal_rects = {}
        self.scroll = 0
        self.splash_start = time.monotonic()
        self.in_splash = True
        self.smooth_rpm = float(RPM_MIN)

        self._lock = threading.Lock()
        self._data = {}
        self._state = ConnectionState.DISCONNECTED
        self._deadline = 0.0

        self.logger = _NullLogger() if preview else CSVLogger(
            self.sensor_names,
            extra_names=["boost_bar", "fuel_lph", "fuel_econ", "afr"],
        )

        self.r_page = pygame.Rect(0, 0, 1, 1)
        self.r_conn = pygame.Rect(0, 0, 1, 1)
        self.r_pwr = pygame.Rect(0, 0, 1, 1)

        self.comms = None
        self.thread = None
        if not preview:
            # timeout 0 means go straight to demo without probing for an ECU
            self._start_comms(0 if _demo_requested() else self.CONNECT_TIMEOUT)
        self.clock = pygame.time.Clock()

    @staticmethod
    def _find_display_card():
        """
        Return the DRM card number that actually has a connected output.

        A Pi 5 exposes two cards: vc4 drives the HDMI connectors and v3d is
        a render-only node with none. Which gets card0 and which gets card1
        is not fixed, and SDL simply opens the first it finds - so if it
        picks the render node the dashboard draws into nothing and the
        screen stays blank with no error at all.
        """
        import glob
        import re
        for status_path in sorted(glob.glob("/sys/class/drm/card*-*/status")):
            try:
                with open(status_path) as fh:
                    if fh.read().strip() != "connected":
                        continue
            except OSError:
                continue
            match = re.search(r"/card(\d+)-", status_path)
            if match:
                return int(match.group(1))
        return None

    def _init_display(self):
        """
        Three ways to get pixels on the panel, tried in order.

        TD5_VIDEO=fb      force the framebuffer path
        TD5_VIDEO=sdl     force SDL even if it misbehaves
        unset             SDL first, framebuffer if SDL gives nothing

        The framebuffer path exists because SDL's kmsdrm backend needs DRM
        mastership and a VT in graphics mode. Under systemd it often cannot
        get either, and when that happens it fails silently - right driver,
        no error, blank screen. /dev/fb0 always scans out.
        """
        mode = os.environ.get("TD5_VIDEO", "").strip().lower()
        desktop = os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
        self.fb = None

        if mode == "fb" and not desktop:
            if self._start_framebuffer():
                return
            print("[dash] framebuffer unavailable, falling back to SDL")

        if not desktop:
            os.environ.setdefault("SDL_VIDEODRIVER", "kmsdrm")
            if "SDL_KMSDRM_DEVICE_INDEX" not in os.environ:
                card = self._find_display_card()
                if card is not None:
                    os.environ["SDL_KMSDRM_DEVICE_INDEX"] = str(card)
                    print("[dash] using DRM card%d (has a connected output)" % card)
                else:
                    print("[dash] WARNING: no connected DRM output found")

        try:
            pygame.init()
            try:
                self.screen = pygame.display.set_mode((W, H), pygame.NOFRAME)
            except pygame.error:
                self.screen = pygame.display.set_mode((W, H))
            print("[dash] SDL video driver: %s" % pygame.display.get_driver())
        except pygame.error as exc:
            print("[dash] SDL could not open a display: %s" % exc)
            if desktop or mode == "sdl" or not self._start_framebuffer():
                raise
            return

        pygame.display.set_caption("TD5")
        pygame.mouse.set_visible(False)

    def _start_framebuffer(self):
        """Render to /dev/fb0 instead of going through SDL."""
        previous = os.environ.get("SDL_VIDEODRIVER")
        try:
            import fb_output
            if not fb_output.available():
                print("[dash] /dev/fb0 missing or not writable")
                return False
            # pygame still needs a video subsystem for fonts and events, but
            # it must not try to own the screen - that is our job here.
            os.environ["SDL_VIDEODRIVER"] = "dummy"
            pygame.init()
            pygame.display.set_mode((W, H))
            self.fb = fb_output.FramebufferScreen(W, H)
            self.screen = self.fb.surface
            pygame.mouse.set_visible(False)
            print("[dash] drawing straight to the framebuffer")
            # The dummy video driver delivers no input at all, so read the
            # touchscreen ourselves and post pygame mouse events.
            try:
                import touch_input
                self.touch = touch_input.TouchReader(W, H)
            except Exception as exc:
                print("[dash] touch input unavailable: %s" % exc)
                self.touch = None
            return True
        except Exception as exc:
            print("[dash] framebuffer init failed: %s" % exc)
            # Put the environment back so a later SDL attempt is not
            # silently pinned to the dummy driver.
            if previous is None:
                os.environ.pop("SDL_VIDEODRIVER", None)
            else:
                os.environ["SDL_VIDEODRIVER"] = previous
            try:
                pygame.display.quit()
                pygame.quit()
            except Exception:
                pass
            self.fb = None
            return False

    def _present(self):
        """Push the finished frame to whichever output we are using."""
        if self.fb is not None:
            self.fb.flip()
        else:
            pygame.display.flip()

    def _init_fonts(self):
        mono = ["dejavusansmono", "liberationmono", "couriernew", None]
        prop = ["dejavusans", "liberationsans", "freesans", None]

        def pick(size, bold=False, names=prop):
            for name in names:
                try:
                    return pygame.font.SysFont(name, size, bold=bold)
                except Exception:
                    continue
            return pygame.font.Font(None, size)

        self.f_huge = pick(78, True, mono)
        self.f_big = pick(42, True, mono)
        self.f_cell = pick(34, True, mono)
        self.f_row = pick(18, True, mono)
        self.f_lbl = pick(14, False, mono)
        self.f_small = pick(15, False, prop)
        self.f_btn = pick(16, True, prop)
        self.f_mh = pick(27, True, prop)
        self.f_mb = pick(21, True, prop)
        self.f_splash = pick(50, True, prop)
        self.f_sub = pick(20, False, prop)

    def _load_logo(self):
        self.logo = None
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logo.png")
        if os.path.exists(path):
            try:
                img = pygame.image.load(path).convert_alpha()
                iw, ih = img.get_size()
                scale = min(330.0 / iw, 290.0 / ih)
                self.logo = pygame.transform.smoothscale(
                    img, (int(iw * scale), int(ih * scale)))
            except Exception as exc:
                print("[dash] logo: %s" % exc)

    def _build_segments(self):
        """Pre-compute the quad for every band segment."""
        self.segments = []
        for i in range(N_SEG):
            xa = BX0 + (BX1 - BX0) * (i / float(N_SEG))
            xb = BX0 + (BX1 - BX0) * ((i + 1) / float(N_SEG))
            quad = [
                (xa + band_skew(xa), band_top(xa)),
                (xb + band_skew(xb), band_top(xb)),
                (xb, band_bottom(xb)),
                (xa, band_bottom(xa)),
            ]
            self.segments.append({
                "quad": quad,
                "frac": i / float(N_SEG - 1),
                "top": (quad[0], quad[1]),
                "div": (quad[1], quad[2]),
            })

        self.band_outline_top = [
            (x + band_skew(x), band_top(x)) for x in range(BX0, BX1 + 1, 4)]
        self.band_outline_bot = [
            (x, band_bottom(x)) for x in range(BX0, BX1 + 1, 4)]

    # ---- comms ----------------------------------------------------------
    def _start_comms(self, timeout):
        if self.thread and self.thread.is_alive():
            self.comms.stop()
            self.thread.join(timeout=3)
        with self._lock:
            self._data = {}
        self._deadline = time.monotonic() + max(timeout, 0.1)
        self.comms = TD5Comms(self._on_data, self._on_state,
                              connect_timeout=timeout)
        self.thread = threading.Thread(target=self.comms.run, daemon=True)
        self.thread.start()

    def _on_data(self, data):
        with self._lock:
            self._data.update(data)
        self.logger.update(data)

    def _on_state(self, state):
        with self._lock:
            self._state = state

    # ---- main loop ------------------------------------------------------
    def run(self):
        try:
            while True:
                self._handle_events()
                with self._lock:
                    data = dict(self._data)
                    state = self._state

                target = float(data.get("rpm") or RPM_MIN)
                self.smooth_rpm += (target - self.smooth_rpm) * 0.25

                if self.in_splash:
                    self._draw_splash()
                    if time.monotonic() - self.splash_start >= self.SPLASH_SECONDS:
                        self.in_splash = False
                else:
                    self._draw(data, state)
                self.clock.tick(FPS)
        except KeyboardInterrupt:
            self._quit()

    def _handle_events(self):
        for ev in pygame.event.get():
            if ev.type == pygame.QUIT:
                self._quit()
            elif ev.type == pygame.KEYDOWN:
                if ev.key == pygame.K_ESCAPE:
                    self.modal = Modal.NONE if self.modal != Modal.NONE else Modal.POWER
                elif ev.key == pygame.K_TAB:
                    self._toggle_page()
                elif ev.key == pygame.K_DOWN:
                    self.scroll += 1
                elif ev.key == pygame.K_UP:
                    self.scroll = max(0, self.scroll - 1)
            elif ev.type in (pygame.MOUSEBUTTONDOWN, pygame.FINGERDOWN):
                if ev.type == pygame.FINGERDOWN:
                    pos = (int(ev.x * W), int(ev.y * H))
                else:
                    pos = ev.pos
                self._on_touch(pos)

    def _on_touch(self, pos):
        if self.in_splash:
            return
        if self.modal != Modal.NONE:
            for name, rect in self.modal_rects.items():
                if rect and rect.collidepoint(pos):
                    self._modal_action(name)
                    return
            return

        if self.r_pwr.collidepoint(pos):
            self.modal = Modal.POWER
            self.modal_rects = {}
        elif self.r_conn.collidepoint(pos):
            self.modal = Modal.CONNECT
            self.modal_rects = {}
        elif self.r_page.collidepoint(pos):
            self._toggle_page()
        elif self.page is Page.RAW:
            if pos[1] < H / 2:
                self.scroll = max(0, self.scroll - 1)
            else:
                self.scroll += 1

    def _toggle_page(self):
        self.page = Page.RAW if self.page is Page.GAUGE else Page.GAUGE
        self.scroll = 0

    def _modal_action(self, name):
        if name == "cancel":
            self.modal = Modal.NONE
        elif name == "close":
            self._quit()
        elif name == "shutdown":
            self._shutdown()
        elif name == "reconnect":
            self.modal = Modal.NONE
            self._start_comms(self.CONNECT_TIMEOUT)
        elif name in ("demo", "disconnect"):
            self.modal = Modal.NONE
            self._start_comms(0)

    def _quit(self):
        if self.comms:
            self.comms.stop()
        self.logger.stop()
        if self.touch:
            self.touch.stop()
        if self.fb:
            self.fb.close()
        pygame.quit()
        sys.exit(0)

    def _shutdown(self):
        if self.comms:
            self.comms.stop()
        self.logger.stop()
        if self.touch:
            self.touch.stop()
        if self.fb:
            self.fb.close()
        pygame.quit()
        subprocess.run(["sudo", "shutdown", "-h", "now"])
        sys.exit(0)

    # ---- splash ---------------------------------------------------------
    def _draw_splash(self):
        sc = self.screen
        sc.fill(BG)
        progress = min(1.0, (time.monotonic() - self.splash_start) / self.SPLASH_SECONDS)

        if self.logo:
            rect = self.logo.get_rect(center=(W // 2, H // 2 - 26))
            sc.blit(self.logo, rect)
        else:
            cx, cy = W // 2, H // 2 - 28
            pygame.draw.circle(sc, (16, 20, 34), (cx, cy), 142)
            pygame.draw.circle(sc, (40, 120, 240), (cx, cy), 142, 5)
            t1 = self.f_splash.render("WYATT", True, WHITE)
            sc.blit(t1, (cx - t1.get_width() // 2, cy - 30))
            t2 = self.f_sub.render("DS SOLUTIONS", True, (40, 120, 240))
            sc.blit(t2, (cx - t2.get_width() // 2, cy + 18))

        bar_w, bar_x, bar_y = 480, (W - 480) // 2, H - 62
        pygame.draw.rect(sc, DARK, (bar_x, bar_y, bar_w, 6), border_radius=3)
        pygame.draw.rect(sc, (40, 120, 240),
                         (bar_x, bar_y, max(6, int(bar_w * progress)), 6),
                         border_radius=3)
        lbl = self.f_small.render("TD5 Dashboard  v4.0", True, DIM)
        sc.blit(lbl, (W // 2 - lbl.get_width() // 2, bar_y + 14))
        self._present()

    # ---- main draw ------------------------------------------------------
    def _draw(self, data, state):
        sc = self.screen
        sc.fill(BG)
        if self.page is Page.GAUGE:
            self._draw_gauge_page(sc, data)
        else:
            self._draw_raw_page(sc, data)
        self._draw_status(sc, state)
        if self.modal is not Modal.NONE:
            self._draw_modal(sc, state)
        self._present()

    # ---- gauge page -----------------------------------------------------
    def _draw_gauge_page(self, sc, data):
        frac = rpm_fraction(self.smooth_rpm)
        redline = frac >= 0.985
        flash_on = redline and math.sin(time.monotonic() * FLASH_HZ * 2 * math.pi) > 0

        self._draw_lights(sc, frac, redline, flash_on)
        self._draw_band(sc, frac, redline, flash_on)
        self._draw_rpm_speed(sc, data, frac)
        self._draw_cells(sc, data)

    def _draw_lights(self, sc, frac, redline, flash_on):
        groups = [G_LIT, G_LIT, G_LIT, Y_LIT, Y_LIT, Y_LIT, R_LIT, R_LIT, R_LIT]
        dims = [G_DIM, G_DIM, G_DIM, Y_DIM, Y_DIM, Y_DIM, R_DIM, R_DIM, R_DIM]
        for i, cx in enumerate(LIGHT_XS):
            lit_col, dim_col = groups[i], dims[i]
            if redline:
                on = flash_on
            else:
                on = frac >= (i + 1) / 9.0
            colour = lit_col if on else dim_col

            if on:
                glow = pygame.Surface((LIGHT_R * 5, LIGHT_R * 5), pygame.SRCALPHA)
                pygame.draw.circle(glow, lit_col + (46,),
                                   (LIGHT_R * 2 + LIGHT_R // 2,
                                    LIGHT_R * 2 + LIGHT_R // 2),
                                   int(LIGHT_R * 1.9))
                sc.blit(glow, (cx - LIGHT_R * 2 - LIGHT_R // 2,
                               LIGHT_CY - LIGHT_R * 2 - LIGHT_R // 2))
            pygame.draw.circle(sc, colour, (cx, LIGHT_CY), LIGHT_R)
            if on:
                hi = tuple(min(255, c + 70) for c in lit_col)
                pygame.draw.circle(sc, hi, (cx - 6, LIGHT_CY - 6), LIGHT_R // 3)
            pygame.draw.circle(sc, (0, 0, 0), (cx, LIGHT_CY), LIGHT_R, 1)

    def _draw_band(self, sc, frac, redline, flash_on):
        for seg in self.segments:
            lit_col, dim_col = zone_colours(seg["frac"])
            if redline:
                on = flash_on
            else:
                on = frac >= seg["frac"]
            pygame.draw.polygon(sc, lit_col if on else dim_col, seg["quad"])
            if on:
                pygame.draw.line(sc, (255, 255, 255), seg["top"][0], seg["top"][1], 3)
            pygame.draw.line(sc, BG, seg["div"][0], seg["div"][1], 3)

        pygame.draw.lines(sc, (190, 196, 220), False, self.band_outline_top, 2)
        pygame.draw.lines(sc, (190, 196, 220), False, self.band_outline_bot, 2)
        pygame.draw.line(sc, (190, 196, 220),
                         (BX0 + band_skew(BX0), band_top(BX0)),
                         (BX0, band_bottom(BX0)), 2)
        pygame.draw.line(sc, (190, 196, 220),
                         (BX1, band_top(BX1)), (BX1, band_bottom(BX1)), 2)

    def _draw_rpm_speed(self, sc, data, frac):
        rpm = int(data.get("rpm") or 0)
        spd = int(data.get("speed") or 0)

        if frac > 0.78:
            rpm_col = R_LIT
        elif frac > 0.44:
            rpm_col = Y_LIT
        else:
            rpm_col = G_LIT

        surf = self.f_huge.render(str(rpm), True, rpm_col)
        sc.blit(surf, (382, BAND_LABEL_Y - 56))
        lbl = self.f_lbl.render("RPM", True, DIM)
        sc.blit(lbl, (382 + surf.get_width() + 10, BAND_LABEL_Y - 24))

        surf2 = self.f_huge.render(str(spd), True, WHITE)
        sc.blit(surf2, (716, BAND_LABEL_Y - 56))
        lbl2 = self.f_lbl.render("km/h", True, DIM)
        sc.blit(lbl2, (716 + surf2.get_width() + 10, BAND_LABEL_Y - 24))

        pygame.draw.line(sc, LINE, (378, BAND_LABEL_Y + 10),
                         (W - 40, BAND_LABEL_Y + 10), 1)

    def _draw_cells(self, sc, data):
        econ_unit = data.get("fuel_econ_unit", "MPG")
        cells = [
            ("COOLANT", fmt(data.get("coolant_temp"), "{:.0f}"), "C"),
            ("BOOST", fmt(data.get("boost_bar"), "{:+.3f}"), "Bar"),
            ("BATTERY", fmt(data.get("battery"), "{:.1f}"), "V"),
            ("INJ QTY", fmt(data.get("inj_qty"), "{:.1f}"), "mg"),
            ("MAF", fmt(data.get("maf"), "{:.1f}"), "kg/h"),
            ("AFR", fmt(data.get("afr"), "{:.1f}"), ""),
            ("FUEL ECON", fmt(data.get("fuel_econ"), "{:.1f}"), econ_unit),
            ("AIR TEMP", fmt(data.get("air_temp"), "{:.0f}"), "C"),
        ]
        cw = W // CELL_COLS
        for i, (label, value, unit) in enumerate(cells):
            cx = (i % CELL_COLS) * cw
            cy = CELL_Y0 + (i // CELL_COLS) * (CELL_H + 3)
            pygame.draw.rect(sc, CELL, (cx + 2, cy, cw - 4, CELL_H))
            pygame.draw.rect(sc, LINE, (cx + 2, cy, cw - 4, CELL_H), 1)

            lab = self.f_lbl.render(label, True, DIM)
            sc.blit(lab, (cx + 12, cy + 10))

            val = self.f_cell.render(value, True, WHITE)
            uni = self.f_lbl.render(unit, True, DIM) if unit else None
            uw = uni.get_width() + 7 if uni else 0
            vx = cx + cw - 14 - uw - val.get_width()
            vy = cy + CELL_H - val.get_height() - 12
            sc.blit(val, (vx, vy))
            if uni:
                sc.blit(uni, (cx + cw - 14 - uni.get_width(),
                              cy + CELL_H - uni.get_height() - 14))

    # ---- raw page -------------------------------------------------------
    def _draw_raw_page(self, sc, data):
        head_h = 30
        pygame.draw.rect(sc, PANEL, (0, 0, W, head_h))
        pygame.draw.line(sc, LINE, (0, head_h), (W, head_h), 1)
        cols = [(12, "SENSOR"), (196, "PID"), (262, "FORMULA"),
                (546, "VALUE"), (722, "RAW"), (886, "UNIT")]
        for x, title in cols:
            sc.blit(self.f_lbl.render(title, True, DIM), (x, 8))

        row_h = 35
        top = head_h + 2
        area = STATUS_Y - top
        visible = area // row_h
        total = len(self.sensor_names)
        self.scroll = max(0, min(self.scroll, max(0, total - visible)))

        for i in range(visible):
            idx = i + self.scroll
            if idx >= total:
                break
            name = self.sensor_names[idx]
            sd = self.sensors[name]
            y = top + i * row_h
            if i % 2 == 0:
                pygame.draw.rect(sc, PANEL, (0, y, W, row_h))

            value = data.get(name)
            raw = data.get(name + "_raw")
            vcol = WHITE if value is not None else DIM

            ty = y + 9
            sc.blit(self.f_row.render(name[:22], True, (150, 158, 190)), (12, ty))
            sc.blit(self.f_row.render("0x%02X" % sd.pid, True, DIM), (196, ty))
            sc.blit(self.f_row.render(sd.formula_text[:32], True, (90, 96, 130)),
                    (262, ty))
            sc.blit(self.f_row.render(fmt(value, "{:.3f}"), True, vcol), (546, ty))
            sc.blit(self.f_row.render("--" if raw is None else str(raw), True, CYAN),
                    (722, ty))
            sc.blit(self.f_row.render(sd.unit, True, DIM), (886, ty))

        if total > visible:
            bar_h = max(20, int(area * visible / float(total)))
            bar_y = top + int(area * self.scroll / float(total))
            pygame.draw.rect(sc, LINE, (W - 4, top, 3, area))
            pygame.draw.rect(sc, DIM, (W - 4, bar_y, 3, bar_h))

    # ---- status bar -----------------------------------------------------
    def _draw_status(self, sc, state):
        pygame.draw.rect(sc, (4, 4, 9), (0, STATUS_Y, W, H - STATUS_Y))
        pygame.draw.line(sc, LINE, (0, STATUS_Y), (W, STATUS_Y), 1)

        info = {
            ConnectionState.DISCONNECTED: (ERR_C, "NO ECU - check cable"),
            ConnectionState.CONNECTING: (WARN_C, ""),
            ConnectionState.CONNECTED: (OK_C, "TD5 ECU CONNECTED"),
            ConnectionState.TIMEOUT: (WARN_C, "Timed out"),
            ConnectionState.DEMO: (DEMO_C, "DEMO MODE"),
        }
        colour, message = info.get(state, (DIM, "-"))
        if state is ConnectionState.CONNECTING:
            left = max(0, self._deadline - time.monotonic())
            message = "Connecting... %ds" % int(left)

        cy = STATUS_Y + (H - STATUS_Y) // 2
        pygame.draw.circle(sc, colour, (22, cy), 7)
        sc.blit(self.f_small.render(message, True, colour), (40, cy - 9))

        if self.logger.active:
            usb_txt = "REC %s  %d rows" % (self.logger.filename[:22], self.logger.rows)
            usb_col = OK_C
        elif self.logger.usb_present:
            usb_txt, usb_col = "USB mounted", WARN_C
        else:
            usb_txt, usb_col = "No USB", DIM
        sc.blit(self.f_small.render(usb_txt, True, usb_col), (330, cy - 9))

        buttons = [
            ("PAGE", (0, 46, 92), (0, 110, 190), "page"),
            ("CONNECT", (0, 40, 104), (0, 96, 190), "conn"),
            ("POWER", (84, 0, 14), (190, 28, 40), "pwr"),
        ]
        bw, gap = 132, 8
        x = W - (bw * 3 + gap * 2) - 12
        for label, fill, edge, key in buttons:
            rect = pygame.Rect(x, cy - 19, bw, 38)
            pygame.draw.rect(sc, fill, rect, border_radius=4)
            pygame.draw.rect(sc, edge, rect, 1, border_radius=4)
            text = self.f_btn.render(label, True, WHITE)
            sc.blit(text, (x + (bw - text.get_width()) // 2,
                           cy - text.get_height() // 2))
            if key == "page":
                self.r_page = rect
            elif key == "conn":
                self.r_conn = rect
            else:
                self.r_pwr = rect
            x += bw + gap

    # ---- modals ---------------------------------------------------------
    def _draw_modal(self, sc, state):
        shade = pygame.Surface((W, H), pygame.SRCALPHA)
        shade.fill((0, 0, 0, 205))
        sc.blit(shade, (0, 0))
        if self.modal is Modal.POWER:
            self._modal_power(sc)
        else:
            self._modal_connect(sc, state)

    def _button(self, sc, rect, fill, label, text_col=WHITE):
        pygame.draw.rect(sc, fill, rect, border_radius=7)
        surf = self.f_mb.render(label, True, text_col)
        sc.blit(surf, (rect.x + (rect.w - surf.get_width()) // 2,
                       rect.y + (rect.h - surf.get_height()) // 2))

    def _modal_power(self, sc):
        mw, mh = 380, 206
        mx, my = (W - mw) // 2, (H - mh) // 2
        pygame.draw.rect(sc, (14, 14, 26), (mx, my, mw, mh), border_radius=10)
        pygame.draw.rect(sc, LINE, (mx, my, mw, mh), 2, border_radius=10)
        title = self.f_mh.render("Power Options", True, WHITE)
        sc.blit(title, (mx + (mw - title.get_width()) // 2, my + 14))
        pygame.draw.line(sc, LINE, (mx + 18, my + 50), (mx + mw - 18, my + 50), 1)

        r_close = pygame.Rect(mx + 18, my + 66, 160, 46)
        r_shut = pygame.Rect(mx + mw - 178, my + 66, 160, 46)
        r_cancel = pygame.Rect(mx + 18, my + 124, mw - 36, 38)
        self._button(sc, r_close, (112, 56, 0), "Close App")
        self._button(sc, r_shut, (120, 0, 16), "Shutdown Pi")
        self._button(sc, r_cancel, DARK, "Cancel", DIM)
        self.modal_rects = {"close": r_close, "shutdown": r_shut, "cancel": r_cancel}

    def _modal_connect(self, sc, state):
        mw, mh = 470, 266
        mx, my = (W - mw) // 2, (H - mh) // 2
        pygame.draw.rect(sc, (14, 14, 26), (mx, my, mw, mh), border_radius=10)
        pygame.draw.rect(sc, LINE, (mx, my, mw, mh), 2, border_radius=10)
        title = self.f_mh.render("ECU Connection", True, WHITE)
        sc.blit(title, (mx + (mw - title.get_width()) // 2, my + 13))
        pygame.draw.line(sc, LINE, (mx + 18, my + 46), (mx + mw - 18, my + 46), 1)

        info = {
            ConnectionState.DISCONNECTED: (ERR_C, "Not connected"),
            ConnectionState.CONNECTING: (WARN_C, "Connecting..."),
            ConnectionState.CONNECTED: (OK_C, "Live - ECU connected"),
            ConnectionState.TIMEOUT: (WARN_C, "Timed out"),
            ConnectionState.DEMO: (DEMO_C, "Demo mode"),
        }
        colour, message = info.get(state, (DIM, "-"))
        pygame.draw.circle(sc, colour, (mx + 26, my + 66), 6)
        sc.blit(self.f_small.render(message, True, colour), (mx + 40, my + 59))

        sc.blit(self.f_small.render("Detected devices:", True, DIM), (mx + 18, my + 90))
        devices = detect_devices()
        if devices:
            for i, dev in enumerate(devices[:3]):
                dot = OK_C if dev["type"] == "ftdi" else DIM
                pygame.draw.circle(sc, dot, (mx + 28, my + 116 + i * 21), 4)
                sc.blit(self.f_small.render(dev["label"][:46], True, (160, 170, 200)),
                        (mx + 40, my + 109 + i * 21))
        else:
            sc.blit(self.f_small.render("none found", True, (130, 70, 70)),
                    (mx + 28, my + 114))

        connected = state is ConnectionState.CONNECTED
        bw, bh = 134, 40
        by = my + mh - 54
        r_action = pygame.Rect(mx + 16, by, bw, bh)
        r_demo = pygame.Rect(mx + mw // 2 - bw // 2, by, bw, bh)
        r_cancel = pygame.Rect(mx + mw - 16 - bw, by, bw, bh)
        self._button(sc, r_action,
                     (120, 0, 16) if connected else (0, 52, 124),
                     "Disconnect" if connected else "Reconnect")
        self._button(sc, r_demo, (38, 38, 100), "Demo Mode")
        self._button(sc, r_cancel, DARK, "Cancel", DIM)
        self.modal_rects = {
            "disconnect" if connected else "reconnect": r_action,
            "demo": r_demo,
            "cancel": r_cancel,
        }


def _cli():
    import argparse
    ap = argparse.ArgumentParser(description="TD5 dashboard")
    ap.add_argument("--demo", action="store_true",
                    help="start in demo mode, skipping the ECU wait")
    ap.add_argument("--timeout", type=float, default=None, metavar="SEC",
                    help="seconds to wait for the ECU before demo mode "
                         "(default 60; 0 means go straight to demo)")
    ap.add_argument("--no-splash", action="store_true",
                    help="skip the startup splash")
    return ap.parse_args()


if __name__ == "__main__":
    _args = _cli()
    if _args.demo:
        Dashboard.CONNECT_TIMEOUT = 0.0
    elif _args.timeout is not None:
        Dashboard.CONNECT_TIMEOUT = _args.timeout
    if _args.no_splash:
        Dashboard.SPLASH_SECONDS = 0.0
    Dashboard().run()
