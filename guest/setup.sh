#!/bin/bash
# Prepares the Debian VM of Android's Terminal app to run ReDroid containers, and to boot later as a root service on the
# phone (phone/vm.sh). Run it once inside the Terminal app, as root:
#
#   sudo ./guest/setup.sh --ssh-key "ssh-ed25519 AAAA... you@laptop"
#
# Options (all optional except --ssh-key, which is the only way in once the Terminal app is off):
#   --ssh-key KEY       public key for the user droid (SSH password login stays off)
#   --count N           ReDroid containers (default 3)
#   --image IMAGE       ReDroid image (default redroid/redroid:16.0.0_64only-250627; Tensor G5 has no 32-bit ARM)
#   --addr CIDR         the VM's fixed address on the phone's tap (default 10.99.0.2/24; must match phone/config)
#   --gateway IP        the phone's side of the tap (default 10.99.0.1)
#   --ssh-port PORT     sshd port in the VM (default 2222)
#   --no-start          install everything but do not start the containers now (they start at the next boot)
#
# It is idempotent: run it again to change an option.
set -euo pipefail

SSH_KEY="" COUNT=3 IMAGE="redroid/redroid:16.0.0_64only-250627" ADDR="10.99.0.2/24" GW="10.99.0.1" SSH_PORT=2222 START=1
while [ $# -gt 0 ]; do
  case "$1" in
    --ssh-key) SSH_KEY=$2; shift 2 ;;
    --count) COUNT=$2; shift 2 ;;
    --image) IMAGE=$2; shift 2 ;;
    --addr) ADDR=$2; shift 2 ;;
    --gateway) GW=$2; shift 2 ;;
    --ssh-port) SSH_PORT=$2; shift 2 ;;
    --no-start) START=0; shift ;;
    -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
[ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 1; }
[[ "$COUNT" =~ ^[1-9]$ ]] || { echo "--count: 1 to 9" >&2; exit 2; }
[[ "$SSH_PORT" =~ ^[0-9]+$ ]] || { echo "--ssh-port: a number" >&2; exit 2; }
HERE=$(cd "$(dirname "$0")" && pwd)
log() { echo "[setup] $*"; }

log "packages: docker.io, docker-cli, adb, openssh-server"
export DEBIAN_FRONTEND=noninteractive
# another apt run (cloud-init's first boot, a daily update) may hold the lock for a while: wait for it (not for
# unattended-upgrades' daemon, which runs all the time)
for _ in $(seq 1 120); do pgrep -x 'apt-get|apt|dpkg' >/dev/null || break; sleep 5; done
apt-get -o DPkg::Lock::Timeout=300 update -qq
apt-get -o DPkg::Lock::Timeout=300 install -y -q --no-install-recommends docker.io docker-cli adb openssh-server ca-certificates >/dev/null

# The Terminal app boots the disk as a GPT partition (root=/dev/vda1) and the image's fstab names that partition's PARTUUID.
# phone/vm.sh boots the same file as a whole disk (root=/dev/vda), where that PARTUUID does not exist. The filesystem UUID is the
# same both ways.
uuid=$(findmnt -no UUID /)
if grep -q '^PARTUUID=[^ ]* / ' /etc/fstab; then
  cp -n /etc/fstab /etc/fstab.orig
  sed -i "s|^PARTUUID=[^ ]* / |UUID=$uuid / |" /etc/fstab
  log "fstab: / by filesystem UUID $uuid (original in /etc/fstab.orig)"
fi

# DHCP stays on for the Terminal app; the fixed address and the low-priority default route are for the root service, where no
# DHCP server answers on the tap.
log "network: DHCP plus $ADDR via $GW"
cat > /etc/systemd/network/05-redroid-vm.network <<EOF
# pixel-avf-redroid: DHCP under the Terminal app; fixed address when phone/vm.sh runs the VM
[Match]
Name=en*
[Network]
DHCP=yes
Address=$ADDR
DNS=1.1.1.1
DNS=9.9.9.9
[Route]
Gateway=$GW
Metric=2000
EOF

log "sshd on port $SSH_PORT, keys only"
mkdir -p /etc/ssh/sshd_config.d
printf 'Port %s\nPasswordAuthentication no\nKbdInteractiveAuthentication no\n' "$SSH_PORT" > /etc/ssh/sshd_config.d/10-redroid-vm.conf
if [ -n "$SSH_KEY" ]; then
  install -d -m 700 -o droid -g users /home/droid/.ssh
  touch /home/droid/.ssh/authorized_keys
  grep -qxF "$SSH_KEY" /home/droid/.ssh/authorized_keys || echo "$SSH_KEY" >> /home/droid/.ssh/authorized_keys
  chown droid:users /home/droid/.ssh/authorized_keys; chmod 600 /home/droid/.ssh/authorized_keys
elif [ ! -s /home/droid/.ssh/authorized_keys ]; then
  log "WARNING: no --ssh-key and no authorized key yet: you cannot log in once the Terminal app is off"
fi
systemctl enable ssh >/dev/null 2>&1 || true
systemctl restart ssh

# The containers' init writes a lot to the kernel log, which goes to the serial console; a quiet console saves CPU.
echo 'kernel.printk = 1 4 1 3' > /etc/sysctl.d/90-redroid-quiet-console.conf
sysctl -q -p /etc/sysctl.d/90-redroid-quiet-console.conf

log "ReDroid: $COUNT x $IMAGE"
install -m 0755 "$HERE/redroid-up" /usr/local/bin/redroid-up
printf 'REDROID_COUNT=%s\nREDROID_IMAGE=%s\n' "$COUNT" "$IMAGE" > /etc/default/redroid
install -m 0644 "$HERE/redroid.service" "$HERE/dropcaches.service" "$HERE/dropcaches.timer" /etc/systemd/system/
usermod -aG docker droid
systemctl daemon-reload
systemctl enable docker redroid.service dropcaches.timer >/dev/null 2>&1
systemctl start dropcaches.timer
docker pull -q "$IMAGE" >/dev/null
if [ "$START" = 1 ]; then
  log "starting the containers, one at a time (a few minutes)"
  systemctl restart redroid.service
  systemctl --no-pager --lines=0 status redroid.service | head -3
fi
log "done. Containers: adb connect 127.0.0.1:5555 (and up). Next: README, step 4 (the root VM service)."
