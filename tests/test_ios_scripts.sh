#!/usr/bin/env bash
# Runs the shell tests of the iOS pool (they sit beside the code they test): the scripts' tests and the device lane's. They use fake xcrun and
# xcodebuild commands, never a Simulator or a phone. Run from anywhere: bash tests/test_ios_scripts.sh
set -u
root=$(cd "$(dirname "$0")/.." && pwd)
failed=0
for t in "$root"/ios-pool/scripts/*.test.sh "$root"/ios-pool/device-worker/*.test.sh; do
  echo "== ${t#"$root"/}"
  bash "$t" || { echo "FAILED: ${t#"$root"/}" >&2; failed=$((failed + 1)); }
done
[ "$failed" -eq 0 ] && echo "ios scripts: all tests passed" || { echo "$failed iOS script test file(s) failed" >&2; exit 1; }
