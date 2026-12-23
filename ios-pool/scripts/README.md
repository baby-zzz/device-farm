# iOS pool scripts

The scripts the iOS pool service (`../service/ios_pool_service.py`) runs, and the clients that call it. They know nothing about one project: names,
paths and the project's own steps come from configuration and hooks. They are installed root-owned next to the service and run as the pool
account; the tested commit never chooses them.

| Script | Runs | Who calls it |
|---|---|---|
| `pool-test.sh` | one host's share: warm Simulator pool, one `xcodebuild build-for-testing`, one `test-without-building` per Simulator | the service (worker mode), `pool-dispatch.sh` (local and ssh legs), a project's own test script |
| `pool-dispatch.sh` | the coordinator's run: plans the tests over several hosts, starts every leg, merges the verdict | the service (coordinator mode), a project's own client scripts (a git hook, say) |
| `pool-schedule.py`, `pool-durations.py`, `log-follow.py` | the host-neutral model and the tail scheduler, the per-class plan, the live log lines | `pool-dispatch.sh`, `pool-test.sh`, the device worker (`log-follow.py`) |
| `pool-service-run.sh`, `pool-remote-run.sh` | clients of the service's HTTP API (queue a run of a commit or tree, wait, unpack the bundles) | a project's own test script, `pool-dispatch.sh` (https legs) |
| `ui-lock.sh`, `compile-cache.sh` | helpers sourced by `pool-test.sh` and by the callers' own scripts | |
| `df-lib.sh` | sourced by all shell scripts: configuration, the legacy-name bridge, the hook runner | |

## Interface for the service

**Call.** `bash <scripts_dir>/pool-dispatch.sh [Class ...]` (coordinator) or `bash <scripts_dir>/pool-test.sh` (worker), with the **current
directory = the project directory** (the directory holding the `.xcodeproj` and the UI test directory; the service already runs them in
`<work tree>/<work_subdir>`). `DF_IOS_PROJECT_DIR` overrides the current directory. The scripts need no file of the work tree besides the project
and need not live in it: `scripts_dir` may be an absolute installed directory. An ssh leg of `pool-dispatch.sh` needs the scripts *inside* the
project directory (they travel with the rsync of it); the service's legs are https or local and have no such need.

**Environment in (all optional unless marked; `DF_IOS_*` beats the legacy name, the legacy name beats the project file, the project file beats the default).**

| Variable | Meaning | Default |
|---|---|---|
| `DF_IOS_PROJECT`, `DF_IOS_SCHEME`, `DF_IOS_UI_TARGET`, `DF_IOS_UNIT_TARGET`, `DF_IOS_APP_ID`, `DF_IOS_PROBE_TEST` | the Xcode project, scheme, test targets, app id and a short reliable `Class/test` for warm-up and probes: **required** (service config `xcode_project`, `xcode_scheme`, `ui_target`, `unit_target`, `app_id`, `probe_test`) | none: exit 2 naming the missing one (`pool-schedule.py` needs `DF_IOS_UNIT_TARGET`, `pool-durations.py learn` `DF_IOS_UI_TARGET`, likewise) |
| `DF_IOS_PROJECT_DIR` | the project directory | the current directory |
| `DF_IOS_PROJECT_ENV` | a file of `NAME=value` lines (`DF_IOS_*` names, `${HOME}` the only expansion) that fills what is unset; set empty to read none (**the service sets it empty**: the installed copy reads no file) | `../private/project.env` beside the scripts (work-tree mode: hooks, a project's own test script), if it exists |
| `DF_HOOKS_DIR` | the hooks directory (below; the service passes its installed `hooks_dir`) | `../private/hooks.d` beside the scripts, if it exists, else none |
| `DF_HOOK_TIMEOUT` | seconds a hook may take | 300 |
| `DF_IOS_SIM_PREFIX` | Simulators are named `<prefix> <n>` (the service's "shut down extra Simulators" must use the same prefix) | `DF Pool` |
| `DF_IOS_DURATIONS_SEED` | JSON of per-class seconds that seeds the plan | `../private/ui-class-durations.json` if it exists, else test counts |
| `DF_IOS_UPLOAD_PATHS`, `DF_IOS_UPLOAD_EXCLUDE` | `pool-service-run.sh` / `pool-remote-run.sh`: the repository paths of the tree a commit that is not on the default branch uploads (the first is the project directory), and the paths to leave out (space-separated lists) (the service's `key_paths`, `key_exclude`) | none: required by those two scripts |
| `DF_IOS_POOL_KEY_FILE`, `DF_IOS_POOL_CACERT`, `DF_IOS_POOL_POLL`, `DF_IOS_POOL_WAIT`, `DF_IOS_POOL_TIMEOUT`, `DF_IOS_FOLLOW_POLL`, `DF_IOS_UI_LOCK_DIR` | clients' key file and pinned certificate, poll and wait seconds, the dispatch timeout, the log follower's poll, the UI lock | `~/.config/device-farm/ios-pool.key`, -, 10 s / 5 s, 2400 s, 1500 s, 2 s, `/Users/Shared/device-farm-locks/ios-ui.lock` |
| `IOS_POOL_*`, `IOS_COVERAGE`, `DERIVED_DATA`, `RESULTS_DIR` | unchanged: sizes, plan file, tail directory, runtime, device type, skip list, coverage, output directories (relative ones: to the project directory) | as in the script headers |

The legacy names `BZ_POOL_KEY_FILE`, `BZ_POOL_CACERT`, `BZ_POOL_POLL`, `BZ_POOL_WAIT`, `BZ_POOL_TIMEOUT`, `BZ_FOLLOW_POLL` and `IOS_UI_LOCK_DIR` (the names of
the first private deployment) work through one function, `df_compat_env` in `df-lib.sh`, and the python scripts' lines marked `COMPAT(legacy)`.
Nothing else reads them; delete those lines when no caller sets them.

**Files the scripts read or write** (as before): in `RESULTS_DIR` `pool-run-<stamp>-<n>[...].{log,status,nostart}`, `TestResults-<stamp>-pool<n>....xcresult`,
`pool-build-<stamp>.log`, `ui-class-durations.json` (learned); beside `DERIVED_DATA` `pool-warm-<udid>` markers and the hooks' `DF_STATE_DIR`;
in the tail directory `idle-<i>`, `health-<i>`, `batch-<i>-<k>.txt`, `offline-<i>-<n>`, `done`, `ended`; the model file `IOS_POOL_MODEL`.

**Exit codes.** `pool-test.sh`: 0 every run passed, 1 a test failed / build failed / low memory / a build hook failed, 2 a required setting is
missing. `pool-dispatch.sh`: 0 passed, 1 a test failed, 2 usage or no plan, 75 not fully tested (timeout, a leg that ran nothing, no host answers).
`pool-service-run.sh`: the run's code, 76 when the run never started. `pool-remote-run.sh`: the run's code, 75 unreachable/refused/timed out.

## Hooks

Executables in the hooks directory, run by the scripts as the pool account (never a string from a caller or a run request). A hook is skipped with a
log line when it is not an executable regular file, or it or its directory is group- or world-writable. Slots:

| Slot | Run by | When | Contract |
|---|---|---|---|
| `build` | `pool-test.sh` | once, before `build-for-testing` | argv 1 the project name; stdout lines `ARG <xcodebuild argument>` are added to the build, `ENV NAME=value` exported into its environment, other lines ignored; non-zero exit fails the run (1) |
| `pre-run` | `pool-test.sh` | once per Simulator, in parallel, after the build and warm-up | argv 1 and `DF_UDID` the Simulator; non-zero exit or timeout takes that Simulator out of the pool for the run |
| `post-run` | `pool-test.sh` | once at the end | `DF_EXIT_CODE` the run's result; its failure is logged, never changes the verdict |
| `content-key` | **the service** (not these scripts) | when it computes a run's content key | proposed: argv none, cwd the checked-out work tree root; stdout lines are hashed into the key after the path hashes; empty output = nothing added; non-zero = the key cannot be computed (the run is refused) |

Variables every hook gets: `DF_XCTESTRUN`, `DF_RESULTS_DIR`, `DF_STAMP`, `DF_STATE_DIR` (persists between runs, beside DerivedData), `DF_SCRATCH_DIR`
(throwaway), `DF_IOS_PROJECT`, `DF_IOS_SCHEME`, `DF_IOS_UI_TARGET`, `DF_IOS_UNIT_TARGET`, `DF_IOS_APP_ID`. `hooks.d/` next to this directory documents the
slots; a project's own hooks live in its own configuration repository and the installer puts them root-owned into the service's hooks directory.

## Tests

`bash <name>.test.sh` for `pool-test`, `pool-dispatch`, `pool-schedule`, `pool-durations`, `log-follow`, `ui-lock`, `compile-cache` and `df-lib` (fake `xcrun`/
`xcodebuild`, never a real Simulator; `df-lib.test.sh` includes the name gate: no project name outside lines marked `COMPAT(legacy)`). `tests/test_ios_scripts.sh` runs all of them
(CI runs it with the other shell tests).
