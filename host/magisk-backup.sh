#!/bin/bash
# Gives Magisk the backup of the original boot image that every later Android update needs, when Magisk was installed the
# usual way (patched image flashed with fastboot) and so never made one. Run it on your computer:
#
#   host/magisk-backup.sh init_boot.img
#
# init_boot.img: the ORIGINAL image of the build the phone runs now (from the factory image you patched). The script checks
# that its SHA1 is the one Magisk recorded when it patched it, then stores it where Magisk's "Restore Images" looks for it:
# /data/magisk_backup_<SHA1>/boot.img.gz. Nothing is flashed; the phone keeps running.
#
# Why it is needed: Magisk only keeps a backup when it patches a stock image on the phone itself (Direct Install from a stock
# image, Install to Inactive Slot after an update). "Select and Patch a File" plus fastboot leaves none, and Direct Install on an
# already patched image does not make one either.
set -euo pipefail
IMG=${1:?usage: $0 <original init_boot.img of the running build>}
[ -f "$IMG" ] || { echo "no such file: $IMG" >&2; exit 1; }
sha1() { if command -v sha1sum >/dev/null; then sha1sum "$1" | cut -c1-40; else shasum -a 1 "$1" | cut -c1-40; fi; }

[ "$(adb shell "su -c 'id -u'" 2>/dev/null | tr -d '\r')" = 0 ] ||
  { echo "no root over adb: run 'adb shell su' once and allow Shell in Magisk's prompt" >&2; exit 1; }
want=$(adb shell "su -c 'cat \$(magisk --path)/.magisk/config'" | tr -d '\r' | sed -n 's/^SHA1=//p')
have=$(sha1 "$IMG")
[ -n "$want" ] || { echo "Magisk's config has no SHA1: was the image patched by Magisk?" >&2; exit 1; }
[ "$want" = "$have" ] || { echo "SHA1 $have of $IMG is not the image Magisk patched ($want): wrong build?" >&2; exit 1; }

tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
gzip -9 -c "$IMG" > "$tmp/boot.img.gz"
adb push "$tmp/boot.img.gz" /data/local/tmp/magisk-boot.img.gz >/dev/null
adb shell "su -c 'mkdir -p /data/magisk_backup_$want && mv /data/local/tmp/magisk-boot.img.gz /data/magisk_backup_$want/boot.img.gz && \
chmod 700 /data/magisk_backup_$want && chmod 600 /data/magisk_backup_$want/boot.img.gz && chown -R 0:0 /data/magisk_backup_$want'"
check=$(adb shell "su -c 'gzip -dc /data/magisk_backup_$want/boot.img.gz | sha1sum'" | tr -d '\r' | cut -c1-40)
[ "$check" = "$want" ] || { echo "the stored backup does not check out ($check)" >&2; exit 1; }
echo "Magisk backup stored: /data/magisk_backup_$want/boot.img.gz. Magisk's Restore Images can now undo the patch."
