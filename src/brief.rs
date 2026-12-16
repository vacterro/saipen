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

/// Per-user SAIPEN directory: `SAIPEN0_HOME`; else `~/.saipen0` where an
/// older install still has it; else `~/.saipen` (the old 8.x path, which the
/// 8.x retirement freed). Not `SAIPEN_HOME`: that variable belongs to the 8.x
/// generation.
pub fn user_home() -> Option<PathBuf> {
    if let Some(h) = std::env::var_os("SAIPEN0_HOME").filter(|h| !h.is_empty()) {
        return Some(PathBuf::from(h));
    }
    let base = PathBuf::from(std::env::var_os("USERPROFILE").or_else(|| std::env::var_os("HOME"))?);
    let older = base.join(".saipen0");
    Some(if older.is_dir() { older } else { base.join(".saipen") })
}

/// The behavior profile from `style.md`: the user's file (`~/.saipen`)
/// first, the project's (`.saipen0/`) over it key by key; a body (free voice
/// text) in the project file replaces the user's. Absent both, no profile.
pub struct Profile {
    pub sources: Vec<String>,
    keys: Vec<(String, String)>,
    pub voice: String,
    pub warnings: Vec<String>,
}

const PRINCIPLES: [(&str, &str); 4] = [
    ("rust-first", "Rust first: prefer Rust for new standalone software where it fits; keep existing behavior, and port a legacy part only with verified parity: record what the original does and check the port against it (rust-anything does this, when installed)."),
    ("quality-over-time", "Quality over time: take the slower way when it is the correct one."),
    ("evidence-first", "Evidence first: claim a result only after a real check ran on the current tree; report failures as they are."),
    ("yagni-kiss", "YAGNI and KISS: build what is needed now, the simple way."),
];

impl Profile {
    pub fn get(&self, key: &str) -> Option<&str> {
        self.keys.iter().rev().find(|(k, _)| k == key).map(|(_, v)| v.as_str())
    }
    pub fn principles(&self) -> Vec<String> {
        self.get("principles").map(split_list).unwrap_or_default()
    }
}

fn split_list(v: &str) -> Vec<String> {
    v.split(',').map(|s| s.trim().to_string()).filter(|s| !s.is_empty()).collect()
}

/// A key this layer may set, or why not (the value is then ignored).
fn check_key(key: &str, value: &str) -> Result<(), String> {
    let allowed: &[&str] = match key {
        "implementation" => &["default", "minimal"],
        "communication" => &["normal", "light", "full", "ultra"],
        "personality" => &["none", "ded"],
        "principles" => {
            let bad: Vec<String> = split_list(value)
                .into_iter()
                .filter(|p| !PRINCIPLES.iter().any(|(k, _)| k == p))
                .map(|p| format!("`{}`", p))
                .collect();
            return if bad.is_empty() {
                Ok(())
            } else {
                let known: Vec<&str> = PRINCIPLES.iter().map(|(k, _)| *k).collect();
                Err(format!("principles: unknown {} (known: {})", bad.join(", "), known.join(", ")))
            };
        }
        "max_lines" => {
            return value.parse::<u32>().ok().filter(|n| *n > 0).map(|_| ()).ok_or_else(|| format!("max_lines: `{}` is not a positive number", value));
        }
        "name" | "reply_language" => return Ok(()),
        _ => return Err(format!("unknown key `{}` (known: implementation, communication, personality, principles, reply_language, max_lines)", key)),
    };
    if allowed.contains(&value) {
        Ok(())
    } else {
        Err(format!("{}: unknown value `{}` (one of {})", key, value, allowed.join(", ")))
    }
}

pub fn profile(st: &Store) -> Option<Profile> {
    let mut layers = Vec::new();
    if let Some(p) = user_home().map(|h| h.join("style.md")) {
        if let Some(t) = store::read_text(&p) {
            layers.push((p.display().to_string(), t));
        }
    }
    if let Some(t) = st.read("style.md") {
        layers.push((format!("{}/style.md", st.name()), t));
    }
    if layers.is_empty() {
        return None;
    }
    let mut pr = Profile { sources: Vec::new(), keys: Vec::new(), voice: String::new(), warnings: Vec::new() };
    for (src, text) in layers {
        // Notepad writes CRLF; the frontmatter must still be read.
        let d = store::Doc::parse(&text.replace("\r\n", "\n"));
        for (k, v) in &d.meta {
            match check_key(k, v) {
                Ok(()) if k == "principles" => {
                    // The project's list replaces the user's, valid entries only.
                    pr.keys.push((k.clone(), split_list(v).join(", ")));
                }
                Ok(()) => pr.keys.push((k.clone(), v.clone())),
                Err(w) => {
                    if k == "principles" {
                        let ok: Vec<String> = split_list(v).into_iter().filter(|p| PRINCIPLES.iter().any(|(n, _)| n == p)).collect();
                        pr.keys.push((k.clone(), ok.join(", ")));
                    }
                    pr.warnings.push(format!("{}: {}", src, w));
                }
            }
        }
        if !d.body.trim().is_empty() {
            pr.voice = d.body.trim().to_string();
        }
        pr.sources.push(src);
    }
    Some(pr)
}

fn communication(level: &str) -> Option<String> {
    let full = "lead with the result; fragments are fine; no filler, no restating the request, no narration of routine tool steps, \
no repeating an unchanged blocker, no recap after every turn. A routine report: task and status, what changed, verification result, what really remains or blocks.";
    let how = match level {
        "light" => "lead with the result; no filler, pleasantries, hedging or restating the request; full sentences.".to_string(),
        "full" => full.to_string(),
        "ultra" => format!("{} Shortest wording that keeps every fact: drop articles and connectives where the meaning survives, one line per point.", full),
        _ => return None,
    };
    Some(format!(
        "- Communication ({}): {} Expand when complexity, safety, uncertainty or the user asks for it; \
\"normal mode\" or \"stop caveman\" from the user switches it off for the rest of the session. \
Never shorten code, commands, paths, numbers, error text, evidence, acceptance criteria or handoffs, never drop a negation; \
security warnings, destructive-action confirmations and questions to the user are full plain sentences.\n",
        level, how
    ))
}

fn behavior(pr: &Profile) -> String {
    let mut o = String::new();
    if pr.get("implementation") == Some("minimal") {
        o.push_str(
            "- Implementation (minimal): read the code a change touches before writing; reuse what the project already has \
(its helpers, components, tools, installed dependencies, the standard library); make the smallest change that solves the whole task, \
including the callers, tests and configuration it affects. No speculative abstraction, option, wrapper, dependency, duplicate or framework \
nobody asked for. Never cut validation, error handling, security, accessibility, compatibility or needed tests to save lines; \
new non-trivial logic gets a test. Say what you deliberately left out.\n",
        );
    }
    if let Some(c) = pr.get("communication").and_then(communication) {
        o.push_str(&c);
    }
    if pr.get("personality") == Some("ded") {
        let ded = store::Doc::parse(&include_str!("../styles/ded.md").replace("\r\n", "\n")).body;
        o.push_str(&format!("- Personality (ded): {}\n", ded.trim()));
    }
    let chosen = pr.principles();
    for (k, text) in PRINCIPLES {
        if chosen.iter().any(|c| c == k) {
            o.push_str(&format!("- {}\n", text));
        }
    }
    if !pr.voice.is_empty() {
        o.push_str(&format!("- Voice (chat prose only):\n{}\n", pr.voice));
    }
    if let Some(l) = pr.get("reply_language").filter(|l| !l.is_empty() && *l != "auto") {
        o.push_str(&format!("- Reply language: {}, whatever language the user writes in, unless the user asks otherwise.\n", l));
    }
    if let Some(n) = pr.get("max_lines").and_then(|n| n.parse::<u32>().ok()) {
        o.push_str(&format!(
            "- Routine chat reports: at most {} lines. Code, diagnostics, necessary evidence, handoffs and explanations the user asks for are never cut to fit.\n",
            n
        ));
    }
    for w in &pr.warnings {
        o.push_str(&format!("- Ignored, fix the file: {}\n", w));
    }
    o
}

pub fn render(st: &Store) -> String {
    let mut o = String::new();
    let name = st.root.file_name().map(|n| n.to_string_lossy().to_string()).unwrap_or_default();
    o.push_str(&format!("# SAIPEN {} | project {}\n", env!("CARGO_PKG_VERSION"), name));
    let e = exe();
    if e != "saipen" {
        o.push_str(&format!("Run SAIPEN as {} (a `saipen` on PATH may be another generation; do not use it).\n", e));
    }
    if store::layout(&st.root) == store::Layout::Parallel {
        o.push_str(&format!(
            "Warning: a stray {}/ beside {}/ (an older saipen wrote it) is not read: run `{}` to merge it.\n",
            store::DIR,
            store::CANONICAL,
            with_exe("saipen migrate --apply")
        ));
    }
    o.push('\n');
    o.push_str(INSTRUCTION);
    o.push_str("\n\n");

    if let Some(pr) = profile(st) {
        let lines = behavior(&pr);
        if !lines.is_empty() {
            let project = format!("{}/style.md", st.name());
            let from: Vec<&str> = pr.sources.iter().map(|s| if *s == project { "project" } else { "user" }).collect();
            o.push_str(&format!("## Behavior (style.md: {})\n", from.join(" + ")));
            o.push_str(&lines);
            o.push_str(
                "Voice and personality shape chat only: code, comments, commit messages, docs and anything written for others stay plain and professional. \
The profile never changes the goal, memory, evidence, commands, file contents or explicit user instructions. \
Where a native skill for the same part (a caveman or ponytail skill) is active in this session, that skill governs that part: do not apply both.\n\n",
            );
        }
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

    if let Some(t) = crate::legacy::waiting(st) {
        o.push_str(&format!("## Legacy import\n{}\n\n", with_exe(&t)));
    }

    o.push_str(&inbox::brief_section(&st.root, with_exe));

    let (lines, total) = memory::index_lines(st, MEMORY_CAP);
    if total > 0 {
        o.push_str(&format!("## Memory ({} entries; bodies via `{}` or {}/memory/<id>.md)\n", total, with_exe("saipen recall <words>"), st.name()));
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
