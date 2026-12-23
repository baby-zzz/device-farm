#!/usr/bin/env bash
# Tests ios-pool/scripts/pool-durations.py: the split follows recorded durations, falls back to test counts, and learns from logs.
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
failures=0
ok() { echo "  ok   $1"; }
bad() { echo "  FAIL $1" >&2; failures=$((failures + 1)); }
export DF_IOS_UI_TARGET=FooUITests
py="python3 $here/pool-durations.py"

mkdir -p "$tmp/tests"
printf 'func testA() {}\nfunc testB() {}\n' >"$tmp/tests/SmallUITests.swift"
printf 'func testA() {}\n' >"$tmp/tests/OneUITests.swift"
echo '{"BigUITests": 300, "MidUITests": 100, "LowUITests": 90}' >"$tmp/seed.json"

# longest class alone, the others together (LPT), by recorded duration
out=$($py plan 2 "$tmp/seed.json" "$tmp/none.json" "$tmp/tests" LowUITests BigUITests MidUITests)
[ "$(awk '$2=="BigUITests"{print $1}' <<<"$out")" != "$(awk '$2=="MidUITests"{print $1}' <<<"$out")" ] \
  && [ "$(awk '$2=="MidUITests"{print $1}' <<<"$out")" = "$(awk '$2=="LowUITests"{print $1}' <<<"$out")" ] && ok "the longest class gets a share to itself" || { bad "split"; echo "$out" >&2; }

# a class without a record is split into its tests, each estimated at 15 s
out=$($py plan 1 "$tmp/seed.json" "$tmp/none.json" "$tmp/tests" SmallUITests OneUITests)
[ "$(wc -l <<<"$out" | tr -d ' ')" = 3 ] && [ "$(awk '$2=="SmallUITests/testA"{print $3}' <<<"$out")" = 15 ] && [ "$(awk '$2=="OneUITests/testA"{print $3}' <<<"$out")" = 15 ] && ok "falls back to the tests of each class, 15 s each" || { bad "fallback"; echo "$out" >&2; }

# a long class is spread over the Simulators, test by test (what a class-level split cannot do)
printf 'func testA() {}\nfunc testB() {}\nfunc testC() {}\nfunc testD() {}\n' >"$tmp/tests/LongUITests.swift"
echo '{"LongUITests": 400}' >"$tmp/long.json"
out=$($py plan 4 "$tmp/long.json" "$tmp/none.json" "$tmp/tests" LongUITests)
[ "$(awk '{print $1}' <<<"$out" | sort -u | wc -l | tr -d ' ')" = 4 ] && ok "splits one long class over every Simulator" || { bad "long class"; echo "$out" >&2; }

# a skipped test is left out of the plan
out=$(IOS_POOL_SKIP="LongUITests/testB" $py plan 4 "$tmp/long.json" "$tmp/none.json" "$tmp/tests" LongUITests)
[ "$(wc -l <<<"$out" | tr -d ' ')" = 3 ] && ! grep -q testB <<<"$out" && ok "leaves a skipped test out" || bad "skip"

# what was learned wins over the seed, and learning averages old and new
echo '{"BigUITests": 10}' >"$tmp/learned.json"
out=$($py plan 1 "$tmp/seed.json" "$tmp/learned.json" "$tmp/tests" BigUITests)
[ "$(awk '{print $3}' <<<"$out")" = 10 ] && ok "a learned duration wins over the seed" || bad "learned"
printf "Test Case '-[FooUITests.BigUITests testX]' passed (20.0 seconds).\nTest Case '-[FooUITests.BigUITests testY]' failed (10.0 seconds).\nTest Case '-[FooUITests.NewUITests testZ]' passed (7.5 seconds).\n" >"$tmp/log"
$py learn "$tmp/learned.json" "$tmp/log"
python3 -c "
import json,sys
d=json.load(open('$tmp/learned.json'))
sys.exit(0 if d.get('BigUITests')==20.0 and d.get('NewUITests')==7.5 else 1)" && ok "learns from logs (average of old and new)" || bad "learn"


[ "$failures" -eq 0 ] && echo "pool-durations: all tests passed" || { echo "$failures failure(s)" >&2; exit 1; }
