"""Bounded, text-only OOXML reader. No extraction, macros or external resources."""
from __future__ import annotations

import io
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib

from .preview import PreviewError


def _read(archive, name):
    entry = archive.getinfo(name)
    if entry.file_size > 6 * 1024**2 or entry.file_size > 250 * entry.compress_size:
        raise PreviewError("文档内容过大，无法预览")
    if entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        raise ValueError
    raw = archive.read(entry)
    # Only UTF-8 OOXML. Reject entity declarations, including UTF-16/32 encodings.
    if b"\0" in raw or b"<!DOCTYPE" in raw or b"<!ENTITY" in raw:
        raise ValueError
    root = ET.fromstring(raw.decode("utf-8-sig"))
    for i, element in enumerate(root.iter()):
        if i > 120000:
            raise PreviewError("文档内容过大，无法预览")
        element.tag = element.tag.rsplit("}", 1)[-1]
    return root


def _pages(archive, main, tag):
    doc = _read(archive, main)
    folder, base = posixpath.split(main)
    rels = _read(archive, f"{folder}/_rels/{base}.rels")
    paths = {r.get("Id"): posixpath.normpath(posixpath.join(folder, r.get("Target", ""))).lstrip("/")
             for r in rels if r.get("TargetMode") != "External"}
    for item in doc.iter(tag):
        key = next((v for k, v in item.attrib.items() if k.endswith("}id")), None)
        path = paths.get(key, "")
        if path.startswith(folder + "/") and path.endswith(".xml"):
            yield path, item.get("name", "")


def _text(element):
    return "".join(t.text or "" for t in element.iter("t"))


def _sheet(archive, path):
    shared = []
    if "xl/sharedStrings.xml" in archive.namelist():
        shared = [_text(s) for s in _read(archive, "xl/sharedStrings.xml").findall("si")]
    rows = []
    truncated = False
    budget = 256 * 1024
    for row in _read(archive, path).iter("row"):
        if len(rows) == 300 or budget <= 0:
            truncated = True
            break
        cells = []
        for cell in row.findall("c"):
            ref = re.match("[A-Z]{1,3}", cell.get("r", ""))
            col = 0
            if ref:
                for char in ref[0]:
                    col = col * 26 + ord(char) - 64
            else:
                col = len(cells) + 1
            if col > 48:
                truncated = True
                continue
            value = cell.findtext("v") or ""
            if cell.get("t") == "s":
                value = shared[int(value)] if value.isdecimal() and int(value) < len(shared) else ""
            elif cell.get("t") == "inlineStr":
                value = _text(cell)
            elif cell.get("t") == "b":
                value = "TRUE" if value == "1" else "FALSE"
            if len(value) > budget:
                truncated = True
                value = value[:budget]
            budget -= len(value)
            cells.extend([""] * (col - len(cells)))
            cells[col - 1] = value
            if not budget:
                break
        if cells:
            rows.append(cells)
    return {"kind": "table", "rows": rows, "truncated": truncated}


def document_page(ext, data, page):
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if len(archive.infolist()) > 3000:
                raise PreviewError("文档内容过大，无法预览")
            if ext == "docx":
                pages = [("word/document.xml", "")]
            elif ext == "xlsx":
                pages = list(_pages(archive, "xl/workbook.xml", "sheet"))
            else:
                pages = list(_pages(archive, "ppt/presentation.xml", "sldId"))
            if not 1 <= page <= len(pages):
                raise ValueError
            path, name = pages[page - 1]
            if ext == "xlsx":
                result = _sheet(archive, path)
            else:
                root = _read(archive, path)
                # Each run is visited once, even with nested text boxes.
                parts = []
                for node in root.iter():
                    if node.tag == "p":
                        parts.append("\n\n")
                    if node.tag == "t" and node.text:
                        parts.append(node.text)
                text = "".join(parts).strip()
                result = {"kind": "text", "text": text[:262144], "truncated": len(text) > 262144}
            return {**result, "pages": len(pages), "title": name, "office": True}
    except (zipfile.BadZipFile, zlib.error, KeyError, ValueError, ET.ParseError, RuntimeError, OSError, OverflowError):
        raise PreviewError("无法预览此文件") from None
