//! Claude Code adapter. Reads the hook payload on stdin and answers in the
//! host's own hook protocol. Kept apart from the core: the core never knows
//! which host is calling.
//!
//! SessionStart (startup, resume, clear, compact): inject the brief.
//! Stop: while the goal is open, autonomous and progressing, ask the model to
//!       continue instead of ending the turn. Progress is measured, not
//!       trusted: if nothing in the tree, goal or checkpoint changed since the
//!       last nudge, the stop is allowed, so a stuck agent can never loop.

use crate::brief;
use crate::check;
use crate::goal;
use crate::json::{self, esc};
use crate::shortcuts;
use crate::store::{self, Fnv, Store};
use std::io::Read;
use std::path::PathBuf;

pub const GUARD: &str = ".stop-guard";
const MAX_NUDGES: u32 = 40;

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
            if let Some(reason) = stop_decision(&st) {
                println!("{{\"decision\":\"block\",\"reason\":{}}}", esc(&reason));
            }
            0
        }
        "UserPromptSubmit" => {
            // Silent unless the whole message is a shortcut.
            if let Some(text) = prompt_shortcut(&st, payload.str_of("prompt").unwrap_or("")) {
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
            Some(brief::with_exe(shortcuts::NEW_GOAL))
        }
        shortcuts::Cc::Resume => {
            let resumable = goal::load_goal(st).map(|g| g.get("status") != Some("done")).unwrap_or(false);
            if !resumable {
                return Some(brief::with_exe("SAIPEN cc: there is no open goal. Continue the work in progress from this conversation; if it spans sessions, record it with `saipen goal set \"...\"`."));
            }
            let _ = goal::set_flag(st, Some("open"), Some("on"), None);
            Some(brief::with_exe(shortcuts::RESUME))
        }
    }
}

/// `Some(reason)` to keep the model working, `None` to let it stop.
pub fn stop_decision(st: &Store) -> Option<String> {
    let g = goal::load_goal(st)?;
    if !goal::is_open(&g) || g.get("auto") == Some("off") {
        return None;
    }
    let state = goal::load_state(st);
    let next = store::section(&state.body, "Next");
    if next.trim().is_empty() {
        return None;
    }
    let mut h = Fnv::new();
    h.update(check::fingerprint(&st.root).as_bytes());
    h.update(st.read(goal::GOAL).unwrap_or_default().as_bytes());
    h.update(st.read(goal::STATE).unwrap_or_default().as_bytes());
    let key = h.hex();
    let goal_id = g.get("created").unwrap_or("").to_string();

    let guard = st.read(GUARD).unwrap_or_default();
    let mut f = guard.trim().split('\t');
    let (g_id, g_key, g_n) = (f.next().unwrap_or(""), f.next().unwrap_or(""), f.next().and_then(|n| n.parse::<u32>().ok()).unwrap_or(0));
    let count = if g_id == goal_id { g_n } else { 0 };
    if g_id == goal_id && g_key == key {
        return None; // nothing moved since the last nudge: let it stop
    }
    if count >= MAX_NUDGES {
        return None;
    }
    let _ = st.write(GUARD, &format!("{}\t{}\t{}\n", goal_id, key, count + 1));
    let how = brief::with_exe(
        "Keep working toward the goal. Record progress with `saipen checkpoint`. \
         When it is achieved and verified, run `saipen goal done`. If only a genuine external \
         dependency blocks you, run `saipen goal block \"<what and who>\"`. If the user asked \
         you to stop or pause, run `saipen goal pause`.",
    );
    Some(format!("SAIPEN: the goal is still open. Checkpointed next step: {}\n{}", store::one_line(&next), how))
}
