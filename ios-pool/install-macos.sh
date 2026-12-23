#!/bin/bash
# Installs the iOS pool service on a Mac with Apple silicon: a coordinator or a worker. Run it as an administrator, with sudo.
# It is idempotent: a reinstall keeps keys, certificate and state.
#
#   ios-pool/install-macos.sh [--defaults <file>] [--listen 0.0.0.0:8443] [--san IP:192.0.2.10,DNS:mac1.local]
#                             [--add-key <id>:<role>]... [--dispatch "<host specs>"] [--device https://127.0.0.1:8445]
#                             [--config <file>]... [--scripts-dir <dir>] [--hooks-dir <dir>]... [--durations <file>]
#   ios-pool/install-macos.sh --help
#
# --defaults <file>: shell assignments for what is your project's, not the code's (CONFIG.md "Installing"): ACCOUNT (the role account,
#   default _dfpool), ACCOUNT_HOME (/var/lib/device-farm), STATE (/var/lib/device-farm/ios-pool), CODE (/opt/device-farm-ios-pool),
#   LABEL (the LaunchDaemon, org.device-farm.ios-pool-service), DEPLOY_KEY (the read-only git deploy key, default
#   $ACCOUNT_HOME/.ssh/id_ed25519), DEFAULT_KEYS (the keys a first install creates, "<id>:<role> ...", default none), SAN_NAMES (extra DNS
#   names of the certificate). Keep the file next to your own configuration.
# --config <file>: the pool's configuration (JSON, CONFIG.md). Repeatable: later files win, key by key. The merge is installed owned by
#   root, mode 0644, as $STATE/pool.conf, so the code and its configuration deploy together. The settings that name your project (Xcode
#   project, scheme, targets, app id, ...) have no default: a first install without --config and without an existing pool.conf is refused.
# --favicon <file>: the dashboard's icon (.ico .png .svg .jpg .jpeg .gif, CONFIG.md "favicon"), installed owned by root, mode 0644, as
#   $CODE/favicon.<ext>; sets "favicon" in pool.conf (after the --config files, so it wins). Without the option an existing setting stays.
#   This repository ships no icon.
# --scripts-dir <dir> / --hooks-dir <dir>: the pool scripts (default: scripts/ next to this file) and the hooks (default: hooks.d/ next to
#   it) are copied, owned by root, to $CODE/scripts and $CODE/hooks.d, where the service's `scripts_dir` and `hooks_dir` default to.
#   --hooks-dir is repeatable: the directories are laid over each other in order (your hooks after the generic ones). The scripts are given
#   nothing from a checkout, so your hooks and durations must be passed here.
# --durations <file>: your seed of per-class durations (JSON), installed owned by root as $CODE/durations-seed.json.
# --dispatch makes this Mac the coordinator: one entry point, one queue over the Simulators of all Macs, e.g.
#   --dispatch "local:6:1.2:iOS-27-2 https://192.0.2.11:8443|2|1|iOS-27-2 https://192.0.2.12:8443|2|1|iOS-27-2".
#   The other Macs run the plain worker service. The coordinator's key for the workers goes to $STATE/worker-key and the workers'
#   certificates (one PEM file) to $STATE/worker-cert.pem, owner $ACCOUNT, mode 0600.
# --device points the coordinator at a device worker (install-device-worker.sh, README "The device lane"): the classes of your
#   `device_labels_file` run on the attached iPhone while it answers, else on the Simulators. Its key and certificate are
#   $STATE/device-key and $STATE/device-cert.pem, which install-device-worker.sh writes. A reinstall rewrites the LaunchDaemon from its
#   options, so pass the same --dispatch and --device every time.
#
# What it creates: $CODE (the code, the scripts and the hooks, owned by root), $STATE (state, owned by $ACCOUNT, no login), a self-signed TLS
# certificate (a client or the reverse proxy pins it), API keys (only hashes in keys.json; the plaintext of a new key is written to
# $STATE/new-key-<id>.txt, mode 0600, owner root: move it to its user and delete it, never paste it anywhere), a deploy key for $ACCOUNT
# (its PUBLIC key is printed: add it as a READ-ONLY deploy key of your repository) and the LaunchDaemon $LABEL.
# It never gives the account administrator rights, keychain items or Apple credentials.
set -euo pipefail
usage() {
  cat <<'USAGE'
usage: install-macos.sh [--defaults <file>] [--listen host:port] [--san <list>] [--add-key <id>:<role>]...
                        [--dispatch "<host specs>"] [--device <url>] [--config <file>]... [--favicon <file>] [--scripts-dir <dir>]
                        [--hooks-dir <dir>]... [--durations <file>]
Installs the iOS pool service on a Mac with Apple silicon (run as an administrator; it uses sudo). See CONFIG.md "Installing".
USAGE
}
here=$(cd "$(dirname "$0")" && pwd)
service_src=$here/service; shared_src=$here/../shared; device_src=$here/device-worker
args=("$@")  # the options are consumed below; the sudo re-exec needs them
listen=0.0.0.0:8443; san_opt=""; dispatch=""; device=""; config_files=(); favicon_opt=; defaults_file=""; hooks_opts=(); scripts_opt=""; durations_opt=""; keys_to_add=()
while [ $# -gt 0 ]; do case $1 in
  --listen) listen=$2; shift 2 ;; --dispatch) dispatch=$2; shift 2 ;; --device) device=$2; shift 2 ;; --san) san_opt=$2; shift 2 ;;
  --config) config_files+=("$2"); shift 2 ;; --defaults) defaults_file=$2; shift 2 ;; --hooks-dir) hooks_opts+=("$2"); shift 2 ;; --durations) durations_opt=$2; shift 2 ;;
  --favicon) favicon_opt=$2; shift 2 ;; --scripts-dir) scripts_opt=$2; shift 2 ;; --add-key) keys_to_add+=("$2"); shift 2 ;;
  -h|--help) usage; exit 0 ;;
  *) usage >&2; echo "unknown option $1" >&2; exit 2 ;; esac; done
# Python with OpenSSL 3 when Homebrew has it: the system Python's LibreSSL 2.8 fails the TLS handshake with this certificate
python=/usr/bin/python3; [ -x /opt/homebrew/bin/python3 ] && python=/opt/homebrew/bin/python3
# what is a project's: generic defaults, then the --defaults file (shell assignments)
ACCOUNT=_dfpool; ACCOUNT_HOME=/var/lib/device-farm; STATE=/var/lib/device-farm/ios-pool; CODE=/opt/device-farm-ios-pool
LABEL=org.device-farm.ios-pool-service; DEPLOY_KEY=; DEFAULT_KEYS=; SAN_NAMES=
if [ -n "$defaults_file" ]; then
  [ -f "$defaults_file" ] || { echo "--defaults: $defaults_file is not a file" >&2; exit 2; }
  # shellcheck disable=SC1090
  . "$defaults_file"
fi
account=$ACCOUNT; state=$STATE; code=$CODE; label=$LABEL; account_home=$ACCOUNT_HOME; deploy_key=${DEPLOY_KEY:-$ACCOUNT_HOME/.ssh/id_ed25519}
[[ $account =~ ^_?[a-z][a-z0-9_-]{0,30}$ && $state =~ ^/[A-Za-z0-9._/-]+$ && $code =~ ^/[A-Za-z0-9._/-]+$ && $account_home =~ ^/[A-Za-z0-9._/-]+$ && $label =~ ^[A-Za-z0-9._-]+$ ]] \
  || { echo "the defaults file sets an unusable ACCOUNT, STATE, CODE, ACCOUNT_HOME or LABEL" >&2; exit 2; }
favicon_ext=
if [ -n "$favicon_opt" ]; then  # the dashboard's icon (CONFIG.md "favicon"): the project's file, none ships with the pool
  [ -f "$favicon_opt" ] || { echo "--favicon: $favicon_opt is not a file" >&2; exit 2; }
  favicon_ext=$(printf '%s' "${favicon_opt##*.}" | tr 'A-Z' 'a-z')
  case $favicon_ext in ico|png|svg|jpg|jpeg|gif) ;; *) echo "--favicon: the file must end in .ico, .png, .svg, .jpg, .jpeg or .gif" >&2; exit 2 ;; esac
fi
ip=$(ipconfig getifaddr "$(route -n get default 2>/dev/null | awk '/interface:/ {print $2}')" 2>/dev/null || true)
san="${san_opt:-IP:${ip:-127.0.0.1},IP:127.0.0.1,DNS:$(hostname -s).local${SAN_NAMES:+,$SAN_NAMES}}"
dscl . -read /Users/$account >/dev/null 2>&1 || { echo "role account $account does not exist: create it first (no login, no admin; CONFIG.md \"Installing\")" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || { exec sudo -n "$0" ${args[@]+"${args[@]}"}; }

for f in ${config_files[@]+"${config_files[@]}"}; do [ -f "$f" ] || { echo "--config: $f is not a file" >&2; exit 2; }; done
[ ${#config_files[@]} -gt 0 ] || [ -f "$state/pool.conf" ] || { echo "no configuration: pass --config <project file> (the settings that name the project have no default; CONFIG.md)" >&2; exit 2; }
scripts_src=${scripts_opt:-$here/scripts}; hooks_srcs=(); [ ${#hooks_opts[@]} -gt 0 ] && hooks_srcs=("${hooks_opts[@]}") || hooks_srcs=("$here/hooks.d")
[ -z "$scripts_opt" ] || [ -d "$scripts_opt" ] || { echo "--scripts-dir: $scripts_opt is not a directory" >&2; exit 2; }
for d in ${hooks_opts[@]+"${hooks_opts[@]}"}; do [ -d "$d" ] || { echo "--hooks-dir: $d is not a directory" >&2; exit 2; }; done
[ -z "$durations_opt" ] || [ -f "$durations_opt" ] || { echo "--durations: $durations_opt is not a file" >&2; exit 2; }
install -d -o root -g wheel -m 0755 "$code"
install -o root -g wheel -m 0755 "$service_src/ios_pool_service.py" "$code/ios_pool_service.py"
for m in memory_guard df_config df_favicon df_oidc df_localauth; do
  install -o root -g wheel -m 0644 "$shared_src/$m.py" "$code/$m.py"
done
install -o root -g wheel -m 0755 "$device_src/device-test.sh" "$code/device-test.sh"
# the scripts and hooks run as the role account: root-owned and not writable by it, and never taken from a commit's work tree
install_tree() {  # <destination dir> <source dir>...: copies the regular files, replacing the destination's content (later sources win)
  local dest=$1 src; shift
  rm -rf "$dest"; install -d -o root -g wheel -m 0755 "$dest"
  for src in "$@"; do if [ -d "$src" ]; then install_one "$src" "$dest"; fi; done
}
install_one() {  # <source dir> <destination dir>
  (cd "$1" && find . -type f ! -name 'test_*' ! -name '*.test.sh' ! -name '__pycache__' ! -path '*/__pycache__/*') | while read -r f; do
    install -d -o root -g wheel -m 0755 "$2/$(dirname "$f")"
    if [ -x "$1/$f" ]; then install -o root -g wheel -m 0755 "$1/$f" "$2/$f"; else install -o root -g wheel -m 0644 "$1/$f" "$2/$f"; fi
  done
}
if [ -d "$scripts_src" ]; then install_tree "$code/scripts" "$scripts_src"; echo "scripts installed: $code/scripts"; fi
install_tree "$code/hooks.d" "${hooks_srcs[@]}"; echo "hooks installed: $code/hooks.d"
if [ -n "$durations_opt" ]; then install -o root -g wheel -m 0644 "$durations_opt" "$code/durations-seed.json"; echo "durations seed installed: $code/durations-seed.json"; fi
install -d -o $account -g staff -m 0700 "$account_home" "$state" "$state/tls" "$state/runs"
[ -d "$account_home/.ssh" ] || install -d -o $account -g staff -m 0700 "$account_home/.ssh"

if [ ${#config_files[@]} -gt 0 ]; then  # root-owned and not writable by the role account: a run cannot change the pool's configuration
  "$python" - "$state/pool.conf.new" "${config_files[@]}" <<'PY' || { echo "--config: not a JSON object" >&2; exit 2; }
import json, sys
out, merged = sys.argv[1], {}
for path in sys.argv[2:]:
    data = json.load(open(path))
    assert isinstance(data, dict), path
    merged.update(data)
json.dump(merged, open(out, "w"), indent=2)
PY
  install -o root -g wheel -m 0644 "$state/pool.conf.new" "$state/pool.conf"; rm -f "$state/pool.conf.new"
  echo "configuration installed: $state/pool.conf (from ${config_files[*]})"
fi

if [ -n "$favicon_opt" ]; then  # root-owned like the code; the setting goes into pool.conf after the --config files, so it wins
  rm -f "$code"/favicon.*
  install -o root -g wheel -m 0644 "$favicon_opt" "$code/favicon.$favicon_ext"
  "$python" - "$state/pool.conf" "$code/favicon.$favicon_ext" <<'PY' || { echo "--favicon: pool.conf is not a JSON object" >&2; exit 2; }
import json, os, sys
path, icon = sys.argv[1:3]
data = json.load(open(path)) if os.path.exists(path) else {}
assert isinstance(data, dict), path
data["favicon"] = icon
json.dump(data, open(path + ".new", "w"), indent=2)
PY
  install -o root -g wheel -m 0644 "$state/pool.conf.new" "$state/pool.conf"; rm -f "$state/pool.conf.new"
  echo "dashboard icon installed: $code/favicon.$favicon_ext"
fi

if [ ! -f "$state/tls/cert.pem" ]; then
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 825 -subj "/CN=ios-pool-$(hostname -s)" -addext "subjectAltName=$san" \
    -keyout "$state/tls/key.pem" -out "$state/tls/cert.pem" 2>/dev/null
  chown $account:staff "$state/tls/key.pem" "$state/tls/cert.pem"; chmod 0600 "$state/tls/key.pem"; chmod 0644 "$state/tls/cert.pem"
  echo "certificate created (SAN $san); pin it with: $state/tls/cert.pem"
fi

[ -f "$state/keys.json" ] || { printf '{"keys":[]}\n' >"$state/keys.json"; chown $account:staff "$state/keys.json"; chmod 0600 "$state/keys.json"; }
[ ${#keys_to_add[@]} -eq 0 ] && [ -n "$DEFAULT_KEYS" ] && [ "$(grep -c '"id"' "$state/keys.json")" = 0 ] && keys_to_add=($DEFAULT_KEYS)
for spec in ${keys_to_add[@]+"${keys_to_add[@]}"}; do
  id=${spec%%:*}; role=${spec#*:}
  [[ $id =~ ^[a-z0-9-]{1,32}$ ]] && [[ $role =~ ^[a-z][a-z0-9-]{0,31}$ ]] || { echo "--add-key <id>:<role> (commit, upload, branch or coordinator), got $spec" >&2; exit 2; }
  key=$(openssl rand -hex 32)
  (umask 077; printf '%s\n' "$key" >"$state/new-key-$id.txt")
  "$python" - "$state/keys.json" "$id" "$role" "$(printf %s "$key" | shasum -a 256 | cut -d' ' -f1)" <<'PY'
import json, sys
path, kid, role, digest = sys.argv[1:]
data = json.load(open(path))
data["keys"] = [k for k in data.get("keys", []) if k.get("id") != kid] + [{"id": kid, "role": role, "sha256": digest}]
json.dump(data, open(path, "w"), indent=2)
PY
  chown $account:staff "$state/keys.json"; chmod 0600 "$state/keys.json"
  echo "API key '$id' (role $role) created: plaintext in $state/new-key-$id.txt (root only); move it to its consumer and delete it"
done

if [ ! -f "$deploy_key" ]; then
  sudo -u $account ssh-keygen -q -t ed25519 -N "" -C "ios-pool-service@$(hostname -s)" -f "$deploy_key"
  echo "deploy key created; add this PUBLIC key as a read-only deploy key of the repository:"; cat "$deploy_key.pub"
fi

cat >"/Library/LaunchDaemons/$label.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>Label</key><string>$label</string>
	<key>UserName</key><string>$account</string>
	<key>ProgramArguments</key><array><string>$python</string><string>$code/ios_pool_service.py</string></array>
	<key>EnvironmentVariables</key><dict>
		<key>HOME</key><string>$account_home</string>
		<key>PATH</key><string>/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:/opt/homebrew/bin</string>
		<key>DF_IOS_HOME</key><string>$state</string>
		<key>DF_IOS_LISTEN</key><string>$listen</string>
		<key>DF_IOS_DISPATCH_HOSTS</key><string>$dispatch</string>
		<key>DF_IOS_DEVICE_URL</key><string>$device</string>
	</dict>
	<key>WorkingDirectory</key><string>$account_home</string>
	<key>RunAtLoad</key><true/>
	<key>KeepAlive</key><true/>
	<key>ThrottleInterval</key><integer>30</integer>
	<key>StandardOutPath</key><string>$state/service.log</string>
	<key>StandardErrorPath</key><string>$state/service.log</string>
</dict>
</plist>
PLIST
chown root:wheel "/Library/LaunchDaemons/$label.plist"; chmod 0644 "/Library/LaunchDaemons/$label.plist"
plutil -lint "/Library/LaunchDaemons/$label.plist" >/dev/null
launchctl bootout system/$label 2>/dev/null || true
# bootstrap right after bootout fails with "5: Input/output error" while the old instance is still stopping: a few tries
for try in 1 2 3 4 5 6; do
  launchctl bootstrap system "/Library/LaunchDaemons/$label.plist" 2>/dev/null && break
  [ "$try" = 6 ] && { echo "launchctl bootstrap failed: start it with sudo launchctl bootstrap system /Library/LaunchDaemons/$label.plist" >&2; exit 1; }
  sleep 3
done
echo "service loaded: $label on $listen"
