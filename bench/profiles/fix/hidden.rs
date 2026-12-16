use docparse::Doc;

fn norm(s: &str) -> String { s.replace("\r\n", "\n") }

#[test]
fn keep_no_frontmatter() {
    let d = Doc::parse("just text\n");
    assert!(d.meta.is_empty());
    assert_eq!(d.body, "just text\n");
}

#[test]
fn keep_unclosed_is_all_body() {
    let t = "---\nkey: v\nno end\n";
    let d = Doc::parse(t);
    assert!(d.meta.is_empty());
    assert_eq!(d.body, t);
}

#[test]
fn keep_value_with_colon() {
    let d = Doc::parse("---\nurl: http://x:8080/a\n---\n");
    assert_eq!(d.get("url"), Some("http://x:8080/a"));
}

#[test]
fn keep_blank_line_after_frontmatter() {
    let d = Doc::parse("---\nk: v\n---\n\nbody\n");
    assert_eq!(d.body, "body\n");
}

#[test]
fn crlf_body_kept() {
    let d = Doc::parse("---\r\nk: v\r\n---\r\nline one\r\nline two\r\n");
    assert_eq!(d.get("k"), Some("v"));
    assert_eq!(norm(&d.body).trim_end(), "line one\nline two");
}

#[test]
fn crlf_values_have_no_carriage_return() {
    let d = Doc::parse("---\r\na: 1\r\nb: two words\r\n---\r\n");
    assert_eq!(d.meta, vec![("a".to_string(), "1".to_string()), ("b".to_string(), "two words".to_string())]);
}

#[test]
fn crlf_unclosed_is_all_body() {
    let t = "---\r\nkey: v\r\nno end\r\n";
    let d = Doc::parse(t);
    assert!(d.meta.is_empty());
    assert_eq!(norm(&d.body), norm(t));
}
