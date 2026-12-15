//! The goal (what the user authorized) and the checkpoint (where the work
//! stands). One active goal; finished or replaced goals move to history.md.
//!
//! goal.md keeps the objective byte for byte as the body, so a pasted
//! handoff with its own `##` headings survives intact; constraints and
//! acceptance criteria are escaped frontmatter values. Each goal has an id,
//! and the checkpoint names the goal it belongs to: a checkpoint left over
//! from another goal (an interrupted `goal set`) is never shown as current.
//!
//! Callers hold the store lock around every function that writes.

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

pub fn id(g: &Doc) -> String {
    g.get("id").or(g.get("created")).unwrap_or("").to_string()
}

pub fn is_open(g: &Doc) -> bool {
    g.get("status") == Some("open")
}

pub fn objective(g: &Doc) -> String {
    g.body.trim_end().to_string()
}

pub fn constraints(g: &Doc) -> Vec<String> {
    g.all("constraint")
}

pub fn acceptance(g: &Doc) -> Vec<String> {
    g.all("accept")
}

/// How the goal was closed: `checks`, `statement` or `override`.
pub fn closed_by(g: &Doc) -> Option<&str> {
    g.get("closed_by")
}

/// The checkpoint of the current goal; empty when the file belongs to
/// another goal or there is none.
pub fn load_state(st: &Store) -> Doc {
    load_state_of(st, load_goal(st).as_ref())
}

/// The checkpoint of the goal `g` the caller already read: a reader that
/// shows both never pairs one goal with another goal's checkpoint, even
/// while `goal set` replaces them.
pub fn load_state_of(st: &Store, g: Option<&Doc>) -> Doc {
    let s = st.read(STATE).map(|t| Doc::parse(&t)).unwrap_or_default();
    match g {
        Some(g) if s.get("goal").unwrap_or("") != id(g) => Doc::default(),
        _ => s,
    }
}

/// SAIPEN's own command text with every goal write bound to goal `gid`, so
/// a session that acts on it after another goal replaced this one is
/// refused instead of writing into the successor. Never for user text.
pub fn bind(template: &str, gid: &str) -> String {
    if gid.is_empty() {
        return template.to_string();
    }
    let mut t = template.to_string();
    for cmd in ["saipen checkpoint", "saipen goal done", "saipen goal block", "saipen goal pause"] {
        t = t.replace(cmd, &format!("{} --goal {}", cmd, gid));
    }
    t
}

pub fn next(s: &Doc) -> String {
    store::section(&s.body, "Next")
}

/// First line of the objective, at most 100 characters.
pub fn headline(g: &Doc) -> String {
    let o = objective(g);
    let first = o.lines().find(|l| !l.trim().is_empty()).unwrap_or("").trim();
    if first.chars().count() > 100 {
        first.chars().take(97).collect::<String>() + "..."
    } else {
        first.to_string()
    }
}

fn list(items: &[String]) -> String {
    items.iter().map(|s| format!("- {}", store::one_line(s))).collect::<Vec<_>>().join("\n")
}

fn new_id() -> String {
    let t = store::now_utc().replace(['-', ':'], "");
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.subsec_nanos())
        .unwrap_or(0);
    let mut h = store::Fnv::new();
    h.update(&std::process::id().to_le_bytes());
    h.update(&nanos.to_le_bytes());
    format!("g{}-{}", t, &h.hex()[..6])
}

pub fn set(st: &Store, text: &str, constraints: &[String], accept: &[String], manual: bool) -> Result<Option<String>, String> {
    let objective = store::normalize_text(text);
    if objective.is_empty() {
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
    let gid = new_id();
    let mut g = Doc::default();
    g.set("id", &gid);
    g.set("status", "open");
    g.set("auto", if manual { "off" } else { "on" });
    g.set("created", &now);
    g.set("updated", &now);
    for c in constraints.iter().filter(|c| !c.trim().is_empty()) {
        g.push("constraint", c);
    }
    for a in accept.iter().filter(|a| !a.trim().is_empty()) {
        g.push("accept", a);
    }
    g.body = objective;
    // Goal first: if we die before the checkpoint is written, the old
    // checkpoint names the old goal and is ignored.
    st.write(GOAL, &g.render()).map_err(|e| e.to_string())?;
    let mut s = Doc::default();
    s.set("goal", &gid);
    s.set("updated", &now);
    s.body = "## Next\nstart: understand the objective and the current code\n".into();
    st.write(STATE, &s.render()).map_err(|e| e.to_string())?;
    let _ = std::fs::remove_file(st.path(crate::hook::GUARD));
    if let Err(e) = crate::said::mark(st, &gid, "set") {
        eprintln!("warning: the operator's journal did not get this goal's mark ({}); `cc` may show older messages", e);
    }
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

/// Append the whole goal to history.md: objective, constraints, acceptance
/// criteria and the checkpoint as it stood, so a replaced goal loses nothing
/// the user asked for.
fn archive(st: &Store, g: &Doc, outcome: &str, evidence: &str) -> Result<(), String> {
    let mut b = format!("\n## {} {}: {}\n", store::now_utc(), outcome, headline(g));
    b.push_str(&format!("id: {}\ncreated: {}\n", id(g), g.get("created").unwrap_or("?")));
    if !evidence.is_empty() {
        b.push_str(&format!("evidence: {}\n", evidence));
    }
    b.push_str("\nObjective:\n");
    b.push_str(&fenced(&objective(g)));
    for (label, items) in [("Constraints", constraints(g)), ("Acceptance", acceptance(g))] {
        if !items.is_empty() {
            b.push_str(&format!("{}:\n", label));
            for i in items {
                b.push_str(&format!("- {}\n", i.replace('\n', "\n  ")));
            }
        }
    }
    let checkpoint = load_state(st).body;
    if !checkpoint.trim().is_empty() {
        b.push_str("Checkpoint at close:\n");
        b.push_str(&fenced(checkpoint.trim()));
    }
    if st.read(HISTORY).is_none() {
        st.append(HISTORY, "# Goal history\n").map_err(|e| e.to_string())?;
    }
    st.append(HISTORY, &b).map_err(|e| e.to_string())
}

/// Text inside a code fence longer than any backtick run in it, so headings
/// and fences in a pasted handoff stay inert.
fn fenced(text: &str) -> String {
    let longest = text.split(|c| c != '`').map(str::len).max().unwrap_or(0);
    let fence = "`".repeat(longest.max(2) + 1);
    format!("{}\n{}\n{}\n", fence, text.trim_end(), fence)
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
        body = store::set_section(&body, "Next", &store::one_line(n));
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
    if let Some(g) = load_goal(st) {
        s.set("goal", &id(&g));
    }
    s.set("updated", &stamp);
    s.set("head", &check::git_head(&st.root).unwrap_or_else(|| "-".into()));
    st.write(STATE, &s.render()).map_err(|e| e.to_string())?;
    Ok(s)
}

pub enum DoneVerdict {
    Accepted(String),
    Refused(Vec<String>),
}

/// What the recorded checks say about the current tree.
pub struct Evidence {
    pub proof: Vec<String>,
    pub problems: Vec<String>,
}

/// Configured checks: the latest run of each must have passed on the
/// current tree. No configured checks: among commands whose latest run was
/// on the current tree, at least one passed and none failed (an earlier pass
/// never hides a later failure of the same command).
pub fn evidence(st: &Store) -> Evidence {
    evidence_at(st, &check::fingerprint(&st.root))
}

/// `evidence` against a fingerprint the caller already took.
pub fn evidence_at(st: &Store, tree: &Result<String, String>) -> Evidence {
    let configured = check::configured(st);
    let runs = check::runs(st);
    let mut ev = Evidence { proof: Vec::new(), problems: Vec::new() };
    let fp = match tree {
        Ok(fp) => fp.clone(),
        Err(why) => {
            ev.problems.push(format!("cannot fingerprint the working tree ({}), so no check can be tied to it", why));
            return ev;
        }
    };
    let latest = |cmd: &str| runs.iter().rev().find(|r| r.cmd == cmd);
    if !configured.is_empty() {
        for cmd in &configured {
            match latest(cmd) {
                None => ev.problems.push(format!("never run: {}", cmd)),
                Some(r) if r.exit != 0 => ev.problems.push(format!("failing (exit {}): {}", r.exit, cmd)),
                Some(r) if r.fingerprint != fp => ev.problems.push(format!("{}: {}", check::why_not_current(&r.fingerprint, &r.ts), cmd)),
                Some(r) => ev.proof.push(format!("{} PASS", r.cmd)),
            }
        }
        return ev;
    }
    let mut seen: Vec<&str> = Vec::new();
    for r in runs.iter().rev() {
        if seen.contains(&r.cmd.as_str()) {
            continue;
        }
        seen.push(&r.cmd);
        if r.fingerprint != fp {
            continue;
        }
        if r.exit == 0 {
            ev.proof.push(format!("{} PASS", r.cmd));
        } else {
            ev.problems.push(format!("latest run on this tree failed (exit {}): {}", r.exit, r.cmd));
        }
    }
    if !ev.problems.is_empty() {
        ev.proof.clear();
    }
    ev
}

/// Close the goal only on evidence (see `evidence`), or on an explicit
/// evidence statement when no check exists at all. `override_reason` closes
/// anyway; the goal then says `closed_by: override`, never `checks`.
pub fn done(st: &Store, statement: Option<&str>, override_reason: Option<&str>) -> Result<DoneVerdict, String> {
    let g = load_goal(st).ok_or("no goal set")?;
    if g.get("status") == Some("done") {
        return Err("goal is already done".into());
    }
    let statement = statement.map(store::one_line).filter(|s| !s.is_empty());
    let ev = evidence(st);
    let mut proof = ev.proof;
    let mut problems = ev.problems;
    let mut by = "checks";
    if proof.is_empty() && problems.is_empty() {
        match &statement {
            Some(_) => by = "statement",
            None => problems.push(
                "no checks configured and no passing check on this tree: run `saipen check -- <cmd>` \
                 or pass --evidence \"<what you verified and how>\""
                    .into(),
            ),
        }
    }
    if let Some(s) = &statement {
        proof.push(format!("statement: {}", s));
    }
    if !problems.is_empty() {
        match override_reason {
            None => return Ok(DoneVerdict::Refused(problems)),
            Some(why) => {
                by = "override";
                proof.push(format!("OVERRIDE ({}) despite: {}", store::one_line(why), problems.join("; ")));
            }
        }
    }
    let summary = proof.join("; ");
    archive(st, &g, if by == "override" { "DONE-OVERRIDE" } else { "DONE" }, &summary)?;
    let mut g = g;
    g.set("status", "done");
    g.set("closed", &store::now_utc());
    g.set("closed_by", by);
    g.set("evidence", &summary);
    g.meta.retain(|(k, _)| k != "blocked");
    st.write(GOAL, &g.render()).map_err(|e| e.to_string())?;
    checkpoint(st, Checkpoint { next: Some(""), done: vec![format!("goal closed ({}): {}", by, summary)], notes: vec![] })?;
    if let Err(e) = crate::said::mark(st, &id(&g), "closed") {
        eprintln!("warning: the operator's journal did not get this goal's mark ({}); `cc` may show older messages", e);
    }
    Ok(DoneVerdict::Accepted(format!("[{}] {}", by, summary)))
}
