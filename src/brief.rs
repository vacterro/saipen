//! The session brief: the only text SAIPEN puts in front of a model.
//! Small on purpose. Memory bodies stay on disk until recalled.

use crate::check;
use crate::goal;
use crate::inbox;
use crate::memory;
use crate::store::{self, Store};
use crate::task;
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
  saipen task add \"<title>\" [--do \"...\"] [--after T1] [--priority 1]   register work in parts that spans sessions
  saipen task start|show <id>   saipen task note <id> \"<progress>\"   saipen task block <id> \"<why>\"   saipen task done <id> --evidence \"...\"
User message \"cc\" (or \"сс\", \"/goal cc\", \"cc all\"): resume the goal and carry it to the end, until done and clean. \"cc <text>\": <text> is the new goal, carry it to the end.
Continuation lasts while this host session runs; after a restart, \"cc\" resumes from the checkpoint.";

const MEMORY_CAP: usize = 40;
/// Objective characters shown in the brief; the rest stays one command away.
/// Hosts cut oversized hook context, so the brief must stay small.
const OBJECTIVE_CAP: usize = 6000;

/// How a model should invoke *this* binary. Plain `saipen` only when the
/// first `saipen` on PATH is this very file: on a machine that still runs
/// 8.x, `saipen` on PATH is the old generation and must not be called.
pub fn exe() -> String {
    let Ok(me) = std::env::current_exe() else { return "saipen".into() };
    let me_c = std::fs::canonicalize(&me).unwrap_or(me.clone());
    let names: &[&str] = if cfg!(windows) { &["saipen.exe", "saipen.cmd", "saipen.bat", "saipen"] } else { &["saipen"] };
    if let Some(path) = std::env::var_os("PATH") {
        'dirs: for dir in std::env::split_paths(&path) {
            for n in names {
                let cand = dir.join(n);
                if cand.is_file() {
                    if std::fs::canonicalize(&cand).map(|c| c == me_c).unwrap_or(false) {
                        return "saipen".into();
                    }
                    break 'dirs;
                }
            }
        }
    }
    let p = me.display().to_string().replace('\\', "/");
    if p.contains(' ') { format!("\"{}\"", p) } else { p }
}

/// Put the right executable into a static command template. Only for
/// SAIPEN's own text, never for user content.
pub fn with_exe(template: &str) -> String {
    let e = exe();
    if e == "saipen" { template.to_string() } else { template.replace("saipen ", &format!("{} ", e)) }
}

/// Per-user SAIPEN 0.x directory: `SAIPEN0_HOME`, else `~/.saipen0`. Not
/// `SAIPEN_HOME`: that variable belongs to the 8.x generation.
pub fn user_home() -> Option<PathBuf> {
    std::env::var_os("SAIPEN0_HOME")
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
    o.push_str(&format!("# SAIPEN {} | project {}\n", env!("CARGO_PKG_VERSION"), name));
    let e = exe();
    if e != "saipen" {
        o.push_str(&format!("Run SAIPEN as {} (a `saipen` on PATH may be another generation; do not use it).\n", e));
    }
    o.push('\n');
    o.push_str(INSTRUCTION);
    o.push_str("\n\n");

    if let Some((_, text)) = style(st) {
        let d = store::Doc::parse(&text);
        o.push_str("## Voice (chat prose only)\n");
        o.push_str(d.body.trim());
        o.push('\n');
        if let Some(l) = d.get("reply_language").filter(|l| !l.is_empty() && *l != "auto") {
            o.push_str(&format!("Reply language: {}, whatever language the user writes in, unless the user asks otherwise.\n", l));
        }
        if let Some(n) = d.get("max_lines").and_then(|n| n.parse::<u32>().ok()) {
            o.push_str(&format!("Chat prose: at most {} lines unless the user asks for depth.\n", n));
        }
        o.push_str("The voice never changes code, commands, file contents, JSON, evidence or explicit user instructions.\n\n");
    }

    // One read of the goal for the whole brief: the checkpoint and the
    // command lines below all belong to this very goal.
    let current = goal::load_goal(st);
    match &current {
        None => o.push_str(&with_exe("## Goal\nnone. For work that spans sessions, record it: saipen goal set \"<objective>\" [--accept \"...\"]\n\n")),
        Some(g) => {
            let status = g.get("status").unwrap_or("?");
            let auto = if g.get("auto") == Some("off") { ", manual" } else { "" };
            o.push_str(&format!("## Goal ({}{}, set {}, id {})\n", status, auto, store::age(g.get("created").unwrap_or("")), goal::id(g)));
            if let Some(b) = g.get("blocked") {
                o.push_str(&format!("BLOCKED: {}\n", b));
            }
            let obj = goal::objective(g);
            if obj.len() > OBJECTIVE_CAP {
                let mut cut = OBJECTIVE_CAP;
                while !obj.is_char_boundary(cut) {
                    cut -= 1;
                }
                let cut = obj[..cut].rfind('\n').filter(|&i| i > OBJECTIVE_CAP / 2).unwrap_or(cut);
                o.push_str(&obj[..cut]);
                o.push_str(&format!(
                    "\n[... objective continues: {} more characters. Read all of it before acting: {}]\n",
                    obj[cut..].chars().count(),
                    with_exe("saipen goal")
                ));
            } else {
                o.push_str(&obj);
                o.push('\n');
            }
            for (label, items) in [("Constraints", goal::constraints(g)), ("Acceptance", goal::acceptance(g))] {
                if !items.is_empty() {
                    o.push_str(&format!("{}:\n", label));
                    for i in items {
                        o.push_str(&format!("- {}\n", i.replace('\n', "\n  ")));
                    }
                }
            }
            o.push('\n');
            if status == "open" || status == "blocked" {
                let s = goal::load_state_of(st, Some(g));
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

    let all = task::load_all(st);
    let open = task::summary(&all);
    if !open.is_empty() {
        let n = all.iter().filter(|t| t.status() != "done").count();
        o.push_str(&format!("## Tasks ({} not done of {}, in working order; one in full: `{}`)\n", n, all.len(), with_exe("saipen task show <id>")));
        for l in &open {
            o.push_str(&format!("- {}\n", l));
        }
        o.push('\n');
    }

    o.push_str(&inbox::brief_section(&st.root, with_exe));

    let (lines, total) = memory::index_lines(st, MEMORY_CAP);
    if total > 0 {
        o.push_str(&format!("## Memory ({} entries; bodies via `{}` or .saipen0/memory/<id>.md)\n", total, with_exe("saipen recall <words>")));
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
        // The tree is only fingerprinted when there is a run to judge (it
        // costs a few git calls).
        let fp = if runs.is_empty() { Err(String::new()) } else { check::fingerprint(&st.root) };
        let state = |r: &check::Run| -> String {
            let verdict = if r.exit == 0 { "PASS" } else { "FAIL" };
            match &fp {
                Ok(f) if *f == r.fingerprint => format!("{} on the current tree, {}", verdict, store::age(&r.ts)),
                Ok(_) => format!("{} {}, not current: {}", verdict, store::age(&r.ts), check::why_not_current(&r.fingerprint, &r.ts)),
                Err(e) => format!("{} {}; current tree cannot be fingerprinted ({})", verdict, store::age(&r.ts), e),
            }
        };
        o.push_str("## Checks\n");
        for c in &configured {
            match runs.iter().rev().find(|r| &r.cmd == c) {
                Some(r) => o.push_str(&format!("- {} -> {}\n", c, state(r))),
                None => o.push_str(&format!("- {} -> never run\n", c)),
            }
        }
        if configured.is_empty() {
            if let Some(r) = runs.last() {
                o.push_str(&format!("- last: {} -> {}\n", r.cmd, state(r)));
            }
        }
        o.push('\n');
    }
    // Writes name the goal they belong to, so a late one is refused once
    // another goal has replaced it.
    let tools = match current.as_ref().filter(|g| goal::is_open(g) || g.get("status") == Some("blocked")) {
        Some(g) => goal::bind(TOOLS, &goal::id(g)),
        None => TOOLS.to_string(),
    };
    o.push_str(&with_exe(&tools));
    o.push('\n');
    o
}
