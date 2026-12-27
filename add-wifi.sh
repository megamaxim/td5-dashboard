#!/usr/bin/env bash
# =============================================================
#  Add or manage WiFi networks on the Pi.
#
#    bash add-wifi.sh                       list saved networks
#    bash add-wifi.sh scan                  show networks in range
#    bash add-wifi.sh "SSID" "password"     add one
#    bash add-wifi.sh "SSID" "password" 50  add with a priority
#    bash add-wifi.sh forget "SSID"         remove one
#
#  Bookworm uses NetworkManager, so several networks can be saved
#  at once. The Pi connects to whichever is in range, highest
#  priority first. Nothing here disturbs an active SSH session on
#  a different interface.
# =============================================================
set -uo pipefail

list_saved() {
    echo "=== saved networks (highest priority first) ==="
    nmcli -f NAME,TYPE,AUTOCONNECT,AUTOCONNECT-PRIORITY connection show \
        | awk 'NR==1 || /wifi/'
    echo
    echo "=== currently connected ==="
    nmcli -f IN-USE,SSID,SIGNAL,RATE device wifi list 2>/dev/null | awk 'NR==1 || /^\*/'
}

case "${1:-}" in
    "" )
        list_saved
        exit 0 ;;
    scan )
        echo "Scanning..."
        sudo nmcli device wifi rescan 2>/dev/null
        sleep 2
        nmcli -f IN-USE,SSID,SIGNAL,SECURITY device wifi list
        exit 0 ;;
    forget )
        SSID="${2:-}"
        [ -n "$SSID" ] || { echo "Usage: bash add-wifi.sh forget \"SSID\""; exit 1; }
        sudo nmcli connection delete "$SSID" && echo "Removed $SSID"
        exit $? ;;
esac

SSID="$1"
PASS="${2:-}"
PRIO="${3:-}"

if [ -z "$PASS" ]; then
    echo "Usage: bash add-wifi.sh \"SSID\" \"password\" [priority]"
    exit 1
fi

echo "Adding \"$SSID\"..."

# Create the profile without connecting, so adding a network that is not
# in range cannot drop the one you are using right now.
if nmcli -g NAME connection show | grep -Fxq "$SSID"; then
    echo "  profile exists, updating the password"
    sudo nmcli connection modify "$SSID" wifi-sec.psk "$PASS"
else
    sudo nmcli connection add type wifi \
        con-name "$SSID" ifname wlan0 ssid "$SSID" \
        wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$PASS" \
        connection.autoconnect yes >/dev/null || {
            echo "  failed to add"; exit 1; }
fi

if [ -n "$PRIO" ]; then
    sudo nmcli connection modify "$SSID" connection.autoconnect-priority "$PRIO"
    echo "  priority $PRIO"
fi

echo
echo "Added. The Pi will use it automatically when it is in range."
echo "Higher priority wins when two saved networks are both available."
echo
list_saved
