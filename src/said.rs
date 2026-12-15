//! What the operator said: every prompt that is not `cc`, kept verbatim in a
//! journal on this machine, so an ordinary instruction survives a session
//! that dies before the model records it. Nothing here becomes a goal by
//! itself and nothing is shown per prompt: only a bare `cc` reads it back,
//! bounded, and the model judges what is a task, a constraint or a question.
//!
//! The journal lives in the user's SAIPEN home (`~/.saipen0/said/<hash of the
//! project root>.jsonl`), outside the project, so no commit, copy or archive
//! of the project carries it; only when no home is known, in the store, whose
//! `.gitignore` is then made to list it. It is keyed by this OS account, home
//! and project path: another account, another home or a moved project starts
//! a new journal (the old one stays where it was). Lines are JSON: `{"project"}` first, then `{"t","s","text"}`
//! for a message and `{"t","goal","event"}` when a goal is `set` or `closed`.
//! Those marks cut it into stretches: an open goal is shown the stretch
//! before it was set (where its task was usually given) and everything
//! since; with no goal open, what came after the last goal ended.
//!
//! Every write holds the journal's own lock (`<journal>.lock`) for the
//! append and the trim, never the store lock, so a message waits for no
//! other saipen work and no writer can replace the file under another's
//! append. A message counts as saved only once it is flushed to disk.
//!
//! Only what `cc` can still show is kept: every write drops the stretches
//! before it, so messages leave once their goal is closed or replaced, never
//! before. Past `HARD_CAP` the oldest kept messages go too, and a `cut` line
//! says how many, which `cc` reports. Known key formats are masked before
//! anything is written; that is a net for accidents, not secret protection.

use crate::brief;
use crate::json;
use crate::store::{self, Doc, Fnv, Store};
use std::io::Write;
use std::path::PathBuf;

pub const FILE: &str = "said.jsonl";
const LOCK_FILE: &str = "said.jsonl.lock";
const HARD_CAP: usize = 2 * 1024 * 1024;
const MAX_MESSAGE: usize = 64 * 1024;
/// What one `cc` shows at most; older messages are named, not shown.
const SHOW: usize = 32 * 1024;

pub struct Said {
    pub t: String,
    pub text: String,
}

/// The journal of `st` (see the module docs).
pub fn path(st: &Store) -> PathBuf {
    match brief::user_home() {
        Some(home) => {
            let root = std::fs::canonicalize(&st.root).unwrap_or_else(|_| st.root.clone());
            let mut h = Fnv::new();
            h.update(root.to_string_lossy().as_bytes());
            home.join("said").join(format!("{}.jsonl", h.hex()))
        }
        None => st.path(FILE),
    }
}

/// Keep one prompt; an error means it is not saved.
pub fn record(st: &Store, session: &str, prompt: &str) -> Result<(), String> {
    let text = prompt.trim();
    if text.is_empty() {
        return Ok(());
    }
    let mut text = redact(text);
    if text.len() > MAX_MESSAGE {
        let mut cut = MAX_MESSAGE;
        while !text.is_char_boundary(cut) {
            cut -= 1;
        }
        let dropped = text.len() - cut;
        text.truncate(cut);
        text.push_str(&format!("\n[... {} more bytes not kept]", dropped));
    }
    let session: String = session.chars().take(8).collect();
    let line = format!(
        "{{\"t\":{},\"s\":{},\"text\":{}}}\n",
        json::esc(&store::now_utc()),
        json::esc(&session),
        json::esc(&text)
    );
    append(st, &line)
}

/// A goal was set or closed.
pub fn mark(st: &Store, gid: &str, event: &str) -> Result<(), String> {
    let line = format!(
        "{{\"t\":{},\"goal\":{},\"event\":{}}}\n",
        json::esc(&store::now_utc()),
        json::esc(gid),
        json::esc(event)
    );
    append(st, &line)
}

fn append(st: &Store, line: &str) -> Result<(), String> {
    let p = path(st);
    let fail = |e: std::io::Error| format!("{}: {}", p.display(), e);
    if let Some(d) = p.parent() {
        std::fs::create_dir_all(d).map_err(fail)?;
    }
    let mut lock_name = p.clone().into_os_string();
    lock_name.push(".lock");
    let _lock = store::lock_file(std::path::Path::new(&lock_name))?;
    if p.parent() == Some(st.dir.as_path()) {
        ignored_in_store(st).map_err(fail)?;
    }
    let mut f = std::fs::OpenOptions::new().create(true).append(true).open(&p).map_err(fail)?;
    let head = if f.metadata().map(|m| m.len() == 0).unwrap_or(false) {
        format!("{{\"project\":{}}}\n", json::esc(&st.root.display().to_string()))
    } else {
        String::new()
    };
    f.write_all(format!("{}{}", head, line).as_bytes()).map_err(fail)?;
    f.sync_data().map_err(fail)?;
    drop(f);
    trim(st)
}

/// The store fallback must never reach a commit: stores made before the
/// journal existed lack its lines in `.gitignore`.
fn ignored_in_store(st: &Store) -> std::io::Result<()> {
    let have = st.read(".gitignore").unwrap_or_default();
    let missing: String = [FILE, LOCK_FILE]
        .iter()
        .filter(|n| !have.lines().any(|l| l.trim() == **n))
        .map(|n| format!("{}\n", n))
        .collect();
    if missing.is_empty() {
        return Ok(());
    }
    let sep = if have.is_empty() || have.ends_with('\n') { "" } else { "\n" };
    st.write(".gitignore", &format!("{}{}{}", have, sep, missing))
}

/// Drop what `cc` can no longer show, and past `HARD_CAP` the oldest kept
/// messages, leaving a `cut` line that counts them.
fn trim(st: &Store) -> Result<(), String> {
    let p = path(st);
    let all = store::read_text(&p).unwrap_or_default();
    let raw: Vec<&str> = all.lines().collect();
    let parsed: Vec<Option<Line>> = raw.iter().map(|l| parse(l)).collect();
    let goal = crate::goal::load_goal(st);
    let start = start_of(&parsed, goal.as_ref());
    let head = raw.first().filter(|l| l.starts_with("{\"project\"")).copied();
    let mut keep: Vec<&str> = raw.iter().enumerate().skip(start.max(head.is_some() as usize)).map(|(_, l)| *l).collect();
    let mut dropped = 0usize;
    let mut size: usize = keep.iter().map(|l| l.len() + 1).sum();
    let cut_line;
    if size > HARD_CAP {
        let mut earlier = 0;
        while size > HARD_CAP * 3 / 4 && !keep.is_empty() {
            let l = keep.remove(0);
            size -= l.len() + 1;
            match parse(l) {
                Some(Line::Message(_)) => dropped += 1,
                Some(Line::Cut(n)) => earlier += n,
                _ => {}
            }
        }
        dropped += earlier;
        cut_line = format!("{{\"t\":{},\"event\":\"cut\",\"dropped\":\"{}\"}}", json::esc(&store::now_utc()), dropped);
        keep.insert(0, &cut_line);
    }
    let changed = keep.len() + head.is_some() as usize != raw.len() || dropped > 0;
    if !changed {
        return Ok(());
    }
    let mut out = String::new();
    for l in head.into_iter().chain(keep) {
        out.push_str(l);
        out.push('\n');
    }
    store::write_atomic(&p, &out).map_err(|e| format!("{}: {}", p.display(), e))
}

enum Line {
    Message(Said),
    Mark { goal: String, event: String },
    Cut(usize),
}

fn parse(l: &str) -> Option<Line> {
    let j = json::parse(l).ok()?;
    let t = j.str_of("t").unwrap_or("").to_string();
    match (j.str_of("text"), j.str_of("event")) {
        (Some(text), _) => Some(Line::Message(Said { t, text: text.to_string() })),
        (None, Some("cut")) => Some(Line::Cut(j.str_of("dropped").and_then(|n| n.parse().ok()).unwrap_or(0))),
        (None, Some(event)) => Some(Line::Mark { goal: j.str_of("goal").unwrap_or("").to_string(), event: event.to_string() }),
        _ => None,
    }
}

/// Where the stretch a bare `cc` shows begins (see the module docs).
fn start_of(all: &[Option<Line>], goal: Option<&Doc>) -> usize {
    let is_mark = |l: &Option<Line>| matches!(l, Some(Line::Mark { .. }));
    let after_last_mark = |upto: usize| all[..upto].iter().rposition(is_mark).map(|i| i + 1).unwrap_or(0);
    let open = goal.filter(|g| crate::goal::is_open(g) || g.get("status") == Some("blocked"));
    match open {
        Some(g) => {
            let gid = crate::goal::id(g);
            match all.iter().rposition(|l| matches!(l, Some(Line::Mark { goal, event }) if *goal == gid && event == "set")) {
                Some(k) => after_last_mark(k),
                // Set before the journal existed: from the last boundary.
                None => after_last_mark(all.len()),
            }
        }
        None => after_last_mark(all.len()),
    }
}

/// The messages a bare `cc` shows for `goal` (the current goal, open or
/// not), and how many the hard cap dropped from that stretch.
pub fn for_cc(st: &Store, goal: Option<&Doc>) -> (Vec<Said>, usize) {
    let all: Vec<Option<Line>> = store::read_text(&path(st)).unwrap_or_default().lines().map(parse).collect();
    let start = start_of(&all, goal);
    let mut msgs = Vec::new();
    let mut dropped = 0;
    for l in all.into_iter().skip(start).flatten() {
        match l {
            Line::Message(m) => msgs.push(m),
            Line::Cut(n) => dropped += n,
            Line::Mark { .. } => {}
        }
    }
    (msgs, dropped)
}

/// The messages, oldest first, newest kept when they exceed `SHOW`.
pub fn render(msgs: &[Said], dropped: usize) -> String {
    let mut shown: Vec<String> = Vec::new();
    let mut size = 0;
    for m in msgs.iter().rev() {
        let block = format!("[{}]\n{}\n", m.t, m.text);
        if size + block.len() > SHOW && !shown.is_empty() {
            break;
        }
        size += block.len();
        shown.push(block);
    }
    let omitted = msgs.len() - shown.len();
    shown.reverse();
    let mut o = String::new();
    if dropped > 0 {
        o.push_str(&format!(
            "({} earlier message(s) of this stretch were dropped when the journal passed {} MB; ask the operator about them)\n",
            dropped,
            HARD_CAP / 1024 / 1024
        ));
    }
    if omitted > 0 {
        o.push_str(&format!("({} earlier message(s) not shown here; they are kept in the journal)\n", omitted));
    }
    o.push_str(&shown.join("\n"));
    o
}

/// Mask what looks like a credential: known key prefixes and private key
/// blocks. Anything else the operator types is kept as typed.
pub fn redact(text: &str) -> String {
    const PREFIXES: [&str; 13] =
        ["sk-", "sk_", "ghp_", "gho_", "ghs_", "ghu_", "github_pat_", "xoxb-", "xoxp-", "glpat-", "AKIA", "AIza", "hf_"];
    let mut out = String::with_capacity(text.len());
    let mut rest = text;
    // Private key blocks, whole; other blocks (certificates) stay.
    while let Some(i) = rest.find("-----BEGIN") {
        let block = &rest[i..];
        let Some(e) = block.find("-----END").and_then(|e| block[e + 8..].find("-----").map(|k| e + 8 + k + 5)) else { break };
        out.push_str(&mask_tokens(&rest[..i], &PREFIXES));
        if block[..e].contains("PRIVATE KEY") {
            out.push_str("[private key removed]");
        } else {
            out.push_str(&block[..e]);
        }
        rest = &block[e..];
    }
    out.push_str(&mask_tokens(rest, &PREFIXES));
    out
}

fn mask_tokens(text: &str, prefixes: &[&str]) -> String {
    let token = |c: char| c.is_ascii_alphanumeric() || c == '-' || c == '_';
    let mut out = String::with_capacity(text.len());
    let mut word = String::new();
    let flush = |word: &mut String, out: &mut String| {
        let key = word.len() >= 20
            && prefixes.iter().any(|p| word.starts_with(p))
            && word.chars().any(|c| c.is_ascii_digit())
            && word.chars().any(|c| c.is_ascii_alphabetic());
        out.push_str(if key { "[key removed]" } else { word });
        word.clear();
    };
    for c in text.chars() {
        if token(c) {
            word.push(c);
        } else {
            flush(&mut word, &mut out);
            out.push(c);
        }
    }
    flush(&mut word, &mut out);
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn keys_are_masked_words_are_not() {
        let r = redact("use key sk-fake0000test1111fake2222 and ghp_abcdefghij0123456789xyz please; skip-the-tests-for-now stays");
        assert!(!r.contains("fake0000") && !r.contains("ghp_abc"), "{}", r);
        assert!(r.contains("[key removed] and [key removed] please") && r.contains("skip-the-tests-for-now stays"), "{}", r);
        let pem = "before\n-----BEGIN OPENSSH PRIVATE KEY-----\nAAAAB3NzaC1\n-----END OPENSSH PRIVATE KEY-----\nafter";
        assert_eq!(redact(pem), "before\n[private key removed]\nafter");
        let cert = "-----BEGIN CERTIFICATE-----\nx\n-----END CERTIFICATE-----";
        assert_eq!(redact(cert), cert);
        let both = format!("{}\n{}", cert, pem.replace("before\n", "").replace("\nafter", ""));
        assert_eq!(redact(&both), format!("{}\n[private key removed]", cert));
        assert_eq!(redact("Переведи README, сохрани таблицы"), "Переведи README, сохрани таблицы");
    }
}
