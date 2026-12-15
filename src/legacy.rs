//! Read-only import from a SAIPEN 8.x `.saipen/` directory.
//!
//! Knowledge is copied as *candidates* into `.saipen0/import/legacy/`; the
//! legacy directory is never written. Deciding what is still true and worth
//! keeping is judgement, so it belongs to the model: promote the good parts
//! with `saipen remember`, then delete the import folder.

use crate::store::{self, Store};
use std::fs;
use std::path::{Path, PathBuf};

const MAX_FILE: u64 = 256 * 1024;
const MAX_TOTAL: u64 = 8 * 1024 * 1024;

pub struct Report {
    pub dest: PathBuf,
    pub files: Vec<(String, u64)>,
    pub skipped: Vec<String>,
}

pub fn import(st: &Store, from: &Path) -> Result<Report, String> {
    if !from.join("STATE.md").is_file() && !from.join("KNOWLEDGE").is_dir() {
        return Err(format!("{} does not look like a SAIPEN 8.x .saipen directory", from.display()));
    }
    let dest = st.path("import/legacy");
    fs::create_dir_all(&dest).map_err(|e| e.to_string())?;
    let mut rep = Report { dest: dest.clone(), files: Vec::new(), skipped: Vec::new() };
    let mut total = 0u64;

    // Durable knowledge: KNOWLEDGE/**/*.md, user/persona notes, decisions.
    let mut sources: Vec<PathBuf> = Vec::new();
    collect_md(&from.join("KNOWLEDGE"), &mut sources, 0);
    for name in ["USERPERSON.md", "DECISIONS.md", "decisions.md", "ARCHITECTURE.md", "CONVENTIONS.md"] {
        let p = from.join(name);
        if p.is_file() {
            sources.push(p);
        }
    }
    for src in sources {
        let rel = src.strip_prefix(from).unwrap_or(&src).to_string_lossy().replace('\\', "/");
        let size = fs::metadata(&src).map(|m| m.len()).unwrap_or(0);
        if size > MAX_FILE || total + size > MAX_TOTAL {
            rep.skipped.push(format!("{} ({} bytes, over limit)", rel, size));
            continue;
        }
        let Some(text) = store::read_text(&src) else { continue };
        let target = dest.join(rel.replace('/', "__"));
        store::write_atomic(&target, &text).map_err(|e| e.to_string())?;
        total += size;
        rep.files.push((rel, size));
    }

    // Unfinished work: open rows of BOARD.md, titles only.
    if let Some(board) = store::read_text(&from.join("BOARD.md")) {
        let mut open = String::new();
        let mut section = String::new();
        for line in board.lines() {
            if let Some(h) = line.strip_prefix("## ") {
                section = h.trim().to_uppercase();
                continue;
            }
            let live = ["TODO", "DOING", "BLOCKED"].iter().any(|s| section.starts_with(s));
            let row = line.trim_start();
            if live && (row.starts_with("- ") || row.starts_with("| T-") || row.starts_with("|T-")) {
                let short: String = row.chars().take(240).collect();
                open.push_str(&format!("[{}] {}\n", section, short));
            }
        }
        if !open.is_empty() {
            store::write_atomic(&dest.join("open-work.md"), &format!("# Open legacy work (BOARD.md TODO/DOING/BLOCKED)\n\n{}", open))
                .map_err(|e| e.to_string())?;
            rep.files.push(("BOARD.md -> open-work.md".into(), open.len() as u64));
        }
    }

    // Last checkpoint, for orientation only.
    if let Some(state) = store::read_text(&from.join("STATE.md")) {
        let head: String = state.lines().take(60).collect::<Vec<_>>().join("\n");
        store::write_atomic(&dest.join("last-state.md"), &format!("# Legacy STATE.md (first 60 lines)\n\n{}\n", head))
            .map_err(|e| e.to_string())?;
        rep.files.push(("STATE.md -> last-state.md".into(), head.len() as u64));
    }

    let mut idx = format!(
        "# Legacy import candidates\n\nSource: {}\nImported: {}\n\n\
         These are copies, not memory. Read them, keep what is still true and useful:\n\
         `saipen remember \"<title>\" --body \"...\" --kind <decision|convention|defect|preference|architecture>`\n\
         (add --hypothesis when you could not re-verify it). Skip protocol procedure,\n\
         receipts and historical bookkeeping. Delete this folder when done.\n\n",
        from.display(),
        store::now_utc()
    );
    for (f, n) in &rep.files {
        idx.push_str(&format!("- {} ({} bytes)\n", f, n));
    }
    for s in &rep.skipped {
        idx.push_str(&format!("- SKIPPED {}\n", s));
    }
    store::write_atomic(&dest.join("INDEX.md"), &idx).map_err(|e| e.to_string())?;
    Ok(rep)
}

fn collect_md(dir: &Path, out: &mut Vec<PathBuf>, depth: usize) {
    if depth > 4 {
        return;
    }
    let Ok(rd) = fs::read_dir(dir) else { return };
    let mut entries: Vec<_> = rd.flatten().collect();
    entries.sort_by_key(|e| e.file_name());
    for e in entries {
        let p = e.path();
        if p.is_dir() {
            collect_md(&p, out, depth + 1);
        } else if p.extension().and_then(|x| x.to_str()) == Some("md") {
            out.push(p);
        }
    }
}
