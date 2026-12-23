# Sourced by the iOS pool scripts (pool-test.sh, pool-dispatch.sh, pool-service-run.sh, pool-remote-run.sh, ui-lock.sh): the one place of
# the configuration names, the project file, the legacy-name bridge and the hook runner. Interface: README.md in this directory.
# shellcheck shell=bash

# Where the scripts are (the directory of the script that sourced this file) and the project the tests belong to: DF_IOS_PROJECT_DIR, else the
# caller's current directory (the pool service runs its scripts with the work tree's project directory as cwd).
df_scripts_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

# The legacy names still work, mapped to the DF_IOS_* ones here and nowhere else (every line that names one says COMPAT(legacy), which the name gate in
# df-lib.test.sh allows). Remove with the next release, after every host's service config and every caller pass DF_IOS_*.
df_compat_env() {
  local pair df legacy
  local pairs=(
    DF_IOS_POOL_KEY_FILE:BZ_POOL_KEY_FILE DF_IOS_POOL_CACERT:BZ_POOL_CACERT DF_IOS_POOL_POLL:BZ_POOL_POLL  # COMPAT(legacy)
    DF_IOS_POOL_WAIT:BZ_POOL_WAIT DF_IOS_POOL_TIMEOUT:BZ_POOL_TIMEOUT DF_IOS_FOLLOW_POLL:BZ_FOLLOW_POLL  # COMPAT(legacy)
    DF_IOS_UI_LOCK_DIR:IOS_UI_LOCK_DIR  # COMPAT(legacy)
  )
  for pair in "${pairs[@]}"; do
    df=${pair%%:*}; legacy=${pair#*:}
    if [ -z "${!df:-}" ] && [ -n "${!legacy:-}" ]; then export "$df=${!legacy}"; fi
  done
}

# df_load_project: the project's own defaults, a file of NAME=value lines (names DF_IOS_*, no quotes, ${HOME} the only expansion), read from
# DF_IOS_PROJECT_ENV or, when that is unset, ../private/project.env beside the scripts (the repository's layout). A variable that is already
# set (the service's configuration, the caller) always wins; the file only fills what is empty. A line of another shape is ignored.
df_load_project() {
  local file=${DF_IOS_PROJECT_ENV-$df_scripts_dir/../private/project.env} line name value
  [ -f "$file" ] || return 0
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in ''|'#'*) continue ;; esac
    name=${line%%=*}; value=${line#*=}
    [[ "$name" =~ ^DF_IOS_[A-Z0-9_]+$ ]] || continue
    value=${value//\$\{HOME\}/$HOME}
    if [ -z "${!name:-}" ]; then export "$name=$value"; fi
  done <"$file"
}

# df_config: the compatibility mapping, the project file, then the generic defaults of what no project file needs to say
df_config() {
  df_compat_env
  df_load_project
  : "${DF_IOS_SIM_PREFIX:=DF Pool}"                       # Simulators are named "<prefix> <n>"
  : "${DF_IOS_UI_LOCK_DIR:=/Users/Shared/device-farm-locks/ios-ui.lock}"
  : "${DF_IOS_POOL_KEY_FILE:=$HOME/.config/device-farm/ios-pool.key}"
  export DF_IOS_SIM_PREFIX DF_IOS_UI_LOCK_DIR DF_IOS_POOL_KEY_FILE
  # the project's own names (DF_IOS_PROJECT, _SCHEME, _UI_TARGET, _UNIT_TARGET, _APP_ID, _PROBE_TEST) have no generic default: df_require says so
}

# df_require NAME...: stop with a clear message when a project setting is empty
df_require() {
  local n
  for n in "$@"; do
    [ -n "${!n:-}" ] || { echo "${0##*/}: $n is not set (the service config key, the caller's environment or the project file DF_IOS_PROJECT_ENV)" >&2; return 1; }
  done
}

# df_seed_file: the durations seed the plan starts from (DF_IOS_DURATIONS_SEED, or ../private/ui-class-durations.json beside the scripts);
# a missing file is fine (the plan then falls back to the number of tests)
df_seed_file() {
  if [ -n "${DF_IOS_DURATIONS_SEED:-}" ]; then echo "$DF_IOS_DURATIONS_SEED"; return; fi
  echo "$df_scripts_dir/../private/ui-class-durations.json"
}

# with_timeout <seconds> <command...>: the command, stopped (its children too) when it takes longer; 124 then
with_timeout() {
  local limit=$1; shift
  "$@" & local pid=$!
  ( sleep "$limit"; pkill -TERM -P "$pid" 2>/dev/null; kill -TERM "$pid" 2>/dev/null; sleep 5; pkill -KILL -P "$pid" 2>/dev/null; kill -KILL "$pid" 2>/dev/null ) >/dev/null 2>&1 &
  local watch=$!
  wait "$pid"; local rc=$?
  kill "$watch" 2>/dev/null; wait "$watch" 2>/dev/null
  [ "$rc" -ge 128 ] && return 124
  return $rc
}

# --- hooks: executables of the hooks directory, run as the pool's own account (never a string a caller sent) --------------------------
# df_hooks_dir: DF_HOOKS_DIR, else ../private/hooks.d beside the scripts when it exists (the repository's layout; COMPAT until the service
# passes DF_HOOKS_DIR), else none.
df_hooks_dir() {
  if [ -n "${DF_HOOKS_DIR:-}" ]; then echo "$DF_HOOKS_DIR"; return; fi
  [ -d "$df_scripts_dir/../private/hooks.d" ] && echo "$df_scripts_dir/../private/hooks.d"
  return 0
}

# df_hook_path <slot>: prints the hook's path and returns 0 when the slot has a usable hook; returns 1 when there is none, and 2 (with a
# "skipped" line) when there is one that must not run: not a regular executable file, or it or its directory is group- or world-writable.
df_hook_path() {
  local dir hook
  dir=$(df_hooks_dir); [ -n "$dir" ] || return 1
  hook="$dir/$1"
  [ -e "$hook" ] || return 1
  if [ ! -f "$hook" ] || [ ! -x "$hook" ]; then echo "pool: hook $hook is not an executable file: skipped"; return 2; fi
  if [ -n "$(find "$hook" -maxdepth 0 \( -perm -g+w -o -perm -o+w \) 2>/dev/null)" ] ||
     [ -n "$(find "$dir" -maxdepth 0 \( -perm -g+w -o -perm -o+w \) 2>/dev/null)" ]; then
    echo "pool: hook $hook (or its directory) is group- or world-writable: skipped"; return 2
  fi
  echo "$hook"
}

# df_hook_env <udid> <scratch> <command...>: the hook contract's variables around a command (pool-test.sh sets xctestrun, results, stamp, hook_state)
df_hook_env() {
  DF_UDID=$1 DF_XCTESTRUN=${xctestrun:-} DF_RESULTS_DIR=${results:-} DF_STAMP=${stamp:-} DF_STATE_DIR=${hook_state:-} DF_SCRATCH_DIR=$2 \
    DF_IOS_PROJECT=${DF_IOS_PROJECT:-} DF_IOS_SCHEME=${DF_IOS_SCHEME:-} \
    DF_IOS_UI_TARGET=${DF_IOS_UI_TARGET:-} DF_IOS_UNIT_TARGET=${DF_IOS_UNIT_TARGET:-} DF_IOS_APP_ID=${DF_IOS_APP_ID:-} "${@:3}"
}

# df_run_hook <slot> [args...]: runs a hook once, with a time limit (DF_HOOK_TIMEOUT, default 300 s), its stdout in $df_hook_out.
# Returns 0 when it passed or there is none to run, 124 on a timeout, else the hook's exit code.
df_run_hook() {
  local slot=$1 hook rc; shift
  df_hook_out=
  hook=$(df_hook_path "$slot"); rc=$?
  if [ "$rc" -eq 2 ]; then echo "$hook"; return 0; fi
  [ "$rc" -eq 0 ] || return 0
  local out; out=$(mktemp)
  with_timeout "${DF_HOOK_TIMEOUT:-300}" "$hook" "$@" >"$out"; rc=$?
  df_hook_out=$(cat "$out"); rm -f "$out"
  return $rc
}
