#!/usr/bin/env bash
# df-ios-client.sh: a client of the device-farm iOS pool (ios-pool/). It talks to ONE service, the pool's coordinator, which queues
# the UI tests, spreads them over its Simulators (and a phone, when it has a device lane) and memoizes results by the content of the
# paths the tests read. Meant for git hooks and a push wrapper. Everything is off unless a key file exists. Run it inside the git
# repository whose commits are tested; paths are relative to the repository's top level.
#
#   df-ios-client.sh key [rev]       the content key of a commit (default HEAD), computed like the service does
#   df-ios-client.sh lookup [rev]    what the service knows: passed | running | queued | failed | none | unavailable; "<state>|<run id>"
#   df-ios-client.sh upload [rev]    uploads the commit's tree (key role "upload"); prints "<run id> <status>"
#   df-ios-client.sh post-commit     for a post-commit hook: starts a run for HEAD unless one passed, runs or is queued;
#                                    cancels the run an earlier commit left pending
#   df-ios-client.sh gate <rev> [rev-before]        exit 0 when the tests of <rev> passed (starting a run and waiting when needed),
#                                    1 when they fail twice; 0 with a warning when the service is unavailable or there is no key
#   df-ios-client.sh gate-quick <rev> [rev-before]  for a pre-push hook, which runs while git holds the remote's connection open:
#                                    as gate, but waits at most DF_HOOK_WAIT seconds (default 45) and then exits 3
#
# Configuration: environment variables, and optionally a file named by DF_CLIENT_CONFIG with lines `DF_NAME=value` (no shell code;
# `#` comments; surrounding quotes removed). A variable already in the environment wins over the file.
#   DF_URL            base URL of the coordinator, e.g. https://pool.example.com (required, except for `key`)
#   DF_CACERT         pinned certificate (PEM) for DF_URL (optional)
#   DF_KEY_FILE       file with the API key, role "upload" (default ci/device-farm.key); no readable file: every command is off
#   DF_PATHS          space-separated repository paths whose content the tests read; they make the content key and the uploaded
#                     tree (default "ios")
#   DF_EXPAND         the one path whose top-level entries are hashed one by one, so DF_EXCLUDE can leave some out (default: the
#                     first of DF_PATHS; set it empty for none)
#   DF_EXCLUDE        space-separated entries of DF_EXPAND left out of the key and of the upload, e.g. "ios/screenshots" (default none)
#   DF_KEY_TAG        first line of the content key's input (default ui-content-v3; must equal the service's)
#   DF_COVERAGE       YES or NO: whether the run collects code coverage (default YES); part of the memo's key
#   DF_SKIP           comma list of Class or Class/test to skip (default none); part of the memo's key
#   DF_LABEL          prefix of the client's messages (default device-farm)
#   DF_STATE_FILE     file in the git directory that remembers the last run `post-commit` started (default df-ios-last-run)
#   DF_WAIT           seconds the gate may wait (default 1800)
#   DF_HOOK_WAIT      seconds `gate-quick` may wait (default 45)
#   DF_POLL           seconds between polls (default 10)
#   DF_JSON_TOOLS     JSON readers to try, in order (default "jq node python3")
# Works with macOS's bash 3.2; needs git, curl, tar, and jq, node or python3.
set -uo pipefail
cd "$(git rev-parse --show-toplevel)" || exit 4

if [ -n "${DF_CLIENT_CONFIG:-}" ]; then
  [ -r "$DF_CLIENT_CONFIG" ] || { echo "df-ios-client: cannot read DF_CLIENT_CONFIG ($DF_CLIENT_CONFIG)" >&2; exit 4; }
  while IFS= read -r cfg_line || [ -n "$cfg_line" ]; do
    [[ $cfg_line =~ ^[[:space:]]*(DF_[A-Z0-9_]+)[[:space:]]*=[[:space:]]*(.*)$ ]] || continue
    cfg_name=${BASH_REMATCH[1]}; cfg_val=${BASH_REMATCH[2]}
    cfg_val=${cfg_val%"${cfg_val##*[![:space:]]}"}
    case $cfg_val in \"*\") cfg_val=${cfg_val#\"}; cfg_val=${cfg_val%\"} ;; \'*\') cfg_val=${cfg_val#\'}; cfg_val=${cfg_val%\'} ;; esac
    [ -z "${!cfg_name+x}" ] && export "$cfg_name=$cfg_val"
  done <"$DF_CLIENT_CONFIG"
fi
read -r -a PATHS <<<"${DF_PATHS:-ios}"
read -r -a EXCLUDE <<<"${DF_EXCLUDE:-}"
expand=${DF_EXPAND-${PATHS[0]}}
url=${DF_URL:-}
cacert=${DF_CACERT:-}
key_file=${DF_KEY_FILE:-ci/device-farm.key}
key_tag=${DF_KEY_TAG:-ui-content-v3}
coverage=${DF_COVERAGE:-YES}
skip=${DF_SKIP:-}
label=${DF_LABEL:-device-farm}
state_file=${DF_STATE_FILE:-df-ios-last-run}
gitdir=$(git rev-parse --git-dir)
case ${1:-} in key|"") ;; *) [ -n "$url" ] || { echo "$label: DF_URL is not set" >&2; exit 4; } ;; esac

sha256() { if command -v sha256sum >/dev/null; then sha256sum | cut -d' ' -f1; else shasum -a 256 | cut -d' ' -f1; fi; }
is_excluded() { local e; for e in ${EXCLUDE[@]+"${EXCLUDE[@]}"}; do [ "$e" = "$1" ] && return 0; done; return 1; }
content_key() { # ui-content-v3: the git object ids of DF_EXPAND's top-level entries except DF_EXCLUDE, then of the other paths
  local rev=$1 p oid meta name listing
  {
    echo "$key_tag"
    for p in "${PATHS[@]}"; do
      if [ -n "$expand" ] && [ "$p" = "$expand" ]; then
        if listing=$(git ls-tree "$rev:$p" 2>/dev/null) && [ -n "$listing" ]; then
          while IFS=$'\t' read -r meta name; do
            is_excluded "$p/$name" && continue
            echo "$p/$name $(echo "$meta" | cut -d' ' -f3)"
          done <<<"$listing"
        else
          echo "$p -"
        fi
      else
        oid=$(git rev-parse --verify -q "$rev:$p" 2>/dev/null || echo -); echo "$p $oid"
      fi
    done
  } | sha256
}
have_key() { [ -r "$key_file" ]; }
api() { # method path [curl args...]: prints the body; the exit status is curl's (an HTTP error status still prints its JSON body)
  local method=$1 path=$2; shift 2
  local t=(); [ -n "$cacert" ] && t=(--cacert "$cacert")
  curl -sS --max-time 120 --connect-timeout 8 ${t[@]+"${t[@]}"} -X "$method" -H "Authorization: Bearer $(tr -d '[:space:]' <"$key_file")" "$@" "$url$path"
}
# The service's answers are read with jq, node or python3, whichever exists (DF_JSON_TOOLS); with none of them every answer reads
# as empty, i.e. "unavailable".
json_tool() { local t; for t in ${DF_JSON_TOOLS:-jq node python3}; do command -v "$t" >/dev/null 2>&1 && { echo "$t"; return 0; }; done; return 1; }
json() { # field: prints the top-level field of the JSON object on stdin ("" when absent, null, or not an object)
  case $(json_tool) in
    jq) jq -r --arg k "$1" 'if type == "object" and has($k) and .[$k] != null then .[$k] | tostring else "" end' 2>/dev/null ;;
    node) node -e 'let s = ""; process.stdin.on("data", (c) => (s += c)).on("end", () => { let v; try { const d = JSON.parse(s); v = d && typeof d === "object" && !Array.isArray(d) ? d[process.argv[1]] : undefined; } catch { v = undefined; } console.log(v == null ? "" : typeof v === "object" ? JSON.stringify(v) : String(v)); });' "$1" 2>/dev/null ;;
    python3) python3 -I -c 'import json, sys
try: d = json.load(sys.stdin)
except ValueError: d = None
v = d.get(sys.argv[1]) if isinstance(d, dict) else None
print("" if v is None else json.dumps(v) if isinstance(v, (dict, list, bool)) else v)' "$1" 2>/dev/null ;;
    *) cat >/dev/null; echo "$label: no jq, node or python3 to read the service's answer" >&2; echo "" ;;
  esac
}

lookup() { # prints "state|id"
  local k body
  have_key || { echo "unavailable|"; return; }
  k=$(content_key "$1")
  body=$(api GET "/v1/results/$k?coverage=$coverage&skip=$skip") || { echo "unavailable|"; return; }
  echo "$(echo "$body" | json state)|$(echo "$body" | json id)" | sed 's/^|/unavailable|/'
}
upload() { # prints "<id> <status>"; non-zero when it did not start
  local rev=$1 tmp body existing=() p excl=() e
  tmp=$(mktemp)
  for p in "${PATHS[@]}"; do git cat-file -e "$rev:$p" 2>/dev/null && existing+=("$p"); done
  for e in ${EXCLUDE[@]+"${EXCLUDE[@]}"}; do excl+=(":(exclude)$e"); done
  # git-lfs would expand LFS pointers into the archive (far over the upload limit): no smudge filter
  git -c filter.lfs.smudge= -c filter.lfs.process= -c filter.lfs.required=false archive --format=tar.gz "$rev" -- "${existing[@]}" ${excl[@]+"${excl[@]}"} >"$tmp" || { rm -f "$tmp"; return 1; }
  body=$(api POST "/v1/uploads?coverage=$coverage&skip=$skip" -H 'Content-Type: application/gzip' --data-binary @"$tmp") || { rm -f "$tmp"; return 1; }
  rm -f "$tmp"
  [ -n "$(echo "$body" | json id)" ] || { echo "$label: the upload was refused: $(echo "$body" | head -c 300)" >&2; return 1; }
  echo "$(echo "$body" | json id) $(echo "$body" | json status)"
}
wait_for() { # run id: waits until it ends; prints the status word (passed|failed|...), "timeout", or "unavailable"
  local id=$1 deadline=$((SECONDS + ${DF_WAIT:-1800})) s status shown="" pos
  while :; do
    s=$(api GET "/v1/runs/$id") || { echo unavailable; return; }
    status=$(echo "$s" | json status)
    case $status in
      queued|starting) pos=$(echo "$s" | json position); [ "$pos" != "$shown" ] && { echo "$label: waiting in the queue, position $pos" >&2; shown=$pos; } ;;
      running) ;;
      "") echo unavailable; return ;;
      *) echo "$status"; return ;;
    esac
    [ "$SECONDS" -ge "$deadline" ] && { echo timeout; return; }
    sleep "${DF_POLL:-10}"
  done
}

case ${1:-} in
  key) content_key "${2:-HEAD}" ;;
  lookup) lookup "${2:-HEAD}" ;;
  upload) upload "${2:-HEAD}" ;;
  post-commit)
    have_key || exit 0
    state=$(lookup HEAD); state=${state%%|*}
    case $state in passed|running|queued|unavailable) exit 0 ;; esac
    last="$gitdir/$state_file"
    # a run an earlier commit left pending is superseded: cancel it before queueing this one (a finished run answers 409, harmless)
    [ -f "$last" ] && api DELETE "/v1/runs/$(cat "$last")" >/dev/null 2>&1
    out=$(upload HEAD) || { echo "$(date +%T) $label: could not start the run for $(git rev-parse --short HEAD)" >&2; exit 0; }
    echo "${out%% *}" >"$last"
    echo "$(date +%T) $label: run $out for $(git rev-parse --short HEAD)" ;;
  gate|gate-quick)
    [ "$1" = gate-quick ] && DF_WAIT=${DF_HOOK_WAIT:-45}
    rev=$(git rev-parse "${2:?rev}"); before=${3:-}
    # nothing the tests read changed since the remote's tip: nothing to test
    if [ -n "$before" ] && ! echo "$before" | grep -qE '^0+$' && git cat-file -e "$before^{commit}" 2>/dev/null && git diff --quiet "$before" "$rev" -- "${PATHS[@]}"; then exit 0; fi
    if ! have_key; then echo "$label: no API key ($key_file): the UI tests of $(git rev-parse --short "$rev") are not checked" >&2; exit 0; fi
    state=$(lookup "$rev"); id=${state#*|}; state=${state%%|*}
    echo "$label: UI tests of $(git rev-parse --short "$rev"): $state" >&2
    case $state in
      passed) exit 0 ;;
      unavailable) echo "$label: the service is unavailable: not checked" >&2; exit 0 ;;
      running|queued) ;;
      failed|none) # failed once: run again before blocking (a flaky test is not a verdict)
        out=$(upload "$rev") || { echo "$label: could not start a run: not checked" >&2; exit 0; }
        id=${out%% *}; [ "${out#* }" = passed ] && exit 0 ;;
    esac
    failures=0; [ "$state" = failed ] && failures=1
    while :; do
      result=$(wait_for "$id")
      case $result in
        passed) echo "$label: the UI tests passed" >&2; exit 0 ;;
        failed)
          failures=$((failures + 1))
          if [ "$failures" -lt 2 ]; then # failed once: run again before blocking (a flaky test is not a verdict)
            echo "$label: the UI tests failed once (run $id): running them again" >&2
            out=$(upload "$rev") || { echo "$label: could not start a run: not checked" >&2; exit 0; }
            id=${out%% *}; [ "${out#* }" = passed ] && exit 0
            continue
          fi
          echo "$label: the UI tests FAILED twice (run $id: $url/v1/runs/$id/log). Fix them, or push anyway with --no-verify." >&2; exit 1 ;;
        timeout) [ "$1" = gate-quick ] && exit 3
          echo "$label: no verdict after ${DF_WAIT:-1800} s: not checked" >&2; exit 0 ;;
        *) echo "$label: no verdict ($result): not checked" >&2; exit 0 ;;
      esac
    done ;;
  *) sed -n '2,/^set -uo/p' "$0" | sed '$d' | cut -c3-; exit 2 ;;
esac
