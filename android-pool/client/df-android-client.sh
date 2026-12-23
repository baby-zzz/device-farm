#!/usr/bin/env bash
# df-android-client.sh: a client of the device-farm Android emulator pool (android-pool/). It talks to ONE service, the pool's
# coordinator, which spreads every run over its emulators, streams one log, returns merged JUnit reports and logcat, and memoizes
# results by the content of the paths the tests read. Meant for git hooks, a push wrapper and CI. Everything is off unless a key file
# exists. Run it inside the git repository whose commits are tested; paths are relative to the repository's top level.
#
#   df-android-client.sh key [rev]       the content key of a commit (default HEAD), computed like the service does
#   df-android-client.sh health          the coordinator's /v1/health
#   df-android-client.sh lookup [rev]    passed | running | queued | failed | none | unavailable; prints "<state>|<run id>"
#   df-android-client.sh upload [rev]    uploads the commit's tree (key role "upload"); prints "<run id> <status>"
#   df-android-client.sh post-commit     for a post-commit hook: starts a run for HEAD unless one passed, runs or is queued;
#                                        cancels the run an earlier commit left pending
#   df-android-client.sh gate <rev> [rev-before]        0 when the tests of <rev> passed (starting a run and waiting when needed),
#                                        1 when they fail twice; 0 with a warning when the service is unavailable
#   df-android-client.sh gate-quick <rev> [rev-before]  for a pre-push hook: as gate, but waits at most DF_HOOK_WAIT seconds
#                                        (default 45), then exits 3
#   df-android-client.sh run <commit> <junit-dir> [unit-dir]   for CI (key role "branch", or "commit" for the default branch only):
#                                        runs the tests of the commit, shows the coordinator's log as it grows, puts the JUnit XML into
#                                        <junit-dir> (logcat of failed tests in <junit-dir>/logcat/). With <unit-dir> the run also has
#                                        the pool's unit mode: their JUnit and Kover XML land in <unit-dir>. A commit the coordinator
#                                        refuses as not on its main branch is uploaded instead (its tree, as `upload`; role "branch").
#                                        Exit 0 passed, 1 failed, 3 no verdict (unreachable, refused, pool failed, timeout: the caller
#                                        falls back to its own way), 4 the request could not be built here (commit id or DF_SKIP invalid,
#                                        no jq/node/python3 to read the answers): the caller fails
#   df-android-client.sh smoke <environment> <app.apk> <smoke.apk> <login-file> <junit-dir>
#                                        key role "release": hands the coordinator a signed app, a smoke test APK and a login file
#                                        (it travels inside the request body, never on a command line), waits for the one-emulator run
#                                        and puts its JUnit XML, logcat and failure screenshot into <junit-dir>. <environment> is one
#                                        of DF_SMOKE_KINDS. Exit codes as `run`.
#
# Configuration: environment variables, and optionally a file named by DF_CLIENT_CONFIG with lines `DF_NAME=value` (no shell code;
# `#` comments; surrounding quotes removed). A variable already in the environment wins over the file.
#   DF_URL                 base URL of the coordinator, e.g. https://pool.example.com (required)
#   DF_CACERT              pinned certificate (PEM) for DF_URL (optional)
#   DF_KEY_FILE            file with the API key (default ci/device-farm.key); no readable file: every command is off
#   DF_FALLBACK_URL        tried when DF_URL does not answer /v1/health, e.g. https://192.0.2.10:8444 (optional)
#   DF_FALLBACK_CACERT     pinned certificate for DF_FALLBACK_URL (optional; when set it must be readable)
#   DF_SMOKE_URL           where `smoke` talks instead of DF_URL (e.g. a direct address when a proxy caps request bodies), optional
#   DF_SMOKE_CACERT        pinned certificate for DF_SMOKE_URL (optional)
#   DF_SMOKE_KINDS         allowed <environment> words for `smoke` (default "dev prod")
#   DF_PATHS               space-separated repository paths whose content the tests read; they make the content key and the uploaded
#                          tree (default "android")
#   DF_KEY_TAG             first line of the content key's input (default android-e2e-content-v2; must equal the service's)
#   DF_SKIP                comma list of Class or Class/test to skip (default none)
#   DF_LABEL               prefix of the client's messages (default device-farm)
#   DF_STATE_FILE          file in the git directory that remembers the last run `post-commit` started (default df-android-last-run)
#   DF_APP_PATTERN         regular expression for the app's package or process name; when set, a failed run's console shows why that
#                          process died (crashes, ANRs, kills) from the logcat (default: off)
#   DF_WAIT                seconds the gate may wait (default 1800; `run` 2400)
#   DF_HOOK_WAIT           seconds `gate-quick` may wait (default 45)
#   DF_SMOKE_WAIT          seconds `smoke` may wait (default 1500); DF_SMOKE_UPLOAD_SECONDS the upload's limit (default 600)
#   DF_POLL                seconds between polls (default 10); DF_PROBE_SECONDS the health probe's limit (default 8)
#   DF_JSON_TOOLS          JSON readers to try, in order (default "jq node python3")
# Works with macOS's bash 3.2; needs git, curl, tar, and jq, node or python3.
set -uo pipefail
cd "$(git rev-parse --show-toplevel)" || exit 4

if [ -n "${DF_CLIENT_CONFIG:-}" ]; then
  [ -r "$DF_CLIENT_CONFIG" ] || { echo "df-android-client: cannot read DF_CLIENT_CONFIG ($DF_CLIENT_CONFIG)" >&2; exit 4; }
  while IFS= read -r cfg_line || [ -n "$cfg_line" ]; do
    [[ $cfg_line =~ ^[[:space:]]*(DF_[A-Z0-9_]+)[[:space:]]*=[[:space:]]*(.*)$ ]] || continue
    cfg_name=${BASH_REMATCH[1]}; cfg_val=${BASH_REMATCH[2]}
    cfg_val=${cfg_val%"${cfg_val##*[![:space:]]}"}
    case $cfg_val in \"*\") cfg_val=${cfg_val#\"}; cfg_val=${cfg_val%\"} ;; \'*\') cfg_val=${cfg_val#\'}; cfg_val=${cfg_val%\'} ;; esac
    [ -z "${!cfg_name+x}" ] && export "$cfg_name=$cfg_val"
  done <"$DF_CLIENT_CONFIG"
fi
read -r -a PATHS <<<"${DF_PATHS:-android}"
url=${DF_URL:-}
cacert=${DF_CACERT:-}
key_file=${DF_KEY_FILE:-ci/device-farm.key}
fallback_url=${DF_FALLBACK_URL:-}
fallback_cacert=${DF_FALLBACK_CACERT:-}
smoke_url=${DF_SMOKE_URL:-}
smoke_cacert=${DF_SMOKE_CACERT:-}
smoke_kinds=${DF_SMOKE_KINDS:-dev prod}
key_tag=${DF_KEY_TAG:-android-e2e-content-v2}
skip=${DF_SKIP:-}
label=${DF_LABEL:-device-farm}
state_file=${DF_STATE_FILE:-df-android-last-run}
app_pattern=${DF_APP_PATTERN:-}
gitdir=$(git rev-parse --git-dir)
case ${1:-} in key|"") ;; *) [ -n "$url" ] || { echo "$label: DF_URL is not set" >&2; exit 4; } ;; esac

sha256() { if command -v sha256sum >/dev/null; then sha256sum | cut -d' ' -f1; else shasum -a 256 | cut -d' ' -f1; fi; }
content_key() { # android-e2e-content-v2: the git object ids of the paths (the service computes the same over what it runs)
  local rev=$1 p oid
  { echo "$key_tag"; for p in "${PATHS[@]}"; do oid=$(git rev-parse --verify -q "$rev:$p" 2>/dev/null || echo -); echo "$p $oid"; done; } | sha256
}
have_key() { [ -r "$key_file" ]; }
api() { # method path [curl args...]: prints the body; non-zero on a transport error or an HTTP status >= 400
  local method=$1 path=$2; shift 2
  local t=(); [ -n "$cacert" ] && t=(--cacert "$cacert")
  curl -sS --fail-with-body --max-time 120 --connect-timeout 8 ${t[@]+"${t[@]}"} -X "$method" \
    -H "Authorization: Bearer $(tr -d '[:space:]' <"$key_file")" "$@" "$url$path"
}
health_of() { # url cert: the /v1/health body when it answers ok (no key needed)
  local t=(); [ -n "$2" ] && t=(--cacert "$2")
  curl -sS --fail --max-time "${DF_PROBE_SECONDS:-8}" --connect-timeout 5 ${t[@]+"${t[@]}"} "$1/v1/health" 2>/dev/null | grep '"ok": *true'
}
reachable=
entry() { # picks the coordinator's address once: the configured one, else (default only) the direct, pinned one; 1 when none answers
  [ -n "$reachable" ] && return "$reachable"
  if health_of "$url" "$cacert" >/dev/null; then reachable=0; return 0; fi
  if [ -n "$fallback_url" ] && { [ -z "$fallback_cacert" ] || [ -r "$fallback_cacert" ]; } && health_of "$fallback_url" "$fallback_cacert" >/dev/null; then
    echo "$label: $url does not answer: using the fallback address ($fallback_url)" >&2
    url=$fallback_url; cacert=$fallback_cacert; reachable=0; return 0
  fi
  echo "$label: the coordinator ($url) does not answer" >&2
  reachable=1; return 1
}

# The service's answers are read with jq, node or python3, whichever exists (DF_JSON_TOOLS, default "jq node python3"):
# build-1, the Jenkins agent image, has no python3 but the pipeline's NodeJS tool; the owner's Mac has python3. With none of
# them every answer reads as empty, i.e. "unavailable"; run refuses to start (exit 4).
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
run_body() { # commit skip-list [unit]: the POST /v1/runs body, built with no tool; refuses what the service would refuse (so no escaping)
  local commit=$1 list=$2 unit=${3:-} items=() name out=""
  [[ $commit =~ ^[0-9a-f]{40}$ ]] || { echo "$label: '$commit' is not a full 40-character lowercase commit id" >&2; return 1; }
  IFS=, read -r -a items <<<"$list"
  for name in ${items[@]+"${items[@]}"}; do
    [ -n "$name" ] || continue
    [[ $name =~ ^[A-Za-z0-9_]+(/[A-Za-z0-9_]+)?$ ]] || { echo "$label: DF_SKIP entry '$name' is not Class or Class/test" >&2; return 1; }
    out="$out${out:+, }\"$name\""
  done
  printf '{"commit": "%s", "skip": [%s]%s}\n' "$commit" "$out" "${unit:+, \"unit\": true}"
}

crash_excerpts() { # logcat-dir: on stderr, why each failed attempt's app or test process died (Java and native crashes, ANRs,
  # kills by the system), so the console shows the stack; the whole logcat stays in the JUnit directory (Jenkins artifacts). The
  # file names carry the host and emulator ("<Class.test>-failed-<host>-pool<n>-<time>.txt")
  local dir=$1 f lines
  [ -d "$dir" ] || return 0
  for f in "$dir"/*.txt; do
    [ -f "$f" ] || continue
    lines=$(grep -E ' E AndroidRuntime: ' "$f" | head -n 80
      if [ -n "$app_pattern" ]; then
        grep -qE "Fatal signal .*$app_pattern" "$f" && grep -E "Fatal signal .*$app_pattern| F DEBUG +: " "$f" | head -n 60
        grep -E -A 12 "ANR in [^ ]*$app_pattern" "$f" | head -n 30
        grep -E "[^ ]*${app_pattern}[^ ]* \(pid [0-9]+\) has died|lmkd.*${app_pattern}|Killing [0-9]+:[^ ]*${app_pattern}|ForegroundService.*${app_pattern}" "$f" | head -n 20
      fi)
    [ -n "$lines" ] || continue
    echo "$label: why the process died in $(basename "$f"):" >&2
    printf '%s\n' "$lines" | sed 's/^/  | /' >&2
  done
}

lookup() { # prints "state|id"
  local body
  have_key || { echo "unavailable|"; return; }
  entry 2>/dev/null || { echo "unavailable|"; return; }
  body=$(api GET "/v1/results/$(content_key "$1")?skip=$skip") || { echo "unavailable|"; return; }
  echo "$(echo "$body" | json state)|$(echo "$body" | json id)" | sed 's/^|/unavailable|/'
}
upload() { # rev [unit]: prints "<id> <status>"; non-zero when it did not start
  local rev=$1 unit=${2:-} tmp body existing=() p
  entry || return 1
  tmp=$(mktemp)
  for p in "${PATHS[@]}"; do git cat-file -e "$rev:$p" 2>/dev/null && existing+=("$p"); done
  # lfs filters off: a machine with git-lfs would expand the store pictures into the archive (141 MB instead of 13 MB, over the upload limit); the pool wants the pointers, as CI has
  git -c filter.lfs.smudge= -c filter.lfs.process= -c filter.lfs.required=false archive --format=tar.gz "$rev" "${existing[@]}" >"$tmp" || { rm -f "$tmp"; return 1; }
  body=$(api POST "/v1/uploads?skip=$skip${unit:+&unit=1}" -H 'Content-Type: application/gzip' --data-binary @"$tmp") || { rm -f "$tmp"; echo "$label: the upload was refused: $(echo "$body" | head -c 300)" >&2; return 1; }
  rm -f "$tmp"
  [ -n "$(echo "$body" | json id)" ] || return 1
  echo "$(echo "$body" | json id) $(echo "$body" | json status)"
}
print_chunk() { # file final: prints its complete lines to stderr; prints the number of bytes it held back (an unfinished last line)
  local f=$1 final=$2 size part=0
  size=$(LC_ALL=C wc -c <"$f" | tr -d ' ')
  if [ "$size" -gt 0 ] && [ -z "$final" ] && [ "$(tail -c 1 "$f" | od -An -c | tr -d ' ')" != '\n' ]; then
    part=$(tail -n 1 "$f" | LC_ALL=C wc -c | tr -d ' ')
    [ "$part" -ge "$size" ] && [ "$size" -lt 1048576 ] && { echo "$size"; return; } # one unfinished line: wait for its end
    [ "$part" -ge "$size" ] && part=0
  fi
  [ $((size - part)) -gt 0 ] && head -c $((size - part)) "$f" >&2
  echo "$part"
}
wait_for() { # run id [follow]: waits until it ends (showing the log when follow is set); prints the status word, "timeout" when the
  # time is up, "unavailable" after three failed polls in a row
  local id=$1 follow=${2:-} deadline=$((SECONDS + ${DF_WAIT:-1800})) s status shown="" offset=0 hdr chunk next held misses=0 pos
  while :; do
    if [ -n "$follow" ]; then # the new part of the log, to stderr, whole lines only
      hdr=$(mktemp); chunk=$(mktemp)
      if api GET "/v1/runs/$id/log?offset=$offset" -D "$hdr" -o "$chunk" 2>/dev/null; then
        next=$(tr -d '\r' <"$hdr" | awk -F': ' 'tolower($1)=="x-log-offset" {print $2}' | tail -1)
        held=$(print_chunk "$chunk" "")
        [ -n "$next" ] && offset=$((next - held))
      fi
      rm -f "$hdr" "$chunk"
    fi
    if s=$(api GET "/v1/runs/$id" 2>/dev/null); then misses=0; else
      misses=$((misses + 1)); [ "$misses" -ge 3 ] && { echo unavailable; return; }
      sleep "${DF_POLL:-10}"; continue
    fi
    status=$(echo "$s" | json status)
    case $status in
      queued) pos=$(echo "$s" | json position); [ "$pos" != "$shown" ] && { echo "$label: waiting in the queue, position $pos" >&2; shown=$pos; } ;;
      running) ;;
      "") echo unavailable; return ;;
      *)
        if [ -n "$follow" ]; then
          chunk=$(mktemp)
          api GET "/v1/runs/$id/log?offset=$offset" -o "$chunk" 2>/dev/null && print_chunk "$chunk" final >/dev/null
          rm -f "$chunk"
        fi
        echo "$status"; return ;;
    esac
    [ "$SECONDS" -ge "$deadline" ] && { echo timeout; return; }
    sleep "${DF_POLL:-10}"
  done
}

case ${1:-} in
  key) content_key "${2:-HEAD}" ;;
  health)
    entry || exit 3
    health_of "$url" "$cacert" ;;
  lookup) lookup "${2:-HEAD}" ;;
  upload) upload "${2:-HEAD}" ;;
  post-commit)
    have_key || exit 0
    state=$(lookup HEAD); state=${state%%|*}
    case $state in passed|running|queued|unavailable) exit 0 ;; esac
    last="$gitdir/$state_file"
    if [ -f "$last" ]; then # the run an earlier commit left pending: "<id>" (or "<url> <id>" of the sharded client; a finished run answers 409)
      read -r a b <"$last"; api DELETE "/v1/runs/${b:-$a}" >/dev/null 2>&1
    fi
    out=$(upload HEAD) || { echo "$(date +%T) $label: could not start the run for $(git rev-parse --short HEAD)" >&2; exit 0; }
    echo "${out%% *}" >"$last"
    echo "$(date +%T) $label: run $out for $(git rev-parse --short HEAD)" ;;
  gate|gate-quick)
    [ "$1" = gate-quick ] && DF_WAIT=${DF_HOOK_WAIT:-45}
    rev=$(git rev-parse "${2:?rev}"); before=${3:-}
    if [ -n "$before" ] && ! echo "$before" | grep -qE '^0+$' && git cat-file -e "$before^{commit}" 2>/dev/null && git diff --quiet "$before" "$rev" -- "${PATHS[@]}"; then exit 0; fi
    have_key || exit 0
    state=$(lookup "$rev"); id=${state#*|}; state=${state%%|*}
    echo "$label: e2e tests of $(git rev-parse --short "$rev"): $state" >&2
    case $state in
      passed) exit 0 ;;
      unavailable) echo "$label: the service is unavailable: not checked, CI will run the e2e tests" >&2; exit 0 ;;
      running|queued) ;;
      failed|none)
        out=$(upload "$rev") || { echo "$label: could not start a run: not checked" >&2; exit 0; }
        id=${out%% *}; [ "${out#* }" = passed ] && exit 0 ;;
    esac
    failures=0; [ "$state" = failed ] && failures=1
    while :; do
      result=$(wait_for "$id")
      case $result in
        passed) echo "$label: the e2e tests passed" >&2; exit 0 ;;
        failed)
          failures=$((failures + 1))
          if [ "$failures" -lt 2 ]; then # once is not a verdict: the classes that passed are stored, only the others run again
            echo "$label: the e2e tests failed once (run $id): running them again" >&2
            out=$(upload "$rev") || { echo "$label: could not start a run: not checked" >&2; exit 0; }
            id=${out%% *}; [ "${out#* }" = passed ] && exit 0
            continue
          fi
          echo "$label: the e2e tests FAILED twice (run $id: $url/v1/runs/$id/log). Fix them, or push anyway with --no-verify." >&2; exit 1 ;;
        timeout) [ "$1" = gate-quick ] && exit 3
          echo "$label: no verdict after ${DF_WAIT:-1800} s: not checked" >&2; exit 0 ;;
        *) echo "$label: no verdict ($result): not checked" >&2; exit 0 ;;
      esac
    done ;;
  run)
    commit=${2:?commit}; out=${3:?junit-dir}; unit_out=${4:-}; unit=${unit_out:+1}
    have_key || { echo "$label: no API key ($key_file)" >&2; exit 3; }
    # exit 4, not 3: this side is broken, so the caller fails instead of quietly falling back (never POST a broken body)
    request=$(run_body "$commit" "$skip" "$unit") && [ -n "$request" ] || { echo "$label: could not build the request: nothing sent" >&2; exit 4; }
    json_tool >/dev/null || { echo "$label: needs jq, node or python3 on PATH to read the service's answers: nothing sent" >&2; exit 4; }
    entry || exit 3
    if body=$(api POST /v1/runs -H 'Content-Type: application/json' --data "$request"); then
      id=$(echo "$body" | json id); status=$(echo "$body" | json status)
    elif [ "$(echo "$body" | json error)" = not-on-main ]; then
      # a branch: its tree goes up instead (the key needs role "branch"; with role "commit" the upload is refused: no verdict)
      echo "$label: $commit is not on main (not-on-main): uploading its tree" >&2
      started=$(upload "$commit" "$unit") || { echo "$label: the coordinator did not take the upload" >&2; exit 3; }
      id=${started%% *}; status=${started#* }
    else
      echo "$label: the coordinator did not take the run: $(echo "$body" | head -c 300)" >&2; exit 3
    fi
    [ -n "$id" ] || { echo "$label: unexpected answer: $(echo "$body" | head -c 300)" >&2; exit 3; }
    echo "$label: run $id ($url/v1/runs/$id)" >&2
    [ "$status" = passed ] || status=$(DF_WAIT=${DF_WAIT:-2400} wait_for "$id" follow)
    mkdir -p "$out"; tmp=$(mktemp -d)
    if [ "$status" = passed ] || [ "$status" = failed ]; then
      if api GET "/v1/runs/$id/results" -o "$tmp/r.tgz" && tar -xzf "$tmp/r.tgz" -C "$tmp"; then
        cp "$tmp"/results/junit/*.xml "$out"/ 2>/dev/null
        [ -d "$tmp/results/logcat" ] && mkdir -p "$out/logcat" && cp -R "$tmp/results/logcat/." "$out/logcat/"
        [ "$status" = passed ] || crash_excerpts "$tmp/results/logcat"
        if [ -n "$unit" ]; then
          # the unit item's verdict: summary.json when it ran in this run, else (answered from the store) its stored reports are a pass
          unit_status=$( [ -f "$tmp/results/summary.json" ] && json AndroidUnitTests/all <"$tmp/results/summary.json" | json status)
          [ -z "$unit_status" ] && [ -d "$tmp/results/unit" ] && unit_status=passed
          if [ -d "$tmp/results/unit" ]; then mkdir -p "$unit_out" && cp -R "$tmp/results/unit/." "$unit_out/"; fi
          [ -f "$tmp/results/unit-gradle.log" ] && mkdir -p "$unit_out" && cp "$tmp/results/unit-gradle.log" "$unit_out/"
          echo "$label: unit tests: ${unit_status:-no verdict}" >&2
          case $unit_status in passed|failed) ;; *) status=unit-missing ;; esac
          [ "$unit_status" = failed ] && status=failed
        fi
      else
        echo "$label: could not fetch the results of run $id" >&2
        [ -n "$unit" ] && status=no-results  # no unit reports: SonarQube would miss its coverage
      fi
    fi
    rm -rf "$tmp"
    echo "$label: $status" >&2
    case $status in passed) exit 0 ;; failed) exit 1 ;; *) exit 3 ;; esac ;;
  smoke)
    kind=${2:?environment}; app=${3:?app.apk}; smoke_apk=${4:?smoke.apk}; login=${5:?login file}; out=${6:?junit-dir}
    have_key || { echo "$label: no API key ($key_file)" >&2; exit 3; }
    case " $smoke_kinds " in *" $kind "*) ;; *) echo "$label: smoke needs one of: $smoke_kinds" >&2; exit 4 ;; esac
    for f in "$app" "$smoke_apk" "$login"; do [ -s "$f" ] || { echo "$label: $(basename "$f") is missing or empty: nothing sent" >&2; exit 4; }; done
    json_tool >/dev/null || { echo "$label: needs jq, node or python3 on PATH to read the service's answers: nothing sent" >&2; exit 4; }
    if [ -n "$smoke_url" ]; then url=$smoke_url; cacert=$smoke_cacert; fi
    entry || exit 3
    work=$(umask 077; mktemp -d)
    trap 'rm -rf "$work"' EXIT
    # the request body: a tar of exactly app.apk, smoke.apk and login, in a private directory; the authorization header from a file
    # COPYFILE_DISABLE: macOS tar would add AppleDouble "._name" members for files with extended attributes, which the coordinator refuses (no effect on GNU tar)
    mkdir "$work/files"; ln "$app" "$work/files/app.apk" 2>/dev/null || cp "$app" "$work/files/app.apk"
    ln "$smoke_apk" "$work/files/smoke.apk" 2>/dev/null || cp "$smoke_apk" "$work/files/smoke.apk"
    cp "$login" "$work/files/login"
    COPYFILE_DISABLE=1 tar -cf "$work/body.tar" -C "$work/files" app.apk smoke.apk login || { echo "$label: could not pack the request" >&2; exit 4; }
    app_sha=$(sha256 <"$app"); smoke_sha=$(sha256 <"$smoke_apk")
    printf 'Authorization: Bearer %s\n' "$(tr -d '[:space:]' <"$key_file")" >"$work/auth"
    t=(); [ -n "$cacert" ] && t=(--cacert "$cacert")
    body=$(curl -sS --fail-with-body --max-time "${DF_SMOKE_UPLOAD_SECONDS:-600}" --connect-timeout 8 ${t[@]+"${t[@]}"} -X POST -H "@$work/auth" \
      -H 'Content-Type: application/x-tar' --data-binary @"$work/body.tar" "$url/v1/smoke?environment=$kind&app_sha256=$app_sha&smoke_sha256=$smoke_sha") \
      || { echo "$label: the coordinator did not take the smoke run: $(echo "$body" | head -c 300)" >&2; exit 3; }
    rm -rf "$work/files" "$work/body.tar"
    id=$(echo "$body" | json id)
    [ -n "$id" ] || { echo "$label: unexpected answer: $(echo "$body" | head -c 300)" >&2; exit 3; }
    echo "$label: smoke run $id ($url/v1/runs/$id), $kind, app.apk sha256 $app_sha" >&2
    status=$(DF_WAIT=${DF_SMOKE_WAIT:-1500} wait_for "$id" follow)
    mkdir -p "$out"
    if [ "$status" = passed ] || [ "$status" = failed ]; then
      if api GET "/v1/runs/$id/results" -o "$work/r.tgz" && tar -xzf "$work/r.tgz" -C "$work"; then
        cp "$work"/results/junit/*.xml "$out"/ 2>/dev/null
        [ -d "$work/results/logcat" ] && mkdir -p "$out/logcat" && cp -R "$work/results/logcat/." "$out/logcat/"
        [ -f "$work/results/smoke-failure.png" ] && cp "$work/results/smoke-failure.png" "$out/"
      else
        echo "$label: could not fetch the results of run $id" >&2
      fi
    fi
    echo "$label: smoke $kind: $status" >&2
    case $status in passed) exit 0 ;; failed) exit 1 ;; *) exit 3 ;; esac ;;
  *) sed -n '2,/^set -uo/p' "$0" | sed '$d' | cut -c3-; exit 2 ;;
esac
