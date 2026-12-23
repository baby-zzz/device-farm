#!/usr/bin/env bash
# Tests ios-pool/scripts/pool-test.sh with fake xcrun and xcodebuild (never a real Simulator or build), in a copy of the scripts: the DF_IOS_*
# project settings (the example project's values from a project.env beside the scripts, overrides take effect, none = refused), the pre-run hook (DF_HOOKS_DIR: present, absent, insecure, timeout,
# non-zero) the project's own hooks (../private/hooks.d, used when DF_HOOKS_DIR is unset: a one-time Simulator set-up, the build hook), and the build and post-run hook slots. Also DF_IOS_* in the python helpers.
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
failures=0
ok() { echo "ok: $*"; }
bad() { echo "FAIL: $*" >&2; failures=$((failures + 1)); }

mkdir -p "$tmp/ios-pool/scripts" "$tmp/bin" "$tmp/ios/ExampleUITests" "$tmp/ios/FooUITests"
cp "$here"/pool-test.sh "$here"/df-lib.sh "$here"/ui-lock.sh "$here"/compile-cache.sh "$here"/pool-durations.py "$here"/log-follow.py "$tmp/ios-pool/scripts/"
fx="$here/../../tests/fixtures"  # the example project: its settings, hooks and durations
mkdir -p "$tmp/ios-pool/private"; cp "$fx/ios-project.env" "$tmp/ios-pool/private/project.env"; cp -R "$fx/ios-hooks.d" "$tmp/ios-pool/private/hooks.d"; cp "$fx/ios-class-durations.json" "$tmp/ios-pool/private/ui-class-durations.json"
export DF_IOS_PROJECT_DIR="$tmp/ios"
printf 'func testOne() {}\n' >"$tmp/ios/ExampleUITests/AUITests.swift"
printf 'func testTwo() {}\n' >"$tmp/ios/FooUITests/BUITests.swift"

cat >"$tmp/bin/xcrun" <<'STUB'
#!/bin/bash
echo "xcrun $*" >>"$FAKE_LOG"
[ "$1" = simctl ] || exit 0
case "$2 $3 $4" in
  "list devices available") echo '{"devices":{"com.apple.CoreSimulator.SimRuntime.iOS-27-2":[{"name":"iPhone 18 Pro","isAvailable":true,"udid":"X","deviceTypeIdentifier":"com.apple.CoreSimulator.SimDeviceType.iPhone-18-Pro"}]}}' ;;
  "list devices booted") echo '{"devices":{}}' ;;
  "list devices -j") echo '{"devices":{"r":[{"name":"DF Pool 1","isAvailable":true,"udid":"UDID-1"}]}}' ;;
esac
exit 0
STUB
cat >"$tmp/bin/xcodebuild" <<'STUB'
#!/bin/bash
echo "xcodebuild $*" >>"$FAKE_LOG"
case "$1" in
  build-for-testing)
    echo "env nouploads=${EXAMPLE_NO_UPLOAD:-} extra=${HOOK_ENV_PROBE:-}" >>"$FAKE_LOG"
    while [ $# -gt 0 ]; do [ "$1" = -derivedDataPath ] && d=$2; shift; done
    mkdir -p "$d/Build/Products"; : >"$d/Build/Products/x.xctestrun" ;;
  test-without-building)
    # FAKE_PROBE_SLEEP: the health check's probe takes this long, so that a poller can see the Simulator "down" (an instant fake xcodebuild
    # would bring it back within milliseconds, between two polls: the race that made the "tail no-start" test flaky)
    [ -n "${FAKE_PROBE_SLEEP:-}" ] && [[ "$*" == *testLaunches* ]] && sleep "$FAKE_PROBE_SLEEP"
    if [[ "$*" == *SetupTests* ]]; then
      [ -n "${FAKE_SETUP_FAIL:-}" ] && exit 1
    fi
    if [ -n "${FAKE_NOSTART:-}" ] && [[ "$*" != *testLaunches* ]] && [ ! -e "$FAKE_NOSTART" ]; then
      : >"$FAKE_NOSTART"
      echo "Failed to initialize for UI testing: Error Domain=XCTDaemonErrorDomain Code=18 \"Timed out waiting for AX loaded notification\""
      echo "** TEST EXECUTE FAILED **"; exit 65
    fi
    echo "Executed 1 test, with 0 failures (0 unexpected) in 1.0 (1.0) seconds"; echo "** TEST EXECUTE SUCCEEDED **" ;;
esac
exit 0
STUB
chmod +x "$tmp/bin/xcrun" "$tmp/bin/xcodebuild"

# run <name> [env...]: one pool-test.sh run of one Simulator in a fresh state; output in $tmp/<name>.out, calls in $tmp/<name>.log
run() {
  local name=$1; shift
  rm -rf "$tmp/state-$name"; mkdir -p "$tmp/state-$name"
  env PATH="$tmp/bin:$PATH" FAKE_LOG="$tmp/$name.log" IOS_POOL_SIZE=1 IOS_POOL_WARMUP=0 IOS_COMPILE_CACHE=0 IOS_UI_LOCK_DIR="$tmp/lock-$name" \
    DERIVED_DATA="$tmp/state-$name/DerivedData" RESULTS_DIR="$tmp/state-$name/results" IOS_POOL_STAMP=s "$@" \
    bash "$tmp/ios-pool/scripts/pool-test.sh" >"$tmp/$name.out" 2>&1
  echo $? >"$tmp/$name.rc"
}
: >"$tmp/x.log"

# defaults: the example project's own names everywhere, the one-time Simulator set-up runs, marker left beside DerivedData
run def
grep -q "^xcodebuild build-for-testing -project Example.xcodeproj -scheme Example " "$tmp/def.log" && ok "defaults: project and scheme" || bad "default project/scheme: $(grep build-for "$tmp/def.log")"
grep -q -- "-only-testing ExampleTests/SetupTests" "$tmp/def.log" && [ -e "$tmp/state-def/pool-setup-UDID-1" ] && ok "defaults: the set-up ran, marker written" || bad "default Setup"
grep -q -- "-only-testing ExampleUITests/AUITests/testOne" "$tmp/def.log" && ok "defaults: UI tests discovered in ExampleUITests, -only-testing unchanged" || bad "default UI: $(cat "$tmp/def.log")"
[ "$(cat "$tmp/def.rc")" = 0 ] && ok "defaults: run passes" || bad "default rc: $(cat "$tmp/def.out")"
run defunit IOS_POOL_SETUP_HOOK=0
# the unit test item (default names)
env PATH="$tmp/bin:$PATH" FAKE_LOG="$tmp/unit.log" IOS_POOL_SIZE=1 IOS_POOL_WARMUP=0 IOS_COMPILE_CACHE=0 IOS_UI_LOCK_DIR="$tmp/lock-unit" IOS_POOL_SETUP_HOOK=0 \
  DERIVED_DATA="$tmp/state-unit/DerivedData" RESULTS_DIR="$tmp/state-unit/results" IOS_POOL_STAMP=s bash "$tmp/ios-pool/scripts/pool-test.sh" ExampleTests/all >"$tmp/unit.out" 2>&1
grep -qE -- "-only-testing ExampleTests$| -only-testing ExampleTests " "$tmp/unit.log" && ok "defaults: unit item runs -only-testing ExampleTests" || bad "unit: $(cat "$tmp/unit.log")"
grep -q Setup "$tmp/defunit.log" && bad "IOS_POOL_SETUP_HOOK=0 still warmed up" || ok "IOS_POOL_SETUP_HOOK=0 skips the warm-up"

# a kept DerivedData with an earlier SDK's .xctestrun (it sorts before this build's): the run uses this build's, the old one is gone
mkdir -p "$tmp/state-stale/DerivedData/Build/Products"
: >"$tmp/state-stale/DerivedData/Build/Products/Example_iphonesimulator27.0-arm64.xctestrun"
env PATH="$tmp/bin:$PATH" FAKE_LOG="$tmp/stale.log" IOS_POOL_SIZE=1 IOS_POOL_WARMUP=0 IOS_COMPILE_CACHE=0 IOS_UI_LOCK_DIR="$tmp/lock-stale" IOS_POOL_SETUP_HOOK=0 \
  DERIVED_DATA="$tmp/state-stale/DerivedData" RESULTS_DIR="$tmp/state-stale/results" IOS_POOL_STAMP=s bash "$tmp/ios-pool/scripts/pool-test.sh" >"$tmp/stale.out" 2>&1
if grep -q "test-without-building -xctestrun $tmp/state-stale/DerivedData/Build/Products/x.xctestrun " "$tmp/stale.log" && ! grep -q 27.0-arm64 "$tmp/stale.log" &&
  [ ! -e "$tmp/state-stale/DerivedData/Build/Products/Example_iphonesimulator27.0-arm64.xctestrun" ]; then
  ok "an earlier build's .xctestrun is deleted before the build: the legs run this build's (its coverage list)"
else
  bad "stale xctestrun: $(grep -- -xctestrun "$tmp/stale.log" | head -n 2)"
fi

# overrides take effect, including the app id the Setup hook terminates after a failed try
mkdir -p "$tmp/ios/FooTests"
run ovr DF_IOS_PROJECT=Foo.xcodeproj DF_IOS_SCHEME=FooScheme DF_IOS_UI_TARGET=FooUITests DF_IOS_UNIT_TARGET=FooTests DF_IOS_APP_ID=com.example.foo \
  FAKE_SETUP_FAIL=1 IOS_POOL_SETUP_TRIES=1
grep -q "^xcodebuild build-for-testing -project Foo.xcodeproj -scheme FooScheme " "$tmp/ovr.log" && ok "override: project and scheme" || bad "override project"
grep -q -- "-only-testing FooUITests/BUITests/testTwo" "$tmp/ovr.log" && ! grep -q Example "$tmp/ovr.log" && ok "override: UI target and its directory, no Example name left" || bad "override UI: $(cat "$tmp/ovr.log")"
grep -q -- "-only-testing FooTests/SetupTests" "$tmp/ovr.log" && grep -q "xcrun simctl terminate UDID-1 com.example.foo" "$tmp/ovr.log" && ok "override: unit target and app id in the set-up hook" || bad "override setup: $(cat "$tmp/ovr.log")"
grep -q "set-up did not pass" "$tmp/ovr.out" && [ "$(cat "$tmp/ovr.rc")" = 0 ] && ok "a failed set-up is only logged (Simulator not taken out), as before" || bad "setup failure handling: $(cat "$tmp/ovr.out")"

# hooks
mkhook() { # dir body
  mkdir -p "$1"; printf '#!/bin/bash\n%s\n' "$2" >"$1/pre-run"; chmod 755 "$1/pre-run"; chmod 755 "$1"
}
mkhook "$tmp/h-ok" 'echo "hook argv=$1 udid=$DF_UDID state=$DF_STATE_DIR ui=$DF_IOS_UI_TARGET unit=$DF_IOS_UNIT_TARGET app=$DF_IOS_APP_ID stamp=$DF_STAMP results=$DF_RESULTS_DIR xctestrun=$DF_XCTESTRUN scratch=$DF_SCRATCH_DIR" >>"$HOOK_OUT"'
HOOK_OUT="$tmp/hook.out"; export HOOK_OUT; : >"$HOOK_OUT"
run hok DF_HOOKS_DIR="$tmp/h-ok"
if grep -q "argv=UDID-1 udid=UDID-1 state=$tmp/state-hok " "$HOOK_OUT" && grep -q "ui=ExampleUITests unit=ExampleTests app=com.example.app stamp=s " "$HOOK_OUT" && grep -q "xctestrun=.*x.xctestrun scratch=/" "$HOOK_OUT"; then ok "hook runs once per Simulator with the documented argv and environment"; else bad "hook env: $(cat "$HOOK_OUT")"; fi
! grep -q Setup "$tmp/hok.log" && grep -q -- "-only-testing ExampleUITests/AUITests" "$tmp/hok.log" && [ "$(cat "$tmp/hok.rc")" = 0 ] && ok "with DF_HOOKS_DIR the built-in set-up is off and the tests run" || bad "hok: $(cat "$tmp/hok.out")"

mkdir -p "$tmp/h-none"
run hnone DF_HOOKS_DIR="$tmp/h-none"
! grep -q Setup "$tmp/hnone.log" && [ "$(cat "$tmp/hnone.rc")" = 0 ] && ok "hooks dir without pre-run: nothing runs, tests pass" || bad "hnone"

mkhook "$tmp/h-bad" 'echo ran >>"$HOOK_OUT"'; chmod g+w "$tmp/h-bad/pre-run"; : >"$HOOK_OUT"
run hbad DF_HOOKS_DIR="$tmp/h-bad"
grep -q "writable: skipped" "$tmp/hbad.out" && [ ! -s "$HOOK_OUT" ] && [ "$(cat "$tmp/hbad.rc")" = 0 ] && ok "group-writable hook is skipped with a log line" || bad "hbad: $(cat "$tmp/hbad.out")"
mkhook "$tmp/h-bad2" 'echo ran >>"$HOOK_OUT"'; chmod o+w "$tmp/h-bad2"
run hbad2 DF_HOOKS_DIR="$tmp/h-bad2"
grep -q "writable: skipped" "$tmp/hbad2.out" && [ ! -s "$HOOK_OUT" ] && ok "world-writable hooks directory is skipped too" || bad "hbad2"

mkhook "$tmp/h-fail" 'exit 3'
run hfail DF_HOOKS_DIR="$tmp/h-fail"
grep -q "pre-run hook failed on UDID-1: Simulator down" "$tmp/hfail.out" && [ "$(cat "$tmp/hfail.rc")" != 0 ] && ! grep -q -- "-only-testing ExampleUITests" "$tmp/hfail.log" && ok "non-zero hook exit takes the Simulator out of the pool (no tests, run fails)" || bad "hfail: $(cat "$tmp/hfail.out")"

mkhook "$tmp/h-slow" 'sleep 30'
start=$SECONDS
run hslow DF_HOOKS_DIR="$tmp/h-slow" DF_HOOK_TIMEOUT=1
grep -q "pre-run hook failed" "$tmp/hslow.out" && [ $((SECONDS - start)) -lt 20 ] && ok "a hook over DF_HOOK_TIMEOUT is stopped and counts as failed" || bad "hslow ($((SECONDS - start)) s): $(cat "$tmp/hslow.out")"

# the build hook: its ARG lines go to xcodebuild's build, its ENV lines into the build's environment; a failing one fails the run
grep -q "^env nouploads=1 " "$tmp/def.log" && ok "the project's build hook sets its environment variable for the build" || bad "project build hook: $(grep '^env' "$tmp/def.log")"
mkdir -p "$tmp/h-build"; chmod 755 "$tmp/h-build"
printf '#!/bin/bash\necho "ARG -skipPackagePluginValidation"; echo "ARG FOO=bar baz"; echo "ENV HOOK_ENV_PROBE=yes"; echo "noise"\n' >"$tmp/h-build/build"; chmod 755 "$tmp/h-build/build"
run hbuild DF_HOOKS_DIR="$tmp/h-build"
grep -q "^xcodebuild build-for-testing .* -skipPackagePluginValidation FOO=bar baz" "$tmp/hbuild.log" && grep -q "extra=yes" "$tmp/hbuild.log" && [ "$(cat "$tmp/hbuild.rc")" = 0 ] \
  && ok "build hook: ARG lines reach xcodebuild, ENV lines its environment, other output ignored" || bad "hbuild: $(grep -E 'build-for|^env' "$tmp/hbuild.log")"
mkdir -p "$tmp/h-buildfail"; chmod 755 "$tmp/h-buildfail"; printf '#!/bin/bash\nexit 4\n' >"$tmp/h-buildfail/build"; chmod 755 "$tmp/h-buildfail/build"
run hbuildf DF_HOOKS_DIR="$tmp/h-buildfail"
grep -q "build hook failed (exit 4)" "$tmp/hbuildf.out" && [ "$(cat "$tmp/hbuildf.rc")" != 0 ] && ! grep -q "^xcodebuild build-for-testing" "$tmp/hbuildf.log" && ok "a failing build hook fails the run before the build" || bad "hbuildf: $(cat "$tmp/hbuildf.out")"

# the post-run hook: once, at the end, with the run's exit code; its failure never changes the verdict
mkdir -p "$tmp/h-post"; chmod 755 "$tmp/h-post"
printf '#!/bin/bash\necho "post exit=$DF_EXIT_CODE stamp=$DF_STAMP" >>"$HOOK_OUT"; exit 9\n' >"$tmp/h-post/post-run"; chmod 755 "$tmp/h-post/post-run"; : >"$HOOK_OUT"
run hpost DF_HOOKS_DIR="$tmp/h-post"
[ "$(cat "$HOOK_OUT")" = "post exit=0 stamp=s" ] && grep -q "post-run hook failed (exit 9): ignored" "$tmp/hpost.out" && [ "$(cat "$tmp/hpost.rc")" = 0 ] \
  && ok "post-run hook: runs once with DF_EXIT_CODE, a failure is only logged" || bad "hpost: $(cat "$HOOK_OUT") / $(tail -3 "$tmp/hpost.out")"

# no project settings at all: refused with a clear message, nothing run
rm -rf "$tmp/state-none"; mkdir -p "$tmp/state-none"
env PATH="$tmp/bin:$PATH" FAKE_LOG="$tmp/none.log" DF_IOS_PROJECT_ENV= IOS_POOL_SIZE=1 DERIVED_DATA="$tmp/state-none/DD" RESULTS_DIR="$tmp/state-none/r" \
  bash "$tmp/ios-pool/scripts/pool-test.sh" >"$tmp/none.out" 2>&1; rc=$?
[ "$rc" = 2 ] && grep -q "DF_IOS_PROJECT is not set" "$tmp/none.out" && [ ! -s "$tmp/none.log" ] && ok "without any project setting the run is refused (2), no xcrun or xcodebuild call" || bad "none: rc $rc $(cat "$tmp/none.out")"

# generic run, no project file: every name from the environment, the Simulator prefix is configurable
run gen DF_IOS_PROJECT_ENV= DF_IOS_PROJECT=Foo.xcodeproj DF_IOS_SCHEME=FooScheme DF_IOS_UI_TARGET=FooUITests DF_IOS_UNIT_TARGET=FooTests DF_IOS_APP_ID=com.example.foo \
  DF_IOS_PROBE_TEST=BUITests/testTwo DF_IOS_SIM_PREFIX="Foo Pool" DF_HOOKS_DIR="$tmp/no-hooks"
grep -q "pool: created Foo Pool 1" "$tmp/gen.out" && grep -q "^xcodebuild build-for-testing -project Foo.xcodeproj" "$tmp/gen.log" && ! grep -q "env nouploads=1" "$tmp/gen.log" \
  && ok "generic run: names from the environment, Simulator prefix 'Foo Pool', no project hook without the project layout" || bad "gen: $(cat "$tmp/gen.out")"

# python helpers
py=python3
out=$(DF_IOS_UNIT_TARGET=FooTests $py -c "import sys; sys.path.insert(0, '$here'); import importlib.util as u; s=u.spec_from_file_location('ps','$here/pool-schedule.py'); m=u.module_from_spec(s); s.loader.exec_module(m); print(m.UNIT_CLASS, m.UNIT_TEST)")
[ "$out" = "FooTests FooTests/all" ] && ok "pool-schedule.py: DF_IOS_UNIT_TARGET sets the unit item" || bad "schedule override: $out"
out=$($py -c "import importlib.util as u; s=u.spec_from_file_location('ps','$here/pool-schedule.py'); m=u.module_from_spec(s); s.loader.exec_module(m); print(m.UNIT_CLASS, m.UNIT_TEST)")
[ "$out" = " /all" ] && ok "pool-schedule.py: no default unit target (main refuses to run, below)" || bad "schedule default: $out"
printf "Test Case '-[FooUITests.BUITests testTwo]' passed (9.0 seconds).\nTest Case '-[ExampleUITests.AUITests testOne]' passed (4.0 seconds).\n" >"$tmp/dur.log"
DF_IOS_UI_TARGET=FooUITests $py "$here/pool-durations.py" learn "$tmp/dur.json" "$tmp/dur.log"
$py -c "import json,sys; d=json.load(open('$tmp/dur.json')); sys.exit(0 if d.get('BUITests')==9.0 and 'AUITests' not in d else 1)" && ok "pool-durations.py: DF_IOS_UI_TARGET picks the cases learned" || bad "durations override: $(cat "$tmp/dur.json")"

# tail mode: a UI run that failed before its first test started (the runner could not start) is taken back, not a failure; the Simulator
# goes down ("no test started"), its health check (shut down, booted, the probe test) brings it back, then it takes batches again
tdir="$tmp/tail-nostart"; mkdir -p "$tdir"; printf '0 AUITests/testOne 3\n' >"$tmp/plan-nostart.txt"
run nostart IOS_POOL_TAIL_DIR="$tdir" IOS_POOL_PLAN_FILE="$tmp/plan-nostart.txt" IOS_POOL_PROBE_EVERY=1 IOS_POOL_SETUP_HOOK=0 \
  FAKE_NOSTART="$tmp/nostart.once" FAKE_PROBE_SLEEP=1 &
runner=$!
seen_down=; for _ in $(seq 1 200); do
  [ "$(cat "$tdir/health-0" 2>/dev/null)" = "down no test started" ] && seen_down=1
  [ -n "$seen_down" ] && [ "$(cat "$tdir/idle-0" 2>/dev/null)" = 0 ] && [ "$(cat "$tdir/health-0")" = up ] && break
  sleep 0.1
done
: >"$tdir/done"; wait "$runner"
{ [ -n "$seen_down" ] && [ "$(cat "$tmp/nostart.rc")" = 0 ] && grep -q "did not start a test (exit 65)" "$tmp/nostart.out" \
  && grep -q "pool 1: TAKEN BACK" "$tmp/nostart.out" && ! grep -q "pool 1: FAILED" "$tmp/nostart.out" \
  && grep -q "back in the pool (its health check passed)" "$tmp/nostart.out" && grep -q "xcrun simctl shutdown UDID-1" "$tmp/nostart.log" \
  && grep -q "only-testing ExampleUITests/LaunchUITests/testLaunches" "$tmp/nostart.log"; } \
  && ok "tail: a run that started no test takes the Simulator out until its health check passes, and is no failure" \
  || { bad "tail no-start (down seen: ${seen_down:-no}, rc $(cat "$tmp/nostart.rc"))"; cat "$tmp/nostart.out" >&2; cat "$tmp/nostart.log" >&2; }

# SERVICE MODE: the argument set the pool service itself passes (ios_pool_service.py base_env(), with the example project's config), scripts and hooks installed
# root-owned beside the code (install.sh: no ../private, no project.env): the settings, the lock, the Simulator prefix and the project's own hooks
# (the pre-run wrapper of the one-time set-up, the build hook) all come through the service, nothing from a file beside the scripts.
inst="$tmp/inst"; mkdir -p "$inst/scripts" "$inst/hooks.d"
cp "$here"/pool-test.sh "$here"/df-lib.sh "$here"/ui-lock.sh "$here"/compile-cache.sh "$here"/pool-durations.py "$here"/pool-schedule.py "$here"/log-follow.py "$inst/scripts/"
cp "$here"/../hooks.d/* "$fx"/ios-hooks.d/* "$inst/hooks.d/"; chmod 755 "$inst" "$inst/hooks.d" "$inst/hooks.d/pre-run" "$inst/hooks.d/build" "$inst/hooks.d/setup-run"
cp "$fx"/ios-class-durations.json "$inst/durations-seed.json"
svcenv=()
while IFS= read -r line; do svcenv+=("$line"); done < <(DF_IOS_CONFIG="$fx/ios-project.conf.json" DF_IOS_HOME="$tmp/svc-home" DF_IOS_HOOKS_DIR="$inst/hooks.d" DF_IOS_SCRIPTS_DIR="$inst/scripts" \
  DF_IOS_DURATIONS_SEED="$inst/durations-seed.json" DF_MEM_GUARD=0 DF_LOAD_GUARD=0 SVC="$here/../service/ios_pool_service.py" python3 - <<'PY'
import importlib.util, os
spec = importlib.util.spec_from_file_location("svc", os.environ["SVC"])
svc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(svc)
for k, v in svc.base_env().items():
    print(f"{k}={v}")
PY
)
printf '%s\n' "${svcenv[@]}" >"$tmp/svcenv.txt"
{ grep -qx "DF_IOS_SIM_PREFIX=DF Pool" "$tmp/svcenv.txt" && grep -qx "DF_IOS_UI_LOCK_DIR=/Users/Shared/example-locks/ios-ui.lock" "$tmp/svcenv.txt" \
  && grep -qx "DF_IOS_PROJECT_ENV=" "$tmp/svcenv.txt" && grep -qx "DF_HOOKS_DIR=$inst/hooks.d" "$tmp/svcenv.txt" && grep -qx "DF_IOS_UPLOAD_EXCLUDE=ios/fastlane" "$tmp/svcenv.txt" \
  && grep -qx "DF_IOS_UPLOAD_PATHS=ios contracts shared/config.json texts/native" "$tmp/svcenv.txt" && grep -qx "DF_IOS_DURATIONS_SEED=$inst/durations-seed.json" "$tmp/svcenv.txt"; } \
  && ok "service: base_env carries the prefix, lock, hooks dir, durations seed, upload paths and an empty project file" || bad "service env: $(cat "$tmp/svcenv.txt")"
rm -rf "$tmp/state-svc"; mkdir -p "$tmp/state-svc"
env -i "${svcenv[@]}" PATH="$tmp/bin:/usr/bin:/bin:/usr/sbin:/sbin" FAKE_LOG="$tmp/svc.log" DF_IOS_PROJECT_DIR="$tmp/ios" DF_IOS_UI_LOCK_DIR="$tmp/lock-svc" \
  IOS_POOL_SIZE=1 IOS_POOL_WARMUP=0 IOS_COMPILE_CACHE=0 DERIVED_DATA="$tmp/state-svc/DerivedData" RESULTS_DIR="$tmp/state-svc/results" IOS_POOL_STAMP=s \
  bash "$inst/scripts/pool-test.sh" >"$tmp/svc.out" 2>&1; echo $? >"$tmp/svc.rc"
[ ! -e "$inst/private" ] && [ "$(cat "$tmp/svc.rc")" = 0 ] && ok "service: the installed scripts run with no ../private" || bad "service run: $(cat "$tmp/svc.out")"
grep -q -- "-only-testing ExampleTests/SetupTests" "$tmp/svc.log" && [ -e "$tmp/state-svc/pool-setup-UDID-1" ] && grep -q "pool: pre-run hook on 1 Simulators" "$tmp/svc.out" \
  && ok "service: the pre-run hook (one-time set-up) runs once per Simulator and leaves its marker" || bad "service pre-run hook: $(cat "$tmp/svc.out"; cat "$tmp/svc.log")"
grep -q "env nouploads=1" "$tmp/svc.log" && ok "service: the build hook's environment reaches the build" || bad "service build hook"
grep -q "^xcodebuild build-for-testing -project Example.xcodeproj -scheme Example " "$tmp/svc.log" && grep -q -- "-only-testing ExampleUITests/AUITests/testOne" "$tmp/svc.log" \
  && ok "service: project, scheme and UI target come from the service's settings" || bad "service names: $(cat "$tmp/svc.log")"
# a second run: the marker is there, the hook does nothing and no warm-up test runs again
rm -f "$tmp/svc.log"
env -i "${svcenv[@]}" PATH="$tmp/bin:/usr/bin:/bin:/usr/sbin:/sbin" FAKE_LOG="$tmp/svc.log" DF_IOS_PROJECT_DIR="$tmp/ios" DF_IOS_UI_LOCK_DIR="$tmp/lock-svc" \
  IOS_POOL_SIZE=1 IOS_POOL_WARMUP=0 IOS_COMPILE_CACHE=0 DERIVED_DATA="$tmp/state-svc/DerivedData" RESULTS_DIR="$tmp/state-svc/results" IOS_POOL_STAMP=s2 \
  bash "$inst/scripts/pool-test.sh" >"$tmp/svc2.out" 2>&1
! grep -q SetupTests "$tmp/svc.log" && grep -q "pool: pre-run hook on 1 Simulators" "$tmp/svc2.out" && ok "service: a warmed Simulator's hook returns at once (marker), the tests still run" || bad "service second run: $(cat "$tmp/svc2.out")"
# a missing required name is refused, naming it (no default hides it, no project file is read)
env -i HOME="$tmp" PATH="$tmp/bin:/usr/bin:/bin" FAKE_LOG="$tmp/svc3.log" DF_IOS_PROJECT_DIR="$tmp/ios" DF_IOS_PROJECT_ENV= DF_HOOKS_DIR="$inst/hooks.d" DF_IOS_SCHEME=S DF_IOS_UI_TARGET=U DF_IOS_UNIT_TARGET=T DF_IOS_APP_ID=a DF_IOS_PROBE_TEST=C/t \
  bash "$inst/scripts/pool-test.sh" >"$tmp/svc3.out" 2>&1; rc=$?
[ "$rc" = 2 ] && grep -q "DF_IOS_PROJECT is not set" "$tmp/svc3.out" && ok "service: a missing project name exits 2 naming the setting" || bad "service missing key (rc $rc): $(cat "$tmp/svc3.out")"
for py in pool-schedule.py pool-durations.py; do
  case $py in pool-schedule.py) args=(counts /none "x|1"); want=DF_IOS_UNIT_TARGET ;; *) args=(learn "$tmp/l.json"); want=DF_IOS_UI_TARGET ;; esac
  env -i PATH=/usr/bin:/bin python3 "$inst/scripts/$py" "${args[@]}" >"$tmp/py.out" 2>&1; rc=$?
  [ "$rc" = 2 ] && grep -q "$want is not set" "$tmp/py.out" && ok "$py: no unit/UI target given exits 2 naming $want" || bad "$py without $want (rc $rc): $(cat "$tmp/py.out")"
done

[ "$failures" -eq 0 ] && echo "pool-test: all tests passed" || { echo "$failures failure(s)" >&2; exit 1; }
