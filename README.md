# TD5 Dashboard

Land Rover TD5 engine dashboard for **Raspberry Pi 5**, **Debian Bookworm
Lite 64-bit**, on a **1024 x 600 HDMI touchscreen** (Elecrow 7 inch).

Protocol work based on [hairyone/pyTD5Tester](https://github.com/hairyone/pyTD5Tester)
(Apache-2.0) and [EA2EGA/Ekaitza_Itzali](https://github.com/EA2EGA/Ekaitza_Itzali) (BSD-2).

---

## Hardware

| Item | Notes |
|------|-------|
| Raspberry Pi 5 | any RAM size |
| Elecrow 7in touchscreen, 1024x600 | **HDMI** for video, **USB** for touch |
| VAG KKL diagnostic cable | **must** contain a genuine FTDI FT232R — check with `lsusb \| grep 0403` |
| USB stick | FAT32, for data logging — optional |

### A note on forcing the HDMI mode

On the Pi 5 the old `hdmi_group`, `hdmi_mode` and `hdmi_cvt` lines in
`config.txt` **do nothing**. Firmware no longer sets the video mode — the
kernel KMS driver does, and it reads the mode from a `video=` argument on the
kernel command line. The installer therefore appends this to
`/boot/firmware/cmdline.txt`:

```
video=HDMI-A-1:1024x600M@60D
```

`HDMI-A-1` is the port nearest the USB-C power socket. If you used the other
one, re-run with `TD5_HDMI_PORT=HDMI-A-2 bash install.sh`. A backup of the
original cmdline is kept as `cmdline.txt.td5-backup`.

Many Elecrow panels report correct EDID and work without forcing, but forcing
costs nothing and removes the guesswork. To see what the kernel actually
offers, run `modetest -c | grep -A3 connected`.

A CH340 clone cable reports `1a86:7523` and will not work. The fast-init
sequence needs FTDI bit-bang mode, which clones do not provide.

---

## Install

On the Pi:

```bash
sudo apt install -y git
git clone https://github.com/YOUR_USERNAME/td5-dashboard.git ~/td5_dashboard
cd ~/td5_dashboard
bash install.sh
sudo reboot
```

The installer works from wherever the repository is cloned. It sets up Python,
blacklists `ftdi_sio` so pyftdi can claim the cable, adds your user to the
hardware groups, enables KMS, grants shutdown rights to the power button,
creates your `sensors.cfg`, and installs an autostart service.

## Updating

```bash
cd ~/td5_dashboard
bash update.sh
```

That pulls the latest code, refreshes Python packages and restarts the service.
**Your calibration is safe** — `sensors.cfg` is in `.gitignore`, so it is never
tracked, overwritten or conflicted. If a new release adds sensors to
`sensors.default.cfg` that your file lacks, they are used automatically and
`update.sh` lists them. Your own settings always win. To hide a new sensor, copy
its section into `sensors.cfg` and set `enabled = false`.

**If you installed before the map page existed:** `inj_qty` was reading the wrong
bytes. This is corrected at startup. See [docs/LIVE_MAPS.md](docs/LIVE_MAPS.md).

---

## The four pages

**Gauge page** — RPM band across the top with nine shift lights, big RPM and
speed figures, and eight data cells. At maximum RPM the band and lights flash,
each keeping its own zone colour.

**Map page** — the smoke limiter, driver wish and torque limiter maps with the live
position lit up, and which one is setting the fuel. You read the
maps from the ECU with a button and save them as a template. See
[docs/LIVE_MAPS.md](docs/LIVE_MAPS.md).

**Dyno page** — power and torque from one full-throttle pull, worked out from
weight, road speed and acceleration, with a coast test for tyre and air losses.
Compare runs, average both directions, copy to USB. Read
[docs/DYNO.md](docs/DYNO.md) before the first run.

**Raw page** — every sensor listed with its PID, formula, scaled value and raw
integer. This is the calibration screen.

Switch pages with the **PAGE** button or the Tab key.

---

## Previewing on your PC

You do not need the Pi to see layout changes. `preview.py` drives the real
dashboard code with a simulated engine, so what you see is what the Pi renders.

```bash
pip install pygame pillow
python preview.py
```

| Key | Action |
|-----|--------|
| space | pause / resume the engine simulation |
| left / right | nudge RPM while paused |
| r | jump to the rev limiter and watch it flash |
| tab | cycle gauge / map / raw page |
| s | save a PNG of the current frame |
| esc or q | quit |

Other modes:

```bash
python preview.py --shots       # PNG stills of every screen -> preview_out/
python preview.py --gif         # animated rev sweep -> preview_out/sweep.gif
python preview.py --rpm 3200    # hold a fixed RPM
```

Mouse clicks work as touches, so the buttons and dialogs can be tested too.

---

## How the screen is driven

The dashboard writes straight to the Linux framebuffer (`/dev/fb0`) rather
than letting SDL own the display.

That is deliberate. SDL2's `kmsdrm` backend needs DRM mastership and a virtual
terminal switched into graphics mode. On a Pi 5 under systemd it frequently
gets neither, and when that happens it does not complain — it reports the
right driver, opens the right card, raises no error, and displays nothing at
all. Hours disappear into that. The framebuffer has none of those
requirements and always scans out.

`fb_output.py` reads the real geometry and colour masks through
`FBIOGET_VSCREENINFO`, then builds a pygame surface with that exact pixel
layout, so each frame is a plain memory copy. On this panel that is 16bpp
RGB565 at 1024x600, 1.2 MB a frame. The copy waits for the panel to finish the
frame before, where the driver can say when that is. The screen is only redrawn
when something on it has changed.

Override with `TD5_VIDEO=sdl` to try SDL, or `TD5_VIDEO=fb` to force the
framebuffer.

---

## Touchscreen

Because the dashboard draws to the framebuffer, SDL runs on its dummy video
driver, which delivers no input events at all. `touch_input.py` therefore
reads the touchscreen directly from `/dev/input` and posts ordinary pygame
mouse events, so the rest of the code is unaware of the difference.

Check it, and find the right orientation, with:

```bash
./venv/bin/python touch-test.py
```

Tap each corner. If the reported coordinates do not match where you pressed,
set one or more of these and try again:

| Variable | Fixes |
|---|---|
| `TD5_TOUCH_SWAP_XY=1` | axes transposed |
| `TD5_TOUCH_INVERT_X=1` | mirrored left to right |
| `TD5_TOUCH_INVERT_Y=1` | mirrored top to bottom |
| `TD5_TOUCH_DEVICE=/dev/input/eventN` | wrong device picked |

Once you know the combination, add it to the service:

```bash
sudo systemctl edit td5-dashboard
```

```ini
[Service]
Environment=TD5_TOUCH_SWAP_XY=1
```

---

## Bench testing without the car

Skip the 60 second ECU wait and go straight to simulated data:

```bash
cd ~/td5_dashboard
TD5_DEMO=1 ./venv/bin/python td5_dashboard.py
```

or `./venv/bin/python td5_dashboard.py --demo`. The CONNECT button still
works, so you can switch to a real ECU without restarting.

---

## Editing the scaling on screen

Switch to the raw page with **PAGE** and tap any sensor row. The scaling
editor opens with that sensor's formula, a keypad of the characters a formula
can contain, and a live preview showing what the current raw value from the
ECU becomes under the formula you are typing.

That preview is the point: you can see `raw 2962 gives 23.000 C` before
committing to anything, rather than saving and hoping.

**SAVE** writes the formula into `sensors.cfg`, keeping the file's comments,
and reloads it into the running dashboard and the ECU polling thread without
dropping the connection. **raw only** resets the sensor to unscaled, which is
where you start a calibration run.

Formulas are checked before they are saved. Anything that is not arithmetic on
`raw` is refused, as is an exponent large enough to lock up the display.

---

## WiFi from the touchscreen

**POWER → WiFi / Network** opens the network panel. It shows the current SSID,
signal strength and — the part that matters — the exact `ssh user@address`
line for reaching the Pi.

That address is the point of the whole panel. On a phone hotspot the Pi gets
whatever the phone hands out, and without a keyboard attached there is no
other way to find it.

Tap a network to join it. A saved one connects straight away; a new one asks
for the password on a keyboard with shift and a symbols layer, because WPA
keys are not lowercase words. **Rescan** looks again.

This solves a chicken-and-egg problem: somewhere new, you need SSH to add a
network but cannot SSH until the Pi is on one. The screen is the only way in.

Networks joined from the panel are saved with autoconnect on and unlimited
retries, so they come back by themselves on later boots. The panel shows how
many are remembered.

If a network is not being remembered:

```bash
bash wifi-doctor.sh          # report saved profiles and their settings
bash wifi-doctor.sh --fix    # turn autoconnect on for every saved network
```

Changing networks needs root, so the installer adds a sudoers rule scoped to
the `nmcli` binary alone. On an existing install, grant it with:

```bash
bash setup-network-ui.sh
```

---

## Adding a WiFi network over SSH

Bookworm uses NetworkManager, so the Pi can hold several networks and connect
to whichever is in range.

```bash
bash add-wifi.sh                      # list saved networks
bash add-wifi.sh scan                 # show what is in range
bash add-wifi.sh "HomeWiFi" "pass"    # add one
bash add-wifi.sh "Phone" "pass" 50    # add with a priority
bash add-wifi.sh forget "OldWiFi"     # remove one
```

The profile is created without connecting, so adding a network that is out of
range cannot drop the connection you are using at the time. Higher priority
wins when two saved networks are both available.

---

## Calibrating the sensors

Only RPM, speed and battery voltage are confirmed against real TD5 ECUs.
The rest use community formulas that need checking on your engine.

1. Connect to the car and let the dashboard link up
2. Plug in a FAT32 USB stick — logging starts on its own, the status bar
   shows the filename and row count
3. Drive, or idle and blip the throttle
4. Pull the stick and open the CSV in Excel
5. Compare the `*_raw` columns against values you know
6. Write the formula into `sensors.cfg`
7. `sudo systemctl restart td5-dashboard`

### Formula syntax

Use `raw` for the number the ECU sent. Operators: `+ - * / ^ ( )`

```ini
formula = raw                   # leave it alone
formula = raw / 10.0 - 273.2    # kelvin x10 to celsius
formula = raw / 1000.0          # millivolts to volts
formula = (raw - 500) / 10.0    # offset then scale
formula = raw ^ 0.5             # square root
```

Setting `formula = raw` on everything is the best starting point for a
calibration run — you then see exactly what the ECU reports.

---

## Recording a log

Press **RECORD** in the status bar. You are asked where the file should go —
any mounted USB stick, or the Pi's own storage at `~/td5_logs` — and then for
a name, using an on-screen keyboard. A sensible default name is filled in, so
you can just press START.

While recording, the button becomes a pulsing **STOP** and the status bar
shows the file name, elapsed time and row count. Press STOP to close the file.

Nothing is recorded until you ask for it, and an existing file is never
overwritten: a clashing name gets a timestamp appended.

The name is sanitised before use — anything other than letters, digits,
space, dot, underscore and hyphen is dropped, and `.csv` is appended if you
leave it off.

---

## CSV logging

Every row starts with `time_s`, a stopwatch: seconds since you pressed RECORD, with
no date or clock time. Then come each scaled value, each raw
integer, and the derived boost / fuel flow / economy / AFR / lambda / limiter / `ve`
figures. One row
every 0.5 s. The file is flushed after each write, so pulling the stick or
losing power never costs more than the last row.

Files land on the stick as `td5_log_YYYY-MM-DD_HH-MM-SS.csv`.

### How the stick gets mounted

Raspberry Pi OS Lite runs no desktop session, so `udisks2` is never triggered
and removable media would otherwise never be mounted at all. The installer
therefore adds a udev rule that mounts any USB partition directly with
`systemd-mount`, at `/media/td5usb`, owned by your user so the dashboard can
write without root. FAT32 is handled by the kernel's own vfat driver — no
extra package needed.

Check it is working:

```bash
lsblk -o NAME,FSTYPE,SIZE,MOUNTPOINT
findmnt /media/td5usb
```

---

## Files

| File | Purpose |
|------|---------|
| `td5_dashboard.py` | the pygame interface |
| `td5_comms.py` | K-line / KWP2000 communication with the ECU |
| `sensor_config.py` | reads `sensors.cfg` and compiles the formulas |
| `sensors.default.cfg` | template, tracked by git |
| `sensors.cfg` | **edit this** to calibrate — untracked, created on first run |
| `update.sh` | pull latest code and restart |
| `preview.py` | desktop simulator, no Pi needed |
| `fb_output.py` | framebuffer output path |
| `touch_input.py` | reads the touchscreen from /dev/input |
| `ecu-test.py` | shows every byte of the ECU login |
| `touch-test.py` | touch checker and orientation helper |
| `network.py` | WiFi control through NetworkManager |
| `add-wifi.sh` | add or manage WiFi networks over SSH |
| `setup-network-ui.sh` | grant the dashboard permission to change WiFi |
| `wifi-doctor.sh` | report and repair saved WiFi profiles |
| `mount-usb.sh` | mount a stick by hand |
| `fix-display.sh` | reinstall just the service unit |
| `csv_logger.py` | USB stick logging |
| `engine_maps.py` | the three fuel maps: templates and looking up |
| `dyno.py` | the dyno sums, separate from the screen |
| `docs/DYNO.md` | how to do a dyno run, and what the result is worth |
| `docs/LIVE_MAPS.md` | how the map page works, and the fuelling byte map |
| `tests/` | checks that need no car: `python3 -m unittest discover tests` |
| `install.sh` | one-shot installer |
| `logo.png` | optional splash image |

---

## Troubleshooting

| Symptom | Check |
|---------|-------|
| black screen | `journalctl -u td5-dashboard -f`; check it printed a `[fb]` line |
| `EGL not initialized` | Mesa drivers missing: `sudo apt install libgl1-mesa-dri libegl1 libgles2 libgbm1` |
| console login showing over the dashboard | `sudo systemctl disable --now getty@tty1` |
| runs with no error but screen stays blank | SDL opened the render-only DRM card. The dashboard auto-detects the right one; to force it, `SDL_KMSDRM_DEVICE_INDEX=1`. Check which card has the output with `modetest -M vc4 -c \| grep connected` |
| wrong resolution or no picture | `modetest -c \| grep -A3 connected`; try `TD5_HDMI_PORT=HDMI-A-2 bash install.sh` |
| `kmsdrm not available` | user must be in `video` and `render` groups — reboot after installing |
| cable not found | `lsusb \| grep 0403`; confirm `ftdi_sio` is blacklisted; reboot |
| connects, then drops after a few seconds | `journalctl -u td5-dashboard -n 60 \| grep comms` shows the last fault, with the bytes that came back; it is also under **CONNECT** |
| values all `--` | wrong formula or PID — switch to the raw page and look at the raw column |
| no USB logging | `findmnt /media/td5usb`; if empty, `sudo udevadm control --reload-rules` then re-insert the stick |
| touch does nothing | run `./venv/bin/python touch-test.py`; user must be in the `input` group |

The dashboard falls back to demo mode after 60 seconds without an ECU, so the
screen is never blank while you work on the wiring.
