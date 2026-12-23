#!/usr/bin/env bash
# Tests ios-pool/scripts/pool-dispatch.sh with a stub pool-test.sh: hosts, the split (a faster host takes more), exit codes, timeout.
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
failures=0
ok() { echo "  ok   $1"; }
bad() { echo "  FAIL $1" >&2; failures=$((failures + 1)); }

# a copy of the scripts next to a fake test directory, the real pool-test.sh replaced by a stub that records its plan
mkdir -p "$tmp/ios-pool/scripts" "$tmp/ios-pool/private" "$tmp/ios/FooUITests" "$tmp/ios/build"
export DF_IOS_PROJECT_DIR="$tmp/ios" DF_IOS_UI_TARGET=FooUITests DF_IOS_UNIT_TARGET=FooTests
cp "$here/pool-dispatch.sh" "$here/pool-durations.py" "$here/pool-schedule.py" "$here/log-follow.py" "$here/df-lib.sh" "$tmp/ios-pool/scripts/"
echo '{}' >"$tmp/ios-pool/private/ui-class-durations.json"
for c in AUITests BUITests CUITests; do for t in 1 2 3 4 5 6 7 8; do echo "    func test$t() {}"; done >"$tmp/ios/FooUITests/$c.swift"; done
cat >"$tmp/ios-pool/scripts/pool-test.sh" <<'STUB'
#!/bin/bash
# stub: record the plan this leg was given, a passed line per test, and (tail mode) take batches like pool-test.sh until "done"
# STUB_DEAD=1: the first local leg dies at once (its tests never run here; the run manager hands them to the other leg)
if [ -n "${STUB_DEAD:-}" ] && [[ "${IOS_POOL_TAIL_DIR:-}" == */tail-0 ]]; then : >"$IOS_POOL_TAIL_DIR/ended"; exit 1; fi
cp "$IOS_POOL_PLAN_FILE" "$STUB_OUT/plan-$IOS_POOL_STAMP-$$.txt"
# a line per planned test as pool-test.sh prints them: ✘ for STUB_FAILED_TESTS, nothing at all with STUB_NOTESTS (tail batches too)
[ -z "${STUB_NOTESTS:-}" ] && awk -v failed=",${STUB_FAILED_TESTS:-}," '{print "pool " $1 + 1 ": " (index(failed, "," $2 ",") ? "✘ " : "✔ ") $2 " 3.0 s"}' "$IOS_POOL_PLAN_FILE"
if [ -n "${IOS_POOL_TAIL_DIR:-}" ]; then
  for ((k = 0; k < IOS_POOL_SIZE; k++)); do echo 0 >"$IOS_POOL_TAIL_DIR/idle-$k"; done
  declare -a done_batches; for ((k = 0; k < IOS_POOL_SIZE; k++)); do done_batches[k]=0; done
  for _ in $(seq 1 600); do
    for ((k = 0; k < IOS_POOL_SIZE; k++)); do
      next="$IOS_POOL_TAIL_DIR/batch-$k-$((done_batches[k] + 1)).txt"
      if [ -f "$next" ]; then
        [ -z "${STUB_NOTESTS:-}" ] && while read -r t; do echo "$t" >>"$STUB_OUT/tail-ran-$$.txt"; echo "pool $((k + 1)): $([[ ",${STUB_FAILED_TESTS:-}," == *",$t,"* ]] && echo ✘ || echo ✔) $t 2.0 s"; done <"$next"
        done_batches[k]=$((done_batches[k] + 1)); echo "${done_batches[k]}" >"$IOS_POOL_TAIL_DIR/idle-$k"
      fi
    done
    [ -f "$IOS_POOL_TAIL_DIR/done" ] && break
    sleep 0.05
  done
  : >"$IOS_POOL_TAIL_DIR/ended"
fi
[ -z "${STUB_NOTESTS:-}" ] && echo "pool 1: $([ "${STUB_EXIT:-0}" -eq 0 ] && echo passed || echo FAILED): Executed $(wc -l <"$IOS_POOL_PLAN_FILE" | tr -d ' ') tests, with ${STUB_FAILURES:-0} failures (0 unexpected) in ${STUB_SECONDS:-1.0} (1.0) seconds"
[ -n "${STUB_SLEEP:-}" ] && sleep "$STUB_SLEEP"
exit "${STUB_EXIT:-0}"
STUB
chmod +x "$tmp/ios-pool/scripts/"*.sh
export STUB_OUT="$tmp"
export IOS_POOL_EXPLORE_EVERY=0 IOS_POOL_TAIL_SHARE=0  # the fixed splits below; the counts and the tail have their own tests at the end
export IOS_POOL_MODEL="$tmp/model-none.json"
run() { rm -f "$IOS_POOL_MODEL"; IOS_POOL_HOSTS="$1" bash "$tmp/ios-pool/scripts/pool-dispatch.sh" 2>&1; }  # each test from an empty model
count() { cat "$tmp"/plan-*.txt 2>/dev/null | wc -l | tr -d ' '; }
fresh() { rm -f "$tmp"/plan-*.txt "$tmp"/tail-ran-*.txt "$IOS_POOL_MODEL"; }

out=$(run "local:2")
[ "$(count)" = 24 ] && grep -qE "local: 2 Simulators [^,]*, 24 tests" <<<"$out" && ok "one host gets every test (24)" || { bad "single host"; echo "$out" >&2; }

# two hosts, equal speed: an even split; the second at speed 3 takes about three times as much
rm -f "$tmp"/plan-*.txt; out=$(run "local:2 local:2")
a=$(grep -oE "local: 2 Simulators [^,]*, [0-9]+ tests" <<<"$out" | sed -n 1p | grep -oE "[0-9]+ tests" | grep -oE "[0-9]+")
b=$(grep -oE "local: 2 Simulators [^,]*, [0-9]+ tests" <<<"$out" | sed -n 2p | grep -oE "[0-9]+ tests" | grep -oE "[0-9]+")
[ "$a" = 12 ] && [ "$b" = 12 ] && ok "equal speeds split evenly (12 + 12)" || bad "even split $a/$b"
rm -f "$tmp"/plan-*.txt; out=$(run "local:2:1 local:2:3")
a=$(grep -oE "local: 2 Simulators [^,]*, [0-9]+ tests" <<<"$out" | sed -n 1p | grep -oE "[0-9]+ tests" | grep -oE "[0-9]+")
b=$(grep -oE "local: 2 Simulators [^,]*, [0-9]+ tests" <<<"$out" | sed -n 2p | grep -oE "[0-9]+ tests" | grep -oE "[0-9]+")
[ "$a" = 6 ] && [ "$b" = 18 ] && ok "a host three times as fast gets three times the tests (6 + 18)" || { bad "speed split $a/$b"; echo "$out" >&2; }

# every test exactly once across the legs
rm -f "$tmp"/plan-*.txt; run "local:3 local:2" >/dev/null
all=$(cat "$tmp"/plan-*.txt | awk '{print $2}' | sort)
[ "$(wc -l <<<"$all" | tr -d ' ')" = 24 ] && [ "$(sort -u <<<"$all" | wc -l | tr -d ' ')" = 24 ] && ok "every test runs exactly once" || bad "coverage of tests"

# a failing leg fails the dispatch; a timeout stops the legs with 75
STUB_EXIT=1 STUB_FAILURES=1 STUB_FAILED_TESTS=AUITests/test1 run "local:2" >/dev/null; [ $? -eq 1 ] && ok "a leg whose tests failed fails the dispatch (1)" || bad "exit code of a failing leg"
out=$(STUB_EXIT=1 STUB_NOTESTS=1 run "local:2"); [ $? -eq 75 ] && grep -q "NOT RUN (infrastructure)" <<<"$out" && grep -q "0 tests passed, 0 failed, 24 not run" <<<"$out" && ok "a leg that ran no test at all is 'not tested' (75), not a failure" || { bad "infrastructure failure"; echo "$out" >&2; }
STUB_SLEEP=30 DF_IOS_POOL_TIMEOUT=2 run "local:2" >/dev/null; [ $? -eq 75 ] && ok "a timeout stops the legs and exits 75" || bad "timeout"
# a failure is never reduced to a count: the failed tests are named in the verdict and the legs' complete logs are kept, always
rm -rf "$tmp"/ios/build/pool-dispatch-*
out=$(STUB_EXIT=1 STUB_FAILURES=2 STUB_FAILED_TESTS=AUITests/test3,BUITests/test5 run "local:2")
grep -q "✘ AUITests/test3" <<<"$out" && grep -q "✘ BUITests/test5" <<<"$out" && ok "the verdict names every failed test" || { bad "failed tests not named"; echo "$out" >&2; }
kept=$(ls -d "$tmp"/ios/build/pool-dispatch-* 2>/dev/null | head -1)
[ -n "$kept" ] && grep -q "✘ AUITests/test3" "$kept"/leg-0.log && grep -q "full output of every leg: .*pool-dispatch-" <<<"$out" && ok "the legs' complete logs are kept and their place is printed" || bad "leg logs not kept"
rm -rf "$tmp"/ios/build/pool-dispatch-*; run "local:2" >/dev/null
[ -z "$(ls -d "$tmp"/ios/build/pool-dispatch-* 2>/dev/null)" ] && ok "a passing dispatch leaves no leg logs behind" || bad "logs of a passing dispatch kept"
rm -rf "$tmp"/ios/build/pool-dispatch-*; STUB_SLEEP=30 DF_IOS_POOL_TIMEOUT=2 run "local:2" >/dev/null
[ -n "$(ls -d "$tmp"/ios/build/pool-dispatch-* 2>/dev/null)" ] && ok "a timeout keeps the legs' logs too" || bad "timeout logs not kept"
# availability: a host that does not answer is left out and its tests go to the others; one that answers keeps its share
cat >"$tmp/ios-pool/scripts/pool-remote-run.sh" <<'STUB'
#!/bin/bash
# stub of the https leg: record its plan like pool-test.sh's stub
cp "$4" "$STUB_OUT/plan-remote-$$.txt"
echo "pool 1: passed: Executed $(wc -l <"$4" | tr -d ' ') tests, with 0 failures (0 unexpected) in 1.0 (1.0) seconds"
exit 0
STUB
chmod +x "$tmp/ios-pool/scripts/pool-remote-run.sh"
openssl req -x509 -newkey rsa:2048 -nodes -keyout "$tmp/health.key" -out "$tmp/health.crt" -days 1 -subj "/CN=127.0.0.1" >/dev/null 2>&1
HEALTH_CERT="$tmp/health.crt" HEALTH_KEY="$tmp/health.key" python3 - >"$tmp/health.port" <<'PY' &
import http.server, os, ssl, sys
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = b'{"ok": true, "busy": false, "queued": 0, "mode": "worker"}'
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def log_message(self, *a): pass
srv = http.server.HTTPServer(("127.0.0.1", 0), H)
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain(os.environ["HEALTH_CERT"], os.environ["HEALTH_KEY"])
srv.socket = context.wrap_socket(srv.socket, server_side=True)
print(srv.server_address[1], flush=True)
srv.serve_forever()
PY
health_pid=$!
for _ in $(seq 1 50); do [ -s "$tmp/health.port" ] && break; sleep 0.1; done
up=$(cat "$tmp/health.port")
export DF_IOS_POOL_CACERT=
rm -f "$tmp"/plan-*.txt; out=$(IOS_POOL_PROBE_SECONDS=2 run "local:2 https://127.0.0.1:9|4")
grep -q "does not answer: its 4 Simulators are left out" <<<"$out" && [ "$(count)" = 24 ] && grep -qE "local: 2 Simulators [^,]*, 24 tests" <<<"$out" \
  && ok "a host that does not answer is left out and the others take all 24 tests" || { bad "dead https host not left out"; echo "$out" >&2; }
rm -f "$tmp"/plan-*.txt; out=$(IOS_POOL_HOSTS="local:2 https://127.0.0.1:$up|4" IOS_POOL_PROBE_SECONDS=2 bash "$tmp/ios-pool/scripts/pool-dispatch.sh" 2>&1)
[ "$(count)" = 24 ] && [ "$(ls "$tmp"/plan-remote-*.txt 2>/dev/null | wc -l | tr -d ' ')" = 1 ] && ! grep -q "does not answer" <<<"$out" \
  && ok "a host that answers keeps its share (both legs got tests, 24 in all)" || { bad "live https host lost its share"; echo "$out" >&2; }
IOS_POOL_HOSTS="https://127.0.0.1:9|4" IOS_POOL_PROBE_SECONDS=2 bash "$tmp/ios-pool/scripts/pool-dispatch.sh" >"$tmp/none.out" 2>&1; code=$?
[ "$code" -eq 75 ] && grep -q "no host answers" "$tmp/none.out" && ok "no host answering is 'not tested' (75)" || { bad "no host answers: exit $code"; cat "$tmp/none.out" >&2; }
# a paused host (IOS_POOL_PAUSED) is left out unprobed, though it answers; the others take all its tests
rm -f "$tmp"/plan-*.txt; out=$(IOS_POOL_PAUSED="https://127.0.0.1:$up" run "local:2 https://127.0.0.1:$up|4")
grep -q "https://127.0.0.1:$up is paused: its 4 Simulators are left out" <<<"$out" && [ "$(count)" = 24 ] && [ "$(ls "$tmp"/plan-remote-*.txt 2>/dev/null | wc -l | tr -d ' ')" = 0 ] \
  && ok "a paused host gets no tests and the others take all 24" || { bad "paused host not left out"; echo "$out" >&2; }
# the local Mac can be paused too; with every host paused nothing runs (75, 'not tested')
rm -f "$tmp"/plan-*.txt; out=$(IOS_POOL_PAUSED="local" run "local:2 https://127.0.0.1:$up|4")
grep -q "local is paused" <<<"$out" && [ "$(count)" = 24 ] && [ "$(ls "$tmp"/plan-remote-*.txt 2>/dev/null | wc -l | tr -d ' ')" = 1 ] \
  && ok "a paused local Mac leaves the tests to the workers" || { bad "paused local not left out"; echo "$out" >&2; }
IOS_POOL_PAUSED="local https://127.0.0.1:$up" IOS_POOL_HOSTS="local:2 https://127.0.0.1:$up|4" bash "$tmp/ios-pool/scripts/pool-dispatch.sh" >"$tmp/none.out" 2>&1; code=$?
[ "$code" -eq 75 ] && grep -q "no host answers or takes tests" "$tmp/none.out" && ok "every host paused is 'not tested' (75)" || { bad "all paused: exit $code"; cat "$tmp/none.out" >&2; }
kill "$health_pid" 2>/dev/null
unset DF_IOS_POOL_CACERT
IOS_POOL_HOSTS="local:0" bash "$tmp/ios-pool/scripts/pool-dispatch.sh" >/dev/null 2>&1; [ $? -eq 2 ] && ok "refuses a host with no Simulators" || bad "bad spec"

# the tail: the shortest fifth is handed out as the Simulators free up, every test still runs exactly once, nothing is left waiting
fresh; out=$(IOS_POOL_TAIL_SHARE=0.2 run "local:2 local:3"); code=$?
planned=$(cat "$tmp"/plan-*.txt | awk '{print $2}'); tailed=$(cat "$tmp"/tail-ran-*.txt 2>/dev/null)
all=$(printf '%s\n%s\n' "$planned" "$tailed" | grep -v '^$' | sort)
[ "$code" -eq 0 ] && [ -n "$tailed" ] && [ "$(wc -l <<<"$all" | tr -d ' ')" = 24 ] && [ "$(sort -u <<<"$all" | wc -l | tr -d ' ')" = 24 ] \
  && grep -q "tail: [0-9]* tests handed out" <<<"$out" && grep -q "^tail: [0-9]* tests to local Simulator" <<<"$out" \
  && ok "the tail is handed out as Simulators free up and every test runs exactly once ($(wc -l <<<"$tailed" | tr -d ' ') in the tail)" || { bad "tail"; echo "$out" >&2; }
# a leg that dies: its planned tests go back into the queue and run on the other leg; the verdict is the tests', so the run passes
fresh; out=$(STUB_DEAD=1 run "local:2 local:2"); code=$?
ran=$( { cat "$tmp"/plan-*.txt | awk '{print $2}'; cat "$tmp"/tail-ran-*.txt 2>/dev/null; } | sort -u | wc -l | tr -d ' ')
[ "$code" -eq 0 ] && [ "$ran" = 24 ] && grep -q "its leg ended: [0-9]* unfinished tests back in the queue" <<<"$out" && grep -q "24 tests passed, 0 failed, 0 not run" <<<"$out" \
  && ok "a dead leg's tests run on the other leg and the run passes" || { bad "dead leg: exit $code, $ran tests"; echo "$out" >&2; }
# the unit tests (IOS_POOL_UNIT=1): one more item, planned up front (never in the tail) beside every UI test, and the run passes
fresh; out=$(IOS_POOL_UNIT=1 IOS_POOL_TAIL_SHARE=0.2 run "local:2 local:3"); code=$?
all=$( { cat "$tmp"/plan-*.txt | awk '{print $2}'; cat "$tmp"/tail-ran-*.txt 2>/dev/null; } | grep -v '^$' | sort)
[ "$code" -eq 0 ] && [ "$(grep -c '^FooTests/all$' <<<"$all")" = 1 ] && [ "$(wc -l <<<"$all" | tr -d ' ')" = 25 ] \
  && cat "$tmp"/plan-*.txt | grep -q ' FooTests/all ' && grep -q "25 tests passed, 0 failed, 0 not run" <<<"$out" \
  && ok "the unit tests are one planned item beside the 24 UI tests, and the run passes" || { bad "unit tests: exit $code"; echo "$out" >&2; }
# every passed test teaches the model, per host and Simulator count
model="$tmp/model.json"; rm -f "$model"
IOS_POOL_MODEL="$model" run "local:2" >/dev/null
python3 -c "
import json,sys
s=json.load(open('$model'))
sys.exit(0 if len(s['observations'])==24 and {o[2] for o in s['observations']}=={2} and s['runs']==1 else 1)" && ok "a run's passed tests are recorded in the model (24, at 2 Simulators)" || bad "model not learned"
# exploration: with IOS_POOL_EXPLORE_EVERY=1 the only host runs one Simulator off its configured count
out=$(IOS_POOL_MODEL="$tmp/model-x.json" IOS_POOL_EXPLORE_EVERY=1 run "local:3")
grep -qE "local: [24] Simulators \(configured 3; learned from the runs\)" <<<"$out" && ok "a run explores one Simulator more or fewer" || { bad "exploration"; echo "$out" >&2; }
# a share of one test reports "Executed 1 test," (singular): counted, not taken for a leg that ran nothing
cat >"$tmp/ios/FooUITests/AUITests.swift" <<<"    func test1() {}"; rm -f "$tmp"/ios/FooUITests/{B,C}UITests.swift
sed -i.bak 's/tests, with/test, with/' "$tmp/ios-pool/scripts/pool-test.sh"
out=$(STUB_EXIT=1 STUB_FAILURES=1 STUB_FAILED_TESTS=AUITests/test1 run "local:1"); code=$?
[ "$code" -eq 1 ] && grep -q "1 tests, 1 failed" <<<"$out" && ok "a one-test share that failed is a failure, not 'not tested'" || { bad "singular test count: exit $code"; echo "$out" >&2; }

[ "$failures" -eq 0 ] && echo "pool-dispatch: all tests passed" || { echo "$failures failure(s)" >&2; exit 1; }
