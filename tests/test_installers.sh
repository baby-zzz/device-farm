#!/usr/bin/env bash
# Tests of the shell scripts of android-pool/, ios-pool/ and pixel-avf/host/. They never install anything: they check the syntax, --help and
# the refusal of unknown options and missing files. The installers are never run for real here.
set -u
here="$(cd "$(dirname "$0")" && pwd)"
root="$(cd "$here/.." && pwd)"
fail=0
check() { # check <description> <command...>
  local d=$1; shift
  if "$@"; then echo "ok   $d"; else echo "FAIL $d"; fail=1; fi
}

scripts=("$root/android-pool/install-macos.sh" "$root/android-pool/install-linux.sh" "$root/pixel-avf/host/avf-watchdog.sh")
for s in "${scripts[@]}"; do
  check "bash -n $(basename "$s")" bash -n "$s"
  check "$(basename "$s") is executable" test -x "$s"
done

for name in install-macos.sh install-linux.sh; do
  s="$root/android-pool/$name"
  out=$(bash "$s" --help 2>&1); rc=$?
  check "$name --help exits 0" test "$rc" -eq 0
  check "$name --help prints usage" grep -q '^usage:' <<<"$out"
  check "$name --help names --defaults and --config" bash -c 'grep -q -- --defaults <<<"$1" && grep -q -- --config <<<"$1"' _ "$out"

  out=$(bash "$s" --no-such-option 2>&1); rc=$?
  check "$name refuses an unknown option (exit 2)" test "$rc" -eq 2
  check "$name names the unknown option" grep -q 'unknown option --no-such-option' <<<"$out"

  out=$(bash "$s" --defaults /no/such/file 2>&1); rc=$?
  check "$name refuses a missing --defaults file (exit 2)" test "$rc" -eq 2

  check "$name --help names --favicon" bash -c 'grep -q -- --favicon <<<"$1"' _ "$(bash "$s" --help 2>&1)"
  out=$(bash "$s" --favicon /no/such/icon.png 2>&1); rc=$?
  check "$name refuses a missing --favicon file (exit 2)" test "$rc" -eq 2
  check "$name names the --favicon option" grep -q -- '--favicon' <<<"$out"
done

# The iOS installers: install-macos.sh takes options like the Android one; install-device-worker.sh takes plan|apply|remove first.
ios_scripts=("$root/ios-pool/install-macos.sh" "$root/ios-pool/install-device-worker.sh")
for s in "${ios_scripts[@]}"; do
  check "bash -n $(basename "$s")" bash -n "$s"
  check "$(basename "$s") is executable" test -x "$s"
done
s="$root/ios-pool/install-macos.sh"
out=$(bash "$s" --help 2>&1); rc=$?
check "ios install-macos.sh --help exits 0" test "$rc" -eq 0
check "ios install-macos.sh --help prints usage" grep -q '^usage:' <<<"$out"
check "ios install-macos.sh --help names --defaults, --config and --dispatch" bash -c 'grep -q -- --defaults <<<"$1" && grep -q -- --config <<<"$1" && grep -q -- --dispatch <<<"$1"' _ "$out"
out=$(bash "$s" --no-such-option 2>&1); rc=$?
check "ios install-macos.sh refuses an unknown option (exit 2)" test "$rc" -eq 2
check "ios install-macos.sh names the unknown option" grep -q 'unknown option --no-such-option' <<<"$out"
out=$(bash "$s" --defaults /no/such/file 2>&1); rc=$?
check "ios install-macos.sh refuses a missing --defaults file (exit 2)" test "$rc" -eq 2
check "ios install-macos.sh --help names --favicon" bash -c 'grep -q -- --favicon <<<"$1"' _ "$(bash "$s" --help 2>&1)"
out=$(bash "$s" --favicon /no/such/icon.png 2>&1); rc=$?
check "ios install-macos.sh refuses a missing --favicon file (exit 2)" test "$rc" -eq 2
s="$root/ios-pool/install-device-worker.sh"
out=$(bash "$s" --help 2>&1); rc=$?
check "install-device-worker.sh --help exits 0" test "$rc" -eq 0
check "install-device-worker.sh --help prints usage" grep -q '^usage:' <<<"$out"
check "install-device-worker.sh --help names plan|apply|remove and --udid" bash -c 'grep -q "plan|apply|remove" <<<"$1" && grep -q -- --udid <<<"$1"' _ "$out"
out=$(bash "$s" plan --no-such-option 2>&1); rc=$?
check "install-device-worker.sh refuses an unknown option (exit 2)" test "$rc" -eq 2
check "install-device-worker.sh names the unknown option" grep -q 'unknown option --no-such-option' <<<"$out"
out=$(bash "$s" 2>&1); rc=$?
check "install-device-worker.sh refuses a missing action (exit 2)" test "$rc" -eq 2
out=$(bash "$s" bogus 2>&1); rc=$?
check "install-device-worker.sh refuses an unknown action (exit 2)" test "$rc" -eq 2
out=$(bash "$s" plan --defaults /no/such/file 2>&1); rc=$?
check "install-device-worker.sh refuses a missing --defaults file (exit 2)" test "$rc" -eq 2
# A defaults file with an unusable name is refused before anything is changed.
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
printf 'ACCOUNT=../evil\n' >"$tmp/bad.defaults"
out=$(bash "$root/android-pool/install-linux.sh" --defaults "$tmp/bad.defaults" 2>&1); rc=$?
check "install-linux.sh refuses an unusable ACCOUNT (exit 2)" test "$rc" -eq 2
out=$(bash "$root/ios-pool/install-macos.sh" --defaults "$tmp/bad.defaults" 2>&1); rc=$?
check "ios install-macos.sh refuses an unusable ACCOUNT (exit 2)" test "$rc" -eq 2

# A --favicon with an extension that is no image type is refused before anything is changed.
printf 'x' >"$tmp/icon.txt"
for s in "$root/android-pool/install-macos.sh" "$root/android-pool/install-linux.sh" "$root/ios-pool/install-macos.sh"; do
  out=$(bash "$s" --favicon "$tmp/icon.txt" 2>&1); rc=$?
  check "$(basename "$(dirname "$s")")/$(basename "$s") refuses a --favicon that is no image type (exit 2)" test "$rc" -eq 2
done

# The installers hold no project names: every project value comes from --defaults.
check "no internal default account in the installers" bash -c '! grep -n "_b[z]ci\|/opt/b[z]-\|/var/b[z]ci" "$@"' _ "${scripts[@]}" "${ios_scripts[@]}"

# The watchdog has no built-in addresses: it stops when a setting is missing.
out=$(env -u DF_AVF_ADDR -u DF_AVF_HEALTH -u DF_AVF_ADB -u DF_AVF_STATE bash "$root/pixel-avf/host/avf-watchdog.sh" 2>&1); rc=$?
check "avf-watchdog.sh stops without DF_AVF_ADB (exit non-zero)" test "$rc" -ne 0
check "avf-watchdog.sh names the missing setting" grep -q 'DF_AVF_ADB' <<<"$out"

# The example plist and the nginx example hold documentation addresses only.
check "plist example uses documentation addresses" bash -c '! grep -E "(^|[^0-9.])(10|192\.168|172\.(1[6-9]|2[0-9]|3[01]))\." "$1"' _ "$root/pixel-avf/host/org.device-farm.avf-watchdog.plist.example"

exit "$fail"
