//! Verification evidence. `saipen check` runs the project's own commands and
//! records exit code, duration and a fingerprint of the working tree, so a
//! PASS can later be matched against the tree it was earned on. SAIPEN
//! never judges output; the project's tools do.

use crate::store::{self, Fnv, Store};
use std::path::Path;
use std::process::{Command, Stdio};
use std::time::Instant;

pub const CHECKS: &str = "checks";
pub const LOG: &str = "checks.log";
pub const LAST: &str = "last-check.log";

pub struct Run {
    pub ts: String,
    pub fingerprint: String,
    pub exit: i32,
    pub ms: u128,
    pub cmd: String,
}

/// Commands from `.saipen0/checks`, one per line, `#` comments.
pub fn configured(st: &Store) -> Vec<String> {
    st.read(CHECKS)
        .unwrap_or_default()
        .lines()
        .map(|l| l.trim())
        .filter(|l| !l.is_empty() && !l.starts_with('#'))
        .map(|l| l.to_string())
        .collect()
}

pub fn runs(st: &Store) -> Vec<Run> {
    st.read(LOG)
        .unwrap_or_default()
        .lines()
        .filter_map(|l| {
            let mut f = l.splitn(5, '\t');
            Some(Run {
                ts: f.next()?.to_string(),
                fingerprint: f.next()?.to_string(),
                exit: f.next()?.parse().ok()?,
                ms: f.next()?.parse().ok()?,
                cmd: f.next()?.to_string(),
            })
        })
        .collect()
}

fn git(root: &Path, args: &[&str]) -> Option<Vec<u8>> {
    let out = Command::new("git")
        .arg("-C")
        .arg(root)
        .args(["-c", "core.quotepath=off"])
        .args(args)
        .stdin(Stdio::null())
        .stderr(Stdio::null())
        .output()
        .ok()?;
    if out.status.success() {
        Some(out.stdout)
    } else {
        None
    }
}

pub fn git_head(root: &Path) -> Option<String> {
    let h = git(root, &["rev-parse", "--short", "HEAD"])?;
    Some(String::from_utf8_lossy(&h).trim().to_string())
}

const EXCLUDE: &str = ":(exclude).saipen0";
const MAX_FILES: usize = 200_000;

/// Directories a non-git fingerprint never enters: version control, SAIPEN
/// state of either generation, and well-known caches and build outputs.
const SKIP_DIRS: &[&str] = &[
    ".git", ".hg", ".svn", ".saipen0", ".saipen", "target", "node_modules", "__pycache__", ".venv", "venv",
    ".tox", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".gradle", ".idea", ".vs",
];

/// Content fingerprint of the working tree, `.saipen0/` excluded so that
/// bookkeeping never invalidates evidence. Git trees: the base commit (the
/// empty tree while HEAD is unborn), the diff of the working tree against it
/// and the contents of untracked files. Otherwise a walk of file contents.
/// Any input that cannot be read makes the whole fingerprint an error: an
/// incomplete fingerprint would let evidence outlive a change it never saw.
pub fn fingerprint(root: &Path) -> Result<String, String> {
    let mut h = Fnv::new();
    let in_git = git(root, &["rev-parse", "--is-inside-work-tree"]).map(|o| o.starts_with(b"true")).unwrap_or(false);
    if in_git {
        h.update(b"git\0");
        let base = match git(root, &["rev-parse", "--verify", "-q", "HEAD^{commit}"]) {
            Some(b) => b,
            None => git(root, &["hash-object", "-t", "tree", "--stdin"]).ok_or("git cannot name the empty tree")?,
        };
        let base = String::from_utf8_lossy(&base).trim().to_string();
        if base.is_empty() {
            return Err("git returned no base commit".into());
        }
        h.update(base.as_bytes());
        h.update(b"\0");
        let diff = git(root, &["diff", &base, "--binary", "--no-ext-diff", "--no-textconv", "--no-color", "--", ".", EXCLUDE])
            .ok_or("git diff failed")?;
        h.update(&diff);
        let others = git(root, &["ls-files", "-z", "--others", "--exclude-standard", "--", ".", EXCLUDE]).ok_or("git ls-files failed")?;
        for name in others.split(|b| *b == 0).filter(|n| !n.is_empty()) {
            h.update(b"\0");
            h.update(name);
            h.update(b"\0");
            if name.ends_with(b"/") {
                continue; // a nested repository: git reports the directory only
            }
            let rel = String::from_utf8_lossy(name).to_string();
            let bytes = store::patient(|| std::fs::read(root.join(&rel))).map_err(|e| format!("cannot read {}: {}", rel, e))?;
            h.update(&bytes);
        }
        return Ok(h.hex());
    }
    h.update(b"walk\0");
    let mut files = Vec::new();
    walk(root, root, &mut files, 0)?;
    files.sort();
    for rel in &files {
        h.update(rel.as_bytes());
        h.update(b"\0");
        let bytes = store::patient(|| std::fs::read(root.join(rel))).map_err(|e| format!("cannot read {}: {}", rel, e))?;
        h.update(&bytes);
    }
    Ok(h.hex())
}

fn walk(root: &Path, dir: &Path, out: &mut Vec<String>, depth: usize) -> Result<(), String> {
    if depth > 64 {
        return Err(format!("directory nesting deeper than 64 at {}", dir.display()));
    }
    let rd = std::fs::read_dir(dir).map_err(|e| format!("cannot list {}: {}", dir.display(), e))?;
    for e in rd {
        let e = e.map_err(|e| format!("cannot list {}: {}", dir.display(), e))?;
        let name = e.file_name().to_string_lossy().to_string();
        let p = e.path();
        let t = e.file_type().map_err(|e| format!("cannot stat {}: {}", p.display(), e))?;
        let rel = p.strip_prefix(root).map(|r| r.to_string_lossy().replace('\\', "/")).unwrap_or_default();
        if t.is_dir() {
            if !SKIP_DIRS.contains(&name.as_str()) {
                walk(root, &p, out, depth + 1)?;
            }
        } else if t.is_symlink() {
            // Linked files count by content; linked directories by name only,
            // so a link cycle cannot hang the walk.
            if std::fs::metadata(&p).map(|m| m.is_file()).unwrap_or(false) {
                out.push(rel);
            }
        } else {
            out.push(rel);
        }
        if out.len() > MAX_FILES {
            return Err(format!("more than {} files; add a .gitignore'd git repository or narrow the project", MAX_FILES));
        }
    }
    Ok(())
}

/// Why a recorded run does not count for the current tree.
pub fn why_not_current(fingerprint: &str, ts: &str) -> String {
    if fingerprint.starts_with("moved") {
        "the tree changed while it ran".into()
    } else if fingerprint.starts_with("unknown") {
        "the tree could not be fingerprinted when it ran".into()
    } else {
        format!("stale (tree changed since {})", ts)
    }
}

fn shell(cmd: &str) -> Command {
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        let mut c = Command::new("cmd");
        c.args(["/D", "/S", "/C"]).raw_arg(format!("\"{}\"", cmd));
        c
    }
    #[cfg(not(windows))]
    {
        let mut c = Command::new("sh");
        c.args(["-c", cmd]);
        c
    }
}

/// Run each command in the project root and record it. A run counts as
/// evidence for a tree only if the tree had the same fingerprint before and
/// after it; otherwise it is recorded as `moved` (or `unknown`) and can never
/// match any tree, even one that later looks the same again.
pub fn run(st: &Store, cmds: &[String]) -> Result<Vec<Run>, String> {
    let mut transcript = String::new();
    let mut results = Vec::new();
    let mut before = fingerprint(&st.root);
    for cmd in cmds {
        let started = Instant::now();
        let out = shell(cmd)
            .current_dir(&st.root)
            .stdin(Stdio::null())
            .output()
            .map_err(|e| format!("cannot start `{}`: {}", cmd, e))?;
        let ms = started.elapsed().as_millis();
        let exit = out.status.code().unwrap_or(-1);
        let after = fingerprint(&st.root);
        let fp = match (&before, &after) {
            (Ok(a), Ok(b)) if a == b => a.clone(),
            (Ok(_), Ok(_)) => "moved".to_string(),
            (Err(_), _) | (_, Err(_)) => "unknown".to_string(),
        };
        let text = format!("{}{}", String::from_utf8_lossy(&out.stdout), String::from_utf8_lossy(&out.stderr));
        transcript.push_str(&format!("$ {}\n{}\n[exit {} in {} ms]\n", cmd, text.trim_end(), exit, ms));
        if fp == "moved" {
            transcript.push_str("[warning: the working tree changed while this ran; it is not evidence for any tree]\n");
        } else if fp == "unknown" {
            let why = before.as_ref().err().or(after.as_ref().err()).cloned().unwrap_or_default();
            transcript.push_str(&format!("[warning: no fingerprint ({}); this run is not evidence]\n", why));
        }
        transcript.push('\n');
        let run = Run { ts: store::now_utc(), fingerprint: fp, exit, ms, cmd: store::one_line(cmd) };
        st.append(LOG, &format!("{}\t{}\t{}\t{}\t{}\n", run.ts, run.fingerprint, run.exit, run.ms, run.cmd))
            .map_err(|e| e.to_string())?;
        results.push(run);
        before = after;
    }
    st.write(LAST, &transcript).map_err(|e| e.to_string())?;
    Ok(results)
}

/// Last lines of the last check transcript, for the terminal.
pub fn tail(st: &Store, lines: usize) -> String {
    let t = st.read(LAST).unwrap_or_default();
    let all: Vec<&str> = t.lines().collect();
    all[all.len().saturating_sub(lines)..].join("\n")
}
