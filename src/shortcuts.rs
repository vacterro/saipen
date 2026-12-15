//! The one chat shortcut kept from 8.x: `cc` (or Cyrillic `сс`).
//!
//!   cc          resume the goal and carry it to the end, until clean
//!   cc <text>   make <text> the goal and carry it to the end
//!
//! The old goal/continue/long-run shortcuts collapse into this single word.
//! `cc all`, `goal cc`, `/goal cc` and `goal cc all` are the same `cc`; a
//! `/goal`, `goal` or `Goal set:` prefix is dropped only when `cc` follows it.

/// Cyrillic look-alikes mapped to Latin, lowercased: `сс` == `cc`.
fn latinize(s: &str) -> String {
    s.chars()
        .map(|c| match c {
            'с' | 'С' => 'c',
            c => c.to_ascii_lowercase(),
        })
        .collect()
}

pub enum Cc {
    /// bare `cc`: resume
    Resume,
    /// `cc <text>`: new goal, verbatim
    NewGoal(String),
}

/// `Some` when the message is the shortcut, `None` for ordinary prose.
pub fn parse(message: &str) -> Option<Cc> {
    let mut msg = message.trim();
    // the host's `/goal cc` may arrive as "Goal set: cc"
    if let Some(rest) = msg.get(..9).filter(|p| p.eq_ignore_ascii_case("goal set:")).map(|_| msg[9..].trim()) {
        if latinize(split(rest).0) == "cc" {
            msg = rest;
        }
    }
    let (head, rest) = split(msg);
    if matches!(latinize(head).as_str(), "goal" | "/goal") && latinize(split(rest).0) == "cc" {
        msg = rest;
    }
    let (head, rest) = split(msg);
    if latinize(head) != "cc" {
        return None;
    }
    if rest.is_empty() || latinize(rest) == "all" {
        Some(Cc::Resume)
    } else {
        Some(Cc::NewGoal(rest.to_string()))
    }
}

fn split(s: &str) -> (&str, &str) {
    match s.split_once(char::is_whitespace) {
        Some((h, r)) => (h, r.trim()),
        None => (s, ""),
    }
}

/// The `cc` instruction. Every command in it carries `--goal <gid>`
/// (see `goal::bind`), so it can only ever act on the goal it names.
pub fn resume(gid: &str) -> String {
    format!(
        "SAIPEN cc: resume the goal {} from the checkpoint and carry it to the end, until it is done and clean. \
First reconcile the saved state with the project as it is: compare the checkpoint with the working tree (`git status`, recent changes) \
and the latest checks; work done after the last checkpoint counts, so do not redo it. \
Work autonomously through every actionable step, checkpoint as you go (`saipen checkpoint`), verify honestly, \
close with `saipen goal done` only on evidence. If one part is genuinely blocked, carry on with the other actionable parts; \
stop early only when everything left waits on an external dependency (`saipen goal block`).",
        gid
    )
}

pub fn new_goal(gid: &str) -> String {
    format!(
        "SAIPEN cc: the text after `cc` is now goal {} (recorded verbatim). \
Carry it to the end autonomously: checkpoint as you go (`saipen checkpoint`), verify honestly, close with `saipen goal done` \
only on evidence; stop early only for a genuine external dependency (`saipen goal block`).",
        gid
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_cc_and_its_cyrillic_twin() {
        assert!(matches!(parse("cc"), Some(Cc::Resume)));
        assert!(matches!(parse(" СС "), Some(Cc::Resume)));
        assert!(matches!(parse("сс"), Some(Cc::Resume)));
        match parse("cc port the parser to Rust") {
            Some(Cc::NewGoal(t)) => assert_eq!(t, "port the parser to Rust"),
            _ => panic!("cc <text> must set a goal"),
        }
        for alias in ["cc all", "goal cc", "/goal cc", "/GOAL СС", "goal cc all", "/goal cc ALL", "Goal set: cc", "goal set: сс all"] {
            assert!(matches!(parse(alias), Some(Cc::Resume)), "{} must resume", alias);
        }
        match parse("/goal cc port the parser") {
            Some(Cc::NewGoal(t)) => assert_eq!(t, "port the parser"),
            _ => panic!("/goal cc <text> must set a goal"),
        }
        for other in ["ccc", "gg", "st", "sss", "hello", "c", "ccx", "goal", "/goal", "goal port it", "/goal clear", "all cc", "Goal set: finish it"] {
            assert!(parse(other).is_none(), "{} must not be a shortcut", other);
        }
    }
}
