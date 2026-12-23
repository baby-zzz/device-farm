"""Tests of df_config.py (the generic loader), pool_config.py (the Android pool's keys and hooks) and the pre-run hook's place in
emulator_pool.py. Run: python3 -m unittest discover -s tests"""
import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
import _paths  # noqa: E402,F401  (puts shared/ and android-pool/service/ on the path)
SERVICE, SHARED = _paths.SERVICE, _paths.SHARED
os.environ.setdefault("DF_MEM_GUARD", "0")
import df_config  # noqa: E402
import pool_config  # noqa: E402

DEFAULTS = {"state_dir": "", "name": "plain", "count": 3, "ratio": 1.5, "flag": True, "off": False, "items": ["a", "b"], "text": ""}


def load(env=None, file=None, defaults=None, tmp=None):
    """df_config.load with an explicit environment and, when `file` (a dict, or raw text) is given, a config file."""
    env = dict(env or {})
    defaults = dict(DEFAULTS if defaults is None else defaults)
    with tempfile.TemporaryDirectory() as d:
        if file is not None:
            path = os.path.join(d, "x.conf")
            with open(path, "w", encoding="utf-8") as f:
                f.write(file if isinstance(file, str) else json.dumps(file))
            env["DF_T_CONFIG"] = path
        return df_config.load(defaults, "DF_T_", "OLD_", "DF_T_CONFIG", env)


class LoaderTests(unittest.TestCase):
    def test_defaults_alone(self):
        self.assertEqual(load(), DEFAULTS)

    def test_precedence_default_then_file_then_env(self):
        self.assertEqual(load(file={"count": 7})["count"], 7)
        self.assertEqual(load(file={"count": 7}, env={"DF_T_COUNT": "9"})["count"], 9)
        self.assertEqual(load(env={"DF_T_COUNT": "9"})["count"], 9)
        self.assertEqual(load(file={"name": "f"})["name"], "f")

    def test_the_legacy_name_is_honoured_and_the_new_one_wins(self):
        self.assertEqual(load(env={"OLD_COUNT": "4"})["count"], 4)
        self.assertEqual(load(env={"OLD_COUNT": "4", "DF_T_COUNT": "5"})["count"], 5)
        self.assertEqual(load(file={"count": 7}, env={"OLD_COUNT": "4"})["count"], 4)

    def test_prefixes_work_with_or_without_the_trailing_underscore(self):
        self.assertEqual(df_config.load(DEFAULTS, "DF_T", "OLD", "X", {"DF_T_COUNT": "2"})["count"], 2)
        self.assertEqual(df_config.load(DEFAULTS, "DF_T", "OLD", "X", {"OLD_COUNT": "6"})["count"], 6)

    def test_unknown_keys_in_the_file_fail_and_are_all_listed(self):
        with self.assertRaises(df_config.ConfigError) as caught:
            load(file={"count": 1, "typo_one": 1, "typo_two": 2})
        self.assertIn("typo_one", str(caught.exception))
        self.assertIn("typo_two", str(caught.exception))
        self.assertNotIn("count,", str(caught.exception))

    def test_a_bad_file_fails(self):
        for text in ("{", "[1, 2]", ""):
            with self.assertRaises(df_config.ConfigError, msg=text):
                load(file=text)

    def test_a_config_path_in_the_environment_must_exist(self):
        with self.assertRaises(df_config.ConfigError):
            df_config.load(DEFAULTS, "DF_T_", "OLD_", "DF_T_CONFIG", {"DF_T_CONFIG": "/nonexistent/pool.conf"})

    def test_pool_conf_in_the_state_dir_is_found_without_a_path(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "pool.conf"), "w") as f:
                json.dump({"name": "from-state-dir"}, f)
            self.assertEqual(df_config.load(DEFAULTS, "DF_T_", "OLD_", "DF_T_CONFIG", {"DF_T_STATE_DIR": d})["name"], "from-state-dir")
            self.assertEqual(df_config.config_path(DEFAULTS, "DF_T_", "OLD_", "DF_T_CONFIG", {"OLD_STATE_DIR": d}), os.path.join(d, "pool.conf"))
            self.assertIsNone(df_config.config_path(DEFAULTS, "DF_T_", "OLD_", "DF_T_CONFIG", {"DF_T_STATE_DIR": os.path.join(d, "none")}))

    def test_integers_and_floats(self):
        self.assertEqual(load(env={"DF_T_COUNT": " 12 "})["count"], 12)
        self.assertIsInstance(load(env={"DF_T_RATIO": "2"})["ratio"], float)
        self.assertEqual(load(file={"ratio": 3})["ratio"], 3.0)
        for bad in ({"count": "many"}, {"count": 1.5}, {"count": True}, {"ratio": "x"}):
            with self.assertRaises(df_config.ConfigError, msg=bad):
                load(file=bad)
        with self.assertRaises(df_config.ConfigError):
            load(env={"DF_T_COUNT": "many"})

    def test_booleans(self):
        for text in ("1", "true", "TRUE", "yes", "on"):
            self.assertIs(load(env={"DF_T_OFF": text})["off"], True, text)
        for text in ("0", "false", "False", "no", "off"):
            self.assertIs(load(env={"DF_T_FLAG": text})["flag"], False, text)
        self.assertIs(load(file={"flag": False})["flag"], False)
        with self.assertRaises(df_config.ConfigError):
            load(env={"DF_T_FLAG": "maybe"})
        self.assertIs(load(env={"DF_T_FLAG": ""})["flag"], True)  # an empty number or boolean is ignored

    def test_lists(self):
        self.assertEqual(load(env={"DF_T_ITEMS": "x, y ,z"})["items"], ["x", "y", "z"])
        self.assertEqual(load(env={"DF_T_ITEMS": '["p", "q"]'})["items"], ["p", "q"])
        self.assertEqual(load(file={"items": ["m"]})["items"], ["m"])
        self.assertEqual(load(env={"DF_T_ITEMS": ""})["items"], [])
        with self.assertRaises(df_config.ConfigError):
            load(env={"DF_T_ITEMS": "[1,"})

    def test_strings(self):
        self.assertEqual(load(file={"name": 12})["name"], "12")
        self.assertEqual(load(env={"DF_T_NAME": ""})["name"], "")
        with self.assertRaises(df_config.ConfigError):
            load(file={"name": {"a": 1}})

    def test_defaults_are_not_changed(self):
        before = json.dumps(DEFAULTS)
        load(env={"DF_T_ITEMS": "z"}, file={"count": 1})
        self.assertEqual(json.dumps(DEFAULTS), before)


class PoolConfigTests(unittest.TestCase):
    def test_the_defaults_are_generic(self):
        """No project's names, hosts or paths in the code: those are in the project's own config file (CONFIG.md)."""
        cfg = pool_config.load({})
        self.assertEqual(cfg["state_dir"], "/var/lib/device-farm/android-pool")
        self.assertEqual(cfg["listen"], "0.0.0.0:8444")
        self.assertEqual(cfg["cert"], "/var/lib/device-farm/android-pool/tls/cert.pem")
        self.assertEqual(cfg["keys"], "/var/lib/device-farm/android-pool/keys.json")
        self.assertEqual(cfg["hooks_dir"], "/var/lib/device-farm/android-pool/hooks.d")
        self.assertEqual((cfg["repo"], cfg["ssh_key"], cfg["app_id"]), ("", "", ""))
        self.assertEqual(cfg["e2e_paths"], ["android"])  # [] = the project directory
        self.assertEqual(cfg["test_sources"], "android/app/src/androidTest/")
        self.assertEqual(cfg["build_tasks"], ["assembleDebug", "assembleDebugAndroidTest"])
        self.assertEqual((cfg["unit_tasks"], cfg["unit_coverage_xml"], cfg["unit_properties"]), (["testDebugUnitTest"], "", []))
        self.assertEqual((cfg["plugins"], cfg["plugin_config"]), ([], {}))
        self.assertTrue(cfg["plugin_dir"].endswith("/plugins"))
        self.assertEqual(cfg["hook_timeout"], 300.0)

    def test_no_default_names_a_project_a_host_or_an_address(self):
        text = json.dumps(pool_config.DEFAULTS, sort_keys=True).lower()
        for word in ("bz_", "bzpool", "10.", "192.168.", "smoke"):  # the repository gate (scripts/check-internal-names.sh) covers the names
            self.assertNotIn(word, text)

    def test_the_legacy_names_still_work_and_the_new_ones_win(self):
        self.assertEqual(pool_config.load({"BZ_AP_HOME": "/h"})["state_dir"], "/h")
        self.assertEqual(pool_config.load({"BZ_AP_APP_ID": "a.b"})["app_id"], "a.b")
        self.assertEqual(pool_config.load({"BZ_AP_APP_ID": "a.b", "DF_ANDROID_APP_ID": "c.d"})["app_id"], "c.d")
        self.assertEqual(pool_config.load({"BZ_AP_METRICS_PREFIX": "x"})["metrics_prefix"], "x")
        self.assertEqual(pool_config.load({"DF_ANDROID_PLUGINS": "smoke other"})["plugins"], ["smoke", "other"])

    def test_the_old_smoke_keys_are_gone_and_an_unknown_key_is_still_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "pool.conf")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"smoke_enabled": True, "app_ud": "typo"}, f)
            with self.assertRaises(pool_config.ConfigError) as error:
                pool_config.load({"DF_ANDROID_CONFIG": path})
            self.assertIn("smoke_enabled", str(error.exception))
            self.assertIn("app_ud", str(error.exception))

    def test_plugins_load_only_from_a_safe_directory_and_a_missing_one_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o755)
            with open(os.path.join(tmp, "good.py"), "w") as f:
                f.write("VALUE = 7\n")
            os.chmod(os.path.join(tmp, "good.py"), 0o644)
            cfg = {"plugins": ["good"], "plugin_dir": tmp}
            self.assertEqual(pool_config.load_plugins(cfg)[0].VALUE, 7)
            with self.assertRaises(pool_config.ConfigError):  # configured but absent: the service does not start
                pool_config.load_plugins({"plugins": ["absent"], "plugin_dir": tmp})
            with self.assertRaises(pool_config.ConfigError):  # not a module name
                pool_config.load_plugins({"plugins": ["../good"], "plugin_dir": tmp})
            os.chmod(os.path.join(tmp, "good.py"), 0o666)  # writable by others
            with self.assertRaises(pool_config.ConfigError):
                pool_config.load_plugins(cfg)
            os.chmod(os.path.join(tmp, "good.py"), 0o644)
            os.chmod(tmp, 0o777)
            with self.assertRaises(pool_config.ConfigError):
                pool_config.load_plugins(cfg)
            os.chmod(tmp, 0o755)
            with self.assertRaises(pool_config.ConfigError):  # owned by someone else than root or the service account
                pool_config.load_plugins(cfg, uid=os.geteuid() + 1)

    def test_the_home_follows_the_legacy_and_the_new_variable(self):
        self.assertEqual(pool_config.load({"BZ_AP_HOME": "/x"})["hooks_dir"], "/x/hooks.d")
        self.assertEqual(pool_config.load({"BZ_AP_HOME": "/x", "DF_ANDROID_STATE_DIR": "/y"})["keys"], "/y/keys.json")
        self.assertEqual(pool_config.load({"DF_ANDROID_HOOKS_DIR": "/h"})["hooks_dir"], "/h")

    def test_every_key_can_be_set_by_its_legacy_name(self):
        samples = {bool: ("0", False), int: ("11", 11), float: ("2.5", 2.5), list: ("u,v", ["u", "v"]), dict: ('{"w": "S"}', {"w": "S"}), str: ("val", "val")}
        for key, default in pool_config.DEFAULTS.items():
            if key == "state_dir":
                continue
            kind = bool if isinstance(default, bool) else type(default)
            text, want = samples[kind]
            cfg = pool_config.load({"BZ_AP_" + key.upper(): text})
            self.assertEqual(cfg[key], want, key)
            cfg = pool_config.load({"DF_ANDROID_" + key.upper(): text, "BZ_AP_" + key.upper(): "ignored-by-precedence" if kind is str else text})
            self.assertEqual(cfg[key], want, key)

    def test_a_typo_in_the_file_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "pool.conf")
            with open(path, "w") as f:
                json.dump({"listn": "x"}, f)
            with self.assertRaises(pool_config.ConfigError):
                pool_config.load({"DF_ANDROID_CONFIG": path})


class HookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.hooks = os.path.join(self.tmp, "hooks.d")
        os.mkdir(self.hooks, 0o755)
        os.chmod(self.hooks, 0o755)
        self.out = os.path.join(self.tmp, "out.txt")
        self.cfg = pool_config.load({"DF_ANDROID_HOOKS_DIR": self.hooks, "DF_ANDROID_HOOK_TIMEOUT": "5"})
        self.lines = []

    def hook(self, body, mode=0o755):
        path = os.path.join(self.hooks, "pre-run")
        with open(path, "w") as f:
            f.write("#!/bin/sh\n" + body + "\n")
        os.chmod(path, mode)
        return path

    def run_it(self, **kw):
        return pool_config.run_hook(self.cfg, "pre-run", {"DF_RUN_ID": "run1", "DF_DEVICE_SERIAL": "emulator-5600"}, log=self.lines.append, **kw)

    def test_no_hook_changes_nothing(self):
        self.assertFalse(self.run_it())
        self.assertEqual(self.lines, [])
        self.cfg["hooks_dir"] = os.path.join(self.tmp, "missing")
        self.assertFalse(self.run_it())

    def test_a_hook_runs_with_the_run_and_the_device_in_its_environment(self):
        os.environ["DF_TEST_MARKER"] = "kept"
        self.addCleanup(os.environ.pop, "DF_TEST_MARKER", None)
        self.hook(f'echo "$DF_RUN_ID $DF_DEVICE_SERIAL $# $DF_TEST_MARKER" > {self.out}')
        self.assertTrue(self.run_it())
        with open(self.out) as f:
            self.assertEqual(f.read().strip(), "run1 emulator-5600 0 kept")  # no arguments, the service's environment kept

    def test_a_hook_that_is_not_executable_is_skipped(self):
        self.hook("exit 1", mode=0o644)
        self.assertFalse(self.run_it())
        self.assertTrue(any("not an executable" in ln for ln in self.lines), self.lines)

    def test_a_hook_writable_by_group_or_others_is_skipped(self):
        for mode in (0o775, 0o757, 0o777):
            self.lines.clear()
            self.hook(f"touch {self.out}", mode=mode)
            self.assertFalse(self.run_it(), oct(mode))
            self.assertTrue(any("writable" in ln for ln in self.lines), self.lines)
            self.assertFalse(os.path.exists(self.out))

    def test_a_hook_in_a_writable_directory_is_skipped(self):
        self.hook(f"touch {self.out}")
        os.chmod(self.hooks, 0o777)
        self.assertFalse(self.run_it())
        self.assertFalse(os.path.exists(self.out))

    def test_a_hook_owned_by_someone_else_is_skipped(self):
        self.hook(f"touch {self.out}")
        mine = os.stat(self.hooks).st_uid
        self.assertFalse(self.run_it(uid=mine + 4242) if mine != 0 else False)
        self.assertTrue(self.run_it(uid=mine))  # the service account's own file is fine

    def test_a_non_zero_exit_raises(self):
        self.hook('echo boom; exit 3')
        with self.assertRaises(RuntimeError) as caught:
            self.run_it()
        self.assertIn("exited 3", str(caught.exception))
        self.assertIn("boom", str(caught.exception))

    def test_a_hook_that_takes_too_long_raises(self):
        self.cfg["hook_timeout"] = 0.5
        self.hook("sleep 30")
        t0 = time.time()
        with self.assertRaises(RuntimeError) as caught:
            self.run_it()
        self.assertIn("did not finish", str(caught.exception))
        self.assertLess(time.time() - t0, 10)


class PreRunInTheRunnerTests(unittest.TestCase):
    """emulator_pool.pre_run_hook and ready_pool: a failing hook leaves the device out of the pool, once per slot."""

    @classmethod
    def setUpClass(cls):
        import emulator_pool
        cls.ep = emulator_pool

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.hooks = os.path.join(self.tmp, "hooks.d")
        os.mkdir(self.hooks, 0o755)
        self.count = os.path.join(self.tmp, "count")
        self.old = dict(self.ep._C)
        self.ep._C["hooks_dir"] = self.hooks
        self.ep._C["hook_timeout"] = 5.0
        self.addCleanup(lambda: (self.ep._C.clear(), self.ep._C.update(self.old)))

    def hook(self, body):
        path = os.path.join(self.hooks, "pre-run")
        with open(path, "w") as f:
            f.write("#!/bin/sh\n" + body + "\n")
        os.chmod(path, 0o755)

    class Slot:
        def __init__(self, index, serial):
            self.index, self.serial, self.name = index, serial, f"pool {index + 1}"
            self.apks, self.results = [], None

        def avd_ready(self):
            return True

        def boot(self):
            return "booted", 0.0

        def install(self, apks):
            pass

    def ready(self, slots):
        old = self.ep.make_slot
        self.ep.make_slot = lambda i: slots[i]
        try:
            with contextlib.redirect_stdout(io.StringIO()) as out:
                up = self.ep.ready_pool(len(slots), ["a.apk"], self.tmp)
        finally:
            self.ep.make_slot = old
        return up, out.getvalue()

    def test_without_a_hook_every_device_comes_up(self):
        up, _ = self.ready([self.Slot(0, "emulator-5600"), self.Slot(1, "emulator-5602")])
        self.assertEqual([s.index for s in up], [0, 1])

    def test_the_hook_runs_once_per_device_with_its_serial(self):
        self.hook(f'echo "$DF_DEVICE_SERIAL $DF_RUN_ID" >> {self.count}')
        os.environ["DF_RUN_ID"] = "r42"
        self.addCleanup(os.environ.pop, "DF_RUN_ID", None)
        up, _ = self.ready([self.Slot(0, "emulator-5600"), self.Slot(1, "emulator-5602")])
        self.assertEqual(len(up), 2)
        with open(self.count) as f:
            self.assertEqual(sorted(f.read().split("\n")[:-1]), ["emulator-5600 r42", "emulator-5602 r42"])
        self.ep.pre_run_hook(up[0])  # a second warm-up in the same session does not run it again
        with open(self.count) as f:
            self.assertEqual(len(f.read().splitlines()), 2)

    def test_a_failing_hook_keeps_that_device_out_like_an_infrastructure_failure(self):
        self.hook('[ "$DF_DEVICE_SERIAL" = emulator-5602 ] && exit 9; exit 0')
        up, log = self.ready([self.Slot(0, "emulator-5600"), self.Slot(1, "emulator-5602")])
        self.assertEqual([s.index for s in up], [0])
        self.assertIn("could not be readied", log)
        self.assertIn("exited 9", log)


class GenericCodeTests(unittest.TestCase):
    """The public repository's gate: the generic files name no project, host or address (a project's are in its config)."""

    def test_no_internal_names_in_the_repository(self):
        import subprocess
        root = os.path.dirname(HERE)
        gate = os.path.join(root, "scripts", "check-internal-names.sh")
        done = subprocess.run(["bash", gate, root], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_no_private_address_in_the_generic_code(self):
        import re
        for folder in (SERVICE, SHARED):
            for name in sorted(os.listdir(folder)):
                if not name.endswith(".py"):
                    continue
                with open(os.path.join(folder, name), encoding="utf-8") as f:
                    for number, line in enumerate(f, 1):
                        found = re.search(r"(?<![0-9.])(10\.\d+\.\d+\.\d+|192\.168\.\d+\.\d+|172\.(1[6-9]|2\d|3[01])\.\d+\.\d+)", line)
                        self.assertIsNone(found, f"{name}:{number}: {found and found.group(0)}")

    def test_the_installers_are_valid_shell(self):
        import subprocess
        root = os.path.dirname(HERE)
        for script in ("install.sh", "install-linux.sh", "avf-watchdog.sh"):
            path = os.path.join(root, "android-pool", "service", script)
            if not os.path.isfile(path):  # the installers live on another branch until they are merged
                continue
            self.assertEqual(subprocess.run(["bash", "-n", path]).returncode, 0, script)


class CompatibilityTests(unittest.TestCase):
    """The legacy names are read in ONE place per module (pool_config.legacy_compat, memory_guard._legacy_env_name); delete these with them."""

    def test_the_memory_guard_reads_the_new_names_then_the_legacy_ones(self):
        import memory_guard
        keys = ("DF_MEM_GUARD_MIN_FREE_PCT", "BZ_MEM_GUARD_MIN_FREE_PCT", "DF_RELEASE_USERS", "BZ_RELEASE_USERS")
        saved = {k: os.environ.pop(k) for k in keys if k in os.environ}
        try:
            self.assertEqual(memory_guard.config_from_env()["min_free_pct"], 15)
            self.assertEqual(memory_guard.load_config_from_env()["release_users"], "")  # no project's accounts in the default
            os.environ["BZ_MEM_GUARD_MIN_FREE_PCT"] = "20"
            os.environ["BZ_RELEASE_USERS"] = "a,b"
            self.assertEqual(memory_guard.config_from_env()["min_free_pct"], 20)
            self.assertEqual(memory_guard.load_config_from_env()["release_users"], "a,b")
            os.environ["DF_MEM_GUARD_MIN_FREE_PCT"] = "25"
            self.assertEqual(memory_guard.config_from_env()["min_free_pct"], 25)
        finally:
            for k in keys:
                os.environ.pop(k, None)
            os.environ.update(saved)

    def test_the_pool_has_one_list_of_legacy_names(self):
        legacy = pool_config.legacy_compat()
        self.assertEqual(legacy["prefix"], pool_config.LEGACY_PREFIX)
        self.assertEqual(pool_config.load({legacy["home"]: "/h"})["state_dir"], "/h")


if __name__ == "__main__":
    unittest.main()
