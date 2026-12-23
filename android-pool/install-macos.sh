#!/bin/bash
# Installs the Android pool service on a Mac with Apple silicon: a coordinator or a worker. Run it as an administrator, with sudo.
# It is idempotent: a reinstall keeps keys, certificate, state and the settings marked "kept" below.
#
#   android-pool/install-macos.sh [--defaults <file>] [--listen 0.0.0.0:8444] [--size 3] [--gpu host|swiftshader_indirect]
#                                 [--san IP:192.0.2.10,DNS:mac1.local] [--add-key <id>:<role>]...
#                                 [--dispatch "<label>=https://<worker>:8444 ..."] [--usb-devices "<adb serial> ..."]
#                                 [--metrics-file /path/to/textfile/android_pool.prom]
#                                 [--config <file>]... [--plugins-dir <dir>] [--sdk-packages-file <file>]
#   android-pool/install-macos.sh --help
#
# --defaults <file>: shell assignments for what is your project's, not the code's (CONFIG.md "Installing"): ACCOUNT (the role account,
#   default _dfpool), ACCOUNT_HOME (/var/lib/device-farm), STATE (/var/lib/device-farm/android-pool), CODE (/opt/device-farm-android-pool),
#   LABEL (the LaunchDaemon, org.device-farm.android-pool-service), SDK_PACKAGES_FILE (a file that sets PACKAGES=(...): the Android SDK
#   packages your Gradle build needs; default: platform-tools only), DEPLOY_KEY (the read-only git deploy key, default
#   $ACCOUNT_HOME/.ssh/id_ed25519), DEFAULT_KEYS (the keys a first install creates, default none), SAN_NAMES (extra DNS names of the
#   certificate). Relative paths in the file are relative to the file. Keep the file next to your own configuration.
# --config <file>: the pool's configuration (JSON, CONFIG.md). Repeatable: later files win, key by key. The merge is installed owned by
#   root, mode 0644, as $STATE/pool.conf, so the code and its configuration deploy together. Without the option an existing file stays.
# --favicon <file>: the dashboard's icon (.ico .png .svg .jpg .jpeg .gif, CONFIG.md "favicon"), installed owned by root, mode 0644, as $CODE/favicon.<ext>;
#   sets "favicon" in pool.conf (after the --config files, so it wins). Without the option an existing setting stays. This repository ships no icon.
# --plugins-dir <dir>: plugin modules (CONFIG.md "Plugins") copied, owned by root, to $CODE/plugins.
# --size and --gpu: emulators on this Mac (default 3) and the emulator's GPU mode (default host).
# --dispatch makes this Mac the coordinator: one entry point, one queue over its own emulators and those of the listed worker services.
#   Kept across reinstalls; --dispatch "" turns coordinator mode off. The coordinator's key for the workers goes to $STATE/worker-key
#   and the workers' certificates (one PEM file) to $STATE/worker-cert.pem, owner $ACCOUNT, mode 0600 (README "Coordinator and workers").
# --usb-devices adds phones as extra slots after the emulators, by adb serial (README "Phones on USB"). Kept across reinstalls;
#   "" removes them. Each phone must authorize the pool's own adb key once.
# --metrics-file: the phones' metrics for node_exporter's textfile collector. Create the file for the role account first. Kept; "" turns it off.
#
# What it creates:
#   $CODE   the code, a JDK and the Android SDK (emulator, system image, build packages), all owned by root: a run, which executes
#           your Gradle build as the role account, cannot change them
#   $STATE  state, owned by $ACCOUNT (no login, no administrator rights, no keychain): tls/, keys.json, runs/, pool/, gradle/
#   a self-signed TLS certificate (clients or the reverse proxy pin it), API keys (only hashes in keys.json; the plaintext of a new key
#   is written to $STATE/new-key-<id>.txt, mode 0600, owner root: move it to its user and delete it, never paste it anywhere),
#   and the LaunchDaemon $LABEL.
# The repository (the `repo` setting) is fetched with the account's deploy key. Without one the installer creates it and prints the
# PUBLIC key for you to add as a read-only deploy key. It never gives the account administrator rights, keychain items or credentials.
set -euo pipefail
usage() {
  cat <<'USAGE'
usage: install-macos.sh [--defaults <file>] [--listen host:port] [--size N] [--gpu host|swiftshader_indirect] [--san <list>]
                        [--add-key <id>:<role>]... [--dispatch "<label>=https://<worker>:8444 ..."] [--usb-devices "<serial> ..."]
                        [--metrics-file <path>.prom] [--config <file>]... [--favicon <file>] [--plugins-dir <dir>] [--sdk-packages-file <file>]
Installs the Android pool service on a Mac with Apple silicon (run as an administrator; it uses sudo). See CONFIG.md "Installing".
USAGE
}
here=$(cd "$(dirname "$0")" && pwd)
service_src=$here/service; shared_src=$here/../shared
args=("$@")  # the options are consumed below; the sudo re-exec needs them
listen=0.0.0.0:8444; size=3; gpu=host; keys_to_add=(); dispatch=; dispatch_set=; usb_devices=; usb_set=; metrics_file=; metrics_set=
config_files=(); favicon_opt=; plugins_dir=; defaults_file=; sdk_file_opt=; san_opt=
while [ $# -gt 0 ]; do case $1 in
  --defaults) defaults_file=$2; shift 2 ;;
  --listen) listen=$2; shift 2 ;; --size) size=$2; shift 2 ;; --san) san_opt=$2; shift 2 ;; --add-key) keys_to_add+=("$2"); shift 2 ;;
  --gpu) gpu=$2; shift 2 ;; --dispatch) dispatch=$2; dispatch_set=1; shift 2 ;;
  --usb-devices) usb_devices=$2; usb_set=1; shift 2 ;;
  --metrics-file) metrics_file=$2; metrics_set=1; shift 2 ;;
  --config) config_files+=("$2"); shift 2 ;;
  --favicon) favicon_opt=$2; shift 2 ;;
  --plugins-dir) plugins_dir=$2; shift 2 ;;
  --sdk-packages-file) sdk_file_opt=$2; shift 2 ;;
  -h|--help) usage; exit 0 ;;
  *) usage >&2; echo "unknown option $1" >&2; exit 2 ;; esac; done
favicon_ext=
if [ -n "$favicon_opt" ]; then  # the dashboard's icon (CONFIG.md "favicon"): the project's file, none ships with the pool
  [ -f "$favicon_opt" ] || { echo "--favicon: $favicon_opt is not a file" >&2; exit 2; }
  favicon_ext=$(printf '%s' "${favicon_opt##*.}" | tr 'A-Z' 'a-z')
  case $favicon_ext in ico|png|svg|jpg|jpeg|gif) ;; *) echo "--favicon: the file must end in .ico, .png, .svg, .jpg, .jpeg or .gif" >&2; exit 2 ;; esac
fi
python=/usr/bin/python3; [ -x /opt/homebrew/bin/python3 ] && python=/opt/homebrew/bin/python3  # OpenSSL 3
# what is a project's: generic defaults, then the --defaults file (shell assignments)
ACCOUNT=_dfpool; ACCOUNT_HOME=/var/lib/device-farm; STATE=/var/lib/device-farm/android-pool; CODE=/opt/device-farm-android-pool
LABEL=org.device-farm.android-pool-service; SDK_PACKAGES_FILE=; DEPLOY_KEY=; DEFAULT_KEYS=; SAN_NAMES=
if [ -n "$defaults_file" ]; then
  [ -f "$defaults_file" ] || { echo "--defaults: $defaults_file is not a file" >&2; exit 2; }
  # shellcheck disable=SC1090
  . "$defaults_file"
  defaults_dir=$(cd "$(dirname "$defaults_file")" && pwd)
  [ -z "$SDK_PACKAGES_FILE" ] || case $SDK_PACKAGES_FILE in /*) ;; *) SDK_PACKAGES_FILE=$defaults_dir/$SDK_PACKAGES_FILE ;; esac
fi
[ -z "$sdk_file_opt" ] || SDK_PACKAGES_FILE=$sdk_file_opt
account=$ACCOUNT; state=$STATE; code=$CODE; label=$LABEL; account_home=$ACCOUNT_HOME; deploy_key=${DEPLOY_KEY:-$ACCOUNT_HOME/.ssh/id_ed25519}
[[ $account =~ ^_?[a-z][a-z0-9_-]{0,30}$ && $state =~ ^/[A-Za-z0-9._/-]+$ && $code =~ ^/[A-Za-z0-9._/-]+$ && $account_home =~ ^/[A-Za-z0-9._/-]+$ && $label =~ ^[A-Za-z0-9._-]+$ ]] \
  || { echo "the defaults file sets an unusable ACCOUNT, STATE, CODE, ACCOUNT_HOME or LABEL" >&2; exit 2; }
# the address of the default route's interface (a Mac's network is not always on en0)
ip=$(ipconfig getifaddr "$(route -n get default 2>/dev/null | awk '/interface:/ {print $2}')" 2>/dev/null || true)
san="${san_opt:-IP:${ip:-127.0.0.1},IP:127.0.0.1,DNS:$(hostname -s).local${SAN_NAMES:+,$SAN_NAMES}}"
[ "$(uname -m)" = arm64 ] || { echo "the pool runs arm64 system images: Apple silicon only" >&2; exit 1; }
dscl . -read /Users/$account >/dev/null 2>&1 || { echo "role account $account does not exist: create it first (no login, no admin; CONFIG.md \"Installing\")" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || { exec sudo -n "$0" ${args[@]+"${args[@]}"}; }

# --- toolchain, root-owned ------------------------------------------------------------------------------------------------
JDK_URL='https://github.com/adoptium/temurin21-binaries/releases/download/jdk-21.0.13%2B9/OpenJDK21U-jdk_aarch64_mac_hotspot_21.0.13_9.tar.gz'
JDK_SHA256=bf036b35b071bfb2f54f2c0af8ee8d88afa95ee6eb3dce02c0f94cfc2524d04a
TOOLS_URL=https://dl.google.com/android/repository/commandlinetools-mac_arm64-16111833_latest.zip
TOOLS_SHA1=ad03dc49bfacfd52c110b14104ea548b8a07e830
IMAGE="system-images;android-35;google_apis;arm64-v8a"   # the emulator image on Apple silicon (the `image` setting must match)
# the project's build packages (what its Gradle build needs: SDK_PACKAGES_FILE sets PACKAGES=(...)), plus the emulator and the image
PACKAGES=(platform-tools)
if [ -n "$SDK_PACKAGES_FILE" ]; then
  [ -f "$SDK_PACKAGES_FILE" ] || { echo "the SDK packages file $SDK_PACKAGES_FILE does not exist" >&2; exit 2; }
  eval "$(grep -E '^PACKAGES=' "$SDK_PACKAGES_FILE")"
fi
PACKAGES+=(emulator "$IMAGE")

install -d -o root -g wheel -m 0755 "$code"
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
if [ ! -x "$code/jdk/Contents/Home/bin/java" ]; then
  curl -fsSL -o "$tmp/jdk.tgz" "$JDK_URL"
  echo "$JDK_SHA256  $tmp/jdk.tgz" | shasum -a 256 -c >/dev/null
  mkdir "$tmp/jdk" && tar -xzf "$tmp/jdk.tgz" -C "$tmp/jdk" && mv "$tmp"/jdk/*/ "$code/jdk"
fi
export JAVA_HOME="$code/jdk/Contents/Home" ANDROID_HOME="$code/sdk" ANDROID_USER_HOME="$tmp/android-user"
if [ ! -x "$ANDROID_HOME/cmdline-tools/latest/bin/sdkmanager" ]; then
  curl -fsSL -o "$tmp/tools.zip" "$TOOLS_URL"
  echo "$TOOLS_SHA1  $tmp/tools.zip" | shasum -a 1 -c >/dev/null
  (cd "$tmp" && unzip -q tools.zip)
  mkdir -p "$ANDROID_HOME/cmdline-tools" && mv "$tmp/cmdline-tools" "$ANDROID_HOME/cmdline-tools/latest"
fi
yes | "$ANDROID_HOME/cmdline-tools/latest/bin/sdkmanager" --licenses >/dev/null 2>&1 || true
"$ANDROID_HOME/cmdline-tools/latest/bin/sdkmanager" --install "${PACKAGES[@]}" >/dev/null
# root-owned, not writable by the role account, but readable and executable by it: the current sdkmanager unpacks executables
# (adb, the emulator) as rwxr--r--
chown -R root:wheel "$code"; chmod -R a+rX,go-w "$code"
install -o root -g wheel -m 0755 "$service_src/android_pool_service.py" "$code/android_pool_service.py"
install -o root -g wheel -m 0755 "$service_src/emulator_pool.py" "$code/emulator_pool.py"
install -o root -g wheel -m 0644 "$service_src/pool_workers.py" "$code/pool_workers.py"
install -o root -g wheel -m 0644 "$service_src/pool_config.py" "$code/pool_config.py"
for m in memory_guard df_config df_favicon df_oidc df_localauth; do
  install -o root -g wheel -m 0644 "$shared_src/$m.py" "$code/$m.py"
done
if [ -n "$plugins_dir" ]; then  # plugin code runs inside the service: root-owned, not writable by the role account
  [ -d "$plugins_dir" ] || { echo "--plugins-dir: $plugins_dir is not a directory" >&2; exit 2; }
  install -d -o root -g wheel -m 0755 "$code/plugins"
  for f in "$plugins_dir"/*.py; do
    case $(basename "$f") in test_*) continue ;; esac
    install -o root -g wheel -m 0644 "$f" "$code/plugins/$(basename "$f")"
  done
  echo "plugins installed: $(cd "$code/plugins" && ls *.py | tr '\n' ' ')"
fi
echo "toolchain ready in $code: JDK $("$JAVA_HOME/bin/java" -version 2>&1 | head -1), ${PACKAGES[*]}"

# --- state, owned by the role account ---------------------------------------------------------------------------------------
[ -d "$account_home" ] || install -d -o $account -g staff -m 0700 "$account_home"
install -d -o $account -g staff -m 0700 "$state" "$state/tls" "$state/runs" "$state/pool" "$state/gradle"

if [ ! -f "$state/tls/cert.pem" ]; then
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 825 -subj "/CN=android-pool-$(hostname -s)" -addext "subjectAltName=$san" \
    -keyout "$state/tls/key.pem" -out "$state/tls/cert.pem" 2>/dev/null
  chown $account:staff "$state/tls/key.pem" "$state/tls/cert.pem"; chmod 0600 "$state/tls/key.pem"; chmod 0644 "$state/tls/cert.pem"
  echo "certificate created (SAN $san); clients pin $state/tls/cert.pem"
fi

if [ ${#config_files[@]} -gt 0 ]; then  # root-owned and not writable by the role account: a run cannot change the pool's configuration
  for f in "${config_files[@]}"; do [ -f "$f" ] || { echo "--config: $f is not a file" >&2; exit 2; }; done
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

[ -f "$state/keys.json" ] || { printf '{"keys":[]}\n' >"$state/keys.json"; chown $account:staff "$state/keys.json"; chmod 0600 "$state/keys.json"; }
[ ${#keys_to_add[@]} -eq 0 ] && [ -n "$DEFAULT_KEYS" ] && [ "$(grep -c '"id"' "$state/keys.json")" = 0 ] && keys_to_add=($DEFAULT_KEYS)
for spec in ${keys_to_add[@]+"${keys_to_add[@]}"}; do
  id=${spec%%:*}; role=${spec#*:}
  [[ $id =~ ^[a-z0-9-]{1,32}$ ]] && [[ $role =~ ^[a-z][a-z0-9-]{0,31}$ ]] || { echo "--add-key <id>:<role> (commit, upload, branch, coordinator or a role a plugin adds), got $spec" >&2; exit 2; }
  key=$(openssl rand -hex 32)
  (umask 077; printf '%s\n' "$key" >"$state/new-key-$id.txt")
  "$python" - "$state/keys.json" "$id" "$role" "$(printf %s "$key" | shasum -a 256 | cut -d' ' -f1)" <<'PY'
import json, sys
path, kid, role, digest = sys.argv[1:]
data = json.load(open(path))
data["keys"] = [k for k in data.get("keys", []) if k.get("id") != kid] + [{"id": kid, "role": role, "sha256": digest}]
json.dump(data, open(path, "w"))
PY
  unset key
  echo "API key '$id' ($role): plaintext in $state/new-key-$id.txt (root only); move it to its consumer and delete it"
done

if [ ! -f "$deploy_key" ]; then
  install -d -o $account -g staff -m 0700 "$(dirname "$deploy_key")"
  sudo -u $account ssh-keygen -q -t ed25519 -N "" -C "pool-service@$(hostname -s)" -f "$deploy_key"
  echo "deploy key created; add this PUBLIC key as a read-only deploy key of the repository:"; cat "$deploy_key.pub"
fi

# --- the LaunchDaemon ---------------------------------------------------------------------------------------------------------
plist="/Library/LaunchDaemons/$label.plist"
plist_env() {  # a setting of the installed service (the new DF_ANDROID_ name, else the BZ_AP_ one of earlier installs)
  /usr/libexec/PlistBuddy -c "Print :EnvironmentVariables:DF_ANDROID_$1" "$plist" 2>/dev/null \
    || /usr/libexec/PlistBuddy -c "Print :EnvironmentVariables:BZ_AP_$1" "$plist" 2>/dev/null || true
}
if [ -z "$dispatch_set" ] && [ -f "$plist" ]; then  # a reinstall without --dispatch keeps the coordinator's workers
  dispatch=$(plist_env DISPATCH_HOSTS)
fi
if [ -z "$usb_set" ] && [ -f "$plist" ]; then  # a reinstall without --usb-devices keeps the phones
  usb_devices=$(plist_env USB_DEVICES)
fi
if [ -z "$metrics_set" ] && [ -f "$plist" ]; then  # a reinstall without --metrics-file keeps it
  metrics_file=$(plist_env METRICS_FILE)
fi
[[ $metrics_file =~ ^(/[A-Za-z0-9._-]+)*\.prom$|^$ ]] || { echo "--metrics-file: an absolute path ending in .prom, got $metrics_file" >&2; exit 2; }
[[ $usb_devices =~ ^[A-Za-z0-9._:\ -]*$ ]] || { echo "--usb-devices: only adb serials, got $usb_devices" >&2; exit 2; }
[[ $dispatch =~ ^[A-Za-z0-9_.=:/\ -]*$ ]] || { echo "--dispatch: only labels and https URLs, got $dispatch" >&2; exit 2; }
if [ -n "$dispatch" ]; then
  for f in worker-key worker-cert.pem; do
    [ -f "$state/$f" ] || echo "coordinator: $state/$f is missing: the workers are left out until it exists (README \"Coordinator and workers\")" >&2
  done
fi
cat >"/Library/LaunchDaemons/$label.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>Label</key><string>$label</string>
	<key>UserName</key><string>$account</string>
	<key>ProgramArguments</key><array><string>$python</string><string>$code/android_pool_service.py</string></array>
	<key>EnvironmentVariables</key><dict>
		<key>HOME</key><string>$account_home</string>
		<key>PATH</key><string>$code/jdk/Contents/Home/bin:/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin</string>
		<key>JAVA_HOME</key><string>$code/jdk/Contents/Home</string>
		<key>ANDROID_HOME</key><string>$code/sdk</string>
		<key>GRADLE_USER_HOME</key><string>$state/gradle</string>
		<key>ANDROID_ADB_SERVER_PORT</key><string>5137</string>
		<key>DF_ANDROID_STATE_DIR</key><string>$state</string>
		<key>DF_ANDROID_STATE</key><string>$state/pool</string>
		<key>DF_ANDROID_LISTEN</key><string>$listen</string>
		<key>DF_ANDROID_POOL_SIZE</key><string>$size</string>
		<key>DF_ANDROID_GPU</key><string>$gpu</string>
		<key>DF_ANDROID_DISPATCH_HOSTS</key><string>$dispatch</string>
		<key>DF_ANDROID_USB_DEVICES</key><string>$usb_devices</string>
		<key>DF_ANDROID_METRICS_FILE</key><string>$metrics_file</string>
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
for try in 1 2 3 4 5 6; do
  launchctl bootstrap system "/Library/LaunchDaemons/$label.plist" 2>/dev/null && break
  [ "$try" = 6 ] && { echo "launchctl bootstrap failed: sudo launchctl bootstrap system /Library/LaunchDaemons/$label.plist" >&2; exit 1; }
  sleep 3
done
echo "service loaded: $label on $listen, pool of $size emulators (gpu $gpu)${usb_devices:+, phones on USB: $usb_devices}${dispatch:+; coordinator of: $dispatch}${metrics_file:+; phone metrics: $metrics_file}"
