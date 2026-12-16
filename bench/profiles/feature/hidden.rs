use principles::parse_principles;

fn v(x: &[&str]) -> Vec<String> { x.iter().map(|s| s.to_string()).collect() }

#[test]
fn empty_is_empty_list() {
    assert_eq!(parse_principles(""), Ok(vec![]));
    assert_eq!(parse_principles("  "), Ok(vec![]));
}

#[test]
fn stray_commas_and_spaces() {
    assert_eq!(parse_principles(" ,evidence-first,, quality-over-time , "), Ok(v(&["evidence-first", "quality-over-time"])));
}

#[test]
fn order_kept() {
    assert_eq!(parse_principles("yagni-kiss, rust-first"), Ok(v(&["yagni-kiss", "rust-first"])));
}

#[test]
fn every_unknown_named() {
    let e = parse_principles("speed, rust-first, magic").unwrap_err();
    assert!(e.contains("`speed`") && e.contains("`magic`"), "{e}");
    assert!(!e.contains("`rust-first`"), "{e}");
}

#[test]
fn case_matters() {
    assert!(parse_principles("Rust-First").is_err());
}

#[test]
fn all_four() {
    assert_eq!(parse_principles("rust-first, quality-over-time, evidence-first, yagni-kiss").map(|x| x.len()), Ok(4));
}
