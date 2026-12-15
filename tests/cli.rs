//! End-to-end behaviour of the binary: each test runs `saipen` as a separate
//! process in its own project directory, the way agents and hooks call it.

use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Command, Output, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};

static N: AtomicUsize = AtomicUsize::new(0);

struct Proj {
    root: PathBuf,
}

impl Drop for Proj {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.root);
    }
}

impl Proj {
    /// A fresh project dir. `git` = make it its own repository; otherwise
    /// git discovery is fenced off so the outer checkout cannot leak in.
    fn new(git: bool) -> Proj {
        // Outside this repository: its own .saipen0/ must not be discovered
        // by walking up from a test project.
        let base = std::env::temp_dir().join("saipen-cli-tests");
        let root = base.join(format!("p{}-{}", std::process::id(), N.fetch_add(1, Ordering::SeqCst)));
        let _ = fs::remove_dir_all(&root);
        fs::create_dir_all(&root).unwrap();
        let p = Proj { root };
        if git {
            p.git(&["init", "-q"]);
            p.git(&["config", "user.email", "t@example.invalid"]);
            p.git(&["config", "user.name", "t"]);
            p.git(&["config", "core.autocrlf", "false"]);
        }
        p
    }
    fn git(&self, args: &[&str]) {
        let ok = Command::new("git").arg("-C").arg(&self.root).args(args).output().unwrap().status.success();
        assert!(ok, "git {:?}", args);
    }
    fn cmd(&self, args: &[&str]) -> Command {
        let mut c = Command::new(env!("CARGO_BIN_EXE_saipen"));
        c.args(args).current_dir(&self.root);
        c.env("GIT_CEILING_DIRECTORIES", self.root.parent().unwrap());
        c.env("SAIPEN_HOME", self.root.join("no-user-home"));
        c
    }
    fn run(&self, args: &[&str]) -> Output {
        self.cmd(args).output().unwrap()
    }
    fn ok(&self, args: &[&str]) -> String {
        let o = self.run(args);
        assert!(o.status.success(), "saipen {:?} failed: {}{}", args, out(&o), String::from_utf8_lossy(&o.stderr));
        out(&o)
    }
    fn hook(&self, event: &str) -> String {
        self.hook_prompt(event, "")
    }
    fn hook_prompt(&self, event: &str, prompt: &str) -> String {
        let mut child = self.cmd(&["hook", "claude"]).stdin(Stdio::piped()).stdout(Stdio::piped()).spawn().unwrap();
        let payload = format!(
            "{{\"session_id\":\"s\",\"hook_event_name\":\"{}\",\"cwd\":{:?},\"stop_hook_active\":false,\"prompt\":{:?}}}",
            event,
            self.root.display().to_string(),
            prompt
        );
        child.stdin.take().unwrap().write_all(payload.as_bytes()).unwrap();
        let o = child.wait_with_output().unwrap();
        assert!(o.status.success());
        out(&o)
    }
    fn write(&self, rel: &str, text: &str) {
        let p = self.root.join(rel);
        fs::create_dir_all(p.parent().unwrap()).unwrap();
        fs::write(p, text).unwrap();
    }
    fn read(&self, rel: &str) -> String {
        fs::read_to_string(self.root.join(rel)).unwrap_or_default()
    }
}

fn out(o: &Output) -> String {
    String::from_utf8_lossy(&o.stdout).to_string()
}

fn code(o: &Output) -> i32 {
    o.status.code().unwrap_or(-1)
}

const PASS: &str = if cfg!(windows) { "exit /b 0" } else { "true" };
const FAIL: &str = if cfg!(windows) { "exit /b 1" } else { "false" };

#[test]
fn no_store_is_reported_not_invented() {
    let p = Proj::new(false);
    let o = p.run(&["brief"]);
    assert_eq!(code(&o), 1);
    assert!(String::from_utf8_lossy(&o.stderr).contains("saipen init"));
    assert!(p.ok(&["json"]).contains("\"present\":false"));
    assert_eq!(p.hook("SessionStart"), "", "hook must stay silent in projects without a store");
    assert!(!p.root.join(".saipen0").exists());
}

#[test]
fn init_is_non_destructive_and_leaves_legacy_alone() {
    let p = Proj::new(false);
    p.write(".saipen/STATE.md", "legacy state\n");
    let first = p.ok(&["init"]);
    assert!(first.contains("legacy .saipen/ found: untouched"));
    p.write(".saipen0/checks", "custom\n");
    let second = p.ok(&["init"]);
    assert!(second.contains("nothing overwritten"));
    assert_eq!(p.read(".saipen0/checks"), "custom\n");
    assert_eq!(p.read(".saipen/STATE.md"), "legacy state\n");
}

#[test]
fn goal_and_checkpoint_survive_a_new_process() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    p.ok(&["goal", "set", "Port the parser to Rust", "--accept", "all fixtures pass", "--constraint", "no new deps"]);
    p.ok(&["checkpoint", "--done", "lexer ported", "--next", "port the expression parser; fixtures 12-30 still red"]);
    // a different process, as after a crash or a fresh session
    let b = p.ok(&["brief"]);
    assert!(b.contains("Port the parser to Rust"));
    assert!(b.contains("all fixtures pass") && b.contains("no new deps"));
    assert!(b.contains("Next: port the expression parser; fixtures 12-30 still red"));
    assert!(b.contains("lexer ported"));
    assert!(b.contains("You are an autonomous engineering agent supported by SAIPEN."));
    // no temp files left behind by atomic writes
    let leftovers: Vec<_> = fs::read_dir(p.root.join(".saipen0")).unwrap().flatten().filter(|e| e.file_name().to_string_lossy().ends_with(".tmp")).collect();
    assert!(leftovers.is_empty());
}

#[test]
fn done_requires_evidence_when_no_checks_exist() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    p.ok(&["goal", "set", "write the release notes"]);
    let o = p.run(&["goal", "done"]);
    assert_eq!(code(&o), 3, "{}", out(&o));
    assert!(out(&o).contains("REFUSED"));
    p.ok(&["goal", "done", "--evidence", "notes reviewed against git log v1..v2"]);
    let h = p.read(".saipen0/history.md");
    assert!(h.contains("DONE: write the release notes") && h.contains("reviewed against git log"));
    assert!(p.ok(&["goal"]).contains("status: done"));
}

#[test]
fn done_binds_evidence_to_the_tree_it_was_earned_on() {
    let p = Proj::new(true);
    p.write("app.txt", "v1\n");
    p.git(&["add", "app.txt"]);
    p.git(&["commit", "-qm", "init"]);
    p.ok(&["init"]);
    p.write(".saipen0/checks", &format!("{}\n", FAIL));
    p.ok(&["goal", "set", "make the check green"]);

    let o = p.run(&["goal", "done"]);
    assert_eq!(code(&o), 3);
    assert!(out(&o).contains("never run"));

    assert_eq!(code(&p.run(&["check"])), 1);
    let o = p.run(&["goal", "done"]);
    assert_eq!(code(&o), 3);
    assert!(out(&o).contains("failing"));

    p.write(".saipen0/checks", &format!("{}\n", PASS));
    p.ok(&["check"]);
    p.write("app.txt", "v2 edited after the check\n");
    let o = p.run(&["goal", "done"]);
    assert_eq!(code(&o), 3, "edit after the check must make the evidence stale: {}", out(&o));
    assert!(out(&o).contains("stale"));

    // bookkeeping inside .saipen0 never invalidates evidence
    p.ok(&["check"]);
    p.ok(&["checkpoint", "--note", "only bookkeeping changed"]);
    p.ok(&["remember", "a note", "--body", "x"]);
    let msg = p.ok(&["goal", "done"]);
    assert!(msg.contains("PASS"), "{}", msg);
}

#[test]
fn untracked_file_changes_count_as_tree_changes() {
    let p = Proj::new(true);
    p.ok(&["init"]);
    p.write("new.txt", "a\n");
    p.ok(&["goal", "set", "g"]);
    p.ok(&["check", "--", PASS]);
    p.write("new.txt", "b\n");
    assert_eq!(code(&p.run(&["goal", "done"])), 3);
    p.ok(&["check", "--", PASS]);
    p.ok(&["goal", "done"]);
}

#[test]
fn override_closes_visibly() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    p.write(".saipen0/checks", &format!("{}\n", FAIL));
    p.ok(&["goal", "set", "g"]);
    let _ = p.run(&["check"]);
    p.ok(&["goal", "done", "--override", "flaky upstream service, user accepted"]);
    assert!(p.read(".saipen0/history.md").contains("OVERRIDE (flaky upstream service, user accepted)"));
}

#[test]
fn memory_recall_ranks_and_hides_stale() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    p.ok(&["remember", "Never write repo files with PowerShell Set-Content", "--body", "PS 5.1 writes a BOM and mangles UTF-8.", "--kind", "trap", "--tags", "windows,encoding"]);
    p.ok(&["remember", "Release flow", "--body", "Tag after the commit succeeds, chain with &&.", "--kind", "convention"]);
    p.ok(&["remember", "Deploy uses port 8443", "--body", "Old port.", "--id", "deploy-port"]);
    let r = p.ok(&["recall", "powershell", "encoding"]);
    assert!(r.starts_with("== Never write repo files with PowerShell Set-Content"), "{}", r);
    assert!(!r.contains("Release flow"));

    p.ok(&["stale", "deploy-port", "--note", "moved to 9443"]);
    assert!(p.ok(&["recall", "deploy", "port"]).contains("no memory matches"));
    assert!(p.ok(&["recall", "deploy", "port", "--all"]).contains("stale"));
    assert!(!p.ok(&["brief"]).contains("Deploy uses port"));

    // same title updates instead of duplicating
    p.ok(&["remember", "Release flow", "--body", "Updated text."]);
    assert_eq!(fs::read_dir(p.root.join(".saipen0/memory")).unwrap().count(), 3);
    assert!(p.ok(&["recall", "release"]).contains("Updated text."));

    // hypotheses are marked in the brief
    p.ok(&["remember", "Cache might be the culprit", "--hypothesis"]);
    assert!(p.ok(&["brief"]).contains("Cache might be the culprit (unverified)"));

    // non-ASCII titles get an id too
    let o = p.ok(&["remember", "Пользователь пишет по-русски", "--kind", "preference"]);
    assert!(o.contains("added memory `m"));
    assert!(p.ok(&["recall", "пользователь"]).contains("Пользователь пишет по-русски"));
}

#[test]
fn session_start_hook_injects_brief_as_json() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    p.ok(&["goal", "set", "ship \"quoted\" thing\nsecond line"]);
    let o = p.hook("SessionStart");
    assert!(o.starts_with("{\"hookSpecificOutput\":{\"hookEventName\":\"SessionStart\",\"additionalContext\":\""));
    assert!(o.contains("ship \\\"quoted\\\" thing"));
    assert!(o.len() < 4000, "brief should stay small, got {} bytes", o.len());
}

#[test]
fn stop_hook_continues_only_while_progress_is_real() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    assert_eq!(p.hook("Stop"), "", "no goal: never block");
    p.ok(&["goal", "set", "long task"]);
    p.ok(&["checkpoint", "--next", "step 2"]);
    let first = p.hook("Stop");
    assert!(first.contains("\"decision\":\"block\"") && first.contains("step 2"), "{}", first);
    assert_eq!(p.hook("Stop"), "", "nothing changed since the nudge: allow the stop");
    p.write("work.txt", "progress\n");
    assert!(p.hook("Stop").contains("block"), "real progress: nudge again");
    assert_eq!(p.hook("Stop"), "");
    p.ok(&["checkpoint", "--next", "step 3"]);
    p.ok(&["goal", "pause"]);
    assert_eq!(p.hook("Stop"), "", "paused goal never blocks");
    p.ok(&["goal", "resume"]);
    assert!(p.hook("Stop").contains("step 3"));
    p.ok(&["goal", "block", "waiting for the API key from the user"]);
    assert_eq!(p.hook("Stop"), "", "blocked goal never blocks the stop");
    assert!(p.ok(&["brief"]).contains("BLOCKED: waiting for the API key"));
}

#[test]
fn cc_is_the_only_shortcut_and_carries_the_goal_to_the_end() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    assert_eq!(p.hook_prompt("UserPromptSubmit", "please look at the logs"), "", "prose passes through untouched");
    assert_eq!(p.hook_prompt("UserPromptSubmit", "sss"), "", "retired shortcuts are plain text now");
    // cc <text> records the goal verbatim and switches autonomy on
    let o = p.hook_prompt("UserPromptSubmit", "cc port the parser to Rust, keep the CLI flags");
    assert!(o.contains("\"hookEventName\":\"UserPromptSubmit\"") && o.contains("to the end"), "{}", o);
    let g = p.ok(&["goal"]);
    assert!(g.contains("port the parser to Rust, keep the CLI flags") && g.contains("auto: on"), "{}", g);
    assert!(p.hook("Stop").contains("block"), "an open cc goal is carried on by the Stop hook");
    // paused goal: Cyrillic twin resumes it mechanically
    p.ok(&["goal", "pause"]);
    assert_eq!(p.hook("Stop"), "");
    assert!(p.hook_prompt("UserPromptSubmit", "сс").contains("resume the goal"));
    assert!(p.ok(&["goal"]).contains("auto: on"));
    p.ok(&["checkpoint", "--next", "next step"]);
    assert!(p.hook("Stop").contains("block"));
    // no store: silent
    let bare = Proj::new(false);
    assert_eq!(bare.hook_prompt("UserPromptSubmit", "cc"), "");
}

#[test]
fn brief_names_this_binary_when_path_saipen_is_another_generation() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    // a foreign `saipen` first on PATH, like the 8.x launcher in ~/bin
    let fake = p.root.join("fakebin");
    fs::create_dir_all(&fake).unwrap();
    fs::write(fake.join(if cfg!(windows) { "saipen.cmd" } else { "saipen" }), "echo legacy\n").unwrap();
    let o = p.cmd(&["brief"]).env("PATH", &fake).output().unwrap();
    let b = out(&o);
    let me = PathBuf::from(env!("CARGO_BIN_EXE_saipen")).display().to_string().replace('\\', "/");
    assert!(b.contains(&format!("Run SAIPEN as {}", me)) || b.contains(&format!("Run SAIPEN as \"{}\"", me)), "{}", b);
    assert!(b.contains(&format!("{} checkpoint --next", me)), "commands must use the exact binary: {}", b);
    // this binary first on PATH: plain `saipen`
    let mine = PathBuf::from(env!("CARGO_BIN_EXE_saipen")).parent().unwrap().to_path_buf();
    let o = p.cmd(&["brief"]).env("PATH", &mine).output().unwrap();
    let b = out(&o);
    assert!(!b.contains("Run SAIPEN as") && b.contains("  saipen checkpoint --next"), "{}", b);
    // user text is never rewritten
    p.ok(&["goal", "set", "rename the saipen binary docs"]);
    let o = p.cmd(&["brief"]).env("PATH", &fake).output().unwrap();
    assert!(out(&o).contains("rename the saipen binary docs"));
}

#[test]
fn stop_hook_has_a_runaway_cap() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    p.ok(&["goal", "set", "g"]);
    let mut blocks = 0;
    for i in 0..60 {
        p.ok(&["checkpoint", "--next", &format!("step {}", i)]);
        if p.hook("Stop").contains("block") {
            blocks += 1;
        }
    }
    assert_eq!(blocks, 40);
}

#[test]
fn import_legacy_is_read_only_and_selective() {
    let p = Proj::new(false);
    p.write(".saipen/STATE.md", "---\nphase: BUILD\n---\nlegacy\n");
    p.write(".saipen/KNOWLEDGE/traps.md", "# Traps\nUse && between commit and tag.\n");
    p.write(".saipen/KNOWLEDGE/cards/a.md", "# Card A\n");
    p.write(".saipen/USERPERSON.md", "# User\nprefers Russian explanations\n");
    p.write(".saipen/BOARD.md", "## TODO\n- T-1 fix login\n## DONE\n- T-0 old thing\n## BLOCKED\n- T-2 needs key\n");
    p.write(".saipen/LOG.md", "- huge event log\n");
    p.write(".saipen/evidence/receipt.json", "{}\n");
    let before = snapshot(&p.root.join(".saipen"));
    p.ok(&["init"]);
    let o = p.ok(&["import-legacy"]);
    assert!(o.contains("imported"), "{}", o);
    assert_eq!(before, snapshot(&p.root.join(".saipen")), "legacy dir must be byte-identical");
    let dest = ".saipen0/import/legacy/";
    assert!(p.read(&format!("{}KNOWLEDGE__traps.md", dest)).contains("&&"));
    assert!(p.read(&format!("{}KNOWLEDGE__cards__a.md", dest)).contains("Card A"));
    assert!(p.read(&format!("{}USERPERSON.md", dest)).contains("Russian"));
    let open = p.read(&format!("{}open-work.md", dest));
    assert!(open.contains("T-1 fix login") && open.contains("T-2 needs key") && !open.contains("T-0"));
    assert!(!p.root.join(format!("{}LOG.md", dest)).exists());
    assert!(!p.root.join(format!("{}evidence__receipt.json", dest)).exists());
    assert!(p.read(&format!("{}INDEX.md", dest)).contains("saipen remember"));
    // nothing promoted to memory automatically
    assert!(fs::read_dir(p.root.join(".saipen0/memory")).unwrap().next().is_none());
}

#[test]
fn json_snapshot_is_versioned_and_complete() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    p.ok(&["goal", "set", "obj"]);
    p.ok(&["checkpoint", "--next", "n1", "--done", "d1"]);
    p.ok(&["remember", "fact one", "--body", "b"]);
    let j = p.ok(&["json"]);
    for needle in ["\"schema\":\"saipen.v1\"", "\"present\":true", "\"objective\":\"obj\"", "\"next\":\"n1\"", "\"title\":\"fact one\"", "\"auto\":true"] {
        assert!(j.contains(needle), "missing {} in {}", needle, j);
    }
}

#[test]
fn usage_errors_exit_2() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    assert_eq!(code(&p.run(&["bogus"])), 2);
    assert_eq!(code(&p.run(&["checkpoint"])), 2);
    assert_eq!(code(&p.run(&["recall"])), 2);
    assert_eq!(code(&p.run(&["goal", "block"])), 2);
    assert_eq!(code(&p.run(&["remember", "x", "--kind"])), 2);
}

fn snapshot(dir: &Path) -> Vec<(String, Vec<u8>)> {
    let mut v = Vec::new();
    fn walk(d: &Path, base: &Path, v: &mut Vec<(String, Vec<u8>)>) {
        for e in fs::read_dir(d).unwrap().flatten() {
            let p = e.path();
            if p.is_dir() {
                walk(&p, base, v);
            } else {
                v.push((p.strip_prefix(base).unwrap().display().to_string(), fs::read(&p).unwrap()));
            }
        }
    }
    walk(dir, dir, &mut v);
    v.sort();
    v
}
