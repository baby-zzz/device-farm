#!/system/bin/sh
# Runs the Terminal app's Debian VM as a root service on the phone, without the Terminal app. Started at boot by Magisk
# (phone/magisk-service.sh), or by hand as root:  setsid sh /data/adb/redroid-vm/vm.sh </dev/null >/dev/null 2>&1 &
#
# Why: the Terminal app inflates the VM's memory balloon (to 50 %) and the VM inherits the app's background state whenever the
# app is not on screen, so the VM stalls when the screen turns off. Here crosvm runs as root with the arguments the Terminal app's
# virtmgr uses, minus the balloon, display, input, sound and shared folder.
#
# It sets up a tap (phone side GATEWAY, VM side VM_ADDR, the address guest/setup.sh gave the VM), NAT to the internet, policy
# routing, the LAN forwards from config, keeps them applied (Android rewrites its rules when the network changes), keeps Wi-Fi in
# low-latency mode, and restarts crosvm when it exits. Settings: /data/adb/redroid-vm/config (phone/config.example).
# The disk is booted whole (root=/dev/vda), not as the Terminal app's GPT partition, and read-write from the start: the image's
# fstab names that partition, so its remount would fail and leave / read-only until guest/setup.sh has fixed fstab.
# Logs: $DIR/vm.log (this script), $DIR/crosvm.log, $DIR/console.log (the VM's serial console).
set -u
DIR=${REDROID_VM_DIR:-/data/adb/redroid-vm}
# defaults; config overrides them
NAME=redroid-vm
IMAGES=/data/data/com.android.virtualization.terminal/files/linux
MEM=8192
CPUS=8
TAP=rvm0
GATEWAY=10.99.0.1
VM_ADDR=10.99.0.2
WLAN=wlan0
SSH_LAN_PORT=2222
SSH_VM_PORT=2222
ADB_ALLOW=""
ADB_LAN_BASE=15555
ADB_COUNT=3
WIFI_LOW_LATENCY=1
[ -r "$DIR/config" ] && . "$DIR/config"
NET=${GATEWAY%.*}.0/24
CROSVM=/apex/com.android.virt/bin/crosvm
CH=$(echo "$NAME" | tr -c 'A-Za-z0-9\n' '_' | cut -c1-12)   # iptables chain prefix
mkdir -p "$DIR"
log() { echo "$(date '+%F %T') $*" >> "$DIR/vm.log"; }

# rule <table> <chain> <-A|-I> <match...>: adds the rule unless the chain already has it. Never flush: this runs every 30 s, and
# a flush leaves a gap in which LAN connections reach the phone itself and are refused.
rule() {
  t=$1 c=$2 op=$3; shift 3
  iptables -w -t "$t" -C "$c" "$@" 2>/dev/null || iptables -w -t "$t" "$op" "$c" "$@"
}

net_up() {
  ip link show "$TAP" >/dev/null 2>&1 || ip tuntap add mode tap vnet_hdr name "$TAP"
  ip addr show dev "$TAP" | grep -q "$GATEWAY/" || ip addr add "$GATEWAY/24" dev "$TAP"
  ip link set "$TAP" up
  sysctl -q -w net.ipv4.ip_forward=1
  # Android routes by policy rules into per-network tables: traffic to the VM uses the main table (the tap's route), the VM's
  # traffic the Wi-Fi network's table. Low preference numbers: before Android's own rules.
  ip rule show | grep -q "to $NET lookup main" || ip rule add pref 9000 to "$NET" lookup main
  ip rule show | grep -q "from $NET lookup $WLAN" || ip rule add pref 9001 from "$NET" lookup "$WLAN"
  ip route show table main | grep -q "^$NET dev $TAP" || ip route add "$NET" dev "$TAP" table main 2>/dev/null
  iptables -w -t nat -N "${CH}_PRE" 2>/dev/null; iptables -w -t nat -N "${CH}_NAT" 2>/dev/null; iptables -w -N "${CH}_FWD" 2>/dev/null
  rule nat PREROUTING -I -j "${CH}_PRE"
  rule nat POSTROUTING -I -j "${CH}_NAT"
  rule filter FORWARD -I -j "${CH}_FWD"
  rule nat "${CH}_NAT" -A -s "$NET" ! -o "$TAP" -j MASQUERADE
  rule filter "${CH}_FWD" -A -i "$TAP" -j ACCEPT
  rule filter "${CH}_FWD" -A -o "$TAP" -j ACCEPT
  [ -n "$SSH_LAN_PORT" ] && rule nat "${CH}_PRE" -A -i "$WLAN" -p tcp --dport "$SSH_LAN_PORT" -j DNAT --to-destination "$VM_ADDR:$SSH_VM_PORT"
  # ReDroid's adb has no authentication: whoever reaches the port gets a root shell in the container. Forwarded only from
  # ADB_ALLOW (a source address or subnet); otherwise use an SSH tunnel.
  if [ -n "$ADB_ALLOW" ]; then
    i=0
    while [ "$i" -lt "$ADB_COUNT" ]; do
      rule nat "${CH}_PRE" -A -i "$WLAN" -s "$ADB_ALLOW" -p tcp --dport $((ADB_LAN_BASE + i)) -j DNAT --to-destination "$VM_ADDR:$((5555 + i))"
      i=$((i + 1))
    done
  fi
}

# Wi-Fi in power-save mode (screen off) makes the LAN path to the VM slow and drops connections.
wifi_awake() { [ "$WIFI_LOW_LATENCY" = 1 ] && cmd wifi force-low-latency-mode enabled >/dev/null 2>&1; }

keep_net() { while true; do net_up 2>/dev/null; wifi_awake; sleep 30; done; }

until [ "$(getprop sys.boot_completed)" = 1 ]; do sleep 5; done
for f in vmlinuz initrd.img root_part; do
  [ -f "$IMAGES/$f" ] || { log "missing $IMAGES/$f: set up the Terminal app first (README step 1)"; exit 1; }
done
# The Terminal app would start the same disk: two VMs on one disk corrupt it.
if [ "$IMAGES" = /data/data/com.android.virtualization.terminal/files/linux ] &&
   pm list packages -e 2>/dev/null | grep -q '^package:com.android.virtualization.terminal$'; then
  log "the Terminal app is enabled and uses the same disk: disabling it"
  am force-stop com.android.virtualization.terminal
  pm disable-user --user 0 com.android.virtualization.terminal >/dev/null 2>&1
fi
CIDATA=""
[ -f "$IMAGES/cidata.iso" ] && CIDATA="--block path=$IMAGES/cidata.iso,ro=true,lock=false"
net_up; keep_net &
echo -1000 > /proc/self/oom_score_adj 2>/dev/null   # inherited by crosvm: never the low-memory killer's victim
while true; do
  log "starting the VM $NAME (mem $MEM MiB, $CPUS vCPUs)"
  # $CIDATA unquoted on purpose: empty or two words
  "$CROSVM" --extended-status --log-level info run --disable-sandbox --name "$NAME" \
    --mem "$MEM" --cpus "$CPUS" --no-pmu --irqchip=kernel[allow-vgic-its=true] --force-disable-readonly-mem --no-balloon \
    --pci mem=[start=0x2c000000,size=0x2000000],cam=[start=0x2e000000,size=0x1000000] \
    --params "root=/dev/vda rw ds=nocloud arm64.nompam 8250.nr_uarts=4 console=ttyS0" --params coherent_pool=16384 \
    --initrd "$IMAGES/initrd.img" \
    --serial "type=file,path=$DIR/console.log,hardware=serial,num=1" \
    --block "path=$IMAGES/root_part,ro=false,lock=false" \
    $CIDATA \
    --net "tap-name=$TAP" \
    "$IMAGES/vmlinuz" >> "$DIR/crosvm.log" 2>&1
  log "the VM exited ($?); restarting in 10 s"
  sleep 10
done
