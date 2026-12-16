#!/system/bin/sh
# Magisk boot hook: installed as /data/adb/service.d/redroid-vm.sh (root, 0755) by host/install-phone.sh. Magisk runs
# service.d scripts late in boot; this one starts phone/vm.sh in the background and returns.
sh /data/adb/redroid-vm/ctl.sh start >/dev/null 2>&1
