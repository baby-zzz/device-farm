# pixel-avf: ReDroid on a Pixel's Linux VM

Run [ReDroid](https://github.com/remote-android/redroid-doc) Android containers in the Linux VM of a Pixel phone, and keep
the VM running with the screen off. The phone becomes several Android test devices at once: the containers, plus the phone
itself.

This is the companion to our article about our test device farm (link to follow). We run three ReDroid 16 containers on a
Pixel 10 Pro next to the phone's own Android, as part of the test pool for our Android app.

> **Read this first.** This guide unlocks the bootloader and roots the phone. Unlocking **erases the phone**. A rooted phone
> with an unlocked bootloader loses Google Wallet tap-to-pay and shows a warning at every boot, and each Android update needs a
> few manual steps. Use a phone you dedicate to testing. ReDroid's adb has **no authentication**: anyone who reaches a
> container's adb port gets a root shell in it. These scripts never expose it unless you say from where.

## How it works

Recent Pixel phones include a **Linux Terminal** app ("Linux development environment" in Developer options).
It runs a Debian VM through the Android Virtualization Framework (AVF). The VM's kernel has what ReDroid needs: binder,
binderfs, ashmem, overlayfs and virtual network devices.

The Terminal app is built for a terminal you open now and then, not for a server. When it is not on screen, it inflates the
VM's memory balloon (from 10% to 50% of the VM's memory) and the VM shares the app's background state. With the screen off or
another app in front, the VM slows to a crawl within a minute. A UI test always puts another app in front.

So, after a one-time setup inside the Terminal app, a root service on the phone runs the same VM with `crosvm` directly, the
way the Terminal app does, but without the balloon and the app's lifecycle:

```
 LAN ── phone (Wi-Fi) ── tap 10.99.0.1 ── VM 10.99.0.2 (Debian) ── Docker ── redroid-0 :5555
        port 2222 → VM sshd                                               ── redroid-1 :5556
        ports 15555.. → containers' adb (only if you allow it)            ── redroid-2 :5557
```

| Path | Runs on | What |
|---|---|---|
| `guest/setup.sh` | the VM, once, in the Terminal app | Docker, adb, sshd (keys only), a fixed address for the root service, the fstab fix, the ReDroid units |
| `guest/redroid-up`, `redroid.service` | the VM | starts the containers **one at a time** at boot (three at once need more memory than the VM has) |
| `guest/dropcaches.*` | the VM | drops the page cache every 5 minutes |
| `phone/vm.sh` | the phone, as root | the VM as a root service: tap, NAT, LAN forwards, Wi-Fi low-latency mode, restarts crosvm |
| `phone/ctl.sh` | the phone, as root | `start`, `stop`, `status` |
| `phone/magisk-service.sh` | the phone | Magisk boot hook: starts the VM at every boot |
| `phone/config.example` | the phone | memory, CPUs, addresses, forwards |
| `host/install-phone.sh` | your computer | installs and controls the phone side over adb |
| `host/magisk-backup.sh` | your computer | gives Magisk the backup of the original boot image that updates need |

## What you need

- A Pixel with the Linux Terminal app. We use a **Pixel 10 Pro** (16 GB) on Android 16. A phone with 12 GB can run fewer
  containers. Other phones with AVF and the Terminal app may work; we have not tried them.
- A phone you can erase, with **OEM unlocking** allowed (Developer options). Carrier-locked phones often cannot unlock.
- A computer with `adb` and `fastboot` (Android SDK platform-tools) and a USB cable, and an SSH key pair.

**Pick the right ReDroid image.** The Tensor G5 (Pixel 10) has no 32-bit ARM support, so only 64-bit-only images start. On the
Android 16 kernel, older ReDroid versions crash early (Android 13's libvintf does not know the kernel version). We use
`redroid/redroid:16.0.0_64only-250627`, the default here.

## 1. Unlock the bootloader (erases the phone)

Do this first: unlocking erases everything, the Linux VM included.

1. Developer options: **OEM unlocking** on, **USB debugging** on. Connect the phone and accept the computer's key.
2. `adb reboot bootloader`, then `fastboot flashing unlock`, and confirm on the phone with the volume and power keys.
3. The phone erases itself and restarts. Set it up again and turn Developer options and USB debugging on again.

## 2. Root with Magisk

1. Download the factory image of **exactly** the build the phone runs (Settings, About phone, Build number) from Google's
   [factory images page](https://developers.google.com/android/images), and unzip `init_boot.img` from the inner
   `image-<device>-<build>.zip`. Keep it: updates need it.
2. Install the [Magisk](https://github.com/topjohnwu/Magisk/releases) app. Copy `init_boot.img` to the phone. In Magisk:
   **Install, Select and Patch a File**, pick it. Copy the patched `magisk_patched-*.img` back to the computer.
3. `adb reboot bootloader`, `fastboot flash init_boot magisk_patched-*.img`, `fastboot reboot`. Open Magisk; if it offers
   additional setup, accept.
4. Let adb become root: `adb shell su -c id`, and allow **Shell** in Magisk's prompt on the phone.
5. Give Magisk its backup of the original image: `host/magisk-backup.sh init_boot.img`. Magisk keeps a backup only when it
   patches a stock image on the phone itself; after "Select and Patch a File" it has none, and "Direct Install" on an already
   patched image does not make one. Every Android update needs it (step 8).

## 3. Set up the Linux VM in the Terminal app

1. Developer options, **Linux development environment**: on. Open the **Terminal** app and let it download Debian.
2. In the Terminal app's settings, give the disk room (the containers' images and data live there; we use most of the phone's
   free space).
3. In the Terminal, get this repository and run the setup with your **public** SSH key:

   ```sh
   sudo apt-get update && sudo apt-get install -y git
   git clone https://github.com/baby-zzz/device-farm
   sudo device-farm/pixel-avf/guest/setup.sh --ssh-key "ssh-ed25519 AAAA... you@laptop" --no-start
   ```

   `--no-start` installs everything without starting the containers inside the Terminal app (the app would struggle with
   them). Options: `--count N` containers (default 3), `--image`, `--addr`/`--gateway` (if `10.99.0.0/24` is in use on your
   network; then set `GATEWAY` and `VM_ADDR` in the phone's config to match), `--ssh-port` (default 2222). Run it again to
   change one.
4. Close the Terminal app.

The setup also changes `/etc/fstab` to mount `/` by filesystem UUID: the Terminal app boots the disk as a partition, the root
service as a whole disk, and the original entry names the partition.

## 4. Install the root VM service

On the computer, in this repository's `pixel-avf/` folder:

```sh
cp phone/config.example my-phone.conf     # optional: change memory, CPUs, forwards
host/install-phone.sh install my-phone.conf
```

It copies the phone side to `/data/adb/redroid-vm/`, installs the Magisk boot hook, **disables the Terminal app** (both would
use the same disk) and starts the VM. Within about a minute the VM answers on the phone's port 2222; the containers start one
after another over the next few minutes.

```sh
host/install-phone.sh status
ssh -p 2222 droid@<phone's LAN address> 'docker ps; adb devices'
```

Default memory is 8 GB for the VM. Three ReDroid 16 containers take about 1.2-1.3 GB each under UI tests. Leave the phone's own
Android at least 4 GB.

## 5. Keep the phone reachable

- **Give it a fixed address** on your router (a DHCP reservation for the phone's Wi-Fi MAC; turn off MAC randomization for
  that network on the phone).
- **Keep it on the charger.** The phone sleeps as usual; the VM does not need the screen. In our test the VM ran 7 minutes with
  the screen off and the phone dozing without a single gap in its heartbeat.
- **Wi-Fi low-latency mode** (on by default, `WIFI_LOW_LATENCY=1`): otherwise the Wi-Fi power-save mode makes the LAN path slow
  and drops connections while the screen is off.
- **Turn off automatic system updates** (Developer options). An update replaces the rooted boot image; without root, the VM
  does not start (step 8).

## 6. Use the containers

**Through SSH (default, nothing exposed):**

```sh
ssh -p 2222 -N -L 5555:127.0.0.1:5555 -L 5556:127.0.0.1:5556 -L 5557:127.0.0.1:5557 droid@<phone>
adb connect 127.0.0.1:5555        # and 5556, 5557
```

**Directly from your LAN:** set `ADB_ALLOW` in the config to the address or subnet of the machines that run your tests (for
example `ADB_ALLOW=192.168.1.20`), and run `host/install-phone.sh install my-phone.conf` again. Then `adb connect
<phone>:15555` (and 15556, 15557) works from there, and nowhere else.

**The phone itself is a test device too.** Keep it on USB, or use adb over TCP (`adb tcpip 5555`, or the persistent
`setprop persist.adb.tcp.port 5555` as root) from the same test host. It runs your tests on real hardware, next to the containers.

Turn animations off in each container for UI tests:

```sh
for s in window_animation_scale transition_animation_scale animator_duration_scale; do adb -s 127.0.0.1:5555 shell settings put global $s 0; done
```

## 7. Day to day

| | |
|---|---|
| `host/install-phone.sh status` | is the VM running; last lines of its logs |
| `host/install-phone.sh stop` / `start` | until the next boot |
| `/data/adb/redroid-vm/vm.log`, `crosvm.log`, `console.log` | the service, crosvm, the VM's serial console |
| `sudo systemctl restart redroid` (in the VM) | restart the containers, one at a time |
| `docker rm -f redroid-1 && sudo systemctl restart redroid` | a fresh container |

A phone reboot needs nothing from you: Magisk starts the VM, and the containers come up a few minutes later.

## 8. Android updates

See [docs/updates.md](docs/updates.md). In short: Magisk, **Uninstall, Restore Images**; install the update **without
rebooting**; Magisk, **Install, Install to Inactive Slot (After OTA)**; reboot.

## Optional: a watchdog for the pool worker

If the phone runs a [device-farm Android pool](../android-pool/README.md) worker in its VM, `host/avf-watchdog.sh` keeps it healthy.
Run it every 60 seconds on the machine that reaches the phone over adb (for example the pool's coordinator), as the pool's service
account and through the pool's own adb server. It does two things:

- It keeps adb connected to the phone's fixed TCP address, so the phone's own Android stays a slot of the pool.
- When the worker's health URL has not answered `"ok": true` for 3 checks in a row, it restarts the VM service on the phone
  (`ctl.sh stop`, then `ctl.sh start`, as root over adb). It never reboots the phone.

It needs a phone with a fixed address and adb on a fixed TCP port (`setprop persist.adb.tcp.port 5555` as root), and a route from
that machine to the worker's port in the VM. The `vm.sh` in this folder forwards only SSH and the containers' adb. Add your own
forward for the worker, or use an SSH tunnel, and point `DF_AVF_HEALTH` at it.

Every setting is an environment variable with no built-in default for addresses and paths: `DF_AVF_ADDR`, `DF_AVF_HEALTH`,
`DF_AVF_ADB` and `DF_AVF_STATE` are required (the script header lists the optional ones). On macOS,
`host/org.device-farm.avf-watchdog.plist.example` runs it as a LaunchDaemon. Copy it, replace the example addresses and follow
the install commands in its comment.

## What we measured

On a Pixel 10 Pro (Tensor G5, 16 GB), VM 8 vCPUs, three ReDroid 16 containers:

- Screen off, phone dozing, about 7 minutes: no gap in the VM's heartbeat; LAN ping 2-6 ms.
- Three UI tests on the phone itself and six in the containers at the same time: 9 of 9 passed.
- Cold start of the Settings app with all three containers busy: median about 1.4-1.8 s; on the phone's own Android about 0.3 s.
- A long full load makes the phone warm, and it throttles. A fan or a cool spot helps.

## What was tested

On a Pixel 10 Pro (Android 16, Magisk 31.1), from a fresh copy of the Terminal app's Debian image:

- `host/install-phone.sh install`, `status`, `stop`, `start`, `uninstall` (which leaves no network setup behind);
- `guest/setup.sh` run twice (the second run changes nothing it already did), with three ReDroid 16 containers booted;
- a VM restart: SSH back after about 30 s, the three containers booted again about 4.5 minutes later, with nothing done by
  hand;
- adb from the LAN with `ADB_ALLOW` set: answered from the allowed address, refused from another one;
- `host/magisk-backup.sh` against the running build.

Not part of that run: step 3 was done through a cloud-init seed instead of by hand in the Terminal app (the same commands),
and the rooting (steps 1-2) and the update procedure come from our own phone, not from this test. Our phone has run the same
root VM service since December 2026.

## Troubleshooting

- **Nothing answers after `install`.** `host/install-phone.sh status`, and read `console.log`. If sshd does not start, the
  guest setup did not run (step 3): `host/install-phone.sh stop`, `adb shell pm enable com.android.virtualization.terminal`, run
  it in the Terminal app, close the app, `host/install-phone.sh start`.
- **The containers reboot in a loop.** A 32-bit image on a 64-bit-only CPU, or an image older than the kernel. Use a
  `64only` ReDroid 16 image.
- **The VM stalls with the screen off.** Is it the root service or the Terminal app running it? The app must stay disabled.
- **`su: request rejected`.** Allow Shell in Magisk, Superuser.

## License

ISC, see [LICENSE](../LICENSE). ReDroid, Magisk, Debian and Android are their authors' projects under their own licenses.
