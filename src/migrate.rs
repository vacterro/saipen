//! `saipen migrate`: a project's store to the canonical `.saipen/`.
//!
//! Renames, never copies, so there is one writable store at every moment:
//! an 8.x `.saipen/` is parked inside `.saipen0/` as `legacy-8x/`, the
//! format marker is written, and `.saipen0/` becomes `.saipen/` in one
//! rename. Every step is read back from disk, so a run killed anywhere is
//! finished by the next one, and a finished project is left alone. Data in
//! the way is never overwritten: the run stops and names it.
//!
//! After the rename the parked 8.x store is cut to what is worth keeping
//! (knowledge, requests, decisions, notes) within a budget; what goes is
//! listed in `legacy-8x/RETENTION.md`. Live 8.x work comes in as import
//! candidates, like `saipen import-legacy`; finished work is not reopened.

use crate::legacy;
use crate::store::{self, Layout, Store};
use std::collections::{BTreeMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};
use std::time::SystemTime;

pub const LEGACY: &str = "legacy-8x";
const RETENTION: &str = "RETENTION.md";
const BUDGET: u64 = 100 * 1024 * 1024;
/// A legacy store written within this many seconds may have a live 8.x session.
const QUIET: u64 = 15 * 60;
/// Kept whole: the 8.x state and history files at the top of the store.
const KEEP_TOP: [&str; 6] = ["STATE.md", "BOARD.md", "LOG.md", "IDENTITY.md", "USERPERSON.md", "MANIFEST.json"];
/// Kept whole: knowledge and the user's own requests.
const KEEP_DIRS: [&str; 2] = ["KNOWLEDGE", "intake"];
/// Dropped whole: backup copies, caches, locks, duplicate logs, scratch and
/// other protocol state with nothing unique for a person to read.
const DROP_DIRS: [&str; 10] = ["recovery", "cache", "gc", "locks", "logs", "worktrees", "snapshots", "quarantine", "scratch", "runs"];
/// Anywhere else, a note (markdown or text) up to this size is kept; generated
/// artifacts (audio, archives, JSON receipts, backups) are not.
const MAX_NOTE: u64 = 256 * 1024;
/// Files of a store that belong to one machine and one moment: never merged.
const EPHEMERAL: [&str; 6] = [".lock", ".stop-guard", "checks.log", "last-check.log", "said.jsonl.lock", "desktop.ini"];
/// Line-set files: a stray copy merges by adding the lines the store lacks
/// (an older binary wrote a shorter `.gitignore`; journals only grow).
const LINE_MERGED: [&str; 2] = [".gitignore", "said.jsonl"];

pub struct Outcome {
    pub code: i32,
    pub text: String,
}

fn refused(mut text: String, why: &str) -> Outcome {
    text.push_str(&format!("REFUSED: {}\n", why));
    Outcome { code: 3, text }
}

pub fn run(root: &Path, apply: bool) -> Result<Outcome, String> {
    // The user's SAIPEN home: named by the environment, or recognised by what
    // only a home holds (the journal folder, installed binaries).
    let home = root.join(store::DIR);
    if store::is_user_home(&home) || home.join("said").is_dir() || home.join("bin").is_dir() {
        return Ok(refused(
            String::new(),
            "this is the user's home folder: its .saipen0/ is the SAIPEN home (binaries, journal, style), not a project store, and a .saipen/ here is the 8.x home. The user home moves in its own coordinated step, never by `saipen migrate`; nothing was changed",
        ));
    }
    let lay = store::layout(root);
    let mut o = format!("project: {}\nlayout: {}\n", root.display(), lay.name());
    let parked = root.join(store::DIR).join(LEGACY);
    match &lay {
        Layout::Plain => {
            o.push_str("nothing to migrate: no store here (`saipen init` creates one)\n");
            return Ok(Outcome { code: 0, text: o });
        }
        Layout::Damaged(why) => return Ok(refused(o, &format!("{}; nothing was changed", why))),
        _ => {}
    }
    let legacy_src = matches!(lay, Layout::Legacy | Layout::Both).then(|| root.join(store::CANONICAL));
    let moving = matches!(lay, Layout::Legacy | Layout::Both | Layout::Transitional);
    let canon = Store::canonical(root);
    let leg_after = canon.path(LEGACY);

    // The plan, from what is on disk now.
    if let Some(src) = &legacy_src {
        let (n, bytes) = size_of(src);
        o.push_str(&format!("- park the 8.x .saipen/ ({} files, {}) in the store as {}/\n", n, mb(bytes), LEGACY));
        if parked.exists() {
            return Ok(refused(o, &format!("{} already exists: competing data, nothing was changed", shown(root, &parked))));
        }
    }
    if lay == Layout::Legacy {
        o.push_str("- create the store (this project has none yet)\n");
    }
    if moving {
        o.push_str(&format!("- write {}/{} (`{}`) and rename {}/ to {}/\n", store::DIR, store::MARKER, store::FORMAT, store::DIR, store::CANONICAL));
    }
    if lay == Layout::Parallel {
        o.push_str(&format!("- merge the stray {}/ into {}/ (files the store lacks; a different version of a file stops the run)\n", store::DIR, store::CANONICAL));
    }
    let legacy_now = legacy_src.clone().or_else(|| [parked.clone(), leg_after.clone()].into_iter().find(|p| p.is_dir()));
    let retain_pending = legacy_now.as_ref().is_some_and(|d| !complete(d));
    if let (Some(d), true) = (&legacy_now, retain_pending) {
        let plan = classify(d, root);
        o.push_str(&format!("- {}\n", plan.summary()));
    }
    let import_pending = legacy_now.as_ref().is_some_and(|d| (d.join("STATE.md").is_file() || d.join("KNOWLEDGE").is_dir()) && !imported(d))
        && !canon.path("import").join("legacy").exists() && !Store::at(root).path("import").join("legacy").exists();
    if import_pending {
        o.push_str("- bring live 8.x work and knowledge in as import candidates (.saipen/import/legacy/)\n");
    }
    let work = moving || lay == Layout::Parallel || retain_pending || import_pending;
    if !work {
        o.push_str("already canonical: nothing to do\n");
        return Ok(Outcome { code: 0, text: o });
    }
    // Refusals, before any change and in a dry run too. A stray .saipen0/
    // is what an older binary writes: merging it while that binary is still
    // wired in only grows a new one.
    if moving || lay == Layout::Parallel {
        let guards = legacy_guards(root);
        if !guards.is_empty() {
            let list: Vec<String> = guards.iter().map(|p| p.display().to_string()).collect();
            return Ok(refused(
                o,
                &format!(
                    "an 8.x guard is still wired in {}. It stands down only beside .saipen0/ and would take .saipen/ for its own; unwire it (its owner's step), then run again. Nothing was changed",
                    list.join(", ")
                ),
            ));
        }
        let stale = stale_hooks(root);
        if !stale.is_empty() {
            return Ok(refused(
                o,
                &format!(
                    "the Claude hooks run {}, a saipen that does not read .saipen/ and would find no store after the move. Install this saipen over it first, then run again. Nothing was changed",
                    stale.join(", ")
                ),
            ));
        }
    }
    if let Some(src) = &legacy_src {
        if let Some(age) = newest_write(src).and_then(|t| SystemTime::now().duration_since(t).ok()) {
            if age.as_secs() < QUIET {
                return Ok(refused(
                    o,
                    &format!(
                        "the 8.x .saipen/ was written {} min ago: a live 8.x session may still use it. Run again once it has been quiet for {} min; nothing was changed",
                        age.as_secs() / 60,
                        QUIET / 60
                    ),
                ));
            }
        }
    }

    if !apply {
        o.push_str("dry run: nothing changed. Apply with `saipen migrate --apply`.\n");
        return Ok(Outcome { code: 0, text: o });
    }

    // 1. A store to move into (legacy-only projects have none yet).
    let trans = Store::at(root);
    if lay == Layout::Legacy {
        fs::create_dir_all(trans.path("memory")).map_err(|e| e.to_string())?;
        if trans.read(".gitignore").is_none() {
            trans.write(".gitignore", crate::GITIGNORE).map_err(|e| e.to_string())?;
        }
        if trans.read(crate::check::CHECKS).is_none() {
            trans.write(crate::check::CHECKS, crate::CHECKS_TEMPLATE).map_err(|e| e.to_string())?;
        }
    }
    if moving {
        {
            // Writers of this generation wait while the store changes shape.
            let _lock = trans.lock()?;
            if let Some(src) = &legacy_src {
                store::patient(|| fs::rename(src, &parked))
                    .map_err(|e| format!("cannot move .saipen/ into the store ({}): is an 8.x process using it? Nothing else was changed", e))?;
                o.push_str(&format!("parked the 8.x store as {}/{}/\n", store::DIR, LEGACY));
            }
            trans.write(store::MARKER, &format!("{}\n", store::FORMAT)).map_err(|e| e.to_string())?;
            ignore_legacy(&trans)?;
        }
        let dest = root.join(store::CANONICAL);
        if dest.exists() {
            return Ok(refused(o, ".saipen/ appeared while migrating: competing data; .saipen0/ is complete and still in use"));
        }
        store::patient(|| fs::rename(&trans.dir, &dest))
            .map_err(|e| format!("cannot rename .saipen0/ to .saipen/ ({}): is a process holding a file in it? Run again; nothing is lost", e))?;
        if store::layout(root) != Layout::Canonical {
            return Err(format!("after the rename the layout reads {}: stop and look", store::layout(root).name()));
        }
        o.push_str(&format!("renamed {}/ to {}/ (format {})\n", store::DIR, store::CANONICAL, store::FORMAT));
    }

    // 2. A stray .saipen0/ beside the canonical store.
    if lay == Layout::Parallel {
        match merge_stray(root, &canon)? {
            Ok(msg) => {
                o.push_str(&msg);
                if root.join(store::DIR).exists() {
                    return Ok(refused(o, ".saipen0/ could not be removed (a file in it is in use or was written during the merge): two stores remain; run again"));
                }
            }
            Err(conflicts) => {
                return Ok(refused(
                    o,
                    &format!(
                        "the stray .saipen0/ holds a different version of: {}. Decide which is right (copy it into .saipen/ or delete it from .saipen0/), then run again; nothing was overwritten",
                        conflicts.join(", ")
                    ),
                ))
            }
        }
    }

    // 3. The parked 8.x store: kept within budget, the rest discarded.
    if leg_after.is_dir() {
        ignore_legacy(&canon)?;
        if !complete(&leg_after) {
            let plan = classify(&leg_after, root);
            o.push_str(&plan.apply(&leg_after)?);
        }
        if !canon.path("import").join("legacy").exists()
            && !imported(&leg_after)
            && (leg_after.join("STATE.md").is_file() || leg_after.join("KNOWLEDGE").is_dir())
        {
            let _lock = canon.lock()?;
            let rep = legacy::import(&canon, &leg_after)?;
            // Recorded, so candidates the model reviewed and deleted never come back.
            fs::OpenOptions::new()
                .create(true)
                .append(true)
                .open(leg_after.join(RETENTION))
                .and_then(|mut f| std::io::Write::write_all(&mut f, format!("imported: {} candidate files ({})\n", rep.files.len(), store::now_utc()).as_bytes()))
                .map_err(|e| e.to_string())?;
            o.push_str(&format!(
                "imported {} candidate files into {} (live work and knowledge; promote what is still true with `saipen remember`)\n",
                rep.files.len(),
                shown(root, &rep.dest)
            ));
        }
    }
    o.push_str("migrated: one store, .saipen/\n");
    Ok(Outcome { code: 0, text: o })
}

fn shown(root: &Path, p: &Path) -> String {
    p.strip_prefix(root).unwrap_or(p).to_string_lossy().replace('\\', "/")
}

fn mb(bytes: u64) -> String {
    format!("{:.1} MB", bytes as f64 / 1_048_576.0)
}

/// Every file under `dir`, relative with `/`, and its size.
fn files(dir: &Path) -> Vec<(String, u64)> {
    fn walk(base: &Path, d: &Path, out: &mut Vec<(String, u64)>) {
        let Ok(rd) = fs::read_dir(d) else { return };
        for e in rd.flatten() {
            let p = e.path();
            let Ok(ft) = e.file_type() else { continue };
            if ft.is_dir() {
                walk(base, &p, out);
            } else {
                let size = e.metadata().map(|m| m.len()).unwrap_or(0);
                out.push((p.strip_prefix(base).unwrap_or(&p).to_string_lossy().replace('\\', "/"), size));
            }
        }
    }
    let mut v = Vec::new();
    walk(dir, dir, &mut v);
    v.sort();
    v
}

fn size_of(dir: &Path) -> (usize, u64) {
    let f = files(dir);
    (f.len(), f.iter().map(|x| x.1).sum())
}

fn newest_write(dir: &Path) -> Option<SystemTime> {
    files(dir).iter().filter_map(|(rel, _)| fs::metadata(dir.join(rel)).and_then(|m| m.modified()).ok()).max()
}

fn complete(leg: &Path) -> bool {
    store::read_text(&leg.join(RETENTION)).is_some_and(|t| t.lines().any(|l| l == "status: complete"))
}

/// The parked store's candidates were imported once already.
fn imported(leg: &Path) -> bool {
    store::read_text(&leg.join(RETENTION)).is_some_and(|t| t.lines().any(|l| l.starts_with("imported: ")))
}

/// The lines of `stray` that `canon` lacks, in order, once each.
fn missing_lines(canon: &[u8], stray: &[u8]) -> Vec<String> {
    let norm = |b: &[u8]| String::from_utf8_lossy(b).replace("\r\n", "\n");
    let have: HashSet<String> = norm(canon).lines().map(str::to_string).collect();
    let mut seen = HashSet::new();
    norm(stray).lines().filter(|l| !l.is_empty() && !have.contains(*l) && seen.insert(l.to_string())).map(str::to_string).collect()
}

/// The store's `.gitignore` keeps the parked 8.x material out of git.
fn ignore_legacy(st: &Store) -> Result<(), String> {
    let cur = st.read(".gitignore").unwrap_or_default();
    let line = format!("{}/", LEGACY);
    if !cur.lines().any(|l| l.trim() == line) {
        let sep = if cur.is_empty() || cur.ends_with('\n') { "" } else { "\n" };
        st.write(".gitignore", &format!("{}{}{}\n", cur, sep, line)).map_err(|e| e.to_string())?;
    }
    Ok(())
}

/// Host configurations (hooks) for this project or this account.
fn host_configs(root: &Path) -> Vec<PathBuf> {
    let mut cands: Vec<PathBuf> = Vec::new();
    for rel in [".claude/settings.json", ".claude/settings.local.json", ".codex/hooks.json", ".codex/config.toml", ".zcode/cli/config.json"] {
        cands.push(root.join(rel));
    }
    let mut homes: Vec<PathBuf> = ["USERPROFILE", "HOME"].iter().filter_map(|k| std::env::var_os(k)).filter(|h| !h.is_empty()).map(PathBuf::from).collect();
    homes.dedup();
    for h in homes {
        if let Ok(rd) = fs::read_dir(&h) {
            for e in rd.flatten() {
                let n = e.file_name().to_string_lossy().to_string();
                if n.starts_with(".claude") && e.path().is_dir() {
                    cands.push(e.path().join("settings.json"));
                    cands.push(e.path().join("settings.local.json"));
                }
            }
        }
        cands.push(h.join(".codex/hooks.json"));
        cands.push(h.join(".codex/config.toml"));
        cands.push(h.join(".zcode/cli/config.json"));
    }
    let mut seen = HashSet::new();
    cands.retain(|p| seen.insert(p.clone()));
    cands
}

/// Host configurations that still wire an 8.x guard for this project or this account.
fn legacy_guards(root: &Path) -> Vec<PathBuf> {
    host_configs(root)
        .into_iter()
        .filter(|p| {
            store::read_text(p).is_some_and(|t| {
                let t = t.to_lowercase().replace("\\\\", "/").replace('\\', "/");
                ["saipen-guard", "saipen.cmd", "tools/saipen.py"].iter().any(|m| t.contains(m))
            })
        })
        .collect()
}

/// Saipen binaries named by Claude hooks that predate the canonical store.
/// Nothing is run: a binary that reads `.saipen/` holds the format string.
fn stale_hooks(root: &Path) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    let mut seen = HashSet::new();
    for cfg in host_configs(root) {
        let Some(t) = store::read_text(&cfg) else { continue };
        let t = t.replace("\\\\", "/").replace("\\\"", "\"");
        for (i, _) in t.match_indices(" hook claude") {
            let before = t[..i].trim_end_matches('"');
            let exe = before[before.rfind(['"', '\'']).map_or(0, |k| k + 1)..].trim();
            let p = Path::new(exe);
            if !p.is_absolute() || !seen.insert(exe.to_string()) {
                continue;
            }
            if let Ok(bytes) = fs::read(p) {
                if !bytes.windows(store::FORMAT.len()).any(|w| w == store::FORMAT.as_bytes()) {
                    out.push(exe.to_string());
                }
            }
        }
    }
    out
}

/// Moves into `canon` every file of the stray `.saipen0/` it lacks and drops
/// identical ones; any file that differs stops the merge before anything moves.
fn merge_stray(root: &Path, canon: &Store) -> Result<Result<String, Vec<String>>, String> {
    let stray = root.join(store::DIR);
    let mut moves = Vec::new();
    let mut merges = Vec::new();
    let mut same = Vec::new();
    {
        // Both stores locked, canonical first: writers of either generation
        // wait while files move.
        let _lock = canon.lock()?;
        let _stray_lock = Store::at(root).lock()?;
        let mut conflicts = Vec::new();
        for (rel, _) in files(&stray) {
            let name = rel.rsplit('/').next().unwrap_or(&rel);
            if EPHEMERAL.contains(&name) || name.ends_with(".tmp") {
                same.push(rel);
                continue;
            }
            let dest = canon.dir.join(&rel);
            if !dest.exists() {
                moves.push(rel);
                continue;
            }
            // A file that cannot be read is never taken for identical.
            match (fs::read(&dest), fs::read(stray.join(&rel))) {
                (Ok(a), Ok(b)) if a == b => same.push(rel),
                (Ok(a), Ok(b)) if LINE_MERGED.contains(&name) => {
                    let add = missing_lines(&a, &b);
                    if add.is_empty() {
                        same.push(rel);
                    } else {
                        merges.push((rel, add));
                    }
                }
                _ => conflicts.push(rel),
            }
        }
        if !conflicts.is_empty() {
            return Ok(Err(conflicts));
        }
        for rel in &moves {
            let dest = canon.dir.join(rel);
            if let Some(d) = dest.parent() {
                fs::create_dir_all(d).map_err(|e| e.to_string())?;
            }
            store::patient(|| fs::rename(stray.join(rel), &dest)).map_err(|e| format!("cannot move .saipen0/{}: {}", rel, e))?;
        }
        for (rel, add) in &merges {
            let _said = if rel == "said.jsonl" { Some(store::lock_file(&canon.path("said.jsonl.lock"))?) } else { None };
            let cur = canon.read(rel).unwrap_or_default();
            let sep = if cur.is_empty() || cur.ends_with('\n') { "" } else { "\n" };
            canon.append(rel, &format!("{}{}\n", sep, add.join("\n"))).map_err(|e| format!("cannot merge .saipen0/{}: {}", rel, e))?;
            same.push(rel.clone());
        }
    }
    for rel in &same {
        let _ = fs::remove_file(stray.join(rel));
    }
    remove_empty_dirs(&stray);
    Ok(Ok(format!(
        "merged the stray .saipen0/: {} files moved in, {} merged line by line, {} identical or machine-local dropped\n",
        moves.len(),
        merges.len(),
        same.len() - merges.len()
    )))
}

/// Removes `dir` and every directory below it that holds no file.
fn remove_empty_dirs(dir: &Path) {
    if let Ok(rd) = fs::read_dir(dir) {
        for e in rd.flatten() {
            if e.file_type().is_ok_and(|t| t.is_dir()) {
                remove_empty_dirs(&e.path());
            }
        }
    }
    let _ = fs::remove_dir(dir);
}

struct Retention {
    keep: Vec<(String, u64)>,
    drop: Vec<(String, u64)>,
    /// Paths git tracks under `.saipen/` (history keeps those).
    tracked: HashSet<String>,
}

fn keeps(rel: &str, size: u64) -> bool {
    let parts: Vec<&str> = rel.split('/').collect();
    let name = parts.last().copied().unwrap_or("");
    if name.eq_ignore_ascii_case("desktop.ini") || name == RETENTION {
        return false;
    }
    let note = || {
        let ext = name.rsplit_once('.').map(|(_, e)| e.to_ascii_lowercase()).unwrap_or_default();
        (ext == "md" || ext == "txt") && size <= MAX_NOTE
    };
    if parts.len() == 1 {
        return KEEP_TOP.contains(&name) || note();
    }
    if KEEP_DIRS.contains(&parts[0]) {
        return true;
    }
    if DROP_DIRS.contains(&parts[0]) {
        return false;
    }
    note()
}

fn classify(leg: &Path, root: &Path) -> Retention {
    let mut r = Retention { keep: Vec::new(), drop: Vec::new(), tracked: HashSet::new() };
    for (rel, size) in files(leg) {
        if rel == RETENTION {
            continue;
        }
        if keeps(&rel, size) {
            r.keep.push((rel, size));
        } else {
            r.drop.push((rel, size));
        }
    }
    // The index still names the 8.x files at their old place, `.saipen/<rel>`.
    if let Ok(o) = std::process::Command::new("git").arg("-C").arg(root).args(["ls-files", "-z", "--", ".saipen"]).output() {
        if o.status.success() {
            r.tracked = String::from_utf8_lossy(&o.stdout).split('\0').filter_map(|p| p.strip_prefix(".saipen/").map(str::to_string)).collect();
        }
    }
    r
}

impl Retention {
    fn kept_bytes(&self) -> u64 {
        self.keep.iter().map(|x| x.1).sum()
    }

    fn summary(&self) -> String {
        let gone: u64 = self.drop.iter().map(|x| x.1).sum();
        let tracked = self.drop.iter().filter(|(r, _)| self.tracked.contains(r)).count();
        let mut s = format!(
            "legacy: keep {} files ({}), discard {} files ({}; {} tracked by git, whose history keeps them; {} untracked, gone for good)",
            self.keep.len(),
            mb(self.kept_bytes()),
            self.drop.len(),
            mb(gone),
            tracked,
            self.drop.len() - tracked
        );
        if self.kept_bytes() > BUDGET {
            s.push_str(&format!("; EXCEPTION: what is kept is over the 100 MB budget ({}): kept, not destroyed, review it", mb(self.kept_bytes())));
        }
        s
    }

    /// Writes the report first (status in progress), deletes, then marks it
    /// complete: a run killed in between finishes the same list next time.
    fn apply(&self, leg: &Path) -> Result<String, String> {
        let report = leg.join(RETENTION);
        let mut by_dir: BTreeMap<String, (usize, u64, Vec<String>)> = BTreeMap::new();
        for (rel, size) in &self.drop {
            let (dir, name) = rel.rsplit_once('/').unwrap_or((".", rel));
            let e = by_dir.entry(dir.to_string()).or_default();
            e.0 += 1;
            e.1 += size;
            if e.2.len() < 10 {
                e.2.push(name.to_string());
            }
        }
        let mut text = store::read_text(&report).unwrap_or_default();
        if text.is_empty() {
            text = format!(
                "# The 8.x store, cut to what is worth keeping\n\nsaipen migrate, {}\nstatus: in progress\n{}\n\n\
Kept: knowledge, requests (intake), STATE/BOARD/LOG and the other top-level 8.x files, and every note (.md, .txt up to 256 KB) elsewhere.\n\
Discarded: backup copies (recovery), caches, locks, duplicate logs, scratch, worktrees, snapshots, quarantine, runs, and generated artifacts (audio, archives, JSON receipts, backups).\n\n\
## Discarded, by directory\n",
                store::now_utc(),
                self.summary()
            );
            for (dir, (n, size, names)) in &by_dir {
                let more = if *n > names.len() { format!(", +{} more", n - names.len()) } else { String::new() };
                text.push_str(&format!("- {}/: {} files, {} ({}{})\n", dir, n, mb(*size), names.join(", "), more));
            }
            store::write_atomic(&report, &text).map_err(|e| e.to_string())?;
        }
        for (rel, _) in &self.drop {
            let p = leg.join(rel);
            if p.exists() {
                store::patient(|| fs::remove_file(&p)).map_err(|e| format!("cannot remove {}: {}; run again", rel, e))?;
            }
        }
        for e in fs::read_dir(leg).map_err(|e| e.to_string())?.flatten() {
            if e.file_type().is_ok_and(|t| t.is_dir()) {
                remove_empty_dirs(&e.path());
            }
        }
        store::write_atomic(&report, &text.replacen("status: in progress", "status: complete", 1)).map_err(|e| e.to_string())?;
        Ok(format!("{}; report: .saipen/{}/{}\n", self.summary(), LEGACY, RETENTION))
    }
}
