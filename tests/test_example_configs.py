import json
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
POOL = ROOT / "android-pool"
IOS = ROOT / "ios-pool"


def documented_keys(markdown):
    """The setting names in the key tables of CONFIG.md: rows of the form | `key` | type | default | meaning |, below '## Keys' and above
    the next '## ' heading (the installer variables further down are not settings)."""
    text = markdown.split("\n## Keys\n", 1)[1]
    text = re.split(r"\n## ", text, maxsplit=1)[0]
    return re.findall(r"^\| `([a-z][a-z0-9_]*)` \|", text, re.M)


class ExampleConfigTest(unittest.TestCase):
    def setUp(self):
        self.keys = documented_keys((POOL / "CONFIG.md").read_text(encoding="utf-8"))
        self.example = json.loads((POOL / "pool.example.json").read_text(encoding="utf-8"))

    def test_the_key_table_is_parsed(self):
        self.assertGreater(len(self.keys), 60)
        self.assertEqual(len(self.keys), len(set(self.keys)), "a key is documented twice")
        for key in ("repo", "listen", "dispatch_hosts", "e2e_paths", "plugins", "oidc_issuer"):
            self.assertIn(key, self.keys)

    def test_the_example_is_a_json_object(self):
        self.assertIsInstance(self.example, dict)
        self.assertTrue(self.example)

    def test_every_example_key_is_documented(self):
        unknown = sorted(set(self.example) - set(self.keys))
        self.assertEqual(unknown, [], "keys of pool.example.json that CONFIG.md does not document")

    def test_the_example_covers_what_every_project_sets(self):
        for key in ("repo", "ssh_key", "e2e_paths", "build_tasks", "apk", "test_apk", "app_id", "listen", "host_label", "oidc_issuer"):
            self.assertIn(key, self.example)

    def test_the_example_values_are_placeholders(self):
        text = json.dumps(self.example)
        self.assertIn("example.com", text)
        self.assertIn("com.example.app", text)
        for address in re.findall(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b", text):
            self.assertRegex(address, r"^(0\.0\.0\.0$|192\.0\.2\.|198\.51\.100\.|203\.0\.113\.)", "only 0.0.0.0 and RFC 5737 documentation addresses")

    def test_types_match_the_documented_ones(self):
        text = (POOL / "CONFIG.md").read_text(encoding="utf-8")
        types = dict(re.findall(r"^\| `([a-z][a-z0-9_]*)` \| (\w+) \|", text.split("\n## Keys\n", 1)[1], re.M))
        expected = {"string": str, "int": int, "float": (int, float), "bool": bool, "list": list, "object": dict}
        for key, value in self.example.items():
            self.assertIsInstance(value, expected[types[key]], key)


class IosExampleConfigTest(unittest.TestCase):
    """ios-pool/pool.example.json and device.example.json against the key tables of ios-pool/CONFIG.md (the service is not imported)."""

    REQUIRED = ("xcode_project", "xcode_scheme", "ui_target", "unit_target", "app_id", "probe_test", "ui_tests_glob", "repo")

    def setUp(self):
        self.text = (IOS / "CONFIG.md").read_text(encoding="utf-8")
        self.keys = documented_keys(self.text)
        self.pool = json.loads((IOS / "pool.example.json").read_text(encoding="utf-8"))
        self.device = json.loads((IOS / "device.example.json").read_text(encoding="utf-8"))

    def required_in_config(self):
        table = self.text.split("\n## Keys\n", 1)[1]
        table = re.split(r"\n## ", table, maxsplit=1)[0]
        return re.findall(r"^\| `([a-z][a-z0-9_]*)` \|[^\n]*\*\*[Rr]equired\*\*", table, re.M)

    def test_the_key_table_is_parsed(self):
        self.assertGreater(len(self.keys), 60)
        self.assertEqual(len(self.keys), len(set(self.keys)), "a key is documented twice")
        for key in ("repo", "listen", "dispatch_hosts", "device_urls", "xcode_project", "oidc_issuer"):
            self.assertIn(key, self.keys)

    def test_both_examples_are_json_objects(self):
        for example in (self.pool, self.device):
            self.assertIsInstance(example, dict)
            self.assertTrue(example)

    def test_every_example_key_is_documented(self):
        for name, example in (("pool.example.json", self.pool), ("device.example.json", self.device)):
            unknown = sorted(set(example) - set(self.keys))
            self.assertEqual(unknown, [], f"keys of {name} that CONFIG.md does not document")

    def test_the_documented_required_keys_are_the_ones_the_service_refuses_without(self):
        self.assertEqual(sorted(self.required_in_config()), sorted(self.REQUIRED))

    def test_every_required_key_is_in_the_pool_example(self):
        for key in self.required_in_config():
            self.assertIn(key, self.pool, f"required key {key} is missing from pool.example.json")

    def test_the_examples_do_not_overlap(self):
        self.assertEqual(sorted(set(self.pool) & set(self.device)), [])

    def test_the_example_values_are_placeholders(self):
        text = json.dumps(self.pool) + json.dumps(self.device)
        self.assertIn("example.com", text)
        self.assertIn("com.example.app", text)
        self.assertIn("ExampleApp.xcodeproj", text)
        for address in re.findall(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b", text):
            self.assertRegex(address, r"^(0\.0\.0\.0$|127\.0\.0\.1$|192\.0\.2\.|198\.51\.100\.|203\.0\.113\.)", "only documentation addresses")

    def test_types_match_the_documented_ones(self):
        section = self.text.split("\n## Keys\n", 1)[1]
        types = dict(re.findall(r"^\| `([a-z][a-z0-9_]*)` \| (\w+) \|", section, re.M))
        expected = {"string": str, "int": int, "float": (int, float), "bool": bool, "list": list, "object": dict}
        for example in (self.pool, self.device):
            for key, value in example.items():
                self.assertIsInstance(value, expected[types[key]], key)


if __name__ == "__main__":
    unittest.main()
