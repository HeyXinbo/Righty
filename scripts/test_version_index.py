"""Checks for the stable version publisher. No GitHub access required."""
import copy
import unittest

from version_index import updated


class VersionIndexTest(unittest.TestCase):
    def setUp(self):
        self.index = {"schema": 1, "plugin": {"version": "0.2.9"},
                      "mac": {"version": "0.3.0"}, "mobile": {"version": "0.2.9"}}
        names = ["righty-macos-aarch64", "manifest.txt", "manifest.sig",
                 "Righty-0.2.10-macos-aarch64.dmg", "Righty-0.2.10-android.apk"]
        self.release = {"tagName": "v0.2.10", "isDraft": False, "isPrerelease": False,
                        "assets": [{"name": name, "state": "uploaded", "size": 2000,
                                    "digest": "sha256:" + "a" * 64} for name in names]}

    def test_advances_each_component_without_downgrading(self):
        result = updated(self.index, self.release)
        self.assertEqual(result["mobile"], {"version": "0.2.10", "size": 2000, "sha256": "a" * 64})
        self.assertEqual(result["plugin"]["version"], "0.2.10")
        self.assertEqual(result["mac"]["version"], "0.3.0")
        self.assertEqual(result, updated(result, self.release))

    def test_rejects_incomplete_assets(self):
        original = copy.deepcopy(self.index)
        for key, value in [("digest", None), ("digest", "sha256:wrong"), ("size", 0),
                           ("size", 64 * 1024 * 1024 + 1), ("state", "pending")]:
            bad = copy.deepcopy(self.release)
            bad["assets"][-1][key] = value
            with self.assertRaises(ValueError):
                updated(self.index, bad)
        for asset in self.release["assets"]:
            with self.assertRaises(ValueError):
                updated(self.index, dict(self.release, assets=[a for a in self.release["assets"] if a != asset]))
        self.assertEqual(self.index, original)

    def test_fork_without_apk_keeps_mobile(self):
        self.release["assets"].pop()
        result = updated(self.index, self.release, require_android=False)
        self.assertEqual(result["mobile"], self.index["mobile"])

    def test_stable_tags_only(self):
        for bad in [{"isDraft": True}, {"isPrerelease": True}, {"tagName": "v0.3.0-beta"},
                    {"tagName": "0.2.10"}, {"tagName": "v0.2.010"}]:
            with self.assertRaises(ValueError):
                updated(self.index, dict(self.release, **bad))


if __name__ == "__main__":
    unittest.main()
