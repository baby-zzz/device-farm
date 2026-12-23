# tests

The generic Python and shell tests of the shared and pool code. They run against fake tools (a fake `adb`, a fake `xcodebuild`),
so they need no device.

Run them from the repository root:

```sh
python3 -m unittest discover -s tests
for t in tests/test_*.sh; do bash "$t"; done
scripts/check-internal-names.sh
```

`test_check_internal_names.sh` tests the name gate (see [CONTRIBUTING.md](../CONTRIBUTING.md)).
`test_example_configs.py` checks the example configs of both pools against the key tables of their `CONFIG.md`. `test_installers.sh` checks
the installers and the watchdog (syntax, `--help`, refusals); it never installs anything. `test_android_pool.py`, `test_ios_pool.py`, `test_df_*.py`
and `test_ios_generic.py` test the services and the shared modules. `test_android_client.sh` and `test_ios_client.sh` test the clients with a fake
`curl`. `test_ios_scripts.sh` runs the iOS pool scripts' own tests with fake `xcodebuild` and `xcrun`.
