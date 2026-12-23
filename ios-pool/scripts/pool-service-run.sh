#!/bin/bash
# The UI tests (IOS_POOL_UNIT=1: and the unit tests) of a commit of main through the pool service's single entrypoint: it queues the run, splits it over the
# Simulators of its Macs and returns the merged result bundles. Waits, prints the run's log, unpacks the bundles into RESULTS_DIR.
#   ios-pool/scripts/pool-service-run.sh <https-url> <commit>
# Environment: DF_IOS_POOL_KEY_FILE (default ~/.config/device-farm/ios-pool.key), DF_IOS_POOL_CACERT, IOS_COVERAGE
# (YES|NO), IOS_POOL_SKIP (space-separated tests), IOS_POOL_UNIT (1: the unit tests too, one more item of the run: "unit": true), RESULTS_DIR (default build), DF_IOS_POOL_POLL (seconds, default 10),
# DF_IOS_POOL_WAIT (seconds the whole call may take, default 2400). Prints "pool-service: bundle <path>" per result bundle.
# A commit that is not on main (a branch build) is refused by POST /v1/runs: then its tree (DF_IOS_UPLOAD_PATHS without DF_IOS_UPLOAD_EXCLUDE, both space-separated lists, as the hooks' pool client
# uploads it; the project file, see README.md, says which) goes to POST /v1/uploads instead, when the key may upload (role "branch").
# Aborted (INT/TERM/HUP) it cancels the run on the service.
# Exit: the run's exit code (0 passed, 1 tests failed, 75 ran but not fully tested: timeout, infrastructure), 76 when the run never
# started (service unreachable, key refused, commit not on main, queue full): the caller may use another way to run the tests.
set -uo pipefail
# shellcheck source=df-lib.sh
source "$(cd "$(dirname "$0")" && pwd)/df-lib.sh"
df_config
url=${1:?url}; commit=${2:?commit}
key_file=$DF_IOS_POOL_KEY_FILE
results=${RESULTS_DIR:-build}
[ -r "$key_file" ] || { echo "pool-service: no API key file ($key_file)" >&2; exit 76; }
curl_opts=(-sS --max-time 60 --connect-timeout 8 -H "Authorization: Bearer $(tr -d '[:space:]' <"$key_file")")
[ -n "${DF_IOS_POOL_CACERT:-}" ] && curl_opts+=(--cacert "$DF_IOS_POOL_CACERT")
work=$(mktemp -d); id=""
cancel() { [ -n "$id" ] && curl "${curl_opts[@]}" -X DELETE -o /dev/null --max-time 15 "$url/v1/runs/$id" 2>/dev/null && echo "pool-service: run $id cancelled" >&2; rm -rf "$work"; exit 75; }
trap cancel INT TERM HUP
trap 'rm -rf "$work"' EXIT

python3 - "$commit" >"$work/request.json" <<'PY'
import json, os, sys
request = {"commit": sys.argv[1], "coverage": os.environ.get("IOS_COVERAGE", "NO"), "skip": os.environ.get("IOS_POOL_SKIP", "").split()}
if os.environ.get("IOS_POOL_UNIT") == "1":
    request["unit"] = True
print(json.dumps(request))
PY
code=$(curl "${curl_opts[@]}" -o "$work/start.json" -w '%{http_code}' -H 'Content-Type: application/json' --data @"$work/request.json" "$url/v1/runs") || { echo "pool-service: $url is unreachable" >&2; exit 76; }
if [ "$code" = 403 ] && grep -q '"not-on-main"' "$work/start.json"; then
  # a branch commit: its tree instead (the hooks' upload, with the unit tests when asked for them)
  root=$(git rev-parse --show-toplevel 2>/dev/null)
  paths=(); for p in ${DF_IOS_UPLOAD_PATHS:?DF_IOS_UPLOAD_PATHS (the paths of the tree a branch commit uploads)}; do git -C "${root:-.}" cat-file -e "$commit:$p" 2>/dev/null && paths+=("$p"); done
  if [ ${#paths[@]} -eq 0 ]; then echo "pool-service: $commit is not on main (not-on-main) and not in this checkout: nothing to upload" >&2; exit 76; fi
  excludes=(); for x in ${DF_IOS_UPLOAD_EXCLUDE:-}; do excludes+=(":(exclude)$x"); done  # a space-separated list of repository paths
  git -C "$root" archive --format=tar.gz "$commit" -- "${paths[@]}" ${excludes[@]+"${excludes[@]}"} >"$work/tree.tgz" || { echo "pool-service: could not pack $commit" >&2; exit 76; }
  skip=$(echo "${IOS_POOL_SKIP:-}" | tr -s ' ' ',' | sed 's/^,//; s/,$//')
  echo "pool-service: $commit is not on main (not-on-main): uploading its tree ($(du -k "$work/tree.tgz" | cut -f1) KB)"
  code=$(curl "${curl_opts[@]}" --max-time 300 -o "$work/start.json" -w '%{http_code}' -H 'Content-Type: application/gzip' --data-binary @"$work/tree.tgz" \
    "$url/v1/uploads?coverage=${IOS_COVERAGE:-NO}&skip=$skip&unit=$([ "${IOS_POOL_UNIT:-0}" = 1 ] && echo 1 || echo 0)") || { echo "pool-service: $url is unreachable" >&2; exit 76; }
fi
if [ "$code" != 202 ]; then echo "pool-service: the service refused the run (HTTP $code): $(head -c 300 "$work/start.json")" >&2; exit 76; fi
id=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["id"])' "$work/start.json")
echo "pool-service: run $id queued on $url ($(python3 -c 'import json,sys; print("position", json.load(open(sys.argv[1])).get("position"))' "$work/start.json"))"

# the run's log as it grows: only the bytes after the last offset, printed at once (the service's ?offset= read)
off=0
fetch_log() {
  local more=1
  while [ "$more" = 1 ]; do
    curl "${curl_opts[@]}" -D "$work/log-headers" -o "$work/log-chunk" "$url/v1/runs/$id/log?offset=$off" 2>/dev/null || return 0
    cat "$work/log-chunk"
    local next size
    next=$(awk 'tolower($1)=="x-log-offset:" {gsub(/\r/, "", $2); print $2}' "$work/log-headers")
    size=$(awk 'tolower($1)=="x-log-size:" {gsub(/\r/, "", $2); print $2}' "$work/log-headers")
    [ -n "$next" ] && off=$next
    [ -n "$next" ] && [ -n "$size" ] && [ "$next" -lt "$size" ] || more=0
  done
}
deadline=$((SECONDS + ${DF_IOS_POOL_WAIT:-2400})); status=queued; misses=0; shown=""
while :; do
  sleep "${DF_IOS_POOL_POLL:-10}" & wait $!
  if [ "$SECONDS" -ge "$deadline" ]; then echo "pool-service: no result after ${DF_IOS_POOL_WAIT:-2400} s" >&2; curl "${curl_opts[@]}" -X DELETE -o /dev/null "$url/v1/runs/$id" 2>/dev/null; exit 75; fi
  if curl "${curl_opts[@]}" -o "$work/status.json" "$url/v1/runs/$id" 2>/dev/null; then
    misses=0
    fetch_log
    status=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("status",""))' "$work/status.json" 2>/dev/null)
    if [ "$status" = queued ] || [ "$status" = starting ]; then
      pos=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("position",""))' "$work/status.json" 2>/dev/null)
      [ "$pos" != "$shown" ] && { echo "pool-service: waiting in the queue, position $pos"; shown=$pos; }
      continue
    fi
    [ "$status" = running ] && continue
    break
  else
    misses=$((misses + 1)); [ "$misses" -ge 12 ] && { echo "pool-service: lost contact with $url" >&2; exit 75; }
  fi
done
exitcode=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("exit", 75))' "$work/status.json" 2>/dev/null || echo 75)

fetch_log   # the rest
mkdir -p "$results"
if curl "${curl_opts[@]}" -o "$work/results.tgz" "$url/v1/runs/$id/results" 2>/dev/null && tar -xzf "$work/results.tgz" -C "$work" 2>/dev/null; then
  for b in "$work"/results/TestResults-*.xcresult; do
    [ -d "$b" ] && cp -R "$b" "$results"/ && echo "pool-service: bundle $results/$(basename "$b")"
  done
  cp "$work"/results/pool-run-*.log "$results"/ 2>/dev/null
fi
echo "pool-service: run $id $status (exit $exitcode)"
exit "$exitcode"
