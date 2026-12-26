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
    libusb-1.0-0 \
    fonts-dejavu-core \
    exfat-fuse udisks2 \
    git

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
sudo udevadm control --reload-rules
sudo udevadm trigger

# ---- 4. groups ----------------------------------------------------------
echo
echo "[4/7] adding $APP_USER to hardware groups"
sudo usermod -aG dialout,video,render,input,plugdev "$APP_USER"

# ---- 5. display ---------------------------------------------------------
echo
echo "[5/7] checking display configuration"
CONFIG=/boot/firmware/config.txt
if [ -f "$CONFIG" ]; then
  # Pi 5 only supports full KMS. Never switch this to fkms.
  if ! grep -q "^dtoverlay=vc4-kms-v3d" "$CONFIG"; then
    echo "dtoverlay=vc4-kms-v3d" | sudo tee -a "$CONFIG" >/dev/null
    echo "  enabled vc4-kms-v3d"
  else
    echo "  vc4-kms-v3d already enabled"
  fi
  if ! grep -q "^# TD5_DASHBOARD" "$CONFIG"; then
    sudo tee -a "$CONFIG" >/dev/null <<'EOF'

# TD5_DASHBOARD
display_auto_detect=1
disable_splash=1
EOF
    echo "  display settings added"
  fi
else
  echo "  WARNING: $CONFIG not found, skipping"
fi

# ---- 6. shutdown permission --------------------------------------------
echo
echo "[6/7] allowing the power button to shut down"
echo "$APP_USER ALL=(ALL) NOPASSWD: /sbin/shutdown, /usr/sbin/shutdown" \
  | sudo tee /etc/sudoers.d/td5-shutdown >/dev/null
sudo chmod 440 /etc/sudoers.d/td5-shutdown

# ---- 7. service ---------------------------------------------------------
echo
echo "[7/7] installing the systemd service"
sudo tee /etc/systemd/system/${SERVICE}.service >/dev/null <<EOF
[Unit]
Description=TD5 Land Rover Dashboard
After=multi-user.target systemd-udev-settle.service
Wants=systemd-udev-settle.service

[Service]
Type=simple
User=$APP_USER
Group=$APP_USER
SupplementaryGroups=video render input dialout
WorkingDirectory=$APP_DIR
Environment=SDL_VIDEODRIVER=kmsdrm
Environment=PYTHONUNBUFFERED=1
ExecStartPre=/bin/sh -c 'for i in \$(seq 1 20); do [ -e /dev/dri/card0 ] || [ -e /dev/dri/card1 ] && exit 0; sleep 0.5; done; exit 0'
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

 Useful commands:
     sudo systemctl status $SERVICE
     sudo systemctl restart $SERVICE
     journalctl -u $SERVICE -f
     lsusb | grep 0403

 Calibration:
     edit sensors.cfg, then restart the service

 Updating later:
     bash update.sh
==============================================
EOF
