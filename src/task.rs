//! Registered tasks: work that outlives one session and comes in parts. One
//! Markdown file each, `.saipen0/tasks/T<n>.md`: a flat frontmatter (`title`,
//! `status` todo|active|blocked|done, optional `priority` (1 first), `after`
//! (tasks that must be done first), `accept`, `progress`, `blocked`,
//! `evidence`, `session`) and the task's own words as the body.
//!
//! The goal stays the one objective the Stop hook carries; tasks are the
//! work list a bare `cc` and the brief bring back. Every write holds the
//! store lock; ids are never reused (`tasks/.next` outlives a deleted file);
//! a task started by another session cannot be closed from a session that
//! only saw it earlier, and a done task cannot be closed twice.

use crate::store::{self, Doc, Store};
use std::path::PathBuf;

pub const DIR: &str = "tasks";
const NEXT: &str = "tasks/.next";
/// Unfinished tasks listed in the brief and in `cc`; the rest are counted.
const SHOW: usize = 20;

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
        match self.doc.get("status") {
            Some(s @ ("todo" | "active" | "blocked" | "done")) => s,
            _ => "todo",
        }
    }
    pub fn priority(&self) -> Option<u32> {
        self.doc.get("priority").and_then(|p| p.trim_start_matches(['p', 'P']).parse().ok())
    }
    pub fn after(&self) -> Vec<String> {
        ids(self.get("after"))
    }
}

/// "T1, t2 3" -> T1 T2 T3; anything else is dropped.
pub fn ids(s: &str) -> Vec<String> {
    s.split(|c: char| c == ',' || c.is_whitespace()).filter_map(norm).collect()
}

pub fn norm(x: &str) -> Option<String> {
    x.trim().trim_start_matches(['T', 't']).parse::<u32>().ok().filter(|n| *n > 0).map(|n| format!("T{}", n))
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
    all.iter().find(|t| t.id() == want).ok_or_else(|| format!("no task {} in .saipen0/{}/", want, DIR))
}

fn save(st: &Store, t: &Task) -> Result<(), String> {
    st.write(&rel(t.n), &t.doc.render()).map_err(|e| e.to_string())
}

/// Dependencies of `t` that are not done (an unknown id counts as not done).
pub fn waiting_on(all: &[Task], t: &Task) -> Vec<String> {
    t.after().into_iter().filter(|d| !all.iter().any(|x| x.id() == *d && x.status() == "done")).collect()
}

/// The order to work in: interrupted work (active) first, then todo tasks
/// whose dependencies are done, by priority; then todo tasks still waiting
/// on others, then blocked ones. Done tasks are left out.
pub fn order(all: &[Task]) -> Vec<&Task> {
    let rank = |t: &Task| match t.status() {
        "active" => 0,
        "todo" if waiting_on(all, t).is_empty() => 1,
        "todo" => 2,
        _ => 3,
    };
    let mut v: Vec<&Task> = all.iter().filter(|t| t.status() != "done").collect();
    v.sort_by_key(|t| (rank(t), t.priority().unwrap_or(u32::MAX), t.n));
    v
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
            let st = |d: &String| all.iter().find(|x| x.id() == *d).map(|x| x.status().to_string()).unwrap_or_else(|| "missing".into());
            tags.push(format!("after {}", wait.iter().map(|d| format!("{} ({})", d, st(d))).collect::<Vec<_>>().join(", ")));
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

/// The unfinished tasks in working order, at most `SHOW` lines; empty when none.
pub fn summary(all: &[Task]) -> Vec<String> {
    let open = order(all);
    let mut v: Vec<String> = open.iter().take(SHOW).map(|t| line(all, t)).collect();
    if open.len() > SHOW {
        v.push(format!("... {} more: saipen task", open.len() - SHOW));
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

/// `after` for task `me`: ids that exist, never itself, never a cycle.
fn checked_after(all: &[Task], me: Option<u32>, after: &str) -> Result<Vec<String>, String> {
    let want = ids(after);
    for d in &want {
        if !all.iter().any(|t| t.id() == *d) {
            return Err(format!("no task {} to wait for", d));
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

/// The session running this command, when the host says (Claude Code does).
pub fn this_session() -> Option<String> {
    std::env::var("CLAUDE_CODE_SESSION_ID").ok().filter(|s| !s.trim().is_empty())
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
    // Another session started it after this one last looked: this view is
    // stale. A writer that names no session is not that session either.
    let stale = t.status() == "active" && !owner.is_empty() && me.as_deref() != Some(owner.as_str());
    let stale_refusal = || {
        Outcome::Refused(format!(
            "{} is being worked on by session {} (since {}); this session's view of it is stale. \
If that session has stopped, take the task over first: saipen task start {}",
            tid,
            short(&owner),
            t.get("updated"),
            tid
        ))
    };
    if stale && matches!(what, Change::Note(_) | Change::Block(_) | Change::Finish { .. } | Change::Set { reopen: true, .. }) {
        return Ok(stale_refusal());
    }
    let msg = match what {
        Change::Start { take_over } => {
            if t.status() == "done" {
                return Ok(Outcome::Refused(format!("{} is done; reopen it first if it must be redone: saipen task set {} --reopen", tid, tid)));
            }
            let wait = waiting_on(&all, t);
            if !wait.is_empty() {
                return Ok(Outcome::Refused(format!(
                    "{} waits for {} (not done). Work on those first, or change its `after` if the dependency is not real.",
                    tid,
                    wait.join(", ")
                )));
            }
            // Two agents at once: the first start wins, the second picks other work.
            let elsewhere = t.status() == "active" && !owner.is_empty() && me.as_deref() != Some(owner.as_str());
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
            d.set("status", "active");
            match &me {
                Some(m) => d.set("session", m),
                None => d.meta.retain(|(k, _)| k != "session"),
            }
            d.meta.retain(|(k, _)| k != "blocked");
            if elsewhere {
                format!("{} active, taken over from session {}", tid, short(&owner))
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
            if t.status() == "done" {
                return Ok(Outcome::Refused(format!(
                    "{} is already done ({}): {}. Nothing changed.",
                    tid,
                    t.get("closed"),
                    t.get("evidence")
                )));
            }
            d.set("status", "done");
            d.set("evidence", &if checks.is_empty() { evidence.to_string() } else { format!("{} ({})", evidence, checks) });
            d.set("closed", &store::now_utc());
            d.meta.retain(|(k, _)| k != "blocked");
            format!("{} done", tid)
        }
        Change::Set { title, priority: p, after, accept, reopen } => {
            if let Some(x) = title {
                d.set("title", x);
            }
            if let Some(x) = p {
                d.set("priority", &priority(x)?.to_string());
            }
            if let Some(x) = after {
                let a = checked_after(&all, Some(t.n), x)?;
                if a.is_empty() {
                    d.meta.retain(|(k, _)| k != "after");
                } else {
                    d.set("after", &a.join(", "));
                }
            }
            for a in &accept {
                d.push("accept", a);
            }
            if reopen {
                d.set("status", "todo");
                d.meta.retain(|(k, _)| !["closed", "evidence", "blocked", "session"].contains(&k.as_str()));
            }
            format!("{} updated", tid)
        }
    };
    d.set("updated", &store::now_utc());
    save(st, &Task { n: t.n, doc: d })?;
    Ok(Outcome::Done(msg))
}

pub fn path(st: &Store, t: &Task) -> PathBuf {
    st.path(&rel(t.n))
}
