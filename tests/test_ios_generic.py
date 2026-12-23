"""The gate of the generic iOS pool code: the files name no project, host, address or account (a project's are in its config files, ios-pool/CONFIG.md),
the built-in defaults are generic, and the legacy names are read in the one marked place."""
import importlib.util
import json
import os
import re
import subprocess
import unittest

import _paths

POOL = _paths.IOS_POOL
os.environ.pop("DF_IOS_CONFIG", None)
os.environ["DF_MEM_GUARD"] = "0"
os.environ["DF_LOAD_GUARD"] = "0"
spec = importlib.util.spec_from_file_location("svc_generic", os.path.join(_paths.IOS_SERVICE, "ios_pool_service.py"))
svc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(svc)

# Pieces, so that this file does not match its own pattern. Names of the first private deployment: the repository's own gate
# (scripts/check-internal-names.sh) covers hosts and addresses.
FIRST_DEPLOYMENT = re.compile("|".join(["ba" + "by-?z" + "zz", "bz" + "ci", "bz" + r"device", "Bz" + " Pool", "BZ" + " Pool", r"\bBZ_", "bz-pool", "bz_pool", r"\bbz-", "/opt/bz-", "store" + "kit"]), re.I)
GENERIC_SUFFIXES = (".py", ".sh", ".template", ".example", ".md")


def generic_files():
    for folder in ("service", "scripts", "device-worker", "hooks.d"):
        for root, _, names in os.walk(os.path.join(POOL, folder)):
            for name in names:
                if name.endswith(GENERIC_SUFFIXES) and "__pycache__" not in root:
                    yield os.path.join(root, name)


class GenericCodeTests(unittest.TestCase):
    def test_no_first_deployment_name_in_the_generic_files(self):
        """Only lines marked COMPAT(legacy), or inside legacy_compat() of the service, may name the legacy variables."""
        checked = 0
        for path in generic_files():
            if path.endswith(".test.sh"):
                continue  # the tests of the legacy names name them
            in_legacy_function = False
            with open(path, encoding="utf-8") as f:
                for number, line in enumerate(f, 1):
                    if path.endswith("ios_pool_service.py"):
                        if line.startswith("def legacy_compat"):
                            in_legacy_function = True
                        elif in_legacy_function and line.startswith(("LEGACY_PREFIX", "WORKER_DIR")):
                            in_legacy_function = False
                        if in_legacy_function or "legacy_compat" in line or line.startswith("# --- COMPATIBILITY"):
                            continue
                    if "COMPAT(legacy)" in line or (path.endswith(".md") and "legacy" in line.lower()):
                        continue
                    found = FIRST_DEPLOYMENT.search(line)
                    self.assertIsNone(found, f"{os.path.relpath(path, POOL)}:{number}: {found and found.group(0)}")
            checked += 1
        self.assertGreater(checked, 10)

    def test_no_default_names_a_project_a_host_or_an_address(self):
        text = json.dumps(svc.DEFAULTS, sort_keys=True)
        self.assertIsNone(FIRST_DEPLOYMENT.search(text))
        for word in ("10.", "192.168.", "example.com"):
            self.assertNotIn(word, text, word)

    def test_every_shell_script_parses(self):
        for path in generic_files():
            if path.endswith(".sh") or path.endswith("pre-run.example"):
                self.assertEqual(subprocess.run(["bash", "-n", path]).returncode, 0, path)

    def test_the_plist_template_has_only_placeholders(self):
        with open(os.path.join(POOL, "device-worker", "device-worker.plist.template"), encoding="utf-8") as f:
            text = f.read()
        placeholders = set(re.findall(r"@([A-Z]+)@", text))
        self.assertEqual(placeholders, {"LABEL", "PYTHON", "CODE", "HOME", "STATE", "LISTEN", "PORT", "UDID", "METRICS"})
        self.assertIn("ios_pool_service.py", text)
        self.assertNotIn("/Users/", text)

    def test_the_legacy_aliases(self):
        prefix, names, home_var, worker_dir = svc.legacy_compat()
        self.assertEqual((prefix, home_var, worker_dir), ("BZ_POOL_", "BZ_POOL_HOME", "bz-device-worker"))
        self.assertEqual(names["timeout"], "BZ_POOL_RUN_TIMEOUT")
        for key in names:
            self.assertIn(key, svc.DEFAULTS, key)

    def test_the_entry_file_and_the_log_prefix(self):
        self.assertTrue(os.path.isfile(os.path.join(_paths.IOS_SERVICE, "ios_pool_service.py")))
        self.assertEqual(svc.WORKER_DIR, "device-farm-ios-worker")
        with open(os.path.join(_paths.IOS_SERVICE, "ios_pool_service.py"), encoding="utf-8") as f:
            self.assertIn('server_version = "df-ios-pool"', f.read())


if __name__ == "__main__":
    unittest.main()
