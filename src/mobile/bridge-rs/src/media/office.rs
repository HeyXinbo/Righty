//! Bounded, text-only OOXML reader. No extraction, macros or external resources.

use quick_xml::Reader;
use quick_xml::events::{BytesStart, Event};
use serde_json::{Value, json};
use std::collections::HashMap;
use std::io::{Cursor, Read};
use zip::{CompressionMethod, ZipArchive};

const TOO_LARGE: &str = "文档内容过大，无法预览";
const UNSUPPORTED: &str = "无法预览此文件";
const MAX_ENTRIES: usize = 3000;
const MAX_XML_BYTES: u64 = 6 * 1024 * 1024;
const MAX_RATIO: u64 = 250;
const MAX_XML_NODES: usize = 120_000;
const MAX_TEXT_CHARS: usize = 262_144;
const MAX_ROWS: usize = 300;
const MAX_COLS: usize = 48;
const MAX_SHEET_CHARS: usize = 256 * 1024;

fn local_name(raw: &[u8]) -> &[u8] {
    raw.rsplit(|&b| b == b':').next().unwrap_or(raw)
}

fn attr_val(e: &BytesStart<'_>, name: &[u8]) -> Option<String> {
    for attr in e.attributes().flatten() {
        if attr.key.as_ref() == name {
            return attr.unescape_value().ok().map(|s| s.into_owned());
        }
    }
    None
}

fn attr_prefixed_id(e: &BytesStart<'_>) -> Option<String> {
    for attr in e.attributes().flatten() {
        let key = attr.key.as_ref();
        // Match namespace-prefixed r:id (equivalent to Python's k.endswith("}id")),
        // never an unprefixed id="..." attribute.
        if key.contains(&b':') && key.ends_with(b":id") {
            return attr.unescape_value().ok().map(|s| s.into_owned());
        }
    }
    None
}

fn read_xml(archive: &mut ZipArchive<Cursor<&[u8]>>, name: &str) -> Result<String, String> {
    let mut file = archive.by_name(name).map_err(|_| UNSUPPORTED.to_string())?;
    let size = file.size();
    let compressed = file.compressed_size();
    if size > MAX_XML_BYTES
        || (size > 0 && (compressed == 0 || size > MAX_RATIO.saturating_mul(compressed)))
    {
        return Err(TOO_LARGE.into());
    }
    if !matches!(
        file.compression(),
        CompressionMethod::Stored | CompressionMethod::Deflated
    ) {
        return Err(UNSUPPORTED.into());
    }
    let mut raw = Vec::new();
    file.by_ref()
        .take(MAX_XML_BYTES + 1)
        .read_to_end(&mut raw)
        .map_err(|_| UNSUPPORTED.to_string())?;
    if raw.len() as u64 > MAX_XML_BYTES {
        return Err(TOO_LARGE.into());
    }
    if raw.contains(&0u8)
        || raw.windows(9).any(|w| w == b"<!DOCTYPE")
        || raw.windows(8).any(|w| w == b"<!ENTITY")
    {
        return Err(UNSUPPORTED.into());
    }
    let s = String::from_utf8(raw).map_err(|_| UNSUPPORTED.to_string())?;
    Ok(s.strip_prefix('\u{feff}').unwrap_or(&s).to_string())
}

fn validate_xml_node_budget(xml: &str) -> Result<(), String> {
    let mut reader = Reader::from_str(xml);
    reader.config_mut().trim_text(false);
    let mut count = 0usize;
    loop {
        match reader.read_event() {
            Ok(Event::Start(_)) | Ok(Event::Empty(_)) => {
                count += 1;
                if count > MAX_XML_NODES {
                    return Err(TOO_LARGE.into());
                }
            }
            Ok(Event::Eof) => return Ok(()),
            Err(_) => return Err(UNSUPPORTED.into()),
            _ => {}
        }
    }
}

fn posix_join_norm(folder: &str, target: &str) -> String {
    let combined = if target.starts_with('/') || folder.is_empty() {
        target.to_string()
    } else {
        format!("{folder}/{target}")
    };
    let mut parts: Vec<&str> = Vec::new();
    for seg in combined.split('/') {
        match seg {
            "" | "." => {}
            ".." => {
                parts.pop();
            }
            other => parts.push(other),
        }
    }
    parts.join("/")
}

fn decode_general_ref(name: &str) -> Option<String> {
    match name {
        "amp" => Some("&".into()),
        "lt" => Some("<".into()),
        "gt" => Some(">".into()),
        "quot" => Some("\"".into()),
        "apos" => Some("'".into()),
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
    }
}

fn parse_pages(
    archive: &mut ZipArchive<Cursor<&[u8]>>,
    main: &str,
    tag: &[u8],
) -> Result<Vec<(String, String)>, String> {
    let (folder, base) = main.rsplit_once('/').unwrap_or(("", main));
    let doc_xml = read_xml(archive, main)?;
    validate_xml_node_budget(&doc_xml)?;
    let rels_path = format!("{folder}/_rels/{base}.rels");
    let rels_xml = read_xml(archive, &rels_path)?;
    validate_xml_node_budget(&rels_xml)?;

    let mut paths: HashMap<String, String> = HashMap::new();
    let mut r_reader = Reader::from_str(&rels_xml);
    loop {
        match r_reader.read_event() {
            Ok(Event::Start(e)) | Ok(Event::Empty(e)) => {
                let mode = attr_val(&e, b"TargetMode");
                if mode.as_deref() == Some("External") {
                    continue;
                }
                if let (Some(id), Some(target)) = (attr_val(&e, b"Id"), attr_val(&e, b"Target")) {
                    paths.insert(id, posix_join_norm(folder, &target));
                }
            }
            Ok(Event::Eof) => break,
            Err(_) => return Err(UNSUPPORTED.into()),
            _ => {}
        }
    }

    let prefix = format!("{folder}/");
    let mut pages = Vec::new();
    let mut d_reader = Reader::from_str(&doc_xml);
    loop {
        match d_reader.read_event() {
            Ok(Event::Start(e)) | Ok(Event::Empty(e)) if local_name(e.name().as_ref()) == tag => {
                if let Some(key) = attr_prefixed_id(&e)
                    && let Some(path) = paths.get(&key)
                    && path.starts_with(&prefix)
                    && path.ends_with(".xml")
                {
                    let name = attr_val(&e, b"name").unwrap_or_default();
                    pages.push((path.clone(), name));
                }
            }
            Ok(Event::Eof) => break,
            Err(_) => return Err(UNSUPPORTED.into()),
            _ => {}
        }
    }
    Ok(pages)
}

fn parse_shared_strings(archive: &mut ZipArchive<Cursor<&[u8]>>) -> Result<Vec<String>, String> {
    if archive.by_name("xl/sharedStrings.xml").is_err() {
        return Ok(Vec::new());
    }
    let xml = read_xml(archive, "xl/sharedStrings.xml")?;
    validate_xml_node_budget(&xml)?;
    let mut out = Vec::new();
    let mut reader = Reader::from_str(&xml);
    reader.config_mut().trim_text(false);
    let mut in_si = false;
    let mut in_t = false;
    let mut current = String::new();
    loop {
        match reader.read_event() {
            Ok(Event::Start(e)) => {
                let qname = e.name();
                let name = local_name(qname.as_ref());
                if name == b"si" {
                    in_si = true;
                    current.clear();
                } else if in_si && name == b"t" {
                    in_t = true;
                }
            }
            Ok(Event::End(e)) => {
                let qname = e.name();
                let name = local_name(qname.as_ref());
                if name == b"t" {
                    in_t = false;
                } else if name == b"si" && in_si {
                    out.push(std::mem::take(&mut current));
                    in_si = false;
                    in_t = false;
                }
            }
            Ok(Event::Text(e)) if in_si && in_t => {
                if let Ok(t) = e.decode() {
                    current.push_str(&t);
                }
            }
            Ok(Event::CData(e)) if in_si && in_t => {
                if let Ok(t) = std::str::from_utf8(e.as_ref()) {
                    current.push_str(t);
                }
            }
            Ok(Event::GeneralRef(e)) if in_si && in_t => {
                if let Ok(r) = e.decode()
                    && let Some(d) = decode_general_ref(&r)
                {
                    current.push_str(&d);
                }
            }
            Ok(Event::Eof) => break,
            Err(_) => return Err(UNSUPPORTED.into()),
            _ => {}
        }
    }
    Ok(out)
}

fn col_from_ref(r: &str) -> Option<usize> {
    let letters: String = r
        .chars()
        .take_while(|c| c.is_ascii_uppercase())
        .take(3)
        .collect();
    if letters.is_empty() {
        return None;
    }
    let mut col = 0usize;
    for ch in letters.bytes() {
        col = col * 26 + (ch - b'A' + 1) as usize;
    }
    Some(col)
}

fn parse_sheet(archive: &mut ZipArchive<Cursor<&[u8]>>, path: &str) -> Result<Value, String> {
    let shared = parse_shared_strings(archive)?;
    let xml = read_xml(archive, path)?;
    validate_xml_node_budget(&xml)?;

    let mut rows: Vec<Vec<String>> = Vec::new();
    let mut truncated = false;
    let mut budget = MAX_SHEET_CHARS;

    let mut reader = Reader::from_str(&xml);
    reader.config_mut().trim_text(false);

    let mut in_row = false;
    let mut row_cells: Vec<String> = Vec::new();
    let mut in_cell = false;
    let mut cell_ref = String::new();
    let mut cell_type = String::new();
    let mut in_v = false;
    let mut in_t = false;
    let mut v_text = String::new();
    let mut t_text = String::new();

    loop {
        match reader.read_event() {
            Ok(Event::Start(e)) => {
                let qname = e.name();
                let name = local_name(qname.as_ref());
                if name == b"row" {
                    if rows.len() == MAX_ROWS || budget == 0 {
                        truncated = true;
                        break;
                    }
                    in_row = true;
                    row_cells.clear();
                } else if in_row && name == b"c" {
                    in_cell = true;
                    cell_ref = attr_val(&e, b"r").unwrap_or_default();
                    cell_type = attr_val(&e, b"t").unwrap_or_default();
                    v_text.clear();
                    t_text.clear();
                } else if in_cell && name == b"v" {
                    in_v = true;
                } else if in_cell && name == b"t" {
                    in_t = true;
                }
            }
            Ok(Event::End(e)) => {
                let qname = e.name();
                let name = local_name(qname.as_ref());
                if name == b"v" {
                    in_v = false;
                } else if name == b"t" {
                    in_t = false;
                } else if name == b"c" && in_cell {
                    in_cell = false;
                    in_v = false;
                    in_t = false;
                    let col = col_from_ref(&cell_ref).unwrap_or(row_cells.len() + 1);
                    if col > MAX_COLS {
                        truncated = true;
                        continue;
                    }
                    let mut value = match cell_type.as_str() {
                        "s" => {
                            if !v_text.is_empty() && v_text.bytes().all(|b| b.is_ascii_digit()) {
                                v_text
                                    .parse::<usize>()
                                    .ok()
                                    .and_then(|i| shared.get(i))
                                    .cloned()
                                    .unwrap_or_default()
                            } else {
                                String::new()
                            }
                        }
                        "inlineStr" => t_text.clone(),
                        "b" => if v_text == "1" { "TRUE" } else { "FALSE" }.to_string(),
                        _ => v_text.clone(),
                    };
                    let char_len = value.chars().count();
                    if char_len > budget {
                        truncated = true;
                        value = value.chars().take(budget).collect();
                        budget = 0;
                    } else {
                        budget -= char_len;
                    }
                    if row_cells.len() < col {
                        row_cells.resize(col, String::new());
                    }
                    row_cells[col - 1] = value;
                    if budget == 0 {
                        truncated = true;
                        if !row_cells.is_empty() {
                            rows.push(std::mem::take(&mut row_cells));
                        }
                        break;
                    }
                } else if name == b"row" && in_row {
                    in_row = false;
                    if !row_cells.is_empty() {
                        rows.push(std::mem::take(&mut row_cells));
                    }
                }
            }
            Ok(Event::Text(e)) if in_cell => {
                if let Ok(t) = e.decode() {
                    if in_v {
                        v_text.push_str(&t);
                    }
                    if in_t {
                        t_text.push_str(&t);
                    }
                }
            }
            Ok(Event::CData(e)) if in_cell => {
                if let Ok(t) = std::str::from_utf8(e.as_ref()) {
                    if in_v {
                        v_text.push_str(t);
                    }
                    if in_t {
                        t_text.push_str(t);
                    }
                }
            }
            Ok(Event::GeneralRef(e)) if in_cell => {
                if let Ok(r) = e.decode()
                    && let Some(d) = decode_general_ref(&r)
                {
                    if in_v {
                        v_text.push_str(&d);
                    }
                    if in_t {
                        t_text.push_str(&d);
                    }
                }
            }
            Ok(Event::Eof) => break,
            Err(_) => return Err(UNSUPPORTED.into()),
            _ => {}
        }
    }

    Ok(json!({
        "kind": "table",
        "rows": rows,
        "truncated": truncated,
    }))
}

fn parse_text_doc(xml: &str) -> Result<Value, String> {
    validate_xml_node_budget(xml)?;
    let mut reader = Reader::from_str(xml);
    reader.config_mut().trim_text(false);
    let mut out = String::new();
    let mut in_t = false;
    loop {
        match reader.read_event() {
            Ok(Event::Start(e)) => {
                let qname = e.name();
                let name = local_name(qname.as_ref());
                if name == b"p" {
                    out.push_str("\n\n");
                } else if name == b"t" {
                    in_t = true;
                }
            }
            Ok(Event::Empty(e)) => {
                if local_name(e.name().as_ref()) == b"p" {
                    out.push_str("\n\n");
                }
            }
            Ok(Event::End(e)) => {
                if local_name(e.name().as_ref()) == b"t" {
                    in_t = false;
                }
            }
            Ok(Event::Text(e)) if in_t => {
                if let Ok(t) = e.decode() {
                    out.push_str(&t);
                }
            }
            Ok(Event::CData(e)) if in_t => {
                if let Ok(t) = std::str::from_utf8(e.as_ref()) {
                    out.push_str(t);
                }
            }
            Ok(Event::GeneralRef(e)) if in_t => {
                if let Ok(r) = e.decode()
                    && let Some(d) = decode_general_ref(&r)
                {
                    out.push_str(&d);
                }
            }
            Ok(Event::Eof) => break,
            Err(_) => return Err(UNSUPPORTED.into()),
            _ => {}
        }
    }
    let trimmed = out.trim();
    let char_count = trimmed.chars().count();
    let truncated = char_count > MAX_TEXT_CHARS;
    let text: String = if truncated {
        trimmed.chars().take(MAX_TEXT_CHARS).collect()
    } else {
        trimmed.to_string()
    };
    Ok(json!({
        "kind": "text",
        "text": text,
        "truncated": truncated,
    }))
}

pub(super) fn document_page(ext: &str, data: &[u8], page: usize) -> Result<Value, String> {
    let mut archive = ZipArchive::new(Cursor::new(data)).map_err(|_| UNSUPPORTED.to_string())?;
    if archive.len() > MAX_ENTRIES {
        return Err(TOO_LARGE.into());
    }
    let pages = match ext {
        "docx" => vec![("word/document.xml".to_string(), String::new())],
        "xlsx" => parse_pages(&mut archive, "xl/workbook.xml", b"sheet")?,
        "pptx" => parse_pages(&mut archive, "ppt/presentation.xml", b"sldId")?,
        _ => return Err(UNSUPPORTED.into()),
    };
    if page == 0 || page > pages.len() {
        return Err(UNSUPPORTED.into());
    }
    let (path, name) = &pages[page - 1];
    let mut result = if ext == "xlsx" {
        parse_sheet(&mut archive, path)?
    } else {
        let xml = read_xml(&mut archive, path)?;
        parse_text_doc(&xml)?
    };
    let obj = result.as_object_mut().unwrap();
    obj.insert("pages".into(), json!(pages.len()));
    obj.insert("title".into(), json!(name));
    obj.insert("office".into(), json!(true));
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;
    use zip::write::SimpleFileOptions;

    fn make_zip(files: &[(&str, &str)]) -> Vec<u8> {
        let mut buf = Cursor::new(Vec::new());
        {
            let mut z = zip::ZipWriter::new(&mut buf);
            let opts = SimpleFileOptions::default().compression_method(CompressionMethod::Deflated);
            for (name, content) in files {
                z.start_file(*name, opts).unwrap();
                z.write_all(content.as_bytes()).unwrap();
            }
            z.finish().unwrap();
        }
        buf.into_inner()
    }

    #[test]
    fn reads_docx_xlsx_pptx_and_rejects_entities() {
        let docx = make_zip(&[(
            "word/document.xml",
            "<body><p><r><t>文档</t></r></p></body>",
        )]);
        assert_eq!(document_page("docx", &docx, 1).unwrap()["text"], "文档");

        let bad_docx = make_zip(&[("word/document.xml", "<!DOCTYPE body><body/>")]);
        assert!(document_page("docx", &bad_docx, 1).is_err());

        let xlsx = make_zip(&[
            (
                "xl/workbook.xml",
                r#"<book xmlns:r="urn:r"><sheet name="销售" r:id="a"/></book>"#,
            ),
            (
                "xl/_rels/workbook.xml.rels",
                r#"<rels><r Id="a" Target="/xl/worksheets/sheet3.xml"/></rels>"#,
            ),
            ("xl/sharedStrings.xml", "<sst><si><t>上海</t></si></sst>"),
            (
                "xl/worksheets/sheet3.xml",
                r#"<s><row><c r="A1" t="s"><v>0</v></c><c r="C1"><v>8</v></c></row></s>"#,
            ),
        ]);
        let book = document_page("xlsx", &xlsx, 1).unwrap();
        assert_eq!(book["title"], "销售");
        assert_eq!(book["rows"], json!([["上海", "", "8"]]));

        let pptx = make_zip(&[
            (
                "ppt/presentation.xml",
                r#"<p xmlns:r="urn:r"><sldId r:id="b" id="256"/><sldId r:id="a" id="257"/></p>"#,
            ),
            (
                "ppt/_rels/presentation.xml.rels",
                r#"<r><s Id="a" Target="slides/1.xml"/><s Id="b" Target="slides/2.xml"/></r>"#,
            ),
            ("ppt/slides/1.xml", "<p><r><t>第二页</t></r></p>"),
        ]);
        let slide = document_page("pptx", &pptx, 2).unwrap();
        assert_eq!(slide["text"], "第二页");
        assert_eq!(slide["pages"], 2);
    }
}
