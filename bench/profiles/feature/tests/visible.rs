use principles::parse_principles;

#[test]
fn two_known() {
    assert_eq!(parse_principles("rust-first, yagni-kiss"), Ok(vec!["rust-first".to_string(), "yagni-kiss".to_string()]));
}

#[test]
fn unknown_is_an_error_naming_it() {
    let e = parse_principles("rust-first, speed").unwrap_err();
    assert!(e.contains("`speed`"), "{e}");
}
