use docparse::Doc;

#[test]
fn lf_frontmatter() {
    let d = Doc::parse("---\ncommunication: full\n---\nbody\n");
    assert_eq!(d.get("communication"), Some("full"));
    assert_eq!(d.body, "body\n");
}

#[test]
fn crlf_frontmatter() {
    let d = Doc::parse("---\r\ncommunication: full\r\npersonality: ded\r\n---\r\nbody\r\n");
    assert_eq!(d.get("communication"), Some("full"));
    assert_eq!(d.get("personality"), Some("ded"));
}
