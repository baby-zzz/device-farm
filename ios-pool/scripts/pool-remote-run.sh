#!/bin/bash
# One host's share of a pool-dispatch.sh run, executed by the HTTPS pool service of a Mac the caller has no shell on:
# it posts the plan and a commit of main, waits for the run, prints its log and unpacks the result bundles into RESULTS_DIR.
#   ios-pool/scripts/pool-remote-run.sh <https-url> <simulators> <runtime> <plan-file> <commit>
# Environment: DF_IOS_POOL_KEY_FILE (file with the API key, default ~/.config/device-farm/ios-pool.key), DF_IOS_POOL_CACERT (pin a self-signed
# certificate), IOS_POOL_DEVICE_TYPE, IOS_COVERAGE (YES|NO), RESULTS_DIR (default build), DF_IOS_POOL_POLL (seconds, default 5).
# IOS_POOL_TREE: a directory with the tree of a commit that is not on main yet (DF_IOS_UPLOAD_PATHS): it is sent
# to the service first (POST /v1/trees, key role "coordinator") and the run is of that tree, <commit> is ignored.
# IOS_POOL_TAIL=1: the run is in tail mode (its Simulators take batches from pool-schedule.py serve after their planned share).
# On INT/TERM/HUP the run is cancelled on the service (DELETE /v1/runs/<id>).
# Exit: the run's exit code (0 passed, 1 tests failed, 75 not run or timed out); 75 when the service is unreachable, busy (its run is cancelled, not left
# queued) or refuses.
set -uo pipefail
# shellcheck source=df-lib.sh
source "$(cd "$(dirname "$0")" && pwd)/df-lib.sh"
df_config
url=${1:?url}; n=${2:?simulators}; runtime=${3:?runtime}; plan=${4:?plan file}; commit=${5:?commit}
key_file=$DF_IOS_POOL_KEY_FILE
results=${RESULTS_DIR:-build}
[ -r "$key_file" ] || { echo "pool-remote: no API key file ($key_file)" >&2; exit 75; }
curl_opts=(-sS --max-time 60 --connect-timeout 8 -H "Authorization: Bearer $(tr -d '[:space:]' <"$key_file")")
[ -n "${DF_IOS_POOL_CACERT:-}" ] && curl_opts+=(--cacert "$DF_IOS_POOL_CACERT")
work=$(mktemp -d); trap 'rm -rf "$work"' EXIT

tree_id=""
if [ -n "${IOS_POOL_TREE:-}" ]; then
  paths=(); for p in ${DF_IOS_UPLOAD_PATHS:?DF_IOS_UPLOAD_PATHS (the paths of the tree a branch commit uploads)}; do [ -e "$IOS_POOL_TREE/$p" ] && paths+=("$p"); done
  COPYFILE_DISABLE=1 tar -czf "$work/tree.tgz" -C "$IOS_POOL_TREE" --exclude="${DF_IOS_UPLOAD_PATHS%% *}/build" "${paths[@]}" || { echo "pool-remote: cannot pack the tree" >&2; exit 75; }
  code=$(curl "${curl_opts[@]}" --max-time 600 -o "$work/tree.json" -w '%{http_code}' -H 'Content-Type: application/gzip' --data-binary @"$work/tree.tgz" "$url/v1/trees") || { echo "pool-remote: $url is unreachable" >&2; exit 75; }
  if [ "$code" != 201 ]; then echo "pool-remote: the service refused the tree (HTTP $code): $(head -c 300 "$work/tree.json")" >&2; exit 75; fi
  tree_id=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["tree"])' "$work/tree.json")
  echo "pool-remote: tree sent to $url"
fi

python3 - "$plan" "$n" "$runtime" "$commit" "$tree_id" >"$work/request.json" <<'PY'
import json, os, sys
plan, size, runtime, commit, tree = sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4], sys.argv[5]
rows = [line.split() for line in open(plan) if line.strip()]
print(json.dumps({("tree" if tree else "commit"): tree or commit, "size": size, "runtime": runtime,
                  "deviceType": os.environ.get("IOS_POOL_DEVICE_TYPE", "iPhone-18-Pro"), "coverage": os.environ.get("IOS_COVERAGE", "NO"),
                  "plan": [[int(r[0]), r[1], float(r[2])] for r in rows], "tail": bool(os.environ.get("IOS_POOL_TAIL"))}))
PY

code=$(curl "${curl_opts[@]}" -o "$work/start.json" -w '%{http_code}' -H 'Content-Type: application/json' --data @"$work/request.json" "$url/v1/runs") || { echo "pool-remote: $url is unreachable" >&2; exit 75; }
if [ "$code" != 202 ]; then echo "pool-remote: the service refused the run (HTTP $code): $(head -c 300 "$work/start.json")" >&2; exit 75; fi
id=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["id"])' "$work/start.json")
echo "pool-remote: run $id started on $url"
# aborted (a CI abort, the dispatcher's timeout, Ctrl-C): cancel the run on the service so it neither keeps the Macs busy nor stays queued
cancel() { curl "${curl_opts[@]}" -X DELETE -o /dev/null --max-time 15 "$url/v1/runs/$id" 2>/dev/null; echo "pool-remote: run $id cancelled on $url" >&2; exit 75; }
trap cancel INT TERM HUP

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
status=starting; misses=0
while :; do
  sleep "${DF_IOS_POOL_POLL:-5}" & wait $!   # interruptible: a trap runs at once, not after the sleep
  if curl "${curl_opts[@]}" -o "$work/status.json" "$url/v1/runs/$id" 2>/dev/null; then
    misses=0
    fetch_log
    status=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("status",""))' "$work/status.json" 2>/dev/null)
    case $status in
      starting|running) continue ;;
      queued)  # the service is busy with another run: this one is not waited for (exit 75) and must not stay queued there to run for nobody later
        curl "${curl_opts[@]}" -X DELETE -o /dev/null --max-time 15 "$url/v1/runs/$id" 2>/dev/null
        echo "pool-remote: $url is busy (run $id was queued): cancelled, not run" >&2; exit 75 ;;
      *) break ;;
    esac
  else
    misses=$((misses + 1)); [ "$misses" -ge 12 ] && { echo "pool-remote: lost contact with $url" >&2; exit 75; }
  fi
done
exitcode=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("exit", 75))' "$work/status.json" 2>/dev/null || echo 75)

fetch_log   # the rest
mkdir -p "$results"
if curl "${curl_opts[@]}" -o "$work/results.tgz" "$url/v1/runs/$id/results" 2>/dev/null && tar -xzf "$work/results.tgz" -C "$work" 2>/dev/null; then
  cp -R "$work"/results/. "$results"/ 2>/dev/null
fi
echo "pool-remote: run $id $status (exit $exitcode)"
exit "$exitcode"
