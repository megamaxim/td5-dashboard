#!/usr/bin/env bash
# Grant the dashboard permission to change WiFi, without re-running install.sh.
set -euo pipefail
APP_USER="${SUDO_USER:-$USER}"
echo "$APP_USER ALL=(ALL) NOPASSWD: /usr/bin/nmcli" \
  | sudo tee /etc/sudoers.d/td5-nmcli >/dev/null
sudo chmod 440 /etc/sudoers.d/td5-nmcli
echo "Done. Checking it works:"
sudo -n /usr/bin/nmcli -t -f DEVICE,TYPE,STATE device >/dev/null \
  && echo "  nmcli runs without a password prompt" \
  || echo "  FAILED - the dashboard will not be able to change networks"
