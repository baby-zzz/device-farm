# ios-pool

One queue of iOS UI tests over warm Simulator pools on several Macs, plus a real iPhone on USB.

A client asks the pool to run the UI tests of a commit. The **coordinator** splits the tests over the Simulators of every Mac, longest
first, and gives the classes you label to a real iPhone. It merges the results into one verdict and one set of result bundles. Results
are kept by content key, so the same content is never tested twice.

Read [SECURITY.md](../SECURITY.md) before you put a pool on a network. A pool runs your build and test code as a service account.

## How it works

| Part | What it is |
|---|---|
| **Coordinator** | One service on one Mac. The only entry point for clients. It fetches the commit, plans the run, owns the queue and the results, and sends tests to the workers. It can have Simulators of its own. |
| **Worker** | The same service on another Mac. It runs one Mac's share of a plan on its Simulators. It receives plans and trees from the coordinator, and only from the coordinator. |
| **Simulator pool** | On each Mac: a fixed number of named Simulators (`<simulator_prefix> <n>`), booted once and kept warm. Each takes one `xcodebuild test-without-building` run. |
| **Device worker** | The same service started as a LaunchAgent in the GUI session of a standard account on the Mac the iPhone is plugged into. It runs trees on that phone, for the coordinator only. |
| **Scripts** | `pool-dispatch.sh` (the plan over several Macs) and `pool-test.sh` (one Mac's share), in [`scripts/`](scripts/README.md). They know nothing about your project. |
| **Hooks** | Your project's own steps (a build argument, a Simulator warm-up). See [Scripts and hooks](#scripts-and-hooks). |

What the pool does for every run:

- **One queue.** Every UI test class is one item. The plan puts the longest classes first, from durations the pool measured in earlier
  runs (or from a seed you give it), onto the Simulators of every Mac in proportion to their number and speed. The shortest fifth is
  handed out as Simulators free up. A long class is not the floor of the run time.
- **Build once per Mac.** Each Mac runs one `xcodebuild build-for-testing` and then one `test-without-building` per Simulator.
- **Unit tests too.** A request can ask for the unit tests. They are one more item of the same run, planned with the UI tests and
  never retried.
- **Memoization by content key.** The coordinator hashes what the tests read (the git object ids of your `key_paths`, plus your
  `key_scheme`, the Xcode build and the coverage setting). A class that passed for that content is answered from the store, and only
  the other classes run. A run for content that fully passed before runs nothing. A failure is never stored.
- **Retries.** A UI test that fails runs once more (`IOS_POOL_RETRIES`, default 1; 0 runs it once). A failure followed by a pass
  shows in the log as a retried test.
- **Infrastructure is not a pass.** A Mac that does not answer is left out before the plan is made, and the others take its tests. A run
  that could not be fully tested (a timeout, a Mac that ran nothing) ends as "not fully tested" (exit 75), never as a pass.
- **Memory guard.** Each Mac watches its free memory. When it runs short, the service withholds one Simulator after another, down to
  one. It never interrupts a running test, and it lets Simulators back in slowly. The settings are `DF_MEM_GUARD*` environment
  variables, described in the header of `shared/memory_guard.py`.
- **Load cooldown.** A second guard in the same file watches the whole Mac. A Mac whose CPU is overloaded (90 % or more for 5 minutes),
  or that keeps reading memory back from swap, gets no new work until it has drained. Each cooldown lowers the Mac's Simulator limit
  by one, and one comes back after a day. The dashboard shows `COOLDOWN (load)`. `DF_LOAD_GUARD=0` turns it off. If every Mac is
  overloaded, a run waits at most 10 minutes and then uses the least loaded one.
- **Roles.** Every client has an API key with a role. The service keeps only the SHA-256 hash of each key. `commit` starts runs of
  commits of your main branch. `upload` and `branch` also run a source tree that is not on main. `coordinator` is the coordinator's key
  on a worker. The dashboard's pause buttons need a signed-in administrator, or a key of role `upload`.
- **The device lane.** Classes listed in a label file of your repository run on the iPhone, one run at a time. When the phone is away
  (unplugged, locked, hot, low, paused, not answering) its classes run on the Simulators. That fallback is never a failure.

## What you need

- **Macs with Apple silicon**, one per worker plus the coordinator (it can be one of them), each with Xcode, the Simulator runtime
  you test on (`iOS-27-2` is the default of the scripts; set the `<runtime>` field of each host spec) and an unprivileged role
  account. The installer needs an administrator.
- An **Xcode project in a git repository**: a scheme that builds the app, a UI test target, and a unit test target. The pool builds it
  with `xcodebuild`. It needs one short, reliable UI test (`probe_test`) that the scripts use to warm up and probe a Simulator.
- A read-only **deploy key** for that repository. The service fetches the commit itself and refuses anything that is not an ancestor of
  your configured branch.
- Python 3 (the installer uses Homebrew's when present, because the system Python's LibreSSL fails the TLS handshake with the
  service's certificate) and `openssl`.
- For the device lane: an iPhone with Developer Mode and UI Automation on, paired and trusted, a standard account with a GUI session on
  its Mac, an Apple Development signing identity and two development provisioning profiles for it, and
  [libimobiledevice](https://libimobiledevice.org/) for the battery readings.
- Optional: a reverse proxy ([`nginx.example.conf`](nginx.example.conf)), an OIDC provider for the dashboard sign-in, node_exporter for
  the phone's metrics.

## Configure

One JSON file holds your project's settings: the repository and deploy key, the Xcode names, the content-key paths, the labels, the
listen address and the sign-in.

1. Copy [`pool.example.json`](pool.example.json) and delete what you do not change. [CONFIG.md](CONFIG.md) lists every key with its
   default and explains how the file, the defaults and the `DF_IOS_*` environment variables combine. The keys marked **required** have
   no default: the service refuses to start without them.
2. For a device worker, copy [`device.example.json`](device.example.json) too (the phone's UDID, the two profile names, the team).
3. Keep those files, and a small file of installer names (`--defaults`), in **your own** repository. This repository has no project
   names. The installers take them as options.
4. Install with `--config <your file>` (repeatable; later files win). The installer merges the files and puts the result in the state
   directory, owned by root, so a run cannot change the pool's configuration.

Only the coordinator needs `dispatch_hosts`, `device_urls`, `host_labels` and the sign-in keys. A worker needs little more than the
project's names and its own keys.

## Scripts and hooks

The service runs two scripts for every run. They are installed next to the service, owned by root, and run as the pool account:
**the tested commit never chooses them.** Everything they need comes from your configuration. [`scripts/README.md`](scripts/README.md)
has their interface.

Project behaviour that is not a value goes in a **hook**: an executable file in the hooks directory
(`<code dir>/hooks.d`, owned by root, mode 0755, never group- or world-writable). Hooks run as the pool account.
A hook that is not an executable regular file, or that is writable by others, is skipped with a log line. The slots:

| Slot | Runs | Contract |
|---|---|---|
| `build` | once, before `build-for-testing` | Prints `ARG <xcodebuild argument>` lines (added to the build) and `ENV NAME=value` lines (exported into it). A non-zero exit fails the run. |
| `pre-run` | once per Simulator, after the build and warm-up, in parallel | Gets the Simulator's UDID. A non-zero exit or a timeout takes that Simulator out of the pool for the run. A warm-up that may fail should end with `exit 0`. |
| `post-run` | once, at the end | Gets the run's exit code. Its failure is logged and never changes the verdict. |
| `content-key` | by the service, when it computes a content key | Prints lines that are hashed into the key after the path hashes. Empty output adds nothing. A non-zero exit refuses the run. |

[`hooks.d/README.md`](hooks.d/README.md) lists the variables every hook gets, and [`hooks.d/pre-run.example`](hooks.d/pre-run.example)
shows one. The installer copies `hooks.d/` and every `--hooks-dir` you give it (later directories win, file by file). A hook is code
that runs on your Macs: review it like the rest of your build.

## Install

The installers read the code from this repository's `service/`, `scripts/`, `hooks.d/`, `device-worker/` and `../shared/` folders. Run
them from a clone. Names of accounts, directories and services come from `--defaults <file>`. Without it they use generic names
(`_dfpool`, `/opt/device-farm-ios-pool`, `/var/lib/device-farm/ios-pool`). CONFIG.md "Installing" lists the variables.

### A worker

1. Create the role account first: no login, no administrator rights, no keychain items (`sysadminctl` or `dscl`).
2. Run the installer as an administrator:

   ```sh
   sudo ios-pool/install-macos.sh --defaults my.install.defaults --config my.pool.conf.json \
     --hooks-dir my-hooks.d --durations my-class-durations.json
   ```

   It installs the code, the scripts and the hooks owned by root. It creates the state directory, a self-signed TLS certificate, an
   API-key file and a LaunchDaemon. If the account has no deploy key, it creates one and prints the **public** key. Add that as a
   read-only deploy key of your repository.
3. Check: `curl -sk https://localhost:8443/v1/health`.

`--durations` is your seed of per-class durations (JSON). Without it the first plan counts tests instead of seconds, and the pool
learns the real durations after its first runs.

### The coordinator

The coordinator is installed like a worker, with `--dispatch` and the keys for your clients:

```sh
sudo ios-pool/install-macos.sh --defaults my.install.defaults --config my.pool.conf.json --config my.coordinator.conf.json \
  --dispatch "local:6:1.2:iOS-27-2 https://192.0.2.11:8443|2|1|iOS-27-2 https://192.0.2.12:8443|2|1|iOS-27-2" \
  --add-key ci:commit --add-key dev:upload --add-key coordinator:coordinator
```

A host spec is `local:<simulators>[:<speed>[:<runtime>]]` for the coordinator's own Simulators, or
`<https url>|<simulators>[|<speed>[|<runtime>]]` for a worker. `<speed>` is a relative factor: a faster Mac gets proportionally more
tests. The dispatcher may use up to two Simulators more than the number you set, once runs have shown that the Mac copes.

The installer writes each new key to `new-key-<id>.txt` in the state directory, owned by root, mode 0600. Move it to the system that
uses it and delete the file. Never paste a key anywhere. A reinstall keeps keys, certificate and state and rewrites the LaunchDaemon
from its options, so pass the same `--dispatch` and `--device` every time. Update workers first and the coordinator last.

#### Connect the workers to the coordinator

The coordinator holds one key of role `coordinator`. Each worker holds its SHA-256 hash.

1. Make the key (`--add-key coordinator:coordinator` on the coordinator, or any random string). Compute its hash:
   `printf %s "$KEY" | shasum -a 256`. On each worker, merge `{"id": "coordinator", "role": "coordinator", "sha256": "<hash>"}` into
   `keys.json` in its state directory.
2. Put the key itself in `<state dir>/worker-key` on the coordinator (owner: the role account, mode 0600). Put the workers'
   certificates (each worker's `<state dir>/tls/cert.pem`, all in one PEM file) in `<state dir>/worker-cert.pem`. A worker's certificate
   must name the address the coordinator uses (`--san IP:<address>`), because the coordinator pins it.
3. Check `GET /v1/health` on the coordinator: each worker should answer.

A worker takes plans and trees only from the key of role `coordinator`. The coordinator refuses trees.

### The device lane

Each iPhone has its own device worker: its own LaunchAgent, port, state folder, key and certificate.

1. **The account.** Create a standard (non-administrator) account on the Mac the phone is plugged into. Log it in once so it has a GUI
   session (CoreDevice, which talks to the phone, exists only per GUI session). Leave it logged in with fast user switching. Give it no
   Apple ID and no administrator rights.
2. **The phone.** Turn on Developer Mode and Enable UI Automation, pair and trust the Mac, plug it in, and set Auto-Lock to Never
   while charging.
3. **Signing.** In that account's login keychain, import an Apple Development identity. Install two development provisioning profiles
   for it: one for the app and one for the test targets (a wildcard id covers the test bundle and the UI test runner). Both must list
   the phone's UDID. Their names go in `device_app_profile` and `device_tests_profile`. They expire after a year. A project that signs
   with settings of its own lists them in `device_build_settings`.
4. **The worker.** Read the plan first, then apply:

   ```sh
   ios-pool/install-device-worker.sh plan  --defaults my.install.defaults --config my.pool.conf.json --config my.device.conf.json
   ios-pool/install-device-worker.sh apply --defaults my.install.defaults --config my.pool.conf.json --config my.device.conf.json \
     --listen 192.0.2.13 --port 8445 --metrics-file /path/to/textfile/ios_pool.prom
   ```

   It checks that the account is no administrator, has a GUI session and holds the identity and both profiles, and that the profiles
   list the phone. It installs the code, creates the worker's state, certificate and key pair, loads the LaunchAgent and prints the
   worker's health. `--listen` is `127.0.0.1` when the coordinator runs on the same Mac, else the Mac's LAN address.
5. **The coordinator.** When the coordinator is another Mac, copy `device-key` (mode 0600, owner of the pool account) and
   `device-cert.pem` from the worker's `<state dir>` to the coordinator's, and delete the worker Mac's copy of the key. Run
   `install-macos.sh` on the coordinator again with its usual options and `--device https://<listen>:<port>`.
6. **A second phone.** Use `--name <name>` and its own `--port` and metrics file. The coordinator lists it in `device_urls` as
   `"<name>=<url>"`. Keep the phones that test the same things: a pass on any phone is a device pass.
7. **The label file.** The classes that run on the phone are listed, one per line, in the file named by `device_labels_file` in your
   repository. The coordinator reads it from the commit it tests, so it is part of the content key.

What the lane does:

- It splits each run. Labelled classes go to the phones that are available, one run at a time per phone, the biggest class first to the
  phone with the fewest tests. The other classes run on the Simulators beside them.
- Before a run it checks that the phone is attached and unlocked. If the phone or its signing cannot run the tests, the run ends
  "unavailable" and those classes run on the Simulators. A device run that ran and failed is a failure.
- **Battery and heat.** A phone below 50 % battery or at 42 °C takes no tests until it is back at 80 % and at most 37 °C. A phone
  that is plugged in but not charging rests as well. A charging fault that lasts 10 minutes marks the phone `failed`, and the metrics
  say so. A person has to replug it. The pool never reboots or resets the phone. A phone at 75 % or more that is not charging is taken
  to hold a charge limit on purpose. The limits are the `phone_*` keys.
- **Memoization.** Device passes and Simulator passes are stored apart: a device pass is never taken for a Simulator pass.
- **Metrics.** With `--metrics-file`, the worker writes battery, temperature, cooling, paused and charging state for node_exporter's
  textfile collector, under your `metric_prefix`.

To retire the lane: `install-device-worker.sh remove`, run `install-macos.sh` again without `--device`, delete the key and certificate
copies.

## Pause a phone or a Mac

Take a phone out of the pool for a while (manual testing on it, for example). A pause has an end (default 60 minutes, at most 24
hours) and a reason. While it lasts, the pool treats the phone as away and sends nothing to it.

```sh
sudo -u <device account> python3 <code dir>/ios_pool_service.py pause --minutes 120 --reason "manual test"
sudo -u <device account> python3 <code dir>/ios_pool_service.py status
sudo -u <device account> python3 <code dir>/ios_pool_service.py resume
```

The API does the same: `POST` and `DELETE /v1/device/pause` with a JSON body `{"minutes": 120, "reason": "...", "device": "<name>"}`. On
the coordinator, `POST /v1/nodes/pause {"node": "local or the worker's URL", "minutes": 120}` and
`DELETE /v1/nodes/pause?node=<node>` stop new tests on one Mac. The run that is going finishes as planned. Only a key of role `upload`
(and a signed-in administrator on the dashboard) may pause. The keys CI uses cannot take its own Macs away.

## The dashboard

`GET /` or `/ui` shows the pool: nodes and their Simulators, the active run and its progress, memory and load, the phones, recent runs
and the error log. `GET /v1/ui-state` is the same data as JSON. These pages need no key, so keep the pool on a private network (see
SECURITY.md) and put [`nginx.example.conf`](nginx.example.conf) in front of it.

Pausing from the dashboard needs a sign-in. Two ways, both off until you configure them:

- **OIDC.** Set `oidc_issuer`, `oidc_client_id`, `oidc_admin_claim`, `oidc_admin_value` and `public_url`. The sign-in is the
  authorization code flow with PKCE, as a **public client without a secret**. Create the client at your provider with exactly one
  redirect URI, `<public_url>/oidc/callback`. The service asks the provider's userinfo endpoint who the user is. A user whose
  `oidc_admin_claim` contains `oidc_admin_value` is an administrator. The service sets its own session cookie (8 hours, `Secure`,
  `HttpOnly`, `SameSite=Strict`, signed with a key that lives only in memory, so a restart signs everyone out). The cookie may only
  call the pause endpoints, and only with an `Origin` equal to `public_url` (or one of `allowed_origins`) and the header
  `X-Requested-With: dashboard`. The redirect URI comes from `public_url`, never from the request's Host header.
- **Break-glass local account** for the day your provider is down. Set `local_admin` to `true` and list the addresses the form is
  served from in `public_url` or `allowed_origins` (https only). Without one the service refuses to start. Create an account on the
  coordinator, as the service account:

  ```sh
  sudo -u <role account> python3 <code dir>/ios_pool_service.py local-admin add alice
  ```

  It asks for a password (at least 14 characters), then prints an `otpauth://` URI and a base32 secret **once**. Add it to an
  authenticator app. Other commands: `list`, `passwd`, `reset-totp`, `unlock`, `remove`. Five wrong attempts lock a user name for 15
  minutes (each further lockout doubles it, up to 24 hours). A client address gets 10 attempts in 15 minutes. Put your reverse proxy
  in `trusted_proxies` so the limit sees the real client address. The accounts are in a SQLite file in the state directory (password
  hashes and TOTP secrets), mode 0600. Accounts are never created over the web.

### The dashboard's icon

This repository ships no icon. A project that wants one supplies its own image file: set `favicon` to its path (or install it with
`--favicon <file>`, which copies it root-owned and sets the key). The service checks the file when it starts (a regular file of at most
1 MB, not writable by group or others, ending in `.ico`, `.png`, `.svg`, `.jpg`, `.jpeg` or `.gif`) and refuses to start otherwise. It
then answers `GET /favicon.ico` without a key and links the icon from the dashboard and the sign-in pages. Without the setting nothing
changes.

## Security

- **What a client can ask.** "Run these tests of this commit", nothing else. The service fetches the commit itself with the read-only
  deploy key and refuses a commit that is not an ancestor of your branch. Test names are checked against that commit's UI test
  sources. Sizes, names and run times are bounded, and one run goes at a time per service.
- **Uploaded trees run code that is not on main.** Roles `upload` and `branch` exist for that. The code runs as the role account on
  every Mac. Give those roles only to people and systems that already have a shell on the build Macs.
- **The role account** has no login, no administrator rights and no keychain items. The code, the scripts and the hooks are owned by
  root, so a run cannot change them. The configuration is owned by root too.
- **The device account** is a standard account with no Apple ID. Its keychain holds only a development identity, which can sign apps for
  the registered phone and nothing else. Branch code can use that identity and read the profiles, and the test runner runs as that
  account. Never put a release credential there, and never sign the phone in to a real Apple ID or a real user account.
- **Keys** are stored as SHA-256 hashes. A new key's plaintext is written once to a file owned by root. The device worker holds the
  hash of one key, of role `coordinator`, and answers only the coordinator over TLS with a pinned certificate.
- **Network.** The service is for private networks. Its dashboard and health pages need no key.

## Operations

- **Health.** `GET /v1/health` shows the mode, the queue, the Simulators that are up and allowed, the memory and load state, and each
  worker and phone.
- **Logs.** The service log is `<state dir>/service.log`. A run's log is the one clients stream, and the memory guard and the load guard
  log every change.
- **Keys.** Add a key with a reinstall and `--add-key`. To revoke one, remove its entry from `keys.json` and restart the service.
- **Certificates** last 825 days. Replace one before it expires: delete the old files in `<state dir>/tls/`, reinstall, and give the
  new certificate to whoever pins it (the coordinator's `worker-cert.pem`, your reverse proxy). For the device worker, delete its
  `tls/` folder and run `apply` again.
- **Results.** The coordinator keeps the last `memo_keep` content keys and the last `keep` finished runs. A new `key_scheme` re-tests
  everything.
- **Tests of the code.** From the repository root: `python3 -m unittest discover -s tests`. They use fake tools and need no Mac.
- **Remove a pool.** Stop and unload the service (`launchctl bootout system/<label>`), then delete `<code dir>`, `<state dir>` and the
  role account.

## Talking to the pool

Every call except the open ones sends `Authorization: Bearer <key>`. The scripts `pool-service-run.sh` and `pool-remote-run.sh` are
clients: they queue a run, wait, print its log and unpack the result bundles. Their key file is `DF_IOS_POOL_KEY_FILE`
(default `~/.config/device-farm/ios-pool.key`), and `DF_IOS_POOL_CACERT` pins the service's certificate.

```sh
POOL=https://ios-pool.example.com

# is the content of this commit already tested?
curl -s -H "Authorization: Bearer $KEY" "$POOL/v1/results/<content key>"

# run the tests of a commit of your main branch (40 hex characters); "unit": true adds the unit tests
curl -s -X POST -H "Authorization: Bearer $KEY" -d '{"commit": "<sha>", "unit": true}' "$POOL/v1/runs"
#   -> 202 {"id", "status": "queued", "position"}  or  {"id", "status": "passed", "cached": true}

# or run a tree that is not on main (roles upload and branch): a tar.gz of your key_paths
curl -s -X POST -H "Authorization: Bearer $KEY" --data-binary @tree.tar.gz "$POOL/v1/uploads"

curl -s -H "Authorization: Bearer $KEY" "$POOL/v1/runs/<id>"                 # status
curl -s -H "Authorization: Bearer $KEY" "$POOL/v1/runs/<id>/log?offset=0"    # the log
curl -s -H "Authorization: Bearer $KEY" "$POOL/v1/runs/<id>/results" -o results.tar.gz   # the result bundles
curl -s -X DELETE -H "Authorization: Bearer $KEY" "$POOL/v1/runs/<id>"       # cancel
```

A run ends as `passed`, `failed`, `timeout`, `cancelled` or `error`. A queue holds `max_queue` runs, and a full queue answers 429. A
request can narrow the run with `classes` and leave tests out with `skip`. A request for `coverage` returns the result bundles of all
Simulators merged into one. Open endpoints (no key): `/`, `/ui`, `/v1/ui-state`, `/v1/health`. The complete list of routes is in the
header of `service/ios_pool_service.py`.

Git hooks can use the same API: a `post-commit` hook that uploads the commit's tree in the background (unless that content already
passed or is queued), and a `pre-push` hook that waits for the result of the tip and never blocks when the pool is unreachable. Those
hooks are your project's own. The pool only needs a key of role `upload` for them.

## License

ISC, see [LICENSE](../LICENSE). Xcode, the Simulator and libimobiledevice are their authors' projects under their own licenses.
