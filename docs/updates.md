# Android updates on the rooted phone

Every Android update writes a stock, unpatched boot image (`init_boot` on recent Pixels) to the other slot. If the phone
installed an update and restarted on its own, it would come back **without root**, and without root the VM does not start. That
is true however Magisk was installed. So:

- **Turn off automatic system updates** (Developer options). The phone still downloads updates, but it does not restart into
  them on its own.
- **Update by hand**, the way most Magisk users do, when the test pool is idle.

## Before the first update: Magisk's backup

Step 1 below needs Magisk's backup of the original image. Magisk makes one only when it patched a stock image **on the phone**.
If you rooted with "Select and Patch a File" and fastboot (README, step 2), it has none. Give it one, from the computer, with
the original `init_boot.img` of the build the phone runs now:

```sh
host/magisk-backup.sh init_boot.img
```

It checks that the image is the one Magisk patched (by the SHA1 Magisk recorded) and stores it as
`/data/magisk_backup_<SHA1>/boot.img.gz`, where Magisk's Restore Images looks. Nothing is flashed. After each update done as
below, Magisk makes the backup of the new build itself.

## The update

1. **Magisk, Uninstall, Restore Images.** Puts the original `init_boot` back on the running slot. Do not reboot. (Pixel updates
   are usually incremental, and they check the current boot images first: a patched image makes the update fail.)
2. **Settings, System, Software updates.** Install the update, but **do not restart** when it asks.
3. **Magisk, Install, Install to Inactive Slot (After OTA).** Magisk patches the new `init_boot` on the other slot and keeps a
   backup of it.
4. **Restart** from Magisk (its button, or the update's).

## Afterwards

```sh
adb shell "su -c 'id -u'"                 # 0: root survived
host/install-phone.sh status              # the VM is running
adb shell pm list packages -d | grep virtualization.terminal   # the Terminal app is still disabled
adb shell settings get global ota_disable_automatic_update     # 1 (automatic updates still off)
```

An update can turn the Terminal app back on. The root service disables it again at its next start; check that it did.

## If it goes wrong

- **No root after the update** (Magisk shows "N/A"): patch the new build's `init_boot.img` as in the README, step 2, flash it,
  then run `host/magisk-backup.sh` with the new build's original image.
- **The update refuses to install:** step 1 was skipped, or Magisk had no backup. Flash the running build's original
  `init_boot.img` with fastboot (`fastboot flash init_boot init_boot.img`), boot, install the update, then root again.
- **The phone does not boot** after flashing: `fastboot flash init_boot` with the build's **original** image. The phone boots
  without root; patch again.
- **Fallback without wiping:** flash the new build's full factory image with its `flash-all` script **after removing `-w`**
  from it (with `-w` it erases the phone), then root again.
