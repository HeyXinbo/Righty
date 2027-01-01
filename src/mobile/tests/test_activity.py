import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from righty_mobile.activity import DesktopActivity


class DesktopActivityTests(unittest.TestCase):
    def test_read_only_tailing(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / "sessions").mkdir()
            path = home / "sessions/rollout-test-t1.jsonl"
            meta = {"id": "t1", "path": str(path)}
            reader = DesktopActivity(home, meta)
            now = datetime.now(UTC)

            def append(kind, **payload):
                with path.open("a") as f:
                    f.write(json.dumps({"timestamp": now.isoformat(), "type": kind,
                                        "payload": payload}) + "\n")

            append("event_msg", type="task_started", turn_id="test")
            self.assertEqual(reader.read()["stage"], "working")
            append("response_item", type="custom_tool_call", name="exec",
                   call_id="run", input="not for display")
            self.assertEqual(reader.read()["stage"], "command")
            self.assertNotIn("not for display", str(reader.read()))
            self.assertIsNone(DesktopActivity(home, {**meta, "id": "other"}).read())
            self.assertIsNone(DesktopActivity(home / "elsewhere", meta).read())
            with patch("righty_mobile.activity.time.time", return_value=now.timestamp() + 70):
                self.assertEqual(reader.read()["stage"], "waiting")
            append("response_item", type="custom_tool_call_output", call_id="run")
            self.assertEqual(reader.read()["stage"], "working")
            append("event_msg", type="task_complete")
            self.assertIsNone(reader.read())
            append("event_msg", type="task_started", turn_id="next")
            with path.open("a") as stream:
                stream.write('{"type":"event_msg",')
            self.assertEqual(reader.read()["stage"], "working")
            with path.open("a") as stream:
                stream.write('"timestamp":"' + now.isoformat() + '","payload":{"type":"turn_aborted"}}\n')
            self.assertIsNone(reader.read())
