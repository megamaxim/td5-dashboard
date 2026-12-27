#!/usr/bin/env bash
# =============================================================
#  Pull the latest code and restart the dashboard.
#  Run on the Pi:   bash update.sh
#
#  Your sensors.cfg is untracked, so your calibration survives.
# =============================================================
set -euo pipefail

cd "$(dirname "$(readlink -f "$0")")"
SERVICE=td5-dashboard

echo "Fetching latest code..."
git pull --ff-only

# Pick up any new Python dependencies
if [ -x venv/bin/pip ]; then
  echo "Updating Python packages..."
  ./venv/bin/pip install --quiet --upgrade -r requirements.txt
fi

# Tell the user if the template gained new sensors they do not have yet
if [ -f sensors.cfg ] && [ -f sensors.default.cfg ]; then
  NEW=$(grep -oP '^\[\K[^\]]+' sensors.default.cfg \
        | while read -r s; do
            grep -q "^\[$s\]" sensors.cfg || echo "$s"
          done)
  if [ -n "$NEW" ]; then
    echo
    echo "NOTE: using the default settings for sensors not in your sensors.cfg:"
    echo "$NEW" | sed 's/^/      /'
    echo "      Copy a section across only if you want to change or hide it."
  fi
fi

if systemctl list-unit-files "${SERVICE}.service" >/dev/null 2>&1; then
  echo "Restarting ${SERVICE}..."
  sudo systemctl restart "${SERVICE}"
  sleep 2
  systemctl --no-pager --lines=0 status "${SERVICE}" || true
fi

echo
echo "Update complete."
