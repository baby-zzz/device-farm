#!/usr/bin/env bash
# Tests df-ios-client.sh driven only by DF_* variables (no project names): configuration, the content key over DF_PATHS with
# DF_EXPAND / DF_EXCLUDE, the config file, the gate and the exit codes. A fake curl is put on PATH.
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
client=${DF_CLIENT:-$here/../ios-pool/client/df-ios-client.sh}
unset GIT_DIR GIT_INDEX_FILE GIT_WORK_TREE GIT_PREFIX GIT_COMMON_DIR GIT_OBJECT_DIRECTORY
for v in $(env | sed -n 's/^\(DF_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
failures=0
ok() { echo "  ok   $1"; }
bad() { echo "  FAIL $1" >&2; failures=$((failures + 1)); }
g() { git -c user.name=t -c user.email=t@t -c init.defaultBranch=main "$@"; }
g init -q "$tmp/repo"; cd "$tmp/repo" || exit 1
mkdir -p app/Sources app/shots shared docs; echo a >app/Sources/a.txt; echo s >app/shots/s.png; echo c >shared/c.txt; echo d >docs/d.txt
g add -A; g commit -qm one
echo k >"$tmp/key"; mkdir -p "$tmp/bin" "$tmp/fake"
cat >"$tmp/bin/curl" <<'SH'
#!/usr/bin/env bash
url= data=
while [ $# -gt 0 ]; do case $1 in --data-binary) data=$2; shift ;; -X|-H|--max-time|--connect-timeout|--cacert|-o) shift ;; -*) ;; *) url=$1 ;; esac; shift; done
host=${url#*://}; host=${host%%/*}; path=/${url#*://*/}
echo "$host $path" >>"$DF_FAKE/requests"
[ -n "$data" ] && tar -tzf "${data#@}" >"$DF_FAKE/uploaded" 2>/dev/null
[ -e "$DF_FAKE/down" ] && exit 7
case ${path%%\?*} in
  /v1/results/*) echo "{\"state\": \"$(cat "$DF_FAKE/state" 2>/dev/null || echo passed)\", \"id\": \"0123456789ab\"}" ;;
  /v1/uploads) echo '{"id": "0123456789ab", "status": "queued"}' ;;
  /v1/runs/0123456789ab) echo "{\"status\": \"$(cat "$DF_FAKE/final" 2>/dev/null || echo passed)\"}" ;;
  *) echo '{"error": "not-found"}' ;;
esac
SH
chmod +x "$tmp/bin/curl"
export DF_FAKE="$tmp/fake" PATH="$tmp/bin:$PATH" DF_POLL=0
reset() { rm -f "$tmp"/fake/*; }
c() { bash "$client" "$@"; }

c lookup HEAD >/dev/null 2>"$tmp/err"; code=$?
[ "$code" -eq 4 ] && grep -q 'DF_URL is not set' "$tmp/err" && ok "without DF_URL a command is refused (exit 4)" || bad "no DF_URL: $code"
export DF_URL=https://pool.example.com DF_KEY_FILE="$tmp/nokey" DF_PATHS="app shared"
[ "$(c lookup HEAD)" = "unavailable|" ] && ok "without a key file lookup is unavailable" || bad "lookup no key"
c post-commit && c gate HEAD HEAD~0 && c gate-quick HEAD && ok "post-commit and the gates are off without a key" || bad "off without key"
export DF_KEY_FILE="$tmp/key"

base=$(c key HEAD)
echo b >app/shots/s.png; g commit -qam shots
[ "$(c key HEAD)" != "$base" ] && ok "a change in a DF_EXPAND entry changes the key" || bad "expand key"
[ "$(DF_EXCLUDE=app/shots c key HEAD)" = "$(DF_EXCLUDE=app/shots c key HEAD~1)" ] && ok "DF_EXCLUDE leaves an entry out of the key" || bad "exclude key"
echo b >docs/d.txt; g commit -qam docs; [ "$(c key HEAD)" = "$(c key HEAD~1)" ] && ok "a path outside DF_PATHS keeps the key" || bad "outside key"
echo b >shared/c.txt; g commit -qam shared; [ "$(c key HEAD)" != "$(c key HEAD~1)" ] && ok "a plain DF_PATHS entry changes the key" || bad "plain key"
[ "$(DF_KEY_TAG=other c key HEAD)" != "$(c key HEAD)" ] && ok "DF_KEY_TAG changes the key" || bad "tag"
# shellcheck disable=SC1007  # an empty DF_EXPAND on purpose
[ "$(DF_EXPAND= c key HEAD)" != "$(c key HEAD)" ] && ok "an empty DF_EXPAND hashes the paths whole" || bad "empty expand"

reset; [ "$(c lookup HEAD)" = "passed|0123456789ab" ] && ok "lookup reads state and id" || bad "lookup"
reset; touch "$tmp/fake/down"; [ "$(c lookup HEAD)" = "unavailable|" ] && ok "an unreachable service is unavailable" || bad "down"
reset; c gate HEAD >/dev/null 2>"$tmp/err"; [ $? -eq 0 ] && grep -q ': passed' "$tmp/err" && ok "gate passes when the content passed" || bad "gate passed"
reset; touch "$tmp/fake/down"; c gate HEAD >/dev/null 2>"$tmp/err"; [ $? -eq 0 ] && grep -q unavailable "$tmp/err" && ok "gate with the service down passes with a warning" || bad "gate down"
reset; c gate HEAD HEAD >/dev/null 2>&1; [ ! -e "$tmp/fake/requests" ] && ok "gate sends nothing when DF_PATHS did not change" || bad "gate unchanged"

reset; echo none >"$tmp/fake/state"; echo failed >"$tmp/fake/final"
c gate HEAD >/dev/null 2>"$tmp/err"; code=$?
[ "$code" -eq 1 ] && grep -q 'failed once' "$tmp/err" && grep -q 'FAILED twice' "$tmp/err" && [ "$(grep -c '/v1/uploads' "$tmp/fake/requests")" -eq 2 ] \
  && ok "a failing run is repeated once, then the gate blocks (1)" || bad "gate failing ($code)"
reset; echo none >"$tmp/fake/state"; echo running >"$tmp/fake/final"
DF_WAIT=0 c gate-quick HEAD >/dev/null 2>&1; [ $? -eq 3 ] && ok "gate-quick exits 3 when the wait ran out" || bad "gate-quick"
reset; echo none >"$tmp/fake/state"; DF_EXCLUDE=app/shots c upload HEAD >/dev/null 2>&1
grep -q '^app/Sources/a.txt' "$tmp/fake/uploaded" && grep -q '^shared/c.txt' "$tmp/fake/uploaded" && ! grep -q 'shots' "$tmp/fake/uploaded" \
  && ok "upload sends DF_PATHS without DF_EXCLUDE" || bad "upload tree: $(cat "$tmp/fake/uploaded" 2>&1)"
reset; echo none >"$tmp/fake/state"; DF_COVERAGE=NO DF_SKIP=A/b c upload HEAD >/dev/null 2>&1
grep -q '/v1/uploads?coverage=NO&skip=A/b' "$tmp/fake/requests" && ok "DF_COVERAGE and DF_SKIP go into the request" || bad "query"
reset; echo none >"$tmp/fake/state"; c post-commit >"$tmp/out" 2>&1; [ -f .git/df-ios-last-run ] && ok "post-commit remembers its run in DF_STATE_FILE" || bad "state file"
# git-lfs must not expand pointers into the upload: a failing smudge filter is never run
printf '*.lfs filter=lfs diff=lfs merge=lfs -text\n' >.gitattributes; echo ptr >shared/p.lfs; g add -A; g commit -qm lfs
git config filter.lfs.smudge 'false'; git config filter.lfs.required true
reset; echo none >"$tmp/fake/state"; c upload HEAD >/dev/null 2>&1; [ -s "$tmp/fake/uploaded" ] && ok "upload does not run the LFS smudge filter" || bad "lfs"

printf '# config\nDF_LABEL="from-file"\nDF_URL=https://other.example.com\nnot a setting\n' >"$tmp/df.conf"
reset; DF_CLIENT_CONFIG="$tmp/df.conf" c lookup HEAD >/dev/null 2>&1
grep -q '^pool.example.com ' "$tmp/fake/requests" && ok "the environment wins over the config file" || bad "env vs file"
reset; (unset DF_URL; DF_CLIENT_CONFIG="$tmp/df.conf" c lookup HEAD >/dev/null 2>&1); grep -q '^other.example.com' "$tmp/fake/requests" && ok "a config file supplies DF_URL" || bad "file url"
out=$(DF_CLIENT_CONFIG="$tmp/df.conf" DF_KEY_FILE="$tmp/nokey" c gate HEAD 2>&1 >/dev/null); grep -q '^from-file: no API key' <<<"$out" && ok "DF_LABEL (from the file) prefixes messages" || bad "label: $out"
DF_CLIENT_CONFIG="$tmp/missing" c key >/dev/null 2>&1; [ $? -eq 4 ] && ok "an unreadable DF_CLIENT_CONFIG is refused (4)" || bad "config missing"

[ "$failures" -eq 0 ] && echo "df-ios-client: all tests passed" || { echo "$failures failure(s)" >&2; exit 1; }
