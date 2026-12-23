# Configuration of the iOS pool

Every setting of the iOS pool, with its default. The code has generic defaults: no project name, host, address, account or path. What
belongs to your project is configuration, and you keep it in your own repository. [`pool.example.json`](pool.example.json) is a
complete example with placeholders, and [`device.example.json`](device.example.json) holds the extras of a device worker.

## How a setting is read

From lowest to highest precedence: the defaults, then the JSON file, then the environment.

- **The file** is one JSON object. Its path is in `DF_IOS_CONFIG`. Without that, the service reads `<state dir>/pool.conf` when it
  exists. A key the code does not know is an error, and the error lists every unknown key, so a typo never passes silently.
  `install-macos.sh --config <file>` can be repeated (later files win, key by key). It merges the files and installs the result as
  `<state dir>/pool.conf`, owned by root, mode 0644. The code and its configuration deploy together. The device worker's
  `install-device-worker.sh --config` does the same.
- **The environment**: the key `foo_bar` is `DF_IOS_FOO_BAR`.
- **Types** are the default's type: whole number, number, boolean (`1/0`, `true/false`, `yes/no`, `on/off`), list (a JSON array, or a
  string split on commas and white space), object (a JSON object), string. An empty environment value for a number or boolean is ignored.
- **The state directory** comes from the environment only (`DF_IOS_HOME`; the installers write it into the service definition), because
  it says where the file is. Paths left `""` are filled in below it, or next to the code (`scripts_dir`, `hooks_dir`, `device_script`).
- **Required keys** have no default that names a project: `xcode_project`, `xcode_scheme`, `ui_target`, `unit_target`, `app_id`,
  `probe_test` and `ui_tests_glob`. The service refuses to start without them and names the missing keys. `repo` is needed only for
  runs of commits. They are marked **required** in the tables.
- The service, the device worker and the scripts the service starts read the same file. The scripts get the Xcode names,
  `DF_IOS_SIM_PREFIX` and `DF_HOOKS_DIR` in their environment.
- **JSON has no comments.** `pool.example.json` is plain JSON. This file explains each key. Copy the example and delete the keys you do
  not change: the defaults apply to every key you leave out.

## Keys

### The service

| Key | Type | Default | Meaning |
|---|---|---|---|
| `listen` | string | `0.0.0.0:8443` | address:port the HTTPS service listens on (installer `--listen`; the device worker's `--listen`/`--port`) |
| `cert` | string | `""` | TLS certificate; "" = `<state dir>/tls/cert.pem` |
| `tls_key` | string | `""` | TLS key; "" = `<state dir>/tls/key.pem` |
| `keys` | string | `""` | API keys (SHA-256 hashes); "" = `<state dir>/keys.json` |
| `timeout` | int | `1500` | seconds a whole run may take |
| `keep` | int | `5` | finished runs kept on disk |
| `tls` | bool | `true` | false serves plain HTTP (loopback only, for tests) |
| `fetch_timeout` | int | `120` | seconds a git fetch may take |
| `max_queue` | int | `8` | runs that may wait; more get 429 |
| `memo_keep` | int | `20` | memoized content keys kept |
| `merge_cmd` | list | `["xcrun", "xcresulttool", "merge"]` | merges result bundles into one (coverage runs): the command, then the bundles and `--output-path <out>` |
| `simctl` | list | `["xcrun", "simctl"]` | the simctl command (the memory guard shuts withheld Simulators down with it) |
| `host_label` | string | `""` | this host's name on the dashboard; "" = its short host name |
| `host_labels` | object | `{}` | the dashboard's names for the workers' hosts {"<host>": "<label>"}; a host without one shows its own name |
| `metrics_file` | string | `""` | node_exporter textfile for the phone's metrics; "" = none (installer `--metrics-file`) |
| `dashboard_title` | string | `iOS Device Pool` | title of the dashboard page and the issuer name of the local sign-in |
| `favicon` | string | `""` | path to the dashboard's icon, none by default (this repository ships none). A regular file of at most 1 MB that the service can read and that is not writable by group or others, ending in `.ico`, `.png`, `.svg`, `.jpg`, `.jpeg` or `.gif`; anything else stops the service at start-up with a message naming `favicon`. It is read once at start-up (a changed file needs a restart), served as `GET /favicon.ico` without a key (like `/ui`), and linked from every page of the dashboard and of the sign-in. `install-*.sh --favicon <file>` installs it root-owned and sets this key |
| `metric_prefix` | string | `df_ios_pool` | the textfile metrics' name prefix |
| `simulator_prefix` | string | `DF Pool` | the pool Simulators are named "<prefix> <n>" (passed to the scripts as DF_IOS_SIM_PREFIX; the service shuts down the extra ones by it). Changing it creates new Simulators beside the old ones |
| `ui_lock_dir` | string | `/Users/Shared/device-farm-locks/ios-ui.lock` | the lock the UI phases take (DF_IOS_UI_LOCK_DIR); other jobs on the Mac that must not run beside them take the same one |
| `durations_seed` | string | `""` | JSON of per-class durations that seeds the plan (DF_IOS_DURATIONS_SEED); "" = `<code dir>/durations-seed.json` when it exists, else the number of tests |

### Repository

| Key | Type | Default | Meaning |
|---|---|---|---|
| `repo` | string | `""` | the git URL commits are fetched from. **Required** for runs of commits; an uploaded tree needs none |
| `branch` | string | `main` | the branch commits must be ancestors of |
| `ssh_key` | string | `""` | the read-only deploy key; "" = the service account's default ssh identity |

### Coordinator and workers

| Key | Type | Default | Meaning |
|---|---|---|---|
| `dispatch_hosts` | string | `""` | makes this service the coordinator: pool-dispatch.sh host specs, e.g. `"local:6:1.2:iOS-27-2 https://192.0.2.11:8443|6|1|iOS-27-2"` (installer `--dispatch`) |
| `worker_key_file` | string | `""` | coordinator: key for the worker services; "" = `<state dir>/worker-key` |
| `worker_cacert` | string | `""` | coordinator: the workers' pinned certificates; "" = `<state dir>/worker-cert.pem` |

### What is tested and how (the project)

| Key | Type | Default | Meaning |
|---|---|---|---|
| `key_scheme` | string | `device-farm-ios-v1` | the first line of the content key's text: a new string re-tests everything |
| `key_paths` | list | `["ios"]` | what the tests read: the first is listed per top-level entry; all are uploaded (repository-relative) |
| `key_exclude` | list | `[]` | entries of the first path left out of the key and of uploads |
| `work_subdir` | string | `ios` | where xcodebuild and the scripts run, inside the work tree |
| `ui_tests_glob` | string | `""` | **required**: the UI test sources, repository-relative, e.g. `ios/AppUITests/*UITests.swift`. The service reads them to check test names |
| `device_labels_file` | string | `""` | the classes that run on the phone, one per line (repository-relative; "" = none, the device lane runs nothing) |
| `scripts_dir` | string | `<code dir>/scripts` | pool-dispatch.sh, pool-test.sh and their helpers: "" = <code dir>/scripts (installed root-owned), absolute = that directory, relative = inside the work tree |
| `hooks_dir` | string | `<code dir>/hooks.d` | "" = <code dir>/hooks.d (installed root-owned), passed to the scripts as DF_HOOKS_DIR |
| `xcode_project` | string | `""` | **required**: the Xcode project file name, e.g. `ExampleApp.xcodeproj` |
| `xcode_scheme` | string | `""` | **required**: the scheme that builds the app and both test targets |
| `ui_target` | string | `""` | **required**: the UI test target |
| `unit_target` | string | `""` | **required**: the unit test target (a run can ask for it too, as one item) |
| `app_id` | string | `""` | **required**: the app's bundle id, e.g. `com.example.app` |
| `probe_test` | string | `""` | **required**: a short, reliable UI test (`Class/test`). The scripts warm up and probe a Simulator with it |

### The device lane (the phone)

| Key | Type | Default | Meaning |
|---|---|---|---|
| `device_url` | string | `""` | coordinator: the device worker's URL (empty = no device lane; installer `--device`) |
| `device_urls` | list | `[]` | more phones, one device worker each, `"<name>=<url>"`; key and certificate `<state dir>/device-key-<name>`, `device-cert-<name>.pem` |
| `device_key_file` | string | `""` | the key for it; "" = `<state dir>/device-key` |
| `device_cacert` | string | `""` | its pinned certificate; "" = `<state dir>/device-cert.pem` |
| `device_poll` | float | `3.0` | seconds between the coordinator's polls of a device run |
| `device` | bool | `false` | true on the device worker (the device worker, a LaunchAgent in the phone account's GUI session) |
| `device_udid` | string | `""` | the phone's UDID (device worker; installer `--udid`) |
| `devicectl` | list | `["xcrun", "devicectl"]` | the CoreDevice command |
| `device_lock_check` | bool | `true` | check the phone's lock state before a run |
| `device_script` | string | `<code dir>/device-test.sh` | the script that builds and runs on the phone; "" = `<code dir>/device-test.sh` |
| `device_probe_timeout` | int | `20` | seconds a probe of the phone may take |
| `ideviceinfo` | list | `["ideviceinfo"]` | libimobiledevice's ideviceinfo (the phone's power, read-only) |
| `idevicediagnostics` | list | `["idevicediagnostics"]` | libimobiledevice's idevicediagnostics |
| `phone_battery_low` | float | `50.0` | a phone below this % takes no tests ... |
| `phone_battery_resume` | float | `80.0` | ... until it is back at this % |
| `phone_hot_c` | float | `42.0` | a phone at this temperature (C) takes no tests ... |
| `phone_cool_c` | float | `37.0` | ... until it is at or below this |
| `phone_charge_below` | float | `90.0` | charge-fault check below this % |
| `phone_hold_min` | float | `75.0` | a phone at or above this % may hold its charge |
| `phone_failed_after` | float | `600.0` | seconds a charging fault lasts before it is "failed" (the alert) |
| `phone_every` | float | `30.0` | seconds between reads of the phone |
| `device_app_profile` | string | `""` | name of the installed development provisioning profile of the app (substituted for `{app_profile}`) |
| `device_tests_profile` | string | `""` | ... and of the test targets (`{tests_profile}`) |
| `device_team` | string | `""` | the Apple team id (`{team}`; DEVELOPMENT_TEAM is set when it is not empty) |
| `device_build_settings` | list | `[]` | extra xcodebuild settings (`NAME=VALUE`) of a device build, for a project that selects its signing with settings of its own; `{app_profile}`, `{tests_profile}`, `{team}` are filled in |

### Dashboard sign-in

| Key | Type | Default | Meaning |
|---|---|---|---|
| `oidc_issuer` | string | `""` | the provider's issuer URL, e.g. https://id.example.com/realms/farm |
| `oidc_client_id` | string | `device-farm-dashboard` | a public client (PKCE, no secret) |
| `oidc_admin_claim` | string | `groups` | the userinfo claim that says who is an administrator ... |
| `oidc_admin_value` | string | `""` | ... and the value it must contain ("" = nobody) |
| `public_url` | string | `""` | this service's external base URL (the redirect URI is built from it, never from the Host header) |
| `local_admin` | bool | `false` | the break-glass local sign-in (username, password, TOTP) |
| `allowed_origins` | list | `[]` | extra exact origins accepted for the sign-in form and for the cookie-authenticated pause calls |
| `trusted_proxies` | list | `[]` | peers whose X-Real-IP / X-Forwarded-For is believed for the sign-in rate limit (the reverse proxy) |

## Scripts and hooks

The pool scripts (`pool-dispatch.sh`, `pool-test.sh` and their helpers) run from `scripts_dir`. By default that is `<code dir>/scripts`,
installed by the installer from `ios-pool/scripts/` (or `--scripts-dir`), owned by root. A commit never chooses the code that runs as
the pool account. A relative `scripts_dir` is inside the tested commit's work tree; only tests use that. The service hands the scripts
everything they need (the Xcode names, `simulator_prefix`, `hooks_dir`, `ui_lock_dir`, `durations_seed`, `key_paths` and `key_exclude`
as the upload paths), so the installed copy reads no file beside it.

Behaviour of your project that is not a value goes in a **hook**: an executable in `hooks_dir`, by default `<code dir>/hooks.d`. The
installer copies `ios-pool/hooks.d/` and each `--hooks-dir` there, owned by root, laid over each other in order (your hooks after the
generic ones). The slots (`build`, `pre-run`, `post-run`, and `content-key` for the service) are in [hooks.d/README.md](hooks.d/README.md).
The service itself has no plugin seam.

## Installing

`install-macos.sh` installs the pool (a LaunchDaemon). `install-device-worker.sh` installs the phone's worker (a LaunchAgent in the
phone account's GUI session). Both install the code, the configuration, the scripts and the hooks together. Everything a project names
for its Macs is in a file of shell assignments, which you pass with `--defaults <file>`.

| Variable | Default | Meaning |
|---|---|---|
| `ACCOUNT` | `_dfpool` | the unprivileged role account that runs the service. Create it first: no login, no administrator rights. |
| `ACCOUNT_HOME` | `/var/lib/device-farm` | its home directory |
| `STATE` | `/var/lib/device-farm/ios-pool` | the state directory (`DF_IOS_HOME`) |
| `CODE` | `/opt/device-farm-ios-pool` | the code, the scripts and the hooks, owned by root |
| `LABEL` | `org.device-farm.ios-pool-service` | the LaunchDaemon label |
| `DEPLOY_KEY` | `$ACCOUNT_HOME/.ssh/id_ed25519` | the read-only git deploy key. It is created, and its public key printed, when missing. |
| `DEFAULT_KEYS` | none | the keys a first install creates, as `"<id>:<role> ..."` |
| `SAN_NAMES` | none | extra DNS names of the self-signed certificate (the name your reverse proxy verifies) |
| `DEVICE_USER` | `_dfdevice` | device worker: the standard account the phone's signing belongs to |
| `DEVICE_STATE_NAME` | `device-farm-ios-worker` | device worker: its state folder under `~/Library/Application Support` |
| `DEVICE_LABEL` | `org.device-farm.ios-device-worker` | device worker: its LaunchAgent label (`.<name>` is added for a second phone) |

Options of `install-macos.sh`: `--defaults`, `--config` (repeatable), `--scripts-dir`, `--hooks-dir` (repeatable), `--durations <file>`
(installed as `<code dir>/durations-seed.json`), `--listen`, `--san`, `--add-key <id>:<role>`, `--dispatch`, `--device`, `--favicon <file>` (the dashboard's icon, installed as `<code dir>/favicon.<ext>` and set as `favicon` after the
`--config` files; without it an existing setting stays), `--help`.
A first install without `--config` (and without an existing `pool.conf`) is refused. A reinstall keeps keys, certificate and state and
rewrites the LaunchDaemon from its options, so pass the same `--dispatch` and `--device` every time.

`install-device-worker.sh plan|apply|remove` takes `--defaults`, `--config` (repeatable), `--user`, `--udid`, `--port`, `--listen`,
`--metrics-file` and `--name`. `plan` changes nothing and prints what `apply` would do.

[`nginx.example.conf`](nginx.example.conf) is a reverse proxy example with placeholders. Admit private ranges only: `/`, `/ui`,
`/v1/ui-state` and `/v1/health` answer without a key.
