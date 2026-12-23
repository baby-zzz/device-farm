#!/usr/bin/env bash
# Tests scripts/ui-lock.sh: one UI phase at a time per Mac, a dead owner's lock is taken over, a stuck lock times out.
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
failures=0
ok() { echo "  ok   $1"; }
bad() { echo "  FAIL $1" >&2; failures=$((failures + 1)); }

export IOS_UI_LOCK_DIR="$tmp/locks/ios-ui.lock" IOS_UI_LOCK_POLL=1
# shellcheck source=ui-lock.sh
source "$here/ui-lock.sh"

ui_lock_acquire 2>/dev/null
[ -d "$IOS_UI_LOCK_DIR" ] && [ "$(awk '{print $2}' "$IOS_UI_LOCK_DIR/owner")" = "$$" ] && ok "takes the lock and records its owner" || bad "acquire"
ui_lock_release
[ ! -d "$IOS_UI_LOCK_DIR" ] && ok "releases it" || bad "release"

# a second process waits for the first and gets the lock when it is released
ui_lock_acquire 2>/dev/null
( source "$here/ui-lock.sh"; IOS_UI_LOCK_WAIT=20 ui_lock_acquire 2>/dev/null; echo "got $SECONDS" >"$tmp/second"; ui_lock_release ) &
sleep 2
[ ! -e "$tmp/second" ] && ok "a second run waits while the lock is held" || bad "second run did not wait"
ui_lock_release
wait
[ -e "$tmp/second" ] && ok "and proceeds once it is released" || bad "second run never got the lock"

# the owner died: its lock is taken over
mkdir -p "$IOS_UI_LOCK_DIR" && echo "someone 999999 2026-01-01T00:00:00" >"$IOS_UI_LOCK_DIR/owner"
ui_lock_acquire 2>"$tmp/stale"
grep -q "stale lock" "$tmp/stale" && [ "$(awk '{print $2}' "$IOS_UI_LOCK_DIR/owner")" = "$$" ] && ok "takes over a lock whose owner is gone" || bad "stale lock"
ui_lock_release

# a live owner that never lets go: the wait ends and the run goes ahead with a warning (a stuck lock must not fail a build)
mkdir -p "$IOS_UI_LOCK_DIR" && echo "someone $$ 2026-01-01T00:00:00" >"$IOS_UI_LOCK_DIR/owner"
IOS_UI_LOCK_WAIT=2 ui_lock_acquire 2>"$tmp/stuck"
grep -q "running anyway" "$tmp/stuck" && ok "runs anyway after the wait, with a warning" || bad "wait timeout"
[ "$ui_lock_held" = 0 ] && ok "and does not claim a lock it does not hold" || bad "claimed a lock it does not hold"
ui_lock_release
[ -d "$IOS_UI_LOCK_DIR" ] && ok "so it leaves the other owner's lock alone" || bad "removed another run's lock"

[ "$failures" -eq 0 ] && echo "ui-lock: all tests passed" || { echo "$failures failure(s)" >&2; exit 1; }
