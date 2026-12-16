//! Registered tasks: work that outlives one session and comes in parts. One
//! Markdown file each, `.saipen0/tasks/T<n>.md`: a flat frontmatter (`title`,
//! `status` todo|active|blocked|done, optional `priority` (1 first), `after`
//! (tasks that must be done first), `accept`, `progress`, `blocked`,
//! `evidence`, `session`) and the task's own words as the body.
//!
//! The goal stays the one objective; tasks are the work list a bare `cc`,
//! the brief and the Stop hook bring back. Every write holds the store lock;
//! ids are never reused (`tasks/.next` outlives a deleted file).
//!
//! Rules the registry itself keeps (the model decides everything else):
//! - a task starts and closes only when every task it waits for is done; a
//!   dependency that names no task is refused on input, and one written by
//!   hand that names no task keeps the task waiting instead of vanishing;
//! - `done` closes an active task only: a todo one is started first (which
//!   checks its dependencies), a blocked one is started again once the
//!   blocker is gone; a done task is not closed twice;
//! - an active task belongs to the session that started it, when the host
//!   names its sessions: any other writer, including one that names no
//!   session, has a stale view and is refused until it takes the task over
//!   (`start --take-over`). Without session ids every writer is the same
//!   writer and only the rules above hold.

use crate::store::{self, Doc, Store};
use std::path::PathBuf;

pub const DIR: &str = "tasks";
const NEXT: &str = "tasks/.next";
/// Unfinished tasks listed in the brief, `cc` and the Stop hook, to keep the
/// model's context small; `saipen task list` lists them all and `saipen json`
/// holds every task.
pub const SHOW: usize = 20;

pub struct Task {
    pub n: u32,
    pub doc: Doc,
}

impl Task {
    pub fn id(&self) -> String {
        format!("T{}", self.n)
    }
    pub fn get(&self, k: &str) -> &str {
        self.doc.get(k).unwrap_or("")
    }
    pub fn status(&self) -> &str {
        status_of(&self.doc)
    }
    pub fn priority(&self) -> Option<u32> {
        self.doc.get("priority").and_then(|p| p.trim_start_matches(['p', 'P']).parse().ok())
    }
    /// The tasks this one waits for, each once. An entry that names no task
    /// (a hand edit such as `P2`) is kept as written: it is never done, so the
    /// task waits visibly instead of losing the dependency.
    pub fn after(&self) -> Vec<String> {
        let mut v: Vec<String> = Vec::new();
        for x in tokens(self.get("after")) {
            let id = norm(x).unwrap_or_else(|| x.to_string());
            if !v.contains(&id) {
                v.push(id);
            }
        }
        v
    }
}

fn status_of(d: &Doc) -> &str {
    match d.get("status") {
        Some(s @ ("todo" | "active" | "blocked" | "done")) => s,
        _ => "todo",
    }
}

fn tokens(s: &str) -> impl Iterator<Item = &str> {
    s.split(|c: char| c == ',' || c.is_whitespace()).filter(|x| !x.is_empty())
}

/// "T1, t2 3" -> T1 T2 T3, each once; anything that is not a task id is an
/// error, never dropped.
pub fn parse_ids(s: &str) -> Result<Vec<String>, String> {
    let mut v = Vec::new();
    for x in tokens(s) {
        let id = norm(x).ok_or_else(|| format!("'{}' is not a task id (T1, T2, ...); nothing written", x))?;
        if !v.contains(&id) {
            v.push(id);
        }
    }
    Ok(v)
}

/// `T3`, `t3` or `3` -> `T3`; anything else (`P3`, `T+3`, `TT3`, `T0`) -> None.
pub fn norm(x: &str) -> Option<String> {
    let x = x.trim();
    let d = x.strip_prefix(['T', 't']).unwrap_or(x);
    if d.is_empty() || !d.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    d.parse::<u32>().ok().filter(|n| *n > 0).map(|n| format!("T{}", n))
}

fn rel(n: u32) -> String {
    format!("{}/T{}.md", DIR, n)
}

pub fn load_all(st: &Store) -> Vec<Task> {
    let mut v: Vec<Task> = std::fs::read_dir(st.path(DIR))
        .map(|rd| rd.flatten().map(|e| e.file_name().to_string_lossy().to_string()).collect::<Vec<_>>())
        .unwrap_or_default()
        .into_iter()
        .filter_map(|name| {
            let n: u32 = name.strip_prefix('T')?.strip_suffix(".md")?.parse().ok().filter(|n| *n > 0)?;
            // Only the canonical name: `T01.md` or `T+1.md` would be a second T1.
            if name != format!("T{}.md", n) {
                return None;
            }
            let text = st.read(&rel(n))?;
            Some(Task { n, doc: Doc::parse(&text) })
        })
        .collect();
    v.sort_by_key(|t| t.n);
    v
}

pub fn find<'a>(all: &'a [Task], id: &str) -> Result<&'a Task, String> {
    let want = norm(id).ok_or_else(|| format!("'{}' is not a task id (T1, T2, ...)", id))?;
    all.iter().find(|t| t.id() == want).ok_or_else(|| format!("no task {} in the store's {}/", want, DIR))
}

fn save(st: &Store, t: &Task) -> Result<(), String> {
    st.write(&rel(t.n), &t.doc.render()).map_err(|e| e.to_string())
}

fn is_done(all: &[Task], id: &str) -> bool {
    all.iter().any(|x| x.id() == id && x.status() == "done")
}

/// Dependencies of `t` that are not done (an unknown id counts as not done).
pub fn waiting_on(all: &[Task], t: &Task) -> Vec<String> {
    t.after().into_iter().filter(|d| !is_done(all, d)).collect()
}

/// `T2 (todo), P2 (not a task id)`: what is waited for, with its state.
fn with_status(all: &[Task], ids: &[String]) -> String {
    ids.iter()
        .map(|d| {
            let s = match all.iter().find(|x| x.id() == *d) {
                Some(x) => x.status(),
                None if norm(d).is_some() => "missing",
                None => "not a task id",
            };
            format!("{} ({})", d, s)
        })
        .collect::<Vec<_>>()
        .join(", ")
}

/// The order to work in: interrupted work (active) first, then todo tasks
/// whose dependencies are done, by priority; then tasks still waiting on
/// others, then blocked ones. Done tasks are left out.
pub fn order(all: &[Task]) -> Vec<&Task> {
    let rank = |t: &Task| {
        let ready = waiting_on(all, t).is_empty();
        match t.status() {
            "active" if ready => 0,
            "todo" if ready => 1,
            "active" | "todo" => 2,
            _ => 3,
        }
    };
    let mut v: Vec<&Task> = all.iter().filter(|t| t.status() != "done").collect();
    v.sort_by_key(|t| (rank(t), t.priority().unwrap_or(u32::MAX), t.n));
    v
}

/// What host session `session` can work on now, in working order: todo
/// tasks and its own (or unowned) active ones whose dependencies are done.
/// A task active in another session is that session's; blocked ones wait.
pub fn actionable<'a>(all: &'a [Task], session: Option<&str>) -> Vec<&'a Task> {
    order(all)
        .into_iter()
        .filter(|t| {
            waiting_on(all, t).is_empty()
                && match t.status() {
                    "todo" => true,
                    "active" => t.get("session").is_empty() || Some(t.get("session")) == session,
                    _ => false,
                }
        })
        .collect()
}

/// One line per task, e.g. `T3 [todo, p1, after T1 (active)] Port the lexer | progress: ...`.
pub fn line(all: &[Task], t: &Task) -> String {
    let mut tags = vec![t.status().to_string()];
    if let Some(p) = t.priority() {
        tags.push(format!("p{}", p));
    }
    if t.status() == "active" && !t.get("session").is_empty() {
        tags.push(format!("session {}, updated {}", short(t.get("session")), store::age(t.get("updated"))));
    }
    if t.status() != "done" {
        let wait = waiting_on(all, t);
        if !wait.is_empty() {
            tags.push(format!("after {}", with_status(all, &wait)));
        }
    }
    let mut s = format!("{} [{}] {}", t.id(), tags.join(", "), t.get("title"));
    for k in ["blocked", "progress", "evidence"] {
        if !t.get(k).is_empty() && (k != "evidence" || t.status() == "done") {
            s.push_str(&format!(" | {}: {}", k, t.get(k)));
        }
    }
    s
}

/// The unfinished tasks in working order for a model's context: at most
/// `SHOW` lines, then how to list the rest; empty when none.
pub fn summary(all: &[Task]) -> Vec<String> {
    let open = order(all);
    let mut v: Vec<String> = open.iter().take(SHOW).map(|t| line(all, t)).collect();
    if open.len() > SHOW {
        v.push(format!("... {} more not shown here: `saipen task list` lists every unfinished task", open.len() - SHOW));
    }
    v
}

pub struct New<'a> {
    pub title: &'a str,
    pub body: &'a str,
    pub after: &'a str,
    pub priority: Option<&'a str>,
    pub accept: Vec<String>,
}

/// Register a task; returns its id. The caller holds the store lock.
pub fn add(st: &Store, new: New) -> Result<String, String> {
    let title = store::one_line(new.title);
    if title.is_empty() {
        return Err("a task needs a title".into());
    }
    let all = load_all(st);
    let after = checked_after(&all, None, new.after)?;
    let priority = new.priority.map(priority).transpose()?;
    let last = st.read(NEXT).and_then(|s| s.trim().parse::<u32>().ok()).unwrap_or(1).saturating_sub(1);
    let n = all.iter().map(|t| t.n).max().unwrap_or(0).max(last) + 1;
    let now = store::now_utc();
    let mut d = Doc::default();
    d.set("title", &title);
    d.set("status", "todo");
    if let Some(p) = priority {
        d.set("priority", &p.to_string());
    }
    if !after.is_empty() {
        d.set("after", &after.join(", "));
    }
    for a in &new.accept {
        d.push("accept", a);
    }
    d.set("created", &now);
    d.set("updated", &now);
    d.body = new.body.trim().to_string();
    std::fs::create_dir_all(st.path(DIR)).map_err(|e| e.to_string())?;
    st.write(NEXT, &format!("{}\n", n + 1)).map_err(|e| e.to_string())?;
    save(st, &Task { n, doc: d })?;
    Ok(format!("T{}", n))
}

fn priority(p: &str) -> Result<u32, String> {
    p.trim_start_matches(['p', 'P']).parse().map_err(|_| format!("priority '{}' is not a number (1 is first)", p))
}

/// `after` for task `me`: task ids only, tasks that exist, never itself,
/// never a cycle.
fn checked_after(all: &[Task], me: Option<u32>, after: &str) -> Result<Vec<String>, String> {
    let want = parse_ids(after)?;
    for d in &want {
        if !all.iter().any(|t| t.id() == *d) {
            return Err(format!("no task {} to wait for; nothing written", d));
        }
    }
    if let Some(me) = me {
        let me = format!("T{}", me);
        // Walk the dependencies of what `me` would wait for: reaching `me` is a cycle.
        let mut seen: Vec<String> = Vec::new();
        let mut todo = want.clone();
        while let Some(d) = todo.pop() {
            if d == me {
                return Err(format!("{} cannot wait for {}: that makes a cycle", me, after.trim()));
            }
            if seen.contains(&d) {
                continue;
            }
            if let Some(t) = all.iter().find(|t| t.id() == d) {
                todo.extend(t.after());
            }
            seen.push(d);
        }
    }
    Ok(want)
}

/// The session running this command, when the host names it.
pub fn this_session() -> Option<String> {
    crate::hook::env_session()
}

fn short(s: &str) -> String {
    s.chars().take(8).collect()
}

pub enum Outcome {
    Done(String),
    Refused(String),
}

/// One change to a task; the caller holds the store lock.
pub enum Change<'a> {
    /// `take_over`: the task is active in another session that has stopped.
    Start { take_over: bool },
    Note(&'a str),
    Block(&'a str),
    Finish { evidence: &'a str, checks: String },
    Set { title: Option<&'a str>, priority: Option<&'a str>, after: Option<&'a str>, accept: Vec<String>, reopen: bool },
}

pub fn change(st: &Store, id: &str, what: Change) -> Result<Outcome, String> {
    let all = load_all(st);
    let t = find(&all, id)?;
    let mut d = t.doc.clone();
    let tid = t.id();
    let me = this_session();
    let owner = t.get("session").to_string();
    // Active in another session (or this writer names none): this writer's
    // view is stale. Only `start --take-over` may act on it.
    let elsewhere = t.status() == "active" && !owner.is_empty() && me.as_deref() != Some(owner.as_str());
    if elsewhere && !matches!(what, Change::Start { .. }) {
        return Ok(Outcome::Refused(format!(
            "{} is active in session {} (updated {}); this writer is not that session, so its view of the task is stale \
and nothing was written. If that session has stopped, take the task over first: saipen task start {} --take-over",
            tid,
            short(&owner),
            store::age(t.get("updated")),
            tid
        )));
    }
    let wait = waiting_on(&all, t);
    let msg = match what {
        Change::Start { take_over } => {
            if t.status() == "done" {
                return Ok(Outcome::Refused(format!("{} is done; reopen it first if it must be redone: saipen task set {} --reopen", tid, tid)));
            }
            if !wait.is_empty() {
                return Ok(Outcome::Refused(format!(
                    "{} waits for {}. Work on those first, or change its `after` if the dependency is not real.",
                    tid,
                    with_status(&all, &wait)
                )));
            }
            // Two agents at once: the first start wins, the second picks other work.
            if elsewhere && !take_over {
                return Ok(Outcome::Refused(format!(
                    "{} is active in session {} (updated {}). Leave it to that session and take another ready task; \
if that session has stopped (crash, cleared, closed), take it over: saipen task start {} --take-over",
                    tid,
                    short(&owner),
                    store::age(t.get("updated")),
                    tid
                )));
            }
            let was_blocked = t.status() == "blocked";
            d.set("status", "active");
            match &me {
                Some(m) => d.set("session", m),
                None => d.meta.retain(|(k, _)| k != "session"),
            }
            d.meta.retain(|(k, _)| k != "blocked");
            if elsewhere {
                format!("{} active, taken over from session {}", tid, short(&owner))
            } else if was_blocked {
                format!("{} active again (it was blocked: {})", tid, store::one_line(t.get("blocked")))
            } else {
                format!("{} active", tid)
            }
        }
        Change::Note(text) => {
            if t.status() == "done" {
                return Ok(Outcome::Refused(format!("{} is done; nothing written", tid)));
            }
            d.set("progress", text);
            format!("{} progress saved", tid)
        }
        Change::Block(why) => {
            if t.status() == "done" {
                return Ok(Outcome::Refused(format!("{} is done; nothing written", tid)));
            }
            d.set("status", "blocked");
            d.set("blocked", why);
            format!("{} blocked: {}", tid, store::one_line(why))
        }
        Change::Finish { evidence, checks } => {
            match t.status() {
                "done" => {
                    return Ok(Outcome::Refused(format!(
                        "{} is already done ({}): {}. Nothing changed.",
                        tid,
                        t.get("closed"),
                        t.get("evidence")
                    )))
                }
                "blocked" => {
                    return Ok(Outcome::Refused(format!(
                        "{} is blocked: {}. Nothing changed. If that is resolved, start it again first (saipen task start {}), then close it.",
                        tid,
                        store::one_line(t.get("blocked")),
                        tid
                    )))
                }
                "todo" => {
                    return Ok(Outcome::Refused(format!(
                        "{} was never started. Nothing changed. Start it first (that checks what it waits for): saipen task start {}; then close it.",
                        tid, tid
                    )))
                }
                _ => {}
            }
            if !wait.is_empty() {
                return Ok(Outcome::Refused(format!(
                    "{} waits for {}: it cannot be closed before they are done. Nothing changed. \
If a dependency is not real, change it visibly: saipen task set {} --after <ids, or - for none>",
                    tid,
                    with_status(&all, &wait),
                    tid
                )));
            }
            d.set("status", "done");
            d.set("evidence", &if checks.is_empty() { evidence.to_string() } else { format!("{} ({})", evidence, checks) });
            d.set("closed", &store::now_utc());
            d.meta.retain(|(k, _)| k != "blocked");
            format!("{} done", tid)
        }
        Change::Set { title, priority: p, after, accept, reopen } => {
            let mut notes: Vec<String> = Vec::new();
            if let Some(x) = title {
                let x = store::one_line(x);
                if x.is_empty() {
                    return Ok(Outcome::Refused("a task needs a title; nothing written".into()));
                }
                d.set("title", &x);
            }
            if let Some(x) = p {
                d.set("priority", &priority(x)?.to_string());
            }
            if reopen && t.status() != "todo" {
                d.set("status", "todo");
                d.meta.retain(|(k, _)| !["closed", "evidence", "blocked", "session"].contains(&k.as_str()));
                // No cascade: the tasks that went ahead on this one are named,
                // the model decides whether they must be redone.
                let ahead: Vec<String> = all
                    .iter()
                    .filter(|x| x.after().contains(&tid) && matches!(x.status(), "active" | "done"))
                    .map(|x| format!("{} ({})", x.id(), x.status()))
                    .collect();
                if !ahead.is_empty() {
                    notes.push(format!("{} wait for {} and went ahead: check whether they must be reopened too", ahead.join(", "), tid));
                }
            }
            if let Some(x) = after {
                let a = if x.trim() == "-" { Vec::new() } else { checked_after(&all, Some(t.n), x)? };
                let unmet: Vec<String> = a.iter().filter(|dep| !is_done(&all, dep)).cloned().collect();
                match status_of(&d) {
                    "done" if !unmet.is_empty() => {
                        return Ok(Outcome::Refused(format!(
                            "{} is done; a done task cannot wait for {}. Nothing written. If it must be redone after them, \
reopen it in the same call: saipen task set {} --reopen --after {}",
                            tid,
                            with_status(&all, &unmet),
                            tid,
                            x.trim()
                        )))
                    }
                    "active" if !unmet.is_empty() => {
                        notes.push(format!("{} now waits for {}: it cannot be closed before they are done", tid, with_status(&all, &unmet)))
                    }
                    _ => {}
                }
                if a.is_empty() {
                    d.meta.retain(|(k, _)| k != "after");
                } else {
                    d.set("after", &a.join(", "));
                }
            }
            for a in &accept {
                d.push("accept", a);
            }
            let mut m = format!("{} updated", tid);
            for n in notes {
                m.push_str(&format!("; note: {}", n));
            }
            m
        }
    };
    d.set("updated", &store::now_utc());
    save(st, &Task { n: t.n, doc: d })?;
    Ok(Outcome::Done(msg))
}

pub fn path(st: &Store, t: &Task) -> PathBuf {
    st.path(&rel(t.n))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn task_ids_are_strict_on_input_and_kept_when_written_by_hand() {
        assert_eq!(parse_ids("T1, t2 3,T1").unwrap(), ["T1", "T2", "T3"]);
        assert_eq!(parse_ids("  ").unwrap(), Vec::<String>::new());
        for bad in ["P2", "T2,P3", "T+1", "TT1", "T0", "T1.5", "-1", "T", "x"] {
            assert!(parse_ids(bad).is_err(), "{} must be refused", bad);
        }
        let mut d = Doc::default();
        d.set("after", "T2, P3, t2");
        let t = Task { n: 4, doc: d };
        assert_eq!(t.after(), ["T2", "P3"], "a hand-written non-id is kept, so the task keeps waiting");
        assert_eq!(waiting_on(&[], &t), ["T2", "P3"]);
    }
}
