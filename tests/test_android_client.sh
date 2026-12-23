#!/usr/bin/env bash
# Tests df-android-client.sh driven only by DF_* variables (no project names): configuration, the content key over DF_PATHS, the
# fallback address, the config file, smoke kinds and the exit codes. A fake curl is put on PATH.
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
client=${DF_CLIENT:-$here/../android-pool/client/df-android-client.sh}
unset GIT_DIR GIT_INDEX_FILE GIT_WORK_TREE GIT_PREFIX GIT_COMMON_DIR GIT_OBJECT_DIRECTORY
for v in $(env | sed -n 's/^\(DF_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
failures=0
ok() { echo "  ok   $1"; }
bad() { echo "  FAIL $1" >&2; failures=$((failures + 1)); }
g() { git -c user.name=t -c user.email=t@t -c init.defaultBranch=main "$@"; }
g init -q "$tmp/repo"; cd "$tmp/repo" || exit 1
mkdir -p src docs; echo a >src/a.txt; echo d >docs/d.txt; g add -A; g commit -qm one
head=$(git rev-parse HEAD)
echo k >"$tmp/key"; mkdir -p "$tmp/bin" "$tmp/fake/res/results/junit"; echo '<testsuite/>' >"$tmp/fake/res/results/junit/T.xml"
cat >"$tmp/bin/curl" <<'SH'
#!/usr/bin/env bash
url= out=
while [ $# -gt 0 ]; do case $1 in -o) out=$2; shift ;; -X|-H|--max-time|--connect-timeout|--cacert|--data|--data-binary|-D) shift ;; -*) ;; *) url=$1 ;; esac; shift; done
host=${url#*://}; host=${host%%/*}; path=/${url#*://*/}; path=${path%%\?*}
echo "$host $path" >>"$DF_FAKE/requests"
[ -n "$out" ] && [ "${path##*/}" != results ] && exec >"$out"
[ -e "$DF_FAKE/down-$host" ] && exit 7
case $path in
  /v1/health) echo '{"ok": true}' ;;
  /v1/results/*) echo '{"state": "passed", "id": "0123456789ab"}' ;;
  /v1/smoke) echo '{"id": "0123456789ab", "status": "queued"}' ;;
  /v1/runs) echo '{"id": "0123456789ab", "status": "passed"}' ;;
  /v1/runs/0123456789ab) echo '{"status": "passed"}' ;;
  /v1/runs/0123456789ab/log) printf 'x\n' ;;
  /v1/runs/0123456789ab/results) tar -czf "$out" -C "$DF_FAKE/res" results ;;
  *) echo '{"error": "not-found"}'; exit 22 ;;
esac
SH
chmod +x "$tmp/bin/curl"
export DF_FAKE="$tmp/fake" PATH="$tmp/bin:$PATH" DF_POLL=0
reset() { rm -f "$tmp"/fake/requests "$tmp"/fake/down-*; }
c() { bash "$client" "$@"; }

c lookup HEAD >/dev/null 2>"$tmp/err"; code=$?
[ "$code" -eq 4 ] && grep -q 'DF_URL is not set' "$tmp/err" && ok "without DF_URL a command is refused (exit 4)" || bad "no DF_URL: $code"
export DF_URL=https://pool.example.com DF_KEY_FILE="$tmp/nokey"
[ "$(c lookup HEAD)" = "unavailable|" ] && ok "without a key file lookup is unavailable" || bad "lookup no key"
c post-commit && c gate HEAD HEAD && ok "post-commit and gate are off without a key" || bad "off without key"
c run "$head" "$tmp/j" >/dev/null 2>&1; [ $? -eq 3 ] && ok "run without a key: no verdict (3)" || bad "run no key"
export DF_KEY_FILE="$tmp/key"

echo b >src/a.txt; g commit -qam src; echo b >docs/d.txt; g commit -qam docs
[ "$(DF_PATHS=src c key HEAD)" = "$(DF_PATHS=src c key HEAD~1)" ] && [ "$(DF_PATHS=src c key HEAD~1)" != "$(DF_PATHS=src c key HEAD~2)" ] \
  && [ "$(DF_PATHS=docs c key HEAD)" != "$(DF_PATHS=docs c key HEAD~1)" ] && ok "the content key covers exactly DF_PATHS" || bad "key paths"
[ "$(DF_KEY_TAG=other DF_PATHS=src c key HEAD)" != "$(DF_PATHS=src c key HEAD)" ] && ok "DF_KEY_TAG changes the key" || bad "key tag"

head=$(git rev-parse HEAD)
reset; [ "$(c lookup HEAD)" = "passed|0123456789ab" ] && ok "lookup reads state and id" || bad "lookup"
DF_SKIP='A,B"]}' c run "$head" "$tmp/j" >/dev/null 2>&1; [ $? -eq 4 ] && ok "an invalid DF_SKIP is refused (4)" || bad "skip"
c run "${head:0:9}" "$tmp/j" >/dev/null 2>&1; [ $? -eq 4 ] && ok "a short commit id is refused (4)" || bad "short id"
reset; c run "$head" "$tmp/j" >/dev/null 2>&1; code=$?
[ "$code" -eq 0 ] && [ -f "$tmp/j/T.xml" ] && ok "run: a passed run exits 0 with the JUnit XML" || bad "run: exit $code"

reset; touch "$tmp/fake/down-pool.example.com"; c health >/dev/null 2>&1; [ $? -eq 3 ] && ok "health: unreachable (3)" || bad "health down"
reset; touch "$tmp/fake/down-pool.example.com"
DF_FALLBACK_URL=https://192.0.2.10:8444 c health >/dev/null 2>"$tmp/err"; code=$?
[ "$code" -eq 0 ] && grep -q 'fallback address (https://192.0.2.10:8444)' "$tmp/err" && ok "DF_FALLBACK_URL is used when DF_URL does not answer" || bad "fallback $code"
reset; touch "$tmp/fake/down-pool.example.com"
DF_FALLBACK_URL=https://192.0.2.10:8444 DF_FALLBACK_CACERT="$tmp/missing.pem" c health >/dev/null 2>&1; [ $? -eq 3 ] && ok "an unreadable DF_FALLBACK_CACERT disables the fallback" || bad "fallback cert"

printf '# config\nDF_LABEL="from-file"\nDF_URL=https://other.example.com\nthis line is not a setting\n' >"$tmp/df.conf"
reset; DF_CLIENT_CONFIG="$tmp/df.conf" c health >/dev/null 2>&1
grep -q '^pool.example.com /v1/health' "$tmp/fake/requests" && ok "the environment wins over the config file" || bad "env vs file: $(cat "$tmp/fake/requests")"
reset; (unset DF_URL; DF_CLIENT_CONFIG="$tmp/df.conf" c health >/dev/null 2>&1); grep -q '^other.example.com' "$tmp/fake/requests" && ok "a config file supplies DF_URL" || bad "file url"
out=$(DF_CLIENT_CONFIG="$tmp/df.conf" DF_KEY_FILE="$tmp/nokey" c run "$head" "$tmp/j2" 2>&1 >/dev/null); grep -q '^from-file: no API key' <<<"$out" && ok "DF_LABEL (from the file) prefixes messages" || bad "label: $out"

printf 'app' >"$tmp/app.apk"; printf 'sm' >"$tmp/sm.apk"; printf 'U=x\n' >"$tmp/login"
reset; c smoke staging "$tmp/app.apk" "$tmp/sm.apk" "$tmp/login" "$tmp/j3" >/dev/null 2>&1; code=$?
[ "$code" -eq 4 ] && [ ! -e "$tmp/fake/requests" ] && ok "smoke: an environment outside DF_SMOKE_KINDS sends nothing (4)" || bad "smoke kinds: $code"
reset; DF_SMOKE_KINDS="staging" DF_SMOKE_URL=https://198.51.100.7:8444 c smoke staging "$tmp/app.apk" "$tmp/sm.apk" "$tmp/login" "$tmp/j3" >/dev/null 2>&1; code=$?
grep -q '^198.51.100.7:8444 /v1/smoke' "$tmp/fake/requests" && ! grep -q '^pool.example.com /v1/smoke' "$tmp/fake/requests" && [ "$code" -eq 0 ] \
  && ok "smoke goes to DF_SMOKE_URL, the kinds come from DF_SMOKE_KINDS" || bad "smoke url ($code): $(cat "$tmp/fake/requests")"

[ "$failures" -eq 0 ] && echo "df-android-client: all tests passed" || { echo "$failures failure(s)" >&2; exit 1; }
