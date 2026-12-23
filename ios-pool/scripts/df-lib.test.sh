#!/usr/bin/env bash
# Tests ios-pool/scripts/df-lib.sh: the legacy-name bridge, the project file, the hook runner (missing, not executable, writable, failing,
# timeout, stdout), and the name gate: the generic scripts hold no first-deployment name outside lines marked COMPAT(legacy).
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
failures=0
ok() { echo "  ok   $1"; }
bad() { echo "  FAIL $1" >&2; failures=$((failures + 1)); }
export HOME="$tmp/home"; mkdir -p "$HOME"

# the legacy names map to the DF_IOS_* ones, and the DF_IOS_* name wins
out=$(env -i HOME="$HOME" PATH="$PATH" DF_IOS_PROJECT_ENV= BZ_POOL_POLL=7 BZ_POOL_WAIT=9 DF_IOS_POOL_WAIT=11 IOS_UI_LOCK_DIR=/x/lock bash -c "source '$here/df-lib.sh'; df_config; echo \$DF_IOS_POOL_POLL \$DF_IOS_POOL_WAIT \$DF_IOS_UI_LOCK_DIR")
[ "$out" = "7 11 /x/lock" ] && ok "legacy BZ_* names are mapped, DF_IOS_* wins" || bad "compat: $out"
out=$(env -i HOME="$HOME" PATH="$PATH" DF_IOS_PROJECT_ENV= bash -c "source '$here/df-lib.sh'; df_config; echo \"\$DF_IOS_SIM_PREFIX;\$DF_IOS_POOL_KEY_FILE;\$DF_IOS_UI_LOCK_DIR\"")
[ "$out" = "DF Pool;$HOME/.config/device-farm/ios-pool.key;/Users/Shared/device-farm-locks/ios-ui.lock" ] && ok "generic defaults" || bad "defaults: $out"

# the project file fills only what is empty, ignores other shapes, expands ${HOME}
cat >"$tmp/project.env" <<'ENV'
# comment
DF_IOS_PROJECT=Foo.xcodeproj
DF_IOS_SCHEME=FooScheme
DF_IOS_POOL_KEY_FILE=${HOME}/k
SOMETHING_ELSE=1
not a setting
ENV
out=$(env -i HOME="$HOME" PATH="$PATH" DF_IOS_PROJECT_ENV="$tmp/project.env" DF_IOS_SCHEME=Mine bash -c "source '$here/df-lib.sh'; df_config; echo \$DF_IOS_PROJECT \$DF_IOS_SCHEME \$DF_IOS_POOL_KEY_FILE \${SOMETHING_ELSE:-unset}")
[ "$out" = "Foo.xcodeproj Mine $HOME/k unset" ] && ok "project file: fills the empty, the environment wins, other lines ignored" || bad "project file: $out"
env -i HOME="$HOME" PATH="$PATH" DF_IOS_PROJECT_ENV= bash -c "source '$here/df-lib.sh'; df_require DF_IOS_PROJECT" >/dev/null 2>"$tmp/req.err" \
  && bad "df_require passed with nothing set" || { grep -q "DF_IOS_PROJECT is not set" "$tmp/req.err" && ok "df_require names the missing setting"; }

# hooks
hk=$tmp/hooks; mkdir -p "$hk"; chmod 755 "$hk"
run_hook() { env -i HOME="$HOME" PATH="$PATH" DF_HOOKS_DIR="$hk" DF_HOOK_TIMEOUT="${T:-5}" bash -c "source '$here/df-lib.sh'; df_run_hook $1; rc=\$?; echo \"rc=\$rc out=[\$df_hook_out]\""; }
[ "$(run_hook build)" = "rc=0 out=[]" ] && ok "no hook for the slot: nothing runs, passes" || bad "no hook"
printf '#!/bin/bash\necho "ARG -a"; echo "ARG b=c"; echo "got $1"\n' >"$hk/build"; chmod 755 "$hk/build"
out=$(run_hook "build x"); [[ "$out" == *"rc=0 out=[ARG -a"*"ARG b=c"*"got x]" ]] && ok "hook output is returned, argv passed" || bad "hook out: $out"
printf '#!/bin/bash\nexit 3\n' >"$hk/pre-run"; chmod 755 "$hk/pre-run"
[ "$(run_hook pre-run)" = "rc=3 out=[]" ] && ok "a failing hook's exit code is returned" || bad "exit code: $(run_hook pre-run)"
printf '#!/bin/bash\nsleep 30\n' >"$hk/post-run"; chmod 755 "$hk/post-run"
T=1 run_hook post-run | grep -q "rc=124" && ok "a slow hook is stopped (124)" || bad "timeout"
printf '#!/bin/bash\necho ran\n' >"$hk/ro"; chmod 644 "$hk/ro"
run_hook ro | grep -q "not an executable file: skipped.*rc=0\|not an executable file: skipped" && ok "a non-executable hook is skipped" || bad "not executable: $(run_hook ro)"
printf '#!/bin/bash\necho ran\n' >"$hk/gw"; chmod 775 "$hk/gw"
out=$(run_hook gw); [[ "$out" == *"writable: skipped"* && "$out" != *ran* ]] && ok "a group-writable hook is skipped" || bad "group-writable: $out"
chmod 755 "$hk/gw"; chmod 777 "$hk"
out=$(run_hook gw); [[ "$out" == *"writable: skipped"* ]] && ok "a world-writable hooks directory is skipped" || bad "dir writable: $out"
chmod 755 "$hk"

# the name gate: the generic scripts name no project of the first deployment, unless the line says COMPAT(legacy) (the repository's own gate,
# scripts/check-internal-names.sh, checks hosts and addresses). Patterns are built from pieces so that this file does not match itself.
gate='ba''by-?z''zz|\bBZ_|bz-pool|bz_pool|BZ Po''ol'
bad_lines=$(grep -nEi "$gate" "$here"/*.sh "$here"/*.py 2>/dev/null \
  | grep -v '\.test\.sh:' | grep -v 'COMPAT(legacy)' || true)
[ -z "$bad_lines" ] && ok "name gate: no first-deployment name outside COMPAT(legacy) lines" || { bad "name gate"; echo "$bad_lines" >&2; }

[ "$failures" -eq 0 ] && echo "df-lib: all tests passed" || { echo "$failures failure(s)" >&2; exit 1; }
