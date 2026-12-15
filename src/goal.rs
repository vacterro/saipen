//! The goal (what the user authorized) and the checkpoint (where the work
//! stands). One active goal; finished or replaced goals move to history.md.

use crate::check;
use crate::store::{self, Doc, Store};

pub const GOAL: &str = "goal.md";
pub const STATE: &str = "state.md";
pub const HISTORY: &str = "history.md";
const KEEP_DONE: usize = 12;
const KEEP_NOTES: usize = 8;

pub fn load_goal(st: &Store) -> Option<Doc> {
    st.read(GOAL).map(|t| Doc::parse(&t)).filter(|d| d.get("status").is_some())
}

pub fn load_state(st: &Store) -> Doc {
    st.read(STATE).map(|t| Doc::parse(&t)).unwrap_or_default()
}

pub fn is_open(g: &Doc) -> bool {
    g.get("status") == Some("open")
}

pub fn objective(g: &Doc) -> String {
    store::section(&g.body, "Objective")
}

fn headline(g: &Doc) -> String {
    let o = objective(g);
    let first = o.lines().next().unwrap_or("").trim();
    if first.chars().count() > 100 {
        first.chars().take(97).collect::<String>() + "..."
    } else {
        first.to_string()
    }
}

fn list(items: &[String]) -> String {
    items.iter().map(|s| format!("- {}", store::one_line(s))).collect::<Vec<_>>().join("\n")
}

pub fn set(st: &Store, text: &str, constraints: &[String], accept: &[String], manual: bool) -> Result<Option<String>, String> {
    if text.trim().is_empty() {
        return Err("goal text is empty".into());
    }
    let mut replaced = None;
    if let Some(old) = load_goal(st) {
        if is_open(&old) || old.get("status") == Some("blocked") {
            archive(st, &old, "REPLACED", "superseded by a new goal")?;
            replaced = Some(headline(&old));
        }
    }
    let now = store::now_utc();
    let mut g = Doc::default();
    g.set("status", "open");
    g.set("auto", if manual { "off" } else { "on" });
    g.set("created", &now);
    g.set("updated", &now);
    let mut body = format!("## Objective\n{}\n", text.trim());
    if !constraints.is_empty() {
        body.push_str(&format!("\n## Constraints\n{}\n", list(constraints)));
    }
    if !accept.is_empty() {
        body.push_str(&format!("\n## Acceptance\n{}\n", list(accept)));
    }
    g.body = body;
    st.write(GOAL, &g.render()).map_err(|e| e.to_string())?;
    // fresh goal, fresh checkpoint
    let mut s = Doc::default();
    s.set("updated", &now);
    s.body = "## Next\nstart: understand the objective and the current code\n".into();
    st.write(STATE, &s.render()).map_err(|e| e.to_string())?;
    let _ = std::fs::remove_file(st.path(crate::hook::GUARD));
    Ok(replaced)
}

pub fn set_flag(st: &Store, status: Option<&str>, auto: Option<&str>, reason: Option<&str>) -> Result<(), String> {
    let mut g = load_goal(st).ok_or("no goal set")?;
    if let Some(s) = status {
        g.set("status", s);
    }
    if let Some(a) = auto {
        g.set("auto", a);
    }
    match reason {
        Some(r) => g.set("blocked", r),
        None => g.meta.retain(|(k, _)| k != "blocked"),
    }
    g.set("updated", &store::now_utc());
    st.write(GOAL, &g.render()).map_err(|e| e.to_string())
}

fn archive(st: &Store, g: &Doc, outcome: &str, evidence: &str) -> Result<(), String> {
    let mut block = format!("\n## {} {}: {}\n", store::now_utc(), outcome, headline(g));
    block.push_str(&format!("created: {}\n", g.get("created").unwrap_or("?")));
    if !evidence.is_empty() {
        block.push_str(&format!("evidence: {}\n", evidence));
    }
    let done = store::bullets(&store::section(&load_state(st).body, "Done"));
    if !done.is_empty() {
        block.push_str("done:\n");
        block.push_str(&list(&done));
        block.push('\n');
    }
    if st.read(HISTORY).is_none() {
        st.append(HISTORY, "# Goal history\n").map_err(|e| e.to_string())?;
    }
    st.append(HISTORY, &block).map_err(|e| e.to_string())
}

pub struct Checkpoint<'a> {
    pub next: Option<&'a str>,
    pub done: Vec<String>,
    pub notes: Vec<String>,
}

pub fn checkpoint(st: &Store, c: Checkpoint) -> Result<Doc, String> {
    let mut s = load_state(st);
    let stamp = store::now_utc();
    let short = &stamp[5..16];
    let mut body = if s.body.trim().is_empty() { "## Next\n".to_string() } else { s.body.clone() };
    if let Some(n) = c.next {
        body = store::set_section(&body, "Next", n.trim());
    }
    for (name, add, keep) in [("Done", &c.done, KEEP_DONE), ("Notes", &c.notes, KEEP_NOTES)] {
        if add.is_empty() {
            continue;
        }
        let mut items = store::bullets(&store::section(&body, name));
        items.extend(add.iter().map(|t| format!("{} {}", short, store::one_line(t))));
        let skip = items.len().saturating_sub(keep);
        body = store::set_section(&body, name, &list(&items[skip..]));
    }
    s.body = body;
    s.set("updated", &stamp);
    s.set("head", &check::git_head(&st.root).unwrap_or_else(|| "-".into()));
    st.write(STATE, &s.render()).map_err(|e| e.to_string())?;
    Ok(s)
}

pub enum DoneVerdict {
    Accepted(String),
    Refused(Vec<String>),
}

/// Close the goal only on evidence: configured checks passing on the
/// current tree, or a passing ad-hoc check / explicit evidence statement
/// when the project declares no checks. `override_reason` closes anyway and
/// records the override where the user will see it.
pub fn done(st: &Store, evidence: Option<&str>, override_reason: Option<&str>) -> Result<DoneVerdict, String> {
    let g = load_goal(st).ok_or("no goal set")?;
    if g.get("status") == Some("done") {
        return Err("goal is already done".into());
    }
    let configured = check::configured(st);
    let fp = check::fingerprint(&st.root);
    let runs = check::runs(st);
    let mut problems = Vec::new();
    let mut proof = Vec::new();
    if !configured.is_empty() {
        for cmd in &configured {
            match runs.iter().rev().find(|r| &r.cmd == cmd) {
                None => problems.push(format!("never run: {}", cmd)),
                Some(r) if r.exit != 0 => problems.push(format!("failing (exit {}): {}", r.exit, cmd)),
                Some(r) if r.fingerprint != fp => problems.push(format!("stale (tree changed since {}): {}", r.ts, cmd)),
                Some(r) => proof.push(format!("{} PASS", r.cmd)),
            }
        }
    } else if let Some(r) = runs.iter().rev().find(|r| r.exit == 0 && r.fingerprint == fp) {
        proof.push(format!("{} PASS", r.cmd));
    } else if evidence.map(|e| e.trim().is_empty()).unwrap_or(true) {
        problems.push("no checks configured and no passing check on this tree: run `saipen check -- <cmd>` or pass --evidence \"<what you verified and how>\"".into());
    }
    if let Some(e) = evidence.filter(|e| !e.trim().is_empty()) {
        proof.push(store::one_line(e));
    }
    if !problems.is_empty() {
        match override_reason {
            None => return Ok(DoneVerdict::Refused(problems)),
            Some(why) => proof.push(format!("OVERRIDE ({}) despite: {}", store::one_line(why), problems.join("; "))),
        }
    }
    let summary = proof.join("; ");
    archive(st, &g, "DONE", &summary)?;
    let mut g = g;
    g.set("status", "done");
    g.set("closed", &store::now_utc());
    g.set("evidence", &summary);
    g.meta.retain(|(k, _)| k != "blocked");
    st.write(GOAL, &g.render()).map_err(|e| e.to_string())?;
    checkpoint(st, Checkpoint { next: Some(""), done: vec![format!("goal closed: {}", summary)], notes: vec![] })?;
    Ok(DoneVerdict::Accepted(summary))
}
