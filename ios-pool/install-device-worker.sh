#!/bin/bash
# Installs the iOS pool's DEVICE WORKER on the Mac the iPhone is plugged into (README "The device lane"). Run it as an administrator on
# that Mac; it uses sudo.
#   ios-pool/install-device-worker.sh plan   [options]   checks everything and prints what apply would do; changes nothing
#   ios-pool/install-device-worker.sh apply  [options]   does it (idempotent)
#   ios-pool/install-device-worker.sh remove [options]   unloads the LaunchAgent and removes its plist (the state, the keys and the
#                                                        coordinator's copies of them stay; delete them by hand when you retire the lane)
#   ios-pool/install-device-worker.sh --help
# Options: --defaults <file> (your names, below)  --udid <UDID> (required, or `device_udid` in a --config file)  --user <device account>
#   --port 8445  --listen 127.0.0.1  --config <file> (repeatable)  --name <name>  --metrics-file <path>
#   --defaults: shell assignments like install-macos.sh's: ACCOUNT, STATE, CODE (the coordinator's role account, state directory and code
#   directory) and DEVICE_USER (the standard account the phone's signing belongs to, default _dfdevice), DEVICE_STATE_NAME (the worker's
#   state folder under ~/Library/Application Support, default device-farm-ios-worker), DEVICE_LABEL (the LaunchAgent label, default
#   org.device-farm.ios-device-worker)
#   --name: one more phone (README "More than one phone"). Each phone has its own worker: with a name, the LaunchAgent is
#   <DEVICE_LABEL>.<name>, the state folder <DEVICE_STATE_NAME>-<name>, the coordinator's key $STATE/device-key-<name> and the certificate
#   device-cert-<name>.pem (and its own --port). Without a name (the first phone) the plain names are used. The coordinator lists the
#   phone in `device_urls` as "<name>=<url>".
#   --config: JSON settings files (CONFIG.md), merged and installed owned by root, mode 0644, as <state>/pool.conf. The worker needs your
#   Xcode names, the signing profiles and team, and `device_build_settings`: without a pool.conf the worker does not start.
#   --metrics-file: node_exporter textfile for the phone's power metrics; the account must be able to write it. Empty = none.
#   --listen: the address the worker listens on and its certificate names: 127.0.0.1 when the coordinator runs on this Mac, this Mac's LAN
#   address when the coordinator is another Mac (TLS with the pinned certificate, and only the coordinator's key).
# What apply creates:
#   $CODE/{ios_pool_service.py,memory_guard.py,df_config.py,df_oidc.py,df_localauth.py,device-test.sh,log-follow.py}   code owned by root
#   ~<user>/Library/Application Support/<DEVICE_STATE_NAME>/   state, owner <user>, mode 0700: tls/ (a self-signed certificate for the
#                                  --listen address, key 0600), keys.json (the SHA-256 of ONE key, role "coordinator"), runs/, work/, DerivedData/
#   ~<user>/Library/LaunchAgents/<DEVICE_LABEL>.plist   loaded into the user's GUI session (gui/<uid>), on --listen
#   $STATE/device-key        the coordinator's key for the worker (owner $ACCOUNT, 0600; the plaintext exists nowhere else)
#   $STATE/device-cert.pem   the worker's certificate, which the coordinator pins (owner $ACCOUNT, 0644)
# It never touches the user's keychain, Apple credentials or profiles, never creates the account and never gives it administrator rights.
# You put the signing identity and the two development profiles there beforehand (README "The device lane"). It does not change the
# coordinator's LaunchDaemon: run install-macos.sh again with --device https://<listen>:<port> for that. When the coordinator is another
# Mac, copy device-key (0600, owner of the pool account) and device-cert.pem to its state directory and delete this Mac's copy of device-key.
set -euo pipefail
usage() {
  cat <<'USAGE'
usage: install-device-worker.sh plan|apply|remove [--defaults <file>] [--user <account>] [--udid <UDID>] [--port N] [--listen <address>]
                                                  [--metrics-file <path>] [--config <file>]... [--name <name>]
Installs the iOS pool's device worker on the Mac the iPhone is plugged into (run as an administrator; it uses sudo).
See CONFIG.md "Installing". `plan` changes nothing.
USAGE
}
here=$(cd "$(dirname "$0")" && pwd)
service_src=$here/service; shared_src=$here/../shared; device_src=$here/device-worker
case ${1:-} in -h|--help) usage; exit 0 ;; esac
action=${1:-}; shift || true
user=; udid=; port=8445; listen=127.0.0.1; metrics=; config_files=(); name=; defaults_file=
while [ $# -gt 0 ]; do case $1 in --user) user=$2; shift 2 ;; --udid) udid=$2; shift 2 ;; --port) port=$2; shift 2 ;; --listen) listen=$2; shift 2 ;; --metrics-file) metrics=$2; shift 2 ;; --config) config_files+=("$2"); shift 2 ;; --name) name=$2; shift 2 ;; --defaults) defaults_file=$2; shift 2 ;; -h|--help) usage; exit 0 ;; *) usage >&2; echo "unknown option $1" >&2; exit 2 ;; esac; done
case $action in plan | apply | remove) ;; *) usage >&2; exit 2 ;; esac
ACCOUNT=_dfpool; STATE=/var/lib/device-farm/ios-pool; CODE=/opt/device-farm-ios-pool
DEVICE_USER=_dfdevice; DEVICE_STATE_NAME=device-farm-ios-worker; DEVICE_LABEL=org.device-farm.ios-device-worker
if [ -n "$defaults_file" ]; then
  [ -f "$defaults_file" ] || { echo "--defaults: $defaults_file is not a file" >&2; exit 2; }
  # shellcheck disable=SC1090
  . "$defaults_file"
fi
[ -n "$user" ] || user=$DEVICE_USER
for f in ${config_files[@]+"${config_files[@]}"}; do [ -f "$f" ] || { echo "--config: $f is not a file" >&2; exit 2; }; done
merged_conf=$(mktemp -t dfdevice-conf); trap 'rm -f "$merged_conf"' EXIT
/usr/bin/python3 - "$merged_conf" ${config_files[@]+"${config_files[@]}"} <<'PY' || { echo "--config: not a JSON object" >&2; exit 2; }
import json, sys
merged = {}
for path in sys.argv[2:]:
    data = json.load(open(path))
    assert isinstance(data, dict), path
    merged.update(data)
json.dump(merged, open(sys.argv[1], "w"))
PY
conf_value() { /usr/bin/python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get(sys.argv[2], ""))' "$merged_conf" "$1"; }
[ -n "$udid" ] || udid=$(conf_value device_udid)
[ "$action" = remove ] || [ -n "$udid" ] || { echo "the phone's UDID is required: --udid <UDID> (or device_udid in a --config file)" >&2; exit 2; }
if [ "$(id -u)" -ne 0 ]; then
  rm -f "$merged_conf"; reexec=("$action" --user "$user" --udid "$udid" --port "$port" --listen "$listen" --metrics-file "$metrics")
  [ -z "$defaults_file" ] || reexec+=(--defaults "$defaults_file"); [ -z "$name" ] || reexec+=(--name "$name")
  for f in ${config_files[@]+"${config_files[@]}"}; do reexec+=(--config "$f"); done
  exec sudo -n "$0" "${reexec[@]}"
fi

[ -z "$name" ] || [[ $name =~ ^[A-Za-z0-9_-]+$ ]] || { echo "--name: letters, digits, - and _ only" >&2; exit 2; }
code=$CODE; label=$DEVICE_LABEL${name:+.$name}; coord=$ACCOUNT; coord_state=$STATE
suffix=${name:+-$name}  # "" for the first phone: its folder, key and certificate keep their old names
python=/usr/bin/python3; [ -x /opt/homebrew/bin/python3 ] && python=/opt/homebrew/bin/python3
problems=0
say() { echo "$*"; }
problem() { echo "PROBLEM: $*" >&2; problems=$((problems + 1)); }
dscl . -read "/Users/$user" UniqueID >/dev/null 2>&1 || { echo "the account $user does not exist (create it first: README \"The device lane\")" >&2; exit 1; }
uid=$(id -u "$user"); home=$(dscl . -read "/Users/$user" NFSHomeDirectory | awk '{print $2}')
state="$home/Library/Application Support/$DEVICE_STATE_NAME$suffix"; agents="$home/Library/LaunchAgents"; plist="$agents/$label.plist"
as_user() { launchctl asuser "$uid" sudo -n -H -u "$user" "$@"; }  # in the user's GUI session: its keychain and CoreDevice are there

if [ "$action" = remove ]; then
  launchctl bootout "gui/$uid/$label" 2>/dev/null || true
  rm -f "$plist"
  say "unloaded and removed $plist (state in $state and the coordinator's key and certificate copies stay)"
  exit 0
fi

# --- checks (read-only; plan and apply both run them) -------------------------------------------------------------------------
say "== checks"
follow_src="$here/scripts/log-follow.py"
missing=0
[ -x "$device_src/device-test.sh" ] && [ -f "$service_src/ios_pool_service.py" ] && [ -f "$follow_src" ] || missing=1
for m in memory_guard df_config df_oidc df_localauth; do [ -f "$shared_src/$m.py" ] || missing=1; done
[ "$missing" = 0 ] || problem "run it from a checkout (the service's files, shared/ or scripts/log-follow.py are missing)"
[ ${#config_files[@]} -gt 0 ] || [ -f "$state/pool.conf" ] || problem "no configuration: pass --config <project file> (the worker needs the project's Xcode names; CONFIG.md)"
if dseditgroup -o checkmember -m "$user" admin 2>/dev/null | grep -q '^yes'; then problem "$user is an administrator: it must be a standard account"; else say "ok: $user is not an administrator (uid $uid)"; fi
dscl . -read "/Users/$coord" UniqueID >/dev/null 2>&1 && say "ok: the pool's role account $coord exists" || problem "$coord does not exist (install-macos.sh creates the pool service first)"
[ -d "$coord_state" ] || problem "$coord_state does not exist (install-macos.sh has not run on this Mac)"
if launchctl print "gui/$uid" >/dev/null 2>&1; then say "ok: $user has a GUI session (gui/$uid)"; else problem "$user is not logged in (fast user switching): the worker needs its GUI session"; fi
identities=$(as_user security find-identity -v -p codesigning 2>/dev/null | grep -c 'Apple Development' || true)
[ "${identities:-0}" -ge 1 ] && say "ok: $user's login keychain holds an Apple Development identity" || problem "no Apple Development signing identity in $user's login keychain (or the keychain is locked)"
profiles="$home/Library/MobileDevice/Provisioning Profiles"
for profile in "$(conf_value device_app_profile)" "$(conf_value device_tests_profile)"; do
  [ -n "$profile" ] || continue
  found=0
  for f in "$profiles"/*.mobileprovision; do
    [ -f "$f" ] || continue
    info=$(security cms -D -i "$f" 2>/dev/null) || continue
    if [ "$(echo "$info" | plutil -extract Name raw -o - - 2>/dev/null)" = "$profile" ]; then
      found=1; expires=$(echo "$info" | plutil -extract ExpirationDate raw -o - - 2>/dev/null || echo "?")
      has_udid=$(echo "$info" | grep -c "$udid" || true)
      say "ok: profile \"$profile\" (expires $expires, lists the phone: $([ "$has_udid" -ge 1 ] && echo yes || echo NO))"
      [ "$has_udid" -ge 1 ] || problem "profile \"$profile\" does not list the phone $udid"
    fi
  done
  [ "$found" = 1 ] || problem "profile \"$profile\" is not installed for $user ($profiles)"
done
if as_user xcrun devicectl list devices 2>/dev/null | grep -qi "$udid"; then say "ok: CoreDevice in $user's session sees the phone $udid"; else say "note: the phone $udid is not visible to $user right now (plugged in? unlocked? trusted?): the worker answers 'away' until it is"; fi
[ "$problems" -eq 0 ] || say "== $problems problem(s) above"
say "== actions"
say "install code into $code: ios_pool_service.py memory_guard.py df_config.py df_oidc.py df_localauth.py device-test.sh log-follow.py"
say "create $state (owner $user, 0700) with tls/, runs/, work/, DerivedData/; a certificate for $listen if missing"
say "create keys.json with a new coordinator key if missing; its plaintext goes to $coord_state/device-key$suffix (owner $coord, 0600) and its certificate to $coord_state/device-cert$suffix.pem"
say "write $plist and load it into gui/$uid (listens on $listen:$port, phone $udid)"
say "afterwards: run install-macos.sh again with its usual --dispatch and --device https://$listen:$port to point the coordinator at it"
[ "$action" = plan ] && exit 0
[ "$problems" -eq 0 ] || { echo "not applying: fix the problems above first" >&2; exit 1; }

# --- apply ----------------------------------------------------------------------------------------------------------------------
install -d -o root -g wheel -m 0755 "$code"
install -o root -g wheel -m 0755 "$service_src/ios_pool_service.py" "$code/ios_pool_service.py"
for m in memory_guard df_config df_oidc df_localauth; do
  install -o root -g wheel -m 0644 "$shared_src/$m.py" "$code/$m.py"
done
install -o root -g wheel -m 0755 "$device_src/device-test.sh" "$code/device-test.sh"
install -o root -g wheel -m 0644 "$follow_src" "$code/log-follow.py"
sudo -n -u "$user" mkdir -p "$state/tls" "$state/runs" "$state/work" "$state/DerivedData" "$agents"
chmod 0700 "$state"; chown "$user" "$state"
[ ${#config_files[@]} -eq 0 ] || install -o root -g wheel -m 0644 "$merged_conf" "$state/pool.conf"
if [ ! -f "$state/tls/cert.pem" ]; then
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 825 -subj "/CN=ios-device-worker" -addext "subjectAltName=IP:$listen,IP:127.0.0.1,DNS:localhost" \
    -keyout "$state/tls/key.pem" -out "$state/tls/cert.pem" 2>/dev/null
  chown "$user" "$state/tls/key.pem" "$state/tls/cert.pem"; chmod 0600 "$state/tls/key.pem"; chmod 0644 "$state/tls/cert.pem"
  say "certificate created (valid 825 days: renew it by deleting $state/tls and re-running apply)"
fi
if [ ! -f "$state/keys.json" ]; then
  key=$(openssl rand -hex 32)
  (umask 077; printf '%s\n' "$key" >"$coord_state/device-key$suffix")
  chown "$coord:staff" "$coord_state/device-key$suffix"; chmod 0600 "$coord_state/device-key$suffix"
  printf '{"keys":[{"id":"coordinator","role":"coordinator","sha256":"%s"}]}\n' "$(printf %s "$key" | shasum -a 256 | cut -d' ' -f1)" >"$state/keys.json"
  chown "$user" "$state/keys.json"; chmod 0600 "$state/keys.json"
  unset key
  say "key created: the hash is in $state/keys.json, the plaintext only in $coord_state/device-key$suffix"
else
  [ -f "$coord_state/device-key$suffix" ] || problem "keys.json exists but $coord_state/device-key$suffix does not: delete keys.json and re-run apply to make a new pair"
fi
install -o "$coord" -g staff -m 0644 "$state/tls/cert.pem" "$coord_state/device-cert$suffix.pem"
sed -e "s|@PYTHON@|$python|g" -e "s|@CODE@|$code|g" -e "s|@HOME@|$home|g" -e "s|@STATE@|$state|g" -e "s|@PORT@|$port|g" -e "s|@LISTEN@|$listen|g" -e "s|@LABEL@|$label|g" -e "s|@UDID@|$udid|g" -e "s|@METRICS@|$metrics|g" \
  "$device_src/device-worker.plist.template" >"$plist"
chown "$user" "$plist"; chmod 0644 "$plist"
plutil -lint "$plist" >/dev/null
launchctl bootout "gui/$uid/$label" 2>/dev/null || true
for try in 1 2 3 4 5 6; do
  launchctl bootstrap "gui/$uid" "$plist" 2>/dev/null && break
  [ "$try" = 6 ] && { echo "launchctl bootstrap failed: run: sudo launchctl bootstrap gui/$uid \"$plist\"" >&2; exit 1; }
  sleep 3
done
say "device worker loaded: $label in gui/$uid on $listen:$port"
sleep 2
curl -sS --max-time 40 --cacert "$state/tls/cert.pem" "https://$listen:$port/v1/health" | python3 -c 'import json,sys; d=json.load(sys.stdin); print("health:", d["mode"], d["device"])' || say "health check failed: see $state/service.log"
