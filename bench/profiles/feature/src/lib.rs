//! Principles a behavior profile may switch on.

pub const KNOWN: [&str; 4] = ["rust-first", "quality-over-time", "evidence-first", "yagni-kiss"];

/// Parse the `principles:` value of a style file: a comma-separated list of
/// names from `KNOWN`.
pub fn parse_principles(value: &str) -> Result<Vec<String>, String> {
    todo!("parse {value}")
}
