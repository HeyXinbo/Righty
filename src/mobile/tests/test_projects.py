import json
import tempfile
import unittest
from pathlib import Path

from righty_mobile.projects import ProjectIndex


class ProjectTests(unittest.TestCase):
    def test_desktop_order_assignments_and_same_named_folders(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            a, b, secret = [root / name / "demo" for name in ("a", "b", "hidden")]
            for folder in (a, b, secret):
                folder.mkdir(parents=True)
            desktop = {
                "local-projects": {"left": {"rootPaths": [str(a)]}, "right": {"rootPaths": [str(b)]}},
                "app-server-project-id-by-legacy-project-id-by-host": {"host": {"left": "A", "right": "B"}},
                "project-order": ["right", "left"],
                "thread-project-assignments": {"moved": {"projectKind": "local", "projectId": "right"}},
                "projectless-thread-ids": ["none"],
            }
            (root / ".codex-global-state.json").write_text(json.dumps(desktop))
            data = [{"id": pid, "name": "demo", "roots": [{"path": str(path)}]}
                    for pid, path in [("A", a), ("B", b), ("private", secret)]]
            index = ProjectIndex(root, [str(a), str(b)], data)
            choices = index.choices()
            self.assertEqual([p["hint"] for p in choices], ["b/demo", "a/demo"])
            self.assertNotEqual(choices[0]["group"], choices[1]["group"])
            moved = {"id": "moved", "cwd": str(a)}
            self.assertEqual(index.describe(moved)["id"], choices[0]["group"])
            self.assertEqual(index.describe({**moved, "projectId": "A"})["id"], choices[1]["group"])
            self.assertEqual(index.describe({"id": "none", "cwd": str(a)})["id"], "unassigned")
            self.assertEqual(ProjectIndex(root, [], data).choices(), [])

    def test_missing_state_and_multi_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / ".codex-global-state.json").write_text("malformed")
            folders = [root / "one", root / "two", root / "extra"]
            for folder in folders:
                folder.mkdir()
            project = {"id": "p", "name": "Workspace", "roots": [{"path": str(p)} for p in folders[:2]]}
            index = ProjectIndex(root, list(map(str, folders)), [project])
            self.assertEqual(len(index.choices()), 3)
            self.assertEqual(len({p["group"] for p in index.choices()}), 2)
            self.assertEqual(len({p["id"] for p in index.choices()}), 3)
            self.assertEqual(index.describe({"id": "t", "cwd": str(folders[2])})["name"], "extra")
