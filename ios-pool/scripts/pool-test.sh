#!/bin/bash
# UI tests on a WARM POOL of Simulators instead of Xcode's parallel clones. Xcode's parallel testing creates fresh clones for
# every run, and a fresh clone pays first-boot data migration, lock-screen wallpaper extensions and log daemons before the
# first test starts (on the build Mac three clones already took it to 0 % idle, and the tests ran 2-5 times slower than on
# one Simulator). Here N Simulators are created once ("<DF_IOS_SIM_PREFIX> 1".."<prefix> N", default prefix "DF Pool"), booted once and left booted between runs;
# the app and the UI tests are built once and one `xcodebuild test-without-building` per Simulator runs its share of the
# test classes (balanced by test count). Run it from anywhere:
#   ios-pool/scripts/pool-test.sh [Class ...]     the UI test classes (default: all of the UI test target)
# Environment:
#   IOS_POOL_SIZE   Simulators in the pool (default 4: measured best, measured best on one Mac)
#   IOS_POOL_RUNTIME / IOS_POOL_DEVICE_TYPE   pin the Simulator model, e.g. iOS-27-2 and iPhone-18-Pro (default: the first iPhone)
#   IOS_POOL_MIN_FREE_GB   stop the run (and fail) when free RAM falls below this many GB (default off)
#   IOS_POOL_PLAN_FILE   a ready plan (lines "<simulator index> <Class/test> <seconds>") instead of planning here: pool-dispatch.sh
#   IOS_POOL_STAMP   the name of this run's logs (default: the time)
#   IOS_POOL_TAIL_DIR   tail mode (pool-schedule.py): after its planned share each Simulator writes idle-<i> (batches finished) there,
#                    runs every batch-<i>-<k>.txt (one Class/test per line) handed to it, and stops at "done"; "ended" when all stopped.
#                    A Simulator with nothing planned starts idle. IOS_POOL_TAIL_WAIT: seconds without a batch or an end (default 1500).
#                    health-<i>: "up", or "down <reason>" for a Simulator that did not boot or that the coordinator took back
#                    (offline-<i>-<n>: no test finished within 1.5 x the longest test of its unit) or whose UI test run failed before its
#                    first test started (the runner could not start: "no test started"); a down Simulator is checked every
#                    IOS_POOL_PROBE_EVERY s (default 30: shut down, booted, the probe test run, IOS_POOL_BOOT_TIMEOUT and
#                    IOS_POOL_PROBE_TIMEOUT 180 s) and comes back up when the check passes
#   IOS_POOL_WARMUP  1 (default): Simulators that never ran a test are settled and warmed with one cheap test first; 0 skips it
#   Project (no default of its own; the service config keys xcode_project ... probe_test, or the project file (DF_IOS_PROJECT_ENV, README.md)):
#   DF_IOS_PROJECT (the .xcodeproj), DF_IOS_SCHEME, DF_IOS_UI_TARGET (its directory of the same name, under the project directory, holds
#                    the *UITests.swift files the classes are discovered from), DF_IOS_UNIT_TARGET, DF_IOS_APP_ID, DF_IOS_PROBE_TEST (Class/test: a
#                    short, reliable UI test used to warm up and to probe a Simulator); DF_IOS_PROJECT_DIR (default: the current directory)
#   DF_IOS_SIM_PREFIX   the Simulators are named "<prefix> <n>" (default "DF Pool")
#   DF_IOS_DURATIONS_SEED   a JSON file of per-class durations that seeds the plan (default ../private/ui-class-durations.json; none = test counts)
#   DF_HOOKS_DIR     a directory of hook executables (README.md "Hooks"): `build` once before the build (stdout lines "ARG <xcodebuild argument>" and
#                    "ENV NAME=value" add to it), `pre-run` once per Simulator before the tests, `post-run` once at the end. A hook must not be, nor
#                    sit in a directory that is, group- or world-writable (else it is skipped with a log line). DF_HOOK_TIMEOUT: seconds a hook may
#                    take (default 300). Contract: argv 1 and DF_UDID the Simulator (pre-run), DF_XCTESTRUN, DF_RESULTS_DIR, DF_STAMP, DF_STATE_DIR
#                    (persists between runs), DF_SCRATCH_DIR, DF_IOS_*, DF_EXIT_CODE (post-run); a non-zero pre-run exit or a timeout takes that
#                    Simulator out of the pool for the run (down: "pre-run hook failed"), a failed build hook fails the run, post-run is logged only
#   IOS_POOL_SKIP   space-separated Class/test names to skip, said out loud (e.g. a test known to fail on the host)
#   IOS_POOL_RETRIES  failing tests are run again up to this many times (default 1; 0 = once)
#   IOS_COVERAGE   YES (default) or NO: code coverage in the result bundles (CI wants it, the pre-commit hook does not)
#   DERIVED_DATA    default build/DerivedData;  RESULTS_DIR  default build (both relative to the project directory)
#   IOS_POOL_SHUTDOWN=1   shut the pool down at the end (default: stays booted, which is the point)
# One result bundle per xcodebuild run in RESULTS_DIR (TestResults-<stamp>-pool<i>.xcresult, tail batches -pool<i>-t<k>). Exit 0 only
# if every run passed.
set -uo pipefail
here_scripts=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=df-lib.sh
source "$here_scripts/df-lib.sh"
df_config
cd "${DF_IOS_PROJECT_DIR:-$PWD}" || exit 1
df_require DF_IOS_PROJECT DF_IOS_SCHEME DF_IOS_UI_TARGET DF_IOS_UNIT_TARGET DF_IOS_APP_ID DF_IOS_PROBE_TEST || exit 2
size=${IOS_POOL_SIZE:-4}
df_project=$DF_IOS_PROJECT
df_scheme=$DF_IOS_SCHEME
df_ui_target=$DF_IOS_UI_TARGET
df_unit_target=$DF_IOS_UNIT_TARGET
df_app_id=$DF_IOS_APP_ID
df_probe_test=$DF_IOS_PROBE_TEST  # one short, reliable UI test: the warm-up and the health probe
sim_prefix=$DF_IOS_SIM_PREFIX
derived=${DERIVED_DATA:-build/DerivedData}
results=${RESULTS_DIR:-build}
stamp=${IOS_POOL_STAMP:-$(date +%Y%m%d-%H%M%S)}
mkdir -p "$results"
# shellcheck source=ui-lock.sh
source "$here_scripts/ui-lock.sh"
# shellcheck source=compile-cache.sh
source "$here_scripts/compile-cache.sh"
trap ui_lock_release EXIT

# The Simulator the pool is modelled on: the first available iPhone (same choice as test.sh)
read -r runtime devicetype < <(IOS_POOL_RUNTIME="${IOS_POOL_RUNTIME:-}" IOS_POOL_DEVICE_TYPE="${IOS_POOL_DEVICE_TYPE:-}" xcrun simctl list devices available -j | python3 -c '
import os, sys, json
want_runtime = os.environ.get("IOS_POOL_RUNTIME", "")
want_type = os.environ.get("IOS_POOL_DEVICE_TYPE", "")
data = json.load(sys.stdin)["devices"]
for runtime, devices in data.items():
    if want_runtime and not runtime.endswith(want_runtime):
        continue
    for d in devices:
        if d["name"].startswith("iPhone") and d.get("isAvailable", True) and (not want_type or d["deviceTypeIdentifier"].endswith(want_type)):
            print(runtime, d["deviceTypeIdentifier"]); sys.exit()
')
[ -n "${runtime:-}" ] || { echo "No iPhone Simulator available" >&2; exit 1; }

udids=()
for i in $(seq 1 "$size"); do
  name="$sim_prefix $i"
  udid=$(xcrun simctl list devices -j | python3 -c '
import sys, json
name = sys.argv[1]
for devices in json.load(sys.stdin)["devices"].values():
    for d in devices:
        if d["name"] == name and d.get("isAvailable", True):
            print(d["udid"]); sys.exit()
' "$name")
  if [ -z "$udid" ]; then
    udid=$(xcrun simctl create "$name" "$devicetype" "$runtime") || { echo "could not create $name" >&2; exit 1; }
    echo "pool: created $name ($udid)"
  fi
  udids+=("$udid")
done

# A pool Simulator above this run's size ("$sim_prefix 9" after the pool went from 10 to 8) is shut down: a booted Simulator costs
# about 250 processes and CPU time even when idle, so one left over slows every test of the others
while read -r extra; do
  [ -n "$extra" ] || continue
  xcrun simctl shutdown "${extra%% *}" 2>/dev/null && echo "pool: shut down ${extra#* } (above the pool size $size)"
done < <(xcrun simctl list devices booted -j | python3 -c '
import sys, json, re
size = int(sys.argv[1]); prefix = sys.argv[2]
for devices in json.load(sys.stdin)["devices"].values():
    for d in devices:
        m = re.fullmatch(re.escape(prefix) + r" ([0-9]+)", d["name"])
        if m and int(m.group(1)) > size:
            print(d["udid"], d["name"])
' "$size" "$sim_prefix")

# with_timeout: df-lib.sh
boot_started=$SECONDS
for udid in "${udids[@]}"; do xcrun simctl boot "$udid" 2>/dev/null; done
boot_down=()
for i in "${!udids[@]}"; do
  if ! with_timeout "${IOS_POOL_BOOT_TIMEOUT:-180}" xcrun simctl bootstatus "${udids[$i]}" -b >/dev/null 2>&1; then
    echo "pool $((i + 1)): Simulator ${udids[$i]} did not boot in ${IOS_POOL_BOOT_TIMEOUT:-180} s"; boot_down+=("$i")
  fi
done
echo "pool: ${#udids[@]} Simulators booted in $((SECONDS - boot_started)) s"

ios_compile_cache_prepare
# The project's build hook (README.md "Hooks"): ARG lines go to xcodebuild, ENV lines into its environment
hook_state=$(dirname "$derived")
build_args=()
df_hook_env "" "$hook_state" df_run_hook build "$DF_IOS_PROJECT"; hrc=$?
if [ "$hrc" -ne 0 ]; then echo "pool: build hook failed (exit $hrc)" >&2; exit 1; fi
while IFS= read -r hl; do
  case "$hl" in
    "ARG "*) build_args+=("${hl#ARG }") ;;
    "ENV "*) export "${hl#ENV }" ;;
  esac
done <<<"$df_hook_out"
# A .xctestrun of an earlier build (another SDK: <scheme>_iphonesimulator27.0-arm64.xctestrun beside this build's 27.2 one) stays in a kept
# DerivedData, and it sorts first. Its tests run this build's binaries, but its coverage list holds that build's source files: the
# coordinator's legs reported only October's 102 files (ios #210, 79.9 % instead of 96 %). Only this build's .xctestrun may be left.
rm -f "$derived"/Build/Products/*.xctestrun
echo "pool: building for testing"
build_started=$SECONDS
xcodebuild build-for-testing \
  -project "$df_project" -scheme "$df_scheme" \
  -destination "platform=iOS Simulator,id=${udids[0]}" \
  -derivedDataPath "$derived" \
  -enableCodeCoverage "${IOS_COVERAGE:-YES}" \
  -onlyUsePackageVersionsFromResolvedFile \
  CODE_SIGN_IDENTITY=- CODE_SIGN_STYLE=Manual DEVELOPMENT_TEAM= \
  ${build_args[@]+"${build_args[@]}"} ${ios_cache_args[@]+"${ios_cache_args[@]}"} >"$results/pool-build-$stamp.log" 2>&1 \
  || { tail -n 30 "$results/pool-build-$stamp.log"; echo "pool: build failed" >&2; exit 1; }
echo "pool: built in $((SECONDS - build_started)) s"
xctestrun=$(ls "$derived"/Build/Products/*.xctestrun 2>/dev/null | head -n1)
[ -n "$xctestrun" ] || { echo "no .xctestrun in $derived/Build/Products" >&2; exit 1; }

# A Simulator that has never run a test is slow for its first minutes (first-boot data migration, lock-screen wallpaper
# extensions, log daemons: the pool's first run took 490 s where the second took 329 s). Warm those up first: wait until
# the host settles, then run one cheap test on each at once (the app is installed and launched, the test runner started).
# IOS_POOL_WARMUP=0 skips it.
if [ "${IOS_POOL_WARMUP:-1}" = 1 ]; then
  warm_dir=$(dirname "$derived")  # beside DerivedData, which outlives a run (a service run has a results directory of its own)
  cold=(); for udid in "${udids[@]}"; do [ -e "$warm_dir/pool-warm-$udid" ] || cold+=("$udid"); done
  if [ ${#cold[@]} -gt 0 ]; then
    warm_started=$SECONDS; quiet=0
    warm_tmp=$(mktemp -d)  # the warm-up's own result bundles are throwaway: they stay out of the results (and out of the coverage)
    while [ $((SECONDS - warm_started)) -lt "${IOS_POOL_QUIET_MAX:-300}" ] && [ "$quiet" -lt 3 ]; do
      idle=$(top -l 2 -n 0 -s 2 | grep "CPU usage" | tail -n1 | sed -E 's/.* ([0-9]+)\.[0-9]+% idle.*/\1/')
      if [ "${idle:-0}" -ge 60 ]; then quiet=$((quiet + 1)); else quiet=0; fi
    done
    echo "pool: ${#cold[@]} new Simulators settled after $((SECONDS - warm_started)) s, warming them up"
    wpids=()
    for udid in "${cold[@]}"; do
      ( xcodebuild test-without-building -xctestrun "$xctestrun" -destination "platform=iOS Simulator,id=$udid" \
          -resultBundlePath "$warm_tmp/warm-$udid.xcresult" -parallel-testing-enabled NO -collect-test-diagnostics never \
          -only-testing "$df_ui_target/$df_probe_test" >"$results/pool-warm-$stamp-$udid.log" 2>&1
        touch "$warm_dir/pool-warm-$udid" ) &
      wpids+=($!)
    done
    wait "${wpids[@]}"
    rm -rf "$warm_tmp"
    echo "pool: warmed up in $((SECONDS - warm_started)) s in total"
  fi
fi

# Pre-run hook, once per Simulator in parallel (before the tests): DF_HOOKS_DIR/pre-run (df-lib.sh df_hook_path: executable, not group- or
# world-writable), a time limit of DF_HOOK_TIMEOUT s (default 300). A hook that fails takes its Simulator out of the pool for this run
# (boot_down: it is checked again like one that did not boot). The contract is in README.md "Hooks".
hook=$(df_hook_path pre-run); hrc=$?
if [ "$hrc" -eq 2 ]; then echo "$hook"
elif [ "$hrc" -eq 0 ]; then
  hook_started=$SECONDS
  hook_tmp=$(mktemp -d)
  hpids=()
  for i in "${!udids[@]}"; do
    [[ " ${boot_down[*]-} " == *" $i "* ]] && continue
    ( df_hook_env "${udids[$i]}" "$hook_tmp" with_timeout "${DF_HOOK_TIMEOUT:-300}" "$hook" "${udids[$i]}" ) &
    hpids+=("$! $i")
  done
  hook_failed=()
  for e in ${hpids[@]+"${hpids[@]}"}; do
    wait "${e% *}" || { echo "pool $((${e#* } + 1)): pre-run hook failed on ${udids[${e#* }]}: Simulator down"; hook_failed+=("${e#* }"); }
  done
  for idx in ${hook_failed[@]+"${hook_failed[@]}"}; do boot_down+=("$idx"); done
  rm -rf "$hook_tmp"
  echo "pool: pre-run hook on ${#hpids[@]} Simulators in $((SECONDS - hook_started)) s"
fi

# The tests, split into <size> shares by how long each took last time (pool-durations.py: recorded durations, then the committed
# seed (DF_IOS_DURATIONS_SEED), then the number of tests): individual tests, not classes, so one long class (IPCameraUITests
# alone is 325 s) is not the floor. UI tests are independent: each launches the app afresh.
if [ $# -gt 0 ]; then classes=("$@"); else
  classes=(); for f in "$df_ui_target"/*UITests.swift; do classes+=("$(basename "$f" .swift)"); done
fi
learned="$results/ui-class-durations.json"
shares=(); loads=(); counts=(); for i in $(seq 1 "$size"); do shares+=(""); loads+=(0); counts+=(0); done
while read -r index c seconds; do
  shares[$index]="${shares[$index]} $c"
  loads[$index]=$((${loads[$index]} + seconds))
  counts[$index]=$((${counts[$index]} + 1))
done < <(if [ -n "${IOS_POOL_PLAN_FILE:-}" ]; then cat "$IOS_POOL_PLAN_FILE"; else
           IOS_POOL_SKIP="${IOS_POOL_SKIP:-}" python3 "$here_scripts/pool-durations.py" plan "$size" "$(df_seed_file)" "$learned" "$df_ui_target" "${classes[@]}"; fi)
for t in ${IOS_POOL_SKIP:-}; do echo "pool: skipping $t (IOS_POOL_SKIP)"; done

# A UI test that fails is run once more. With the run manager (IOS_POOL_TAIL_DIR, always under pool-dispatch.sh) the retry is the manager's:
# pool-schedule.py serve puts the failed test back in the queue and another Simulator, preferably of another Mac, runs it (never the
# Simulator it failed on: a sick Simulator fails the same test again and again; its timeouts taint it). Without the manager (a Simulator
# run by hand) Xcode's own -retry-tests-on-failure runs it once more on the same Simulator. IOS_POOL_RETRIES overrides (0 = once).
default_retries=1; [ -n "${IOS_POOL_TAIL_DIR:-}" ] && default_retries=0
retry=(); [ "${IOS_POOL_RETRIES:-$default_retries}" -ge 1 ] && retry=(-retry-tests-on-failure -test-iterations "$((${IOS_POOL_RETRIES:-$default_retries} + 1))"); true
ui_lock_acquire
run_started=$SECONDS
# The unit tests as one item of a plan (pool-schedule.py, pool-dispatch.sh IOS_POOL_UNIT=1): the whole unit test target
UNIT_TEST=$df_unit_target/all
# One xcodebuild run: Simulator <i> (0-based), a name suffix ("" for its planned share, "-t<k>" for tail batch k), the tests. The
# result bundle and log carry the suffix; a line per test as it finishes ("pool 3: ✔ LaunchUITests/testLaunches 12.3 s"), so a
# caller's log scrolls and pool-schedule.py learns every test's time.
invoke() {
  local i=$1 suffix=$2; shift 2
  local n=$((i + 1)) only=() c unit=0 rc=0
  for c in "$@"; do
    if [ "$c" = "$UNIT_TEST" ]; then unit=1; else only+=(-only-testing "$df_ui_target/$c"); fi
  done
  local log="$results/pool-run-$stamp-$n$suffix.log" status="$results/pool-run-$stamp-$n$suffix.status"
  # The unit tests (<unit target>/all, pool-dispatch.sh IOS_POOL_UNIT): the whole unit test target in a run of its own, first, never
  # retried (a flaky unit test must show), reported as one test by log-follow.py --suite; its log and bundle carry "-unit"
  if [ "$unit" = 1 ]; then
    local ulog="$results/pool-run-$stamp-$n$suffix-unit.log" ustatus="$results/pool-run-$stamp-$n$suffix-unit.status"
    python3 "$here_scripts/log-follow.py" "$ulog" "pool $n: " "$ustatus" --suite "$UNIT_TEST" &
    local ufollower=$!
    xcodebuild test-without-building -xctestrun "$xctestrun" \
      -destination "platform=iOS Simulator,id=${udids[$i]}" \
      -resultBundlePath "$results/TestResults-$stamp-pool$n$suffix-unit.xcresult" -parallel-testing-enabled NO -collect-test-diagnostics never \
      -only-testing "$df_unit_target" >"$ulog" 2>&1 || rc=$?
    echo $rc >"$ustatus"
    wait "$ufollower" 2>/dev/null
  fi
  if [ ${#only[@]} -gt 0 ]; then
    python3 "$here_scripts/log-follow.py" "$log" "pool $n: " "$status" --tests &
    local follower=$!
    local uirc=0
    xcodebuild test-without-building -xctestrun "$xctestrun" \
      -destination "platform=iOS Simulator,id=${udids[$i]}" \
      -resultBundlePath "$results/TestResults-$stamp-pool$n$suffix.xcresult" -parallel-testing-enabled NO -collect-test-diagnostics never \
      ${retry[@]+"${retry[@]}"} "${only[@]}" >"$log" 2>&1 || uirc=$?
    echo $uirc >"$status"
    wait "$follower" 2>/dev/null
    # failed before its first test: the Simulator could not run one (e.g. the runner's "Timed out waiting for AX loaded notification")
    if [ "$uirc" -ne 0 ] && ! grep -aq "^Test Case '.*' started" "$log"; then : >"$results/pool-run-$stamp-$n$suffix.nostart"; fi
    [ "$rc" -ne 0 ] || rc=$uirc
  fi
  return $rc
}
tail_write() { echo "$2" >"$IOS_POOL_TAIL_DIR/$1.tmp" && mv "$IOS_POOL_TAIL_DIR/$1.tmp" "$IOS_POOL_TAIL_DIR/$1"; }
# A unit of work (planned share or tail batch) that the coordinator can take back: in tail mode it watches for offline-<i>-<n> (the
# coordinator's watchdog: no test finished within 1.5 x the longest test of the unit), then stops the xcodebuild run, marks it
# killed (its tests run elsewhere, so it is no failure of this leg) and returns 2. A run that failed before its first test started is marked
# killed the same way and returns 3 (the Simulator cannot run tests: health check). Otherwise the unit's own result (0 or 1).
unit() {
  local i=$1 suffix=$2; shift 2
  [ -n "${IOS_POOL_TAIL_DIR:-}" ] || { invoke "$i" "$suffix" "$@"; return $?; }
  invoke "$i" "$suffix" "$@" & local pid=$!
  while kill -0 "$pid" 2>/dev/null; do
    if [ -f "$IOS_POOL_TAIL_DIR/offline-$i-$((offlined[i] + 1))" ]; then
      offlined[i]=$((offlined[i] + 1))
      : >"$results/pool-run-$stamp-$((i + 1))$suffix.killed"
      [ -f "$results/pool-run-$stamp-$((i + 1))$suffix-unit.log" ] && : >"$results/pool-run-$stamp-$((i + 1))$suffix-unit.killed"
      echo "pool $((i + 1)): taken out of the pool by the coordinator (no test finished in time): its tests go to other Simulators"
      pkill -TERM -f "TestResults-$stamp-pool$((i + 1))$suffix.xcresult" 2>/dev/null
      pkill -TERM -f "TestResults-$stamp-pool$((i + 1))$suffix-unit.xcresult" 2>/dev/null
      pkill -TERM -P "$pid" 2>/dev/null; kill -TERM "$pid" 2>/dev/null
      wait "$pid" 2>/dev/null
      echo killed >"$results/pool-run-$stamp-$((i + 1))$suffix.status"
      return 2
    fi
    sleep 0.5
  done
  wait "$pid"; local r=$?
  # A Simulator that could not start a test (iOS #228-#231: one whose runner timed out waiting for accessibility failed every unit at
  # once): its tests run elsewhere, so the run is no failure of this leg; the caller takes it out until its health check passes
  if [ "$r" -ne 0 ] && [ -f "$results/pool-run-$stamp-$((i + 1))$suffix.nostart" ]; then
    : >"$results/pool-run-$stamp-$((i + 1))$suffix.killed"
    echo "pool $((i + 1)): its test runner did not start a test (exit $r): taken out until its health check passes, its tests go to other Simulators"
    return 3
  fi
  return $r
}
# The health check of a Simulator taken out of the pool: shut down, booted again and the cheap probe test run, each with a time limit.
probe() {
  local i=$1 udid=${udids[$1]}
  xcrun simctl shutdown "$udid" >/dev/null 2>&1
  xcrun simctl boot "$udid" >/dev/null 2>&1
  with_timeout "${IOS_POOL_BOOT_TIMEOUT:-180}" xcrun simctl bootstatus "$udid" -b >/dev/null 2>&1 || return 1
  with_timeout "${IOS_POOL_PROBE_TIMEOUT:-180}" xcodebuild test-without-building -xctestrun "$xctestrun" -destination "platform=iOS Simulator,id=$udid" \
    -resultBundlePath "$results/pool-probe-$stamp-$((i + 1))-$SECONDS.xcresult" -parallel-testing-enabled NO -collect-test-diagnostics never \
    -only-testing "$df_ui_target/$df_probe_test" >"$results/pool-probe-$stamp-$((i + 1)).log" 2>&1
}
# Down: health-<i> says so, and every IOS_POOL_PROBE_EVERY seconds (default 30) the health check runs until it passes (health-<i> up:
# the coordinator hands it work again) or the tail is done. Returns 0 when back up, 1 when the run ended first.
recover() {
  local i=$1 reason=$2 next=0
  tail_write "health-$i" "down $reason"
  while [ ! -f "$IOS_POOL_TAIL_DIR/done" ]; do
    if [ "$SECONDS" -ge "$next" ]; then
      if probe "$i"; then
        echo "pool $((i + 1)): back in the pool (its health check passed)"; tail_write "health-$i" up; return 0
      fi
      echo "pool $((i + 1)): health check failed, next try in ${IOS_POOL_PROBE_EVERY:-30} s"
      next=$((SECONDS + ${IOS_POOL_PROBE_EVERY:-30}))
    fi
    sleep 1
  done
  return 1
}
# A Simulator's work: its planned share, then (IOS_POOL_TAIL_DIR, pool-schedule.py's run manager) the batches it is handed: it writes
# idle-<i> with the number of batches it took (a taken-back one counts), health-<i> (up / down <reason>), runs batch-<i>-<k>.txt when
# it appears, and stops at "done" (or after IOS_POOL_TAIL_WAIT seconds, default 1500, with nothing handed to it: a coordinator that
# went away must not keep the run open).
simulator() {
  local i=$1 rc=0 k=0 waited=0 r
  local down=; for b in ${boot_down[@]+"${boot_down[@]}"}; do [ "$b" = "$i" ] && down=boot; done
  if [ -z "${IOS_POOL_TAIL_DIR:-}" ]; then
    [ -n "$down" ] && { echo 1 >"$results/pool-sim-$stamp-$((i + 1)).status"; return; }
    # shellcheck disable=SC2086
    if [ -n "${shares[$i]// /}" ]; then invoke "$i" "" ${shares[$i]} || rc=1; fi
    echo $rc >"$results/pool-sim-$stamp-$((i + 1)).status"; return
  fi
  if [ -n "$down" ]; then
    recover "$i" "did not boot" || { echo $rc >"$results/pool-sim-$stamp-$((i + 1)).status"; return; }
  else
    tail_write "health-$i" up
    if [ -n "${shares[$i]// /}" ]; then
      # shellcheck disable=SC2086
      unit "$i" "" ${shares[$i]}; r=$?
      [ "$r" = 1 ] && rc=1
      [ "$r" = 2 ] && { recover "$i" "timed out" || { echo $rc >"$results/pool-sim-$stamp-$((i + 1)).status"; return; }; }
      [ "$r" = 3 ] && { recover "$i" "no test started" || { echo $rc >"$results/pool-sim-$stamp-$((i + 1)).status"; return; }; }
    fi
  fi
  tail_write "idle-$i" "$k"
  while :; do
    if [ -f "$IOS_POOL_TAIL_DIR/batch-$i-$((k + 1)).txt" ]; then
      k=$((k + 1)); waited=0
      # shellcheck disable=SC2046
      unit "$i" "-t$k" $(cat "$IOS_POOL_TAIL_DIR/batch-$i-$k.txt"); r=$?
      [ "$r" = 1 ] && rc=1
      if [ "$r" = 2 ]; then recover "$i" "timed out" || break; fi
      if [ "$r" = 3 ]; then recover "$i" "no test started" || break; fi
      tail_write "idle-$i" "$k"
    elif [ -f "$IOS_POOL_TAIL_DIR/done" ]; then
      break
    elif [ "$waited" -ge $((2 * ${IOS_POOL_TAIL_WAIT:-1500})) ]; then  # half seconds
      echo "pool $((i + 1)): no batch and no end in ${IOS_POOL_TAIL_WAIT:-1500} s: stopping" >&2; break
    else
      sleep 0.5; waited=$((waited + 1))
    fi
  done
  echo $rc >"$results/pool-sim-$stamp-$((i + 1)).status"
}
offlined=(); for ((i = 0; i < size; i++)); do offlined[i]=0; done
pids=()
for ((i = 0; i < size; i++)); do
  [ -n "${shares[$i]// /}" ] || [ -n "${IOS_POOL_TAIL_DIR:-}" ] || continue
  if [ -n "${shares[$i]// /}" ]; then echo "pool $((i + 1)): ${counts[$i]} tests, about ${loads[$i]} s"; fi
  simulator "$i" &
  pids+=($!)
done
# Optional memory guard (IOS_POOL_MIN_FREE_GB, off by default): on a Mac somebody works on, a pool must not push it into swap.
# Every 10 s the free + inactive + speculative RAM is read; below the limit the test runs are stopped and the run fails.
guard=
if [ -n "${IOS_POOL_MIN_FREE_GB:-}" ]; then
  (
    while kill -0 "${pids[0]}" 2>/dev/null; do
      sleep 10
      free_gb=$(vm_stat | awk -v p="$(sysctl -n hw.pagesize)" '/Pages (free|inactive|speculative):/ {gsub(/\./, "", $NF); s += $NF} END {printf "%d", s * p / 1073741824}')
      if [ "$free_gb" -lt "$IOS_POOL_MIN_FREE_GB" ]; then
        echo "pool: only ${free_gb} GB RAM free (limit ${IOS_POOL_MIN_FREE_GB} GB): stopping the test runs" >&2
        : >"$results/pool-lowmem-$stamp"
        pkill -TERM -P $$ -f "xcodebuild test-without-building" 2>/dev/null
        break
      fi
    done
  ) &
  guard=$!
fi
wait "${pids[@]}"
[ -n "${IOS_POOL_TAIL_DIR:-}" ] && : >"$IOS_POOL_TAIL_DIR/ended"
if [ -n "$guard" ]; then kill "$guard" 2>/dev/null; wait "$guard" 2>/dev/null; fi
ui_lock_release
if [ -e "$results/pool-lowmem-$stamp" ]; then rm -f "$results/pool-lowmem-$stamp"; echo "pool: stopped for low memory"; exit 1; fi

python3 "$here_scripts/pool-durations.py" learn "$learned" "$results"/pool-run-"$stamp"-*.log
failed=0
# every xcodebuild run's verdict, planned shares and tail batches alike ("pool 3: passed: Executed 2 tests, ... (tail batch 1)")
for status in "$results"/pool-run-"$stamp"-*.status; do
  [ -f "$status" ] || continue
  name=${status##*/pool-run-$stamp-}; name=${name%.status}; n=${name%%-*}
  log="$results/pool-run-$stamp-$name.log"
  if [ -f "$results/pool-run-$stamp-$name.killed" ]; then echo "pool $n: TAKEN BACK: its tests went to other Simulators"; continue; fi
  summary=$(grep -aE "Executed [0-9]+ tests?," "$log" | tail -n1 | sed -E 's/^[[:space:]]*//')
  part=${name%-unit}
  if [ "$part" != "$name" ]; then
    # the unit tests (<unit target>/all): Swift Testing prints no "Executed N tests", so the run is one test in XCTest's words, which
    # pool-dispatch.sh counts (a failing unit run is a failure, not "ran no test"); 0 when the test run never started (infrastructure)
    ran=0; grep -aq "Test run started" "$log" && ran=1
    summary="Executed $ran test, with $([ "$ran" = 1 ] && [ "$(cat "$status")" -ne 0 ] && echo 1 || echo 0) failures (0 unexpected) in 0 (0) seconds"
    summary="$summary (unit tests$([ "$part" != "$n" ] && echo ", tail batch ${part#*-t}"))"
  elif [ "$name" != "$n" ]; then
    summary="$summary (tail batch ${name#*-t})"
  fi
  echo "pool $n: $([ "$(cat "$status")" -eq 0 ] && echo passed || echo FAILED): $summary"
  [ "$(cat "$status")" -eq 0 ] || failed=1
done
for status in "$results"/pool-sim-"$stamp"-*.status; do [ -f "$status" ] && [ "$(cat "$status")" -ne 0 ] && failed=1; done
for bundle in "$results"/TestResults-"$stamp"-pool*.xcresult; do [ -d "$bundle" ] && echo "pool: bundle $bundle"; done
echo "pool: $((SECONDS - run_started)) s for the tests (${size} Simulators)"
if [ "${IOS_POOL_SHUTDOWN:-0}" = 1 ]; then for udid in "${udids[@]}"; do xcrun simctl shutdown "$udid" 2>/dev/null; done; fi
# the post-run hook, once: whatever it does (collect logs, clean a cache) never changes the verdict
DF_EXIT_CODE=$failed df_hook_env "" "$(mktemp -d)" df_run_hook post-run || echo "pool: post-run hook failed (exit $?): ignored"
exit $failed
