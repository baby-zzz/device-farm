#!/bin/bash
# Installs, controls or removes the root VM service on a rooted phone over adb. Run it on your computer.
#
#   host/install-phone.sh install [config]   copies the phone/ scripts and the config (default: keep the phone's config, or
#                                            phone/config.example on a first install), installs the Magisk boot hook and
#                                            (re)starts the VM
#   host/install-phone.sh status|start|stop  the VM's state and last log lines / start / stop it (until the next boot)
#   host/install-phone.sh uninstall          stops it, removes its network setup, the service and the boot hook (the VM's disk,
#                                            the config and the logs stay; re-enable the Terminal app with
#                                            adb shell pm enable com.android.virtualization.terminal)
#
# Needs adb and root for the shell user (Magisk, Superuser: allow Shell). Pick the phone with ANDROID_SERIAL.
set -euo pipefail
HERE=$(cd "$(dirname "$0")/.." && pwd)
DIR=/data/adb/redroid-vm
HOOK=/data/adb/service.d/redroid-vm.sh
TMP=/data/local/tmp/redroid-vm-install

as_root() { adb shell "su -c '$1'"; }   # $1: a command line without single quotes
check_root() {
  [ "$(adb shell "su -c 'id -u'" 2>/dev/null | tr -d '\r')" = 0 ] ||
    { echo "no root over adb: run 'adb shell su' once and allow Shell in Magisk's prompt" >&2; exit 1; }
}

case "${1:-}" in
  install)
    check_root
    adb shell rm -rf "$TMP"
    adb shell mkdir -p "$TMP"
    adb push "$HERE/phone/vm.sh" "$HERE/phone/ctl.sh" "$HERE/phone/magisk-service.sh" "$HERE/phone/config.example" "$TMP/" >/dev/null
    if [ -n "${2:-}" ]; then adb push "$2" "$TMP/config.new" >/dev/null; fi
    as_root "sh $TMP/ctl.sh stop" >/dev/null 2>&1 || true   # an older install's VM, if any
    as_root "mkdir -p $DIR /data/adb/service.d"
    as_root "cp $TMP/vm.sh $TMP/ctl.sh $TMP/config.example $DIR/"
    as_root "chmod 0755 $DIR/vm.sh $DIR/ctl.sh"
    if [ -n "${2:-}" ]; then as_root "cp $TMP/config.new $DIR/config"
    elif [ "$(as_root "test -f $DIR/config && echo yes" | tr -d '\r')" != yes ]; then as_root "cp $TMP/config.example $DIR/config"; fi
    as_root "chmod 0600 $DIR/config"
    as_root "cp $TMP/magisk-service.sh $HOOK"
    as_root "chmod 0755 $HOOK"
    adb shell rm -rf "$TMP"
    as_root "sh $DIR/ctl.sh stop" >/dev/null 2>&1 || true
    as_root "sh $DIR/ctl.sh start"
    ;;
  status|start|stop) check_root; as_root "sh $DIR/ctl.sh $1" ;;
  uninstall)
    check_root
    as_root "sh $DIR/ctl.sh stop" || true
    as_root "sh $DIR/ctl.sh unnet" || true
    as_root "rm -f $HOOK $DIR/vm.sh $DIR/ctl.sh"
    echo "removed the service and the boot hook; $DIR keeps the config and the logs"
    ;;
  *) sed -n "2,12p" "$0"; exit 2 ;;
esac
