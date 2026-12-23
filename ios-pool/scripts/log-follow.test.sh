#!/usr/bin/env bash
# Tests ios-pool/scripts/log-follow.py: complete lines only, prefixes, the --tests, --suite and --grep modes, and the final drain.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
export DF_IOS_FOLLOW_POLL=0.1
fail() { echo "FAIL: $*" >&2; exit 1; }

# plain: lines appear while the file grows, a partial line waits for its newline, the rest is drained once done exists
: >"$tmp/a.log"
python3 "$here/log-follow.py" "$tmp/a.log" "[x] " "$tmp/a.done" >"$tmp/a.out" &
pid=$!
printf 'one\ntw' >>"$tmp/a.log"; sleep 0.6
[ "$(cat "$tmp/a.out")" = "[x] one" ] || fail "a partial line was printed: '$(cat "$tmp/a.out")'"
printf 'o\nthree' >>"$tmp/a.log"; sleep 0.4; : >"$tmp/a.done"; wait $pid
[ "$(cat "$tmp/a.out")" = "$(printf '[x] one\n[x] two\n[x] three')" ] || fail "plain output wrong: '$(cat "$tmp/a.out")'"

# --tests: one line per finished test
cat >"$tmp/t.log" <<'LOG'
Test Case '-[ExampleUITests.LaunchUITests testLaunches]' started.
Test Case '-[ExampleUITests.LaunchUITests testLaunches]' passed (12.34 seconds).
    t =     0.05s Launch app
Test Case '-[ExampleUITests.SettingsUITests testOpens]' failed (104.1 seconds).
LOG
: >"$tmp/t.done"
out=$(python3 "$here/log-follow.py" "$tmp/t.log" "pool 3: " "$tmp/t.done" --tests)
[ "$out" = "$(printf 'pool 3: ✔ LaunchUITests/testLaunches 12.3 s\npool 3: ✘ SettingsUITests/testOpens 104.1 s')" ] || fail "--tests output wrong: '$out'"

# --suite: one line for the whole run (the unit tests), passed or failed, timed; Swift Testing's own lines are not reported
for end in '** TEST SUCCEEDED **' '** TEST EXECUTE SUCCEEDED **'; do  # test-without-building says EXECUTE
  printf '✔ Test ok() passed after 0.1 seconds.\n%s\n' "$end" >"$tmp/s.log"; : >"$tmp/s.done"
  out=$(python3 "$here/log-follow.py" "$tmp/s.log" "pool 2: " "$tmp/s.done" --suite ExampleTests/all)
  [[ "$out" =~ ^"pool 2: ✔ ExampleTests/all "[0-9]+\.[0-9]" s"$ ]] || fail "--suite passed output wrong for '$end': '$out'"
done
for end in '** TEST FAILED **' '** TEST EXECUTE FAILED **'; do
  printf '✘ Test bad() recorded an issue\n%s\n' "$end" >"$tmp/s.log"
  out=$(python3 "$here/log-follow.py" "$tmp/s.log" "" "$tmp/s.done" --suite ExampleTests/all)
  [[ "$out" =~ ^"✘ ExampleTests/all "[0-9.]+" s"$ ]] || fail "--suite failed output wrong for '$end': '$out'"
done

# --grep
printf 'noise\npool 1: passed\nnoise\n' >"$tmp/g.log"; : >"$tmp/g.done"
[ "$(python3 "$here/log-follow.py" "$tmp/g.log" "" "$tmp/g.done" --grep '^pool')" = "pool 1: passed" ] || fail "--grep output wrong"

# a log that never appears ends when done does
: >"$tmp/n.done"
python3 "$here/log-follow.py" "$tmp/missing.log" "" "$tmp/n.done" | grep -q . && fail "a missing log printed something"
echo "log-follow: all tests passed"
