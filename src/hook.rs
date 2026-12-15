//! Claude Code adapter. Reads the hook payload on stdin and answers in the
//! host's own hook protocol. Kept apart from the core: the core never knows
//! which host is calling.
//!
//! SessionStart (startup, resume, clear, compact): inject the brief.
//! Stop: while the goal is open and autonomous, ask the model to continue
//!       instead of ending the turn, as long as the work is really moving.
//!       Continuation lives inside the host session: when the session ends,
//!       nothing runs; the next session resumes from the checkpoint.
//! UserPromptSubmit: only the `cc` shortcut.

use crate::brief;
use crate::check;
use crate::goal;
use crate::json::{self, esc};
use crate::shortcuts;
use crate::store::{self, Fnv, Store};
use std::io::Read;
use std::path::PathBuf;

pub const GUARD: &str = ".stop-guard";
/// Consecutive nudges allowed in which only the checkpoint wording changed.
const TALK_LIMIT: u32 = 2;
/// Substantive states remembered to recognise a tree flapping back and forth.
const SEEN: usize = 16;

pub fn claude() -> i32 {
    let mut input = String::new();
    let _ = std::io::stdin().read_to_string(&mut input);
    let payload = json::parse(input.trim()).unwrap_or(json::J::Null);
    let cwd = payload
        .str_of("cwd")
        .map(PathBuf::from)
        .or_else(|| std::env::current_dir().ok())
        .unwrap_or_else(|| PathBuf::from("."));
    // No store: this project does not use SAIPEN. Stay silent.
    let Some(st) = Store::find(&cwd) else { return 0 };
    match payload.str_of("hook_event_name").unwrap_or("") {
        "SessionStart" => {
            let text = brief::render(&st);
            println!(
                "{{\"hookSpecificOutput\":{{\"hookEventName\":\"SessionStart\",\"additionalContext\":{}}}}}",
                esc(&text)
            );
            0
        }
        "Stop" => {
            let Ok(_lock) = st.lock() else { return 0 };
            if let Some(reason) = stop_decision(&st) {
                println!("{{\"decision\":\"block\",\"reason\":{}}}", esc(&reason));
            }
            0
        }
        "UserPromptSubmit" => {
            // Silent unless the whole message is a shortcut.
            let prompt = payload.str_of("prompt").unwrap_or("");
            if shortcuts::parse(prompt).is_none() {
                return 0;
            }
            let _lock = match st.lock() {
                Ok(l) => l,
                Err(e) => {
                    println!(
                        "{{\"hookSpecificOutput\":{{\"hookEventName\":\"UserPromptSubmit\",\"additionalContext\":{}}}}}",
                        esc(&format!("SAIPEN cc: the store is busy ({}). Treat the message as the goal instruction anyway.", e))
                    );
                    return 0;
                }
            };
            if let Some(text) = prompt_shortcut(&st, prompt) {
                println!(
                    "{{\"hookSpecificOutput\":{{\"hookEventName\":\"UserPromptSubmit\",\"additionalContext\":{}}}}}",
                    esc(&text)
                );
            }
            0
        }
        _ => 0,
    }
}

/// `cc` / `сс`: resume the goal, or `cc <text>`: record <text> verbatim as
/// the goal. Either way autonomy is switched on here, mechanically, so the
/// Stop hook carries the work to the end even if the model forgets.
pub fn prompt_shortcut(st: &Store, prompt: &str) -> Option<String> {
    match shortcuts::parse(prompt)? {
        shortcuts::Cc::NewGoal(text) => {
            if let Err(e) = goal::set(st, &text, &[], &[], false) {
                return Some(format!("SAIPEN cc: could not record the goal ({}). Treat the text after `cc` as the goal anyway.", e));
            }
            let gid = goal::load_goal(st).map(|g| goal::id(&g)).unwrap_or_default();
            Some(brief::with_exe(&goal::bind(&shortcuts::new_goal(&gid), &gid)))
        }
        shortcuts::Cc::Resume => {
            let current = goal::load_goal(st).filter(|g| g.get("status") != Some("done"));
            let Some(g) = current else {
                return Some(brief::with_exe("SAIPEN cc: there is no open goal. Continue the work in progress from this conversation; if it spans sessions, record it with `saipen goal set \"...\"`."));
            };
            let _ = goal::set_flag(st, Some("open"), Some("on"), None);
            // An explicit `cc` restarts the progress judgement.
            let _ = std::fs::remove_file(st.path(GUARD));
            let gid = goal::id(&g);
            Some(brief::with_exe(&goal::bind(&shortcuts::resume(&gid), &gid)))
        }
    }
}

/// Progress fingerprints. `work`: the tree, memory and the goal itself;
/// `talk`: the checkpoint text.
fn progress(st: &Store, g: &store::Doc, state: &store::Doc) -> (String, String) {
    let mut w = Fnv::new();
    match check::fingerprint(&st.root) {
        Ok(fp) => w.update(fp.as_bytes()),
        Err(_) => w.update(b"tree-unknown"),
    }
    w.update(b"\0");
    if let Ok(rd) = std::fs::read_dir(st.path("memory")) {
        let mut names: Vec<_> = rd.flatten().map(|e| e.path()).collect();
        names.sort();
        for p in names {
            w.update(p.file_name().map(|n| n.to_string_lossy().to_string()).unwrap_or_default().as_bytes());
            for line in store::read_text(&p).unwrap_or_default().lines() {
                if !line.starts_with("updated:") {
                    w.update(line.as_bytes());
                    w.update(b"\n");
                }
            }
        }
    }
    w.update(b"\0");
    w.update(goal::objective(g).as_bytes());
    for c in goal::constraints(g).iter().chain(goal::acceptance(g).iter()) {
        w.update(c.as_bytes());
    }
    // The body only: `updated:`/`head:` in the frontmatter move on every
    // checkpoint and say nothing about progress.
    let mut t = Fnv::new();
    t.update(state.body.as_bytes());
    (w.hex(), t.hex())
}

struct Guard {
    goal: String,
    work: String,
    talk: String,
    talk_only: u32,
    nudges: u64,
    seen: Vec<String>,
}

impl Guard {
    fn load(st: &Store, goal_id: &str) -> Guard {
        let text = st.read(GUARD).unwrap_or_default();
        let mut f = text.trim().split('\t');
        let g = Guard {
            goal: f.next().unwrap_or("").to_string(),
            work: f.next().unwrap_or("").to_string(),
            talk: f.next().unwrap_or("").to_string(),
            talk_only: f.next().and_then(|n| n.parse().ok()).unwrap_or(0),
            nudges: f.next().and_then(|n| n.parse().ok()).unwrap_or(0),
            seen: f.next().unwrap_or("").split(',').filter(|x| !x.is_empty()).map(|x| x.to_string()).collect(),
        };
        if g.goal == goal_id {
            g
        } else {
            Guard { goal: goal_id.to_string(), work: String::new(), talk: String::new(), talk_only: 0, nudges: 0, seen: Vec::new() }
        }
    }
    fn save(&self, st: &Store) {
        let _ = st.write(
            GUARD,
            &format!("{}\t{}\t{}\t{}\t{}\t{}\n", self.goal, self.work, self.talk, self.talk_only, self.nudges, self.seen.join(",")),
        );
    }
}

/// `Some(reason)` to keep the model working, `None` to let it stop.
///
/// The model may stop when nothing moved since the last nudge, when the
/// tree/memory came back to a state already seen (a loop), or when only the
/// checkpoint wording changed for more than TALK_LIMIT nudges in a row.
/// There is no fixed cap: productive work continues as long as it produces
/// new states.
pub fn stop_decision(st: &Store) -> Option<String> {
    let g = goal::load_goal(st)?;
    if !goal::is_open(&g) || g.get("auto") == Some("off") {
        return None;
    }
    let state = goal::load_state_of(st, Some(&g));
    let next = goal::next(&state);
    if next.trim().is_empty() {
        return None;
    }
    let (work, talk) = progress(st, &g, &state);
    let mut guard = Guard::load(st, &goal::id(&g));
    let new_work = work != guard.work && !guard.seen.contains(&work);
    if new_work {
        guard.talk_only = 0;
        guard.seen.push(work.clone());
        if guard.seen.len() > SEEN {
            guard.seen.remove(0);
        }
    } else if talk != guard.talk && guard.talk_only < TALK_LIMIT {
        guard.talk_only += 1;
    } else {
        guard.work = work;
        guard.talk = talk;
        guard.save(st);
        return None;
    }
    guard.work = work;
    guard.talk = talk;
    guard.nudges += 1;
    guard.save(st);
    let gid = goal::id(&g);
    let how = brief::with_exe(&goal::bind(
        "Keep working toward this goal. Record progress with `saipen checkpoint`. \
         When it is achieved and verified, run `saipen goal done`. If only a genuine external \
         dependency blocks you, run `saipen goal block \"<what and who>\"`. If the user asked \
         you to stop or pause, run `saipen goal pause`. If this is not the goal you were working \
         on, another session replaced yours: do not carry your work into this one; read `saipen goal` \
         and tell the user.",
        &gid,
    ));
    Some(format!(
        "SAIPEN: goal {} is still open: {}\nCheckpointed next step: {}\n{}",
        gid,
        goal::headline(&g),
        store::one_line(&next),
        how
    ))
}
