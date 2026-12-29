"""
preview.py — see the dashboard without a Raspberry Pi.

It drives the real td5_dashboard code, so whatever appears here is
exactly what the Pi renders. There is no second implementation to
drift out of step.

    python preview.py              live window, simulated engine
    python preview.py --shots      write PNG stills to preview_out/
    python preview.py --gif        write an animated rev sweep
    python preview.py --rpm 3200   hold a fixed RPM

Controls in live mode
    space        pause / resume the engine simulation
    left/right   nudge RPM down / up while paused
    r            jump to the rev limiter so you can watch it flash
    tab          cycle the gauge, map, dyno and raw pages
    s            save a PNG of the current frame
    esc / q      quit

Runs on Windows, macOS and Linux. Only pygame is needed; pyftdi is not.
"""

import argparse
import math
import os
import sys

# A desktop window is wanted here, never the Pi's direct-to-screen driver.
os.environ.pop("SDL_VIDEODRIVER", None)

OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "preview_out")


def simulated_engine(t, rpm_override=None, maps=None):
    """
    Plausible TD5 telemetry for a given time in seconds.
    Everything is derived from RPM so the numbers move together.
    """
    from td5_comms import TD5Comms, simulated_fuelling
    if rpm_override is not None:
        rpm = float(rpm_override)
    else:
        # Dwell at both ends so idle and the limiter are both easy to watch
        s = math.sin(t * 0.22)
        shaped = math.copysign(abs(s) ** 0.55, s)
        rpm = 600 + 3800 * (0.5 + 0.5 * shaped)

    load = max(0.0, min(1.0, (rpm - 600) / 3800.0))
    speed = int(load * 120)
    maf_raw = int(rpm * 0.7 + load * 200)
    maf = maf_raw / 10.0
    atm = 1.013
    boost = max(-0.05, load * 0.5 - 0.05)
    coolant = 82 + math.sin(t * 0.07) * 8
    airt = 18 + math.sin(t * 0.05) * 5
    fuelt = 32 + math.sin(t * 0.06) * 4
    batt = 13.9 - load * 0.5

    data = {
        "rpm": int(rpm), "speed": speed,
        "battery": round(batt, 2),
        "coolant_temp": round(coolant, 1),
        "air_temp": round(airt, 1),
        "fuel_temp": round(fuelt, 1),
        "map_pressure": round(atm + boost, 4),
        "atm_pressure": atm,
        "maf": round(maf, 1),
    }
    # raw columns, as the ECU would actually report them
    data.update({
        "rpm_raw": int(rpm), "speed_raw": speed,
        "battery_raw": int(batt * 1000),
        "coolant_temp_raw": int((coolant + 273.2) * 10),
        "air_temp_raw": int((airt + 273.2) * 10),
        "fuel_temp_raw": int((fuelt + 273.2) * 10),
        "map_pressure_raw": int((atm + boost) * 10000),
        "atm_pressure_raw": int(atm * 10000),
        "maf_raw": maf_raw,
    })
    # fuelling and every derived figure come from the same code the Pi runs
    data.update(simulated_fuelling(rpm, 4000 + 6000 * load, atm + boost, airt, maps))
    TD5Comms._derive(data)
    return data


def build(preview_state):
    import pygame
    import td5_dashboard as D
    dash = D.Dashboard(preview=True)
    dash.in_splash = preview_state.get("splash", False)
    dash._state = D.ConnectionState.CONNECTED
    return pygame, D, dash


# ---------------------------------------------------------------- live ----
def run_live(args):
    import pygame
    pygame, D, dash = build({"splash": not args.no_splash})
    pygame.display.set_caption("TD5 Dashboard - preview")

    clock = pygame.time.Clock()
    sim_t = 0.0
    paused = False
    manual_rpm = args.rpm
    shot_n = 0
    running = True

    while running:
        dt = clock.tick(30) / 1000.0
        for ev in pygame.event.get():
            if ev.type == pygame.QUIT:
                running = False
            elif ev.type == pygame.KEYDOWN:
                if ev.key in (pygame.K_ESCAPE, pygame.K_q):
                    running = False
                elif ev.key == pygame.K_SPACE:
                    paused = not paused
                    if paused and manual_rpm is None:
                        manual_rpm = simulated_engine(sim_t)["rpm"]
                elif ev.key == pygame.K_TAB:
                    dash._toggle_page()
                elif ev.key == pygame.K_r:
                    paused = True
                    manual_rpm = D.RPM_MAX
                elif ev.key == pygame.K_LEFT and manual_rpm is not None:
                    manual_rpm = max(D.RPM_MIN, manual_rpm - 100)
                elif ev.key == pygame.K_RIGHT and manual_rpm is not None:
                    manual_rpm = min(D.RPM_MAX, manual_rpm + 100)
                elif ev.key == pygame.K_s:
                    os.makedirs(OUT_DIR, exist_ok=True)
                    path = os.path.join(OUT_DIR, "frame_%03d.png" % shot_n)
                    pygame.image.save(dash.screen, path)
                    print("saved", path)
                    shot_n += 1
            elif ev.type == pygame.MOUSEBUTTONDOWN:
                dash._on_touch(ev.pos)

        if not paused:
            sim_t += dt
        data = simulated_engine(sim_t, manual_rpm if paused else None, dash.maps)

        if dash.in_splash:
            dash._draw_splash()
            import time as _t
            if _t.monotonic() - dash.splash_start >= dash.SPLASH_SECONDS:
                dash.in_splash = False
            continue

        target = float(data["rpm"])
        dash.smooth_rpm += (target - dash.smooth_rpm) * D.RPM_FOLLOW
        dash._draw(data, dash._state)

    pygame.quit()


# --------------------------------------------------------------- stills ----
def run_shots(args):
    import pygame
    os.environ["SDL_VIDEODRIVER"] = "dummy"
    pygame, D, dash = build({"splash": False})
    os.makedirs(OUT_DIR, exist_ok=True)

    scenes = [
        ("idle", 780, D.Page.GAUGE, D.Modal.NONE, D.ConnectionState.CONNECTED),
        ("cruise", 2200, D.Page.GAUGE, D.Modal.NONE, D.ConnectionState.CONNECTED),
        ("power", 3600, D.Page.GAUGE, D.Modal.NONE, D.ConnectionState.CONNECTED),
        ("limiter", D.RPM_MAX, D.Page.GAUGE, D.Modal.NONE, D.ConnectionState.CONNECTED),
        ("map_smoke", 2350, D.Page.MAPS, D.Modal.NONE, D.ConnectionState.CONNECTED),
        ("map_driver", 2350, D.Page.MAPS, D.Modal.NONE, D.ConnectionState.CONNECTED),
        ("map_torque", 2350, D.Page.MAPS, D.Modal.NONE, D.ConnectionState.CONNECTED),
        ("dyno", 2200, D.Page.DYNO, D.Modal.NONE, D.ConnectionState.CONNECTED),
        ("raw", 2200, D.Page.RAW, D.Modal.NONE, D.ConnectionState.DEMO),
        ("modal_power", 2200, D.Page.GAUGE, D.Modal.POWER, D.ConnectionState.CONNECTED),
        ("modal_connect", 2200, D.Page.GAUGE, D.Modal.CONNECT, D.ConnectionState.CONNECTED),
        ("no_ecu", 600, D.Page.GAUGE, D.Modal.NONE, D.ConnectionState.DISCONNECTED),
    ]
    for name, rpm, page, modal, state in scenes:
        dash.page = page
        dash.modal = modal
        if name.startswith("map_"):
            dash.map_kind = name[4:]
        dash.smooth_rpm = float(rpm)
        data = simulated_engine(0.0, rpm, dash.maps)
        dash._draw(data, state)
        path = os.path.join(OUT_DIR, "%s.png" % name)
        pygame.image.save(dash.screen, path)
        print("wrote", path)

    # splash on its own
    dash.in_splash = True
    dash.splash_start = __import__("time").monotonic() - 1.5
    dash._draw_splash()
    path = os.path.join(OUT_DIR, "splash.png")
    pygame.image.save(dash.screen, path)
    print("wrote", path)
    pygame.quit()


# ------------------------------------------------------------------ gif ----
def run_gif(args):
    import pygame
    os.environ["SDL_VIDEODRIVER"] = "dummy"
    try:
        from PIL import Image
    except ImportError:
        print("The GIF option needs Pillow:  pip install pillow")
        sys.exit(1)

    pygame, D, dash = build({"splash": False})
    os.makedirs(OUT_DIR, exist_ok=True)

    frames = []
    n = args.frames
    for i in range(n):
        t = (i / float(n)) * (2 * math.pi / 0.22)      # one full sweep
        data = simulated_engine(t)
        dash.smooth_rpm += (float(data["rpm"]) - dash.smooth_rpm) * D.RPM_FOLLOW
        dash._draw(data, D.ConnectionState.CONNECTED)
        raw = pygame.image.tostring(dash.screen, "RGB")
        frames.append(Image.frombytes("RGB", (D.W, D.H), raw))

    path = os.path.join(OUT_DIR, "sweep.gif")
    frames[0].save(path, save_all=True, append_images=frames[1:],
                   duration=int(1000 / args.fps), loop=0, optimize=True)
    print("wrote", path, "(%d frames)" % len(frames))
    pygame.quit()


def main():
    ap = argparse.ArgumentParser(description="TD5 dashboard preview")
    ap.add_argument("--shots", action="store_true", help="write PNG stills")
    ap.add_argument("--gif", action="store_true", help="write an animated sweep")
    ap.add_argument("--rpm", type=int, default=None, help="hold a fixed RPM")
    ap.add_argument("--no-splash", action="store_true", help="skip the splash")
    ap.add_argument("--frames", type=int, default=60, help="GIF frame count")
    ap.add_argument("--fps", type=int, default=15, help="GIF frame rate")
    args = ap.parse_args()

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    if args.shots:
        run_shots(args)
    elif args.gif:
        run_gif(args)
    else:
        run_live(args)


if __name__ == "__main__":
    main()
