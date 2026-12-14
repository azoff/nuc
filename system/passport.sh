#!/usr/bin/env bash
# Formats the WD My Passport as ext4 at PASSPORT_MOUNT_PATH, and moves the photo data off the root disk onto SHARED_MOUNT_PATH.
set -euo pipefail
cd "$(dirname "$0")/.."
[ "$(id -u)" = 0 ] || { echo "run as root: make passport"; exit 1; }
envget() { grep -E "^$1=" .env | tail -1 | cut -d= -f2-; }
MNT=$(envget PASSPORT_MOUNT_PATH); PHOTOS=$(envget PHOTOS_PATH); SHARED=$(envget SHARED_MOUNT_PATH)
[ -n "$MNT" ] && [ -n "$PHOTOS" ] && [ -n "$SHARED" ] || { echo "PASSPORT_MOUNT_PATH, PHOTOS_PATH and SHARED_MOUNT_PATH must be set in .env"; exit 1; }
mountpoint -q "$SHARED" || { echo "$SHARED is not mounted"; exit 1; }

shopt -s nullglob
ids=(/dev/disk/by-id/usb-WD_My_Passport_*-0:0)
[ ${#ids[@]} = 1 ] || { echo "expected exactly one My Passport, found ${#ids[@]}"; exit 1; }
disk=$(readlink -f "${ids[0]}")
[ "$(lsblk -bdno SIZE "$disk")" -gt 4000000000000 ] || { echo "$disk is not the 5 TB drive"; exit 1; }

if [ "$(blkid -s LABEL -o value "${disk}1" 2>/dev/null)" != passport ]; then
  ! lsblk -no MOUNTPOINTS "$disk" | grep -q . || { echo "$disk is mounted; unmount it first"; exit 1; }
  # refuse to format a drive holding anything beyond the factory files, unless FORCE=1
  tmp=$(mktemp -d); mount -o ro "${disk}1" "$tmp"
  extra=$(find "$tmp" -mindepth 1 -maxdepth 1 ! -iname 'System Volume Information' ! -iname '$RECYCLE.BIN' \
    ! -iname '*WD*' ! -iname '*Western Digital*' ! -iname 'autorun.inf' ! -iname '*.ico' ! -iname '*.url' -printf '%f\n')
  umount "$tmp"; rmdir "$tmp"
  if [ -n "$extra" ] && [ "${FORCE:-0}" != 1 ]; then echo "not formatting, the drive holds:"; echo "$extra"; exit 1; fi
  wipefs -a "$disk"
  parted -s "$disk" mklabel gpt mkpart passport ext4 0% 100%
  udevadm settle
  mkfs.ext4 -F -L passport -m 0 -E root_owner=1000:1000 "${disk}1"
fi

uuid=$(blkid -s UUID -o value "${disk}1")
grep -q "$uuid" /etc/fstab || echo "UUID=$uuid $MNT ext4 defaults,nofail,x-systemd.device-timeout=30s 0 2" >> /etc/fstab
mkdir -p "$MNT"; systemctl daemon-reload
mountpoint -q "$MNT" || mount "$MNT"
install -d -o 1000 -g 1000 "$SHARED/photos" "$SHARED/photos/icloud-library"
install -d -o root -g root "$SHARED/photos/immich"

docker compose stop immich-server icloud-photos-sync
lib="$PHOTOS/icloud-library/library/"
while pgrep -f "rsync.*$lib" >/dev/null; do sleep 10; done  # a copy started by hand finishes first
copy() { rsync -aHAX --info=progress2 "$1" "$2"; [ -z "$(rsync -aHAXn --itemize-changes "$1" "$2")" ]; }
if [ -d "$lib" ]; then
  # a copy marked done has been syncing since; copying the old one again would undo that
  [ -e "$SHARED/photos/icloud-library/.copied-from-loop" ] || copy "$lib" "$SHARED/photos/icloud-library/"
  umount "$PHOTOS/icloud-library"
  sed -i '\#icloud-library.img#d' /etc/fstab; systemctl daemon-reload
  rm -f "$PHOTOS/icloud-library.img"; rmdir "$PHOTOS/icloud-library"
fi
if [ -d "$PHOTOS/immich" ]; then
  copy "$PHOTOS/immich/" "$SHARED/photos/immich/"
  rm -rf "$PHOTOS/immich"
fi

docker compose --compatibility up -d --no-deps immich-server icloud-photos-sync
df -h "$MNT" "$SHARED" /
