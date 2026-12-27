#!/usr/bin/env bash
# =============================================================
#  Report the state of saved WiFi networks and fix common faults.
#      bash wifi-doctor.sh            report only
#      bash wifi-doctor.sh --fix      also repair what it can
# =============================================================
set -uo pipefail
FIX=0
[ "${1:-}" = "--fix" ] && FIX=1

echo "=== saved wifi profiles ==="
printf "%-28s %-6s %-5s %s\n" NAME AUTO PRIO FILE
nmcli -t -f NAME,TYPE,AUTOCONNECT,AUTOCONNECT-PRIORITY connection show \
| while IFS= read -r line; do
    name=${line%%:*}
    rest=${line#*:}
    type=${rest%%:*}
    case "$type" in *wireless|wifi) ;; *) continue ;; esac
    rest=${rest#*:}
    auto=${rest%%:*}
    prio=${rest#*:}
    file=$(ls /etc/NetworkManager/system-connections/ 2>/dev/null \
           | grep -iF "$name" | head -1)
    printf "%-28s %-6s %-5s %s\n" "$name" "$auto" "$prio" "${file:-MISSING}"
done

echo
echo "=== profiles on disk ==="
sudo ls -1 /etc/NetworkManager/system-connections/ 2>/dev/null || echo "  cannot read"

echo
echo "=== currently connected ==="
nmcli -t -f DEVICE,TYPE,STATE,CONNECTION device | grep wifi || echo "  none"
nmcli -g IP4.ADDRESS device show "${TD5_WIFI_IFACE:-wlan0}" 2>/dev/null \
    | head -1 | sed 's/^/  address: /'

if [ "$FIX" = "1" ]; then
    echo
    echo "=== repairing ==="
    nmcli -t -f NAME,TYPE connection show | while IFS= read -r line; do
        name=${line%%:*}
        type=${line##*:}
        case "$type" in *wireless|wifi) ;; *) continue ;; esac
        sudo nmcli connection modify "$name" \
            connection.autoconnect yes \
            connection.autoconnect-retries 0 >/dev/null 2>&1 \
            && echo "  $name: autoconnect on, unlimited retries"
    done
    echo
    echo "Done. Saved networks will now be retried indefinitely rather than"
    echo "giving up after a few failures."
fi
