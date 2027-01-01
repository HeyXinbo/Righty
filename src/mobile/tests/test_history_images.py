"""Read-only image recovery for tool events in an authorized Codex session."""
import base64
import json
import tempfile
import unittest
from pathlib import Path

from righty_mobile.history_images import RecordedImages


def batch(turn="turn", call="one", ids=("a", "b"), images=(b"first", b"second")):
    def row(kind, **payload):
        return json.dumps({"type": kind, "payload": payload}) + "\n"

    return (
        row("response_item", type="custom_tool_call", name="exec", call_id="one")
        + "".join(row("event_msg", type="item_completed", thread_id="demo", turn_id="turn",
                      item={"type": "ImageView", "id": item, "path": "file:///tmp/same%20name.png"})
                  for item in ids)
        + row("response_item", type="custom_tool_call_output", call_id=call,
              internal_chat_message_metadata_passthrough={"turn_id": turn},
              output=[{"type": "input_text", "text": "unrelated"}] + [
                  {"type": "input_image", "image_url": "data:image/png;base64,"
                   + base64.b64encode(b"\x89PNG\r\n\x1a\n" + content).decode()}
                  for content in images])
    )


class RecordedImageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.file = self.home / "sessions/2027/01/01/rollout-date-demo.jsonl"
        self.file.parent.mkdir(parents=True)
        self.meta = {"id": "demo", "path": str(self.file)}
        self.recorded = RecordedImages(self.home)
        self.header = '{"type":"session_meta","payload":{"id":"demo"}}\n'

    def read(self, item, turn="turn", path="/tmp/same name.png"):
        return self.recorded.read(self.meta, turn, item, path)

    def test_reused_name_and_append(self):
        self.file.write_text(self.header + batch())
        self.assertEqual(self.read("a"), b"\x89PNG\r\n\x1a\nfirst")
        self.assertEqual(self.read("b"), b"\x89PNG\r\n\x1a\nsecond")
        with self.file.open("a") as stream:
            stream.write(batch(ids=("c",), images=(b"third",)))
        self.assertEqual(self.read("c"), b"\x89PNG\r\n\x1a\nthird")
        self.assertEqual(self.read("a"), b"\x89PNG\r\n\x1a\nfirst")

    def test_fail_closed_for_mismatches(self):
        for data in (batch(call="wrong"), batch(turn="wrong"), batch(images=(b"one",)),
                     batch().replace('"thread_id": "demo"', '"thread_id": "other"'),
                     batch().replace("input_image", "input_text"), batch()[:-4]):
            self.file.write_text(self.header + data)
            self.assertEqual(self.read("a"), b"")
        self.file.write_text(self.header + batch())
        self.assertFalse(self.read("a", turn="missing"))
        self.assertFalse(self.read("other"))
        self.assertFalse(self.read("b", path="/tmp/other.png"))

    def test_wrong_session_or_external_path(self):
        self.file.write_text(self.header.replace("demo", "other") + batch())
        self.assertFalse(self.read("a"))
        outside = self.home / self.file.name
        outside.write_text(self.header + batch())
        self.file.unlink()
        self.file.symlink_to(outside)
        self.assertFalse(self.read("a"))
        self.meta["path"] = str(outside)
        self.assertFalse(self.read("a"))
