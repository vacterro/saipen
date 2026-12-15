//! Project memory: one markdown file per entry under `.saipen0/memory/`.
//!
//! An entry carries a title, a kind, a status (`fact`, `hypothesis` or
//! `stale`), tags and a body. The session brief shows only an index of
//! titles; bodies are pulled on demand with `recall`, so memory can grow
//! without growing every session's context.

use crate::store::{self, Doc, Store};
use std::fs;

pub const STATUSES: [&str; 3] = ["fact", "hypothesis", "stale"];

#[derive(Clone)]
pub struct Entry {
    pub id: String,
    pub doc: Doc,
}

impl Entry {
    pub fn title(&self) -> &str {
        self.doc.get("title").unwrap_or(&self.id)
    }
    pub fn kind(&self) -> &str {
        self.doc.get("kind").unwrap_or("note")
    }
    pub fn status(&self) -> &str {
        self.doc.get("status").unwrap_or("fact")
    }
    pub fn tags(&self) -> Vec<String> {
        self.doc
            .get("tags")
            .unwrap_or("")
            .split(|c: char| c == ',' || c.is_whitespace())
            .filter(|t| !t.is_empty())
            .map(|t| t.to_lowercase())
            .collect()
    }
    pub fn updated(&self) -> &str {
        self.doc.get("updated").or(self.doc.get("created")).unwrap_or("")
    }
}

/// An id names exactly one file directly inside `.saipen0/memory/`: one
/// plain path component, no separators, no `.`/`..`, no drive or stream
/// syntax, no control characters. Checked before any path is built.
pub fn valid_id(id: &str) -> bool {
    !id.is_empty()
        && id.len() <= 128
        && id != "."
        && id != ".."
        && !id.starts_with('.')
        && !reserved(id)
        && !id.chars().any(|c| c.is_control() || matches!(c, '/' | '\\' | ':' | '*' | '?' | '"' | '<' | '>' | '|'))
}

/// Windows device names: `memory/con.md` would not be a file.
fn reserved(id: &str) -> bool {
    let l = id.to_ascii_lowercase();
    let stem = l.split('.').next().unwrap_or("");
    matches!(stem, "con" | "prn" | "aux" | "nul")
        || ((stem.starts_with("com") || stem.starts_with("lpt")) && stem.len() == 4 && stem.as_bytes()[3].is_ascii_digit())
}

fn entry_path(id: &str) -> Result<String, String> {
    if valid_id(id) {
        Ok(format!("memory/{}.md", id))
    } else {
        Err(format!("'{}' is not a memory id (ids are plain names, see `saipen recall`)", id))
    }
}

pub fn load_all(st: &Store) -> Vec<Entry> {
    let mut out = Vec::new();
    let Ok(rd) = fs::read_dir(st.path("memory")) else { return out };
    for e in rd.flatten() {
        // A symlink could point anywhere; memory is only real files here.
        if !e.file_type().map(|t| t.is_file()).unwrap_or(false) {
            continue;
        }
        let p = e.path();
        if p.extension().and_then(|x| x.to_str()) != Some("md") {
            continue;
        }
        let Some(id) = p.file_stem().and_then(|s| s.to_str()).map(|s| s.to_string()) else { continue };
        if !valid_id(&id) {
            continue;
        }
        if let Some(text) = store::read_text(&p) {
            out.push(Entry { id, doc: Doc::parse(&text) });
        }
    }
    out.sort_by(|a, b| b.updated().cmp(a.updated()).then(a.id.cmp(&b.id)));
    out
}

/// ASCII slug of a title; empty when the title has no ASCII letters/digits.
pub fn slug(title: &str) -> String {
    let mut s = String::new();
    for c in title.chars() {
        if c.is_ascii_alphanumeric() {
            s.push(c.to_ascii_lowercase());
        } else if !s.ends_with('-') && !s.is_empty() {
            s.push('-');
        }
    }
    let s = s.trim_matches('-');
    if s.len() <= 48 {
        return s.to_string();
    }
    // Cut at a word boundary, so an id never ends in half a word.
    let cut = s[..=48].rfind('-').filter(|&i| i >= 16).unwrap_or(48);
    s[..cut].trim_matches('-').to_string()
}

pub struct Remember<'a> {
    pub title: &'a str,
    pub body: &'a str,
    pub kind: Option<&'a str>,
    pub status: Option<&'a str>,
    pub tags: Option<&'a str>,
    pub id: Option<&'a str>,
}

/// Create an entry, or update the one with the same id/title. Returns
/// (id, created).
pub fn remember(st: &Store, r: Remember) -> Result<(String, bool), String> {
    if r.title.trim().is_empty() {
        return Err("title is empty".into());
    }
    if let Some(s) = r.status {
        if !STATUSES.contains(&s) {
            return Err(format!("status must be one of {:?}", STATUSES));
        }
    }
    let all = load_all(st);
    let existing = match r.id {
        Some(id) => all.iter().find(|e| e.id == id),
        None => all.iter().find(|e| e.title().eq_ignore_ascii_case(r.title.trim())),
    };
    let now = store::now_utc();
    let (id, mut doc, created) = match existing {
        Some(e) => (e.id.clone(), e.doc.clone(), false),
        None => {
            let base = match r.id {
                Some(id) => slug(id),
                None => slug(r.title),
            };
            let base = if base.is_empty() { format!("m{}", store::unix_now()) } else { base };
            let base = if reserved(&base) { format!("{}-note", base) } else { base };
            let mut id = base.clone();
            let mut n = 2;
            while st.path(&entry_path(&id)?).exists() {
                id = format!("{}-{}", base, n);
                n += 1;
            }
            let mut d = Doc::default();
            d.set("title", r.title.trim());
            d.set("kind", "note");
            d.set("status", "fact");
            d.set("tags", "");
            d.set("created", &now);
            (id, d, true)
        }
    };
    doc.set("title", r.title.trim());
    if let Some(k) = r.kind {
        doc.set("kind", k);
    }
    if let Some(s) = r.status {
        doc.set("status", s);
    }
    if let Some(t) = r.tags {
        doc.set("tags", t);
    }
    doc.set("updated", &now);
    if !r.body.trim().is_empty() || created {
        doc.body = r.body.trim().to_string();
    }
    st.write(&entry_path(&id)?, &doc.render()).map_err(|e| e.to_string())?;
    Ok((id, created))
}

pub fn set_status(st: &Store, id: &str, status: &str, note: Option<&str>) -> Result<(), String> {
    let rel = entry_path(id)?;
    if !load_all(st).iter().any(|e| e.id == id) {
        return Err(format!("no memory entry '{}'", id));
    }
    let text = st.read(&rel).ok_or_else(|| format!("no memory entry '{}'", id))?;
    let mut doc = Doc::parse(&text);
    doc.set("status", status);
    doc.set("updated", &store::now_utc());
    if let Some(n) = note {
        doc.set("note", n);
    }
    st.write(&rel, &doc.render()).map_err(|e| e.to_string())
}

fn words(s: &str) -> Vec<String> {
    s.split(|c: char| !c.is_alphanumeric())
        .filter(|w| w.chars().count() >= 2)
        .map(|w| w.to_lowercase())
        .collect()
}

/// Rank entries for a query. Title and tag hits weigh most; body hits count
/// with diminishing returns; prefix matches catch inflections ("deploy" vs
/// "deployment"). Stale entries are skipped unless `include_stale`.
pub fn recall(st: &Store, query: &str, include_stale: bool) -> Vec<(u32, Entry)> {
    let q = words(query);
    let mut scored = Vec::new();
    for e in load_all(st) {
        if e.status() == "stale" && !include_stale {
            continue;
        }
        let title = words(e.title());
        let tags = e.tags();
        let body = words(&e.doc.body);
        let id = e.id.to_lowercase();
        let mut score = 0u32;
        let mut matched = 0;
        for w in &q {
            let hit = |t: &String| t == w || (w.chars().count() >= 4 && (t.starts_with(w.as_str()) || w.starts_with(t.as_str()) && t.chars().count() >= 4));
            let mut s = 0;
            if title.iter().any(hit) || id.contains(w.as_str()) {
                s += 6;
            }
            if tags.iter().any(hit) {
                s += 4;
            }
            let b = body.iter().filter(|t| hit(t)).count() as u32;
            s += match b {
                0 => 0,
                1 => 2,
                2..=4 => 3,
                _ => 4,
            };
            if s > 0 {
                matched += 1;
            }
            score += s;
        }
        if score == 0 {
            continue;
        }
        // every query word matched -> strong bonus; fact beats hypothesis
        if matched == q.len() && q.len() > 1 {
            score += 5;
        }
        if e.status() == "fact" {
            score += 1;
        }
        scored.push((score, e));
    }
    scored.sort_by(|a, b| b.0.cmp(&a.0).then(b.1.updated().cmp(a.1.updated())));
    scored
}

/// One line per live entry for the brief, capped.
pub fn index_lines(st: &Store, cap: usize) -> (Vec<String>, usize) {
    let live: Vec<Entry> = load_all(st).into_iter().filter(|e| e.status() != "stale").collect();
    let total = live.len();
    let mut ordered: Vec<&Entry> = live.iter().filter(|e| e.status() == "fact").collect();
    ordered.extend(live.iter().filter(|e| e.status() != "fact"));
    let lines = ordered
        .iter()
        .take(cap)
        .map(|e| {
            let mark = if e.status() == "hypothesis" { " (unverified)" } else { "" };
            format!("- [{}] {}{} `{}`", e.kind(), e.title(), mark, e.id)
        })
        .collect();
    (lines, total)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn slugs() {
        assert_eq!(slug("Never use Set-Content!"), "never-use-set-content");
        assert_eq!(slug("Тест"), "");
        assert_eq!(slug("  a  b "), "a-b");
        assert!(valid_id("a-b") && valid_id("m1766000000") && valid_id("Some Note"));
        for bad in ["", ".", "..", "con", "NUL", "com1", "../x", "..\\x", "a/b", "C:x", ".hidden", "a\u{0}b", "x|y"] {
            assert!(!valid_id(bad), "{:?}", bad);
        }
        let long = slug("Never author files with Windows PowerShell Set-Content/Add-Content");
        assert_eq!(long, "never-author-files-with-windows-powershell-set");
        assert!(long.len() <= 48);
    }

    #[test]
    fn words_unicode() {
        assert_eq!(words("Kasutaja eelistab: vene keel, ä-täht"), vec!["kasutaja", "eelistab", "vene", "keel", "täht"]);
    }
}
