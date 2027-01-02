//! Two read-only views of an HTML file. No file HTML goes into the chat DOM.

use regex::Regex;
use serde_json::{Value, json};
use std::collections::HashSet;
use std::sync::OnceLock;

const TOO_LARGE: &str = "文档内容过大，无法预览";

/// Serve the formatted view only inside an opaque, scriptless browsing context.
pub(super) const FRAME_HEADERS: &[(&str, &str)] = &[
    (
        "content-security-policy",
        "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'self'",
    ),
    ("x-frame-options", "SAMEORIGIN"),
    ("referrer-policy", "no-referrer"),
    ("x-dns-prefetch-control", "off"),
    ("cache-control", "private, no-store"),
];

const DEFAULTS: &str = "<meta charset=utf-8><meta name=viewport content='width=device-width, initial-scale=1'><style>body{overflow-wrap:anywhere;font:16px/1.65 system-ui;margin:1em}img{max-width:100%;height:auto}pre{overflow:auto}table{border-collapse:collapse}td,th{padding:.4em;border:1px solid #ccc}</style>";

const MAX_TAGS: usize = 15_000;
const MAX_DEPTH: usize = 96;
const MAX_READER_BYTES: usize = 2_000_000;
const MAX_FRAME_BYTES: usize = 3_000_000;

fn allowed_tags() -> &'static HashSet<&'static str> {
    static SET: OnceLock<HashSet<&'static str>> = OnceLock::new();
    SET.get_or_init(|| {
        [
            "body",
            "article",
            "main",
            "section",
            "div",
            "header",
            "footer",
            "aside",
            "nav",
            "address",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "p",
            "span",
            "time",
            "strong",
            "b",
            "i",
            "em",
            "mark",
            "sup",
            "sub",
            "u",
            "s",
            "small",
            "big",
            "del",
            "ins",
            "kbd",
            "samp",
            "abbr",
            "ruby",
            "rt",
            "rp",
            "bdi",
            "bdo",
            "code",
            "pre",
            "var",
            "blockquote",
            "cite",
            "q",
            "br",
            "hr",
            "wbr",
            "ul",
            "ol",
            "li",
            "dl",
            "dt",
            "dd",
            "figure",
            "figcaption",
            "img",
            "table",
            "caption",
            "colgroup",
            "col",
            "tbody",
            "thead",
            "tfoot",
            "tr",
            "td",
            "th",
            "details",
            "summary",
            "a",
        ]
        .into_iter()
        .collect()
    })
}

fn allowed_attrs() -> &'static HashSet<&'static str> {
    static SET: OnceLock<HashSet<&'static str>> = OnceLock::new();
    SET.get_or_init(|| {
        [
            "id", "class", "lang", "dir", "style", "title", "alt", "width", "height", "colspan",
            "rowspan", "scope", "start", "open",
        ]
        .into_iter()
        .collect()
    })
}

fn drop_tags() -> &'static HashSet<&'static str> {
    static SET: OnceLock<HashSet<&'static str>> = OnceLock::new();
    SET.get_or_init(|| {
        [
            "script", "title", "iframe", "object", "template", "svg", "noscript",
        ]
        .into_iter()
        .collect()
    })
}

fn is_raw_text_tag(tag: &str) -> bool {
    matches!(
        tag,
        "script"
            | "style"
            | "title"
            | "iframe"
            | "noscript"
            | "textarea"
            | "xmp"
            | "noembed"
            | "noframes"
    )
}

fn is_void_tag(tag: &str) -> bool {
    matches!(
        tag,
        "area"
            | "base"
            | "br"
            | "col"
            | "embed"
            | "hr"
            | "img"
            | "input"
            | "link"
            | "meta"
            | "param"
            | "source"
            | "track"
            | "wbr"
    )
}

fn span_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^[1-9][0-9]?$").unwrap())
}

fn data_img_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?i)^data:image/(?:png|jpeg|gif|webp);base64,[A-Za-z0-9+/=]+$").unwrap()
    })
}

#[derive(Debug, Clone)]
enum Node {
    Element(Element),
    Text(String),
}

#[derive(Debug, Clone)]
struct Element {
    tag: String,
    attrs: Vec<(String, String)>,
    children: Vec<Node>,
}

impl Element {
    fn attr(&self, name: &str) -> Option<&str> {
        self.attrs
            .iter()
            .find(|(k, _)| k == name)
            .map(|(_, v)| v.as_str())
    }
}

fn decode_entities(input: &str) -> String {
    if !input.contains('&') {
        return input.to_string();
    }
    let mut out = String::with_capacity(input.len());
    let bytes = input.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'&'
            && let Some(semi_rel) = bytes[i + 1..].iter().take(12).position(|&b| b == b';')
        {
            let entity = &input[i + 1..i + 1 + semi_rel];
            let decoded = match entity {
                "amp" => Some("&".to_string()),
                "lt" => Some("<".to_string()),
                "gt" => Some(">".to_string()),
                "quot" => Some("\"".to_string()),
                "apos" => Some("'".to_string()),
                "nbsp" => Some("\u{00a0}".to_string()),
                "copy" => Some("\u{00a9}".to_string()),
                "reg" => Some("\u{00ae}".to_string()),
                "mdash" => Some("\u{2014}".to_string()),
                "ndash" => Some("\u{2013}".to_string()),
                "hellip" => Some("\u{2026}".to_string()),
                s if s.starts_with("#x") || s.starts_with("#X") => u32::from_str_radix(&s[2..], 16)
                    .ok()
                    .and_then(char::from_u32)
                    .map(|c| c.to_string()),
                s if s.starts_with('#') => s[1..]
                    .parse::<u32>()
                    .ok()
                    .and_then(char::from_u32)
                    .map(|c| c.to_string()),
                _ => None,
            };
            if let Some(d) = decoded {
                out.push_str(&d);
                i += semi_rel + 2;
                continue;
            }
        }
        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

fn escape_html(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for ch in s.chars() {
        match ch {
            '&' => out.push_str("&amp;"),
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            _ => out.push(ch),
        }
    }
    out
}

fn escape_attr(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for ch in s.chars() {
        match ch {
            '&' => out.push_str("&amp;"),
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            '"' => out.push_str("&quot;"),
            _ => out.push(ch),
        }
    }
    out
}

fn find_raw_end(input: &str, start: usize, tag: &str) -> Option<(usize, usize)> {
    let bytes = input.as_bytes();
    let tag_bytes = tag.as_bytes();
    let mut pos = start;
    while pos < bytes.len() {
        let rel = bytes[pos..].windows(2).position(|w| w == b"</")?;
        let candidate = pos + rel;
        let name_start = candidate + 2;
        let name_end = name_start + tag_bytes.len();
        if name_end <= bytes.len() && bytes[name_start..name_end].eq_ignore_ascii_case(tag_bytes) {
            let after = name_end;
            if after < bytes.len()
                && matches!(
                    bytes[after],
                    b'>' | b'/' | b' ' | b'\t' | b'\n' | b'\r' | b'\x0c'
                )
            {
                let close = bytes[after..].iter().position(|&b| b == b'>')?;
                return Some((candidate, after + close + 1));
            }
        }
        pos = name_start;
    }
    None
}

fn parse_attrs(raw: &str) -> (Vec<(String, String)>, bool) {
    let bytes = raw.as_bytes();
    let mut i = 0;
    let mut attrs = Vec::new();
    let mut self_closing = false;

    while i < bytes.len() {
        while i < bytes.len() && matches!(bytes[i], b' ' | b'\t' | b'\n' | b'\r' | b'\x0c') {
            i += 1;
        }
        if i >= bytes.len() {
            break;
        }
        if bytes[i] == b'/' {
            self_closing = true;
            i += 1;
            continue;
        }
        let name_start = i;
        while i < bytes.len()
            && !matches!(
                bytes[i],
                b'=' | b' ' | b'\t' | b'\n' | b'\r' | b'\x0c' | b'/' | b'>'
            )
        {
            i += 1;
        }
        if i == name_start {
            i += 1;
            continue;
        }
        let name = raw[name_start..i].to_ascii_lowercase();
        while i < bytes.len() && matches!(bytes[i], b' ' | b'\t' | b'\n' | b'\r' | b'\x0c') {
            i += 1;
        }
        let value = if i < bytes.len() && bytes[i] == b'=' {
            i += 1;
            while i < bytes.len() && matches!(bytes[i], b' ' | b'\t' | b'\n' | b'\r' | b'\x0c') {
                i += 1;
            }
            if i < bytes.len() && (bytes[i] == b'"' || bytes[i] == b'\'') {
                let quote = bytes[i];
                i += 1;
                let vstart = i;
                while i < bytes.len() && bytes[i] != quote {
                    i += 1;
                }
                let v = raw[vstart..i].to_string();
                if i < bytes.len() {
                    i += 1;
                }
                decode_entities(&v)
            } else {
                let vstart = i;
                while i < bytes.len()
                    && !matches!(bytes[i], b' ' | b'\t' | b'\n' | b'\r' | b'\x0c' | b'>')
                {
                    i += 1;
                }
                decode_entities(&raw[vstart..i])
            }
        } else {
            String::new()
        };
        attrs.push((name, value));
    }
    (attrs, self_closing)
}

fn find_tag_end(input: &str, start: usize) -> Option<usize> {
    let bytes = input.as_bytes();
    let mut i = start;
    let mut quote: Option<u8> = None;
    while i < bytes.len() {
        let b = bytes[i];
        match quote {
            Some(q) if b == q => quote = None,
            Some(_) => {}
            None if b == b'"' || b == b'\'' => quote = Some(b),
            None if b == b'>' => return Some(i),
            None => {}
        }
        i += 1;
    }
    None
}

fn push_node(root: &mut Vec<Node>, stack: &mut [Element], node: Node) {
    if let Some(top) = stack.last_mut() {
        top.children.push(node);
    } else {
        root.push(node);
    }
}

fn pop_matching(root: &mut Vec<Node>, stack: &mut Vec<Element>, tag: &str) {
    if let Some(idx) = stack.iter().rposition(|el| el.tag == tag) {
        while stack.len() > idx {
            let el = stack.pop().unwrap();
            push_node(root, stack, Node::Element(el));
        }
    }
}

fn parse_and_sanitize(input: &str) -> Result<(Vec<Node>, Vec<String>), String> {
    let mut root: Vec<Node> = Vec::new();
    let mut stack: Vec<Element> = Vec::new();
    let mut styles: Vec<String> = Vec::new();
    let mut tag_count: usize = 0;

    let bytes = input.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'<' {
            // Comments
            if input[i..].starts_with("<!--") {
                if let Some(end) = input[i + 4..].find("-->") {
                    i += 4 + end + 3;
                } else {
                    break;
                }
                continue;
            }
            // Processing instructions
            if input[i..].starts_with("<?") {
                if let Some(end) = input[i + 2..].find('>') {
                    i += 2 + end + 1;
                } else {
                    break;
                }
                continue;
            }
            // Declarations (<!DOCTYPE ...>, etc.)
            if input[i..].starts_with("<!") {
                if let Some(end) = input[i + 2..].find('>') {
                    i += 2 + end + 1;
                } else {
                    break;
                }
                continue;
            }
            // Closing tag
            if input[i..].starts_with("</") {
                if let Some(gt) = bytes[i + 2..].iter().position(|&b| b == b'>') {
                    let raw_name = input[i + 2..i + 2 + gt].trim();
                    let name = raw_name
                        .split(|c: char| c.is_ascii_whitespace() || c == '/')
                        .next()
                        .unwrap_or("")
                        .to_ascii_lowercase();
                    if !name.is_empty() {
                        pop_matching(&mut root, &mut stack, &name);
                    }
                    i += 2 + gt + 1;
                    continue;
                }
                // Treat unclosed '</' as text
                let ch = input[i..].chars().next().unwrap();
                push_node(&mut root, &mut stack, Node::Text(ch.to_string()));
                i += ch.len_utf8();
                continue;
            }
            // Opening tag
            if i + 1 < bytes.len() && bytes[i + 1].is_ascii_alphabetic() {
                let mut name_end = i + 1;
                while name_end < bytes.len()
                    && (bytes[name_end].is_ascii_alphanumeric()
                        || bytes[name_end] == b'-'
                        || bytes[name_end] == b':'
                        || bytes[name_end] == b'_')
                {
                    name_end += 1;
                }
                if let Some(gt) = find_tag_end(input, name_end) {
                    let tag = input[i + 1..name_end].to_ascii_lowercase();
                    let raw_attrs = &input[name_end..gt];
                    let (parsed_attrs, self_closing) = parse_attrs(raw_attrs);
                    i = gt + 1;

                    tag_count += 1;
                    if tag_count > MAX_TAGS {
                        return Err(TOO_LARGE.into());
                    }

                    // Check depth (including the new element relative to root)
                    if stack.len() > MAX_DEPTH {
                        return Err(TOO_LARGE.into());
                    }

                    // Handle raw-text elements (style, script, title, iframe, etc.)
                    if is_raw_text_tag(&tag) {
                        let (content, next_i) =
                            if let Some((c_end, after)) = find_raw_end(input, i, &tag) {
                                (&input[i..c_end], after)
                            } else {
                                (&input[i..], input.len())
                            };
                        i = next_i;
                        if tag == "style" {
                            let css = content.replace('<', "\\3c ");
                            styles.push(format!("<style>{css}</style>"));
                        } else if !drop_tags().contains(tag.as_str()) {
                            // textarea, xmp, etc. - keep visible text unwrapped
                            let txt = decode_entities(content);
                            if !txt.is_empty() {
                                push_node(&mut root, &mut stack, Node::Text(txt));
                            }
                        }
                        continue;
                    }

                    // Drop non-raw-text forbidden subtrees (object, template, svg)
                    if drop_tags().contains(tag.as_str()) {
                        if !self_closing {
                            if let Some((_, after)) =
                                find_dropped_subtree_end(input, i, &tag, &mut tag_count)
                            {
                                i = after;
                            } else {
                                i = input.len();
                            }
                        }
                        continue;
                    }

                    // Filter attributes
                    let allowed_a = allowed_attrs();
                    let mut attrs = Vec::new();
                    for (k, v) in parsed_attrs {
                        if k == "src" && tag == "img" {
                            if data_img_re().is_match(&v) {
                                attrs.push((k, v));
                            }
                            continue;
                        }
                        if !allowed_a.contains(k.as_str()) {
                            continue;
                        }
                        if (k == "colspan" || k == "rowspan") && !span_re().is_match(&v) {
                            continue;
                        }
                        attrs.push((k, v));
                    }

                    let el = Element {
                        tag: tag.clone(),
                        attrs,
                        children: Vec::new(),
                    };

                    if is_void_tag(&tag) || self_closing {
                        push_node(&mut root, &mut stack, Node::Element(el));
                    } else {
                        stack.push(el);
                        if stack.len() > MAX_DEPTH + 1 {
                            return Err(TOO_LARGE.into());
                        }
                    }
                    continue;
                }
            }
            // Literal '<'
            push_node(&mut root, &mut stack, Node::Text("<".into()));
            i += 1;
            continue;
        }
        // Text run up to next '<'
        let next_lt = bytes[i..]
            .iter()
            .position(|&b| b == b'<')
            .map(|p| i + p)
            .unwrap_or(bytes.len());
        let text = decode_entities(&input[i..next_lt]);
        if !text.is_empty() {
            push_node(&mut root, &mut stack, Node::Text(text));
        }
        i = next_lt;
    }

    while let Some(el) = stack.pop() {
        push_node(&mut root, &mut stack, Node::Element(el));
    }

    Ok((unwrap_disallowed(root), styles))
}

fn find_dropped_subtree_end(
    input: &str,
    start: usize,
    tag: &str,
    tag_count: &mut usize,
) -> Option<(usize, usize)> {
    let bytes = input.as_bytes();
    let mut i = start;
    let mut depth = 1usize;
    while i < bytes.len() {
        if bytes[i] == b'<' {
            if input[i..].starts_with("<!--") {
                if let Some(end) = input[i + 4..].find("-->") {
                    i += 4 + end + 3;
                    continue;
                }
                return None;
            }
            if input[i..].starts_with("</") {
                if let Some(gt) = bytes[i + 2..].iter().position(|&b| b == b'>') {
                    let name = input[i + 2..i + 2 + gt].trim().to_ascii_lowercase();
                    let next = i + 2 + gt + 1;
                    if name == tag {
                        depth -= 1;
                        if depth == 0 {
                            return Some((i, next));
                        }
                    }
                    i = next;
                    continue;
                }
            } else if i + 1 < bytes.len() && bytes[i + 1].is_ascii_alphabetic() {
                let mut name_end = i + 1;
                while name_end < bytes.len()
                    && (bytes[name_end].is_ascii_alphanumeric()
                        || bytes[name_end] == b'-'
                        || bytes[name_end] == b':'
                        || bytes[name_end] == b'_')
                {
                    name_end += 1;
                }
                if let Some(gt) = find_tag_end(input, name_end) {
                    *tag_count += 1;
                    let name = input[i + 1..name_end].to_ascii_lowercase();
                    let raw_attrs = input[name_end..gt].trim_end();
                    let self_closing = raw_attrs.ends_with('/');
                    if name == tag && !self_closing {
                        depth += 1;
                    }
                    i = gt + 1;
                    continue;
                }
            }
        }
        i += 1;
    }
    None
}

fn unwrap_disallowed(nodes: Vec<Node>) -> Vec<Node> {
    let tags = allowed_tags();
    let mut out = Vec::with_capacity(nodes.len());
    for node in nodes {
        match node {
            Node::Text(t) => out.push(Node::Text(t)),
            Node::Element(mut el) => {
                let children = unwrap_disallowed(el.children);
                if tags.contains(el.tag.as_str()) {
                    el.children = children;
                    out.push(Node::Element(el));
                } else {
                    out.extend(children);
                }
            }
        }
    }
    out
}

fn serialize_nodes(nodes: &[Node], out: &mut String) {
    for node in nodes {
        match node {
            Node::Text(t) => out.push_str(&escape_html(t)),
            Node::Element(el) => {
                out.push('<');
                out.push_str(&el.tag);
                for (k, v) in &el.attrs {
                    out.push(' ');
                    out.push_str(k);
                    out.push_str("=\"");
                    out.push_str(&escape_attr(v));
                    out.push('"');
                }
                out.push('>');
                if !is_void_tag(&el.tag) {
                    serialize_nodes(&el.children, out);
                    out.push_str("</");
                    out.push_str(&el.tag);
                    out.push('>');
                }
            }
        }
    }
}

fn collect_plain_text(nodes: &[Node], out: &mut String) {
    for node in nodes {
        match node {
            Node::Text(t) => out.push_str(t),
            Node::Element(el) => {
                if el.tag == "img" {
                    if let Some(alt) = el.attr("alt") {
                        out.push_str(alt);
                    }
                } else {
                    collect_plain_text(&el.children, out);
                }
            }
        }
    }
}

fn md_inline(nodes: &[Node], out: &mut String, in_pre: bool) {
    for node in nodes {
        match node {
            Node::Text(t) => {
                if in_pre {
                    out.push_str(t);
                } else {
                    // Collapse consecutive ASCII whitespace similar to markdownify
                    let mut prev_ws = out.ends_with([' ', '\t', '\n']);
                    for ch in t.chars() {
                        if matches!(ch, ' ' | '\t' | '\n' | '\r') {
                            if !prev_ws {
                                out.push(' ');
                                prev_ws = true;
                            }
                        } else {
                            out.push(ch);
                            prev_ws = false;
                        }
                    }
                }
            }
            Node::Element(el) => match el.tag.as_str() {
                "img" => {
                    if let Some(alt) = el.attr("alt") {
                        out.push_str(alt);
                    }
                }
                "br" => out.push_str("  \n"),
                "strong" | "b" => {
                    let inner = render_inline(&el.children, false);
                    let trimmed = inner.trim();
                    if !trimmed.is_empty() {
                        out.push_str("**");
                        out.push_str(trimmed);
                        out.push_str("**");
                    }
                }
                "em" | "i" => {
                    let inner = render_inline(&el.children, false);
                    let trimmed = inner.trim();
                    if !trimmed.is_empty() {
                        out.push('*');
                        out.push_str(trimmed);
                        out.push('*');
                    }
                }
                "del" | "s" => {
                    let inner = render_inline(&el.children, false);
                    let trimmed = inner.trim();
                    if !trimmed.is_empty() {
                        out.push_str("~~");
                        out.push_str(trimmed);
                        out.push_str("~~");
                    }
                }
                "code" if !in_pre => {
                    let mut inner = String::new();
                    collect_plain_text(&el.children, &mut inner);
                    if !inner.is_empty() {
                        let fence = if inner.contains('`') { "``" } else { "`" };
                        out.push_str(fence);
                        out.push_str(&inner);
                        out.push_str(fence);
                    }
                }
                _ => md_block_or_inline(el, out, 0),
            },
        }
    }
}

fn render_inline(nodes: &[Node], in_pre: bool) -> String {
    let mut s = String::new();
    md_inline(nodes, &mut s, in_pre);
    s
}

fn md_nodes(nodes: &[Node], out: &mut String, list_depth: usize) {
    for node in nodes {
        match node {
            Node::Text(t) => {
                if !t.trim().is_empty() || (!out.is_empty() && !out.ends_with(['\n', ' '])) {
                    let mut prev_ws = out.is_empty() || out.ends_with([' ', '\t', '\n']);
                    for ch in t.chars() {
                        if matches!(ch, ' ' | '\t' | '\n' | '\r') {
                            if !prev_ws {
                                out.push(' ');
                                prev_ws = true;
                            }
                        } else {
                            out.push(ch);
                            prev_ws = false;
                        }
                    }
                }
            }
            Node::Element(el) => md_block_or_inline(el, out, list_depth),
        }
    }
}

fn ensure_blank_line(out: &mut String) {
    let trimmed_end = out.trim_end_matches([' ', '\t']).len();
    out.truncate(trimmed_end);
    if out.is_empty() {
        return;
    }
    if !out.ends_with("\n\n") {
        if out.ends_with('\n') {
            out.push('\n');
        } else {
            out.push_str("\n\n");
        }
    }
}

fn ensure_newline(out: &mut String) {
    let trimmed_end = out.trim_end_matches([' ', '\t']).len();
    out.truncate(trimmed_end);
    if !out.is_empty() && !out.ends_with('\n') {
        out.push('\n');
    }
}

fn md_block_or_inline(el: &Element, out: &mut String, list_depth: usize) {
    match el.tag.as_str() {
        "h1" | "h2" | "h3" | "h4" | "h5" | "h6" => {
            let level = el.tag[1..].parse::<usize>().unwrap_or(1);
            let inner = render_inline(&el.children, false);
            let inner = inner.trim();
            if !inner.is_empty() {
                ensure_blank_line(out);
                for _ in 0..level {
                    out.push('#');
                }
                out.push(' ');
                out.push_str(inner);
                out.push_str("\n\n");
            }
        }
        "p" => {
            let inner = render_inline(&el.children, false);
            let inner = inner.trim();
            if !inner.is_empty() {
                ensure_blank_line(out);
                out.push_str(inner);
                out.push_str("\n\n");
            }
        }
        "hr" => {
            ensure_blank_line(out);
            out.push_str("---\n\n");
        }
        "br" => out.push_str("  \n"),
        "pre" => {
            let mut code = String::new();
            collect_plain_text(&el.children, &mut code);
            ensure_blank_line(out);
            out.push_str("```\n");
            out.push_str(code.trim_matches('\n'));
            out.push_str("\n```\n\n");
        }
        "blockquote" => {
            let mut inner = String::new();
            md_nodes(&el.children, &mut inner, list_depth);
            let trimmed = inner.trim();
            if !trimmed.is_empty() {
                ensure_blank_line(out);
                for line in trimmed.lines() {
                    if line.is_empty() {
                        out.push_str(">\n");
                    } else {
                        out.push_str("> ");
                        out.push_str(line);
                        out.push('\n');
                    }
                }
                out.push('\n');
            }
        }
        "ul" | "ol" => {
            let ordered = el.tag == "ol";
            let mut idx = el
                .attr("start")
                .and_then(|s| s.parse::<usize>().ok())
                .unwrap_or(1);
            if list_depth == 0 {
                ensure_blank_line(out);
            } else {
                ensure_newline(out);
            }
            for child in &el.children {
                if let Node::Element(li) = child
                    && li.tag == "li"
                {
                    let mut inner = String::new();
                    md_nodes(&li.children, &mut inner, list_depth + 1);
                    let trimmed = inner.trim();
                    for _ in 0..list_depth {
                        out.push_str("  ");
                    }
                    if ordered {
                        out.push_str(&format!("{idx}. "));
                        idx += 1;
                    } else {
                        out.push_str("- ");
                    }
                    out.push_str(trimmed);
                    out.push('\n');
                }
            }
            if list_depth == 0 {
                out.push('\n');
            }
        }
        "table" => {
            let mut rows: Vec<(bool, Vec<String>)> = Vec::new();
            collect_table_rows(&el.children, &mut rows);
            if !rows.is_empty() {
                ensure_blank_line(out);
                let col_count = rows.iter().map(|(_, r)| r.len()).max().unwrap_or(0);
                if col_count > 0 {
                    for (ri, (_, cells)) in rows.iter().enumerate() {
                        out.push('|');
                        for ci in 0..col_count {
                            let val = cells.get(ci).map(|s| s.as_str()).unwrap_or("");
                            out.push(' ');
                            out.push_str(&val.replace('|', "\\|").replace('\n', " "));
                            out.push_str(" |");
                        }
                        out.push('\n');
                        if ri == 0 {
                            out.push('|');
                            for _ in 0..col_count {
                                out.push_str(" --- |");
                            }
                            out.push('\n');
                        }
                    }
                    out.push('\n');
                }
            }
        }
        "img" => {
            if let Some(alt) = el.attr("alt") {
                out.push_str(alt);
            }
        }
        "strong" | "b" => {
            let inner = render_inline(&el.children, false);
            let trimmed = inner.trim();
            if !trimmed.is_empty() {
                out.push_str("**");
                out.push_str(trimmed);
                out.push_str("**");
            }
        }
        "em" | "i" => {
            let inner = render_inline(&el.children, false);
            let trimmed = inner.trim();
            if !trimmed.is_empty() {
                out.push('*');
                out.push_str(trimmed);
                out.push('*');
            }
        }
        "del" | "s" => {
            let inner = render_inline(&el.children, false);
            let trimmed = inner.trim();
            if !trimmed.is_empty() {
                out.push_str("~~");
                out.push_str(trimmed);
                out.push_str("~~");
            }
        }
        "code" => {
            let mut inner = String::new();
            collect_plain_text(&el.children, &mut inner);
            if !inner.is_empty() {
                let fence = if inner.contains('`') { "``" } else { "`" };
                out.push_str(fence);
                out.push_str(&inner);
                out.push_str(fence);
            }
        }
        "div" | "section" | "article" | "main" | "header" | "footer" | "aside" | "nav"
        | "figure" | "figcaption" | "details" | "summary" | "address" | "dt" | "dd" => {
            let before = out.len();
            md_nodes(&el.children, out, list_depth);
            if out.len() > before && !out.ends_with('\n') {
                out.push('\n');
            }
        }
        _ => md_nodes(&el.children, out, list_depth),
    }
}

fn collect_table_rows(nodes: &[Node], rows: &mut Vec<(bool, Vec<String>)>) {
    for node in nodes {
        if let Node::Element(el) = node {
            match el.tag.as_str() {
                "tr" => {
                    let mut cells = Vec::new();
                    let mut is_header = false;
                    for child in &el.children {
                        if let Node::Element(cell) = child
                            && (cell.tag == "td" || cell.tag == "th")
                        {
                            if cell.tag == "th" {
                                is_header = true;
                            }
                            let mut val = String::new();
                            md_inline(&cell.children, &mut val, false);
                            cells.push(val.trim().to_string());
                        }
                    }
                    if !cells.is_empty() {
                        rows.push((is_header, cells));
                    }
                }
                "thead" | "tbody" | "tfoot" => collect_table_rows(&el.children, rows),
                _ => {}
            }
        }
    }
}

pub(super) fn document(text: &str, truncated: bool) -> Result<Value, String> {
    let (nodes, styles) = parse_and_sanitize(text)?;
    let mut serialized = String::new();
    serialize_nodes(&nodes, &mut serialized);
    let frame = format!("<!doctype html>{DEFAULTS}{}{serialized}", styles.join(""));

    let mut plain = String::new();
    collect_plain_text(&nodes, &mut plain);

    let mut md = String::new();
    md_nodes(&nodes, &mut md, 0);
    // Collapse 3+ consecutive newlines
    let mut reader = String::with_capacity(md.len());
    let mut nl_run = 0usize;
    for ch in md.trim().chars() {
        if ch == '\n' {
            nl_run += 1;
            if nl_run <= 2 {
                reader.push('\n');
            }
        } else {
            nl_run = 0;
            reader.push(ch);
        }
    }

    if reader.len() > MAX_READER_BYTES || frame.len() > MAX_FRAME_BYTES {
        return Err(TOO_LARGE.into());
    }
    if reader.is_empty() && plain.trim().is_empty() && !frame.contains("<img ") {
        return Ok(json!({
            "kind": "code",
            "text": text,
            "truncated": truncated,
        }));
    }
    Ok(json!({
        "kind": "markdown",
        "text": reader,
        "source": text,
        "_frame": frame,
        "truncated": truncated,
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sanitizes_html_frame_and_builds_markdown_reader() {
        let page = r#"<!doctype html><html><head><meta http-equiv="refresh" content="0;url=https://invalid">
        <style>h1{color:red}</style><title>Test</title></head><body><article>
        <h1 onclick="bad()">标题</h1><p>正文</p><blockquote>引用</blockquote>
        <script>bad()</script><iframe src="https://invalid"></iframe><a href="https://invalid">link</a>
        <img src="https://invalid" onerror="bad()"></article></body></html>"#;
        let doc = document(page, false).unwrap();
        assert_eq!(doc["kind"], "markdown");
        let reader = doc["text"].as_str().unwrap();
        assert!(reader.contains("# 标题"));
        assert!(!reader.contains("bad()"));
        assert_eq!(doc["source"], page);
        let frame = doc["_frame"].as_str().unwrap();
        assert!(frame.contains("h1{color:red}"));
        assert!(frame.contains("<h1>标题</h1>"));
        for forbidden in [
            "bad()",
            "invalid",
            "iframe",
            "<script",
            "http-equiv",
            "onerror",
        ] {
            assert!(
                !frame.contains(forbidden),
                "frame unexpectedly contained {forbidden}"
            );
        }
    }

    #[test]
    fn script_only_html_falls_back_to_code() {
        let doc = document("<script>alert()</script>", false).unwrap();
        assert_eq!(doc["kind"], "code");
        assert_eq!(doc["text"], "<script>alert()</script>");
    }

    #[test]
    fn allows_data_uri_images_and_escapes_style_open_angle() {
        let html = r#"<style>a{content:"<b>"}</style><script>x</script><img src="data:image/png;base64,iVBORw0KGgo=" alt="pic">"#;
        let doc = document(html, false).unwrap();
        let frame = doc["_frame"].as_str().unwrap();
        assert!(frame.contains(r"\3c b>"));
        assert!(!frame.contains("<script"));
        assert!(frame.contains(r#"src="data:image/png;base64,iVBORw0KGgo=""#));
        assert_eq!(doc["text"], "pic");
    }

    #[test]
    fn rejects_excessive_tags() {
        let html = "<span>a</span>".repeat(MAX_TAGS + 5);
        assert_eq!(document(&html, false).unwrap_err(), TOO_LARGE);
    }
}
