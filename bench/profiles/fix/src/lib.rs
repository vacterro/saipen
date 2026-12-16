//! A markdown file with an optional flat `key: value` frontmatter block.

#[derive(Default, Clone, Debug, PartialEq)]
pub struct Doc {
    pub meta: Vec<(String, String)>,
    pub body: String,
}

impl Doc {
    pub fn parse(text: &str) -> Doc {
        let mut doc = Doc::default();
        let Some(rest) = text.strip_prefix("---\n") else {
            doc.body = text.to_string();
            return doc;
        };
        let mut consumed = 4;
        let mut closed = false;
        for line in rest.split_inclusive('\n') {
            consumed += line.len();
            let l = line.trim_end_matches('\n');
            if l == "---" {
                closed = true;
                break;
            }
            if let Some((k, v)) = l.split_once(':') {
                doc.meta.push((k.trim().to_string(), v.trim().to_string()));
            }
        }
        if !closed {
            return Doc { meta: Vec::new(), body: text.to_string() };
        }
        let body = &text[consumed.min(text.len())..];
        doc.body = body.strip_prefix('\n').unwrap_or(body).to_string();
        doc
    }

    pub fn get(&self, key: &str) -> Option<&str> {
        self.meta.iter().find(|(k, _)| k == key).map(|(_, v)| v.as_str())
    }
}
