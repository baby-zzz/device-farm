import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent


class LayoutTest(unittest.TestCase):
    def test_every_folder_has_a_readme(self):
        for folder in ("shared", "android-pool", "ios-pool", "tests", "pixel-avf"):
            self.assertTrue((ROOT / folder / "README.md").is_file(), folder)

    def test_documents_exist(self):
        for name in ("SECURITY.md", "CONTRIBUTING.md", "LICENSE"):
            self.assertTrue((ROOT / name).is_file(), name)

    def test_android_pool_ships_its_example_and_installers(self):
        # tests/test_example_configs.py checks the example against CONFIG.md; tests/test_installers.sh checks the installers.
        for name in ("pool.example.json", "CONFIG.md", "install-macos.sh", "install-linux.sh", "nginx.example.conf"):
            self.assertTrue((ROOT / "android-pool" / name).is_file(), name)

    def test_ios_pool_ships_its_example_and_installers(self):
        for name in ("pool.example.json", "device.example.json", "CONFIG.md", "install-macos.sh", "install-device-worker.sh", "nginx.example.conf"):
            self.assertTrue((ROOT / "ios-pool" / name).is_file(), name)


if __name__ == "__main__":
    unittest.main()
