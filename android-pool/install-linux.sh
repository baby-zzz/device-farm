#!/bin/bash
# Installs the Android pool service on a Linux worker: an ARM64 host with Docker and ReDroid. Run it as an administrator; it uses sudo.
# It is idempotent.
#
#   android-pool/install-linux.sh [--defaults <file>] [--listen 0.0.0.0:8444] [--size 2] [--label worker1]
#                                 --coordinator-hash <sha256> [--san IP:192.0.2.11,DNS:worker1]
#                                 [--image redroid/redroid:<tag>] [--idle-stop <seconds>] [--config <file>]... [--plugins-dir <dir>]
#   android-pool/install-linux.sh --help
#
# --defaults <file>: shell assignments for your project's names, as for install-macos.sh (CONFIG.md "Installing"): ACCOUNT (default
#   _dfpool), ACCOUNT_HOME (/var/lib/device-farm), STATE (/var/lib/device-farm/android-pool), CODE (/opt/device-farm-android-pool),
#   SERVICE (the systemd unit, device-farm-android-pool), DESCRIPTION, COORDINATOR_HASH (the default of --coordinator-hash).
# --coordinator-hash: the SHA-256 of the coordinator's key for this worker. Required on a first install (an existing keys.json is kept
#   without it). There is no built-in default.
# --config: the pool's configuration (JSON, CONFIG.md). Repeatable: later files win, key by key. Installed owned by root, mode 0644, as
#   <state>/pool.conf. --favicon: the dashboard's icon (CONFIG.md "favicon"), installed owned by root, mode 0644, as <code>/favicon.<ext> and set in
#   pool.conf after the --config files; none ships with the pool. --plugins-dir: plugin modules copied, owned by root, to <code>/plugins.
# --image: the ReDroid image. A CPU without AArch32, or a GKI android16 kernel, needs a 64-bit-only image such as 16.0.0_64only-250627.
# --idle-stop: seconds without a run before the containers stop (default 900). A host whose RAM is reserved for the pool keeps them
#   warm with a large value.
set -euo pipefail
usage() {
  cat <<'USAGE'
usage: install-linux.sh [--defaults <file>] [--listen host:port] [--size N] [--label <name>] --coordinator-hash <sha256>
                        [--san <list>] [--image <redroid image>] [--idle-stop <seconds>] [--config <file>]... [--favicon <file>] [--plugins-dir <dir>]
Installs the Android pool service on a Linux ARM64 worker with Docker and ReDroid (run as an administrator; it uses sudo).
See CONFIG.md "Installing".
USAGE
}


here=$(cd "$(dirname "$0")" && pwd)
service_src=$here/service; shared_src=$here/../shared
listen=0.0.0.0:8444; size=2; label=$(hostname -s); san=; image=; idle_stop=; config_files=(); favicon_opt=; plugins_dir=; coord_hash=; defaults_file=

while [ $# -gt 0 ]; do
  case $1 in
    --listen) listen=$2; shift 2 ;;
    --size) size=$2; shift 2 ;;
    --label) label=$2; shift 2 ;;
    --san) san=$2; shift 2 ;;
    --coordinator-hash) coord_hash=$2; shift 2 ;;
    --image) image=$2; shift 2 ;;
    --idle-stop) idle_stop=$2; shift 2 ;;
    --config) config_files+=("$2"); shift 2 ;;
    --favicon) favicon_opt=$2; shift 2 ;;
    --plugins-dir) plugins_dir=$2; shift 2 ;;
    --defaults) defaults_file=$2; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; echo "unknown option $1" >&2; exit 2 ;;
  esac
done

ip=$(ip route get 192.0.2.1 2>/dev/null | awk '{for(i=1;i<=NF;i++)if($i=="src"){print $(i+1);exit}}' || true)
[ -n "$ip" ] || ip=$(hostname -I 2>/dev/null | awk '{print $1}' || true)
ACCOUNT=_dfpool; ACCOUNT_HOME=/var/lib/device-farm; STATE=/var/lib/device-farm/android-pool; CODE=/opt/device-farm-android-pool
SERVICE=device-farm-android-pool; DESCRIPTION="Device farm Android pool service (ReDroid)"; COORDINATOR_HASH=
if [ -n "$defaults_file" ]; then
  [ -f "$defaults_file" ] || { echo "--defaults: $defaults_file is not a file" >&2; exit 2; }
  # shellcheck disable=SC1090
  . "$defaults_file"
fi
[ -n "$coord_hash" ] || coord_hash=$COORDINATOR_HASH
[[ $ACCOUNT =~ ^_?[a-z][a-z0-9_-]{0,30}$ && $STATE =~ ^/[A-Za-z0-9._/-]+$ && $CODE =~ ^/[A-Za-z0-9._/-]+$ && $ACCOUNT_HOME =~ ^/[A-Za-z0-9._/-]+$ && $SERVICE =~ ^[A-Za-z0-9._-]+$ ]] \
  || { echo "the defaults file sets an unusable ACCOUNT, STATE, CODE, ACCOUNT_HOME or SERVICE" >&2; exit 2; }
favicon_ext=
if [ -n "$favicon_opt" ]; then  # the dashboard's icon (CONFIG.md "favicon"): the project's file, none ships with the pool
  [ -f "$favicon_opt" ] || { echo "--favicon: $favicon_opt is not a file" >&2; exit 2; }
  favicon_ext=$(printf '%s' "${favicon_opt##*.}" | tr 'A-Z' 'a-z')
  case $favicon_ext in ico|png|svg|jpg|jpeg|gif) ;; *) echo "--favicon: the file must end in .ico, .png, .svg, .jpg, .jpeg or .gif" >&2; exit 2 ;; esac
fi
[[ -z $coord_hash || $coord_hash =~ ^[0-9a-f]{64}$ ]] || { echo "--coordinator-hash: a SHA-256 in hex" >&2; exit 2; }

san="${san:-IP:${ip:-127.0.0.1},IP:127.0.0.1,DNS:${label}.local,DNS:${label}}"

[[ $image =~ ^[A-Za-z0-9./:_-]*$ ]] || { echo "--image: $image" >&2; exit 2; }
[[ $idle_stop =~ ^[0-9]*$ ]] || { echo "--idle-stop: whole seconds" >&2; exit 2; }

[ "$(id -u)" -eq 0 ] || { exec sudo -n "$0" "$@"; }

# 1. Dependencies: docker and adb
which docker >/dev/null 2>&1 || { apt-get update -qq && apt-get install -y docker.io docker-cli; }
which adb >/dev/null 2>&1 || { apt-get update -qq && apt-get install -y adb; }

# 2. Binderfs mount & systemd service
mkdir -p /dev/binderfs
if ! mountpoint -q /dev/binderfs; then
  mount -t binder binder /dev/binderfs || true
fi
cat >/etc/systemd/system/binderfs.service <<'EOF'
[Unit]
Description=Mount Android Binderfs
DefaultDependencies=no
Before=docker.service
ConditionPathExists=/dev

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStartPre=/bin/mkdir -p /dev/binderfs
ExecStart=/bin/mount -t binder binder /dev/binderfs

[Install]
WantedBy=sysinit.target
EOF
systemctl daemon-reload
systemctl enable --now binderfs.service >/dev/null 2>&1 || true

# 3. The role account (no login)
account=$ACCOUNT; account_home=$ACCOUNT_HOME
if ! id "$account" >/dev/null 2>&1; then
  useradd -r -s /usr/sbin/nologin -d "$account_home" -m "$account"
fi
usermod -aG docker "$account"

# 4. Toolchain and code
code=$CODE
state=$STATE
install -d -o root -g root -m 0755 "$code"
install -o root -g root -m 0755 "$service_src/android_pool_service.py" "$code/android_pool_service.py"
install -o root -g root -m 0755 "$service_src/emulator_pool.py" "$code/emulator_pool.py"
install -o root -g root -m 0644 "$service_src/pool_workers.py" "$code/pool_workers.py"
install -o root -g root -m 0644 "$service_src/pool_config.py" "$code/pool_config.py"
for m in memory_guard df_config df_favicon df_oidc df_localauth; do
  install -o root -g root -m 0644 "$shared_src/$m.py" "$code/$m.py"
done
if [ -n "$plugins_dir" ]; then  # plugin code runs inside the service: root-owned, not writable by the service account
  [ -d "$plugins_dir" ] || { echo "--plugins-dir: $plugins_dir is not a directory" >&2; exit 2; }
  install -d -o root -g root -m 0755 "$code/plugins"
  for f in "$plugins_dir"/*.py; do
    case $(basename "$f") in test_*) continue ;; esac
    install -o root -g root -m 0644 "$f" "$code/plugins/$(basename "$f")"
  done
fi

# 5. State directory
install -d -o "$account" -g "$account" -m 0700 "$state" "$state/tls" "$state/runs" "$state/pool" "$state/gradle"

if [ ! -f "$state/tls/cert.pem" ]; then
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 825 \
    -subj "/CN=android-pool-${label}" -addext "subjectAltName=$san" \
    -keyout "$state/tls/key.pem" -out "$state/tls/cert.pem" 2>/dev/null
  chown "$account:$account" "$state/tls/key.pem" "$state/tls/cert.pem"
  chmod 0600 "$state/tls/key.pem"
  chmod 0644 "$state/tls/cert.pem"
  echo "certificate created (SAN $san); pinned at $state/tls/cert.pem"
fi

if [ ${#config_files[@]} -gt 0 ]; then  # root-owned and not writable by the service account
  for f in "${config_files[@]}"; do [ -f "$f" ] || { echo "--config: $f is not a file" >&2; exit 2; }; done
  python3 - "$state/pool.conf.new" "${config_files[@]}" <<'PY' || { echo "--config: not a JSON object" >&2; exit 2; }
import json, sys
out, merged = sys.argv[1], {}
for path in sys.argv[2:]:
    data = json.load(open(path))
    assert isinstance(data, dict), path
    merged.update(data)
json.dump(merged, open(out, "w"), indent=2)
PY
  install -o root -g root -m 0644 "$state/pool.conf.new" "$state/pool.conf"; rm -f "$state/pool.conf.new"
  echo "configuration installed: $state/pool.conf (from ${config_files[*]})"
fi

if [ -n "$favicon_opt" ]; then  # root-owned like the code; the setting goes into pool.conf after the --config files, so it wins
  rm -f "$code"/favicon.*
  install -o root -g root -m 0644 "$favicon_opt" "$code/favicon.$favicon_ext"
  python3 - "$state/pool.conf" "$code/favicon.$favicon_ext" <<'PY' || { echo "--favicon: pool.conf is not a JSON object" >&2; exit 2; }
import json, os, sys
path, icon = sys.argv[1:3]
data = json.load(open(path)) if os.path.exists(path) else {}
assert isinstance(data, dict), path
data["favicon"] = icon
json.dump(data, open(path + ".new", "w"), indent=2)
PY
  install -o root -g root -m 0644 "$state/pool.conf.new" "$state/pool.conf"; rm -f "$state/pool.conf.new"
  echo "dashboard icon installed: $code/favicon.$favicon_ext"
fi

if [ -n "$coord_hash" ]; then
cat >"$state/keys.json" <<EOF
{"keys": [{"id": "coordinator", "role": "coordinator", "sha256": "$coord_hash"}]}
EOF
chown "$account:$account" "$state/keys.json"
chmod 0600 "$state/keys.json"
elif [ ! -f "$state/keys.json" ]; then
  echo "--coordinator-hash is required on a first install (the SHA-256 of the coordinator's key for this worker)" >&2; exit 2
fi

# 6. Systemd service
cat >/etc/systemd/system/$SERVICE.service <<EOF
[Unit]
Description=$DESCRIPTION
After=network.target docker.service
Requires=docker.service

[Service]
Type=simple
User=$account
Group=$account
SupplementaryGroups=docker
WorkingDirectory=$account_home
Environment=HOME=$account_home
Environment=DF_ANDROID_STATE_DIR=$state
Environment=DF_ANDROID_STATE=$state/pool
Environment=DF_ANDROID_LISTEN=$listen
Environment=DF_ANDROID_POOL_SIZE=$size
Environment=DF_ANDROID_DRIVER=redroid
Environment=DF_ANDROID_HOST_LABEL=$label
Environment=ANDROID_ADB_SERVER_PORT=5137
${image:+Environment=DF_ANDROID_REDROID_IMAGE=$image
}${idle_stop:+Environment=DF_ANDROID_IDLE_STOP=$idle_stop
}Environment=PATH=/usr/local/bin:/usr/bin:/bin
ExecStart=/usr/bin/python3 $code/android_pool_service.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now "$SERVICE.service"

echo "service loaded: $SERVICE on $listen, pool of $size ReDroid containers (label $label)"
