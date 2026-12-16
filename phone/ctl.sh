#!/system/bin/sh
# Controls the root VM service on the phone, as root:  sh /data/adb/redroid-vm/ctl.sh start|stop|status|unnet
# (host/install-phone.sh calls it over adb.)
DIR=${REDROID_VM_DIR:-/data/adb/redroid-vm}
NAME=redroid-vm
[ -r "$DIR/config" ] && . "$DIR/config"

# vm.sh and its network loop: processes whose arguments are exactly "sh $DIR/vm.sh" (so this script never matches itself)
script_pids() { ps -A -o PID,ARGS | awk -v s="$DIR/vm.sh" '$2 == "sh" && $3 == s && NF == 3 { print $1 }'; }
# the crosvm of this VM, by its --name (another VM on the phone is left alone)
crosvm_pids() {
  for p in $(pidof crosvm); do
    tr '\0' ' ' < "/proc/$p/cmdline" | grep -q -- " --name $NAME " && echo "$p"
  done
}

case "${1:-}" in
  start)
    [ -n "$(script_pids)" ] && { echo "already running"; exit 0; }
    setsid sh "$DIR/vm.sh" </dev/null >/dev/null 2>&1 &
    echo "started; the VM boots in about a minute"
    ;;
  stop)
    for p in $(script_pids); do kill "$p"; done
    for p in $(crosvm_pids); do kill "$p"; done
    sleep 3
    [ -z "$(crosvm_pids)" ] && echo "stopped" || { echo "crosvm still running: $(crosvm_pids)"; exit 1; }
    ;;
  unnet)
    # removes what vm.sh set up on the phone's network: the iptables chains and their jumps, the policy rules, the tap
    [ -n "$(script_pids)" ] && { echo "stop the VM first" >&2; exit 1; }
    TAP=rvm0 GATEWAY=10.99.0.1
    [ -r "$DIR/config" ] && . "$DIR/config"
    NET=${GATEWAY%.*}.0/24
    CH=$(echo "$NAME" | tr -c 'A-Za-z0-9\n' '_' | cut -c1-12)
    while iptables -w -t nat -D PREROUTING -j "${CH}_PRE" 2>/dev/null; do :; done
    while iptables -w -t nat -D POSTROUTING -j "${CH}_NAT" 2>/dev/null; do :; done
    while iptables -w -D FORWARD -j "${CH}_FWD" 2>/dev/null; do :; done
    iptables -w -t nat -F "${CH}_PRE" 2>/dev/null; iptables -w -t nat -X "${CH}_PRE" 2>/dev/null
    iptables -w -t nat -F "${CH}_NAT" 2>/dev/null; iptables -w -t nat -X "${CH}_NAT" 2>/dev/null
    iptables -w -F "${CH}_FWD" 2>/dev/null; iptables -w -X "${CH}_FWD" 2>/dev/null
    while ip rule del to "$NET" lookup main 2>/dev/null; do :; done
    while ip rule del from "$NET" 2>/dev/null; do :; done
    ip link del "$TAP" 2>/dev/null
    echo "network removed"
    ;;
  status)
    [ -n "$(crosvm_pids)" ] && echo "VM $NAME: running (crosvm $(crosvm_pids))" || echo "VM $NAME: not running"
    echo "--- $DIR/vm.log"; tail -n 3 "$DIR/vm.log" 2>/dev/null
    echo "--- $DIR/console.log"; tail -n 5 "$DIR/console.log" 2>/dev/null
    ;;
  *) echo "usage: $0 start|stop|status|unnet" >&2; exit 2 ;;
esac
