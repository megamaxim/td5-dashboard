#!/usr/bin/env bash
# =============================================================
#  Mount a USB stick by hand, and say why automounting failed.
#      bash mount-usb.sh
# =============================================================
set -uo pipefail

MOUNT=/media/td5usb
U=$(id -u)
G=$(id -g)

echo "=== block devices ==="
lsblk -o NAME,FSTYPE,SIZE,LABEL,MOUNTPOINT,TRAN 2>/dev/null
echo
echo "=== filesystems seen by blkid ==="
sudo blkid 2>/dev/null | grep -Ei "sd[a-z]" || echo "  none on sd*"
echo

if findmnt -n "$MOUNT" >/dev/null 2>&1; then
    echo "Already mounted:"
    findmnt "$MOUNT"
    exit 0
fi

# Find the first USB block device that carries a filesystem.
CAND=""
for dev in /dev/sd[a-z][0-9] /dev/sd[a-z]; do
    [ -b "$dev" ] || continue
    # skip a whole disk that has partitions - the partition is what we want
    base=$(basename "$dev")
    if [[ "$base" =~ ^sd[a-z]$ ]] && ls /sys/block/"$base"/"$base"[0-9] >/dev/null 2>&1; then
        continue
    fi
    FSTYPE=$(sudo blkid -o value -s TYPE "$dev" 2>/dev/null)
    [ -n "$FSTYPE" ] || continue
    CAND="$dev"
    CAND_FS="$FSTYPE"
    break
done

if [ -z "$CAND" ]; then
    echo "No USB filesystem found. Is the stick plugged in?"
    echo "Check the kernel saw it:   dmesg | tail -20"
    exit 1
fi

echo "Mounting $CAND ($CAND_FS) at $MOUNT"
sudo mkdir -p "$MOUNT"

case "$CAND_FS" in
    vfat|exfat|ntfs)
        sudo mount -o "uid=$U,gid=$G,umask=000" "$CAND" "$MOUNT" ;;
    *)
        sudo mount "$CAND" "$MOUNT"
        sudo chown "$U:$G" "$MOUNT" ;;
esac

if findmnt -n "$MOUNT" >/dev/null 2>&1; then
    echo
    findmnt "$MOUNT"
    echo
    if touch "$MOUNT/.td5write" 2>/dev/null; then
        rm -f "$MOUNT/.td5write"
        echo "Writable. The RECORD button will offer it now."
    else
        echo "Mounted but NOT writable by $(whoami)."
    fi
else
    echo "Mount failed. See the error above."
    exit 1
fi
