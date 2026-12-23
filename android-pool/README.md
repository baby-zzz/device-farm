# android-pool

One queue of Android UI tests over emulators, ReDroid containers and real phones on several machines.

A client asks the pool to run the end-to-end tests of a commit. The **coordinator** builds the APKs once. It puts every test in one
queue, longest first, and gives each test to whichever device is free. The devices belong to **worker** services on other machines.
A test whose worker drops goes to another device.

Read [SECURITY.md](../SECURITY.md) before you put a pool on a network. A pool runs your build and test code as a service account.

## How it works

| Part | What it is |
|---|---|
| **Coordinator** | One service. The only entry point for clients. It fetches the commit, builds the app and the test APK with Gradle, owns the queue and the results, and sends tests to the workers. It can have emulators of its own. |
| **Worker** | The same service on another machine. It runs no Gradle. It receives the finished APKs and test commands from the coordinator, and only from the coordinator. |
| **Emulators** | On a Mac with Apple silicon: headless Android emulators, started from a saved snapshot in about 3 seconds. |
| **ReDroid containers** | On Linux ARM64 (single-board computers, or the Linux VM of a [rooted Pixel](../pixel-avf/README.md)): Android in Docker containers. |
| **Phones on USB** | Real phones that a host holds over adb are extra slots after its emulators. A host can also reach a phone over adb on TCP. |

What the pool does for every run:

- **One queue.** Every test is one item. The queue runs the longest tests first, from durations the pool measured in earlier runs.
  Every free device of every host takes the next test. A long class of tests is not the floor of the run time.
- **Build once.** The coordinator builds the two APKs and ships them to the workers (about 100 MB, seconds on a LAN). One build on the
  fastest machine is faster than a build on each. A worker never runs the commit's Gradle code.
- **Memoization by content key.** The pool hashes what the tests read (the git object ids of your `e2e_paths`, plus your `key_scheme`
  and the emulator and image settings). A class that passed for that content is answered from the store. A request for content that
  fully passed before runs nothing. A failure is never stored.
- **Retries.** A failed test runs once more (`attempts`). A failure followed by a pass is reported as flaky. The retry goes to another
  host first.
- **Infrastructure failures are not test failures.** A test whose device or host fails goes back to the front of the queue without
  costing an attempt. A device that gets stuck is taken out, started again and probed until it answers. A worker that stops answering
  leaves the run, and its running tests go to the other devices. A test that fails three times for infrastructure reasons still fails.
- **Memory guard.** Each host watches its own free memory. When it runs short, it stops giving new tests to one device after another,
  down to one. It never interrupts a running test. It lets devices back in slowly. A second guard (the load cooldown) does the same for
  a host whose CPU is overloaded or that keeps reading memory back from swap. Details: [CONFIG.md](CONFIG.md) and the header of
  `shared/memory_guard.py`.
- **Roles.** Every client has an API key with a role. The service keeps only the SHA-256 hash of each key. `commit` starts runs of
  commits of your main branch. `upload` and `branch` also run a source tree that is not on main. `coordinator` is the coordinator's
  key on a worker. A plugin can add roles (for example a release-smoke role).
- **Unit mode.** A request can ask for the JVM unit tests too. They run in a second Gradle build on the coordinator, while the
  devices run the end-to-end tests, and their JUnit and coverage XML come back with the results.

## What you need

- A **coordinator**: a Mac with Apple silicon (macOS), with an unprivileged role account, a read-only deploy key for your repository
  and a free port (default 8444).
- **Workers** (any number): more Macs with Apple silicon, or Linux ARM64 hosts with Docker, `adb` and a kernel with binderfs
  (`/dev/binderfs`) for ReDroid. The Linux installer installs Docker and adb with `apt`.
- Python 3 (the macOS installer uses Homebrew's when present, for OpenSSL 3) and `openssl`. The macOS installer downloads a pinned
  JDK and the Android command-line tools with checked hashes.
- An Android Gradle project in a git repository, with end-to-end tests in `androidTest`.
- Optional: a reverse proxy ([`nginx.example.conf`](nginx.example.conf)), an OIDC provider for the dashboard sign-in, node_exporter
  for the phone metrics.

A phone-sized worker (a Pixel with ReDroid containers in its VM) is covered by [`pixel-avf/`](../pixel-avf/README.md).

## Configure

One JSON file holds your project's settings: the repository and deploy key, the content-key paths, the Gradle tasks, the APK paths,
your application id, the labels, the listen address and the sign-in.

1. Copy [`pool.example.json`](pool.example.json) and delete what you do not change. [CONFIG.md](CONFIG.md) lists every key with its
   default and explains how the file, the defaults and the `DF_ANDROID_*` environment variables combine.
2. Keep that file, and a small file of installer names (`--defaults`), in **your own** repository. This repository has no project
   names. The installers take both as options.
3. Install with `--config <your file>`. The installer merges the files and puts the result in the state directory, owned by root, so
   a run cannot change the pool's configuration.

Only the coordinator needs `dispatch_hosts`, `power_links` and the sign-in keys. A worker needs little more than its size and its
keys.

## Install

The installers read the code from this repository's `service/` and `../shared/` folders. Run them from a clone. Names of accounts,
directories and services come from `--defaults <file>`. Without it they use generic names (`_dfpool`, `/opt/device-farm-android-pool`,
`/var/lib/device-farm`). CONFIG.md "Installing" lists the variables.

### A Mac (coordinator, or a worker with emulators)

1. Create the role account first: no login, no administrator rights, no keychain items. On macOS use `sysadminctl` or `dscl`.
2. Run the installer as an administrator:

   ```sh
   sudo android-pool/install-macos.sh --defaults my.install.defaults --config my.pool.conf.json --size 3
   ```

   It installs the JDK, the Android SDK, the emulator and the system image, owned by root. It creates the state directory, a
   self-signed TLS certificate, an API-key file, and a LaunchDaemon. If the account has no deploy key, it creates one and prints the
   **public** key. Add that as a read-only deploy key of your repository.
3. Create keys with `--add-key <id>:<role>` (repeat it). The installer writes each new key to `new-key-<id>.txt` in the state
   directory, owned by root, mode 0600. Move it to the system that uses it and delete the file. Never paste a key anywhere.
4. Check: `curl -sk https://localhost:8444/v1/health`.

Run the installer again to change anything. It is idempotent and keeps keys, certificate, state, `--dispatch`, `--usb-devices` and
`--metrics-file`. It restarts the service, so reinstall a host only when its health says `"busy": false` and `"queued": 0`.
Update workers first and the coordinator last.

`--size` is the number of emulators. More emulators do not mean faster tests: a Mac is CPU-bound beyond two or three busy emulators,
and six at once made each test slower and caused app-start ANRs in our measurements. Start with 3 and measure. `--gpu host` (the
default) is cheaper in CPU than `swiftshader_indirect`; use the second if host rendering misbehaves.

### A Linux ARM64 worker (ReDroid)

```sh
sudo android-pool/install-linux.sh --defaults my.install.defaults --size 3 --label worker-1 \
  --coordinator-hash <sha256 of the coordinator's key>
```

It installs Docker and adb, mounts binderfs, creates the role account in the `docker` group, installs the code, writes the state, and
installs the systemd unit. `--coordinator-hash` is required on a first install. There is no default. `--image` picks the ReDroid
image: a CPU without 32-bit support (a Tensor G5) or a recent GKI kernel needs a 64-bit-only image such as
`redroid/redroid:16.0.0_64only-250627`. `--idle-stop` is the number of seconds without a run before the containers stop. A host
that is reserved for the pool should keep them warm with a large value.

### Connect the workers to the coordinator

The coordinator holds one key of role `coordinator`. Each worker holds its SHA-256 hash.

1. Create the key (for example on the coordinator with `--add-key coordinator:coordinator`). Compute its hash:
   `printf %s "$KEY" | shasum -a 256`. Give the hash to each Linux worker with `--coordinator-hash`. For a Mac worker, merge the entry
   `{"id": "coordinator", "role": "coordinator", "sha256": "<hash>"}` into its `keys.json`.
2. Put the key itself in `<state_dir>/worker-key` on the coordinator (owner: the role account, mode 0600). The workers' certificates
   (each worker's `<state_dir>/tls/cert.pem`, all in one PEM file) go to `<state_dir>/worker-cert.pem` on the coordinator, same owner
   and mode. A worker's certificate must name the address the coordinator uses (`--san IP:<address>`), because the coordinator pins it.
3. Install the coordinator with `--dispatch "label-1=https://192.0.2.11:8444 label-2=https://192.0.2.12:8444"`.
4. Check `GET /v1/health` on the coordinator: `"mode": "coordinator"`, each worker `"ok": true`, and the `emulators` totals.

A worker takes sessions, APKs and commands only from the key of role `coordinator`, and only from the one that started the session.
The coordinator refuses sessions.

## Phones on USB

A host can hold real phones as extra slots after its emulators. List them by adb serial: `--usb-devices "<serial> <serial>"`.
Set `usb_devices` the same way in the config. A serial like `192.0.2.20:5555` is a phone reached over adb on TCP.

Setup for each phone: turn on Developer options and USB debugging, plug it into the host and unlock it. The pool runs its **own** adb
server (port 5137, the role account's key). On macOS one adb server claims a USB device, so stop any other user's adb first
(`adb kill-server`; Android Studio starts one too). Start the pool's adb once as the role account and accept "Allow USB debugging?" on
the phone, with **Always allow from this computer**. A phone keeps everything else it has: the pool touches only the app under test.

What the pool does with a phone:

- **Never boots, resets, reboots or wipes it.** It installs the app and the test APK for user 0 only, clears only the app's data
  between tests, and force-stops the app at the end. It turns animations off, keeps the screen awake while it is plugged in, and turns
  adb install verification off.
- **Battery.** A phone below **50 %** battery takes no new tests until it is back at **80 %** (`phone_battery_low`,
  `phone_battery_resume`). A phone that holds a charge limit on purpose (plugged in, long-life or adaptive charging, at or above 70 %,
  `phone_hold_min`) need not reach 80 %.
- **Heat.** A phone that is hot (thermal status MODERATE or above, or a battery at **42 °C** when the phone has no thermal HAL)
  takes no new tests until it is cool again (status below MODERATE, at most **37 °C**). A running test finishes first.
- **Charging.** A phone below 90 % that is neither charging nor full (and not holding a limit) is "not charging". It rests, and
  after a 60-second grace the pool re-attaches its USB (`svc usb setFunctions`) without a reboot, at most twice, 5 minutes apart.
  If it still does not charge, it is marked failed and the log says a person must replug it. A phone reached over TCP has no cable
  to re-attach: it is marked failed at once.
- **Screen.** A phone without a lock credential sleeps between runs and while it cools down. An AMOLED panel kept lit burns in. A
  phone with a PIN keeps its screen on, because once locked it needs a person to unlock it. A locked screen makes a phone `down`
  with that reason.
- **Memory guard.** A phone uses none of the host's RAM, so the memory guard never holds it back.
- **Port.** A phone keeps up only on a port that gives more than 500 mA. On a plain USB 2.0 port a heavily loaded phone can lose
  charge.

The host reads its phones every 30 seconds (`phone_every`) and shows each phone's battery, temperature and state in
`GET /v1/health` (`pool.phones`) and on the dashboard. With `--metrics-file <path>.prom` the coordinator writes every phone's
metrics (up, battery percent, cooling, not charging, charge failed, paused) for node_exporter's textfile collector. Create the file
for the role account first. The metrics' name prefix is `metrics_prefix`.

### Pause a phone or a node

You can take a phone out of the pool for a while (manual testing on it, for example). A pause has an end (default 60 minutes, at most
24 hours) and a reason. While a phone is paused, the pool changes nothing on it. It still reads battery and temperature.

```sh
p="sudo -u <role account> env DF_ANDROID_STATE=<state_dir>/pool DF_ANDROID_USB_DEVICES=<serial> python3 <code dir>/emulator_pool.py"
$p pause <serial> --minutes 120 --reason "manual test"
$p paused
$p resume <serial>
```

The API does the same: `POST` and `DELETE /v1/phones/<serial>/pause` with a JSON body `{"minutes": 120, "reason": "..."}`. On a
coordinator, `POST` and `DELETE /v1/nodes/<worker label | local>/pause` stop new tests on one worker's emulators (or the
coordinator's own). Only keys of role `coordinator` or `upload` (and signed-in administrators on the dashboard) may pause.

### A phone and a worker that share a battery

When a worker's containers run in the same phone whose own Android is a pool slot, their load drains and heats the phone. Set
`power_links` on the coordinator, `{"<worker label>": "<phone serial>"}`. While that phone rests (its whole cool-down), the worker
gets no new tests. Tests already running finish. If the phone is not connected or its battery cannot be read, nothing is withheld.

## The dashboard

`GET /` or `/ui` shows the pool: nodes and their devices, active run and progress, memory and load, statistics, recent runs and the
error log. `GET /v1/ui-state` is the same data as JSON. These pages need no key, so keep the pool on a private network (see
SECURITY.md) and put [`nginx.example.conf`](nginx.example.conf) in front of it.

Pausing from the dashboard needs a sign-in. Two ways, both off until you configure them:

- **OIDC.** Set `oidc_issuer`, `oidc_client_id`, `oidc_admin_claim`, `oidc_admin_value` and `public_url`. The sign-in is the
  authorization code flow with PKCE, as a **public client without a secret**. Create the client at your provider with exactly one
  redirect URI, `<public_url>/oidc/callback`. The service asks the provider's userinfo endpoint who the user is. A user whose
  `oidc_admin_claim` contains `oidc_admin_value` is an administrator. The service sets its own session cookie (8 hours, `Secure`,
  `HttpOnly`, `SameSite=Strict`, signed with a key that lives only in memory, so a restart signs everyone out). The cookie may only
  call the pause endpoints, and only with an `Origin` equal to `public_url` (or one of `allowed_origins`) and the header
  `X-Requested-With: dashboard`. The redirect URI comes from `public_url`, never from the request's Host header.
- **Break-glass local account** for the day your provider is down. Set `local_admin` to `true`. List the addresses the form is served
  from in `public_url` or `allowed_origins` (https only). Without one the service refuses to start. Create an account on the
  coordinator, as the service account:

  ```sh
  sudo -u <role account> python3 <code dir>/android_pool_service.py local-admin add alice
  ```

  It asks for a password (at least 14 characters), then prints an `otpauth://` URI and a base32 secret **once**. Add it to an
  authenticator app. Other commands: `list`, `passwd`, `reset-totp`, `unlock`, `remove`. Five wrong attempts lock a user name for 15
  minutes (each further lockout doubles it, up to 24 hours). A client address gets 10 attempts in 15 minutes. Put your reverse proxy
  in `trusted_proxies` so the limit sees the real client address. The accounts are in a SQLite file in the state directory
  (scrypt hashes, TOTP secrets), mode 0600. Accounts are never created over the web.

### The dashboard's icon

This repository ships no icon. A project that wants one supplies its own image file: set `favicon` to its path (or install it with
`--favicon <file>`, which copies it root-owned and sets the key). The service checks the file when it starts (a regular file of at most
1 MB, not writable by group or others, ending in `.ico`, `.png`, `.svg`, `.jpg`, `.jpeg` or `.gif`) and refuses to start otherwise. It
then answers `GET /favicon.ico` without a key and links the icon from the dashboard and the sign-in pages. Without the setting nothing
changes.

## Plugins

A plugin is a Python module in `plugin_dir`, named in `plugins`. It adds routes, key roles, run executors and `emulator_pool.py`
sub-commands for behaviour that is not a value, such as a release smoke test. Plugin code runs inside the service, so the
directory and its files must belong to root and be writable by nobody else. The installers copy `--plugins-dir` for you. CONFIG.md
"Plugins" lists the functions a module can define.

There is also a hook: an executable `<hooks_dir>/pre-run` runs once per device when it is warmed up.

## Talking to the pool

Every call except the open ones sends `Authorization: Bearer <key>`. Examples (the key is in `$KEY`, never on a shared command line):

```sh
POOL=https://pool.example.com

# is the content of this commit already tested?
curl -s -H "Authorization: Bearer $KEY" "$POOL/v1/results/<content key>"

# run the tests of a commit of your main branch (40 hex characters)
curl -s -X POST -H "Authorization: Bearer $KEY" -d '{"commit": "<sha>", "unit": true}' "$POOL/v1/runs"
#   -> 202 {"id", "status": "queued", "position"}  or  {"id", "status": "passed", "cached": true}

# or run a tree that is not on main (roles upload and branch): a tar.gz of your e2e_paths
curl -s -X POST -H "Authorization: Bearer $KEY" --data-binary @tree.tar.gz "$POOL/v1/uploads?unit=1"

curl -s -H "Authorization: Bearer $KEY" "$POOL/v1/runs/<id>"                 # status
curl -s -H "Authorization: Bearer $KEY" "$POOL/v1/runs/<id>/log?offset=0"    # the log; X-Log-Offset gives the next offset
curl -s -H "Authorization: Bearer $KEY" "$POOL/v1/runs/<id>/results" -o results.tar.gz   # JUnit XML, summary.json, logcat of failures
curl -s -X DELETE -H "Authorization: Bearer $KEY" "$POOL/v1/runs/<id>"       # cancel: only the key that started it
```

A run ends as `passed`, `failed`, `timeout`, `cancelled` or `error` (no verdict: for example, no device came up). A queue holds
`max_queue` runs, and a full queue answers 429. A request can narrow the run with `classes` and leave tests out with `skip`.
The commit must be an ancestor of your configured branch, and a test name must exist in that commit's test sources: the service
reads both itself, not from the caller. Open endpoints (no key): `/`, `/ui`, `/v1/ui-state`, `/v1/health`. The complete list of
routes is in the header of `service/android_pool_service.py`.

## Operations

- **Health.** `GET /v1/health` shows the mode, the queue, the devices that are up and allowed, the memory and load state, and each
  worker. A coordinator also lists its workers' phones.
- **Logs.** The service log is `<state_dir>/service.log`. A run's log is the one clients stream. Every test line carries the host and
  the device that ran it, and the memory guard logs every change.
- **By hand.** `emulator_pool.py` has `boot <n>`, `retire <n>`, `stop-all`, `status`, `pause`, `resume` and `paused`. Run it as the
  role account with the service's environment.
- **Keys.** Add a key with a reinstall and `--add-key`. To revoke one, remove its entry from `keys.json` and restart the service.
- **Certificates** last 825 days. Replace one before it expires: delete the old files in `<state_dir>/tls/`, reinstall, and give the
  new certificate to whoever pins it (the coordinator's `worker-cert.pem`, your reverse proxy).
- **Idle.** Emulators stay warm between runs and stop after `idle_stop` seconds. One emulator holds about 6 GB of RAM, so do not set
  that high on a Mac you also use for other work.
- **Tests of the code.** From the repository root: `python3 -m unittest discover -s tests`. They use fake tools and need no device.
- **Remove a pool.** Stop and unload the service (`launchctl bootout system/<label>` or `systemctl disable --now <unit>`), then delete
  `<code dir>`, `<state_dir>` and the role account.

## License

ISC, see [LICENSE](../LICENSE). Android, ReDroid and the emulator are their authors' projects under their own licenses.
