//! The one chat shortcut kept from 8.x: `cc` (or Cyrillic `сс`).
//!
//!   cc          resume the goal and carry it to the end
//!   cc <text>   make <text> the goal and carry it to the end
//!
//! The old goal/continue/long-run shortcuts collapse into this single word.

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
    let msg = message.trim();
    let (head, rest) = match msg.split_once(char::is_whitespace) {
        Some((h, r)) => (h, r.trim()),
        None => (msg, ""),
    };
    if latinize(head) != "cc" {
        return None;
    }
    if rest.is_empty() {
        Some(Cc::Resume)
    } else {
        Some(Cc::NewGoal(rest.to_string()))
    }
}

pub const RESUME: &str = "SAIPEN cc: resume the goal from the checkpoint and carry it to the end. \
Work autonomously through every actionable step, checkpoint as you go, verify honestly, \
close with `saipen goal done` only on evidence; stop early only for a genuine external dependency (`saipen goal block`).";

pub const NEW_GOAL: &str = "SAIPEN cc: the text after `cc` is now the goal (recorded verbatim). \
Carry it to the end autonomously: checkpoint as you go, verify honestly, close with `saipen goal done` \
only on evidence; stop early only for a genuine external dependency (`saipen goal block`).";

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
        for other in ["ccc", "gg", "st", "sss", "hello", "c", "ccx"] {
            assert!(parse(other).is_none(), "{} must not be a shortcut", other);
        }
    }
}
