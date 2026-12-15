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

/// Content fingerprint of the working tree, `.saipen0/` excluded so that
/// bookkeeping never invalidates evidence. Git trees: HEAD + diff against
/// HEAD + untracked file contents. Otherwise: a walk of file contents.
pub fn fingerprint(root: &Path) -> String {
    let mut h = Fnv::new();
    if let Some(top) = git(root, &["rev-parse", "--show-toplevel"]) {
        let _ = top;
        h.update(b"git\0");
        h.update(&git(root, &["rev-parse", "HEAD"]).unwrap_or_default());
        h.update(&git(root, &["diff", "HEAD", "--binary", "--no-ext-diff", "--", ".", EXCLUDE]).unwrap_or_default());
        let others = git(root, &["ls-files", "-z", "--others", "--exclude-standard", "--", ".", EXCLUDE]).unwrap_or_default();
        for name in others.split(|b| *b == 0).filter(|n| !n.is_empty()) {
            h.update(name);
            h.update(b"\0");
            let p = root.join(String::from_utf8_lossy(name).as_ref());
            if let Ok(bytes) = std::fs::read(p) {
                h.update(&bytes);
            }
        }
        return h.hex();
    }
    h.update(b"walk\0");
    let mut files = Vec::new();
    walk(root, root, &mut files, 0);
    files.sort();
    for rel in files.iter().take(50_000) {
        h.update(rel.as_bytes());
        h.update(b"\0");
        if let Ok(bytes) = std::fs::read(root.join(rel)) {
            h.update(&bytes);
        }
    }
    h.hex()
}

fn walk(root: &Path, dir: &Path, out: &mut Vec<String>, depth: usize) {
    if depth > 32 {
        return;
    }
    let Ok(rd) = std::fs::read_dir(dir) else { return };
    for e in rd.flatten() {
        let name = e.file_name().to_string_lossy().to_string();
        if name.starts_with('.') || name == "target" || name == "node_modules" || name == "__pycache__" {
            continue;
        }
        let p = e.path();
        match e.file_type() {
            Ok(t) if t.is_dir() => walk(root, &p, out, depth + 1),
            Ok(t) if t.is_file() => {
                if let Ok(rel) = p.strip_prefix(root) {
                    out.push(rel.to_string_lossy().replace('\\', "/"));
                }
            }
            _ => {}
        }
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

/// Run each command in the project root, record it, return the runs.
pub fn run(st: &Store, cmds: &[String]) -> Result<Vec<Run>, String> {
    let fp = fingerprint(&st.root);
    let mut transcript = String::new();
    let mut results = Vec::new();
    for cmd in cmds {
        let started = Instant::now();
        let out = shell(cmd)
            .current_dir(&st.root)
            .stdin(Stdio::null())
            .output()
            .map_err(|e| format!("cannot start `{}`: {}", cmd, e))?;
        let ms = started.elapsed().as_millis();
        let exit = out.status.code().unwrap_or(-1);
        let text = format!("{}{}", String::from_utf8_lossy(&out.stdout), String::from_utf8_lossy(&out.stderr));
        transcript.push_str(&format!("$ {}\n{}\n[exit {} in {} ms]\n\n", cmd, text.trim_end(), exit, ms));
        let run = Run { ts: store::now_utc(), fingerprint: fp.clone(), exit, ms, cmd: store::one_line(cmd) };
        st.append(LOG, &format!("{}\t{}\t{}\t{}\t{}\n", run.ts, run.fingerprint, run.exit, run.ms, run.cmd))
            .map_err(|e| e.to_string())?;
        results.push(run);
    }
    // The tree must not have moved while the commands ran; if it did, the
    // evidence describes no tree that exists, so say so.
    let after = fingerprint(&st.root);
    if after != fp {
        transcript.push_str("[warning: the working tree changed while checks ran; this evidence is stale]\n");
        st.append(LOG, &format!("{}\t{}\t{}\t0\t(tree changed during check)\n", store::now_utc(), after, 125))
            .map_err(|e| e.to_string())?;
        for r in results.iter_mut() {
            r.fingerprint = format!("moved:{}", r.fingerprint);
        }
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
