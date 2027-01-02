"""Two read-only views of an HTML file. No file HTML goes into the chat DOM."""
from __future__ import annotations

import re
from itertools import islice

from bs4 import BeautifulSoup, NavigableString, Tag
from markdownify import MarkdownConverter

from .preview import PreviewError

# Serve the formatted view only inside an opaque, scriptless browsing context.
FRAME_HEADERS = {
    "Content-Security-Policy": (
        "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'self'"
    ),
    "X-Frame-Options": "SAMEORIGIN",
    "Referrer-Policy": "no-referrer",
    "X-DNS-Prefetch-Control": "off",
    "Cache-Control": "private, no-store",
}
TAGS = set("""
body article main section div header footer aside nav address h1 h2 h3 h4 h5 h6 p span time
strong b i em mark sup sub u s small big del ins kbd samp abbr ruby rt rp bdi bdo
code pre var blockquote cite q br hr wbr ul ol li dl dt dd figure figcaption img
table caption colgroup col tbody thead tfoot tr td th details summary a
""".split())
ATTRS = set("id class lang dir style title alt width height colspan rowspan scope start open".split())
DEFAULTS = ("<meta charset=utf-8><meta name=viewport content='width=device-width, initial-scale=1'>"
            "<style>body{overflow-wrap:anywhere;font:16px/1.65 system-ui;margin:1em}"
            "img{max-width:100%;height:auto}pre{overflow:auto}table{border-collapse:collapse}"
            "td,th{padding:.4em;border:1px solid #ccc}</style>")


def document(text, truncated):
    try:
        soup = BeautifulSoup(text, "html.parser")
        styles = []
        tags = soup.find_all(True, limit=15001)
        if len(tags) > 15000:
            raise PreviewError("文档内容过大，无法预览")
        for tag in tags:
            if not tag.name:
                continue
            if next(islice(tag.parents, 96, None), None) is not None:
                raise PreviewError("文档内容过大，无法预览")
            if tag.name == "style":
                # Never copy an end tag into the raw-text context.
                css = str(tag.string or "").replace("<", r"\3c ")
                styles.append("<style>" + css + "</style>")
                tag.decompose()
            elif tag.name in {"script", "title", "iframe", "object", "template", "svg", "noscript"}:
                tag.decompose()
            else:
                attrs = {k: v for k, v in tag.attrs.items() if k in ATTRS}
                # Avoid expanding untrusted spans during Markdown conversion.
                for span in ("colspan", "rowspan"):
                    if span in attrs and not re.fullmatch(r"[1-9][0-9]?", str(attrs[span])):
                        attrs.pop(span)
                src = tag.get("src", "")
                if tag.name == "img" and re.fullmatch(
                        r"data:image/(?:png|jpeg|gif|webp);base64,[A-Za-z0-9+/=]+", src, re.I):
                    attrs["src"] = src
                tag.attrs = attrs
        for node in list(soup.descendants):
            if not isinstance(node, Tag) and type(node) is not NavigableString:
                node.extract()
        # Exclude document wrappers and unknown elements, keeping visible text.
        for tag in reversed(tags):
            if tag.name and tag.name not in TAGS:
                tag.unwrap()
        frame = "<!doctype html>" + DEFAULTS + "".join(styles) + str(soup)
        # Existing APKs know how to render Markdown, but only show HTML as code.
        for image in soup.find_all("img"):
            image.replace_with(image.get("alt") or "")
        reader = MarkdownConverter(heading_style="ATX", bullets="-").convert_soup(soup).strip()
        if len(reader) > 2_000_000 or len(frame) > 3_000_000:
            raise PreviewError("文档内容过大，无法预览")
        if not reader and not soup.get_text(strip=True) and "<img " not in frame:
            return {"kind": "code", "text": text, "truncated": truncated}
        return {"kind": "markdown", "text": reader, "source": text,
                "_frame": frame, "truncated": truncated}
    except (RecursionError, AssertionError, ValueError, TypeError, IndexError, AttributeError):
        raise PreviewError("无法预览此文件") from None
