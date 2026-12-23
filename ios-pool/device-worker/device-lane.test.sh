#!/bin/bash
# Tests of the device lane's shell parts: device-test.sh against a fake xcodebuild (arguments, per-test lines, exit codes, "the phone
# could not run it" = 77), the LaunchAgent template and the install script's syntax. The service's Python tests are
# tests/test_ios_pool.py. Run: bash ios-pool/device-worker/device-lane.test.sh
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
fail=0
check() { if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1: expected [$2] got [$3]"; fail=1; fi; }
has() { if grep -qF -- "$2" "$3"; then echo "ok   $1"; else echo "FAIL $1: [$2] not in $3"; sed 's/^/    /' "$3"; fail=1; fi; }

mkdir -p "$tmp/bin" "$tmp/ios"
cat >"$tmp/bin/xcodebuild" <<'SH'
#!/bin/bash
echo "$@" >"$FAKE_DIR/args"
cat "$FAKE_DIR/output"
exit "$(cat "$FAKE_DIR/code")"
SH
chmod +x "$tmp/bin/xcodebuild"
settings=$'EXAMPLE_CODE_SIGN_STYLE=Manual\nEXAMPLE_APP_PROFILE=Test Device - app\nEXAMPLE_TESTS_PROFILE=Test Device - tests'
run() { # <code> <output file content>: runs device-test.sh in $tmp/ios, returns its exit code, its output in $tmp/out
  mkdir -p "$tmp/fake"; echo "$1" >"$tmp/fake/code"; printf '%b' "$2" >"$tmp/fake/output"
  rm -rf "$tmp/results"
  ( cd "$tmp/ios" && PATH="$tmp/bin:$PATH" FAKE_DIR="$tmp/fake" DEVICE_UDID=UDID-1 RESULTS_DIR="$tmp/results" DERIVED_DATA="$tmp/dd" DF_IOS_DEVICE_STAMP=s1 \
      DF_IOS_DEVICE_CLASSES="MonitorUITests PlaybackUITests" DF_IOS_DEVICE_SKIP="MonitorUITests/testSlow" IOS_COVERAGE=NO \
      DF_IOS_PROJECT=Example.xcodeproj DF_IOS_SCHEME=Example DF_IOS_UI_TARGET=ExampleUITests DF_IOS_DEVICE_TEAM=TEAM123456 \
      DF_IOS_DEVICE_BUILD_SETTINGS="$settings" bash "$here/device-test.sh" >"$tmp/out" 2>&1 )
}

PASS="Test Case '-[ExampleUITests.MonitorUITests testA]' passed (2.5 seconds).\nTest Case '-[ExampleUITests.PlaybackUITests testB]' passed (3.0 seconds).\n\t Executed 2 tests, with 0 failures (0 unexpected) in 5.5 (5.6) seconds\n"
run 0 "$PASS"; code=$?
check "a passing run exits 0" 0 "$code"
has "per-test lines carry the device prefix" "device: ✔ MonitorUITests/testA 2.5 s" "$tmp/out"
has "the verdict says passed" "device: passed: Executed 2 tests" "$tmp/out"
has "the destination is the phone" "-destination id=UDID-1" "$tmp/fake/args"
has "only the labelled classes" "-only-testing:ExampleUITests/MonitorUITests -only-testing:ExampleUITests/PlaybackUITests" "$tmp/fake/args"
has "skips" "-skip-testing:ExampleUITests/MonitorUITests/testSlow" "$tmp/fake/args"
has "manual signing through the configured settings" "EXAMPLE_CODE_SIGN_STYLE=Manual" "$tmp/fake/args"
has "the app profile" "EXAMPLE_APP_PROFILE=Test Device - app" "$tmp/fake/args"
has "the team" "DEVELOPMENT_TEAM=TEAM123456" "$tmp/fake/args"
has "the tests profile" "EXAMPLE_TESTS_PROFILE=Test Device - tests" "$tmp/fake/args"
has "a retry by default" "-retry-tests-on-failure -test-iterations 2" "$tmp/fake/args"
has "its own result bundle" "-resultBundlePath $tmp/results/TestResults-s1-device.xcresult" "$tmp/fake/args"
has "no coverage unless asked" "-enableCodeCoverage NO" "$tmp/fake/args"

FAILED="Test Case '-[ExampleUITests.MonitorUITests testA]' failed (2.5 seconds).\n\t Executed 1 test, with 1 failure (1 unexpected) in 2.5 (2.6) seconds\n"
run 65 "$FAILED"; code=$?
check "a failing test exits 1" 1 "$code"
has "its line says failed" "device: ✘ MonitorUITests/testA 2.5 s" "$tmp/out"

# the phone itself could not run it: no test finished and the log has the reason
run 70 "xcodebuild: error: Unable to find a destination matching the provided destination specifier\n  { id:UDID-1 } is not available because the device is locked\n"; code=$?
check "a phone that could not run anything exits 77" 77 "$code"
has "and says why" "device: unavailable:" "$tmp/out"
# the device account's signing identity is missing or unusable (its keychain locked after a reboot)
run 65 "/x/Example.xcodeproj: error: No signing certificate \"iOS Development\" found: No \"iOS Development\" signing certificate matching team ID \"TEAM123456\" with a private key was found. (in target 'Example' from project 'Example')\nTesting cancelled because the build failed.\n** TEST FAILED **\n"; code=$?
check "a missing signing certificate exits 77" 77 "$code"
# the same words after tests ran are a failure (the phone dropped out mid-run is not replayed by the script)
run 65 "Test Case '-[ExampleUITests.MonitorUITests testA]' passed (2.5 seconds).\ndevice is locked\n"; code=$?
check "reason words after a test ran stay a failure" 1 "$code"
# a build error is a failure, not the phone's
run 65 "error: Cannot find 'Foo' in scope\n** TEST FAILED **\n"; code=$?
check "a build error exits 1" 1 "$code"

# the LaunchAgent template renders to a valid plist, in the GUI session, loopback only
sed -e "s|@PYTHON@|/usr/bin/python3|g" -e "s|@CODE@|/opt/device-farm-ios-pool|g" -e "s|@HOME@|/Users/dfdevice|g" -e "s|@STATE@|/Users/dfdevice/Library/Application Support/device-farm-ios-worker|g" \
  -e "s|@PORT@|8445|g" -e "s|@LISTEN@|192.0.2.10|g" -e "s|@LABEL@|org.device-farm.ios-device-worker.pro|g" -e "s|@UDID@|FAKE-UDID-0001|g" -e "s|@METRICS@|/opt/node-exporter/textfile/df_ios_pool.prom|g" "$here/device-worker.plist.template" >"$tmp/agent.plist"
if command -v plutil >/dev/null; then plutil -lint "$tmp/agent.plist" >/dev/null; check "the LaunchAgent plist is valid" 0 $?; fi
check "no placeholder is left" 0 "$(grep -c '@[A-Z]*@' "$tmp/agent.plist")"
has "it listens on the --listen address" "192.0.2.10:8445" "$tmp/agent.plist"
has "it is limited to the GUI session" "<key>LimitLoadToSessionType</key><string>Aqua</string>" "$tmp/agent.plist"
has "it has its own label" "<key>Label</key><string>org.device-farm.ios-device-worker.pro</string>" "$tmp/agent.plist"
has "it is the device worker" "<key>DF_IOS_DEVICE</key><string>1</string>" "$tmp/agent.plist"
# the Xcode names come from the environment (DF_IOS_*): no project's names are built in
run 0 "$PASS"; has "the configured scheme" "-project Example.xcodeproj -scheme Example" "$tmp/fake/args"
mkdir -p "$tmp/fake"; echo 0 >"$tmp/fake/code"; printf '%b' "$PASS" >"$tmp/fake/output"
( cd "$tmp/ios" && PATH="$tmp/bin:$PATH" FAKE_DIR="$tmp/fake" DEVICE_UDID=UDID-1 RESULTS_DIR="$tmp/results2" DERIVED_DATA="$tmp/dd" DF_IOS_DEVICE_STAMP=s2 DF_IOS_PROJECT=Other.xcodeproj DF_IOS_SCHEME=Other \
    DF_IOS_UI_TARGET=OtherUITests DF_IOS_DEVICE_CLASSES="AUITests" bash "$here/device-test.sh" >"$tmp/out2" 2>&1 )
has "configured project and scheme" "-project Other.xcodeproj -scheme Other" "$tmp/fake/args"
has "configured UI target" "-only-testing:OtherUITests/AUITests" "$tmp/fake/args"
bash -n "$here/device-test.sh"; check "device-test.sh parses" 0 $?
# the installers' checks (the phone's UDID is required, a bad --name is refused) are in tests/test_installers.sh with the installers
exit $fail
