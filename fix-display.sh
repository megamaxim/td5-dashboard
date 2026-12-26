#!/usr/bin/env bash
# =============================================================
#  Reinstall just the systemd service unit with the display
#  fixes, without re-running the whole installer.
#      bash fix-display.sh
# =============================================================
set -euo pipefail

APP_DIR="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
APP_USER="${SUDO_USER:-$USER}"
SERVICE=td5-dashboard

echo "Rewriting ${SERVICE}.service for $APP_USER at $APP_DIR"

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

# Stop the kernel console repainting over the dashboard.
ExecStartPre=+/bin/sh -c 'for v in /sys/class/vtconsole/vtcon*; do grep -qi "frame buffer" $v/name 2>/dev/null && echo 0 > $v/bind; done'
ExecStopPost=+/bin/sh -c 'for v in /sys/class/vtconsole/vtcon*; do grep -qi "frame buffer" $v/name 2>/dev/null && echo 1 > $v/bind; done'
ExecStartPre=/bin/sh -c 'for i in $(seq 1 20); do [ -e /dev/fb0 ] && exit 0; sleep 0.5; done; exit 0'
ExecStart=$APP_DIR/venv/bin/python $APP_DIR/td5_dashboard.py
Restart=on-failure
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl restart ${SERVICE}
sleep 3
systemctl status ${SERVICE} --no-pager --lines=12
