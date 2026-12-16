//! Files on disk: project discovery, atomic writes, frontmatter documents,
//! markdown sections and UTC time. Everything SAIPEN keeps is plain text that
//! a human or a model can read and edit directly.

use std::fs;
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

/// Transitional project store directory: what `init` creates until the
/// switch to the canonical name.
pub const DIR: &str = ".saipen0";

/// Canonical project store directory. The 8.x generation used the same name,
/// so a REBIRTH store carries the marker file `format` holding `FORMAT`; an
/// unmarked `.saipen/` is 8.x history and is never written as a store.
pub const CANONICAL: &str = ".saipen";
pub const MARKER: &str = "format";
pub const FORMAT: &str = "saipen-rebirth 1";

/// What a project directory holds.
#[derive(Debug, PartialEq)]
pub enum Layout {
    /// No store of either generation.
    Plain,
    /// An 8.x `.saipen/` only.
    Legacy,
    /// `.saipen0/` only.
    Transitional,
    /// An 8.x `.saipen/` and a `.saipen0/` store.
    Both,
    /// A marked `.saipen/`.
    Canonical,
    /// A marked `.saipen/` and a stray `.saipen0/` beside it (an older binary
    /// wrote it): the canonical store is used, `saipen migrate` merges the stray.
    Parallel,
    /// Neither generation can be read safely; why.
    Damaged(String),
}

impl Layout {
    pub fn name(&self) -> &'static str {
        match self {
            Layout::Plain => "plain",
            Layout::Legacy => "legacy",
            Layout::Transitional => "transitional",
            Layout::Both => "both",
            Layout::Canonical => "canonical",
            Layout::Parallel => "parallel",
            Layout::Damaged(_) => "damaged",
        }
    }
}

/// The layout of `root` (only `root`, no walk upward).
pub fn layout(root: &Path) -> Layout {
    let t = root.join(DIR);
    let c = root.join(CANONICAL);
    if t.exists() && !t.is_dir() {
        return Layout::Damaged(format!("{} is not a directory", DIR));
    }
    let transitional = t.is_dir() && !is_user_home(&t);
    if !c.exists() || is_user_home(&c) {
        return if transitional { Layout::Transitional } else { Layout::Plain };
    }
    if !c.is_dir() {
        return Layout::Damaged(format!("{} is not a directory", CANONICAL));
    }
    let m = c.join(MARKER);
    if !m.exists() {
        return if transitional { Layout::Both } else { Layout::Legacy };
    }
    let Some(text) = read_text(&m) else {
        return Layout::Damaged(format!("{}/{} cannot be read", CANONICAL, MARKER));
    };
    let line = text.lines().next().unwrap_or("").trim();
    if line != FORMAT {
        return Layout::Damaged(format!("{}/{} says `{}`; this saipen reads format `{}`", CANONICAL, MARKER, line, FORMAT));
    }
    if transitional {
        Layout::Parallel
    } else {
        Layout::Canonical
    }
}

pub const LOCK: &str = ".lock";

/// A symbolic link or junction (any name-surrogate reparse point on
/// Windows): never followed, moved into or deleted through.
pub fn is_link(p: &Path) -> bool {
    fs::symlink_metadata(p).is_ok_and(|m| m.file_type().is_symlink())
}

/// Whether `dir` is a user's SAIPEN home rather than a project store: the
/// one `SAIPEN0_HOME` names, or `.saipen0` in this account's home directory,
/// where the user-level journal, style and installed binaries live. The
/// account home's `.saipen` (the 8.x home) counts too: the account's home
/// folder is never a project, so neither name there is ever read or written
/// as a project store.
pub fn is_user_home(dir: &Path) -> bool {
    let mut homes: Vec<PathBuf> = Vec::new();
    if let Some(h) = std::env::var_os("SAIPEN0_HOME").filter(|h| !h.is_empty()) {
        homes.push(PathBuf::from(h));
    }
    for k in ["USERPROFILE", "HOME"] {
        if let Some(h) = std::env::var_os(k).filter(|h| !h.is_empty()) {
            homes.push(PathBuf::from(&h).join(DIR));
            homes.push(PathBuf::from(&h).join(CANONICAL));
        }
    }
    let real = |p: &Path| fs::canonicalize(p).ok();
    let d = real(dir);
    homes.iter().any(|h| match (&d, real(h)) {
        (Some(a), Some(b)) => *a == b,
        _ => h.as_path() == dir,
    })
}

/// Held store lock; released on drop.
pub struct Lock(#[allow(dead_code)] fs::File);

pub struct Store {
    pub root: PathBuf,
    pub dir: PathBuf,
}

impl Store {
    /// The transitional store of `root` (`.saipen0/`).
    pub fn at(root: &Path) -> Store {
        Store { root: root.to_path_buf(), dir: root.join(DIR) }
    }

    /// The canonical store of `root` (`.saipen/`).
    pub fn canonical(root: &Path) -> Store {
        Store { root: root.to_path_buf(), dir: root.join(CANONICAL) }
    }

    /// The store directory's name, for messages (`.saipen` or `.saipen0`).
    pub fn name(&self) -> String {
        self.dir.file_name().map(|n| n.to_string_lossy().to_string()).unwrap_or_default()
    }

    /// Walk up from `start` to the nearest directory holding a store: a
    /// marked `.saipen/` first, else `.saipen0/`. An unmarked `.saipen/` is
    /// 8.x history, not a store. A damaged layout stops the walk with an
    /// error: binding a parent's store instead would be worse. The user's
    /// SAIPEN home is never a store, though it carries the same name: it
    /// would bind every project below the home directory to the user's
    /// journal and binaries, and fingerprint the whole home for evidence.
    pub fn locate(start: &Path) -> Result<Option<Store>, String> {
        let mut cur = Some(start);
        while let Some(p) = cur {
            match layout(p) {
                Layout::Canonical | Layout::Parallel => return Ok(Some(Store::canonical(p))),
                Layout::Transitional | Layout::Both => return Ok(Some(Store::at(p))),
                Layout::Damaged(why) => return Err(format!("damaged SAIPEN store at {}: {}", p.display(), why)),
                Layout::Plain | Layout::Legacy => cur = p.parent(),
            }
        }
        Ok(None)
    }

    pub fn find(start: &Path) -> Option<Store> {
        Store::locate(start).ok().flatten()
    }

    pub fn path(&self, rel: &str) -> PathBuf {
        self.dir.join(rel)
    }

    pub fn read(&self, rel: &str) -> Option<String> {
        read_text(&self.path(rel))
    }

    pub fn write(&self, rel: &str, text: &str) -> io::Result<()> {
        write_atomic(&self.path(rel), text)
    }

    /// Exclusive lock on the store for one read-modify-write. The OS drops
    /// it when the process ends, so a crash never leaves a stale lock.
    pub fn lock(&self) -> Result<Lock, String> {
        fs::create_dir_all(&self.dir).map_err(|e| e.to_string())?;
        lock_file(&self.dir.join(LOCK))
    }

    pub fn append(&self, rel: &str, text: &str) -> io::Result<()> {
        let p = self.path(rel);
        if let Some(d) = p.parent() {
            fs::create_dir_all(d)?;
        }
        let mut f = fs::OpenOptions::new().create(true).append(true).open(p)?;
        f.write_all(text.as_bytes())
    }
}

/// Exclusive OS lock on the file `p` (created if absent), waited for up to
/// 20 s; released on drop or when the process ends.
pub fn lock_file(p: &Path) -> Result<Lock, String> {
    let f = patient(|| fs::OpenOptions::new().create(true).truncate(false).read(true).write(true).open(p))
        .map_err(|e| format!("cannot open {}: {}", p.display(), e))?;
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(20);
    loop {
        match f.try_lock() {
            Ok(()) => return Ok(Lock(f)),
            Err(fs::TryLockError::WouldBlock) if std::time::Instant::now() < deadline => {
                std::thread::sleep(std::time::Duration::from_millis(5));
            }
            Err(fs::TryLockError::WouldBlock) => {
                return Err(format!("{} is held by another saipen process for over 20 s", p.display()))
            }
            Err(fs::TryLockError::Error(e)) => return Err(format!("cannot lock {}: {}", p.display(), e)),
        }
    }
}

/// Read a text file, normalising CRLF to LF and dropping a UTF-8 BOM.
pub fn read_text(p: &Path) -> Option<String> {
    let raw = patient(|| fs::read(p)).ok()?;
    let s = String::from_utf8_lossy(&raw);
    let s = s.strip_prefix('\u{feff}').unwrap_or(&s);
    Some(s.replace("\r\n", "\n"))
}

/// Write through a temp file in the same directory and rename over the
/// target, so a crash leaves either the old or the new file, never half of
/// one. Windows can refuse the rename for a moment while another process
/// (indexer, antivirus, editor) holds the target; retry briefly.
pub fn write_atomic(path: &Path, text: &str) -> io::Result<()> {
    let dir = path.parent().unwrap_or(Path::new("."));
    fs::create_dir_all(dir)?;
    let name = path.file_name().and_then(|n| n.to_str()).unwrap_or("file");
    let tmp = dir.join(format!(".{}.{}.tmp", name, std::process::id()));
    {
        let mut f = fs::File::create(&tmp)?;
        f.write_all(text.as_bytes())?;
        f.sync_all()?;
    }
    patient(|| fs::rename(&tmp, path)).map_err(|e| {
        let _ = fs::remove_file(&tmp);
        e
    })
}

/// Windows reports a file briefly held by another process (indexer,
/// antivirus, editor, a reader without delete sharing) as access denied or
/// a sharing violation. That is contention, not absence: look again, many
/// short times (5 ms doubling to 50 ms, 40 looks, about 1.8 s), and give up
/// only then. A missing file is answered at once.
pub fn patient<T>(mut op: impl FnMut() -> io::Result<T>) -> io::Result<T> {
    let mut wait = 5u64;
    let mut looks = 0;
    loop {
        match op() {
            Err(e) if looks < 40 && contended(&e) => {
                looks += 1;
                std::thread::sleep(std::time::Duration::from_millis(wait));
                wait = (wait * 2).min(50);
            }
            other => return other,
        }
    }
}

fn contended(e: &io::Error) -> bool {
    if e.kind() == io::ErrorKind::PermissionDenied {
        return true;
    }
    // ERROR_SHARING_VIOLATION (32), ERROR_LOCK_VIOLATION (33)
    cfg!(windows) && matches!(e.raw_os_error(), Some(32) | Some(33))
}

// ---------------------------------------------------------------- documents

/// A markdown file with an optional flat `key: value` frontmatter block.
#[derive(Default, Clone)]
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

    pub fn render(&self) -> String {
        let mut out = String::new();
        if !self.meta.is_empty() {
            out.push_str("---\n");
            for (k, v) in &self.meta {
                out.push_str(k);
                out.push_str(": ");
                out.push_str(v);
                out.push('\n');
            }
            out.push_str("---\n\n");
        }
        out.push_str(self.body.trim_end());
        out.push('\n');
        out
    }

    pub fn get(&self, key: &str) -> Option<&str> {
        self.meta.iter().find(|(k, _)| k == key).map(|(_, v)| v.as_str())
    }

    /// Every value of a repeated key, unescaped (see `push`).
    pub fn all(&self, key: &str) -> Vec<String> {
        self.meta.iter().filter(|(k, _)| k == key).map(|(_, v)| unescape(v)).collect()
    }

    /// Append a repeated key. The value keeps its line breaks, escaped as
    /// `\n` (and `\` as `\\`), so nothing the user wrote is lost.
    pub fn push(&mut self, key: &str, value: &str) {
        self.meta.push((key.to_string(), escape(value.trim())));
    }

    pub fn set(&mut self, key: &str, value: &str) {
        let v = one_line(value);
        if let Some(slot) = self.meta.iter_mut().find(|(k, _)| k == key) {
            slot.1 = v;
        } else {
            self.meta.push((key.to_string(), v));
        }
    }
}

pub fn escape(s: &str) -> String {
    let mut o = String::with_capacity(s.len());
    for c in s.chars() {
        match c {
            '\\' => o.push_str("\\\\"),
            '\n' => o.push_str("\\n"),
            '\r' => {}
            c => o.push(c),
        }
    }
    o
}

pub fn unescape(s: &str) -> String {
    let mut o = String::with_capacity(s.len());
    let mut it = s.chars();
    while let Some(c) = it.next() {
        if c != '\\' {
            o.push(c);
            continue;
        }
        match it.next() {
            Some('n') => o.push('\n'),
            Some('\\') => o.push('\\'),
            Some(x) => {
                o.push('\\');
                o.push(x);
            }
            None => o.push('\\'),
        }
    }
    o
}

/// User text as stored: CRLF to LF, trailing whitespace and leading blank
/// lines dropped; everything in between is kept byte for byte.
pub fn normalize_text(s: &str) -> String {
    let s = s.replace("\r\n", "\n");
    let mut start = 0;
    for line in s.split_inclusive('\n') {
        if line.trim().is_empty() {
            start += line.len();
        } else {
            break;
        }
    }
    s[start.min(s.len())..].trim_end().to_string()
}

pub fn one_line(s: &str) -> String {
    s.split_whitespace().collect::<Vec<_>>().join(" ")
}

// ----------------------------------------------------------------- sections

/// Content under `## name` up to the next `## ` heading, trimmed.
pub fn section(body: &str, name: &str) -> String {
    let mut out = Vec::new();
    let mut inside = false;
    for line in body.lines() {
        if let Some(h) = line.strip_prefix("## ") {
            inside = h.trim().eq_ignore_ascii_case(name);
            continue;
        }
        if inside {
            out.push(line);
        }
    }
    out.join("\n").trim().to_string()
}

/// Replace (or append) the content of `## name`, keeping other sections.
pub fn set_section(body: &str, name: &str, content: &str) -> String {
    let mut out: Vec<String> = Vec::new();
    let mut inside = false;
    let mut found = false;
    for line in body.lines() {
        if let Some(h) = line.strip_prefix("## ") {
            if inside {
                inside = false;
            }
            if h.trim().eq_ignore_ascii_case(name) {
                inside = true;
                found = true;
                out.push(line.to_string());
                if !content.trim().is_empty() {
                    out.push(content.trim().to_string());
                }
                out.push(String::new());
                continue;
            }
        }
        if !inside {
            out.push(line.to_string());
        }
    }
    if !found {
        if out.last().map(|l| !l.is_empty()).unwrap_or(false) {
            out.push(String::new());
        }
        out.push(format!("## {}", name));
        if !content.trim().is_empty() {
            out.push(content.trim().to_string());
        }
        out.push(String::new());
    }
    // collapse runs of blank lines
    let mut clean: Vec<String> = Vec::new();
    for l in out {
        if l.is_empty() && clean.last().map(|p: &String| p.is_empty()).unwrap_or(true) {
            continue;
        }
        clean.push(l);
    }
    clean.join("\n").trim().to_string() + "\n"
}

/// Bullet lines (`- ...`) of a section.
pub fn bullets(text: &str) -> Vec<String> {
    text.lines()
        .filter_map(|l| l.trim_start().strip_prefix("- ").map(|s| s.to_string()))
        .collect()
}

// --------------------------------------------------------------------- time

pub fn unix_now() -> i64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs() as i64).unwrap_or(0)
}

pub fn now_utc() -> String {
    fmt_utc(unix_now())
}

pub fn fmt_utc(secs: i64) -> String {
    let days = secs.div_euclid(86_400);
    let rem = secs.rem_euclid(86_400);
    let (y, m, d) = civil_from_days(days);
    format!("{:04}-{:02}-{:02}T{:02}:{:02}:{:02}Z", y, m, d, rem / 3600, (rem % 3600) / 60, rem % 60)
}

/// Seconds since epoch for a timestamp written by `fmt_utc`.
pub fn parse_utc(s: &str) -> Option<i64> {
    let b = s.as_bytes();
    if b.len() < 20 || b[4] != b'-' || b[10] != b'T' {
        return None;
    }
    let n = |r: std::ops::Range<usize>| s.get(r)?.parse::<i64>().ok();
    let (y, mo, d) = (n(0..4)?, n(5..7)?, n(8..10)?);
    let (h, mi, se) = (n(11..13)?, n(14..16)?, n(17..19)?);
    Some(days_from_civil(y, mo, d) * 86_400 + h * 3600 + mi * 60 + se)
}

pub fn age(ts: &str) -> String {
    let Some(t) = parse_utc(ts) else { return "?".into() };
    let s = (unix_now() - t).max(0);
    match s {
        0..=89 => format!("{}s ago", s),
        90..=5399 => format!("{}m ago", s / 60),
        5400..=172_799 => format!("{}h ago", s / 3600),
        _ => format!("{}d ago", s / 86_400),
    }
}

fn civil_from_days(z: i64) -> (i64, i64, i64) {
    let z = z + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let y = yoe + era * 400 + if m <= 2 { 1 } else { 0 };
    (y, m, d)
}

fn days_from_civil(y: i64, m: i64, d: i64) -> i64 {
    let y = if m <= 2 { y - 1 } else { y };
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = y - era * 400;
    let mp = if m > 2 { m - 3 } else { m + 9 };
    let doy = (153 * mp + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

// ------------------------------------------------------------------ hashing

/// FNV-1a 64. Change detection only, never a security boundary.
#[derive(Clone, Copy)]
pub struct Fnv(u64);

impl Fnv {
    pub fn new() -> Fnv {
        Fnv(0xcbf2_9ce4_8422_2325)
    }
    pub fn update(&mut self, bytes: &[u8]) {
        for b in bytes {
            self.0 ^= *b as u64;
            self.0 = self.0.wrapping_mul(0x0100_0000_01b3);
        }
    }
    pub fn hex(&self) -> String {
        format!("{:016x}", self.0)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn utc_roundtrip() {
        for secs in [0i64, 951_782_400, 1_766_000_000, 4_102_444_800] {
            assert_eq!(parse_utc(&fmt_utc(secs)), Some(secs));
        }
        assert_eq!(fmt_utc(0), "1970-01-01T00:00:00Z");
        assert_eq!(fmt_utc(951_782_400), "2000-02-29T00:00:00Z");
    }

    #[test]
    fn frontmatter_roundtrip() {
        let mut d = Doc::parse("---\nstatus: open\nx: a: b\n---\n\n## Objective\nship it\n");
        assert_eq!(d.get("status"), Some("open"));
        assert_eq!(d.get("x"), Some("a: b"));
        d.set("status", "done\nwith newline");
        let again = Doc::parse(&d.render());
        assert_eq!(again.get("status"), Some("done with newline"));
        assert_eq!(section(&again.body, "objective"), "ship it");
        assert_eq!(Doc::parse("no meta").body, "no meta");
        assert_eq!(Doc::parse("---\nunclosed: yes\n").meta.len(), 0);
    }

    #[test]
    fn sections_replace_and_append() {
        let b = "## Next\nold\n\n## Done\n- a\n";
        let b = set_section(b, "Next", "new");
        assert_eq!(section(&b, "Next"), "new");
        assert_eq!(bullets(&section(&b, "Done")), vec!["a"]);
        let b = set_section(&b, "Notes", "- n1");
        assert_eq!(section(&b, "Notes"), "- n1");
        assert!(b.find("## Next").unwrap() < b.find("## Notes").unwrap());
    }

    /// A holder without delete sharing refuses the rename for a moment;
    /// the write must wait it out instead of failing (or, for a reader,
    /// reporting the file absent).
    #[cfg(windows)]
    #[test]
    fn write_and_read_wait_out_a_briefly_held_file() {
        use std::os::windows::fs::OpenOptionsExt;
        let dir = std::env::temp_dir().join(format!("saipen-hold-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        let target = dir.join("goal.md");
        fs::write(&target, "old").unwrap();
        let held = fs::OpenOptions::new().read(true).share_mode(0).open(&target).unwrap();
        let release = std::thread::spawn(move || {
            std::thread::sleep(std::time::Duration::from_millis(150));
            drop(held);
        });
        assert!(read_text(&target).is_some(), "a held file is not an absent file");
        write_atomic(&target, "new").unwrap();
        release.join().unwrap();
        assert_eq!(read_text(&target).as_deref(), Some("new"));
        let _ = fs::remove_dir_all(&dir);
    }
}
