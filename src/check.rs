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

/// Outside the fingerprint: SAIPEN's store of either name (`.saipen0`, the
/// canonical or the 8.x `.saipen`) and the SAIHANDOFF inbox
/// (`audit/ingest/`, `audit/archive/`): delivering, claiming or archiving a
/// handoff is bookkeeping, not a change to the code a check ran on.
/// File systems that ignore case (Windows, macOS) may hold it as `Audit/Ingest`.
#[cfg(any(windows, target_os = "macos"))]
const EXCLUDES: [&str; 4] = [":(exclude).saipen0", ":(exclude).saipen", ":(exclude,icase)audit/ingest", ":(exclude,icase)audit/archive"];
#[cfg(not(any(windows, target_os = "macos")))]
const EXCLUDES: [&str; 4] = [":(exclude).saipen0", ":(exclude).saipen", ":(exclude)audit/ingest", ":(exclude)audit/archive"];

/// `head` followed by every exclusion pathspec.
fn excluding<'a>(head: &[&'a str]) -> Vec<&'a str> {
    head.iter().copied().chain(EXCLUDES).collect()
}

fn is_inbox(rel: &str) -> bool {
    let fold = cfg!(any(windows, target_os = "macos"));
    [crate::inbox::INGEST, crate::inbox::ARCHIVE].iter().any(|d| if fold { rel.eq_ignore_ascii_case(d) } else { rel == *d })
}
const MAX_FILES: usize = 200_000;

/// Directories a non-git fingerprint never enters: version control, SAIPEN
/// state of either generation, and well-known caches and build outputs.
const SKIP_DIRS: &[&str] = &[
    ".git", ".hg", ".svn", ".saipen0", ".saipen", "target", "node_modules", "__pycache__", ".venv", "venv",
    ".tox", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".gradle", ".idea", ".vs",
];

/// Content fingerprint of the working tree, `.saipen0/` and the handoff
/// inbox (`audit/ingest/`, `audit/archive/`) excluded so that bookkeeping
/// never invalidates evidence. Git trees: see `git_tree`.
/// Otherwise a walk of file contents. Any input that cannot be read makes the
/// whole fingerprint an error: an incomplete fingerprint would let evidence
/// outlive a change it never saw.
///
/// Scope: what git does not ignore, plus every nested repository it finds
/// (untracked ones and initialized submodules), up to `MAX_NESTING` levels
/// deep; deeper nesting is an error, never a silent gap. Tracked files flagged
/// assume-unchanged or skip-worktree are hashed by content (`hidden`).
/// Outside the fingerprint, by design: ignored files (outside the project by
/// its own definition), `.saipen0/`, the handoff inbox, uninitialized submodules, and anything
/// git itself is configured to misreport (a faulty fsmonitor, clean filters
/// that drop content).
pub fn fingerprint(root: &Path) -> Result<String, String> {
    let mut h = Fnv::new();
    let in_git = git(root, &["rev-parse", "--is-inside-work-tree"]).map(|o| o.starts_with(b"true")).unwrap_or(false);
    if in_git {
        git_tree(root, &mut h, 0)?;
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

const MAX_NESTING: usize = 4;

/// One git work tree: the base commit (the empty tree while HEAD is unborn),
/// the diff of the working tree against it and the contents of untracked
/// files. Git lists an untracked nested repository as `dir/` and a submodule
/// as a commit pointer, so both are fingerprinted the same way, recursively.
fn git_tree(root: &Path, h: &mut Fnv, depth: usize) -> Result<(), String> {
    if depth > MAX_NESTING {
        return Err(format!("repositories nested more than {} deep at {}", MAX_NESTING, root.display()));
    }
    h.update(b"git\0");
    let base = match git(root, &["rev-parse", "--verify", "-q", "HEAD^{commit}"]) {
        Some(b) => b,
        None => git(root, &["hash-object", "-t", "tree", "--stdin"]).ok_or("git cannot name the empty tree")?,
    };
    let base = String::from_utf8_lossy(&base).trim().to_string();
    if base.is_empty() {
        return Err(format!("git returned no base commit in {}", root.display()));
    }
    h.update(base.as_bytes());
    h.update(b"\0");
    let diff = git(root, &excluding(&["diff", &base, "--binary", "--no-ext-diff", "--no-textconv", "--no-color", "--", "."]))
        .ok_or_else(|| format!("git diff failed in {}", root.display()))?;
    h.update(&diff);
    hidden(root, h)?;
    let others = git(root, &excluding(&["ls-files", "-z", "--others", "--exclude-standard", "--", "."]))
        .ok_or_else(|| format!("git ls-files failed in {}", root.display()))?;
    let mut nested = submodules(root);
    for name in others.split(|b| *b == 0).filter(|n| !n.is_empty()) {
        let rel = String::from_utf8_lossy(name).to_string();
        if let Some(dir) = rel.strip_suffix('/') {
            nested.push(dir.to_string());
            continue;
        }
        h.update(b"\0");
        h.update(name);
        h.update(b"\0");
        let bytes = store::patient(|| std::fs::read(root.join(&rel))).map_err(|e| format!("cannot read {}: {}", rel, e))?;
        h.update(&bytes);
    }
    nested.sort();
    nested.dedup();
    for rel in nested {
        h.update(b"\0nested\0");
        h.update(rel.as_bytes());
        h.update(b"\0");
        git_tree(&root.join(&rel), h, depth + 1)?;
    }
    Ok(())
}

/// Tracked files git is told not to look at (`update-index --assume-unchanged`
/// or `--skip-worktree`): `git diff` never reports their changes, so their
/// current contents are hashed directly. Usually none or a handful; a flagged
/// file that is absent (sparse checkout) counts as absent.
fn hidden(root: &Path, h: &mut Fnv) -> Result<(), String> {
    let listed = git(root, &excluding(&["ls-files", "-v", "-z", "--", "."])).ok_or_else(|| format!("git ls-files -v failed in {}", root.display()))?;
    for entry in listed.split(|b| *b == 0).filter(|e| e.len() > 2) {
        let (tag, name) = (entry[0], &entry[2..]);
        if !(tag.is_ascii_lowercase() || tag == b'S') {
            continue;
        }
        let rel = String::from_utf8_lossy(name).to_string();
        h.update(b"\0hidden\0");
        h.update(name);
        h.update(b"\0");
        match store::patient(|| std::fs::read(root.join(&rel))) {
            Ok(bytes) => h.update(&bytes),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => h.update(b"\0absent"),
            Err(e) => return Err(format!("cannot read {}: {}", rel, e)),
        }
    }
    Ok(())
}

/// Initialized submodules named in `.gitmodules` (an uninitialized one has
/// no content to fingerprint).
fn submodules(root: &Path) -> Vec<String> {
    let text = match store::read_text(&root.join(".gitmodules")) {
        Some(t) => t,
        None => return Vec::new(),
    };
    text.lines()
        .filter_map(|l| l.trim().strip_prefix("path"))
        .filter_map(|rest| rest.trim_start().strip_prefix('='))
        .map(|p| p.trim().trim_end_matches('/').to_string())
        .filter(|p| !p.is_empty() && root.join(p).join(".git").exists())
        .collect()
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
            if !SKIP_DIRS.contains(&name.as_str()) && !is_inbox(&rel) {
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
