#!/bin/bash
# Optional watchdog for the pool worker in the phone's VM (pixel-avf/README.md "Optional: a watchdog for the pool worker").
# Run it every 60 seconds on the machine that reaches the phone over adb, for example on the pool's coordinator, as the
# pool's service account and through the pool's own adb server. One check per run:
#   - keep adb connected to the phone's fixed TCP address (DF_AVF_ADDR), so the phone's own Android stays a pool slot
#   - when the worker (DF_AVF_HEALTH) has not answered for 3 checks in a row, restart the VM service on the phone
#     (root over adb: ctl.sh stop, then ctl.sh start)
# It never reboots the phone and never touches an app.
#
# Settings, all environment variables:
#   DF_AVF_ADDR          required   the phone's adbd address, host:port (for example 192.0.2.20:5555)
#   DF_AVF_HEALTH        required   the worker's health URL (for example https://192.0.2.20:18444/v1/health); it must answer "ok": true
#   DF_AVF_ADB           required   the adb binary to use (the pool's own)
#   DF_AVF_STATE         required   a file the script keeps its count of missed checks in (the service account must be able to write it)
#   DF_AVF_ADB_PORT      optional   the adb server's port (default 5137, the pool's)
#   DF_AVF_DIR           optional   the service's directory on the phone (default /data/adb/redroid-vm)
#   DF_AVF_CALL_LIMIT    optional   seconds an adb call may take (default 20; macOS has no timeout(1))
set -u
ADB=${DF_AVF_ADB:?the adb binary (DF_AVF_ADB)}
ADDR=${DF_AVF_ADDR:?the phone adbd host:port (DF_AVF_ADDR)}
HEALTH=${DF_AVF_HEALTH:?the worker health URL (DF_AVF_HEALTH)}
STATE=${DF_AVF_STATE:?a state file (DF_AVF_STATE)}
PORT=${DF_AVF_ADB_PORT:-5137}
DIR=${DF_AVF_DIR:-/data/adb/redroid-vm}
LIMIT=${DF_AVF_CALL_LIMIT:-20}

b() { perl -e 'alarm shift; exec @ARGV or exit 127' "$LIMIT" "$ADB" -P "$PORT" "$@"; }
log() { echo "$(date '+%F %T') avf-watchdog: $*"; }

if ! b devices | grep -q "^${ADDR}[[:space:]]*device"; then
  b disconnect "$ADDR" >/dev/null 2>&1   # an "offline" entry blocks a new connection
  b connect "$ADDR" >/dev/null 2>&1
  b devices | grep -q "^${ADDR}[[:space:]]*device" || log "phone $ADDR not available over adb"
fi

if curl -sk --max-time 8 "$HEALTH" 2>/dev/null | grep -q '"ok": true'; then
  rm -f "$STATE"
  exit 0
fi
n=$(( $(cat "$STATE" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$STATE"
[ "$n" -ge 3 ] || exit 0
rm -f "$STATE"
log "worker not answering at $HEALTH for $n checks: restarting the VM service on the phone"
b -s "$ADDR" shell "su -c 'sh $DIR/ctl.sh stop; sleep 2; sh $DIR/ctl.sh start'" >/dev/null 2>&1 \
  || log "could not reach the phone over adb to restart the VM service"
exit 0
