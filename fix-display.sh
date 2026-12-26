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
sudo systemctl enable ${SERVICE} >/dev/null 2>&1 || true
sudo systemctl restart ${SERVICE}
sleep 4

echo
echo "--- unit check ---"
grep -E "^(User|Environment|ExecStart)=" /etc/systemd/system/${SERVICE}.service
echo "enabled at boot: $(systemctl is-enabled ${SERVICE})"
echo
echo "--- what it reported ---"
journalctl -u ${SERVICE} -n 12 --no-pager | sed 's/^/  /'
echo

if journalctl -u ${SERVICE} -n 20 --no-pager | grep -q "\[fb\]"; then
    echo "OK: using the framebuffer, the panel should be live."
elif journalctl -u ${SERVICE} -n 20 --no-pager | grep -q "KMSDRM"; then
    echo "PROBLEM: still on KMSDRM, which draws nothing on this panel."
    echo "         TD5_VIDEO=fb did not take effect."
else
    echo "Could not tell which video path was used - check the log above."
fi
