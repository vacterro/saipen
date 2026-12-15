//! What the operator said: every prompt that is not `cc`, kept verbatim in
//! `.saipen0/said.jsonl` on this machine (never committed), so an ordinary
//! instruction survives a session that dies before the model records it.
//! Nothing here becomes a goal by itself and nothing is shown per prompt:
//! only a bare `cc` reads it back, bounded, and the model judges what is a
//! task, a constraint or just a question.
//!
//! Lines are JSON: `{"t","s","text"}` for a message, `{"t","goal","event"}`
//! when a goal is set or closed. Those marks cut the log into stretches: an
//! open goal is shown the stretch before it was set (where its task was
//! usually given) and everything since; with no goal open, what came after
//! the last goal ended. Known key formats are masked before anything is
//! written; the file is cut from the front when it grows past `MAX_FILE`.

use crate::json;
use crate::store::{self, Doc, Store};

pub const FILE: &str = "said.jsonl";
const MAX_FILE: usize = 256 * 1024;
const MAX_MESSAGE: usize = 64 * 1024;
/// What one `cc` shows at most; older messages are named, not shown.
const SHOW: usize = 32 * 1024;

pub struct Said {
    pub t: String,
    pub text: String,
}

/// Keep one prompt. Callers hold the store lock.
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

/// A goal was set or closed. Callers hold the store lock.
pub fn mark(st: &Store, gid: &str, event: &str) {
    let line = format!(
        "{{\"t\":{},\"goal\":{},\"event\":{}}}\n",
        json::esc(&store::now_utc()),
        json::esc(gid),
        json::esc(event)
    );
    let _ = append(st, &line);
}

fn append(st: &Store, line: &str) -> Result<(), String> {
    // Older stores were created before this file existed: keep it out of Git.
    let ignore = st.read(".gitignore").unwrap_or_default();
    if !ignore.lines().any(|l| l.trim() == FILE) {
        let sep = if ignore.is_empty() || ignore.ends_with('\n') { "" } else { "\n" };
        st.append(".gitignore", &format!("{}{}\n", sep, FILE)).map_err(|e| e.to_string())?;
    }
    st.append(FILE, line).map_err(|e| e.to_string())?;
    let size = std::fs::metadata(st.path(FILE)).map(|m| m.len() as usize).unwrap_or(0);
    if size > MAX_FILE {
        let all = st.read(FILE).unwrap_or_default();
        let mut keep = all.as_str();
        while keep.len() > MAX_FILE * 3 / 4 {
            keep = keep.split_once('\n').map(|(_, rest)| rest).unwrap_or("");
        }
        st.write(FILE, keep).map_err(|e| e.to_string())?;
    }
    Ok(())
}

enum Line {
    Message(Said),
    Mark { goal: String, event: String },
}

fn lines(st: &Store) -> Vec<Line> {
    let mut out = Vec::new();
    for l in st.read(FILE).unwrap_or_default().lines() {
        let Ok(j) = json::parse(l) else { continue };
        let t = j.str_of("t").unwrap_or("").to_string();
        match (j.str_of("text"), j.str_of("event")) {
            (Some(text), _) => out.push(Line::Message(Said { t, text: text.to_string() })),
            (None, Some(event)) => {
                out.push(Line::Mark { goal: j.str_of("goal").unwrap_or("").to_string(), event: event.to_string() })
            }
            _ => {}
        }
    }
    out
}

/// The messages a bare `cc` shows for `goal` (the current goal, open or not).
pub fn for_cc(st: &Store, goal: Option<&Doc>) -> Vec<Said> {
    let all = lines(st);
    let is_mark = |l: &Line| matches!(l, Line::Mark { .. });
    let open = goal.filter(|g| crate::goal::is_open(g) || g.get("status") == Some("blocked"));
    let start = match open {
        Some(g) => {
            let gid = crate::goal::id(g);
            let set = all.iter().rposition(|l| matches!(l, Line::Mark { goal, event } if *goal == gid && event == "set"));
            match set {
                // The stretch before the goal was set, and all since.
                Some(k) => all[..k].iter().rposition(is_mark).map(|i| i + 1).unwrap_or(0),
                // Set before this log existed (or cut from it): by time.
                None => {
                    let since = g.get("created").unwrap_or("");
                    all.iter().position(|l| matches!(l, Line::Message(m) if m.t.as_str() >= since)).unwrap_or(all.len())
                }
            }
        }
        None => match all.iter().rposition(is_mark) {
            Some(i) => i + 1,
            None => {
                // No mark yet: after the last goal closed, if one did.
                let since = goal.and_then(|g| g.get("closed")).unwrap_or("");
                all.iter().position(|l| matches!(l, Line::Message(m) if m.t.as_str() >= since)).unwrap_or(all.len())
            }
        },
    };
    all.into_iter()
        .skip(start)
        .filter_map(|l| match l {
            Line::Message(m) => Some(m),
            Line::Mark { .. } => None,
        })
        .collect()
}

/// The messages, oldest first, newest kept when they exceed `SHOW`.
pub fn render(msgs: &[Said]) -> String {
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
    if omitted > 0 {
        o.push_str(&format!("({} earlier message(s) not shown: .saipen0/{})\n", omitted, FILE));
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
