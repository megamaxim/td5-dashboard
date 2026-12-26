#!/usr/bin/env python3
"""
touch-test.py — check the touchscreen without running the dashboard.

    ./venv/bin/python touch-test.py

Prints every tap with its raw and screen coordinates. Touch each corner
in turn; if the coordinates do not match where you pressed, set one or
more of these and run it again:

    TD5_TOUCH_SWAP_XY=1
    TD5_TOUCH_INVERT_X=1
    TD5_TOUCH_INVERT_Y=1

Whatever combination works, put the same variables into the service
with: sudo systemctl edit td5-dashboard
"""
import os
import sys
import time

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")

import pygame                                            # noqa: E402
import touch_input                                       # noqa: E402

W, H = 1024, 600

pygame.init()
pygame.display.set_mode((W, H))

path, name = touch_input.find_touch_device()
print("device : %s" % (path or "NOT FOUND"))
print("name   : %s" % (name or "-"))
if not path:
    print("\nNothing with absolute axes in /proc/bus/input/devices.")
    print("Check it is enumerated:   grep -A5 -i touch /proc/bus/input/devices")
    sys.exit(1)

reader = touch_input.TouchReader(W, H)
if not reader.active:
    print("\nCould not open the device. Are you in the 'input' group?")
    print("   id | grep input")
    sys.exit(1)

print("\nTap the screen. Corners first. Ctrl+C to stop.\n")
print("  expect top-left ~ (0,0) and bottom-right ~ (%d,%d)\n" % (W - 1, H - 1))

try:
    while True:
        for ev in pygame.event.get():
            if ev.type == pygame.MOUSEBUTTONDOWN:
                print("  tap at screen %-12s  raw (%s, %s)"
                      % (str(ev.pos), reader._x, reader._y))
        time.sleep(0.02)
except KeyboardInterrupt:
    print("\nstopped")
    reader.stop()
