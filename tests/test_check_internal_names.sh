#!/usr/bin/env bash
# Self-test of scripts/check-internal-names.sh: strings that must trigger the gate and strings that must not.
set -u
here="$(cd "$(dirname "$0")" && pwd)"
gate="$here/../scripts/check-internal-names.sh"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
failures=0

run() { # content -> exit code of the gate on a one-file tree
  rm -rf "$tmp/t" && mkdir -p "$tmp/t" && printf '%s\n' "$1" >"$tmp/t/file.txt"
  "$gate" "$tmp/t" >/dev/null 2>&1
}
must_trigger() { run "$1" && { echo "FAIL: should trigger: $1"; failures=$((failures + 1)); } || true; }
must_pass() { run "$1" || { echo "FAIL: should pass: $1"; failures=$((failures + 1)); }; }

a="10."; must_trigger "host ${a}0.0.5"
a="172."; must_trigger "host ${a}16.1.1"
must_trigger "host ${a}31.255.1"
a="192."; must_trigger "host ${a}168.1.20"
must_trigger "udid 00112233-4455-6677-8899-aabbccddeeff"
must_trigger "udid 00008110-001A2B3C4D5E6F70"
must_trigger "serial 0123456789abcdef0123456789abcdef01234567"
must_trigger "-----BEGIN OPENSSH PRIVATE ""KEY-----"

must_pass "documentation range 192.0.2.10 and 198.51.100.7 and 203.0.113.9"
must_pass "public address 172.15.0.1 and 172.32.0.1 and 11.0.0.1"
must_pass "version 1.10.2.3 and 110.1.2.3"
must_pass "Run the pool on your own machines."
must_pass "short hex deadbeef and uuid-like words"

# The allowlist: an entry lets one pattern through in one path.
rm -rf "$tmp/t" && mkdir -p "$tmp/t" && printf '%s\n' 'link https://vendor.example/' >"$tmp/t/README.md"
printf '%s\n' 'README.md:https://vendor\.example/' >"$tmp/allow"
printf '%s\n' 'vendor\.example' >"$tmp/pat"
if ! DF_NAME_PATTERNS="$tmp/pat" DF_NAME_ALLOW="$tmp/allow" "$gate" "$tmp/t" >/dev/null 2>&1; then echo "FAIL: allowlist"; failures=$((failures + 1)); fi
if DF_NAME_PATTERNS="$tmp/pat" "$gate" "$tmp/t" >/dev/null 2>&1; then echo "FAIL: extra patterns"; failures=$((failures + 1)); fi

# Your own names, from an extra patterns file (the public list has none).
printf '%s\n' 'examplehost' 'corp\.example' >"$tmp/own"
rm -rf "$tmp/t" && mkdir -p "$tmp/t" && printf '%s\n' 'ssh examplehost.corp.example' >"$tmp/t/file.txt"
if "$gate" "$tmp/t" >/dev/null 2>&1; then :; else echo "FAIL: the public list must not know your names"; failures=$((failures + 1)); fi
if DF_NAME_PATTERNS="$tmp/own" "$gate" "$tmp/t" >/dev/null 2>&1; then echo "FAIL: your own names should trigger"; failures=$((failures + 1)); fi

# The output names file:line.
printf '%s\n' 'x' 'y 10.1.2.3' >"$tmp/t/README.md"
out=$("$gate" "$tmp/t" 2>&1 || true)
case "$out" in README.md:2:*) ;; *) echo "FAIL: output format: $out"; failures=$((failures + 1)) ;; esac

[ "$failures" = 0 ] && echo "test_check_internal_names: ok"
exit "$failures"
