# Configuration of the Android pool

Every setting of the Android pool, with its default. The code has generic defaults: no project name, host, address or path. What
belongs to your project is configuration, and you keep it in your own repository. [`pool.example.json`](pool.example.json) is a complete
example with placeholders.

## How a setting is read

From lowest to highest precedence: the defaults, then the JSON file, then the environment.

- **The file** is one JSON object. Its path is in `DF_ANDROID_CONFIG`. Without that, the service reads `<state_dir>/pool.conf` when it
  exists. A key the code does not know is an error, and the error lists every unknown key, so a typo never passes silently.
  `install-macos.sh --config <file>` can be repeated (later files win, key by key). It merges the files and installs the result as
  `<state_dir>/pool.conf`, owned by root, mode 0644. The code and its configuration deploy together.
- **The environment**: the key `foo_bar` is `DF_ANDROID_FOO_BAR`. Names with the older prefix `BZ_AP_` still work as aliases. When both are set,
  the `DF_ANDROID_` name wins.
- **Types** are the default's type: whole number, number, boolean (`1/0`, `true/false`, `yes/no`, `on/off`), list (a JSON array, or a
  string split on commas and white space), object (a JSON object), string. An empty environment value for a number or boolean is ignored.
- `state_dir` can only come from the environment, because it says where the file is. Paths left empty are filled in below `state_dir`.
- The service, the runner and the worker client read the same file, so a key means the same everywhere.
- **JSON has no comments.** `pool.example.json` is plain JSON. This file explains each key. Copy the example and delete the keys you do
  not change: the defaults apply to every key you leave out.

## Keys

### The service

| Key | Type | Default | Meaning |
|---|---|---|---|
| `state_dir` | string | `/var/lib/device-farm/android-pool` | the service's home; `pool.conf` is looked up here. Only the environment can set it. |
| `state` | string | `""` | the runner's state (AVDs, durations, memory guard); `""` = `<state_dir>/pool` for the service, ~/.device-farm-android-pool for a bare runner. |
| `listen` | string | `0.0.0.0:8444` | address:port the HTTPS service listens on |
| `tls` | bool | `true` | false serves plain HTTP (loopback only) |
| `cert` | string | `""` | `""` = `<state_dir>/tls/cert.pem`. |
| `tls_key` | string | `""` | `""` = `<state_dir>/tls/key.pem`. |
| `keys` | string | `""` | `""` = `<state_dir>/keys.json`. |
| `repo` | string | `""` | the git URL commits are fetched from (required for runs of commits; uploads need none). |
| `branch` | string | `main` | the branch commits must be ancestors of |
| `ssh_key` | string | `""` | the read-only deploy key; `""` = the service account's default ssh identity. |
| `run_timeout` | int | `1800` | seconds a whole run may take |
| `keep_runs` | int | `10` | finished runs kept on disk |
| `fetch_timeout` | int | `120` | seconds a git fetch may take |
| `max_queue` | int | `8` | runs that may wait; more get 429 |
| `memo_keep` | int | `20` | memoized results kept per content key |
| `pool_size` | int | `3` | emulators (or ReDroid containers) of this host |
| `usb_devices` | list | `[]` | adb serials of phones on this host's USB, extra slots after the emulators |
| `power_links` | object | `{}` | {worker label: adb serial of a phone on this coordinator}: the worker gets no new tests while that phone rests (README "Power link"). |
| `idle_stop` | int | `900` | seconds without a run before the emulators are stopped |
| `runner` | string | `<python> <code dir>/emulator_pool.py` | the command that runs the pool (emulator_pool.py); a test replaces it with a fake |
| `dispatch_hosts` | string | `""` | makes this service the coordinator: "label=https://host:8444 ..." (the worker services) |
| `worker_key_file` | string | `""` | `""` = `<state_dir>/worker-key`. |
| `worker_cacert` | string | `""` | `""` = `<state_dir>/worker-cert.pem`. |
| `host_label` | string | `""` | `""` = this host's short name. |
| `metrics_file` | string | `""` | node_exporter textfile for the phones' metrics; `""` = none |
| `metrics_prefix` | string | `df_android_pool` | the textfile metrics' name prefix. |
| `dashboard_title` | string | `Android Device Pool` | title of the dashboard page and the issuer name of the local sign-in |
| `favicon` | string | `""` | path to the dashboard's icon, none by default (this repository ships none). A regular file of at most 1 MB that the service can read and that is not writable by group or others, ending in `.ico`, `.png`, `.svg`, `.jpg`, `.jpeg` or `.gif`; anything else stops the service at start-up with a message naming `favicon`. It is read once at start-up (a changed file needs a restart), served as `GET /favicon.ico` without a key (like `/ui`), and linked from every page of the dashboard and of the sign-in. `install-*.sh --favicon <file>` installs it root-owned and sets this key |

### Dashboard sign-in

Off while `oidc_issuer` is empty (no buttons, no sign-in link; README "Dashboard sign-in").

| Key | Type | Default | Meaning |
|---|---|---|---|
| `oidc_issuer` | string | `""` | the provider's issuer URL, e.g. https://id.example.com/realms/farm. |
| `oidc_client_id` | string | `device-farm-dashboard` | a public client (PKCE, no secret). |
| `oidc_admin_claim` | string | `groups` | the userinfo claim that says who is an administrator .... |
| `oidc_admin_value` | string | `""` | ... and the value it must contain (`""` = nobody). |
| `public_url` | string | `""` | this service's external base URL (the redirect URI is built from it, never from the Host header). |
| `local_admin` | bool | `false` | the break-glass local sign-in (username, password, TOTP; README "Dashboard sign-in"). |
| `allowed_origins` | list | `[]` | extra exact origins accepted for the sign-in form and for the cookie-authenticated pause calls (the direct https address). |
| `trusted_proxies` | list | `[]` | peers whose X-Real-IP / X-Forwarded-For is believed for the sign-in rate limit (the reverse proxy). |
| `phone_every` | float | `30.0` | seconds between reads of this host's phones |
| `worker_poll` | float | `1.0` | seconds between the coordinator's polls of a worker session |

### What is tested and how it is built (the project)

| Key | Type | Default | Meaning |
|---|---|---|---|
| `project_dir` | string | `android` | the Gradle project's directory in the repository. |
| `e2e_paths` | list | `[]` | what the tests read: the content key's inputs and all an upload may hold (repository-relative); [] = project_dir. |
| `key_scheme` | string | `device-farm-android-v1` | first line of the content key: a new string re-tests everything. |
| `test_sources` | string | `""` | where the e2e tests are discovered (repository-relative); `""` = `<project_dir>/app/src/androidTest/`. |
| `build_tasks` | list | `["assembleDebug", "assembleDebugAndroidTest"]` | Gradle tasks that build the app and its test APK |
| `apk` | string | `app/build/outputs/apk/debug/app-debug.apk` | relative to project_dir. |
| `test_apk` | string | `app/build/outputs/apk/androidTest/debug/app-debug-androidTest.apk` | path of the androidTest APK, relative to project_dir |
| `app_id` | string | `""` | the application id the test APK must instrument (required to run e2e tests). |
| `unit_class` | string | `AndroidUnitTests` | name of the unit mode's one pseudo test class |
| `unit_tasks` | list | `["testDebugUnitTest"]` | Gradle tasks of the unit mode (add a coverage task when unit_coverage_xml is set) |
| `unit_results` | string | `build/test-results/testDebugUnitTest` | where each module writes its JUnit XML, relative to the module |
| `unit_coverage_xml` | string | `""` | relative to project_dir; `""` = no coverage report is collected. |
| `unit_properties` | list | `[]` | extra Gradle arguments of the unit build; {unit_forks}, {unit_heap} and {state} are filled in. |

### The emulators / ReDroid

| Key | Type | Default | Meaning |
|---|---|---|---|
| `resource_prefix` | string | `dfpool` | AVD names (`<prefix>`-`<i>`) and the ready snapshot (`<prefix>`-ready). |
| `driver` | string | `emulator` | `emulator` (Android emulator, Apple silicon) or `redroid` (containers, Linux ARM64) |
| `redroid_port_base` | int | `5565` | first adb port of the ReDroid containers |
| `redroid_prefix` | string | `dfpool-redroid` | container names (`<prefix>`-`<i>`) |
| `redroid_image` | string | `redroid/redroid:13.0.0-latest` | ReDroid image |
| `port_base` | int | `5600` | first emulator console port (adb port = +1) |
| `image` | string | `system-images;android-35;google_apis;arm64-v8a` | emulator system image |
| `device` | string | `pixel_7` | AVD hardware profile |
| `ram_mb` | string | `2048` | AVD RAM (MB) |
| `cores` | string | `2` | AVD CPU cores |
| `gpu` | string | `swiftshader_indirect` | emulator -gpu mode |
| `camera` | string | `virtualscene` | back camera: virtualscene or emulated |
| `nice` | int | `5` | nice value of emulators and Gradle |
| `attempts` | int | `2` | tries per test; a failure followed by a pass is reported flaky |
| `min_timeout` | float | `120.0` | lower bound (s) of a test's time limit (3x its measured duration) |
| `max_timeout` | float | `600.0` | upper bound (s) of that limit |
| `probe_every` | float | `20.0` | seconds between health probes of an emulator that dropped out |
| `boot_timeout` | float | `240.0` | seconds an emulator may take to boot |
| `gradle_workers` | string | `6` | --max-workers of the build |
| `gradle_xmx` | string | `3g` | Gradle JVM heap |
| `unit_forks` | string | `2` | JVM forks of the unit tests |
| `unit_heap` | string | `1g` | heap of each unit-test JVM |
| `max_infra` | int | `3` | infrastructure failures a test may have before it is reported failed |
| `overload_rest` | float | `30.0` | seconds an emulator rests after a startup ANR |
| `guard_file` | string | `""` | memory guard state file; `""` = `<state>/memory-guard.json` |
| `gate_every` | float | `2.0` | seconds between reads of the memory guard |
| `session_idle` | float | `120.0` | seconds a worker session waits for its coordinator before it ends |
| `session_apk_wait` | float | `1500.0` | seconds a worker session waits for the APKs |
| `phone_battery_low` | float | `50.0` | a phone below this % takes no tests |
| `phone_battery_resume` | float | `80.0` | ... until it is back at this % |
| `phone_hot_c` | float | `42.0` | a phone at this temperature (C) takes no tests |
| `phone_cool_c` | float | `37.0` | ... until it is at or below this |
| `phone_check_every` | float | `30.0` | seconds between checks of a resting phone |
| `phone_charge_below` | float | `90.0` | charge a phone below this % between tests |
| `phone_hold_min` | float | `70.0` | a phone at or above this % may hold its charge |
| `phone_fault_grace` | float | `60.0` | seconds before a charging fault gets a USB re-attach |
| `phone_reattach_tries` | int | `2` | USB re-attach attempts |
| `phone_reattach_every` | float | `300.0` | seconds between them |

### Plugins

See "Plugins" below.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `plugins` | list | `[]` | module names (files `<name>.py` in plugin_dir); [] = none. |
| `plugin_dir` | string | `""` | `""` = `<code dir>/plugins`. |
| `plugin_config` | object | `{}` | {plugin name: {its own settings}}: a plugin validates its section itself. |

### Hooks

| Key | Type | Default | Meaning |
|---|---|---|---|
| `hooks_dir` | string | `""` | `""` = `<state_dir>/hooks.d`. |
| `hook_timeout` | float | `300.0` | seconds a hook may run |

## Plugins

Behaviour of your project that is not a value belongs in a **plugin**: a Python module `<name>.py` in `plugin_dir` (default `<code dir>/plugins`),
named in `plugins`. Plugin code runs inside the service. The directory and each file must be owned by root (or the service account) and
writable by nobody else. A listed plugin that is missing or unsafe stops the service: it does not start without what you configured. The
installers copy a `--plugins-dir` there, owned by root. A plugin's settings are the object `plugin_config.<name>`. The plugin validates its own
section (an unknown key is an error). It also reads `DF_ANDROID_<NAME>_<KEY>` from the environment.

A module may define two functions:

- `register(api)` runs in the service. With `api.route("/v1/<path>", roles, handler(request_handler, key_entry))` it adds a POST route that
  only keys of the named roles may call. The key is checked first. `/v1/runs` and `/v1/uploads` cannot be replaced.
  `api.executor(name, fn(run_id, request, run_dir))` runs requests that a route queued as `{"plugin": name, ...}` on the worker thread.
  `api.visible(fn(run_id, key_entry, status))` returns True, False or None (no opinion) about whether a key may read a run.
  `api.limit_reads(role, detail)` lets keys of a role read nothing but `/v1/runs/<id>[/log|/results]`. The service's own helpers
  (`write_status`, `enqueue`, `run_process`, `base_env`, `run_dir`, `home`, `runner`, `queue_full`, `pool_up`, `take_cancelled`,
  `sha256_file`, `Refused`) are attributes of `api`.
- `register_runner(ep)` runs in the process of `emulator_pool.py`. With `ep.add_command(name, add_arguments(parser), handler(args) -> exit code)`
  it adds a sub-command (`emulator_pool.py <name> ...`) that a route's executor can run through `api.runner`.

Without configured plugins the service has no extra route, role or command. A typical plugin is a release smoke role: a key of its own that can
start one kind of run and read nothing else.

## Hooks

`<hooks_dir>/pre-run` runs once per device when the device is warmed up. It is an executable owned by root or the service account, writable by
nobody else. It starts as the file alone, with `DF_RUN_ID` and `DF_DEVICE_SERIAL` in its environment.

## Installing

`install-macos.sh` (a Mac with Apple silicon, as coordinator or worker) and `install-linux.sh` (a Linux ARM64 worker with ReDroid) install
the code, the configuration and the plugins together. Everything a project names for its hosts is in a file of shell assignments, which you
pass with `--defaults <file>`. Relative paths in that file are relative to the file.

| Variable | Default | Meaning |
|---|---|---|
| `ACCOUNT` | `_dfpool` | the unprivileged role account that runs the service. Create it first: no login, no administrator rights. |
| `ACCOUNT_HOME` | `/var/lib/device-farm` | its home directory |
| `STATE` | `/var/lib/device-farm/android-pool` | the service's state directory (`state_dir`) |
| `CODE` | `/opt/device-farm-android-pool` | the code, a JDK and the SDK, owned by root |
| `LABEL` / `SERVICE` | `org.device-farm.android-pool-service` / `device-farm-android-pool` | the LaunchDaemon label (macOS) / the systemd unit (Linux) |
| `SDK_PACKAGES_FILE` | none (`platform-tools` only) | macOS: a file that sets `PACKAGES=(...)`, the SDK packages your Gradle build needs |
| `DEPLOY_KEY` | `$ACCOUNT_HOME/.ssh/id_ed25519` | macOS: the read-only git deploy key. It is created, and its public key printed, when missing. |
| `DEFAULT_KEYS` | none | macOS: the keys a first install creates, as `"<id>:<role> ..."` |
| `SAN_NAMES` | none | macOS: extra DNS names of the self-signed certificate (the name your reverse proxy verifies) |
| `DESCRIPTION`, `COORDINATOR_HASH` | generic, none | Linux: the unit's description, and the default of `--coordinator-hash` (required on a first install) |

Options of `install-macos.sh`: `--defaults`, `--config` (repeatable), `--plugins-dir`, `--sdk-packages-file`, `--listen`, `--size`,
`--gpu`, `--san`, `--add-key <id>:<role>`, `--dispatch`, `--usb-devices`, `--metrics-file`, `--favicon <file>` (the dashboard's icon, installed as
`<code dir>/favicon.<ext>` and set as `favicon` after the `--config` files; without it an existing setting stays).

Options of `install-linux.sh`: `--defaults`, `--config` (repeatable), `--plugins-dir`, `--listen`, `--size`, `--label`, `--image`,
`--idle-stop`, `--san`, `--coordinator-hash`, `--favicon <file>` (as above).

A reinstall keeps keys, certificate, state, `--dispatch`, `--usb-devices` and `--metrics-file`. [`nginx.example.conf`](nginx.example.conf)
is a reverse proxy example with placeholders.
