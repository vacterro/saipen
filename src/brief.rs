//! The session brief: the only text SAIPEN puts in front of a model.
//! Small on purpose. Memory bodies stay on disk until recalled.

use crate::check;
use crate::goal;
use crate::memory;
use crate::store::{self, Store};
use std::path::PathBuf;

pub const INSTRUCTION: &str = "\
You are an autonomous engineering agent supported by SAIPEN.
Achieve the authorized objective correctly and completely. Choose and adapt your own strategy.
Use relevant project memory. Preserve recoverable state. Respect authority, scope, security and project requirements.
Verify the result honestly. Continue while actionable work remains. Escalate only genuine external dependencies.
Do not fabricate completion or evidence.";

pub const TOOLS: &str = "\
SAIPEN commands (use when they help, never as ritual):
  saipen checkpoint --next \"...\" [--done \"...\"] [--note \"...\"]   keep the resume point current
  saipen remember \"<title>\" --body \"...\" [--kind K] [--hypothesis]  keep knowledge worth having next session
  saipen recall <words>          read memory bodies      saipen check [-- <cmd>]   run checks, record evidence
  saipen goal done [--evidence \"...\"]   saipen goal block \"<why>\"   saipen goal pause
User message \"cc\" (or \"сс\"): resume the goal and carry it to the end. \"cc <text>\": <text> is the new goal, carry it to the end.";

const MEMORY_CAP: usize = 40;

pub fn user_home() -> Option<PathBuf> {
    std::env::var_os("SAIPEN_HOME")
        .map(PathBuf::from)
        .or_else(|| std::env::var_os("USERPROFILE").or_else(|| std::env::var_os("HOME")).map(|h| PathBuf::from(h).join(".saipen0")))
}

/// Project style overrides the user's; absent both, no persona at all.
pub fn style(st: &Store) -> Option<(String, String)> {
    if let Some(t) = st.read("style.md") {
        return Some((".saipen0/style.md".into(), t));
    }
    let p = user_home()?.join("style.md");
    store::read_text(&p).map(|t| (p.display().to_string(), t))
}

pub fn render(st: &Store) -> String {
    let mut o = String::new();
    let name = st.root.file_name().map(|n| n.to_string_lossy().to_string()).unwrap_or_default();
    o.push_str(&format!("# SAIPEN {} | project {}\n\n", env!("CARGO_PKG_VERSION"), name));
    o.push_str(INSTRUCTION);
    o.push_str("\n\n");

    if let Some((_, text)) = style(st) {
        let body = store::Doc::parse(&text).body;
        o.push_str("## Voice\n");
        o.push_str(body.trim());
        o.push_str("\n\n");
    }

    match goal::load_goal(st) {
        None => o.push_str("## Goal\nnone. For work that spans sessions, record it: saipen goal set \"<objective>\" [--accept \"...\"]\n\n"),
        Some(g) => {
            let status = g.get("status").unwrap_or("?");
            let auto = if g.get("auto") == Some("off") { ", manual" } else { "" };
            o.push_str(&format!("## Goal ({}{}, set {})\n", status, auto, store::age(g.get("created").unwrap_or(""))));
            if let Some(b) = g.get("blocked") {
                o.push_str(&format!("BLOCKED: {}\n", b));
            }
            o.push_str(g.body.trim());
            o.push_str("\n\n");
            if status == "open" || status == "blocked" {
                let s = goal::load_state(st);
                o.push_str(&format!("## Checkpoint ({})\n", store::age(s.get("updated").unwrap_or(""))));
                let next = store::section(&s.body, "Next");
                o.push_str(&format!("Next: {}\n", if next.is_empty() { "(not recorded)" } else { next.as_str() }));
                for (name, keep) in [("Done", 6usize), ("Notes", 4)] {
                    let items = store::bullets(&store::section(&s.body, name));
                    if !items.is_empty() {
                        o.push_str(&format!("{}:\n", name));
                        for i in &items[items.len().saturating_sub(keep)..] {
                            o.push_str(&format!("- {}\n", i));
                        }
                    }
                }
                o.push('\n');
            }
        }
    }

    let (lines, total) = memory::index_lines(st, MEMORY_CAP);
    if total > 0 {
        o.push_str(&format!("## Memory ({} entries; bodies via `saipen recall <words>` or .saipen0/memory/<id>.md)\n", total));
        for l in &lines {
            o.push_str(l);
            o.push('\n');
        }
        if total > lines.len() {
            o.push_str(&format!("- ... {} more: use recall\n", total - lines.len()));
        }
        o.push('\n');
    }

    let configured = check::configured(st);
    let runs = check::runs(st);
    if !configured.is_empty() || !runs.is_empty() {
        o.push_str("## Checks\n");
        for c in &configured {
            let last = runs.iter().rev().find(|r| &r.cmd == c);
            match last {
                Some(r) => o.push_str(&format!("- {} -> {} {}\n", c, if r.exit == 0 { "PASS" } else { "FAIL" }, store::age(&r.ts))),
                None => o.push_str(&format!("- {} -> never run\n", c)),
            }
        }
        if configured.is_empty() {
            if let Some(r) = runs.last() {
                o.push_str(&format!("- last: {} -> {} {}\n", r.cmd, if r.exit == 0 { "PASS" } else { "FAIL" }, store::age(&r.ts)));
            }
        }
        o.push('\n');
    }
    o.push_str(TOOLS);
    o.push('\n');
    o
}
