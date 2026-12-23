#!/bin/bash
# UI tests on warm Simulator pools of SEVERAL Macs at once (pool-schedule.py): each Mac's Simulator count learned from the runs, the
# bulk of the tests planned up front by a host-neutral model of their durations (longest first, one xcodebuild run per Simulator),
# the shortest fifth handed out as the Simulators free up (the tail: local and https legs), every host running its share with
# pool-test.sh in parallel; the results come back here and every test's time teaches the model. Run it from the machine that has
# the sources; nothing stays running between runs.
#   ios-pool/scripts/pool-dispatch.sh [Class ...]   the UI test classes (default: all of the UI test target, DF_IOS_UI_TARGET); the class of the unit test
#                                                   target (DF_IOS_UNIT_TARGET) is the unit tests, planned as one item (<unit target>/all: one xcodebuild run)
# Environment:
#   IOS_POOL_HOSTS       "<target>:<simulators>[:<speed>[:<runtime>]] ..." e.g. "local:6:1:iOS-27-2 builder@mac2.example:8:1.2:iOS-27-2";
#                        <target> is "local" (this Mac) or an ssh target with key authentication; <speed> is a relative factor
#                        (default 1) that a faster Mac gets so it is given proportionally more of the tests; <runtime> pins the
#                        Simulator runtime of that Mac (default IOS_POOL_RUNTIME, else iOS-27-2). Default "local:4".
#   IOS_POOL_REMOTE_DIR  where the sources go on a remote host, relative to its home (default df-ios-pool; its DerivedData stays)
#   IOS_POOL_UNIT        1: the unit tests too (the unit test target added to the classes, all UI classes when none are named), queued with the UI
#                        tests and placed on a pool Simulator like them (what the pool service's "unit": true does)
#   IOS_POOL_LOCAL_MIN_FREE_GB   memory guard for the local leg (default 3: this Mac is somebody's workstation); remote legs none
#   DF_IOS_UI_TARGET, DF_IOS_UNIT_TARGET   the test targets, as for pool-test.sh (which also takes DF_IOS_PROJECT, DF_IOS_SCHEME, DF_IOS_APP_ID,
#                        DF_IOS_PROBE_TEST, DF_IOS_SIM_PREFIX, DF_HOOKS_DIR, DF_HOOK_TIMEOUT; all DF_* are inherited by the legs); DF_IOS_PROJECT_DIR (default:
#                        the current directory) is the project directory; DF_IOS_DURATIONS_SEED the durations seed (pool-test.sh)
#   IOS_POOL_SKIP, IOS_POOL_RUNTIME, IOS_POOL_DEVICE_TYPE, IOS_COVERAGE   as for pool-test.sh, passed to every leg
#   IOS_POOL_MODEL       the learned model and Simulator counts (default build/pool-model.json); <simulators> and <speed> of a host
#                        count until runs measured it (pool-schedule.py: counts up to <simulators> + 2, IOS_POOL_EXPLORE_EVERY)
#   DF_IOS_POOL_TIMEOUT  seconds the whole dispatch may take (default 1500); past it every leg is stopped and the exit code is 75
#   IOS_POOL_COMMIT      the commit an https target runs (a full id that is on main; default HEAD); see the service's README
#   IOS_POOL_TREE        a directory with the tree of a commit that is not on main (a hook's upload): the https targets get it from here
#                        instead of fetching a commit (pool-remote-run.sh)
# A host that does not answer (https: its /v1/health, ssh: a key login; IOS_POOL_PROBE_SECONDS, default 5) is left out before the plan is made: the others take
# its tests in proportion to their Simulators and speed; with none left nothing was tested (75).
# Exit: 0 every leg passed, 1 a test failed, 75 not fully tested: a timeout, or a leg that ran no test at all (infrastructure: the
# caller reports it as skipped, CI is the backstop). Needs python3, rsync, ssh.
set -uo pipefail
scripts=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=df-lib.sh
source "$scripts/df-lib.sh"
df_config
cd "${DF_IOS_PROJECT_DIR:-$PWD}" || exit 1
df_require DF_IOS_UI_TARGET DF_IOS_UNIT_TARGET || exit 2
here=$(pwd)
# the scripts' place relative to the project directory: an ssh target gets the project directory by rsync and runs them from there
case "$scripts/" in "$here"/*) scripts_rel=${scripts#"$here"/} ;; *) scripts_rel= ;; esac
hosts_spec=${IOS_POOL_HOSTS:-local:4}
remote_dir=${IOS_POOL_REMOTE_DIR:-df-ios-pool}
runtime=${IOS_POOL_RUNTIME-iOS-27-2}
devtype=${IOS_POOL_DEVICE_TYPE-iPhone-18-Pro}
stamp=$(date +%Y%m%d-%H%M%S)-$$
work=$(mktemp -d)
ssh_opts=(-o BatchMode=yes -o ConnectTimeout=8 -o ServerAliveInterval=30)
mkdir -p build

# --- hosts -------------------------------------------------------------------------------------------------------------------
targets=(); sims=(); speeds=(); runtimes=(); total=0
for spec in $hosts_spec; do
  # an https target is "https://host[:port]|<simulators>[|<speed>[|<runtime>]]" (its URL has colons itself)
  case $spec in https://*) IFS='|' read -r target n speed rt <<<"$spec" ;; *) IFS=: read -r target n speed rt <<<"$spec" ;; esac
  [ -n "$target" ] && [ "${n:-0}" -ge 1 ] 2>/dev/null || { echo "dispatch: bad host spec '$spec' (<target>:<simulators>[:<speed>])" >&2; exit 2; }
  targets+=("$target"); sims+=("$n"); speeds+=("${speed:-1}"); runtimes+=("${rt:-$runtime}"); total=$((total + n))
done

# --- availability: only the hosts that answer take part --------------------------------------------------------------------------
# A host that is down (a Mac that is asleep, rebooting or off the network) must not cost the run its share: it is probed first and
# its tests go to the others, in proportion to their Simulators and speed. "local" is always there; an https target must answer its
# unauthenticated /v1/health (pinned to DF_IOS_POOL_CACERT when set) and an ssh target must accept a key login. A host that is up but
# busy still takes its share: its own queue serializes the runs.
available() { # <target>: 0 when the host can take a leg
  case $1 in
    local) return 0 ;;
    https://*)
      local curl_opts=(-fsS -m "${IOS_POOL_PROBE_SECONDS:-5}")
      if [ -n "${DF_IOS_POOL_CACERT:-}" ]; then curl_opts+=(--cacert "$DF_IOS_POOL_CACERT"); else curl_opts+=(-k); fi
      curl "${curl_opts[@]}" "$1/v1/health" 2>/dev/null | grep -q '"ok": *true' ;;
    *) ssh "${ssh_opts[@]}" "$1" true >/dev/null 2>&1 ;;
  esac
}
live_t=(); live_n=(); live_s=(); live_r=(); live_total=0
# A paused host (the dashboard's per-node Pause; IOS_POOL_PAUSED = its targets, set by the pool service) is left out like a host that is
# down, without being probed: it gets no tests from this run, whatever it is running already finishes.
paused_hosts=" ${IOS_POOL_PAUSED:-} "
for i in "${!targets[@]}"; do
  if [[ "$paused_hosts" == *" ${targets[i]} "* ]]; then
    echo "dispatch: ${targets[i]} is paused: its ${sims[i]} Simulators are left out and the others take its tests"
  elif available "${targets[i]}"; then
    live_t+=("${targets[i]}"); live_n+=("${sims[i]}"); live_s+=("${speeds[i]}"); live_r+=("${runtimes[i]}"); live_total=$((live_total + sims[i]))
  else
    echo "dispatch: ${targets[i]} does not answer: its ${sims[i]} Simulators are left out and the others take its tests"
  fi
done
if [ "${#live_t[@]}" -eq 0 ]; then echo "dispatch: no host answers or takes tests (paused hosts: ${IOS_POOL_PAUSED:-none}): nothing was tested" >&2; rm -rf "$work"; exit 75; fi
targets=("${live_t[@]}"); sims=("${live_n[@]}"); speeds=("${live_s[@]}"); runtimes=("${live_r[@]}"); total=$live_total
model=${IOS_POOL_MODEL:-build/pool-model.json}

# --- each Mac's Simulator count: its best measured one, now and then one more or fewer (pool-schedule.py counts) ----------------
count_specs=(); for i in "${!targets[@]}"; do count_specs+=("${targets[i]}|${sims[i]}"); done
counts=$(python3 "$scripts/pool-schedule.py" counts "$model" "${count_specs[@]}") || { echo "dispatch: no Simulator counts" >&2; rm -rf "$work"; exit 2; }
i=0; while read -r n; do
  [ "$n" != "${sims[i]}" ] && echo "dispatch: ${targets[i]}: $n Simulators (configured ${sims[i]}; learned from the runs)"
  sims[i]=$n; i=$((i + 1))
done <<<"$counts"

if [ "${IOS_POOL_UNIT:-0}" = 1 ]; then
  # shellcheck disable=SC2046  # the class names have no spaces: split on purpose
  if [ $# -eq 0 ]; then set -- $(for f in "$DF_IOS_UI_TARGET"/*UITests.swift; do basename "$f" .swift; done); fi
  set -- "$@" "$DF_IOS_UNIT_TARGET"
fi
# --- the plan: the bulk per Simulator, longest first, and the tail queue (pool-schedule.py plan) ----------------------------------
plan_specs=(); for i in "${!targets[@]}"; do plan_specs+=("${targets[i]}|${sims[i]}|${speeds[i]}"); done
planned=$(IOS_POOL_SKIP="${IOS_POOL_SKIP:-}" python3 "$scripts/pool-schedule.py" plan "$model" "$work" "$DF_IOS_UI_TARGET" "$(df_seed_file)" \
  "build/ui-class-durations.json" "${plan_specs[@]}" -- "$@") || { echo "dispatch: no plan" >&2; rm -rf "$work"; exit 2; }
while read -r i v; do speeds[i]=$v; done <<<"$planned"
for t in ${IOS_POOL_SKIP:-}; do echo "dispatch: skipping $t (IOS_POOL_SKIP)"; done
tail_tests=$(wc -l <"$work/tail.txt" | tr -d ' ')
[ "$tail_tests" -gt 0 ] && echo "dispatch: tail: $tail_tests tests handed out as the Simulators free up (local and https hosts)"
has_tail_leg=0; for t in "${targets[@]}"; do [[ "$t" == local || "$t" == https://* ]] && has_tail_leg=1; done
if [ "$tail_tests" -gt 0 ] && [ "$has_tail_leg" = 0 ]; then  # only ssh hosts: the tail goes to the first one's plan
  awk '{print 0, $1, int($2)}' "$work/tail.txt" >>"$work/plan-0.txt"; : >"$work/tail.txt"; tail_tests=0
fi

# --- the legs --------------------------------------------------------------------------------------------------------------------
pids=(); labels=(); serve_specs=()
common_env="IOS_POOL_DEVICE_TYPE=$devtype IOS_COVERAGE=${IOS_COVERAGE:-NO} IOS_POOL_STAMP=$stamp"
for i in "${!targets[@]}"; do
  target=${targets[i]}; n=${sims[i]}
  tests=$(wc -l <"$work/plan-$i.txt" | tr -d ' '); est=$(awk '{s += $3} END {printf "%d", s}' "$work/plan-$i.txt")
  echo "dispatch: $target: $n Simulators ${runtimes[i]}, $tests tests planned, about $est s of work (speed ${speeds[i]})"
  label=$target; labels+=("$label")
  tail_mode=1  # local and https legs always: the run manager hands out the tail and takes back what a stuck Simulator holds
  if [[ "$target" == https://* ]]; then
    # a Mac without shell access: its pool service runs the commit of main (pool-remote-run.sh)
    [ -n "$tail_mode" ] && serve_specs+=("$i|$target|$n|$target|${speeds[i]}")
    ( IOS_POOL_TAIL=$tail_mode IOS_POOL_DEVICE_TYPE=$devtype IOS_COVERAGE="${IOS_COVERAGE:-NO}" RESULTS_DIR=build \
        bash "$scripts/pool-remote-run.sh" "$target" "$n" "${runtimes[i]}" "$work/plan-$i.txt" "${IOS_POOL_COMMIT:-$(git rev-parse HEAD)}" >"$work/leg-$i.log" 2>&1
      echo $? >"$work/leg-$i.status" ) &
  elif [ "$target" = local ]; then
    tail_dir=; if [ -n "$tail_mode" ]; then tail_dir="$work/tail-$i"; mkdir -p "$tail_dir"; serve_specs+=("$i|$target|$n|$tail_dir|${speeds[i]}"); fi
    ( IOS_POOL_TAIL_DIR=$tail_dir IOS_POOL_PLAN_FILE="$work/plan-$i.txt" IOS_POOL_SIZE=$n IOS_POOL_MIN_FREE_GB="${IOS_POOL_LOCAL_MIN_FREE_GB:-3}" IOS_POOL_RUNTIME="${runtimes[i]}" IOS_POOL_DEVICE_TYPE=$devtype \
        IOS_COVERAGE="${IOS_COVERAGE:-NO}" IOS_POOL_STAMP=$stamp DERIVED_DATA=build/DerivedData RESULTS_DIR=build \
        bash "$scripts/pool-test.sh" >"$work/leg-$i.log" 2>&1; echo $? >"$work/leg-$i.status" ) &
  else
    [ -n "$scripts_rel" ] || { echo "dispatch: an ssh target needs the scripts inside the project directory ($scripts is not under $here)" >&2; rm -rf "$work"; exit 2; }
    ( rsync -a --delete -e "ssh ${ssh_opts[*]}" --exclude build/ --exclude .build/ --exclude DerivedData/ --exclude xcuserdata/ --exclude '*.xcresult' ./ "$target:$remote_dir/ios/" >"$work/leg-$i.log" 2>&1 \
        && scp -q "${ssh_opts[@]}" "$work/plan-$i.txt" "$target:$remote_dir/plan-$stamp.txt" >>"$work/leg-$i.log" 2>&1 \
        && ssh "${ssh_opts[@]}" "$target" "cd '$remote_dir/ios' && echo \$\$ > '../.pool-$stamp.pid' && exec env IOS_POOL_PLAN_FILE='../plan-$stamp.txt' IOS_POOL_SIZE=$n IOS_POOL_RUNTIME='${runtimes[i]}' $common_env DERIVED_DATA=build/DerivedData RESULTS_DIR=build bash '$scripts_rel/pool-test.sh'" >>"$work/leg-$i.log" 2>&1
      echo $? >"$work/leg-$i.status" ) &
  fi
  pids+=($!)
done

# --- the tail: handed out as the Simulators of the local and https legs free up (pool-schedule.py serve) ---------------------------
server=
if [ "${#serve_specs[@]}" -gt 0 ]; then
  python3 "$scripts/pool-schedule.py" serve "$model" "$work" "${serve_specs[@]}" >"$work/tail.log" 2>&1 &
  server=$!
  # a scheduler that stops early (a crash) must not leave the local Simulators waiting for batches: they are told the tail is over
  ( while kill -0 "$server" 2>/dev/null; do sleep 1; done; for d in "$work"/tail-*; do [ -d "$d" ] && : >"$d/done"; done ) &
fi

# --- live output: each leg's progress lines, prefixed with its Mac, while the legs run (the verdicts follow at the end)
followers=()
for i in "${!targets[@]}"; do
  short=${targets[i]#https://}; short=${short%%[:/|]*}
  python3 "$scripts/log-follow.py" "$work/leg-$i.log" "[$short] " "$work/follow-done" --grep '^(pool|dispatch|pool-remote)[: ]|✔|✘' &
  followers+=($!)
done
[ -n "$server" ] && { python3 "$scripts/log-follow.py" "$work/tail.log" "" "$work/follow-done" & followers+=($!); }

# --- timeout: stop every leg (this dispatch's own process trees, local and remote) -------------------------------------------------
timeout_s=${DF_IOS_POOL_TIMEOUT:-1500}
marker="$work/timeout"
( sleep "$timeout_s" & sleeper=$!; trap 'kill $sleeper 2>/dev/null; exit 0' TERM; wait $sleeper; : >"$marker"
  for i in "${!targets[@]}"; do
    if [[ "${targets[i]}" == https://* ]]; then pkill -TERM -P "${pids[i]}" 2>/dev/null; kill "${pids[i]}" 2>/dev/null  # the client cancels its run on the service
    elif [ "${targets[i]}" = local ]; then kill "${pids[i]}" 2>/dev/null
    else ssh "${ssh_opts[@]}" "${targets[i]}" "kt() { for c in \$(pgrep -P \$1); do kt \$c; done; kill \$1 2>/dev/null; }; [ -f \"\$HOME/$remote_dir/.pool-$stamp.pid\" ] && kt \$(cat \"\$HOME/$remote_dir/.pool-$stamp.pid\")" >/dev/null 2>&1; fi
  done ) >/dev/null 2>&1 &
watcher=$!
wait "${pids[@]}" 2>/dev/null
# the run manager reads the legs' last lines and writes the verdict, then stops (it is stopped after 60 s at the latest)
if [ -n "$server" ]; then
  : >"$work/legs-ended"
  for _ in $(seq 1 120); do kill -0 "$server" 2>/dev/null || break; sleep 0.5; done
  kill "$server" 2>/dev/null
fi
: >"$work/follow-done"; wait "${followers[@]}" 2>/dev/null
kill "$watcher" 2>/dev/null
# The legs' complete logs are ALWAYS kept when anything went wrong (a timeout, a failed test, a leg that ran nothing): build/pool-dispatch-<stamp>/,
# so a failure is never reduced to "N tests failed" (older ones are pruned after 14 days). Never optional.
keep_legs() {
  local dir="build/pool-dispatch-$stamp"
  mkdir -p "$dir" && cp "$work"/leg-*.log "$work"/leg-*.status "$dir"/ 2>/dev/null
  find build -maxdepth 1 -name 'pool-dispatch-*' -mtime +14 -exec rm -rf {} + 2>/dev/null
  echo "dispatch: full output of every leg: $here/$dir"
}
if [ -e "$marker" ]; then echo "dispatch: no result after $((timeout_s / 60)) min: every leg stopped"; keep_legs; rm -rf "$work"; exit 75; fi

# --- results -----------------------------------------------------------------------------------------------------------------------
failed=0; infra=0
for i in "${!targets[@]}"; do
  status=$(cat "$work/leg-$i.status" 2>/dev/null || echo 1)
  # a leg that ran no test at all (a missing runtime, an unusable Simulator, an unreachable host) is an infrastructure problem,
  # not a failing test: it must not block a commit, and its tests are reported as not tested
  executed=$(grep -E "^pool [0-9]+: " "$work/leg-$i.log" 2>/dev/null | sed -nE 's/.*Executed ([0-9]+) tests?,.*/\1/p' | awk '{s += $1} END {print s + 0}')
  if [ "$status" -eq 0 ]; then verdict=passed; elif [ "$executed" -eq 0 ]; then verdict="NOT RUN (infrastructure)"; infra=1; else verdict=FAILED; failed=1; fi
  echo "---- ${targets[i]} ($verdict) ----"
  grep -E "^pool [0-9]+: (passed|FAILED)|^pool: [0-9]+ s for|stopped for low memory|settled|warmed" "$work/leg-$i.log" | sed -E 's/Executed ([0-9]+) tests?, with ([0-9]+) failure.* in ([0-9.]+) \(.*/\1 tests, \2 failed, \3 s/' | cut -c1-120
  if [ "$status" -ne 0 ]; then
    # every test that failed, by name (the live lines of the leg: "pool N: ✘ Class/test 12.3 s"), then what looks like the cause
    grep -E "✘" "$work/leg-$i.log" | sed -E 's/^\[[^]]*\] //' | awk '!seen[$0]++' | head -n 40 | cut -c1-200 | sed 's/^/  /'
    grep -E "error:|failed|rsync|Permission|No route|unavailable|runtime|Unable" "$work/leg-$i.log" | grep -v "✘" | head -4 | cut -c1-200
  fi
  # the logs of a remote leg come back so the durations of every host are learned here
  if [ "${targets[i]}" != local ] && [[ "${targets[i]}" != https://* ]]; then mkdir -p "$work/remote-$i"; scp -q "${ssh_opts[@]}" "${targets[i]}:$remote_dir/ios/build/pool-run-$stamp-*.log" "$work/remote-$i/" 2>/dev/null; fi
done
# every passed test of every leg teaches the model (its time on that Mac at that Simulator count)
learn_specs=(); for i in "${!targets[@]}"; do learn_specs+=("${targets[i]}|${sims[i]}|$work/leg-$i.log"); done
python3 "$scripts/pool-schedule.py" learn "$model" "$stamp" "${learn_specs[@]}" | sed 's/^/dispatch: /'
python3 "$scripts/pool-durations.py" learn build/ui-class-durations.json build/pool-run-"$stamp"-*.log "$work"/remote-*/pool-run-*.log 2>/dev/null
# With the run manager the verdict is the tests', not the legs': every test passed somewhere (a unit taken back from a stuck Simulator ran
# elsewhere, so its leg's code does not count), a test with a ✘ and no ✔ anywhere failed, a test that ran nowhere was not tested.
if [ -f "$work/verdict.json" ]; then
  read -r v_passed v_failed v_notrun v_taken < <(python3 -c 'import json,sys; v=json.load(open(sys.argv[1])); print(v["passed"], len(v["failed"]), len(v["not_run"]), v["taken_back"])' "$work/verdict.json")
  echo "dispatch: $v_passed tests passed, $v_failed failed, $v_notrun not run; $v_taken units taken back from stuck Simulators"
  python3 -c 'import json,sys; v=json.load(open(sys.argv[1])); n=len(v.get("requeued",[])); n and print("dispatch: %d failed tests were run again on another Simulator" % n); [print("dispatch: TAINTED " + t + " (timing out: check this machine)") for t in v.get("tainted",[])]' "$work/verdict.json"
  python3 -c 'import json,sys; v=json.load(open(sys.argv[1])); [print("dispatch: FAILED " + t) for t in v["failed"]]; [print("dispatch: NOT RUN " + t) for t in v["not_run"]]' "$work/verdict.json" | head -n 40
  failed=0; infra=0
  [ "$v_failed" -gt 0 ] && failed=1
  [ "$v_notrun" -gt 0 ] && infra=1
  # ssh legs (no run manager) still count by their own code
  for i in "${!targets[@]}"; do
    [[ "${targets[i]}" == local || "${targets[i]}" == https://* ]] && continue
    status=$(cat "$work/leg-$i.status" 2>/dev/null || echo 1)
    executed=$(grep -E "^pool [0-9]+: " "$work/leg-$i.log" 2>/dev/null | sed -nE 's/.*Executed ([0-9]+) tests?,.*/\1/p' | awk '{s += $1} END {print s + 0}')
    if [ "$status" -ne 0 ]; then if [ "$executed" -eq 0 ]; then infra=1; else failed=1; fi; fi
  done
fi
if [ "$failed" -ne 0 ] || [ "$infra" -ne 0 ]; then keep_legs; fi
rm -rf "$work"
if [ "$failed" -ne 0 ]; then exit 1; fi
if [ "$infra" -ne 0 ]; then echo "dispatch: a host could not run its tests (see above): the suite was NOT fully tested"; exit 75; fi
exit 0
