#!/bin/bash
# Builds the app and the UI tests for the attached iPhone and runs whole UI test classes on it: the device worker's job
# (ios_pool_service.py with DF_IOS_DEVICE=1; README "Device lane"). Installed root-owned beside the service; the service starts it
# with the tree the coordinator sent as the working directory (the project directory, `work_subdir`) and these variables:
#   DEVICE_UDID                 the phone
#   DF_IOS_DEVICE_CLASSES       space-separated UI test classes (whole classes)
#   DF_IOS_DEVICE_SKIP          space-separated Class/test names to skip
#   DF_IOS_DEVICE_STAMP         the run's name (log and result bundle)
#   RESULTS_DIR, DERIVED_DATA   where the result bundle and the build go (DerivedData stays between runs: the incremental build)
#   IOS_COVERAGE                YES|NO, code coverage in the result bundle
#   DF_IOS_DEVICE_TEAM          the Apple team id (DEVELOPMENT_TEAM is set when it is not empty)
#   DF_IOS_DEVICE_BUILD_SETTINGS   extra xcodebuild settings, one NAME=VALUE per line (the service fills in the profile names: config `device_build_settings`)
#   DF_IOS_PROJECT, DF_IOS_SCHEME, DF_IOS_UI_TARGET   the Xcode project, scheme and UI test target (required: no project's names are built in)
#   IOS_POOL_RETRIES            a failing test is run again this many times (default 1, like pool-test.sh)
# Signing is the project's: a project that selects manual signing and its profiles with build settings of its own (so that Simulator builds
# keep Automatic) gets them from `device_build_settings`, passed only here. The signing identity is whatever "Apple Development" the
# account's login keychain holds.
# Prints one line per finished test ("device: ✔ Class/test 12.3 s", the format the pool's memo and log readers know) and a verdict.
# Exit: 0 passed, 1 tests failed or the build failed, 77 the phone (or its signing) could not run it at all: no test ran and the log has
# the phone's reason (locked, not connected, not paired, a profile or certificate that expired). The coordinator then runs the classes on
# the Simulators.
set -uo pipefail
udid=${DEVICE_UDID:?DEVICE_UDID}
results=${RESULTS_DIR:?RESULTS_DIR}
derived=${DERIVED_DATA:?DERIVED_DATA}
stamp=${DF_IOS_DEVICE_STAMP:-$(date +%Y%m%d-%H%M%S)}
here=$(cd "$(dirname "$0")" && pwd)
follow="$here/log-follow.py"
[ -f "$follow" ] || follow="$here/scripts/log-follow.py"
[ -f "$follow" ] || follow="$here/../scripts/log-follow.py"  # a checkout: ios-pool/device-worker/ beside ios-pool/scripts/
project=${DF_IOS_PROJECT:?DF_IOS_PROJECT}; scheme=${DF_IOS_SCHEME:?DF_IOS_SCHEME}; ui_target=${DF_IOS_UI_TARGET:?DF_IOS_UI_TARGET}
mkdir -p "$results" "$derived"

only=()
for c in ${DF_IOS_DEVICE_CLASSES:?DF_IOS_DEVICE_CLASSES}; do only+=("-only-testing:$ui_target/$c"); done
skip=()
for t in ${DF_IOS_DEVICE_SKIP:-}; do skip+=("-skip-testing:$ui_target/$t"); done
settings=()
[ -z "${DF_IOS_DEVICE_TEAM:-}" ] || settings+=("DEVELOPMENT_TEAM=$DF_IOS_DEVICE_TEAM")
while IFS= read -r line; do [ -z "$line" ] || settings+=("$line"); done <<<"${DF_IOS_DEVICE_BUILD_SETTINGS:-}"
retry=()
[ "${IOS_POOL_RETRIES:-1}" -ge 1 ] && retry=(-retry-tests-on-failure -test-iterations "$((${IOS_POOL_RETRIES:-1} + 1))")

log="$results/device-run-$stamp.log"
status="$results/device-run-$stamp.status"
python3 "$follow" "$log" "device: " "$status" --tests &
follower=$!
started=$SECONDS
xcodebuild test \
  -project "$project" -scheme "$scheme" \
  -destination "id=$udid" \
  -derivedDataPath "$derived" \
  -resultBundlePath "$results/TestResults-$stamp-device.xcresult" \
  -parallel-testing-enabled NO -collect-test-diagnostics never \
  -enableCodeCoverage "${IOS_COVERAGE:-NO}" \
  -onlyUsePackageVersionsFromResolvedFile \
  CODE_SIGN_IDENTITY="Apple Development" ${settings[@]+"${settings[@]}"} \
  ${retry[@]+"${retry[@]}"} "${only[@]}" ${skip[@]+"${skip[@]}"} >"$log" 2>&1
rc=$?
echo "$rc" >"$status"
wait "$follower" 2>/dev/null

# The phone could not run it at all: no test finished and the log names a device or signing reason. Not a test failure.
infra='is not available because|Unable to find a destination|device is locked|passcode protected|is not connected|not paired|Failed to prepare device|Could not find developer disk|Timed out waiting for|No profile (for|matching)|No provisioning profile|profile .*(expired|is not valid)|certificate .*(expired|revoked)|code signing identity|No signing certificate|CoreDeviceError|Failed to start remote service|Unable to install'
if [ "$rc" -ne 0 ] && ! grep -aqE "Test Case '.*' (passed|failed)" "$log" && grep -aqE "$infra" "$log"; then
  echo "device: unavailable: $(grep -aE "$infra" "$log" | head -n 1 | sed -E 's/^[[:space:]]+//' | cut -c1-200)"
  exit 77
fi
summary=$(grep -aE "Executed [0-9]+ tests?," "$log" | tail -n 1 | sed -E 's/^[[:space:]]*//')
echo "device: $([ "$rc" -eq 0 ] && echo passed || echo FAILED): ${summary:-no test summary} ($((SECONDS - started)) s on $udid)"
[ -d "$results/TestResults-$stamp-device.xcresult" ] && echo "device: bundle $results/TestResults-$stamp-device.xcresult"
[ "$rc" -eq 0 ] && exit 0
exit 1
