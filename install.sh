#!/usr/bin/env bash
# =============================================================
#  TD5 Dashboard installer
#  Raspberry Pi 5  /  Debian Bookworm Lite 64-bit
#  Run as your normal user:   bash install.sh
# =============================================================
set -euo pipefail

# Install from wherever this script lives, so a git clone to any path works.
APP_DIR="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
APP_USER="${SUDO_USER:-$USER}"
SERVICE="td5-dashboard"

echo "=============================================="
echo " TD5 Dashboard installer"
echo " user      : $APP_USER"
echo " directory : $APP_DIR"
echo "=============================================="

if [ ! -f "$APP_DIR/td5_dashboard.py" ]; then
  echo "ERROR: td5_dashboard.py is not next to install.sh."
  echo "Run install.sh from inside the cloned repository."
  exit 1
fi

# ---- 1. system packages -------------------------------------------------
echo
echo "[1/7] installing system packages"
sudo apt-get update -q
sudo apt-get install -y --no-install-recommends \
    python3-pip python3-venv python3-pygame \
    libsdl2-2.0-0 libsdl2-ttf-2.0-0 libsdl2-image-2.0-0 \
    libgl1-mesa-dri libegl1 libgles2 libgbm1 \
    libusb-1.0-0 \
    fonts-dejavu-core \
    git libdrm-tests

# ---- 2. python environment ---------------------------------------------
echo
echo "[2/7] creating virtual environment"
python3 -m venv --system-site-packages "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install --quiet --upgrade pip
"$APP_DIR/venv/bin/pip" install --quiet pyftdi

# ---- 2b. local calibration file ----------------------------------------
if [ ! -f "$APP_DIR/sensors.cfg" ] && [ -f "$APP_DIR/sensors.default.cfg" ]; then
  cp "$APP_DIR/sensors.default.cfg" "$APP_DIR/sensors.cfg"
  echo "      created sensors.cfg from the template"
fi
chown "$APP_USER":"$APP_USER" "$APP_DIR/sensors.cfg" 2>/dev/null || true

# ---- 3. FTDI access -----------------------------------------------------
echo
echo "[3/7] configuring the FTDI cable"
# pyftdi talks to the chip over libusb, so the kernel driver must let go
echo "blacklist ftdi_sio" | sudo tee /etc/modprobe.d/blacklist-ftdi.conf >/dev/null
sudo modprobe -r ftdi_sio 2>/dev/null || true

sudo tee /etc/udev/rules.d/99-td5-ftdi.rules >/dev/null <<'EOF'
SUBSYSTEM=="usb", ATTR{idVendor}=="0403", ATTR{idProduct}=="6001", GROUP="dialout", MODE="0660"
SUBSYSTEM=="usb", ATTR{idVendor}=="0403", ATTR{idProduct}=="6014", GROUP="dialout", MODE="0660"
EOF
# ---- 3b. USB stick auto-mount ------------------------------------------
# Lite has no desktop session, so nothing triggers udisks2 and a USB stick
# would never be mounted. Mount it directly from udev instead.
if [ -f "$APP_DIR/99-td5-usb-automount.rules" ]; then
  UID_N="$(id -u "$APP_USER")"
  GID_N="$(id -g "$APP_USER")"
  sed -e "s/uid=1000/uid=${UID_N}/g" -e "s/gid=1000/gid=${GID_N}/g" \
      "$APP_DIR/99-td5-usb-automount.rules" \
      | sudo tee /etc/udev/rules.d/99-td5-usb-automount.rules >/dev/null
  sudo mkdir -p /media/td5usb
  echo "      USB auto-mount rule installed (mounts at /media/td5usb)"
fi

sudo udevadm control --reload-rules
sudo udevadm trigger

# ---- 4. groups ----------------------------------------------------------
echo
echo "[4/7] adding $APP_USER to hardware groups"
sudo usermod -aG dialout,video,render,input,plugdev "$APP_USER"

# ---- 5. display ---------------------------------------------------------
# Elecrow 7 inch HDMI panel, 1024x600.
#
# IMPORTANT: on the Pi 5 the old hdmi_group / hdmi_mode / hdmi_cvt lines in
# config.txt do nothing. The firmware no longer sets the video mode; the
# kernel KMS driver does, and it is told what to do by a video= argument on
# the kernel command line. That is why this forces the mode in cmdline.txt.
echo
echo "[5/7] configuring the 1024x600 HDMI panel"

CONFIG=/boot/firmware/config.txt
CMDLINE=/boot/firmware/cmdline.txt
HDMI_PORT="${TD5_HDMI_PORT:-HDMI-A-1}"      # HDMI-A-1 is the port nearest USB-C
VIDEO_ARG="video=${HDMI_PORT}:1024x600M@60D"

if [ -f "$CONFIG" ]; then
  if ! grep -q "^dtoverlay=vc4-kms-v3d" "$CONFIG"; then
    echo "dtoverlay=vc4-kms-v3d" | sudo tee -a "$CONFIG" >/dev/null
    echo "      enabled vc4-kms-v3d"
  else
    echo "      vc4-kms-v3d already enabled"
  fi
  if ! grep -q "^# TD5_DASHBOARD" "$CONFIG"; then
    sudo tee -a "$CONFIG" >/dev/null <<'EOF'

# TD5_DASHBOARD
disable_splash=1
EOF
  fi
else
  echo "      WARNING: $CONFIG not found, skipping"
fi

if [ -f "$CMDLINE" ]; then
  sudo cp "$CMDLINE" "${CMDLINE}.td5-backup"
  if grep -q "video=${HDMI_PORT}:" "$CMDLINE"; then
    # replace whatever mode is already forced on this port
    sudo sed -i "s#video=${HDMI_PORT}:[^ ]*#${VIDEO_ARG}#" "$CMDLINE"
    echo "      updated existing video= to ${VIDEO_ARG}"
  else
    # cmdline.txt must stay on ONE line, so append to the end of it
    sudo sed -i "1s#\$# ${VIDEO_ARG}#" "$CMDLINE"
    echo "      added ${VIDEO_ARG}"
  fi
  echo "      backup saved as ${CMDLINE}.td5-backup"
else
  echo "      WARNING: $CMDLINE not found, skipping"
fi

# ---- 6. shutdown permission --------------------------------------------
echo
echo "[6/7] allowing the power button to shut down"
echo "$APP_USER ALL=(ALL) NOPASSWD: /sbin/shutdown, /usr/sbin/shutdown" \
  | sudo tee /etc/sudoers.d/td5-shutdown >/dev/null
sudo chmod 440 /etc/sudoers.d/td5-shutdown

# ---- 6b. free the console -----------------------------------------------
# SDL takes over the screen through KMS, but a login prompt on tty1 keeps
# redrawing on top of it. This Pi is an appliance, so hand tty1 over.
if systemctl is-enabled getty@tty1.service >/dev/null 2>&1; then
  sudo systemctl disable --now getty@tty1.service
  echo "      disabled the login prompt on tty1 (SSH is unaffected)"
else
  echo "      tty1 login prompt already disabled"
fi

# ---- 6c. network control from the touchscreen ---------------------------
# Joining a WiFi network needs root. Scoped to the nmcli binary only, so
# this grants nothing else.
echo
echo "[6c] allowing WiFi changes from the dashboard"
echo "$APP_USER ALL=(ALL) NOPASSWD: /usr/bin/nmcli" \
  | sudo tee /etc/sudoers.d/td5-nmcli >/dev/null
sudo chmod 440 /etc/sudoers.d/td5-nmcli

# ---- 7. service ---------------------------------------------------------
echo
echo "[7/7] installing the systemd service"
sudo tee /etc/systemd/system/${SERVICE}.service >/dev/null <<EOF
[Unit]
Description=TD5 Land Rover Dashboard
After=multi-user.target systemd-udev-settle.service
Wants=systemd-udev-settle.service
Conflicts=getty@tty1.service

[Service]
Type=simple
User=$APP_USER
Group=$APP_USER
SupplementaryGroups=video render input dialout tty
WorkingDirectory=$APP_DIR

# Draw straight to /dev/fb0. SDL's kmsdrm backend cannot drive this panel
# even with DRM mastership and a VT in graphics mode - it reports success
# and displays nothing. The framebuffer always scans out.
Environment=TD5_VIDEO=fb
Environment=PYTHONUNBUFFERED=1

# Wait for the framebuffer, then stop the kernel console repainting over us.
ExecStartPre=/bin/sh -c 'for i in \$(seq 1 20); do [ -e /dev/fb0 ] && exit 0; sleep 0.5; done; exit 0'
ExecStartPre=+/bin/sh -c 'for v in /sys/class/vtconsole/vtcon*; do grep -qi "frame buffer" \$v/name 2>/dev/null && echo 0 > \$v/bind; done'
ExecStopPost=+/bin/sh -c 'for v in /sys/class/vtconsole/vtcon*; do grep -qi "frame buffer" \$v/name 2>/dev/null && echo 1 > \$v/bind; done'
ExecStart=$APP_DIR/venv/bin/python $APP_DIR/td5_dashboard.py
Restart=on-failure
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable ${SERVICE}.service

cat <<EOF

==============================================
 Installation finished
==============================================

 Reboot to pick up the group changes:
     sudo reboot

 The dashboard starts automatically on boot.

 Run it by hand instead:
     cd $APP_DIR
     source venv/bin/activate
     SDL_VIDEODRIVER=kmsdrm python td5_dashboard.py

 If the panel shows nothing or the wrong size:
     modetest -c 2>/dev/null | grep -A3 connected   # list real modes
     # try the other port:
     #   TD5_HDMI_PORT=HDMI-A-2 bash install.sh

 Useful commands:
     sudo systemctl status $SERVICE
     sudo systemctl restart $SERVICE
     journalctl -u $SERVICE -f
     lsusb | grep 0403

 Bench testing with no cable attached:
     cd $APP_DIR && TD5_DEMO=1 ./venv/bin/python td5_dashboard.py

 Calibration:
     edit sensors.cfg, then restart the service

 Updating later:
     bash update.sh
==============================================
EOF
