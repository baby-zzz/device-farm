# shellcheck shell=bash
# Sourced by the project's own test script: one UI test phase at a time per Mac. The UI phase clones the Simulator many times (2-3 GB of RAM each)
# and a Mac is often shared (CI builds, a developer's local runs), so overlapping phases would
# overload it; the worker count is sized from the free RAM at the moment the phase starts, which is only true when nobody
# else is starting at the same time. The lock is a directory (mkdir is atomic) in a folder every user of the Mac may write.
#   DF_IOS_UI_LOCK_DIR the lock (default /Users/Shared/device-farm-locks/ios-ui.lock; IOS_UI_LOCK_DIR still works, df-lib.sh)
#   IOS_UI_LOCK_WAIT   seconds to wait for it (default 1800). After that the phase runs
#                      anyway with a warning: a stuck lock must not fail a build
# A lock whose owner process is gone, or older than 120 minutes, is taken over. Different users share it: the folder and the
# lock are world-writable so any of them can remove a dead one.
# shellcheck source=df-lib.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/df-lib.sh"
df_config
IOS_UI_LOCK_DIR=$DF_IOS_UI_LOCK_DIR
ui_lock_held=0

ui_lock_stale() { # true when the lock's owner is gone or it is too old
  local pid
  pid=$(awk '{print $2}' "$IOS_UI_LOCK_DIR/owner" 2>/dev/null)
  if [ -n "$pid" ] && ! ps -p "$pid" >/dev/null 2>&1; then return 0; fi
  [ -n "$(find "$IOS_UI_LOCK_DIR" -maxdepth 0 -mmin +120 2>/dev/null)" ]
}

ui_lock_acquire() {
  local waited=0 limit=${IOS_UI_LOCK_WAIT:-1800}
  mkdir -p "$(dirname "$IOS_UI_LOCK_DIR")" 2>/dev/null && chmod 777 "$(dirname "$IOS_UI_LOCK_DIR")" 2>/dev/null
  while :; do
    if mkdir "$IOS_UI_LOCK_DIR" 2>/dev/null; then
      chmod 777 "$IOS_UI_LOCK_DIR" 2>/dev/null
      echo "$(id -un) $$ $(date +%FT%T)" >"$IOS_UI_LOCK_DIR/owner"
      chmod 666 "$IOS_UI_LOCK_DIR/owner" 2>/dev/null
      ui_lock_held=1
      [ "$waited" -gt 0 ] && echo "iOS UI tests: got the lock after $waited s" >&2
      return 0
    fi
    if ui_lock_stale; then
      echo "iOS UI tests: taking over a stale lock ($(cat "$IOS_UI_LOCK_DIR/owner" 2>/dev/null))" >&2
      rm -rf "$IOS_UI_LOCK_DIR"
      continue
    fi
    if [ "$waited" -ge "$limit" ]; then
      echo "iOS UI tests: still locked by $(cat "$IOS_UI_LOCK_DIR/owner" 2>/dev/null) after $limit s: running anyway (the worker count follows the free RAM)" >&2
      return 0
    fi
    [ $((waited % 60)) -eq 0 ] && echo "iOS UI tests: waiting for another UI run on this Mac ($(cat "$IOS_UI_LOCK_DIR/owner" 2>/dev/null))" >&2
    sleep "${IOS_UI_LOCK_POLL:-5}"
    waited=$((waited + ${IOS_UI_LOCK_POLL:-5}))
  done
}

ui_lock_release() {
  if [ "$ui_lock_held" = 1 ]; then rm -rf "$IOS_UI_LOCK_DIR"; ui_lock_held=0; fi
}
