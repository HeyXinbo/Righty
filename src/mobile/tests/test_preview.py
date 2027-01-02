"""File previews use recorded references, never paths supplied by a client."""
import io
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import httpx

from righty_mobile.attachments import reserve_upload
from righty_mobile.bridge import RightyMobileBridge
from righty_mobile.config import BridgeConfig
from righty_mobile.document_access import DocumentAccess
from righty_mobile.models import build_user_input, normalize_item
from righty_mobile.preview import PreviewError, Reference, preview, references
from righty_mobile.server import create_app
from righty_mobile.store import AllowlistStore, AuthStore
from test_bridge_unit import FakeCodexRpc


def archive(files):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for path, xml in files.items():
            z.writestr(path, xml)
    return out.getvalue()


def sample_pdf():
    # Two pages, one rotated, with a red square in the corner.
    content = b"1 0 0 rg 0 0 80 80 re f\n"
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>",
               b"<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>"]
    for angle in (0, 90):
        objects.append(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 400] /Resources << >> "
                       b"/Contents 5 0 R /Rotate %d >>" % angle)
    objects.append(b"<< /Length %d >>\nstream\n" % len(content) + content + b"endstream")
    raw = b"%PDF-1.4\n"
    xref = b"xref\n0 6\n0000000000 65535 f \n"
    for n, obj in enumerate(objects, 1):
        xref += b"%010d 00000 n \n" % len(raw)
        raw += b"%d 0 obj\n" % n + obj + b"\nendobj\n"
    return raw + xref + b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % len(raw)


class PreviewFormatTests(unittest.TestCase):
    def test_references(self):
        item = {"type": "agentMessage", "text": (
            "[中文](<笔记 1.md>) [代码](file:///project/main.py#L9-L12) [日志](a.log:8) "
            "[网页](https://example.com/doc.md) [受限](../note.txt) [私密](.env.json) "
            "[远程](//host/file.txt) ![图片](image.jpg) " + chr(96) + "[示例](xx.md)" + chr(96) +
            "\n~~~\n[代码](test.js)\n~~~")}
        self.assertEqual([(f.path.name, f.line) for f in references(item)],
                         [("笔记 1.md", 0), ("main.py", 9), ("a.log", 8)])
        self.assertEqual(references({"type": "userMessage", "content": [
            {"type": "text", "text": "[forged](project.md)"}]}), [])

    def test_text(self):
        def render(name, data):
            return preview(Reference(Path(name)), data, 1)
        self.assertEqual(render("data.csv", b'a,"b,c"\r\n1,2')["rows"], [["a", "b,c"], ["1", "2"]])
        self.assertTrue(render("note.txt", b"a" * 550000)["truncated"])
        self.assertEqual(render("demo.html", b"<script>alert()</script>")["kind"], "code")
        with self.assertRaises(PreviewError):
            render("a.txt", b"bin\x00bytes")

    def test_office(self):
        def render(ext, files, page=1):
            return preview(Reference(Path("example." + ext)), archive(files), page)
        self.assertEqual(render("docx", {"word/document.xml": "<body><p><r><t>文档</t></r></p></body>"})["text"], "文档")
        with self.assertRaises(PreviewError):
            render("docx", {"word/document.xml": '<!DOCTYPE body><body/>'})
        files = {
            "xl/workbook.xml": '<book xmlns:r="urn:r"><sheet name="销售" r:id="a"/></book>',
            "xl/_rels/workbook.xml.rels": '<rels><r Id="a" Target="/xl/worksheets/sheet3.xml"/></rels>',
            "xl/sharedStrings.xml": "<sst><si><t>上海</t></si></sst>",
            "xl/worksheets/sheet3.xml": '<s><row><c r="A1" t="s"><v>0</v></c><c r="C1"><v>8</v></c></row></s>',
        }
        book = render("xlsx", files)
        self.assertEqual(book["title"], "销售")
        self.assertEqual(book["rows"], [["上海", "", "8"]])
        slides = {
            "ppt/presentation.xml": '<p xmlns:r="urn:r"><sldId r:id="b"/><sldId r:id="a"/></p>',
            "ppt/_rels/presentation.xml.rels": '<r><s Id="a" Target="slides/1.xml"/><s Id="b" Target="slides/2.xml"/></r>',
            "ppt/slides/1.xml": '<p><r><t>第二页</t></r></p>',
        }
        self.assertEqual(render("pptx", slides, 2)["text"], "第二页")

    @unittest.skipUnless(sys.platform == "darwin", "Mac PDF renderer")
    def test_pdf(self):
        ref = Reference(Path("demo.pdf"))
        a, count = preview(ref, sample_pdf(), 1)
        b, _ = preview(ref, sample_pdf(), 2)
        self.assertEqual(count, 2)
        self.assertTrue(a.startswith(b"\xff\xd8\xff") and b.startswith(b"\xff\xd8\xff"))
        self.assertNotEqual(a, b)
        with self.assertRaises(PreviewError):
            preview(ref, sample_pdf(), 3)


class PreviewApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        cfg = BridgeConfig(state_dir=self.root / ".state", codex_home=self.root / "codex")
        self.config = cfg
        self.auth = AuthStore(self.root / "auth.json")
        self.allow = AllowlistStore(self.root / "allow.json")
        self.allow.add_cwd(str(self.project))
        self.device, token = self.auth.exchange_pairing_code(self.auth.create_pairing_code().code, "phone")
        self.rpc = FakeCodexRpc()
        self.rpc.threads["t-hist"]["cwd"] = str(self.project)
        self.item = {"id": "note", "type": "agentMessage", "text": "[报告](note.md)"}
        self.rpc.threads["t-hist"]["turns"][0]["items"].append(self.item)
        bridge = RightyMobileBridge(cfg, self.auth, self.allow, rpc=self.rpc)
        self.access = DocumentAccess()
        app = create_app(cfg, auth_store=self.auth, allowlist=self.allow, bridge=bridge,
                         documents=self.access, manage_lifecycle=False)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="https://test",
                                        headers={"Authorization": "Bearer " + token})
        self.addAsyncCleanup(self.client.aclose)
        self.path = "/api/threads/t-hist/file"
        self.params = {"item": "note", "turn": "turn-h1", "ref": references(self.item)[0].key}
        (self.project / "note.md").write_text("# 进度")

    async def fetch(self, **kwargs):
        return await self.client.get(self.path, params={**self.params, **kwargs})

    async def test_access(self):
        response = await self.fetch()
        self.assertEqual(response.json()["text"], "# 进度")
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.headers["cross-origin-resource-policy"], "same-origin")
        for invalid in ({"path": "note.md"}, {"item": "foo"}, {"turn": "fake"}, {"ref": "bad"}, {"page": "0"}):
            self.assertEqual((await self.fetch(**invalid)).status_code, 404)
        self.assertEqual((await self.client.get("/api/threads/t-secret/file", params=self.params)).status_code, 403)
        self.assertFalse(any(m == "thread/resume" for m, _ in self.rpc.calls))
        self.allow.add_thread("t-hist")
        self.allow.remove_cwd(str(self.project))
        self.assertEqual((await self.fetch()).status_code, 404)
        self.auth.revoke_device(self.device.id)
        self.assertEqual((await self.fetch()).status_code, 401)

    async def test_html_frame_and_reader(self):
        page = """<!doctype html><html><head><meta http-equiv="refresh" content="0;url=https://invalid">
        <style>h1{color:red}</style><title>Test</title></head><body><article>
        <h1 onclick="bad()">标题</h1><p>正文</p><blockquote>引用</blockquote>
        <script>bad()</script><iframe src="https://invalid"></iframe><a href="https://invalid">link</a>
        <img src="https://invalid" onerror="bad()"></article></body></html>"""
        (self.project / "report.html").write_text(page)
        self.item["text"] = "[报告](report.html)"
        ref = references(self.item)[0].key
        data = (await self.fetch(ref=ref)).json()
        self.assertEqual(data["kind"], "markdown")
        self.assertIn("# 标题", data["text"])
        self.assertNotIn("bad()", data["text"])
        self.assertNotIn("_frame", data)
        self.assertEqual(data["source"], page)
        resp = await self.fetch(ref=ref, render="html")
        self.assertEqual(resp.status_code, 200)
        for expected in ("sandbox", "default-src 'none'", "frame-ancestors 'self'"):
            self.assertIn(expected, resp.headers["content-security-policy"])
        self.assertIn("h1{color:red}", resp.text)
        self.assertIn("<h1>标题</h1>", resp.text)
        for forbidden in ("bad()", "invalid", "iframe", "<script", "http-equiv", "onerror"):
            self.assertNotIn(forbidden, resp.text)
        self.assertEqual((await self.fetch(ref=ref, render="raw")).status_code, 404)
        self.auth.revoke_device(self.device.id)
        self.assertEqual((await self.fetch(ref=ref, render="html")).status_code, 401)

    async def test_document_approval(self):
        docs = self.root / "Documents"
        docs.mkdir()
        first = docs / "中文，报告.md"
        first.write_text("# 标题")
        self.item["text"] = f"[报告]({first})"
        key = (self.device.id, "t-hist", first)
        with patch("righty_mobile.preview.Path.home", return_value=self.root):
            ref = references(self.item)[0].key
            for _ in range(2):
                wait = await self.fetch(ref=ref)
                self.assertEqual(wait.status_code, 403)
                self.assertEqual(wait.json()["error"], "document_approval")
            pending, = self.access.pending({self.device.id: "phone"})
            self.assertEqual(pending["path"], str(first))
            self.access.decide(pending["id"], True)
            self.assertFalse(self.access.allowed(("other", "t-hist", first)))
            self.assertFalse(self.access.allowed((self.device.id, "other", first)))
            self.assertFalse(self.access.allowed((*key[:2], docs / "other.md")))
            self.assertEqual((await self.fetch(ref=ref)).json()["text"], "# 标题")
            self.assertEqual((await self.fetch(ref=ref, render="html")).status_code, 404)
            first.unlink()
            first.symlink_to(self.project / "note.md")
            self.assertEqual((await self.fetch(ref=ref)).status_code, 404)
            self.access.grants[key] = 0
            self.assertEqual((await self.fetch(ref=ref)).status_code, 403)
            pending, = self.access.pending({self.device.id: "phone"})
            self.access.decide(pending["id"], False)
            self.assertFalse(self.access.allowed(key))

    async def test_all_directories(self):
        with patch("righty_mobile.preview.Path.home", return_value=self.root):
            for folder, name in (("Documents", "跨年之夜，测试.html"), ("Downloads", "报告.md"),
                                 ("Shared/subfolder", "note.txt")):
                file = self.root / folder / name
                file.parent.mkdir(parents=True)
                file.write_text("<p>hello</p>" if name.endswith(".html") else "hello")
                self.item["text"] = f"[link]({file})"
                ref = references(self.item)[0].key
                self.config.preview_all_directories = True
                result = await self.fetch(ref=ref)
                self.assertEqual(result.status_code, 200)
                self.assertEqual(result.json()["text"], "hello")
                self.assertFalse(self.access.requests)
                if name.endswith(".html"):
                    self.assertIn("<p>hello</p>", (await self.fetch(ref=ref, render="html")).text)
                self.assertEqual((await self.fetch(ref=ref, path=str(file))).status_code, 404)
                self.config.preview_all_directories = False
                expected = 403 if folder == "Documents" else 404
                self.assertEqual((await self.fetch(ref=ref)).status_code, expected)
                if expected == 403:
                    token, = self.access.requests
                    self.access.decide(token, False)

    async def test_all_directories_still_requires_a_valid_reference(self):
        self.config.preview_all_directories = True
        source = self.root / "outside.txt"
        source.write_text("outside")
        (self.root / "alias.txt").symlink_to(source)
        for path in (self.root / "alias.txt", self.root / ".hidden" / "file.md",
                     self.config.codex_home / "auth.json", self.config.state_dir / "settings.json"):
            if not path.is_symlink():
                path.parent.mkdir(exist_ok=True)
                path.write_text("unavailable")
            self.item["text"] = f"[link]({path})"
            self.assertEqual((await self.fetch(ref=references(self.item)[0].key)).status_code, 404)
        self.item["text"] = f"[link]({source})"
        ref = references(self.item)[0].key
        self.assertEqual((await self.fetch(ref=ref, turn="unknown")).status_code, 404)
        self.assertEqual((await self.fetch(ref=ref, item="unknown")).status_code, 404)
        self.auth.revoke_device(self.device.id)
        self.assertEqual((await self.fetch(ref=ref)).status_code, 401)

    async def test_image_outside_project(self):
        image = self.root / "outside.png"
        image.write_bytes(b"\x89PNG\r\n\x1a\nsample")
        self.item["text"] = f"![image]({image})"
        url = "/api/threads/t-hist/image?turn=turn-h1&item=note&kind=markdown"
        self.assertEqual((await self.client.get(url)).status_code, 404)
        self.config.preview_all_directories = True
        self.assertEqual((await self.client.get(url)).content, image.read_bytes())
        self.config.preview_all_directories = False
        self.assertEqual((await self.client.get(url)).status_code, 404)

    async def test_scope_and_revoke(self):
        outside = self.root / "outside.md"
        outside.write_text("private")
        (self.project / "link.md").symlink_to(outside)
        (self.project / "sub").symlink_to(self.root)
        for path in (str(outside), "sub/outside.md", "link.md"):
            self.item["text"] = f"[note]({path})"
            result = await self.fetch(ref=references(self.item)[0].key)
            self.assertEqual(result.status_code, 404)
            self.assertNotIn("private", result.text)
        self.item["text"] = "[报告](note.md)"
        def revoke(*args):
            self.auth.revoke_device(self.device.id)
            return {"text": "do not return"}
        with patch("righty_mobile.server.preview", revoke):
            self.assertEqual((await self.fetch()).status_code, 401)

    async def test_thread_only_and_private_roots(self):
        self.allow.add_thread("t-hist")
        self.allow.remove_cwd(str(self.project))
        self.assertEqual((await self.fetch()).status_code, 404)
        self.allow.add_cwd(str(self.project))
        with patch("righty_mobile.preview.REMOTE_ATTACHMENTS", self.project / "attachments"):
            for folder, status in (("t-hist", 200), ("t-live", 404)):
                file = self.project / "attachments" / folder / "sample.txt"
                file.parent.mkdir(parents=True)
                file.write_text("sample")
                self.item["text"] = f"[sample]({file})"
                self.assertEqual((await self.fetch(ref=references(self.item)[0].key)).status_code, status)

    async def test_upload(self):
        for device, code in ((self.device.id, 200), ("abcd", 404)):
            file = reserve_upload(self.root / ".state" / "uploads", device, "sample.txt")
            file.write_text("sample")
            self.item.update(type="userMessage", content=build_user_input("hi", files=[file]))
            safe = normalize_item(self.item)
            self.assertNotIn("/uploads/", str(safe))
            result = await self.fetch(ref=safe["files"][0]["ref"])
            self.assertEqual(result.status_code, code)
