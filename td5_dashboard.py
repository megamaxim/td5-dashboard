"""
td5_dashboard.py — Land Rover TD5 touchscreen dashboard
Raspberry Pi 5, Debian Bookworm Lite 64-bit, 1024x600 HDMI panel.

Four pages, cycled by the PAGE button:
  1  Gauge view  - RPM band, 9 shift lights, eight data cells
  2  Map view    - smoke, driver and torque maps with the live position lit up
  3  Dyno view   - power and torque from a full-throttle pull on the road
  4  Raw view    - every sensor with its formula, scaled value and raw int

At maximum RPM the band segments and the lights flash in their own
zone colours (green stays green, amber stays amber, red stays red).
"""

from functools import lru_cache
import getpass
import math
import os
from datetime import datetime
import subprocess
import sys
import threading
import time
from enum import Enum, auto

import pygame

import dyno
from csv_logger import CSVLogger, list_drives, safe_filename
import network
from engine_maps import (KINDS, MapError, MatchCheck, demo_maps, find_template,
                         list_templates, load_active, load_template, safe_name,
                         save_template, set_active)
from sensor_config import load_sensors, save_formula
from td5_comms import ConnectionState, TD5Comms, detect_devices

# ---- screen -------------------------------------------------------------
W, H = 1024, 600
FPS = 60                # how often touch and new readings are looked at
IDLE_REDRAW = 0.1       # redraw at least this often, for clocks and pulses
RPM_LAG = 0.036         # s, time constant of the rpm band's glide

RPM_MIN, RPM_MAX = 600, 4400
FLASH_HZ = 5.0
REDLINE = 0.985         # share of the band where it starts to flash

# ---- palette ------------------------------------------------------------
BG = (18, 78, 158)          # the blue everything sits on
PANEL = (28, 94, 180)       # every other row, and buttons that are off
CELL = (10, 58, 126)        # data cells
FIELD = (6, 40, 94)         # text fields and other sunken boxes
DIALOG = (20, 72, 146)
KEY = (42, 112, 202)        # keys and tiles
EDGE = (128, 178, 238)
LINE = (84, 142, 214)
WHITE = (255, 255, 255)
BLACK = (10, 14, 24)
SOFT = (222, 235, 253)      # ordinary text that is not a value
LABEL = (192, 217, 250)     # names above values
DIM = (170, 200, 240)       # units and hints
DARK = (10, 48, 108)
BLUE_BTN = (0, 112, 224)
GREEN_BTN = (0, 138, 62)
RED_BTN = (186, 18, 40)
BROWN_BTN = (140, 84, 10)

G_LIT, G_DIM = (0, 232, 72), (6, 50, 30)
Y_LIT, Y_DIM = (255, 214, 0), (58, 48, 10)
R_LIT, R_DIM = (240, 24, 40), (64, 12, 26)

# gauge page: midnight blue, with cards that run lighter towards the bottom
NIGHT = (5, 11, 34)
SKY_TOP, SKY_LOW = (6, 62, 178), (22, 128, 244)
ICE = (120, 228, 255)

OK_C = (120, 245, 150)
WARN_C = (255, 200, 80)
ERR_C = (255, 140, 140)
DEMO_C = (200, 200, 255)
CYAN = (130, 235, 255)
REC_C = (255, 130, 150)

# the dyno chart is dark ink on white paper
PAPER = (255, 255, 255)
INK, INK_SOFT, RULE = (20, 28, 44), (84, 96, 118), (208, 215, 226)
KW_INK, NM_INK = (214, 60, 0), (0, 92, 200)

# map cells: green for low fuel or lean, through yellow, to red
SCALE = [(0.0, (46, 184, 82)), (0.5, (255, 232, 72)), (1.0, (244, 78, 60))]
RICH, LEAN = 1.10, 1.60     # lambda shown fully red and fully green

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
CELL_Y0, CELL_H = 332, 98
CELL_COLS = 4
STATUS_Y = 532

# ---- map page -----------------------------------------------------------
GRID_X, GRID_Y = 66, 34     # top left of the first cell
GRID_W, GRID_H = 734, 490
SIDE_X = 816
LIMITER_INFO = {
    "SMOKE": (R_LIT, "SMOKE"),
    "TORQUE": (Y_LIT, "TORQUE"),
    "DRIVER": (G_LIT, "DRIVER"),
    "IDLE": (CYAN, "IDLE"),
    "CUT": (DIM, "FUEL CUT"),
    "OTHER": (WHITE, "OTHER"),
}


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


def scale_colour(share):
    """Green to red for a share of 0 to 1."""
    share = max(0.0, min(1.0, share))
    for (a, low), (b, high) in zip(SCALE, SCALE[1:]):
        if share <= b:
            f = (share - a) / (b - a)
            return tuple(int(x + (y - x) * f) for x, y in zip(low, high))
    return SCALE[-1][1]


def ink_on(colour):
    """Black or white text, whichever shows better on this colour."""
    r, g, b = colour
    return BLACK if 0.299 * r + 0.587 * g + 0.114 * b > 130 else WHITE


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
    MAPS = auto()
    DYNO = auto()
    RAW = auto()


class Modal(Enum):
    NONE = auto()
    POWER = auto()
    CONNECT = auto()
    DRIVE = auto()
    KEYBOARD = auto()
    FORMULA = auto()
    NETWORK = auto()
    TEMPLATES = auto()
    DYNO = auto()


class _Font:
    """A font that keeps the text it drew lately, as most of it repeats."""

    def __init__(self, font, size):
        self.size = font.size
        self.render = lru_cache(max(40, 7000 // size))(font.render)


class _NullLogger:
    """Stand-in for CSVLogger when running under preview.py."""
    recording = False
    rows = 0
    filename = ""
    path = None
    error = None
    elapsed = 0.0

    def update(self, data):
        pass

    def start(self, directory, filename):
        return False

    def stop(self):
        pass

    def shutdown(self):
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
        self._build_gauge()
        self._build_lights()
        self._build_band()
        self.shade = pygame.Surface((W, H), 0, self.screen)
        self.shade.fill((4, 24, 60))
        self.shade.set_alpha(200)

        self.sensors = load_sensors()
        self.sensor_names = [n for n, s in self.sensors.items() if s.enabled]

        self.page = Page.GAUGE
        self.modal = Modal.NONE
        self.modal_rects = {}
        self.scroll = 0
        self.splash_start = time.monotonic()
        self.in_splash = True
        self.smooth_rpm = float(RPM_MIN)
        self._followed = time.monotonic()
        self._news = True       # something to show since the last redraw
        self._drawn = 0.0       # when that was
        self._shown = None      # shift lights and segments lit in it

        self._lock = threading.Lock()
        self._data = {}
        self._state = ConnectionState.DISCONNECTED
        self._deadline = 0.0

        self.logger = _NullLogger() if preview else CSVLogger(
            self.sensor_names,
            extra_names=["boost_bar", "fuel_lph", "fuel_econ", "afr",
                         "lambda", "limiter", "driver_pos", "ve"],
        )

        self.saving = False     # a file is being finished on another thread
        self.r_rec = pygame.Rect(0, 0, 1, 1)
        self.r_page = pygame.Rect(0, 0, 1, 1)
        self.r_grid = pygame.Rect(0, 0, SIDE_X - 8, STATUS_Y)

        # The maps being shown: the template last used, or invented ones
        # until this ECU has been read.
        self.template, maps = load_active()
        self.maps = maps or demo_maps()
        self.unsaved = None         # maps read from the ECU, not yet saved
        self.map_msg = ""
        self.map_busy = False
        self.want_templates = False     # set by the comms thread
        self.template_list = []
        self.template_rects = []
        self.template_top = 0
        self.r_template = pygame.Rect(SIDE_X, 412, W - SIDE_X - 12, 50)
        self.map_kind = "smoke"
        self.checks = {"smoke": MatchCheck(("map", "maf")),
                       "driver": MatchCheck(), "torque": MatchCheck()}
        self.r_tabs = {kind: pygame.Rect(SIDE_X + i * 67, 474, 62, 52)
                       for i, kind in enumerate(KINDS)}
        self.show_lambda = False
        self.grid = None        # (map, lambda shown, picture) last drawn

        # dyno page
        self.dyno_set = dyno.load_settings()
        self.dyno = dyno.Recorder(self.dyno_set)
        self.dyno_run = None                    # newest curve on screen
        self.dyno_last = None                   # the run before it
        self.dyno_ref = dyno.load_reference()   # dashed curve to compare with
        self.dyno_saved = None                  # its file, for copying to USB
        self.dyno_msg = ""
        self.dyno_rects = {}
        self.r_conn = pygame.Rect(0, 0, 1, 1)
        self.r_pwr = pygame.Rect(0, 0, 1, 1)

        # RECORD flow: pick a drive, then type a name
        self.drive_list = []
        self.drive_for = "log"         # log | dyno: what the drive is wanted for
        self.drive_rects = []
        self.chosen_drive = None
        self.kb_text = ""
        self.kb_rects = {}
        self.kb_layer = "lower"
        self.kb_mode = "filename"      # filename | wifi | template
        self.kb_mask = False
        self.kb_title = ""

        # network panel
        self.net_status = {}
        self.net_list = []
        self.net_rects = []
        self.net_msg = ""
        self.net_busy = ""
        self.net_saved = []
        self.forget_rects = []
        self.wifi_target = None

        # formula editor
        self.edit_sensor = None
        self.edit_text = ""
        self.edit_rects = {}
        self.edit_msg = ""
        self.row_rects = []
        self._last_data = {}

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
            # not pygame.init(): that opens the sound card as well
            pygame.display.init()
            pygame.font.init()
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
            pygame.display.init()
            pygame.font.init()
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
                    return _Font(pygame.font.SysFont(name, size, bold=bold), size)
                except Exception:
                    continue
            return _Font(pygame.font.Font(None, size), size)

        self.f_huge = pick(78, True, mono)
        self.f_big = pick(42, True, mono)
        self.f_rpm = pick(112, True, prop)
        self.f_cell = pick(47, True, prop)
        self.f_cname = pick(19, True, prop)
        self.f_grid = pick(25, True, prop)
        self.f_axis = pick(17, True, prop)
        self.f_tag = pick(14, True, prop)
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

    @staticmethod
    def _smooth(box, colour, paint):
        """
        Draw at three times the size and scale down, for clean edges. The
        surface starts out clear but in the given colour, so no other colour
        creeps into those edges.
        """
        big = pygame.Surface((box.w * 3, box.h * 3), pygame.SRCALPHA)
        big.fill(tuple(colour) + (0,))
        paint(big, lambda x, y: ((x - box.x) * 3, (y - box.y) * 3))
        return pygame.transform.smoothscale(big, box.size)

    def _build_lights(self):
        """A strip for every number of shift lights lit, 0 to 9."""
        lit = [G_LIT] * 3 + [Y_LIT] * 3 + [R_LIT] * 3
        dim = [G_DIM] * 3 + [Y_DIM] * 3 + [R_DIM] * 3
        reach = LIGHT_R * 2
        strip = pygame.Surface((W, LIGHT_CY + reach), 0, self.screen)
        strip.fill(NIGHT)

        def light(i, on):
            box = pygame.Rect(LIGHT_XS[i] - reach, LIGHT_CY - reach,
                              reach * 2, reach * 2)

            def paint(big, at):
                centre = at(LIGHT_XS[i], LIGHT_CY)
                if on:
                    pygame.draw.circle(big, lit[i] + (46,), centre,
                                       int(LIGHT_R * 5.7))
                pygame.draw.circle(big, BLACK, centre, LIGHT_R * 3)
                pygame.draw.circle(big, lit[i] if on else dim[i], centre,
                                   LIGHT_R * 3 - 3)
                if on:
                    pygame.draw.circle(big, [min(255, c + 70) for c in lit[i]],
                                       at(LIGHT_XS[i] - 6, LIGHT_CY - 6), LIGHT_R)
            return self._smooth(box, lit[i] if on else dim[i], paint), box

        for i in range(9):
            strip.blit(*light(i, False))
        self.light_strips = [strip]
        for i in range(9):
            strip = strip.copy()
            box = light(i, True)[1]
            # clear the unlit one, but not its neighbour's glow
            pygame.draw.circle(strip, NIGHT, box.center, LIGHT_R + 1)
            strip.blit(*light(i, True))
            self.light_strips.append(strip)

    def _build_band(self):
        """The rpm band drawn for every number of segments lit, 0 to 20."""
        box = self.band_box = pygame.Rect(BX0 - 6, TOP_FLAT - 6,
                                          BX1 - BX0 + 12, BOT_START - TOP_FLAT + 12)
        edges = [BX0 + (BX1 - BX0) * i / float(N_SEG) for i in range(N_SEG + 1)]
        # follow the curve inside a segment too, not just its corners
        steps = [[a + (b - a) * k / 8.0 for k in range(9)]
                 for a, b in zip(edges, edges[1:])]

        def top(x):
            return x + band_skew(x), band_top(x)

        def bottom(x):
            return x, band_bottom(x)

        def segment(i, on):
            colour = zone_colours(i / float(N_SEG - 1))[0 if on else 1]
            return self._smooth(box, colour, lambda big, at: pygame.draw.polygon(
                big, colour, [at(*top(x)) for x in steps[i]] +
                             [at(*bottom(x)) for x in reversed(steps[i])]))

        dividers = self._smooth(box, NIGHT, lambda big, at: [
            pygame.draw.line(big, NIGHT, at(*top(x)), at(*bottom(x)), 6)
            for x in edges[1:-1]])
        along = range(BX0, BX1 + 1, 4)
        outline = self._smooth(box, WHITE, lambda big, at: pygame.draw.lines(
            big, WHITE, True, [at(*top(x)) for x in along] +
                              [at(*bottom(x)) for x in reversed(along)], 6))

        fill = pygame.Surface(box.size, 0, self.screen)
        fill.fill(NIGHT)
        for i in range(N_SEG):
            fill.blit(segment(i, False), (0, 0))
        self.bands = []
        for i in range(N_SEG + 1):
            if i:
                fill.blit(segment(i - 1, True), (0, 0))
            band = fill.copy()
            band.blit(dividers, (0, 0))
            band.blit(outline, (0, 0))
            self.bands.append(band)

    def _build_gauge(self):
        """
        Draw the gauge page's background and cards once. The cards are done
        at twice the size and scaled down so their corners are smooth.
        """
        blue = pygame.Surface((W, STATUS_Y), pygame.SRCALPHA)
        for y in range(STATUS_Y):
            f = y / float(STATUS_Y - 1)
            blue.fill([int(a + (b - a) * f) for a, b in zip(SKY_TOP, SKY_LOW)],
                      (0, y, W, 1))
        big = pygame.Surface((W * 2, STATUS_Y * 2), pygame.SRCALPHA)
        shape = big.copy()
        self.cards = []
        cw = (W - 12) // CELL_COLS
        for i in range(8):
            card = pygame.Rect(10 + (i % CELL_COLS) * cw,
                               CELL_Y0 + (i // CELL_COLS) * (CELL_H + 2),
                               cw - 8, CELL_H - 6)
            self.cards.append(card)
            double = pygame.Rect(card.x * 2, card.y * 2, card.w * 2, card.h * 2)
            pygame.draw.rect(shape, WHITE, double, border_radius=28)
            pygame.draw.rect(big, (4, 44, 140, 120), double, border_radius=28)
            pygame.draw.rect(big, (170, 226, 255, 120), double, 2, border_radius=28)
        blue.blit(pygame.transform.smoothscale(big, (W, STATUS_Y)), (0, 0))
        # keep the blue inside the cards only
        blue.blit(pygame.transform.smoothscale(shape, (W, STATUS_Y)), (0, 0),
                  special_flags=pygame.BLEND_RGBA_MULT)
        self.g_back = pygame.Surface((W, STATUS_Y), 0, self.screen)
        self.g_back.fill(NIGHT)
        self.g_back.blit(blue, (0, 0))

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
        self.comms.maps_cb = self._on_maps
        self._set_focus()
        self.thread = threading.Thread(target=self.comms.run, daemon=True)
        self.thread.start()

    def _on_data(self, data):
        with self._lock:
            span = self._driver_span(data)
            data["driver_pos"] = None if span is None \
                else round((span[0] + span[1]) / 200.0, 1)
            self._data.update(data)
            self._news = True
            if data.get("pid") in (None, 0x1D):     # once per fuelling reading
                self._check_maps(data)
            self.dyno.feed(data)
        self.logger.update(data)

    def _on_maps(self, maps, message, busy):
        """
        Progress and results of a map read. Runs on the comms thread, so it
        only sets values; the window itself is opened by the main loop.
        """
        known = find_template(maps) if maps else None
        if known:
            message = 'ECU has the maps in "%s"' % known
            try:
                set_active(known)
            except OSError as exc:
                print("[dash] templates: %s" % exc)
        elif maps:
            message = "Maps read from the ECU. Save them as a template to keep them."
        with self._lock:
            self.map_msg, self.map_busy = message, busy
            if maps:
                self.maps = maps
                self.template = known
                self.unsaved = None if known else maps
                self.want_templates = not known
                for check in self.checks.values():
                    check.reset()

    @property
    def showing_unsaved(self):
        """Maps just read are on screen, rather than a saved template."""
        return self.unsaved is not None and self.maps is self.unsaved

    def _open_templates(self):
        self.template_list = list_templates()
        self.template_top = 0
        self.modal = Modal.TEMPLATES
        self.modal_rects = {}

    def _use_template(self, name):
        maps = load_template(name)
        if maps is None:
            self.map_msg = 'Cannot use "%s"' % name
            return
        with self._lock:
            self.maps, self.template = maps, name
            for check in self.checks.values():
                check.reset()
            self.map_msg = 'Showing "%s"' % name
        if self.comms:
            self.comms.sim_maps = maps
        try:
            set_active(name)
        except OSError as exc:
            self.map_msg = "Cannot remember choice: %s" % exc.strerror

    def _save_unsaved(self, name):
        """Keep the maps just read. On success, show them live."""
        try:
            saved = save_template(name, self.unsaved)
        except (OSError, MapError) as exc:
            self.map_msg = "Not saved: %s" % exc
            self._open_templates()
            return
        with self._lock:
            self.maps, self.template, self.unsaved = self.unsaved, saved, None
            for check in self.checks.values():
                check.reset()
            self.map_msg = 'Saved "%s"' % saved
        self.modal = Modal.NONE
        self.page = Page.MAPS
        self._set_focus()

    def _read_maps(self):
        if self.comms is None or self._state is not ConnectionState.CONNECTED:
            self.map_msg = "Connect to the ECU first"
            return
        self.map_msg, self.map_busy = "Reading maps", True
        self.comms.request_maps()

    def _driver_span(self, data):
        """
        Where the engine is along the driver map's pedal axis, (lowest,
        highest) in /100 %. Worked back from the demand the ECU reports, as
        pedals differ in how many tracks they have and which way those run.
        """
        demand, rpm = data.get("driver_demand_raw"), data.get("rpm_raw")
        if None in (demand, rpm):
            return None
        return self.maps["driver"].locate(demand, rpm)

    def _check_maps(self, data):
        """Does each map give what the ECU reports?"""
        rpm = data.get("rpm_raw")
        if rpm is None or rpm < 400:
            return
        air = {n: data.get("air_mass_%s_raw" % n) for n in ("map", "maf")}
        limit = data.get("smoke_limit_raw")
        if limit is not None and None not in air.values():
            m = self.maps["smoke"]
            self.checks["smoke"].update(
                {n: m.lookup(a, rpm) for n, a in air.items()}, limit)
        limit = data.get("torque_limit_raw")
        if limit is not None:
            self.checks["torque"].update(
                {"": self.maps["torque"].lookup(rpm)}, limit)
        # The position comes from the demand, so all that can be tested here
        # is whether this map is able to give it.
        span = self._driver_span(data)
        if span is not None:
            self.checks["driver"].update(
                {"": self.maps["driver"].lookup(span[0], rpm)},
                data["driver_demand_raw"])

    def _on_state(self, state):
        live = state in (ConnectionState.CONNECTED, ConnectionState.DEMO)
        with self._lock:
            self._state = state
            self._news = True
            if state is not ConnectionState.CONNECTED:
                self.map_busy = False
            if not live:
                self._data = {}         # old readings must not look live
                if self.dyno.state != "idle":
                    self.dyno.cancel("Lost the ECU")
        if not live:
            self.logger.update({})      # nor be recorded as if they were

    # ---- main loop ------------------------------------------------------
    def run(self):
        try:
            while True:
                if self._handle_events():
                    self._news = True
                with self._lock:
                    data = dict(self._data)
                    state = self._state
                    news, self._news = self._news, False

                self._follow(data.get("rpm"))

                if self.in_splash:
                    self._draw_splash()
                    if time.monotonic() - self.splash_start >= self.SPLASH_SECONDS:
                        self.in_splash = False
                else:
                    # if the window was closed during the read, bring it back,
                    # but never on top of something else
                    if self.want_templates and self.modal in (
                            Modal.NONE, Modal.TEMPLATES):
                        self.want_templates = False
                        if self.modal is Modal.NONE:
                            self._open_templates()
                    self._dyno_collect()
                    if news or self._stale():
                        self._drawn = time.monotonic()
                        self._draw(data, state)
                self.clock.tick(FPS)
        except KeyboardInterrupt:
            self._quit()

    def _follow(self, rpm):
        """Glide the band towards the last reading."""
        now = time.monotonic()
        gap = float(rpm or RPM_MIN) - self.smooth_rpm
        if abs(gap) < 2.0:
            self.smooth_rpm += gap
        else:
            self.smooth_rpm += gap * (1.0 - math.exp(
                (self._followed - now) / RPM_LAG))
        self._followed = now

    def _stale(self):
        """Does the screen need drawing again with no new reading or touch?"""
        if self.page is Page.GAUGE and self._lit() != self._shown:
            return True
        return time.monotonic() - self._drawn >= IDLE_REDRAW

    def _handle_events(self):
        """Act on touches and keys. True if there were any."""
        events = pygame.event.get()
        for ev in events:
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
                # SDL sends a finger as a mouse click too: act on it once.
                # The wheel counts as buttons 4 and 5.
                if getattr(ev, "touch", False) or getattr(ev, "button", 1) != 1:
                    continue
                if ev.type == pygame.FINGERDOWN:
                    pos = (int(ev.x * W), int(ev.y * H))
                else:
                    pos = ev.pos
                self._on_touch(pos)
        return bool(events)

    def _on_touch(self, pos):
        if self.in_splash:
            return
        if self.modal is Modal.DRIVE:
            for idx, rect in enumerate(self.drive_rects):
                if rect.collidepoint(pos):
                    self.chosen_drive = self.drive_list[idx]
                    # sets the mode too: the keyboard may last have been used
                    # for a template or a Wi-Fi password
                    if self.drive_for == "dyno":
                        self._dyno_copy(self.chosen_drive)
                        return
                    self._open_keyboard("filename", "",
                                        datetime.now().strftime("log_%d%b_%H%M").lower())
                    return
            for name, rect in self.modal_rects.items():
                if rect and rect.collidepoint(pos):
                    self._modal_action(name)
                    return
            return

        if self.modal is Modal.KEYBOARD:
            for key, rect in self.kb_rects.items():
                if rect.collidepoint(pos):
                    self._keyboard_key(key)
                    return
            return

        if self.modal is Modal.NETWORK:
            for ssid, rect in self.forget_rects:
                if rect.collidepoint(pos):
                    self._network_forget(ssid)
                    return
            for entry, rect in self.net_rects:
                if rect.collidepoint(pos):
                    self._network_pick(entry)
                    return
            for name, rect in self.modal_rects.items():
                if rect and rect.collidepoint(pos):
                    if name == "rescan":
                        self._refresh_network(rescan=True)
                    else:
                        self._modal_action(name)
                    return
            return

        if self.modal is Modal.TEMPLATES:
            for name, rect in self.template_rects:
                if rect.collidepoint(pos):
                    self._use_template(name)
                    return
            for name, rect in self.modal_rects.items():
                if rect.collidepoint(pos):
                    if name == "read":
                        self._read_maps()
                    elif name == "save":
                        self._open_keyboard("template", "Name for this template",
                                            datetime.now().strftime("ecu_%d%b_%H%M").lower())
                    elif name == "more":
                        self.template_top += self.TEMPLATE_ROWS
                        if self.template_top >= len(self.template_list):
                            self.template_top = 0
                    else:
                        self._modal_action(name)
                    return
            return

        if self.modal is Modal.DYNO:
            for key, rect in self.modal_rects.items():
                if rect.collidepoint(pos):
                    self._dyno_setup_key(key)
                    return
            return

        if self.modal is Modal.FORMULA:
            for key, rect in self.edit_rects.items():
                if rect.collidepoint(pos):
                    self._formula_key(key)
                    return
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
        elif self.r_rec.collidepoint(pos):
            self._record_button()
        elif self.r_page.collidepoint(pos):
            self._toggle_page()
        elif self.page is Page.MAPS:
            if self.r_template.collidepoint(pos):
                self._open_templates()
                return
            for kind, rect in self.r_tabs.items():
                if rect.collidepoint(pos):
                    self.map_kind = kind
                    self._set_focus()
                    return
            if self.map_kind == "smoke" and self.r_grid.collidepoint(pos):
                self.show_lambda = not self.show_lambda
        elif self.page is Page.DYNO:
            for name, rect in self.dyno_rects.items():
                if rect.collidepoint(pos):
                    self._dyno_button(name)
                    return
        elif self.page is Page.RAW:
            for name, rect in self.row_rects:
                if rect.collidepoint(pos):
                    self._edit_formula(name)
                    return
            # tapping the scrollbar strip on the right scrolls
            if pos[0] > W - 40:
                if pos[1] < H / 2:
                    self.scroll = max(0, self.scroll - 1)
                else:
                    self.scroll += 1

    def _record_button(self):
        """RECORD starts the drive picker; STOP ends the recording."""
        if self.saving:
            return
        if self.logger.recording:
            self._aside(self.logger.stop)
            return
        self._pick_drive("log")

    def _aside(self, job):
        """Finish a file off the screen's thread: a slow stick takes seconds."""
        self.saving = True

        def work():
            try:
                job()
            finally:
                self.saving = False

        threading.Thread(target=work, daemon=True).start()

    def _pick_drive(self, purpose):
        self.drive_for = purpose
        self.drive_list = list_drives()
        self.chosen_drive = None
        self.modal = Modal.DRIVE
        self.modal_rects = {}

    def _open_keyboard(self, mode, title, text="", mask=False):
        self.kb_mode = mode
        self.kb_title = title
        self.kb_text = text
        self.kb_mask = mask
        self.kb_layer = "lower"
        self.modal = Modal.KEYBOARD

    def _keyboard_key(self, key):
        if key == "__cancel__":
            self.modal = {"wifi": Modal.NETWORK,
                          "template": Modal.TEMPLATES}.get(self.kb_mode, Modal.NONE)
            self.kb_text = ""
        elif key == "__back__":
            self.kb_text = self.kb_text[:-1]
        elif key == "__clear__":
            self.kb_text = ""
        elif key == "__space__":
            if len(self.kb_text) < 63:
                self.kb_text += " "
        elif key == "__shift__":
            self.kb_layer = "lower" if self.kb_layer == "upper" else "upper"
        elif key == "__sym__":
            self.kb_layer = "lower" if self.kb_layer == "sym" else "sym"
        elif key == "__ok__":
            self._keyboard_commit()
        elif len(self.kb_text) < 63:
            self.kb_text += key
            if self.kb_layer == "upper":     # one capital, as a phone does
                self.kb_layer = "lower"

    def _keyboard_commit(self):
        if self.kb_mode == "wifi":
            ssid, password = self.wifi_target, self.kb_text
            self.kb_text = ""
            self.modal = Modal.NETWORK
            self.net_busy = "Joining %s ..." % ssid
            self.net_msg = ""

            def join():
                ok, msg = network.connect_new(ssid, password)
                self.net_busy = ""
                self.net_msg = ("Connected to %s" % ssid) if ok else msg
                self._refresh_network()

            threading.Thread(target=join, daemon=True).start()
        elif self.kb_mode == "template":
            name, self.kb_text = self.kb_text, ""
            if self.unsaved:
                self._save_unsaved(name)
            else:
                self.modal = Modal.TEMPLATES
        else:
            if self.chosen_drive:
                if not self.logger.start(self.chosen_drive["path"], self.kb_text):
                    print("[dash] could not start recording")
            self.modal = Modal.NONE
            self.kb_text = ""

    # ---- network ---------------------------------------------------------
    def _open_network(self):
        self.modal = Modal.NETWORK
        self.modal_rects = {}
        self.net_msg = ""
        self._refresh_network(rescan=True)

    def _refresh_network(self, rescan=False):
        """Read status and scan, off the render thread so the UI keeps moving."""
        if rescan:
            self.net_busy = "Scanning ..."

        def work():
            try:
                self.net_status = network.status()
                self.net_list = network.scan(rescan=rescan)
                self.net_saved = network.saved_details()
            except Exception as exc:
                self.net_msg = str(exc)[:80]
            finally:
                self.net_busy = ""

        threading.Thread(target=work, daemon=True).start()

    def _network_forget(self, ssid):
        self.net_busy = "Forgetting %s ..." % ssid

        def go():
            ok, msg = network.forget(ssid)
            self.net_busy = ""
            self.net_msg = ("Forgot %s" % ssid) if ok else msg
            self._refresh_network()

        threading.Thread(target=go, daemon=True).start()

    def _network_pick(self, entry):
        """Tapping a network: join a saved one directly, else ask for a key."""
        if entry["active"]:
            return
        if entry.get("absent"):
            self.net_msg = "%s is not in range" % entry["ssid"]
            return
        if entry["saved"]:
            ssid = entry["ssid"]
            self.net_busy = "Connecting to %s ..." % ssid
            self.net_msg = ""

            def go():
                ok, msg = network.connect_saved(ssid)
                self.net_busy = ""
                self.net_msg = ("Connected to %s" % ssid) if ok else msg
                self._refresh_network()

            threading.Thread(target=go, daemon=True).start()
        elif entry["secure"]:
            self.wifi_target = entry["ssid"]
            self._open_keyboard("wifi", "Password for %s" % entry["ssid"],
                                mask=True)
        else:
            self.wifi_target = entry["ssid"]
            self._keyboard_commit()

    def _edit_formula(self, name):
        """Open the scaling editor for one sensor."""
        sd = self.sensors.get(name)
        if not sd:
            return
        self.edit_sensor = name
        self.edit_text = sd.formula_text
        self.edit_msg = ""
        self.modal = Modal.FORMULA

    def _formula_key(self, key):
        if key == "__cancel__":
            self.modal = Modal.NONE
            self.edit_sensor = None
        elif key == "__back__":
            self.edit_text = self.edit_text[:-1]
        elif key == "__clear__":
            self.edit_text = ""
        elif key == "__reset__":
            self.edit_text = "raw"
        elif key == "__save__":
            ok, msg = save_formula(self.edit_sensor, self.edit_text)
            if not ok:
                self.edit_msg = msg
                return
            # reload here and in the comms thread so the change is live
            self.sensors = load_sensors()
            self.sensor_names = [n for n, sd in self.sensors.items() if sd.enabled]
            if self.comms:
                self.comms.reload_sensors()
            self.modal = Modal.NONE
            self.edit_sensor = None
        elif len(self.edit_text) < 48:
            self.edit_text += key

    def _preview_formula(self, raw):
        """Apply the formula being typed to a raw value, for the live preview."""
        if raw is None:
            return None, "no raw value yet"
        try:
            from sensor_config import _compile
            fn = _compile(self.edit_text or "raw")
        except Exception as exc:
            return None, str(exc).replace("unsafe formula: ", "not valid: ")
        value = fn(raw)
        if value is None:
            return None, "does not evaluate"
        return value, ""

    def _toggle_page(self):
        order = [Page.GAUGE, Page.MAPS, Page.DYNO, Page.RAW]
        if self.page is Page.DYNO and self.dyno.state != "idle":
            with self._lock:
                self.dyno.cancel()
        self.page = order[(order.index(self.page) + 1) % len(order)]
        self.scroll = 0
        self._set_focus()

    def _set_focus(self):
        """Poll what the map on screen needs faster than the rest."""
        if self.comms:
            self.comms.focus = {Page.MAPS: self.map_kind,
                                Page.DYNO: "dyno"}.get(self.page)

    def _modal_action(self, name):
        if name == "cancel":
            self.modal = Modal.NONE
        elif name == "network":
            self._open_network()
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
        self.logger.shutdown()
        if self.touch:
            self.touch.stop()
        if self.fb:
            self.fb.close()
        pygame.quit()
        sys.exit(0)

    def _shutdown(self):
        if self.comms:
            self.comms.stop()
        self.logger.shutdown()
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
            pygame.draw.circle(sc, DARK, (cx, cy), 142)
            pygame.draw.circle(sc, (150, 205, 255), (cx, cy), 142, 5)
            t1 = self.f_splash.render("WYATT", True, WHITE)
            sc.blit(t1, (cx - t1.get_width() // 2, cy - 30))
            t2 = self.f_sub.render("DS SOLUTIONS", True, (150, 205, 255))
            sc.blit(t2, (cx - t2.get_width() // 2, cy + 18))

        bar_w, bar_x, bar_y = 480, (W - 480) // 2, H - 62
        pygame.draw.rect(sc, DARK, (bar_x, bar_y, bar_w, 6), border_radius=3)
        pygame.draw.rect(sc, (150, 205, 255),
                         (bar_x, bar_y, max(6, int(bar_w * progress)), 6),
                         border_radius=3)
        lbl = self.f_small.render("TD5 Dashboard  v4.0", True, DIM)
        sc.blit(lbl, (W // 2 - lbl.get_width() // 2, bar_y + 14))
        self._present()

    # ---- main draw ------------------------------------------------------
    def _draw(self, data, state):
        sc = self.screen
        self._last_data = data
        if self.page is not Page.GAUGE:     # that one covers all of it
            sc.fill(BG)
        if self.page is Page.GAUGE:
            self._draw_gauge_page(sc, data)
        elif self.page is Page.MAPS:
            self._draw_map_page(sc, data)
        elif self.page is Page.DYNO:
            self._draw_dyno_page(sc, data)
        else:
            self._draw_raw_page(sc, data)
        self._draw_status(sc, state)
        if self.modal is not Modal.NONE:
            self._draw_modal(sc, state)
        self._present()

    # ---- gauge page -----------------------------------------------------
    def _lit(self):
        """How many shift lights and band segments are lit at this moment."""
        frac = rpm_fraction(self.smooth_rpm)
        if frac >= REDLINE:
            on = math.sin(time.monotonic() * FLASH_HZ * 2 * math.pi) > 0
            return (9, N_SEG) if on else (0, 0)
        return (sum(frac >= (i + 1) / 9.0 for i in range(9)),
                sum(frac >= i / float(N_SEG - 1) for i in range(N_SEG)))

    def _draw_gauge_page(self, sc, data):
        self._shown = lights, segments = self._lit()
        sc.blit(self.g_back, (0, 0))
        sc.blit(self.light_strips[lights], (0, 0))
        sc.blit(self.bands[segments], self.band_box)
        self._draw_rpm_speed(sc, data, rpm_fraction(self.smooth_rpm))
        self._draw_cells(sc, data)

    def _draw_rpm_speed(self, sc, data, frac):
        text = self.f_rpm.render(fmt(data.get("rpm"), "{:.0f}"), True, WHITE)
        cy = 266
        # digits stay put: they are lined up on the right
        box = text.get_rect(midright=(640, cy))
        if frac > 0.78:
            pygame.draw.rect(sc, R_LIT, (box.x - 14, 212, box.w + 28, 110),
                             border_radius=18)
        sc.blit(text, box)
        sc.blit(self.f_mb.render("rpm", True, ICE), (664, 286))

        text = self.f_rpm.render(fmt(data.get("speed"), "{:.0f}"), True, WHITE)
        sc.blit(text, text.get_rect(midright=(940, cy)))
        sc.blit(self.f_mb.render("km/h", True, ICE), (952, 286))

    def _draw_cells(self, sc, data):
        econ_unit = data.get("fuel_econ_unit") or ""
        cells = [
            ("COOLANT", fmt(data.get("coolant_temp"), "{:.0f}"), "C"),
            ("BOOST", fmt(data.get("boost_bar"), "{:+.2f}"), "bar"),
            ("BATTERY", fmt(data.get("battery"), "{:.1f}"), "V"),
            ("INJ QTY", fmt(data.get("inj_qty"), "{:.1f}"), "mg"),
            ("MAF", fmt(data.get("maf"), "{:.1f}"), "kg/h"),
            ("AFR", fmt(data.get("afr"), "{:.1f}"), ""),
            ("FUEL ECON", fmt(data.get("fuel_econ"), "{:.1f}"), econ_unit),
            ("AIR TEMP", fmt(data.get("air_temp"), "{:.0f}"), "C"),
        ]
        for card, (label, value, unit) in zip(self.cards, cells):
            sc.blit(self.f_cname.render(label, True, ICE), (card.x + 14, card.y + 7))
            right = card.right - 14
            if unit:
                text = self.f_cname.render(unit, True, ICE)
                sc.blit(text, text.get_rect(bottomright=(right, card.bottom - 11)))
                right -= text.get_width() + 7
            text = self.f_cell.render(value, True, WHITE)
            sc.blit(text, text.get_rect(bottomright=(right, card.bottom)))

    # ---- map page -------------------------------------------------------
    def _draw_map_page(self, sc, data):
        kind = self.map_kind
        rpm = data.get("rpm_raw")
        if kind == "torque":
            x = rpm
            self._draw_curve(sc, data, self.maps[kind], rpm)
        else:
            if kind == "driver":
                x = self._driver_span(data)
            else:
                x = data.get("air_mass_%s_raw" % self.checks["smoke"].best)
            self._draw_grid(sc, data, self.maps[kind], kind, x, rpm)
        self._draw_map_side(sc, data, kind, x, rpm)

    def _draw_grid(self, sc, data, table, kind, x, rpm):
        using = {}
        if None not in (x, rpm):
            # the driver map gives a span: light everything it touches
            lo, hi = x if kind == "driver" else (x, x)
            for at in [lo, hi] + [a for a in table.x if lo < a < hi]:
                for cell, share in table.weights(at, rpm).items():
                    using[cell] = max(share, using.get(cell, 0.0))
        lam = kind == "smoke" and self.show_lambda
        ncol, nrow = len(table.x), len(table.y)
        cw, ch = GRID_W / float(ncol), GRID_H / float(nrow)

        def column(c):
            return pygame.Rect(round(GRID_X + c * cw), 4, int(cw) - 2, 26)

        def line(r):
            return pygame.Rect(4, round(GRID_Y + r * ch), GRID_X - 10, int(ch) - 2)

        def cell(r, c):
            return pygame.Rect(round(GRID_X + c * cw), round(GRID_Y + r * ch),
                               int(cw) - 2, int(ch) - 2)

        def heading(on, text, box, live=False):
            """Axis value, picked out in white where the engine is now."""
            if live:
                pygame.draw.rect(on, WHITE, box, border_radius=4)
            surf = self.f_axis.render(text, True, BLACK if live else WHITE)
            on.blit(surf, surf.get_rect(center=box.center))

        per = 10.0 if kind == "smoke" else 100.0
        across = ["%g" % round(a / per, 1) + ("%" if kind == "driver" else "")
                  for a in table.x]

        # The map itself only changes with the template, so it is drawn once
        if self.grid is None or self.grid[0] is not table or self.grid[1] != lam:
            sheet = pygame.Surface((SIDE_X, STATUS_Y), 0, self.screen)
            sheet.fill(BG)
            sheet.blit(self.f_axis.render("rpm", True, LABEL), (14, 7))
            for c, text in enumerate(across):
                heading(sheet, text, column(c))
            for r, n in enumerate(table.y):
                heading(sheet, str(n), line(r))
            self._draw_values(sheet, table, lam, cell)
            self.grid = (table, lam, sheet)
        sc.blit(self.grid[2], (0, 0))

        live = {k: w for k, w in using.items() if w > 0.005}
        for c in {c for _, c in live}:
            heading(sc, across[c], column(c), True)
        for r in {r for r, _ in live}:
            heading(sc, str(table.y[r]), line(r), True)
        # White round the cells in use, thickest on the one that counts most.
        # Mostly over the gaps, to stay clear of the numbers.
        best = max(live.values(), default=0.0)
        for (r, c), share in sorted(live.items(), key=lambda kw: kw[1]):
            edge, rect = 6 if share == best else 4, cell(r, c).inflate(6, 6)
            pygame.draw.rect(sc, BLACK, rect, edge + 1)
            pygame.draw.rect(sc, WHITE, rect, edge)

    def _draw_values(self, sc, table, lam, cell):
        """Every value of a map on its colour."""
        box = cell(0, 0)
        font = self.f_grid if box.w >= 68 and box.h >= 26 else \
            self.f_row if box.w >= 50 and box.h >= 20 else self.f_lbl
        shown = [[table.cell_lambda(r, c) if lam else table.z[r][c] / 100.0
                  for c in range(len(table.x))] for r in range(len(table.y))]
        # Fuel is coloured across this map's own range, less than nothing
        # (overrun) counting as nothing. Lambda keeps one scale for every
        # map, so a colour always means the same mixture.
        flat = [max(0.0, v) for row in shown for v in row if v is not None]
        lo, hi = (LEAN, RICH) if lam else (min(flat), max(flat))
        for r, row in enumerate(shown):
            for c, value in enumerate(row):
                heat = 0.0 if value is None else \
                    (max(0.0, value) - lo) / float(hi - lo or 1)
                rect = cell(r, c)
                pygame.draw.rect(sc, scale_colour(heat), rect)
                text = "--" if value is None else \
                    "%.2f" % value if lam else "%.1f" % value
                surf = font.render(text, True, BLACK)
                sc.blit(surf, surf.get_rect(center=rect.center))

    def _draw_curve(self, sc, data, table, rpm):
        """The torque map is one row, so it reads better as a line."""
        left, right, top, bottom = GRID_X, GRID_X + GRID_W - 14, 36, 488
        x0, x1 = table.x[0], table.x[-1]
        peak = max(table.z[0]) / 100.0
        ymax = 10.0 * math.ceil((peak + 4) / 10.0)

        def px(n):
            n = max(x0, min(x1, n))
            return int(left + (right - left) * (n - x0) / float(x1 - x0))

        def py(mg):
            return int(bottom - (bottom - top) * max(0.0, min(ymax, mg)) / ymax)

        pygame.draw.rect(sc, FIELD, (left, top, right - left, bottom - top))
        sc.blit(self.f_axis.render("mg", True, LABEL), (14, 7))
        for mg in range(0, int(ymax) + 1, 10):
            pygame.draw.line(sc, LINE, (left, py(mg)), (right, py(mg)), 1)
            lab = self.f_axis.render(str(mg), True, WHITE)
            sc.blit(lab, (left - 12 - lab.get_width(), py(mg) - 11))
        for n in range(500 * math.ceil(x0 / 500.0), x1 + 1, 500):
            pygame.draw.line(sc, LINE, (px(n), top), (px(n), bottom), 1)
            lab = self.f_axis.render(str(n), True, WHITE)
            sc.blit(lab, (min(px(n) - lab.get_width() // 2,
                              SIDE_X - 12 - lab.get_width()), bottom + 8))

        active = data.get("limiter") == "TORQUE"
        points = [(px(n), py(v / 100.0)) for n, v in zip(table.x, table.z[0])]
        pygame.draw.lines(sc, Y_LIT if active else SOFT,
                          False, points, 6 if active else 4)
        zs = [max(0, v) for v in table.z[0]]
        low, span = min(zs), float(max(1, max(zs) - min(zs)))
        using = {c for _, c in table.weights(rpm)} if rpm is not None else set()
        for i, ((x, y), v) in enumerate(zip(points, table.z[0])):
            on = i in using
            pygame.draw.circle(sc, WHITE if on else FIELD, (x, y), 11 if on else 9)
            pygame.draw.circle(sc, scale_colour((max(0, v) - low) / span), (x, y), 7)
            lab = self.f_axis.render("%.1f" % (v / 100.0), True, WHITE)
            before = points[i - 1][1] if i else y
            after = points[i + 1][1] if i + 1 < len(points) else y
            lx = x - lab.get_width() // 2
            if y - before > 25 and (after - y > 25 or i + 1 == len(points)):
                lx, ly = x + 12, y - 30         # falling steeply: to the right
            elif y - before > 25 and y - after > 25:
                ly = y + 11                     # bottom of a dip
            else:                               # close together: alternate
                ly = y - 32 if i % 2 == 0 else y + 13
            at = (min(lx, SIDE_X - 10 - lab.get_width()), ly)
            if on:
                pygame.draw.rect(sc, WHITE, (at[0] - 5, at[1] - 1,
                                             lab.get_width() + 10,
                                             lab.get_height() + 2), 2, border_radius=4)
            sc.blit(lab, at)

        if rpm is None:
            return
        x = px(rpm)
        pygame.draw.line(sc, SOFT, (x, top), (x, bottom), 1)
        pygame.draw.circle(sc, Y_LIT, (x, py(table.lookup(rpm) / 100.0)), 9)
        iq = data.get("inj_qty")
        if iq is not None:
            pygame.draw.circle(sc, BLACK, (x, py(iq)), 11)
            pygame.draw.circle(sc, WHITE, (x, py(iq)), 8)
        pygame.draw.circle(sc, WHITE, (left + 14, bottom - 48), 7)
        sc.blit(self.f_small.render("injected now", True, SOFT),
                (left + 28, bottom - 57))
        pygame.draw.circle(sc, Y_LIT, (left + 14, bottom - 24), 7)
        sc.blit(self.f_small.render("limit now", True, SOFT),
                (left + 28, bottom - 33))

    def _draw_map_side(self, sc, data, kind, x, rpm):
        table, check = self.maps[kind], self.checks[kind]
        colour, text = LIMITER_INFO.get(data.get("limiter"), (DIM, "--"))
        sc.blit(self.f_tag.render("FUEL SET BY", True, LABEL), (SIDE_X, 8))
        name = self.f_mb.render(text, True, ink_on(colour))
        pygame.draw.rect(sc, colour, (SIDE_X, 28, name.get_width() + 20, 31),
                         border_radius=5)
        sc.blit(name, (SIDE_X + 10, 31))

        iq = data.get("inj_qty")
        reported = data.get({"smoke": "smoke_limit", "driver": "driver_demand",
                             "torque": "torque_limit"}[kind])
        if kind == "driver":        # the most this map can ask for here
            calc = None if rpm is None else table.lookup(table.x[-1], rpm) / 100.0
        else:
            calc = None if None in (x, rpm) else table.lookup(x, rpm) / 100.0
        room = None if None in (iq, reported) else reported - iq
        rows = [("RPM", fmt(rpm, "{:d}"), "")]
        if kind == "smoke":
            rows.append(("AIR (%s)" % check.best.upper(),
                         fmt(None if x is None else x / 10.0, "{:.0f}"), "mg"))
        elif kind == "driver":
            ends = [None] if x is None else sorted({round(a / 100.0) for a in x})
            rows.append(("MAP POSITION",
                         "-".join(fmt(a, "{:.0f}") for a in ends), "%"))
        else:
            rows.append(("DRIVER ASKS",
                         fmt(data.get("driver_demand"), "{:.1f}"), "mg"))
        rows += [
            ("INJECTED", fmt(iq, "{:.1f}"), "mg"),
            ("LAMBDA (MAF)", fmt(data.get("lambda"), "{:.2f}"), "")
            if kind == "smoke" else ("ROOM LEFT", fmt(room, "{:+.1f}"), "mg"),
            ("FULL PEDAL GIVES" if kind == "driver" else "THIS MAP GIVES", fmt(calc, "{:.1f}"), "mg"),
            ("ECU REPORTS", fmt(reported, "{:.1f}"), "mg"),
        ]
        hz = self.f_lbl.render(fmt(data.get("sample_hz"), "{:.1f}") + "/s",
                               True, DIM)
        sc.blit(hz, (W - 12 - hz.get_width(), 10))
        y = 64
        for label, value, unit in rows:
            sc.blit(self.f_tag.render(label, True, LABEL), (SIDE_X, y - 1))
            val = self.f_mh.render(value, True, WHITE)
            sc.blit(val, (SIDE_X, y + 14))
            if unit:
                sc.blit(self.f_lbl.render(unit, True, DIM),
                        (SIDE_X + val.get_width() + 7, y + 27))
            y += 49
        if kind == "smoke":         # beside the air mass it belongs to
            sc.blit(self.f_tag.render("VE", True, LABEL), (SIDE_X + 122, 112))
            val = self.f_mh.render(fmt(data.get("ve"), "{:.0f}"), True, WHITE)
            sc.blit(val, (SIDE_X + 122, 127))
            sc.blit(self.f_lbl.render("%", True, DIM),
                    (SIDE_X + 129 + val.get_width(), 140))

        ok = check.matches
        if table.source == "demo":
            note = ("Example map, not yours", WARN_C)
        elif ok is None:
            note = ("Checking map...", DIM)
        elif ok and kind == "driver":
            note = ("From ECU demand", DIM)
        else:
            note = ("Map matches ECU", OK_C) if ok else ("Map does not match", ERR_C)
        notes = [note]
        if kind == "smoke":
            if x is not None and x > table.x[-1]:
                notes.append(("Air is off the map", Y_LIT))
            else:
                notes.append(("Showing %s. Tap map" % (
                    "lambda" if self.show_lambda else "mg"), DIM))
        for text, col in notes:
            sc.blit(self.f_small.render(text, True, col), (SIDE_X, y + 4))
            y += 22

        rect = self.r_template
        warn = self.showing_unsaved or self.template is None
        pygame.draw.rect(sc, KEY, rect, border_radius=5)
        pygame.draw.rect(sc, WARN_C if warn else EDGE, rect,
                         2 if warn else 1, border_radius=5)
        sc.blit(self.f_tag.render("TEMPLATE", True, LABEL),
                (rect.x + 10, rect.y + 6))
        name = "NOT SAVED" if self.showing_unsaved else self.template or "none"
        sc.blit(self.f_btn.render(name if len(name) < 19 else name[:17] + "..",
                                  True, WHITE), (rect.x + 10, rect.y + 24))

        # a tab lights up in its own colour while its map is setting the fuel
        for name, rect in self.r_tabs.items():
            chosen = name == kind
            setting = data.get("limiter") == name.upper()
            pygame.draw.rect(sc, WHITE if chosen else KEY,
                             rect, border_radius=5)
            pygame.draw.rect(sc, LIMITER_INFO[name.upper()][0] if setting
                             else EDGE, rect, 4 if setting else 1,
                             border_radius=5)
            lab = self.f_lbl.render(name.upper(), True,
                                    BLACK if chosen else WHITE)
            sc.blit(lab, (rect.centerx - lab.get_width() // 2,
                          rect.centery - lab.get_height() // 2))

    # ---- raw page -------------------------------------------------------
    def _draw_raw_page(self, sc, data):
        head_h = 30
        pygame.draw.rect(sc, PANEL, (0, 0, W, head_h))
        pygame.draw.line(sc, LINE, (0, head_h), (W, head_h), 1)
        cols = [(12, "SENSOR"), (196, "PID"), (262, "FORMULA  (tap a row to edit)"),
                (546, "VALUE"), (722, "RAW"), (886, "UNIT")]
        for x, title in cols:
            sc.blit(self.f_lbl.render(title, True, DIM), (x, 8))

        row_h = 35
        top = head_h + 2
        self.row_rects = []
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
            # the whole row is a touch target for the scaling editor
            self.row_rects.append((name, pygame.Rect(0, y, W - 40, row_h)))

            value = data.get(name)
            raw = data.get(name + "_raw")
            vcol = WHITE if value is not None else DIM

            ty = y + 9
            sc.blit(self.f_row.render(name[:22], True, SOFT), (12, ty))
            sc.blit(self.f_row.render("0x%02X" % sd.pid, True, DIM), (196, ty))
            sc.blit(self.f_row.render(sd.formula_text[:32], True, LABEL),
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

    # ---- dyno page ------------------------------------------------------
    def _dyno_collect(self):
        """Take a finished run or coast from the recorder, off its thread."""
        with self._lock:
            run, self.dyno.result = self.dyno.result, None
            coast, self.dyno.coast_result = self.dyno.coast_result, None
            if self.dyno.message:
                self.dyno_msg, self.dyno.message = self.dyno.message, ""
        if coast:
            first = self.dyno_set.get("coast")
            both = first and not first.get("both")
            if both:
                coast = dict(dyno.average_coast(first, coast), both=True)
            self.dyno_set["coast"] = coast
            self.dyno_msg = "Coast test done, both ways averaged" if both else \
                "Coast test done. Do it again the other way"
            self._dyno_store()
        if run:
            self.dyno_last, self.dyno_run = self.dyno_run, run
            self.dyno_msg = ""
            self._dyno_keep(run)

    def _dyno_keep(self, run):
        try:
            self.dyno_saved = dyno.save_run(run)
        except OSError as exc:
            self.dyno_saved = None
            self.dyno_msg = "Not saved: %s" % exc.strerror

    def _dyno_store(self):
        try:
            dyno.save_settings(self.dyno_set)
        except OSError as exc:
            self.dyno_msg = "Settings not saved: %s" % exc.strerror

    def _dyno_button(self, name):
        busy = self.dyno.state != "idle"
        if name == "start":
            if not busy and not self.dyno_set["weight_kg"]:
                self.dyno_msg = "Set the weight first"
                self.modal, self.modal_rects = Modal.DYNO, {}
                return
            self.dyno_msg = ""
            with self._lock:
                self.dyno.cancel() if busy else self.dyno.arm()
        elif busy:
            return
        elif name == "setup":
            self.modal, self.modal_rects = Modal.DYNO, {}
        elif name == "compare" and self.dyno_run:
            # tap once to keep this run as the dashed one, again to drop it
            self.dyno_ref = None if self.dyno_ref is self.dyno_run \
                else self.dyno_run
            try:
                dyno.save_reference(self.dyno_ref)
            except OSError as exc:
                self.dyno_msg = "Not saved: %s" % exc.strerror
        elif name == "both" and self.dyno_run and self.dyno_last:
            try:
                run = dyno.average(self.dyno_last, self.dyno_run)
            except ValueError as exc:
                self.dyno_msg = str(exc)
                return
            self.dyno_last, self.dyno_run = None, run
            self.dyno_msg = ""
            self._dyno_keep(run)
        elif name == "usb" and self.dyno_saved:
            self._pick_drive("dyno")

    def _dyno_copy(self, drive):
        self.modal = Modal.NONE
        if self.saving:
            self.dyno_msg = "Still saving, try again"
            return
        source = self.dyno_saved
        self.dyno_msg = "Copying to %s ..." % drive["label"]

        def copy():
            try:
                with open(source, "rb") as src, open(os.path.join(
                        drive["path"], os.path.basename(source)), "wb") as dst:
                    dst.write(src.read())
                    dst.flush()
                    os.fsync(dst.fileno())
                self.dyno_msg = "Copied to %s" % drive["label"]
            except OSError as exc:
                self.dyno_msg = "Copy failed: %s" % exc.strerror

        self._aside(copy)

    def _dyno_setup_key(self, key):
        if key == "done":
            self.modal = Modal.NONE
            self._dyno_store()
        elif key == "coast":
            self.modal = Modal.NONE
            self._dyno_store()
            self.dyno_msg = ""
            with self._lock:
                self.dyno.arm_coast()
        elif key == "forget":
            self.dyno_set["coast"] = None
        else:
            name, step = key
            dyno.change(self.dyno_set, name, step)
            if name == "speed_pct":     # the coast was worked out with the old one
                self.dyno_set["coast"] = None

    DYNO_X, DYNO_Y, DYNO_W, DYNO_H = 58, 44, 690, 430
    KW_C, NM_C = (255, 186, 110), CYAN     # beside the chart, on blue

    def _draw_dyno_page(self, sc, data):
        state = self.dyno.state
        if state == "idle":
            self._draw_dyno_chart(sc)
        else:
            self._draw_dyno_live(sc, data, state)
        self._draw_dyno_side(sc, state)

    def _draw_dyno_live(self, sc, data, state):
        rpm = data.get("rpm") or 0
        top = rpm >= RPM_MAX - 200
        title, colour, lines = {
            "armed": ("READY", G_LIT, ["3rd gear, about 1500 rpm, level empty road.",
                                       "Then full throttle, and hold it."]),
            "pull": ("LIFT OFF" if top else "MEASURING", R_LIT if top else Y_LIT,
                     ["Hold full throttle. Lift off to finish."]),
            "coast_wait": ("COAST TEST", G_LIT, [
                "Get to about %d km/h, then neutral and clutch up."
                % dyno.COAST_FROM, "Leave the engine running. Do not brake."]),
            "coast": ("ROLLING", Y_LIT, ["Stay off the brake until %d km/h."
                                         % dyno.COAST_TO]),
        }[state]
        text = self.f_splash.render(title, True, colour)
        sc.blit(text, (404 - text.get_width() // 2, 70))
        for i, line in enumerate(lines):
            text = self.f_mb.render(line, True, WHITE)
            sc.blit(text, (404 - text.get_width() // 2, 146 + i * 32))
        for x, value, unit in ((230, data.get("rpm"), "rpm"),
                               (578, data.get("speed"), "km/h")):
            text = self.f_huge.render(fmt(value, "{:.0f}"), True, WHITE)
            sc.blit(text, (x - text.get_width() // 2, 250))
            text = self.f_mb.render(unit, True, LABEL)
            sc.blit(text, (x - text.get_width() // 2, 344))
        frac = rpm_fraction(rpm)
        pygame.draw.rect(sc, DARK, (58, 420, 690, 26), border_radius=5)
        if frac > 0:
            pygame.draw.rect(sc, colour, (58, 420, int(690 * frac), 26),
                             border_radius=5)

    def _draw_dyno_chart(self, sc):
        x0, y0, w, h = self.DYNO_X, self.DYNO_Y, self.DYNO_W, self.DYNO_H
        run, ref = self.dyno_run, self.dyno_ref
        if ref is run:
            ref = None
        pygame.draw.rect(sc, PAPER, (4, 4, SIDE_X - 18, STATUS_Y - 10),
                         border_radius=8)
        shown = [r for r in (ref, run) if r]
        if not shown:
            text = self.f_mh.render("No run yet", True, INK)
            sc.blit(text, (404 - text.get_width() // 2, 190))
            steps = ["1  SETUP: enter the weight as driven",
                     "2  SETUP: COAST TEST, once each way",
                     "3  START RUN, then full throttle in 3rd"]
            for i, line in enumerate(steps):
                sc.blit(self.f_mb.render(line, True, INK_SOFT),
                        (190, 246 + i * 36))
            return
        lo = min(r["points"][0]["rpm"] for r in shown) // 500 * 500
        hi = -(-max(r["points"][-1]["rpm"] for r in shown) // 500) * 500
        kw_top = -(-max(r["peak_kw"] for r in shown) * 1.08 // 20) * 20
        nm_top = -(-max(r["peak_nm"] for r in shown) * 1.08 // 50) * 50

        def px(n):
            return x0 + (n - lo) * w / float(hi - lo)

        for n in range(int(lo), int(hi) + 1, 500):
            pygame.draw.line(sc, RULE, (px(n), y0), (px(n), y0 + h))
            text = self.f_axis.render(str(n), True, INK)
            sc.blit(text, (px(n) - text.get_width() // 2, y0 + h + 6))
        for i in range(6):
            y = y0 + h - h * i / 5.0
            pygame.draw.line(sc, RULE, (x0, y), (x0 + w, y))
            text = self.f_axis.render("%.0f" % (kw_top * i / 5), True, KW_INK)
            sc.blit(text, (x0 - text.get_width() - 7, y - 11))
            text = self.f_axis.render("%.0f" % (nm_top * i / 5), True, NM_INK)
            sc.blit(text, (x0 + w + 7, y - 11))
        sc.blit(self.f_axis.render("kW", True, KW_INK), (x0 - 32, 14))
        text = self.f_axis.render("Nm", True, NM_INK)
        sc.blit(text, (x0 + w + 7, 14))
        for r in shown:
            for name, scale, colour in (("kw", kw_top, KW_INK),
                                        ("nm", nm_top, NM_INK)):
                line = [(px(p["rpm"]), y0 + h - h * max(0, p[name]) / scale)
                        for p in r["points"]]
                if r is ref and run:
                    pale = tuple(int(v + (255 - v) * 0.4) for v in colour)
                    for a, b in list(zip(line, line[1:]))[::2]:
                        pygame.draw.line(sc, pale, a, b, 3)
                else:
                    pygame.draw.lines(sc, colour, False, line, 5)
        r = run or ref
        where = "At the flywheel (estimated)" if r["flywheel"] else "At the wheels"
        if not r["losses"]:
            where, colour = where + "   NO COAST TEST: reads low", (176, 84, 0)
        else:
            colour = INK
        if r["runs"] == 2:
            where += "   average of 2 runs"
        text = self.f_btn.render(where, True, colour)
        sc.blit(text, (x0 + w // 2 - text.get_width() // 2, 14))

    def _draw_dyno_side(self, sc, state):
        x, w = SIDE_X - 6, W - SIDE_X - 6
        run = self.dyno_run or self.dyno_ref
        busy = state != "idle"
        y = 8
        if run:
            hp = run["peak_kw"] / dyno.KW_PER_HP
            rows = [("POWER at %d" % run["peak_kw_rpm"], "%.0f" % run["peak_kw"],
                     "kW  %.0f hp" % hp, self.KW_C),
                    ("TORQUE at %d" % run["peak_nm_rpm"], "%.0f" % run["peak_nm"],
                     "Nm", self.NM_C),
                    ("LOWEST LAMBDA", fmt(run["min_lambda"], "{:.2f}"), "", WHITE),
                    ("MOST BOOST", fmt(run["max_boost"], "{:.2f}"), "bar", WHITE)]
            for label, value, unit, colour in rows:
                sc.blit(self.f_tag.render(label, True, LABEL), (x, y))
                text = self.f_mh.render(value, True, colour)
                sc.blit(text, (x, y + 15))
                sc.blit(self.f_btn.render(unit, True, SOFT),
                        (x + text.get_width() + 7, y + 25))
                y += 52
        if run and self.dyno_run and self.dyno_ref and \
                self.dyno_ref is not self.dyno_run:
            d = self.dyno_run["peak_kw"] - self.dyno_ref["peak_kw"]
            n = self.dyno_run["peak_nm"] - self.dyno_ref["peak_nm"]
            sc.blit(self.f_btn.render("%+.0f kW  %+.0f Nm" % (d, n), True, WHITE),
                    (x, y))
        # message, wrapped, above the buttons
        words, lines = self.dyno_msg.split(), [""]
        for word in words:
            if self.f_small.size(lines[-1] + " " + word)[0] > w:
                lines.append("")
            lines[-1] = (lines[-1] + " " + word).strip()
        for i, line in enumerate(lines[:3]):
            sc.blit(self.f_small.render(line, True, Y_LIT), (x, 242 + i * 19))

        has = bool(self.dyno_run) and not busy
        half = (w - 6) // 2
        kept = self.dyno_run is not None and self.dyno_ref is self.dyno_run
        buttons = [
            ("start", (x, 306, w, 64), "CANCEL" if busy else "START RUN",
             RED_BTN if busy else GREEN_BTN, True),
            ("both", (x, 378, half, 46), "AVERAGE",
             BLUE_BTN, has and self.dyno_last is not None),
            ("compare", (x + half + 6, 378, half, 46), "KEPT" if kept else "COMPARE",
             (0, 130, 120) if kept else BLUE_BTN, has),
            ("usb", (x, 430, half, 46), "TO USB", BLUE_BTN,
             has and self.dyno_saved is not None),
            ("setup", (x + half + 6, 430, half, 46), "SETUP", BLUE_BTN,
             not busy)]
        self.dyno_rects = {}
        for name, box, label, fill, live in buttons:
            rect = pygame.Rect(box)
            pygame.draw.rect(sc, fill if live else PANEL, rect, border_radius=6)
            font = self.f_mb if name == "start" else self.f_btn
            text = font.render(label, True, WHITE if live else DIM)
            sc.blit(text, (rect.centerx - text.get_width() // 2,
                           rect.centery - text.get_height() // 2))
            if live:
                self.dyno_rects[name] = rect
        weight = self.dyno_set["weight_kg"]
        note = "weight not set" if not weight else "%d kg" % weight
        coast = self.dyno_set["coast"]
        lines = [note, "coast test: " + (
            "none" if not coast else
            "both ways" if coast.get("both") else "one way")]
        for i, line in enumerate(lines):
            sc.blit(self.f_tag.render(line, True, LABEL),
                    (x, 486 + i * 18))

    def _modal_dyno(self, sc):
        mw, mh = 860, 470
        mx, my = (W - mw) // 2, (H - mh) // 2
        pygame.draw.rect(sc, DIALOG, (mx, my, mw, mh), border_radius=10)
        pygame.draw.rect(sc, LINE, (mx, my, mw, mh), 2, border_radius=10)
        sc.blit(self.f_mh.render("Dyno setup", True, WHITE), (mx + 24, my + 16))
        self.modal_rects = {}
        s = self.dyno_set
        rows = [
            ("weight_kg", "Weight as driven", "truck, fuel, load and people",
             "not set" if not s["weight_kg"] else "%d kg" % s["weight_kg"],
             (-100, -10, 10, 100)),
            ("drive_loss_pct", "Drive loss", "0 shows power at the wheels",
             "%d %%" % s["drive_loss_pct"], (-1, 1)),
            ("speed_pct", "True speed / ECU speed", "check against a GPS",
             "%.1f %%" % s["speed_pct"], (-0.5, 0.5))]
        for i, (name, label, hint, value, steps) in enumerate(rows):
            y = my + 72 + i * 78
            sc.blit(self.f_mb.render(label, True, WHITE), (mx + 24, y + 4))
            sc.blit(self.f_small.render(hint, True, LABEL),
                    (mx + 24, y + 32))
            left = [n for n in steps if n < 0]
            bx = mx + 520 - 84 * len(left)
            for step in left:
                rect = pygame.Rect(bx, y, 76, 56)
                self._button(sc, rect, KEY, "%g" % step)
                self.modal_rects[(name, step)] = rect
                bx += 84
            text = self.f_mb.render(value, True, Y_LIT if value == "not set" else CYAN)
            sc.blit(text, (mx + 582 - text.get_width() // 2, y + 15))
            bx = mx + 652
            for step in steps[len(left):]:
                rect = pygame.Rect(bx, y, 76, 56)
                self._button(sc, rect, KEY, "+%g" % step)
                self.modal_rects[(name, step)] = rect
                bx += 84
        y = my + 312
        sc.blit(self.f_mb.render("Road losses", True, WHITE), (mx + 24, y + 4))
        coast = s["coast"]
        if coast:
            v = 80 / 3.6
            text = "%s. Slows by %.2f m/s2 at 80 km/h" % (
                "Measured both ways" if coast.get("both") else
                "Measured one way: do the other way too",
                coast["a"] + coast["b"] * v * v)
        else:
            text = "Not measured. Power reads low until it is"
        sc.blit(self.f_small.render(text, True, LABEL if coast else WARN_C),
                (mx + 24, y + 32))
        rect = pygame.Rect(mx + 652, y, 184, 56)
        self._button(sc, rect, BLUE_BTN, "COAST TEST")
        self.modal_rects["coast"] = rect
        if coast:
            rect = pygame.Rect(mx + 520, y, 120, 56)
            self._button(sc, rect, BROWN_BTN, "FORGET")
            self.modal_rects["forget"] = rect
        rect = pygame.Rect(mx + 652, my + mh - 70, 184, 52)
        self._button(sc, rect, GREEN_BTN, "DONE")
        self.modal_rects["done"] = rect

    # ---- status bar -----------------------------------------------------
    def _draw_status(self, sc, state):
        pygame.draw.rect(sc, DARK, (0, STATUS_Y, W, H - STATUS_Y))
        pygame.draw.line(sc, LINE, (0, STATUS_Y), (W, STATUS_Y), 1)

        info = {
            ConnectionState.DISCONNECTED: (ERR_C, "NO ECU - check cable"),
            ConnectionState.CONNECTING: (WARN_C, ""),
            ConnectionState.CONNECTED: (OK_C, "TD5 ECU CONNECTED"),
            ConnectionState.TIMEOUT: (WARN_C, "Timed out"),
            ConnectionState.DEMO: (DEMO_C, "DEMO MODE"),
        }
        colour, message = info.get(state, (DIM, "-"))
        if state is ConnectionState.CONNECTED and self.map_busy:
            colour, message = WARN_C, self.map_msg
        if state is ConnectionState.CONNECTING:
            left = max(0, self._deadline - time.monotonic())
            message = "Connecting... %ds" % int(left)

        cy = STATUS_Y + (H - STATUS_Y) // 2
        pygame.draw.circle(sc, colour, (22, cy), 7)
        sc.blit(self.f_small.render(message, True, colour), (40, cy - 9))

        # Work out where the buttons start before drawing anything next to
        # them, so the status text can be right-aligned and never clipped.
        bw, gap = 122, 7
        btn_x0 = W - (bw * 4 + gap * 3) - 10

        if self.saving:
            rec_txt, rec_col = "saving, leave the stick in", WARN_C
        elif self.logger.recording:
            mins, secs = divmod(int(self.logger.elapsed), 60)
            name = self.logger.filename
            if len(name) > 14:
                name = name[:12] + ".."
            rec_txt = "%s  %d:%02d  %dr" % (name, mins, secs, self.logger.rows)
            rec_col = REC_C
        elif self.logger.error:
            rec_txt, rec_col = self.logger.error[:26], ERR_C
        else:
            rec_txt, rec_col = "not recording", DIM
        rec_surf = self.f_small.render(rec_txt, True, rec_col)
        sc.blit(rec_surf, (btn_x0 - rec_surf.get_width() - 14, cy - 9))

        recording = self.logger.recording and not self.saving
        buttons = [
            ("STOP" if recording else "RECORD",
             RED_BTN if recording else (120, 26, 56),
             (240, 40, 60) if recording else (255, 150, 160), "rec"),
            ("PAGE", BLUE_BTN, EDGE, "page"),
            ("CONNECT", BLUE_BTN, EDGE, "conn"),
            ("POWER", RED_BTN, (255, 150, 160), "pwr"),
        ]
        x = btn_x0
        for label, fill, edge, key in buttons:
            rect = pygame.Rect(x, cy - 19, bw, 38)
            # a recording button pulses so it is obvious from a glance
            if key == "rec" and recording and \
                    math.sin(time.monotonic() * 4.0) > 0:
                fill = (205, 0, 28)
            pygame.draw.rect(sc, fill, rect, border_radius=4)
            pygame.draw.rect(sc, edge, rect, 1, border_radius=4)
            text = self.f_btn.render(label, True, WHITE)
            tx = x + (bw - text.get_width()) // 2
            if key == "rec":
                dot_x = x + 13
                pygame.draw.circle(sc, (255, 70, 90) if recording else (255, 110, 130),
                                   (dot_x, cy), 6)
                tx = x + 26 + (bw - 26 - text.get_width()) // 2
            sc.blit(text, (tx, cy - text.get_height() // 2))
            if key == "rec":
                self.r_rec = rect
            elif key == "page":
                self.r_page = rect
            elif key == "conn":
                self.r_conn = rect
            else:
                self.r_pwr = rect
            x += bw + gap

    # ---- modals ---------------------------------------------------------
    def _draw_modal(self, sc, state):
        sc.blit(self.shade, (0, 0))
        if self.modal is Modal.POWER:
            self._modal_power(sc)
        elif self.modal is Modal.FORMULA:
            self._modal_formula(sc, self._last_data)
        elif self.modal is Modal.NETWORK:
            self._modal_network(sc)
        elif self.modal is Modal.TEMPLATES:
            self._modal_templates(sc)
        elif self.modal is Modal.DRIVE:
            self._modal_drive(sc)
        elif self.modal is Modal.KEYBOARD:
            self._modal_keyboard(sc)
        elif self.modal is Modal.DYNO:
            self._modal_dyno(sc)
        else:
            self._modal_connect(sc, state)

    def _button(self, sc, rect, fill, label, text_col=WHITE):
        pygame.draw.rect(sc, fill, rect, border_radius=7)
        surf = self.f_mb.render(label, True, text_col)
        sc.blit(surf, (rect.x + (rect.w - surf.get_width()) // 2,
                       rect.y + (rect.h - surf.get_height()) // 2))

    def _modal_power(self, sc):
        mw, mh = 380, 256
        mx, my = (W - mw) // 2, (H - mh) // 2
        pygame.draw.rect(sc, DIALOG, (mx, my, mw, mh), border_radius=10)
        pygame.draw.rect(sc, LINE, (mx, my, mw, mh), 2, border_radius=10)
        title = self.f_mh.render("Power Options", True, WHITE)
        sc.blit(title, (mx + (mw - title.get_width()) // 2, my + 14))
        pygame.draw.line(sc, LINE, (mx + 18, my + 50), (mx + mw - 18, my + 50), 1)

        r_close = pygame.Rect(mx + 18, my + 66, 160, 46)
        r_shut = pygame.Rect(mx + mw - 178, my + 66, 160, 46)
        r_net = pygame.Rect(mx + 18, my + 120, mw - 36, 44)
        r_cancel = pygame.Rect(mx + 18, my + 170, mw - 36, 38)
        self._button(sc, r_close, BROWN_BTN, "Close App")
        self._button(sc, r_shut, RED_BTN, "Shutdown Pi")
        self._button(sc, r_net, BLUE_BTN, "WiFi / Network")
        self._button(sc, r_cancel, DARK, "Cancel", DIM)
        self.modal_rects = {"close": r_close, "shutdown": r_shut,
                            "network": r_net, "cancel": r_cancel}

    # ---- scaling editor -------------------------------------------------
    EDIT_KEYS = [
        ["7", "8", "9", "(", ")", "^"],
        ["4", "5", "6", "*", "/", "raw"],
        ["1", "2", "3", "+", "-", "__back__"],
        ["0", ".", "__clear__", "__reset__", "__cancel__", "__save__"],
    ]
    EDIT_LABELS = {
        "__back__": "back", "__clear__": "clear", "__reset__": "raw only",
        "__cancel__": "cancel", "__save__": "SAVE",
    }
    EDIT_FILLS = {
        "__back__": BROWN_BTN, "__clear__": BROWN_BTN,
        "__reset__": KEY, "__cancel__": RED_BTN,
        "__save__": GREEN_BTN,
    }

    def _modal_formula(self, sc, data):
        name = self.edit_sensor
        sd = self.sensors.get(name)
        if sd is None:
            self.modal = Modal.NONE
            return

        mw, mh = 900, 490
        mx, my = (W - mw) // 2, (H - mh) // 2
        pygame.draw.rect(sc, DIALOG, (mx, my, mw, mh), border_radius=10)
        pygame.draw.rect(sc, LINE, (mx, my, mw, mh), 2, border_radius=10)

        head = self.f_mh.render("Scaling  —  %s" % sd.label, True, WHITE)
        sc.blit(head, (mx + 20, my + 12))
        pid = self.f_small.render("PID 0x%02X   bytes %d-%d   unit %s"
                                  % (sd.pid, sd.b0, sd.b1, sd.unit or "-"),
                                  True, DIM)
        sc.blit(pid, (mx + 20, my + 44))
        pygame.draw.line(sc, LINE, (mx + 18, my + 66), (mx + mw - 18, my + 66), 1)

        # formula being typed
        field = pygame.Rect(mx + 20, my + 76, mw - 40, 46)
        pygame.draw.rect(sc, FIELD, field, border_radius=6)
        pygame.draw.rect(sc, EDGE, field, 2, border_radius=6)
        shown = self.edit_text or "raw"
        txt = self.f_mb.render(shown, True, WHITE if self.edit_text else DIM)
        sc.blit(txt, (field.x + 12, field.y + (field.h - txt.get_height()) // 2))
        if self.edit_text and math.sin(time.monotonic() * 5) > 0:
            cx = field.x + 12 + self.f_mb.size(self.edit_text)[0] + 2
            pygame.draw.line(sc, WHITE, (cx, field.y + 9),
                             (cx, field.y + field.h - 9), 2)

        # live preview against the real raw value coming off the ECU
        raw = data.get(name + "_raw")
        value, err = self._preview_formula(raw)
        pv = pygame.Rect(mx + 20, my + 128, mw - 40, 40)
        pygame.draw.rect(sc, FIELD, pv, border_radius=6)
        if err:
            msg = self.f_small.render(err[:70], True, ERR_C)
            sc.blit(msg, (pv.x + 12, pv.y + 12))
        else:
            line = "raw %s   gives   %.3f %s" % (raw, value, sd.unit)
            ok = self.f_mb.render(line, True, OK_C)
            sc.blit(ok, (pv.x + 12, pv.y + (pv.h - ok.get_height()) // 2))

        if self.edit_msg:
            warn = self.f_small.render(self.edit_msg[:80], True, ERR_C)
            sc.blit(warn, (mx + 22, my + 172))

        # keypad
        self.edit_rects = {}
        kw, kh, gap = 134, 58, 8
        start_y = my + 196
        for r, row in enumerate(self.EDIT_KEYS):
            row_w = len(row) * kw + (len(row) - 1) * gap
            kx = mx + (mw - row_w) // 2
            ky = start_y + r * (kh + gap)
            for key in row:
                rect = pygame.Rect(kx, ky, kw, kh)
                fill = self.EDIT_FILLS.get(key, KEY)
                pygame.draw.rect(sc, fill, rect, border_radius=6)
                pygame.draw.rect(sc, EDGE, rect, 1, border_radius=6)
                label = self.EDIT_LABELS.get(key, key)
                font = self.f_mh if len(label) <= 3 else self.f_mb
                glyph = font.render(label, True, WHITE)
                sc.blit(glyph, (rect.centerx - glyph.get_width() // 2,
                                rect.centery - glyph.get_height() // 2))
                self.edit_rects[key] = rect
                kx += kw + gap

    # ---- network panel ---------------------------------------------------
    def _modal_network(self, sc):
        mw, mh = 720, 500
        mx, my = (W - mw) // 2, (H - mh) // 2
        pygame.draw.rect(sc, DIALOG, (mx, my, mw, mh), border_radius=10)
        pygame.draw.rect(sc, LINE, (mx, my, mw, mh), 2, border_radius=10)

        head = self.f_mh.render("Network", True, WHITE)
        sc.blit(head, (mx + 20, my + 12))

        # ---- what we are on, and crucially the address to SSH to ----
        st = self.net_status or {}
        panel = pygame.Rect(mx + 18, my + 48, mw - 36, 74)
        pygame.draw.rect(sc, FIELD, panel, border_radius=7)
        pygame.draw.rect(sc, EDGE, panel, 1, border_radius=7)

        connected = bool(st.get("ssid"))
        dot = OK_C if connected else ERR_C
        pygame.draw.circle(sc, dot, (panel.x + 22, panel.y + 24), 7)

        ssid_txt = st.get("ssid") or "not connected"
        sig = st.get("signal")
        if connected and sig is not None:
            ssid_txt += "   %d%%" % sig
        sc.blit(self.f_mb.render(ssid_txt[:40], True, WHITE),
                (panel.x + 40, panel.y + 12))

        ip = st.get("ip")
        if ip:
            ip_s = self.f_mb.render("ssh %s@%s" % (getpass.getuser(), ip),
                                    True, CYAN)
        else:
            ip_s = self.f_small.render("no address", True, DIM)
        sc.blit(ip_s, (panel.x + 40, panel.y + 44))

        # ---- networks in range ----
        self.net_rects = []
        self.forget_rects = []
        list_top = my + 134
        row_h = 48
        visible = 5

        if self.net_busy:
            sc.blit(self.f_mb.render(self.net_busy, True, WARN_C),
                    (mx + 24, list_top + 10))
        elif not self.net_list:
            sc.blit(self.f_small.render("no networks found", True, DIM),
                    (mx + 24, list_top + 10))
        else:
            in_range = {e["ssid"] for e in self.net_list}
            rows = list(self.net_list[:visible])
            # saved networks that are not in range, so the stored list is
            # visible and can be tidied up
            for prof in self.net_saved:
                if len(rows) >= visible:
                    break
                if prof["ssid"] not in in_range:
                    rows.append({"ssid": prof["ssid"], "signal": -1,
                                 "secure": True, "saved": True,
                                 "active": False, "absent": True})

            for i, entry in enumerate(rows):
                ry = list_top + i * (row_h + 4)
                rect = pygame.Rect(mx + 18, ry, mw - 36, row_h)
                active = entry["active"]
                absent = entry.get("absent", False)
                pygame.draw.rect(sc, GREEN_BTN if active else KEY,
                                 rect, border_radius=6)
                pygame.draw.rect(sc, OK_C if active else EDGE,
                                 rect, 1, border_radius=6)

                # signal strength as four bars
                bx, by = rect.x + 14, rect.centery + 8
                bars = 0 if absent else max(1, min(4, entry["signal"] // 25 + 1))
                for b in range(4):
                    h = 4 + b * 4
                    col = (WHITE if b < bars else (70, 120, 190))
                    pygame.draw.rect(sc, col, (bx + b * 6, by - h, 4, h))

                name = entry["ssid"]
                if len(name) > 26:
                    name = name[:24] + ".."
                sc.blit(self.f_mb.render(name, True, DIM if absent else WHITE),
                        (rect.x + 50, rect.y + 8))

                tags = []
                if entry["saved"]:
                    tags.append("saved")
                if absent:
                    tags.append("not in range")
                elif not entry["secure"]:
                    tags.append("open")
                if active:
                    tags.append("connected")
                if tags:
                    tag_s = self.f_small.render("  ".join(tags), True,
                                                OK_C if active else DIM)
                    sc.blit(tag_s, (rect.right - 64 - tag_s.get_width(),
                                    rect.y + 16))

                # a saved network gets an x to forget it
                if entry["saved"] and not active:
                    fx = pygame.Rect(rect.right - 46, rect.y + 8,
                                     32, row_h - 16)
                    pygame.draw.rect(sc, RED_BTN, fx, border_radius=5)
                    pygame.draw.rect(sc, EDGE, fx, 1, border_radius=5)
                    g = self.f_mb.render("x", True, WHITE)
                    sc.blit(g, (fx.centerx - g.get_width() // 2,
                                fx.centery - g.get_height() // 2))
                    self.forget_rects.append((entry["ssid"], fx))

                self.net_rects.append((entry, rect))

        saved_n = sum(1 for e in self.net_list if e["saved"])
        sc.blit(self.f_small.render(
            "%d network%s remembered" % (saved_n, "" if saved_n == 1 else "s"),
            True, DIM), (mx + 22, my + mh - 108))

        if self.net_msg:
            col = OK_C if "connect" in self.net_msg.lower() else ERR_C
            sc.blit(self.f_small.render(self.net_msg[:76], True, col),
                    (mx + 22, my + mh - 84))

        bw, bh = 212, 44
        by = my + mh - 58
        r_scan = pygame.Rect(mx + 18, by, bw, bh)
        r_close = pygame.Rect(mx + mw - 18 - bw, by, bw, bh)
        self._button(sc, r_scan, BLUE_BTN, "Rescan")
        self._button(sc, r_close, DARK, "Close", DIM)
        self.modal_rects = {"rescan": r_scan, "cancel": r_close}

    # ---- map templates --------------------------------------------------
    TEMPLATE_ROWS = 4

    def _modal_templates(self, sc):
        mw, mh = 680, 440
        mx, my = (W - mw) // 2, (H - mh) // 2
        pygame.draw.rect(sc, DIALOG, (mx, my, mw, mh), border_radius=10)
        pygame.draw.rect(sc, LINE, (mx, my, mw, mh), 2, border_radius=10)
        title = self.f_mh.render("Map templates", True, WHITE)
        sc.blit(title, (mx + (mw - title.get_width()) // 2, my + 14))
        pygame.draw.line(sc, LINE, (mx + 20, my + 52), (mx + mw - 20, my + 52), 1)

        text = self.map_msg or "Read the maps from the ECU, then save them."
        colour = WARN_C if self.map_busy or self.showing_unsaved else SOFT
        sc.blit(self.f_small.render(text[:74], True, colour), (mx + 24, my + 62))

        self.template_rects = []
        rows = self.template_list[self.template_top:
                                  self.template_top + self.TEMPLATE_ROWS]
        y = my + 92
        if not rows:
            sc.blit(self.f_mb.render("No templates saved yet", True, DIM),
                    (mx + 24, y + 12))
        for name, when in rows:
            rect = pygame.Rect(mx + 20, y, mw - 40, 54)
            on = name == self.template and not self.showing_unsaved
            pygame.draw.rect(sc, BLUE_BTN if on else KEY, rect,
                             border_radius=7)
            pygame.draw.rect(sc, WHITE if on else EDGE, rect, 1,
                             border_radius=7)
            sc.blit(self.f_mb.render(name, True, WHITE), (rect.x + 16, rect.y + 7))
            sc.blit(self.f_small.render("saved %s" % when, True, LABEL),
                    (rect.x + 16, rect.y + 31))
            if on:
                tag = self.f_btn.render("IN USE", True, OK_C)
                sc.blit(tag, (rect.right - 18 - tag.get_width(), rect.y + 18))
            self.template_rects.append((name, rect))
            y += 60

        self.modal_rects = {}
        if len(self.template_list) > self.TEMPLATE_ROWS:
            more = pygame.Rect(mx + 20, my + 334, mw - 40, 34)
            self._button(sc, more, DARK, "More templates")
            self.modal_rects["more"] = more
        by, bh = my + mh - 62, 46
        read = pygame.Rect(mx + 20, by, 218, bh)
        save = pygame.Rect(mx + 248, by, 262, bh)
        close = pygame.Rect(mx + 520, by, mw - 540, bh)
        self._button(sc, read, DARK if self.map_busy else BLUE_BTN,
                     "Reading..." if self.map_busy else "Read from ECU")
        if not self.map_busy:
            self.modal_rects["read"] = read
        if self.unsaved and not self.map_busy:
            self._button(sc, save, GREEN_BTN, "Save as template")
            self.modal_rects["save"] = save
        self._button(sc, close, DARK, "Close")
        self.modal_rects["cancel"] = close

    # ---- drive picker ---------------------------------------------------
    def _modal_drive(self, sc):
        mw, mh = 620, 400
        mx, my = (W - mw) // 2, (H - mh) // 2
        pygame.draw.rect(sc, DIALOG, (mx, my, mw, mh), border_radius=10)
        pygame.draw.rect(sc, LINE, (mx, my, mw, mh), 2, border_radius=10)

        title = self.f_mh.render("Where should the %s go?" % (
            "dyno run" if self.drive_for == "dyno" else "log"), True, WHITE)
        sc.blit(title, (mx + (mw - title.get_width()) // 2, my + 16))
        pygame.draw.line(sc, LINE, (mx + 20, my + 54), (mx + mw - 20, my + 54), 1)

        self.drive_rects = []
        row_h, top = 62, my + 68

        if not self.drive_list:
            msg = self.f_mb.render("No writable drive found", True, ERR_C)
            sc.blit(msg, (mx + (mw - msg.get_width()) // 2, my + 150))
        for i, drive in enumerate(self.drive_list[:4]):
            ry = top + i * (row_h + 6)
            rect = pygame.Rect(mx + 20, ry, mw - 40, row_h)
            usb = drive["kind"] == "usb"
            pygame.draw.rect(sc, BLUE_BTN if usb else KEY,
                             rect, border_radius=7)
            pygame.draw.rect(sc, EDGE if usb else EDGE,
                             rect, 1, border_radius=7)

            icon = OK_C if usb else DIM
            pygame.draw.circle(sc, icon, (rect.x + 24, rect.centery), 7)

            name = self.f_mb.render(drive["label"], True, WHITE)
            sc.blit(name, (rect.x + 44, rect.y + 10))

            free = drive["free_mb"]
            detail = "%s   %s free" % (
                drive["path"],
                "%.1f GB" % (free / 1024.0) if free >= 1024 else "%d MB" % free)
            sub = self.f_small.render(detail[:58], True, DIM)
            sc.blit(sub, (rect.x + 44, rect.y + 34))
            self.drive_rects.append(rect)

        cancel = pygame.Rect(mx + 20, my + mh - 56, mw - 40, 40)
        self._button(sc, cancel, DARK, "Cancel", DIM)
        self.modal_rects = {"cancel": cancel}

    # ---- on-screen keyboard ---------------------------------------------
    KB_LAYERS = {
        "lower": ["1234567890", "qwertyuiop", "asdfghjkl_", "zxcvbnm-."],
        "upper": ["1234567890", "QWERTYUIOP", "ASDFGHJKL_", "ZXCVBNM-."],
        "sym":   ["1234567890", "!@#$%^&*()", "-_=+[]{};:", "'\"\\|~`,.?/"],
    }

    def _modal_keyboard(self, sc):
        mw, mh = 980, 470
        mx, my = (W - mw) // 2, (H - mh) // 2
        pygame.draw.rect(sc, DIALOG, (mx, my, mw, mh), border_radius=10)
        pygame.draw.rect(sc, LINE, (mx, my, mw, mh), 2, border_radius=10)

        where = self.chosen_drive["label"] if self.chosen_drive else ""
        title = self.kb_title or ("File name  -  saving to %s" % where)
        sc.blit(self.f_small.render(title, True, DIM), (mx + 20, my + 12))

        # text field
        field = pygame.Rect(mx + 20, my + 34, mw - 40, 50)
        pygame.draw.rect(sc, FIELD, field, border_radius=6)
        pygame.draw.rect(sc, EDGE, field, 2, border_radius=6)
        if self.kb_mask:
            shown = "*" * len(self.kb_text)
            hint = "(password)"
        elif self.kb_mode == "filename":
            shown = safe_filename(self.kb_text) if self.kb_text else ""
            hint = "(default name)"
        elif self.kb_mode == "template":
            shown = safe_name(self.kb_text) if self.kb_text.strip() else ""
            hint = "(default name)"
        else:
            shown, hint = self.kb_text, ""
        txt = self.f_mb.render(shown or hint, True, WHITE if shown else DIM)
        sc.blit(txt, (field.x + 14, field.y + (field.h - txt.get_height()) // 2))
        # caret
        if shown and math.sin(time.monotonic() * 5) > 0:
            caret_x = field.x + 14 + self.f_mb.size(shown)[0] + 2
            pygame.draw.line(sc, WHITE, (caret_x, field.y + 10),
                             (caret_x, field.y + field.h - 10), 2)

        self.kb_rects = {}
        kw, kh, gap = 88, 56, 7
        start_y = my + 98

        rows = self.KB_LAYERS[self.kb_layer]
        for r, row in enumerate(rows):
            row_w = len(row) * kw + (len(row) - 1) * gap
            kx = mx + (mw - row_w) // 2
            ky = start_y + r * (kh + gap)
            for ch in row:
                rect = pygame.Rect(kx, ky, kw, kh)
                pygame.draw.rect(sc, KEY, rect, border_radius=6)
                pygame.draw.rect(sc, EDGE, rect, 1, border_radius=6)
                glyph = self.f_mh.render(ch, True, WHITE)
                sc.blit(glyph, (rect.centerx - glyph.get_width() // 2,
                                rect.centery - glyph.get_height() // 2))
                self.kb_rects[ch] = rect
                kx += kw + gap

        # action row
        ay = start_y + len(rows) * (kh + gap)
        shift_on = self.kb_layer == "upper"
        sym_on = self.kb_layer == "sym"
        actions = [
            ("__shift__", "SHIFT", 112,
             BLUE_BTN if shift_on else KEY, WHITE),
            ("__sym__", "abc" if sym_on else "!#1", 100,
             BLUE_BTN if sym_on else KEY, WHITE),
            ("__space__", "space", 206, KEY, WHITE),
            ("__back__", "back", 112, BROWN_BTN, WHITE),
            ("__clear__", "clear", 112, BROWN_BTN, WHITE),
            ("__cancel__", "cancel", 112, RED_BTN, WHITE),
            ("__ok__", {"wifi": "JOIN", "template": "SAVE"}.get(
                self.kb_mode, "START"), 134,
             GREEN_BTN, WHITE),
        ]
        total = sum(a[2] for a in actions) + gap * (len(actions) - 1)
        ax = mx + (mw - total) // 2
        for key, label, width, fill, colour in actions:
            rect = pygame.Rect(ax, ay, width, kh)
            pygame.draw.rect(sc, fill, rect, border_radius=6)
            pygame.draw.rect(sc, EDGE, rect, 1, border_radius=6)
            glyph = self.f_mb.render(label, True, colour)
            sc.blit(glyph, (rect.centerx - glyph.get_width() // 2,
                            rect.centery - glyph.get_height() // 2))
            self.kb_rects[key] = rect
            ax += width + gap

    def _modal_connect(self, sc, state):
        mw, mh = 470, 266
        mx, my = (W - mw) // 2, (H - mh) // 2
        pygame.draw.rect(sc, DIALOG, (mx, my, mw, mh), border_radius=10)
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
        fault = self.comms.fault if self.comms else ""
        if fault and state is not ConnectionState.DEMO:
            message += "   Last fault: " + fault[:34]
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
            sc.blit(self.f_small.render("none found", True, ERR_C),
                    (mx + 28, my + 114))

        connected = state is ConnectionState.CONNECTED
        bw, bh = 134, 40
        by = my + mh - 54
        r_action = pygame.Rect(mx + 16, by, bw, bh)
        r_demo = pygame.Rect(mx + mw // 2 - bw // 2, by, bw, bh)
        r_cancel = pygame.Rect(mx + mw - 16 - bw, by, bw, bh)
        self._button(sc, r_action,
                     RED_BTN if connected else BLUE_BTN,
                     "Disconnect" if connected else "Reconnect")
        self._button(sc, r_demo, KEY, "Demo Mode")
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
