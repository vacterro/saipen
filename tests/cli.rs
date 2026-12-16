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
        c.env("SAIPEN0_HOME", self.root.join("no-user-home"));
        c.env_remove("SAIPEN_HOME");
        // The tests run inside agent sessions too: never inherit their id.
        c.env_remove("CLAUDE_CODE_SESSION_ID");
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
        self.hook_as(event, "s", prompt)
    }
    /// A hook call from host session `session`.
    fn hook_as(&self, event: &str, session: &str, prompt: &str) -> String {
        let mut child = self.cmd(&["hook", "claude"]).stdin(Stdio::piped()).stdout(Stdio::piped()).spawn().unwrap();
        let payload = format!(
            "{{\"session_id\":{:?},\"hook_event_name\":\"{}\",\"cwd\":{:?},\"stop_hook_active\":false,\"prompt\":{:?}}}",
            session,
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
    /// A store as a binary from before the canonical switch left it:
    /// `.saipen0/`, unmarked.
    fn init_transitional(&self) {
        self.ok(&["init"]);
        fs::remove_file(self.root.join(".saipen/format")).unwrap();
        fs::rename(self.root.join(".saipen"), self.root.join(".saipen0")).unwrap();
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
    assert!(!p.root.join(".saipen").exists());
}

#[test]
fn init_is_non_destructive_and_leaves_legacy_alone() {
    let p = Proj::new(false);
    p.write(".saipen/STATE.md", "legacy state\n");
    let first = p.ok(&["init"]);
    assert!(first.contains("an 8.x .saipen/ is here: untouched") && first.contains("saipen migrate --apply"), "{first}");
    assert!(first.contains("stand down here while .saipen0/ exists; rollback without losing memory: rename .saipen0/ to .saipen0-off/"));
    assert!(!first.contains("remove .saipen0"), "rollback advice must never delete memory");
    p.write(".saipen0/checks", "custom\n");
    let second = p.ok(&["init"]);
    assert!(second.contains("nothing overwritten"));
    assert_eq!(p.read(".saipen0/checks"), "custom\n");
    assert_eq!(p.read(".saipen/STATE.md"), "legacy state\n");
    // the advised rollback disables 0.x and keeps everything it learned
    p.ok(&["remember", "learned during the pilot", "--body", "keep me"]);
    fs::rename(p.root.join(".saipen0"), p.root.join(".saipen0-off")).unwrap();
    assert!(p.ok(&["json"]).contains("\"present\":false"));
    assert_eq!(p.hook("SessionStart"), "", "hooks are silent while rolled back");
    fs::rename(p.root.join(".saipen0-off"), p.root.join(".saipen0")).unwrap();
    assert!(p.ok(&["recall", "pilot"]).contains("keep me"));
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
    let leftovers: Vec<_> = fs::read_dir(p.root.join(".saipen")).unwrap().flatten().filter(|e| e.file_name().to_string_lossy().ends_with(".tmp")).collect();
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
    let h = p.read(".saipen/history.md");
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
    p.write(".saipen/checks", &format!("{}\n", FAIL));
    p.ok(&["goal", "set", "make the check green"]);

    let o = p.run(&["goal", "done"]);
    assert_eq!(code(&o), 3);
    assert!(out(&o).contains("never run"));

    assert_eq!(code(&p.run(&["check"])), 1);
    let o = p.run(&["goal", "done"]);
    assert_eq!(code(&o), 3);
    assert!(out(&o).contains("failing"));

    p.write(".saipen/checks", &format!("{}\n", PASS));
    p.ok(&["check"]);
    p.write("app.txt", "v2 edited after the check\n");
    let o = p.run(&["goal", "done"]);
    assert_eq!(code(&o), 3, "edit after the check must make the evidence stale: {}", out(&o));
    assert!(out(&o).contains("stale"));

    // bookkeeping inside .saipen never invalidates evidence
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
    p.write(".saipen/checks", &format!("{}\n", FAIL));
    p.ok(&["goal", "set", "g"]);
    let _ = p.run(&["check"]);
    p.ok(&["goal", "done", "--override", "flaky upstream service, user accepted"]);
    assert!(p.read(".saipen/history.md").contains("OVERRIDE (flaky upstream service, user accepted)"));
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
    assert_eq!(fs::read_dir(p.root.join(".saipen/memory")).unwrap().count(), 3);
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
    // `/goal cc` and `goal cc all` are the same cc
    for alias in ["/goal cc", "goal cc all"] {
        p.ok(&["goal", "pause"]);
        assert!(p.hook_prompt("UserPromptSubmit", alias).contains("resume the goal"), "{}", alias);
        assert!(p.ok(&["goal"]).contains("auto: on"), "{}", alias);
    }
    assert_eq!(p.hook_prompt("UserPromptSubmit", "/goal clear"), "", "other /goal text is the host's");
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
    // an option that holds one value here is never silently cut to one
    let added = p.ok(&["remember", "a fact", "--body", "b"]);
    let id = added.split('`').nth(1).unwrap().to_string();
    assert_eq!(code(&p.run(&["stale", &id, "--note", "one", "--note", "two"])), 2);
    assert_eq!(code(&p.run(&["goal", "set", "x", "--manual", "--evidence", "a", "--evidence", "b"])), 2);
}

/// The JSON string literal saipen writes for `s` (same escaping rules).
fn jstr(s: &str) -> String {
    let mut o = String::from("\"");
    for c in s.chars() {
        match c {
            '"' => o.push_str("\\\""),
            '\\' => o.push_str("\\\\"),
            '\n' => o.push_str("\\n"),
            '\r' => o.push_str("\\r"),
            '\t' => o.push_str("\\t"),
            c if (c as u32) < 0x20 => o.push_str(&format!("\\u{:04x}", c as u32)),
            c => o.push(c),
        }
    }
    o.push('"');
    o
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

// ------------------------------------------------ SAIHANDOFF XIX regressions

#[test]
fn staged_changes_before_the_first_commit_invalidate_evidence() {
    let p = Proj::new(true);
    p.ok(&["init"]);
    p.write("a.txt", "one\n");
    p.git(&["add", "a.txt"]); // HEAD is unborn: nothing committed yet
    p.ok(&["goal", "set", "g"]);
    p.ok(&["check", "--", PASS]);
    p.write("a.txt", "two\n");
    let o = p.run(&["goal", "done"]);
    assert_eq!(code(&o), 3, "a change to a staged file must make the evidence stale: {}", out(&o));
    p.git(&["add", "a.txt"]);
    p.ok(&["check", "--", PASS]);
    p.ok(&["goal", "done"]);
}

#[test]
fn a_check_that_changes_the_tree_is_never_evidence() {
    let p = Proj::new(true);
    p.write("a.txt", "one\n");
    p.git(&["add", "a.txt"]);
    p.git(&["commit", "-qm", "init"]);
    p.ok(&["init"]);
    p.ok(&["goal", "set", "g"]);
    let o = p.run(&["check", "--", "echo x>>a.txt"]);
    assert!(out(&o).contains("not evidence"), "{}", out(&o));
    // even after the tree is put back exactly as it was
    p.git(&["checkout", "--", "a.txt"]);
    assert_eq!(p.read("a.txt"), "one\n");
    let o = p.run(&["goal", "done"]);
    assert_eq!(code(&o), 3, "{}", out(&o));
    assert!(p.ok(&["json"]).contains("\"current\":false"));
}

#[test]
fn a_later_failure_is_not_hidden_by_an_earlier_pass() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    p.ok(&["goal", "set", "g"]);
    let cmd = if cfg!(windows) { "exit /b %SAIPEN_T%" } else { "exit $SAIPEN_T" };
    assert_eq!(code(&p.cmd(&["check", "--", cmd]).env("SAIPEN_T", "0").output().unwrap()), 0);
    assert_eq!(code(&p.cmd(&["check", "--", cmd]).env("SAIPEN_T", "1").output().unwrap()), 1);
    let o = p.run(&["goal", "done"]);
    assert_eq!(code(&o), 3, "the same command failed later on the same tree: {}", out(&o));
    assert!(out(&o).contains("latest run on this tree failed"));
    // a statement does not outvote a failing check either
    assert_eq!(code(&p.run(&["goal", "done", "--evidence", "looked fine to me"])), 3);
    assert_eq!(code(&p.cmd(&["check", "--", cmd]).env("SAIPEN_T", "0").output().unwrap()), 0);
    p.ok(&["goal", "done"]);
}

#[test]
fn override_is_distinguishable_from_verified_completion() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    p.ok(&["goal", "set", "forced"]);
    p.ok(&["goal", "done", "--override", "user accepted the risk"]);
    assert!(p.ok(&["json"]).contains("\"closed_by\":\"override\""));
    assert!(p.read(".saipen/history.md").contains("DONE-OVERRIDE: forced"));

    p.ok(&["goal", "set", "proven"]);
    p.ok(&["check", "--", PASS]);
    p.ok(&["goal", "done"]);
    assert!(p.ok(&["json"]).contains("\"closed_by\":\"checks\""));

    // no check ever ran in this project: only a statement remains
    let q = Proj::new(false);
    q.ok(&["init"]);
    q.ok(&["goal", "set", "stated"]);
    q.ok(&["goal", "done", "--evidence", "read the diff line by line"]);
    assert!(q.ok(&["json"]).contains("\"closed_by\":\"statement\""));
}

#[test]
fn objective_and_criteria_survive_byte_for_byte() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    let mut text = String::from(
        "# SAIHANDOFF XIX\n\n## 1. Evidence\nKeep `## Heading` lines.\n---\nnot frontmatter\n\n\
         ### Eesti: \u{f5}\u{e4}\u{f6}\u{fc} \u{d5}\u{c4}\u{d6}\u{dc} \u{161}\u{17e}\n\
         ## \u{420}\u{443}\u{441}\u{441}\u{43a}\u{438}\u{439}: \u{41f}\u{440}\u{438}\u{432}\u{435}\u{442}\n\
         ```rust\nfn main() { println!(\"\\\\n\"); }\n```\n    indented line\n\n## Acceptance\nnot a section of ours\n",
    );
    while text.len() < 150_000 {
        text.push_str("- filler line of a long pasted handoff, numbered for no reason\n");
    }
    text.push_str("END SAIHANDOFF XIX.\n");
    let mut child = p
        .cmd(&["goal", "set", "-", "--constraint", "no daemons\nsecond line", "--accept", "cargo test passes"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    child.stdin.take().unwrap().write_all(text.as_bytes()).unwrap();
    assert!(child.wait_with_output().unwrap().status.success());
    let want = text.trim_end();

    let shown = p.ok(&["goal"]);
    let objective = &shown[shown.find("\n\n").unwrap() + 2..];
    assert_eq!(objective, format!("{}\n", want), "goal show must print the objective unchanged");

    let j = p.ok(&["json"]);
    assert!(j.contains(&format!("\"objective\":{}", jstr(want))), "json objective differs");
    assert!(j.contains(&format!("\"constraints\":[{}]", jstr("no daemons\nsecond line"))), "{}", &j[..300]);
    assert!(j.contains(&format!("\"acceptance\":[{}]", jstr("cargo test passes"))));

    // the brief stays small and points at the rest
    let b = p.ok(&["brief"]);
    assert!(b.len() < 9000, "brief {} bytes", b.len());
    assert!(b.contains("objective continues") && b.contains("## 1. Evidence"), "{}", &b[..500]);

    // the same through `cc <text>` in chat
    let q = Proj::new(false);
    q.ok(&["init"]);
    let msg = "## Plan\nfix \u{f5}\u{e4}\u{f6}\u{fc}\n## \u{41f}\u{43b}\u{430}\u{43d}\nstep two";
    q.hook_prompt("UserPromptSubmit", &format!("cc {}", msg));
    assert!(q.ok(&["json"]).contains(&format!("\"objective\":{}", jstr(msg))));
}

#[test]
fn concurrent_checkpoints_lose_nothing() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    p.ok(&["goal", "set", "parallel agents"]);
    let exe = env!("CARGO_BIN_EXE_saipen");
    let handles: Vec<_> = (0..6)
        .map(|i| {
            let root = p.root.clone();
            std::thread::spawn(move || {
                for j in 0..2 {
                    let ok = Command::new(exe)
                        .args(["checkpoint", "--done", &format!("agent{}-step{}", i, j)])
                        .current_dir(&root)
                        .env("GIT_CEILING_DIRECTORIES", root.parent().unwrap())
                        .env("SAIPEN0_HOME", root.join("no-user-home"))
                        .output()
                        .unwrap()
                        .status
                        .success();
                    assert!(ok);
                }
            })
        })
        .collect();
    for h in handles {
        h.join().unwrap();
    }
    let j = p.ok(&["json"]);
    for i in 0..6 {
        for k in 0..2 {
            assert!(j.contains(&format!("agent{}-step{}", i, k)), "lost update: agent{}-step{} missing", i, k);
        }
    }
}

#[test]
fn a_checkpoint_from_another_goal_is_never_current() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    p.ok(&["goal", "set", "goal A"]);
    p.ok(&["checkpoint", "--next", "A-next-step"]);
    let old_state = p.read(".saipen/state.md");
    p.ok(&["goal", "set", "goal B"]);
    // as if `goal set` died after writing goal.md but before state.md
    p.write(".saipen/state.md", &old_state);
    let j = p.ok(&["json"]);
    assert!(!j.contains("A-next-step"), "{}", j);
    assert!(!p.ok(&["brief"]).contains("A-next-step"));
    p.ok(&["checkpoint", "--next", "B-next"]);
    assert!(p.ok(&["brief"]).contains("Next: B-next"));
}

#[test]
fn productive_work_continues_past_any_fixed_count() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    p.ok(&["goal", "set", "long refactor"]);
    for i in 0..60 {
        p.write("work.txt", &format!("state {}\n", i));
        assert!(p.hook("Stop").contains("block"), "iteration {} made real progress", i);
    }
}

#[test]
fn restamped_checkpoints_and_talk_are_not_progress() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    p.ok(&["goal", "set", "g"]);
    assert!(p.hook("Stop").contains("block"));
    // same text again: only timestamps move
    p.ok(&["checkpoint", "--next", "same step"]);
    assert!(p.hook("Stop").contains("block"), "first rewording is allowed");
    p.ok(&["checkpoint", "--next", "same step"]);
    // force a timestamp-only change; same-second checkpoints would hide it
    let st = p.read(".saipen/state.md");
    let line = st.lines().find(|l| l.starts_with("updated:")).unwrap().to_string();
    p.write(".saipen/state.md", &st.replace(&line, "updated: 2001-01-01T00:00:00Z"));
    assert_eq!(p.hook("Stop"), "", "a re-stamped checkpoint is not progress");
    // only words change: at most two nudges, then the stop is allowed
    let mut blocks = 0;
    for i in 0..6 {
        p.ok(&["checkpoint", "--next", &format!("reworded plan {}", i)]);
        if p.hook("Stop").contains("block") {
            blocks += 1;
        }
    }
    assert!(blocks <= 2, "talk without work got {} nudges", blocks);
    // real work restarts the nudging
    p.write("w.txt", "x\n");
    assert!(p.hook("Stop").contains("block"));
}

#[test]
fn a_flapping_tree_is_not_progress() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    p.ok(&["goal", "set", "g"]);
    p.write("f.txt", "a\n");
    assert!(p.hook("Stop").contains("block"));
    p.write("f.txt", "b\n");
    assert!(p.hook("Stop").contains("block"));
    p.write("f.txt", "a\n");
    assert_eq!(p.hook("Stop"), "", "back to a state already seen: a loop, not progress");
    p.write("f.txt", "b\n");
    assert_eq!(p.hook("Stop"), "");
}

#[test]
fn memory_ids_cannot_escape_the_memory_folder() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    p.write(".saipen/x.md", "---\nstatus: fact\n---\nkeep\n");
    p.write("victim.md", "---\nstatus: fact\n---\nkeep\n");
    for bad in ["../x", "..\\x", "../../victim", "/etc/passwd", "C:x", "con"] {
        let o = p.run(&["stale", bad]);
        assert_ne!(code(&o), 0, "{} accepted", bad);
    }
    assert_eq!(p.read(".saipen/x.md"), "---\nstatus: fact\n---\nkeep\n");
    assert_eq!(p.read("victim.md"), "---\nstatus: fact\n---\nkeep\n");
    let o = p.ok(&["remember", "t", "--id", "../../evil"]);
    assert!(o.contains("`evil`"), "{}", o);
    assert!(p.root.join(".saipen/memory/evil.md").exists());
    assert!(!p.root.join("evil.md").exists() && !p.root.join(".saipen/evil.md").exists());
    let o = p.ok(&["remember", "Con"]);
    assert!(o.contains("`con-note`"), "{}", o);
}

#[test]
fn generation_homes_do_not_mix() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    p.write("legacy-home/style.md", "LEGACY VOICE\n");
    p.write("new-home/style.md", "---\nreply_language: et\nmax_lines: 6\n---\nNEW VOICE\n");
    let o = p
        .cmd(&["brief"])
        .env("SAIPEN_HOME", p.root.join("legacy-home"))
        .env("SAIPEN0_HOME", p.root.join("new-home"))
        .output()
        .unwrap();
    let b = out(&o);
    assert!(b.contains("NEW VOICE") && !b.contains("LEGACY VOICE"), "{}", b);
    assert!(b.contains("Reply language: et") && b.contains("at most 6 lines"), "{}", b);
    // The cap is for routine reports: it never cuts what the work needs.
    let cap = b.lines().find(|l| l.contains("at most 6 lines")).unwrap();
    assert!(cap.contains("Routine") && cap.contains("diagnostics") && cap.contains("evidence") && cap.contains("handoffs"), "{}", cap);
    let o = p.cmd(&["brief"]).env("SAIPEN_HOME", p.root.join("legacy-home")).output().unwrap();
    assert!(!out(&o).contains("LEGACY VOICE"), "SAIPEN_HOME belongs to 8.x and is ignored");
}

#[test]
fn the_default_home_is_dot_saipen_unless_an_older_install_has_dot_saipen0() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    let acct = p.root.join("acct");
    p.write("acct/.saipen/style.md", "NEW PATH VOICE\n");
    let brief = || {
        let o = p.cmd(&["brief"]).env_remove("SAIPEN0_HOME").env("USERPROFILE", &acct).env("HOME", &acct).output().unwrap();
        out(&o)
    };
    let b = brief();
    assert!(b.contains("NEW PATH VOICE"), "{}", b);
    // A machine that still has the older ~/.saipen0 keeps using it.
    p.write("acct/.saipen0/style.md", "OLDER INSTALL VOICE\n");
    let b = brief();
    assert!(b.contains("OLDER INSTALL VOICE") && !b.contains("NEW PATH VOICE"), "{}", b);
    // SAIPEN0_HOME, when set, names the home outright.
    let o = p.cmd(&["brief"]).env("SAIPEN0_HOME", acct.join(".saipen")).env("USERPROFILE", &acct).env("HOME", &acct).output().unwrap();
    assert!(out(&o).contains("NEW PATH VOICE"), "{}", out(&o));
}

#[test]
fn import_legacy_reports_skips_avoids_collisions_and_keeps_requests() {
    let p = Proj::new(false);
    p.write(".saipen/STATE.md", "task: T-9\n");
    p.write(".saipen/KNOWLEDGE/a/b.md", "nested b\n");
    p.write(".saipen/KNOWLEDGE/a__b.md", "flat b\n");
    p.write(".saipen/KNOWLEDGE/big.md", &"x".repeat(300 * 1024));
    p.write(".saipen/intake/active/SRC-007.md", "# Port the HUD to DDS\nfull user request text\n");
    p.write(".saipen/intake/active/SRC-007.meta.json", "{\"received_at\":\"2026-11-02T10:00:00Z\"}");
    // requests that name tickets: done on the board, open on it, not on it
    p.write(".saipen/BOARD.md", "## DOING\n\n## BLOCKED\n- [ ] T-20 waits on the vendor (after T-13)\n\n## DONE (last 50)\n- [x] T-13 HUD port shipped\n- [x] T-21 parser\n");
    p.write(".saipen/intake/active/SRC-008.md", "# Ship the HUD port\n");
    p.write(".saipen/intake/active/SRC-008.meta.json", "{\"received_at\":\"2026-11-03T10:00:00Z\",\"linked_work\":\"T-13\"}");
    p.write(".saipen/intake/active/SRC-009.md", "# Two things\n");
    p.write(".saipen/intake/active/SRC-009.meta.json", "{\"received_at\":\"2026-11-04T10:00:00Z\",\"linked_work\":[\"T-21\",\"T-20\"]}");
    p.write(".saipen/intake/active/SRC-010.md", "# Lost ticket\n");
    p.write(".saipen/intake/active/SRC-010.meta.json", "{\"received_at\":\"2026-11-05T10:00:00Z\",\"linked_work\":\"T-99\"}");
    p.write(".saipen/KNOWLEDGE/gone.md", "will be removed\n");
    p.ok(&["init"]);
    let o = p.ok(&["import-legacy"]);
    assert!(o.contains("skipped KNOWLEDGE/big.md"), "{}", o);
    let dest = ".saipen0/import/legacy/";
    assert_eq!(p.read(&format!("{}KNOWLEDGE__a__b.md", dest)), "nested b\n");
    assert_eq!(p.read(&format!("{}KNOWLEDGE__a__b-2.md", dest)), "flat b\n");
    assert!(p.read(&format!("{}request__SRC-007.md", dest)).contains("full user request text"));
    let open = p.read(&format!("{}open-work.md", dest));
    assert!(open.contains("SRC-007.md (2026-11-02): Port the HUD to DDS\n"), "{}", open);
    // finished work is marked, never offered as open
    assert!(open.contains("SRC-008.md (2026-11-03): Ship the HUD port [T-13 DONE: finished on the 8.x board, never reopened]\n"), "{}", open);
    assert!(open.contains("SRC-009.md (2026-11-04): Two things [T-21 DONE, T-20 BLOCKED]\n"), "{}", open);
    assert!(open.contains("SRC-010.md (2026-11-05): Lost ticket [T-99 not on the board]\n"), "{}", open);
    assert!(open.contains("[BLOCKED] - [ ] T-20 waits on the vendor (after T-13)\n") && !open.contains("HUD port shipped"), "{}", open);
    assert!(p.read(&format!("{}INDEX.md", dest)).contains("SKIPPED KNOWLEDGE/big.md"));
    // a second run never mixes with files from the first
    fs::remove_file(p.root.join(".saipen/KNOWLEDGE/gone.md")).unwrap();
    p.ok(&["import-legacy"]);
    assert!(!p.root.join(format!("{}KNOWLEDGE__gone.md", dest)).exists());
    assert!(p.root.join(".saipen0/import/legacy.prev/KNOWLEDGE__gone.md").exists());
}

#[cfg(windows)]
#[test]
fn an_unreadable_file_makes_evidence_unavailable_not_valid() {
    use std::os::windows::fs::OpenOptionsExt;
    let p = Proj::new(true);
    p.ok(&["init"]);
    p.ok(&["goal", "set", "g"]);
    p.write("held.txt", "secret state\n");
    let held = fs::OpenOptions::new().read(true).share_mode(0).open(p.root.join("held.txt")).unwrap();
    let o = p.run(&["check", "--", PASS]);
    assert!(out(&o).contains("not evidence"), "{}", out(&o));
    let o = p.run(&["goal", "done"]);
    assert_eq!(code(&o), 3, "{}", out(&o));
    assert!(out(&o).contains("cannot fingerprint"), "{}", out(&o));
    drop(held);
    p.ok(&["check", "--", PASS]);
    p.ok(&["goal", "done"]);
}

fn goal_id(p: &Proj) -> String {
    p.ok(&["goal"]).lines().find_map(|l| l.strip_prefix("id: ")).unwrap().trim().to_string()
}

#[test]
fn a_late_writer_from_a_replaced_goal_is_refused() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    p.ok(&["goal", "set", "goal A"]);
    let a = goal_id(&p);
    p.ok(&["checkpoint", "--goal", &a, "--next", "A-step"]);
    p.ok(&["goal", "set", "goal B"]);
    let b = goal_id(&p);
    assert_ne!(a, b);
    assert!(p.ok(&["brief"]).contains(&format!("checkpoint --goal {}", b)));
    let o = p.run(&["checkpoint", "--goal", &a, "--next", "A-late", "--done", "A-done"]);
    assert_eq!(code(&o), 3, "{}", out(&o));
    let o = p.run(&["goal", "done", "--goal", &a, "--override", "agent A thinks it is done"]);
    assert_eq!(code(&o), 3, "{}", out(&o));
    let j = p.ok(&["json"]);
    assert!(!j.contains("A-late") && !j.contains("A-done") && !j.contains("agent A"), "{}", j);
    assert!(p.ok(&["goal"]).contains("status: open"));
    p.ok(&["checkpoint", "--goal", &b, "--next", "B-step"]);
    assert!(p.ok(&["brief"]).contains("B-step"));
}

#[test]
fn a_replaced_goal_is_kept_whole_in_history() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    let objective = "Port the parser.\n\n## Rules\n- keep ```fences``` intact\n- Eesti: õun, Русский: ёж";
    p.ok(&["goal", "set", objective, "--constraint", "no new deps\nnot even dev ones", "--accept", "cargo test passes"]);
    p.ok(&["checkpoint", "--next", "wire the lexer", "--done", "read the old parser", "--note", "the grammar is LL(1)"]);
    p.ok(&["goal", "set", "something else entirely"]);
    let h = p.read(".saipen/history.md");
    for want in [objective, "no new deps\n  not even dev ones", "cargo test passes", "wire the lexer", "read the old parser", "the grammar is LL(1)"] {
        assert!(h.contains(want), "history lost {:?}:\n{}", want, h);
    }
}

#[test]
fn changes_inside_nested_repositories_invalidate_evidence() {
    let p = Proj::new(true);
    p.write("top.txt", "top\n");
    p.git(&["add", "top.txt"]);
    p.git(&["commit", "-q", "-m", "top"]);
    // an untracked nested repository: git lists it as `nested/` only
    p.write("nested/lib.txt", "v1\n");
    for args in [&["init", "-q"][..], &["config", "user.email", "t@example.invalid"], &["config", "user.name", "t"], &["add", "lib.txt"], &["commit", "-q", "-m", "n"]] {
        assert!(Command::new("git").arg("-C").arg(p.root.join("nested")).args(args).output().unwrap().status.success());
    }
    p.ok(&["init"]);
    p.ok(&["goal", "set", "g"]);
    p.ok(&["check", "--", PASS]);
    p.write("nested/lib.txt", "v2\n");
    assert_eq!(code(&p.run(&["goal", "done"])), 3, "a change inside nested/ went unseen");
    p.ok(&["check", "--", PASS]);
    p.write("nested/lib.txt", "v3\n");
    assert_eq!(code(&p.run(&["goal", "done"])), 3, "a second change inside nested/ went unseen");
    p.write("nested/new.txt", "x\n");
    p.ok(&["check", "--", PASS]);
    p.write("nested/new.txt", "y\n");
    assert_eq!(code(&p.run(&["goal", "done"])), 3, "an untracked file inside nested/ went unseen");
    p.ok(&["check", "--", PASS]);
    p.ok(&["goal", "done"]);
}

#[test]
fn a_second_change_inside_a_dirty_submodule_invalidates_evidence() {
    let p = Proj::new(true);
    p.write("sub/lib.txt", "v1\n");
    let sub = p.root.join("sub");
    for args in [&["init", "-q"][..], &["config", "user.email", "t@example.invalid"], &["config", "user.name", "t"], &["add", "lib.txt"], &["commit", "-q", "-m", "s"]] {
        assert!(Command::new("git").arg("-C").arg(&sub).args(args).output().unwrap().status.success());
    }
    p.write(".gitmodules", "[submodule \"sub\"]\n\tpath = sub\n\turl = ./sub\n");
    p.git(&["add", ".gitmodules", "sub"]);
    p.git(&["commit", "-q", "-m", "with submodule"]);
    p.ok(&["init"]);
    p.ok(&["goal", "set", "g"]);
    p.write("sub/lib.txt", "v2\n");
    p.ok(&["check", "--", PASS]);
    // git itself only says "sub is dirty", the same text both times
    p.write("sub/lib.txt", "v3\n");
    assert_eq!(code(&p.run(&["goal", "done"])), 3, "a second change inside the submodule went unseen");
    p.ok(&["check", "--", PASS]);
    p.ok(&["goal", "done"]);
}

// ------------------------------------------------ SAIHANDOFF XXI regressions

/// The id in `"<key>":{"id":"..."` / `"<key>":{"goal":"..."` of a snapshot.
fn field_after(j: &str, prefix: &str) -> String {
    let i = j.find(prefix).unwrap_or_else(|| panic!("{} not in {}", prefix, j)) + prefix.len();
    j[i..].split('"').next().unwrap().to_string()
}

#[test]
fn generated_instructions_bind_every_write_to_their_goal() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    let o = p.hook_prompt("UserPromptSubmit", "cc port the parser");
    let a = goal_id(&p);
    for cmd in ["checkpoint", "goal done", "goal block"] {
        assert!(o.contains(&format!("{} --goal {}", cmd, a)), "cc text leaves `{}` unbound: {}", cmd, o);
    }
    let stop = p.hook("Stop");
    assert!(stop.contains(&format!("goal {} is still open", a)) && stop.contains("port the parser"), "{}", stop);
    for cmd in ["checkpoint", "goal done", "goal block", "goal pause"] {
        assert!(stop.contains(&format!("{} --goal {}", cmd, a)), "Stop text leaves `{}` unbound: {}", cmd, stop);
    }
    let brief = p.ok(&["brief"]);
    for cmd in ["checkpoint", "goal done", "goal block", "goal pause"] {
        assert!(brief.contains(&format!("{} --goal {}", cmd, a)), "brief leaves `{}` unbound: {}", cmd, brief);
    }
    p.ok(&["goal", "pause", "--goal", &a]);
    assert!(p.hook_prompt("UserPromptSubmit", "cc").contains(&format!("goal done --goal {}", a)));
    // another session replaces the goal; the first session's instructions
    // now name a goal that is gone, and acting on them changes nothing
    p.ok(&["goal", "set", "goal B"]);
    for args in [&["checkpoint", "--goal", &a, "--done", "A work"][..], &["goal", "done", "--goal", &a, "--evidence", "A verified"], &["goal", "pause", "--goal", &a]] {
        assert_eq!(code(&p.run(args)), 3, "{:?}", args);
    }
    let j = p.ok(&["json"]);
    assert!(!j.contains("A work") && !j.contains("A verified") && j.contains("\"auto\":true"), "{}", j);
}

#[test]
fn json_never_pairs_a_goal_with_another_goals_checkpoint() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    p.ok(&["goal", "set", "g0"]);
    let exe = env!("CARGO_BIN_EXE_saipen");
    let root = p.root.clone();
    let writer = std::thread::spawn(move || {
        for i in 1..=25 {
            let ok = Command::new(exe)
                .args(["goal", "set", &format!("g{}", i)])
                .current_dir(&root)
                .env("GIT_CEILING_DIRECTORIES", root.parent().unwrap())
                .env("SAIPEN0_HOME", root.join("no-user-home"))
                .output()
                .unwrap()
                .status
                .success();
            assert!(ok);
        }
    });
    let mut reads = 0;
    while !writer.is_finished() || reads == 0 {
        let j = p.ok(&["json"]);
        let g = field_after(&j, "\"goal\":{\"id\":\"");
        let c = field_after(&j, "\"checkpoint\":{\"goal\":\"");
        assert_eq!(g, c, "snapshot pairs goal {} with the checkpoint of {}: {}", g, c, j);
        reads += 1;
    }
    writer.join().unwrap();
    assert!(reads > 1);
}

#[test]
fn changes_git_is_told_to_ignore_still_invalidate_evidence() {
    let p = Proj::new(true);
    p.write("cfg.txt", "v1\n");
    p.write("sparse.txt", "s1\n");
    p.git(&["add", "cfg.txt", "sparse.txt"]);
    p.git(&["commit", "-q", "-m", "c"]);
    p.git(&["update-index", "--assume-unchanged", "cfg.txt"]);
    p.git(&["update-index", "--skip-worktree", "sparse.txt"]);
    p.ok(&["init"]);
    p.ok(&["goal", "set", "g"]);
    p.ok(&["check", "--", PASS]);
    p.write("cfg.txt", "v2\n");
    assert_eq!(code(&p.run(&["goal", "done"])), 3, "an assume-unchanged file changed unseen");
    p.ok(&["check", "--", PASS]);
    p.write("sparse.txt", "s2\n");
    assert_eq!(code(&p.run(&["goal", "done"])), 3, "a skip-worktree file changed unseen");
    p.ok(&["check", "--", PASS]);
    fs::remove_file(p.root.join("sparse.txt")).unwrap();
    assert_eq!(code(&p.run(&["goal", "done"])), 3, "a skip-worktree file vanished unseen");
    p.ok(&["check", "--", PASS]);
    p.ok(&["goal", "done"]);
}

// ----------------------------------------------- SAIHANDOFF XXII regression

/// Two host sessions in one project. Session B replaces the goal while
/// session A is still running. A's next Stop must not hand it the new goal
/// (its id, its text or commands bound to it): A never saw that goal.
#[test]
fn an_old_session_is_never_handed_the_replacement_goal() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    p.hook_as("UserPromptSubmit", "A", "cc goal A: port the lexer");
    let a = goal_id(&p);
    p.hook_as("SessionStart", "B", "");
    p.write("work.txt", "step 1\n");
    assert!(p.hook_as("Stop", "A", "").contains(&format!("goal {} is still open", a)));
    // B replaces the goal while A is mid-turn
    p.hook_as("UserPromptSubmit", "B", "cc goal B: rewrite the docs");
    let b = goal_id(&p);
    assert_ne!(a, b);
    let stop_a = p.hook_as("Stop", "A", "");
    assert!(!stop_a.contains(&b) && !stop_a.contains("rewrite the docs"), "old session handed the new goal: {}", stop_a);
    assert!(!stop_a.contains("\"decision\":\"block\""), "old session kept running for a goal it never saw: {}", stop_a);
    assert!(stop_a.contains("replaced"), "the user is told why A stopped: {}", stop_a);
    // B, the session that set it, is carried on
    p.write("work.txt", "step 2\n");
    assert!(p.hook_as("Stop", "B", "").contains(&format!("goal {} is still open", b)));
    // A session started after the replacement was shown the goal: it may carry it
    p.hook_as("SessionStart", "C", "");
    p.write("work.txt", "step 3\n");
    assert!(p.hook_as("Stop", "C", "").contains(&format!("goal {} is still open", b)));
    // A resumed: its new SessionStart showed it goal B, so from now on B is its goal
    p.hook_as("SessionStart", "A", "");
    p.write("work.txt", "step 4\n");
    assert!(p.hook_as("Stop", "A", "").contains(&format!("goal {} is still open", b)));
    // a goal set from an agent's shell names that session; others are not handed it
    let o = p.cmd(&["goal", "set", "goal D: from a shell"]).env("CLAUDE_CODE_SESSION_ID", "D").output().unwrap();
    assert!(o.status.success());
    let d = goal_id(&p);
    p.write("work.txt", "step 5\n");
    assert!(p.hook_as("Stop", "D", "").contains(&format!("goal {} is still open", d)));
    assert!(!p.hook_as("Stop", "B", "").contains(&d));
    // set from a plain terminal (no session): any session may carry it, as before,
    // and the one carried on keeps it when another session joins later
    p.ok(&["goal", "set", "goal E: from the user's terminal"]);
    p.write("work.txt", "e1\n");
    assert!(p.hook_as("Stop", "B", "").contains("is still open"));
    p.hook_as("SessionStart", "F", "");
    p.write("work.txt", "e2\n");
    p.write("work.txt", "step 6\n");
    assert!(p.hook_as("Stop", "B", "").contains("is still open"));
}

fn inbox_names(p: &Proj, dir: &str) -> Vec<String> {
    let mut v: Vec<String> = fs::read_dir(p.root.join(dir))
        .map(|rd| rd.flatten().map(|e| e.file_name().to_string_lossy().to_string()).filter(|n| !n.starts_with('.')).collect())
        .unwrap_or_default();
    v.sort();
    v
}

#[test]
fn a_handoff_waits_across_sessions_and_leaves_only_with_its_result() {
    let from = Proj::new(false);
    from.ok(&["init"]);
    // the receiver has no SAIPEN yet: the inbox is plain files
    let to = Proj::new(false);
    let target = to.root.display().to_string();
    let text = "# SAIHANDOFF T1 — port the parser\n\n## DO\n1. lexer\n2. parser\n\nACCEPT: fixtures 1-30 green\n";
    let mut child = from.cmd(&["handoff", "send", &target, "-"]).stdin(Stdio::piped()).stdout(Stdio::piped()).spawn().unwrap();
    child.stdin.take().unwrap().write_all(text.as_bytes()).unwrap();
    let o = child.wait_with_output().unwrap();
    assert!(o.status.success() && out(&o).contains("delivered:"), "{}", out(&o));
    // same title, same second: a second file, never an overwrite
    from.ok(&["handoff", "send", &target, "a short note", "--title", "SAIHANDOFF T1 — port the parser"]);
    let names = inbox_names(&to, "audit/ingest");
    assert_eq!(names.len(), 2, "{:?}", names);
    assert!(names.iter().all(|n| n.contains("saihandoff-t1-port-the-parser")), "{:?}", names);
    let first = names.iter().find(|n| to.read(&format!("audit/ingest/{}", n)) == text).expect("delivered verbatim").clone();
    let stem = first.trim_end_matches(".md").to_string();
    let other = names.iter().find(|n| **n != first).unwrap().trim_end_matches(".md").to_string();
    assert!(to.ok(&["handoff"]).matches("waiting").count() == 2);

    // SAIPEN arrives later; an empty session sees names, not content
    to.ok(&["init"]);
    let brief = to.ok(&[]);
    assert!(brief.contains("## Incoming handoffs") && brief.contains(&stem), "{}", brief);
    assert!(!brief.contains("fixtures 1-30"), "handoff content stays on demand");
    // bare cc with no goal: pointed at the inbox, no goal invented
    let cc = to.hook_as("UserPromptSubmit", "s1", "cc");
    assert!(cc.contains("no open goal") && cc.contains("handoff take") && cc.contains(&stem), "{}", cc);
    assert!(to.ok(&["goal"]).contains("no goal set"));

    // taken on as the goal: verbatim, with where it came from
    to.ok(&["handoff", "take", &stem, "--as-goal"]);
    let g = to.ok(&["goal"]);
    assert!(g.contains("ACCEPT: fixtures 1-30 green") && g.contains(&format!("audit/ingest/{}.taken.md", stem)), "{}", g);
    // the two names may straddle a second, so compare them as a set
    let mut want = vec![format!("{}.md", other), format!("{}.taken.md", stem)];
    want.sort();
    assert_eq!(inbox_names(&to, "audit/ingest"), want);
    assert_ne!(code(&to.run(&["handoff", "take", &stem])), 0, "a second agent cannot take it again");
    // a new file never replaces the open goal on its own
    let o = to.run(&["handoff", "take", &other, "--as-goal"]);
    assert_eq!(code(&o), 3, "{}", out(&o));
    assert!(to.ok(&["handoff"]).contains(&format!("waiting  audit/ingest/{}.md", other)));

    // the session dies; an empty one sends only `cc`
    to.ok(&["checkpoint", "--next", "the parser", "--done", "lexer ported"]);
    let start = to.hook_as("SessionStart", "s2", "");
    for want in ["port the parser", "Next: the parser", "lexer ported", &format!("Waiting: {}", other), &format!("Taken, in progress: {}", stem)] {
        assert!(start.contains(want), "{} missing from {}", want, start);
    }
    let cc2 = to.hook_as("UserPromptSubmit", "s2", "cc");
    assert!(cc2.contains("reconcile") && cc2.contains("Incoming: 1 handoff(s) waiting and 1 taken"), "{}", cc2);
    to.write("work.txt", "parser\n");
    assert!(to.hook_as("Stop", "s2", "").contains("Incoming: 1 handoff(s)"));
    assert!(to.ok(&["json"]).contains(&format!("\"inbox\":{{\"pending\":[\"{}\"],\"taken\":[\"{}\"]}}", other, stem)));

    // handled: the original unchanged, the result after it, out of the inbox
    assert_eq!(code(&to.run(&["handoff", "done", &stem])), 2, "a result is required");
    to.ok(&["handoff", "done", &stem, "--result", "lexer and parser ported; fixtures 1-30 green"]);
    let archived = to.read(&format!("audit/archive/{}.md", stem));
    assert!(archived.starts_with(text) && archived.contains("## Result (") && archived.ends_with("fixtures 1-30 green\n"), "{}", archived);
    assert_eq!(inbox_names(&to, "audit/ingest"), vec![format!("{}.md", other)]);
    // given back, and nothing outside the inbox can be named
    to.ok(&["handoff", "take", &other]);
    to.ok(&["handoff", "release", &other]);
    assert_eq!(inbox_names(&to, "audit/ingest"), vec![format!("{}.md", other)]);
    assert_ne!(code(&to.run(&["handoff", "take", "../x"])), 0);
}

fn ingest(p: &Proj) -> Vec<String> {
    inbox_names(p, "audit/ingest")
}

#[test]
fn an_interrupted_inbox_move_is_finished_never_duplicated() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    p.ok(&["goal", "set", "work through the inbox"]);
    let i = p.root.join("audit/ingest");

    // claim interrupted between link and unlink: both names, one file. The
    // claim never returned, so nobody holds it: it waits.
    p.write("audit/ingest/task.md", "# task\nport it\n");
    fs::hard_link(i.join("task.md"), i.join("task.taken.md")).unwrap();
    let l = p.ok(&["handoff"]);
    assert!(l.contains("waiting  audit/ingest/task.md") && !l.contains("taken "), "{}", l);
    p.ok(&["handoff", "done", "task", "--result", "ported"]);
    assert!(ingest(&p).is_empty(), "the leftover name must not come back as pending: {:?}", ingest(&p));
    assert!(!p.ok(&[]).contains("Incoming handoffs"));
    // the interrupted claim run again succeeds
    p.write("audit/ingest/again.md", "again\n");
    fs::hard_link(i.join("again.md"), i.join("again.taken.md")).unwrap();
    p.ok(&["handoff", "take", "again"]);
    assert_eq!(ingest(&p), ["again.taken.md"]);
    // `x.taken` names the taken file of x
    p.ok(&["handoff", "done", "again.taken", "--result", "done"]);
    assert!(ingest(&p).is_empty() && p.read("audit/archive/again.md").starts_with("again\n"));
    // a handoff that merely starts like an archived one is not taken for it
    p.write("audit/archive/pre.md", "foo\n---\n\n## Result (2026-01-01T00:00:00Z)\n\nquoted\n\n---\n\n## Result (2026-01-02T00:00:00Z)\n\nreal\n");
    p.write("audit/ingest/pre.md", "foo\n");
    assert!(p.ok(&["handoff"]).contains("waiting  audit/ingest/pre.md"));
    p.ok(&["handoff", "take", "pre"]);
    p.ok(&["handoff", "release", "pre"]);
    assert_eq!(ingest(&p), ["pre.md"]);
    fs::remove_file(i.join("pre.md")).unwrap();

    // done interrupted after its result was written, before the taken file
    // left; the result quotes the result marker itself
    let first = "second\n\n---\n\n## Result (2026-12-15T00:00:00Z)\n\nfirst try, quoting \n---\n\n## Result (x)\n";
    p.write("audit/ingest/t2.md", "second\n");
    p.ok(&["handoff", "take", "t2"]);
    p.write("audit/archive/.t2.closing", first);
    assert!(p.ok(&["handoff"]).contains("no handoffs"), "handled work is not pending again");
    assert!(p.ok(&["json"]).contains("\"inbox\":{\"pending\":[],\"taken\":[]}"));
    let o = p.ok(&["handoff", "done", "t2", "--result", "second try"]);
    assert!(o.contains("already archived"), "{}", o);
    assert!(ingest(&p).is_empty(), "{:?}", ingest(&p));
    assert_eq!(inbox_names(&p, "audit/archive").iter().filter(|n| n.contains("t2")).collect::<Vec<_>>(), ["t2.md"]);
    assert_eq!(p.read("audit/archive/t2.md"), first);
    // the move into the archive linked, never returned: one archive entry
    p.write("audit/archive/.t8.closing", "eight\n\n---\n\n## Result (t)\n\nr\n");
    fs::hard_link(p.root.join("audit/archive/.t8.closing"), p.root.join("audit/archive/t8.md")).unwrap();
    p.write("audit/ingest/.saipen-t9.4242.tmp", "a temp file of a dead send");
    p.write("audit/ingest/.someone-elses.tmp", "not ours");
    // a different taken file that merely opens the closing text stays
    p.write("audit/archive/.t10.closing", "abc\n---\n\n## Result (t)\n\nr\n");
    p.write("audit/ingest/t10.taken.md", "ab");
    let me = p.root.display().to_string();
    p.ok(&["handoff", "send", &me, "a new one"]); // delivering settles too
    assert_eq!(p.read("audit/ingest/t10.taken.md"), "ab");
    assert!(p.read("audit/archive/t10.md").starts_with("abc\n"));
    fs::remove_file(p.root.join("audit/ingest/t10.taken.md")).unwrap();
    for n in ingest(&p).into_iter().filter(|n| n.ends_with("a-new-one.md")) {
        fs::remove_file(i.join(n)).unwrap();
    }
    let _ = p.run(&["handoff", "release", "nothing-here"]); // any inbox command settles first
    assert!(!p.root.join("audit/archive/.t2.closing").exists() && !p.root.join("audit/archive/.t8.closing").exists());
    assert_eq!(inbox_names(&p, "audit/archive").iter().filter(|n| n.contains("t8")).collect::<Vec<_>>(), ["t8.md"]);
    assert!(!p.root.join("audit/ingest/.saipen-t9.4242.tmp").exists());
    assert_eq!(p.read("audit/ingest/.someone-elses.tmp"), "not ours");

    // release interrupted (or retried) with both names: it completes
    p.write("audit/ingest/t3.md", "third\n");
    p.ok(&["handoff", "take", "t3"]);
    fs::hard_link(i.join("t3.taken.md"), i.join("t3.md")).unwrap();
    p.ok(&["handoff", "release", "t3"]);
    assert_eq!(ingest(&p), ["t3.md"]);
    p.ok(&["handoff", "take", "t3"]);
    p.ok(&["handoff", "release", "t3"]);
    p.ok(&["handoff", "release", "t3"]); // a retry of a finished release is answered, not an error
    assert_eq!(ingest(&p), ["t3.md"]);

    // different contents under one name: nothing is removed or overwritten
    p.write("audit/ingest/t4.taken.md", "four, taken\n");
    p.write("audit/ingest/t4.md", "four, a different one\n");
    let l = p.ok(&["handoff"]);
    assert!(l.contains("waiting  audit/ingest/t4.md") && l.contains("taken    audit/ingest/t4.taken.md"), "{}", l);
    assert_ne!(code(&p.run(&["handoff", "release", "t4"])), 0);
    assert_ne!(code(&p.run(&["handoff", "take", "t4"])), 0);
    assert_eq!(p.read("audit/ingest/t4.md"), "four, a different one\n");
    p.ok(&["handoff", "done", "t4", "--result", "the taken one"]);
    assert!(p.read("audit/archive/t4.md").starts_with("four, taken\n"));
    assert_eq!(p.read("audit/ingest/t4.md"), "four, a different one\n", "the other one still waits");
    p.ok(&["handoff", "take", "t4"]);

    // two agents complete one handoff at once: one archive, both told
    p.write("audit/ingest/t5.md", "five\n");
    p.ok(&["handoff", "take", "t5"]);
    let a = p.cmd(&["handoff", "done", "t5", "--result", "by a"]).stdout(Stdio::piped()).spawn().unwrap();
    let b = p.cmd(&["handoff", "done", "t5", "--result", "by b"]).stdout(Stdio::piped()).spawn().unwrap();
    let (a, b) = (a.wait_with_output().unwrap(), b.wait_with_output().unwrap());
    assert!(a.status.success() && b.status.success(), "{} {}", out(&a), out(&b));
    assert_eq!((out(&a) + &out(&b)).matches("already archived").count(), 1, "{} {}", out(&a), out(&b));
    assert_eq!(inbox_names(&p, "audit/archive").iter().filter(|n| n.starts_with("t5")).count(), 1);

    // the original is kept byte for byte: trailing blanks, CRLF, no final newline
    for (n, text) in [("t6", "keep  \r\nthese bytes\r\n\r\n  "), ("t7", "no newline at the end")] {
        p.write(&format!("audit/ingest/{}.md", n), text);
        p.ok(&["handoff", "done", n, "--result", "kept"]);
        let a = fs::read(p.root.join(format!("audit/archive/{}.md", n))).unwrap();
        assert!(a.starts_with(text.as_bytes()), "{:?}", String::from_utf8_lossy(&a));
        p.ok(&["handoff", "done", n, "--result", "again"]); // archived: a retry changes nothing
        assert_eq!(fs::read(p.root.join(format!("audit/archive/{}.md", n))).unwrap(), a);
    }
}

#[test]
fn bare_cc_recovers_a_handoff_whose_session_died() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    p.write("audit/ingest/h.md", "# H\nrename the module\nACCEPT: tests green\n");
    // the claim happened, the goal was never written: a crash in between
    fs::rename(p.root.join("audit/ingest/h.md"), p.root.join("audit/ingest/h.taken.md")).unwrap();
    // a plain claim with no goal open is refused: it could not be told from a dead one
    p.write("audit/ingest/k.md", "# K\n");
    assert_eq!(code(&p.run(&["handoff", "take", "k"])), 3);
    fs::remove_file(p.root.join("audit/ingest/k.md")).unwrap();
    let cc = p.hook_as("UserPromptSubmit", "s1", "cc");
    assert!(cc.contains("taken by a session that stopped") && cc.contains("h") && cc.contains("--as-goal"), "{}", cc);
    p.ok(&["handoff", "take", "h", "--as-goal"]);
    let gid = goal_id(&p);
    assert!(p.ok(&["goal"]).contains("ACCEPT: tests green"));
    // the goal was written, the checkpoint not: cc still resumes this goal
    fs::remove_file(p.root.join(".saipen/state.md")).unwrap();
    let cc = p.hook_as("UserPromptSubmit", "s2", "cc");
    assert!(cc.contains(&gid) && cc.contains("resume"), "{}", cc);
    // done goal, more authorized work waiting: cc points at it, invents nothing
    p.ok(&["handoff", "done", "h", "--result", "renamed"]);
    p.ok(&["goal", "done", "--evidence", "tests green in this run"]);
    p.write("audit/ingest/next.md", "# next\nmore\n");
    let cc = p.hook_as("UserPromptSubmit", "s3", "cc");
    assert!(cc.contains("waiting: next"), "{}", cc);
    p.ok(&["handoff", "done", "next", "--result", "nothing to do"]);
    let cc = p.hook_as("UserPromptSubmit", "s4", "cc");
    assert!(cc.contains("nothing waits") && cc.contains("Do not invent work"), "{}", cc);
}

#[test]
fn inbox_bookkeeping_never_invalidates_evidence_or_fakes_progress() {
    for git in [true, false] {
        let p = Proj::new(git);
        p.write("app.txt", "v1\n");
        if git {
            p.git(&["add", "app.txt"]);
            p.git(&["commit", "-qm", "init"]);
        }
        p.ok(&["init"]);
        p.write(".saipen/checks", &format!("{}\n", PASS));
        p.ok(&["goal", "set", "ship v1"]);
        p.ok(&["checkpoint", "--next", "release"]);
        p.ok(&["check"]);
        assert!(p.hook("Stop").contains("block"));
        // receiving, claiming, giving back and archiving handoffs
        let me = p.root.display().to_string();
        p.ok(&["handoff", "send", &me, "one"]);
        p.ok(&["handoff", "send", &me, "two", "--title", "two"]);
        let names = ingest(&p);
        let s = names[0].trim_end_matches(".md").to_string();
        p.ok(&["handoff", "take", &s]);
        assert_eq!(p.hook("Stop"), "", "inbox moves are not progress (git: {})", git);
        p.ok(&["handoff", "release", &s]);
        p.ok(&["handoff", "take", &s]);
        p.ok(&["handoff", "done", &s, "--result", "noted"]);
        assert_eq!(p.hook("Stop"), "", "inbox moves are not progress (git: {})", git);
        let msg = p.ok(&["goal", "done"]);
        assert!(msg.contains("PASS"), "inbox bookkeeping left the evidence current (git: {}): {}", git, msg);
        // a real source change still counts, inside audit/ too
        p.ok(&["goal", "set", "ship v2"]);
        p.ok(&["check"]);
        p.write("audit/report.md", "a real file next to the inbox\n");
        assert_eq!(code(&p.run(&["goal", "done"])), 3, "audit/ outside the inbox stays in the fingerprint (git: {})", git);
    }
}

#[cfg(windows)]
#[test]
fn the_inbox_is_outside_the_fingerprint_in_any_letter_case() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    p.write("Audit/Ingest/.keep", "");
    p.ok(&["goal", "set", "g"]);
    p.ok(&["check", "--", PASS]);
    p.write("Audit/Ingest/x.md", "a handoff under another letter case\n");
    p.write("AUDIT/ARCHIVE/y.md", "archived\n");
    let msg = p.ok(&["goal", "done"]);
    assert!(msg.contains("PASS"), "{}", msg);
}

#[test]
fn a_new_delivery_is_never_taken_for_an_archived_one() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    p.ok(&["goal", "set", "work through the inbox"]);
    let text = "# task\nport it\n";
    p.write("audit/ingest/task.md", text);
    p.ok(&["handoff", "take", "task"]);
    p.ok(&["handoff", "done", "task", "--result", "ported"]);
    // the same name and the same text delivered again by hand: new work
    p.write("audit/ingest/task.md", text);
    assert!(p.ok(&["handoff"]).contains("waiting  audit/ingest/task.md"));
    p.write("audit/ingest/other.md", "other\n");
    p.ok(&["handoff", "take", "other"]); // every command settles: the new one stays
    assert_eq!(p.read("audit/ingest/task.md"), text);
    assert!(p.ok(&[]).contains("task"), "the brief names it");
    // a retried done from the old session does not put its result on it
    let o = p.run(&["handoff", "done", "task", "--result", "ported (retry)"]);
    assert_ne!(code(&o), 0, "{}", out(&o));
    assert_eq!(p.read("audit/ingest/task.md"), text);
    // taken and handled, it is archived under the next name
    p.ok(&["handoff", "take", "task"]);
    p.ok(&["handoff", "done", "task", "--result", "ported again"]);
    assert!(p.read("audit/archive/task.md").ends_with("ported\n") && p.read("audit/archive/task-2.md").ends_with("ported again\n"));
    assert_eq!(ingest(&p), ["other.taken.md"]);
}

/// A user prompt as the host sends it, in session `s`.
fn say(p: &Proj, s: &str, prompt: &str) -> String {
    p.hook_as("UserPromptSubmit", s, prompt)
}

/// The operator's journal of this project: in the user's SAIPEN home.
fn journal(p: &Proj) -> PathBuf {
    let files = journals(&p.root.join("no-user-home"));
    assert_eq!(files.len(), 1, "one journal in {}", p.root.display());
    files[0].clone()
}

/// The journals in SAIPEN home `home` (their lock files aside).
fn journals(home: &Path) -> Vec<PathBuf> {
    fs::read_dir(home.join("said"))
        .map(|rd| rd.flatten().map(|e| e.path()).filter(|f| f.extension().is_some_and(|x| x == "jsonl")).collect())
        .unwrap_or_default()
}

/// A hook call with environment changes: `Some` sets a variable, `None` removes it.
fn hook_env(p: &Proj, env: &[(&str, Option<&Path>)], session: &str, prompt: &str) -> String {
    let mut c = p.cmd(&["hook", "claude"]);
    for (k, v) in env {
        match v {
            Some(v) => c.env(k, v),
            None => c.env_remove(k),
        };
    }
    let mut child = c.stdin(Stdio::piped()).stdout(Stdio::piped()).spawn().unwrap();
    let payload = format!(
        "{{\"session_id\":{:?},\"hook_event_name\":\"UserPromptSubmit\",\"cwd\":{:?},\"prompt\":{:?}}}",
        session,
        p.root.display().to_string(),
        prompt
    );
    child.stdin.take().unwrap().write_all(payload.as_bytes()).unwrap();
    let o = child.wait_with_output().unwrap();
    assert!(o.status.success());
    out(&o)
}

#[test]
fn an_ordinary_instruction_survives_a_session_that_died_at_once() {
    let p = Proj::new(true);
    p.ok(&["init"]);
    // an ordinary task, no `cc`; the session dies before the model writes anything
    let task = "Add a --json flag to the report command.\nKeep the text output byte for byte.\nACCEPT: tests green";
    assert_eq!(say(&p, "s1", task), "", "an ordinary prompt gets no injected text");
    assert!(p.ok(&["goal"]).contains("no goal set"), "no goal is invented from it");
    let cc = say(&p, "s2", "cc");
    assert!(cc.contains("no open goal") && cc.contains("Keep the text output byte for byte.") && cc.contains("goal set -"), "{}", cc);
    // the model records it as the goal; an added constraint arrives, the session dies again
    p.ok(&["goal", "set", task]);
    let gid = goal_id(&p);
    say(&p, "s2", "Also: never print ANSI colours when the output is not a terminal.");
    say(&p, "s2", "how long will this take?");
    let cc = say(&p, "s3", "cc");
    assert!(cc.contains(&gid) && cc.contains("resume"), "{}", cc);
    assert!(cc.contains("never print ANSI colours") && cc.contains("binds this goal"), "the added constraint is not lost: {}", cc);
    assert_eq!(goal_id(&p), gid, "a question or a constraint never replaces the goal");
    // closed: what that goal's stretch held leaves the journal; later cc
    // shows only what came after, and invents nothing
    p.ok(&["goal", "done", "--evidence", "tests green"]);
    let j = fs::read_to_string(journal(&p)).unwrap();
    assert_eq!(j.lines().count(), 1, "only the project line is left: {}", j);
    let cc = say(&p, "s4", "cc");
    assert!(cc.contains("Do not invent work") && !cc.contains("ANSI"), "{}", cc);
    say(&p, "s4", "thanks, now port the exporter to Rust too");
    let cc = say(&p, "s5", "cc");
    assert!(cc.contains("port the exporter to Rust") && !cc.contains("ANSI") && !cc.contains("--json flag"), "{}", cc);
    // outside the project (no commit or archive of it carries the journal);
    // known key formats are masked before they are written
    say(&p, "s5", "the token is ghp_abcdefghij0123456789xyzXYZ, use it");
    let j = fs::read_to_string(journal(&p)).unwrap();
    assert!(!j.contains("ghp_abc") && j.contains("[key removed], use it"), "{}", j);
    assert!(j.starts_with("{\"project\":"), "{}", j);
    assert!(!p.root.join(".saipen/said.jsonl").exists());
    // a message that cannot be saved is reported, never silently lost
    let path = journal(&p);
    fs::remove_file(&path).unwrap();
    fs::create_dir(&path).unwrap();
    let o = say(&p, "s6", "keep the old CLI flags working");
    assert!(o.contains("systemMessage") && o.contains("not saved") && o.contains("saipen goal set -"), "{}", o);
}

#[test]
fn what_the_operator_said_stays_bounded_and_says_what_it_dropped() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    let big = "x".repeat(40 * 1024);
    for i in 0..10 {
        say(&p, "s", &format!("message {}: {}", i, big));
    }
    // nothing a later `cc` may need is dropped below the hard cap
    let j = fs::read_to_string(journal(&p)).unwrap();
    assert!((0..10).all(|i| j.contains(&format!("message {}:", i))));
    let cc = say(&p, "s", "cc");
    assert!(cc.contains("message 9:") && !cc.contains("message 0:") && cc.contains("not shown here; they are kept"), "{}", cc.len());
    assert!(cc.len() < 48 * 1024, "{}", cc.len());
    // past the cap the oldest go, and cc says so
    for i in 10..60 {
        say(&p, "s", &format!("message {}: {}", i, big));
    }
    let size = fs::metadata(journal(&p)).unwrap().len();
    assert!(size <= 2 * 1024 * 1024, "{}", size);
    let cc = say(&p, "s", "cc");
    assert!(cc.contains("message 59:") && cc.contains("were dropped when the journal passed 2 MB"), "{}", &cc[..300.min(cc.len())]);
}

/// XXVII: the journal has its own short lock, so a busy store never makes a
/// message wait or go unsaved, and writers that trim at the cap while others
/// append lose nothing silently: every message is kept or counted.
#[test]
fn concurrent_messages_are_kept_or_counted_while_the_store_is_busy() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    // another saipen process holds the store lock all along
    let held = fs::OpenOptions::new().create(true).truncate(false).read(true).write(true).open(p.root.join(".saipen/.lock")).unwrap();
    held.lock().unwrap();
    let big = "y".repeat(60 * 1024);
    let started = std::time::Instant::now();
    let kids: Vec<_> = (0..48)
        .map(|i| {
            let mut c = p.cmd(&["hook", "claude"]).stdin(Stdio::piped()).stdout(Stdio::piped()).spawn().unwrap();
            let payload = format!(
                "{{\"session_id\":\"s{}\",\"hook_event_name\":\"UserPromptSubmit\",\"cwd\":{:?},\"prompt\":\"m{:02} {}\"}}",
                i,
                p.root.display().to_string(),
                i,
                big
            );
            c.stdin.take().unwrap().write_all(payload.as_bytes()).unwrap();
            c
        })
        .collect();
    for k in kids {
        let o = k.wait_with_output().unwrap();
        assert!(o.status.success());
        assert_eq!(out(&o).trim(), "", "a message was reported as not saved");
    }
    let took = started.elapsed();
    drop(held);
    assert!(took < std::time::Duration::from_secs(15), "the messages waited for the store lock: {:?}", took);
    let j = fs::read_to_string(journal(&p)).unwrap();
    let mut kept = std::collections::HashSet::new();
    let mut cuts = vec![];
    for l in j.lines() {
        if let Some(rest) = l.split("\"text\":\"").nth(1) {
            assert!(kept.insert(rest[..3].to_string()), "{} twice", &rest[..3]);
        }
        if let Some(n) = l.split("\"dropped\":\"").nth(1) {
            cuts.push(n.trim_end_matches(|c: char| !c.is_ascii_digit()).parse::<usize>().unwrap());
        }
    }
    assert_eq!(cuts.len(), 1, "one cut line, counting all: {:?}", cuts);
    assert_eq!(kept.len() + cuts[0], 48, "kept {} + counted {}", kept.len(), cuts[0]);
    assert!(fs::metadata(journal(&p)).unwrap().len() <= 2 * 1024 * 1024);
}

/// XXVII: what finds an ordinary message again. The same OS account and
/// SAIPEN home find it from any host session, host account or model; another
/// home (another OS account, or a changed SAIPEN0_HOME) or a moved project
/// starts afresh, and the old journal stays untouched where it was.
#[test]
fn the_journal_follows_the_account_home_and_path_not_the_session() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    let base = p.root.parent().unwrap().to_path_buf();
    let n = N.fetch_add(1, Ordering::SeqCst);
    let (home, other) = (base.join(format!("home-{}-{}", std::process::id(), n)), base.join(format!("other-{}-{}", std::process::id(), n)));
    let task = "Port the parser to Rust; keep the CLI flags.";
    hook_env(&p, &[("SAIPEN0_HOME", Some(&home))], "first", task);
    // another host session and host account (its own config dir), same OS account and home
    let config = base.join(format!("claude-config-{}", n));
    let cc = hook_env(&p, &[("SAIPEN0_HOME", Some(&home)), ("CLAUDE_CONFIG_DIR", Some(&config))], "second", "cc");
    assert!(cc.contains(task), "{}", cc);
    // another home: another OS account, or SAIPEN0_HOME changed
    let cc = hook_env(&p, &[("SAIPEN0_HOME", Some(&other))], "third", "cc");
    assert!(!cc.contains(task) && cc.contains("Do not invent work"), "{}", cc);
    // the project moved
    let moved = Proj::new(false);
    fs::remove_dir_all(&moved.root).unwrap();
    fs::rename(&p.root, &moved.root).unwrap();
    let cc = hook_env(&moved, &[("SAIPEN0_HOME", Some(&home))], "fourth", "cc");
    assert!(!cc.contains(task) && cc.contains("Do not invent work"), "{}", cc);
    let old = journals(&home);
    assert_eq!(old.len(), 1);
    let kept = fs::read_to_string(&old[0]).unwrap();
    assert!(kept.contains(task) && kept.lines().next().unwrap().contains(&format!("{:?}", p.root.display().to_string())[1..20]), "{}", kept);
    for d in [&home, &other] {
        let _ = fs::remove_dir_all(d);
    }
}

/// XXVII: with no user home the journal falls back to the store, and a store
/// made before the journal existed is taught to ignore it first.
#[test]
fn the_store_fallback_journal_never_reaches_a_commit() {
    let p = Proj::new(true);
    p.ok(&["init"]);
    // .gitignore as 0.0.1 wrote it before the journal existed
    p.write(".saipen/.gitignore", "# machine-local SAIPEN files\n.lock\n.stop-guard\nchecks.log\nlast-check.log\nimport/\n.*.tmp");
    let no_home: &[(&str, Option<&Path>)] = &[("SAIPEN0_HOME", None), ("USERPROFILE", None), ("HOME", None)];
    assert_eq!(hook_env(&p, no_home, "s", "Keep the API stable.").trim(), "");
    assert!(p.read(".saipen/said.jsonl").contains("Keep the API stable."));
    let ignore = p.read(".saipen/.gitignore");
    assert!(ignore.starts_with("# machine-local SAIPEN files\n.lock\n") && ignore.ends_with(".*.tmp\nsaid.jsonl\nsaid.jsonl.lock\n"), "{}", ignore);
    let st = Command::new("git").arg("-C").arg(&p.root).args(["status", "--porcelain", "--untracked-files=all"]).output().unwrap();
    let st = String::from_utf8_lossy(&st.stdout);
    assert!(!st.contains("said"), "{}", st);
    // a second message changes nothing more
    hook_env(&p, no_home, "s", "And document it.");
    assert_eq!(p.read(".saipen/.gitignore"), ignore);
}

/// `saipen ...` as host session `session` would run it from its shell.
fn as_session(p: &Proj, session: &str, args: &[&str]) -> (i32, String) {
    let o = p.cmd(args).env("CLAUDE_CODE_SESSION_ID", session).output().unwrap();
    (code(&o), out(&o))
}

/// XXVII addendum: registered tasks keep their order, dependencies and ids,
/// also when many writers work at once.
#[test]
fn registered_tasks_keep_their_order_dependencies_and_ids() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    assert!(p.ok(&["task"]).contains("no unfinished tasks"));
    assert_eq!(p.ok(&["task", "add", "Lexer", "--do", "Tokenize the grammar.", "--priority", "2"]).trim(), "added T1");
    p.ok(&["task", "add", "Parser", "--after", "T1", "--priority", "1", "--accept", "fixtures 1-30 green"]);
    p.ok(&["task", "add", "Docs", "--priority", "3"]);
    p.ok(&["task", "add", "Publish", "--after", "t2, 3"]);
    let list = p.ok(&["task"]);
    let order: Vec<&str> = list.lines().map(|l| &l[..2]).collect();
    assert_eq!(order, ["T1", "T3", "T2", "T4"], "{}", list);
    assert!(list.contains("T4 [todo, after T2 (todo), T3 (todo)] Publish"), "{}", list);
    // a real dependency is respected; a cycle or an unknown task is refused
    let o = p.run(&["task", "start", "T2"]);
    assert_eq!(code(&o), 3, "{}", out(&o));
    assert!(out(&o).contains("waits for T1"));
    assert_eq!(code(&p.run(&["task", "set", "T1", "--after", "T4"])), 3);
    assert_eq!(code(&p.run(&["task", "add", "Ghost", "--after", "T99"])), 3);
    // a blocked task goes last; independent work stays first
    p.ok(&["task", "start", "T1"]);
    p.ok(&["task", "block", "T3", "needs the operator's style guide"]);
    let list = p.ok(&["task"]);
    assert!(list.starts_with("T1 [active, p2] Lexer") && list.trim_end().ends_with("blocked: needs the operator's style guide"), "{}", list);
    p.ok(&["task", "done", "T1", "--evidence", "lexer fixtures pass"]);
    assert!(p.ok(&["task"]).starts_with("T2 [todo, p1] Parser"));
    // sixteen agents register at once: sixteen distinct ids
    let kids: Vec<_> = (0..16).map(|i| p.cmd(&["task", "add", &format!("parallel {}", i)]).stdout(Stdio::piped()).spawn().unwrap()).collect();
    let mut ids: Vec<String> = kids.into_iter().map(|k| out(&k.wait_with_output().unwrap()).trim().replace("added ", "")).collect();
    ids.sort_by_key(|s| s[1..].parse::<u32>().unwrap());
    assert_eq!(ids, (5..=20).map(|n| format!("T{}", n)).collect::<Vec<_>>());
    // and note progress at once on different tasks: none is lost
    let kids: Vec<_> = (5..=20).map(|n| p.cmd(&["task", "note", &format!("T{}", n), &format!("step {}", n)]).stdout(Stdio::piped()).spawn().unwrap()).collect();
    for k in kids {
        assert!(k.wait_with_output().unwrap().status.success());
    }
    for n in 5..=20 {
        assert!(p.read(&format!(".saipen/tasks/T{}.md", n)).contains(&format!("progress: step {}", n)));
    }
    // a stray non-canonical name is not a second T1; a missing task is refused
    p.write(".saipen/tasks/T01.md", "---\ntitle: impostor\nstatus: todo\n---\n");
    assert_eq!(p.ok(&["task", "list", "--all"]).matches("T1 [").count(), 1);
    assert_eq!(code(&p.run(&["task", "start", "T99"])), 3);
    // a deleted task's id never comes back
    fs::remove_file(p.root.join(".saipen/tasks/T20.md")).unwrap();
    assert_eq!(p.ok(&["task", "add", "after the deletion"]).trim(), "added T21");
    // the same list for a program, through saipen.v1
    let j = p.ok(&["json"]);
    assert!(j.contains("\"task_order\":[\"T2\",") && j.contains("\"id\":\"T4\",\"title\":\"Publish\",\"status\":\"todo\",\"priority\":null,\"after\":[\"T2\",\"T3\"],\"waiting_on\":[\"T2\",\"T3\"]"), "{}", j);
}

/// XXVII addendum: a session that only saw a task earlier cannot close or
/// overwrite it once another session has taken it on; a done task is not
/// closed twice.
#[test]
fn a_stale_session_cannot_close_or_overwrite_a_task() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    p.ok(&["task", "add", "Migrate the schema"]);
    assert_eq!(as_session(&p, "aaaa1111-old", &["task", "start", "T1"]).0, 0);
    let (c, o) = as_session(&p, "bbbb2222-new", &["task", "done", "T1", "--evidence", "looks done"]);
    assert!(c == 3 && o.contains("session aaaa1111") && o.contains("stale"), "{}", o);
    // two live agents: the second start is refused, it picks other work
    let (c, o) = as_session(&p, "bbbb2222-new", &["task", "start", "T1"]);
    assert!(c == 3 && o.contains("active in session aaaa1111") && o.contains("--take-over"), "{}", o);
    assert!(p.ok(&["task"]).contains("T1 [active, session aaaa1111, updated"));
    // the old session stopped: the new one takes the task over
    let (c, o) = as_session(&p, "bbbb2222-new", &["task", "start", "T1", "--take-over"]);
    assert!(c == 0 && o.contains("taken over from session aaaa1111"), "{}", o);
    // the old session wakes up with its old view: refused, nothing written
    let before = p.read(".saipen/tasks/T1.md");
    assert_eq!(as_session(&p, "aaaa1111-old", &["task", "note", "T1", "all done"]).0, 3);
    assert_eq!(as_session(&p, "aaaa1111-old", &["task", "done", "T1", "--evidence", "x"]).0, 3);
    assert_eq!(p.read(".saipen/tasks/T1.md"), before);
    assert_eq!(code(&p.run(&["task", "done", "T1"])), 2, "done needs evidence");
    // a writer that names no session, or reopens the task, is not its session either
    assert_eq!(code(&p.run(&["task", "note", "T1", "from nowhere"])), 3);
    assert_eq!(as_session(&p, "aaaa1111-old", &["task", "set", "T1", "--reopen"]).0, 3);
    assert_eq!(p.read(".saipen/tasks/T1.md"), before);
    assert_eq!(as_session(&p, "bbbb2222-new", &["task", "done", "T1", "--evidence", "migration ran on a copy"]).0, 0);
    let (c, o) = as_session(&p, "cccc3333", &["task", "done", "T1", "--evidence", "again"]);
    assert!(c == 3 && o.contains("already done") && o.contains("migration ran on a copy"), "{}", o);
    p.ok(&["task", "set", "T1", "--reopen"]);
    assert!(p.ok(&["task"]).starts_with("T1 [todo] Migrate the schema"));
}

/// XXVII addendum: bare `cc` brings the unfinished tasks back, with or
/// without a goal, and invents nothing once they are done.
#[test]
fn bare_cc_brings_back_unfinished_tasks_and_invents_none() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    p.ok(&["task", "add", "Lexer"]);
    p.ok(&["task", "add", "Parser", "--after", "T1"]);
    p.ok(&["task", "start", "T1"]);
    p.ok(&["task", "note", "T1", "numbers and strings done; comments next"]);
    let cc = say(&p, "fresh", "cc");
    assert!(cc.contains("no open goal") && cc.contains("Registered tasks not done"), "{}", cc);
    assert!(cc.contains("- T1 [active] Lexer | progress: numbers and strings done; comments next\\n- T2 [todo, after T1 (active)] Parser"), "{}", cc);
    assert!(!cc.contains("Do not invent work"));
    assert!(p.ok(&[]).contains("## Tasks (2 not done of 2"));
    // with a goal open the list comes with it
    p.ok(&["goal", "set", "Ship the parser"]);
    let cc = say(&p, "fresh2", "cc");
    assert!(cc.contains("resume the goal"), "{}", cc);
    assert!(cc.contains("Registered tasks not done, in working order (they are part of the work this session carries; a blocked one never holds up the others):\\n- T1 [active] Lexer"), "{}", cc);
    p.ok(&["goal", "done", "--override", "test"]);
    // everything done: nothing to invent
    p.ok(&["task", "done", "T1", "--evidence", "lexer fixtures"]);
    p.ok(&["task", "start", "T2"]);
    p.ok(&["task", "done", "T2", "--evidence", "parser fixtures"]);
    let cc = say(&p, "fresh3", "cc");
    assert!(cc.contains("no unfinished registered task") && cc.contains("Do not invent work"), "{}", cc);
    assert!(!p.ok(&[]).contains("## Tasks"));
}

/// XXVIII P1: a dependency that was asked for survives: a malformed id is
/// refused instead of dropped, `done` cannot jump over an unfinished
/// prerequisite or a blocker, and changes to dependencies of active or done
/// tasks stay consistent. Tasks with no real dependency stay independent.
#[test]
fn a_required_dependency_cannot_be_dropped_or_bypassed() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    for t in ["P1 parse_csv", "P2 total_value", "P3 low_stock"] {
        p.ok(&["task", "add", t]);
    }
    // the parts' own names are not task ids: refused, nothing registered
    let o = p.run(&["task", "add", "P4 command line", "--after", "P2, P3"]);
    assert!(code(&o) == 3 && out(&o).contains("'P2' is not a task id"), "{}", out(&o));
    let o = p.run(&["task", "add", "P4 command line", "--after", "T2, P3"]);
    assert!(code(&o) == 3 && out(&o).contains("'P3' is not a task id"), "{}", out(&o));
    assert!(!p.root.join(".saipen/tasks/T4.md").exists());
    // what the model wrote in scenario T (run T1): the flag twice. Both count.
    assert_eq!(p.ok(&["task", "add", "P4 command line", "--do", "prints JSON", "--after", "T2", "--after", "T3"]).trim(), "added T4");
    assert!(p.read(".saipen/tasks/T4.md").contains("after: T2, T3\n"));
    p.ok(&["task", "set", "T4", "--after", "T2 t3, 2"]);
    assert!(p.read(".saipen/tasks/T4.md").contains("after: T2, T3\n"));
    // an option that holds one value, given twice: refused, never one picked silently
    let o = p.run(&["task", "set", "T4", "--priority", "1", "--priority", "2"]);
    assert!(code(&o) == 2 && String::from_utf8_lossy(&o.stderr).contains("--priority given twice"), "{:?}", o);
    // done directly, without the prerequisites: refused, nothing written
    let before = p.read(".saipen/tasks/T4.md");
    let o = p.run(&["task", "done", "T4", "--evidence", "cli works"]);
    assert!(code(&o) == 3 && out(&o).contains("never started"), "{}", out(&o));
    let o = p.run(&["task", "start", "T4"]);
    assert!(code(&o) == 3 && out(&o).contains("waits for T2 (todo), T3 (todo)"), "{}", out(&o));
    assert_eq!(p.read(".saipen/tasks/T4.md"), before);
    // independent parts go on in any order meanwhile
    for t in ["T3", "T1", "T2"] {
        p.ok(&["task", "start", t]);
        p.ok(&["task", "done", t, "--evidence", "unit tests"]);
    }
    p.ok(&["task", "start", "T4"]);
    // a prerequisite reopened under an active task: named, and the task cannot close
    let o = p.ok(&["task", "set", "T2", "--reopen"]);
    assert!(o.contains("T4 (active) wait for T2 and went ahead"), "{}", o);
    let o = p.run(&["task", "done", "T4", "--evidence", "cli works"]);
    assert!(code(&o) == 3 && out(&o).contains("T4 waits for T2 (todo)"), "{}", out(&o));
    assert!(p.ok(&["task"]).contains("T4 [active, after T2 (todo)]"));
    p.ok(&["task", "start", "T2"]);
    p.ok(&["task", "done", "T2", "--evidence", "fixed rounding"]);
    p.ok(&["task", "done", "T4", "--evidence", "cli works"]);
    // a done task cannot be made to wait; reopened in the same call it can
    p.ok(&["task", "add", "P6 restock"]);
    let o = p.run(&["task", "set", "T4", "--after", "T5"]);
    assert!(code(&o) == 3 && out(&o).contains("a done task cannot wait for T5 (todo)"), "{}", out(&o));
    let o = p.ok(&["task", "set", "T4", "--reopen", "--after", "T2,T3,T5"]);
    assert!(o.contains("T4 updated"), "{}", o);
    assert!(p.ok(&["task", "show", "T4"]).starts_with("T4 [todo, after T5 (todo)]"));
    // an active task given a new prerequisite is told it now waits
    p.ok(&["task", "set", "T4", "--after", "T2"]);
    p.ok(&["task", "start", "T4"]);
    let o = p.ok(&["task", "set", "T4", "--after", "T2, T5"]);
    assert!(o.contains("T4 now waits for T5 (todo)"), "{}", o);
    assert_eq!(code(&p.run(&["task", "set", "T4", "--after", "T2 P9"])), 3, "a malformed id is never dropped on a change either");
    assert!(p.read(".saipen/tasks/T4.md").contains("after: T2, T5\n"));
    // a blocker is a prerequisite too: done cannot jump over it
    p.ok(&["task", "add", "P5 publish to PyPI", "--after", "T4"]);
    let o = p.run(&["task", "block", "T6", " - "]);
    assert_eq!(code(&o), 2, "a reason with no words is no reason");
    p.ok(&["task", "block", "T6", "no PyPI API token on this machine; the operator must provide one"]);
    let o = p.run(&["task", "done", "T6", "--evidence", "published"]);
    assert!(code(&o) == 3 && out(&o).contains("T6 is blocked: no PyPI API token"), "{}", out(&o));
    // a dependency written by hand that names no task keeps the task waiting
    p.write(".saipen/tasks/T8.md", "---\ntitle: hand written\nstatus: todo\nafter: P2\n---\n");
    let o = p.run(&["task", "start", "T8"]);
    assert!(code(&o) == 3 && out(&o).contains("waits for P2 (not a task id)"), "{}", out(&o));
    assert!(p.ok(&["task"]).contains("T8 [todo, after P2 (not a task id)] hand written"));
    assert!(p.ok(&["json"]).contains("\"id\":\"T8\",\"title\":\"hand written\",\"status\":\"todo\",\"priority\":null,\"after\":[\"P2\"],\"waiting_on\":[\"P2\"]"));
}

/// XXVIII P2: the model's context lists at most 20 unfinished tasks and says
/// how to see the rest; `saipen task list` shows every one of them; no cap on
/// how many tasks are registered.
#[test]
fn every_unfinished_task_can_be_listed() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    for i in 1..=25 {
        p.write(&format!(".saipen/tasks/T{}.md", i), &format!("---\ntitle: part {}\nstatus: todo\n---\n", i));
    }
    let brief = p.ok(&[]);
    assert!(brief.contains("## Tasks (25 not done of 25"), "{}", brief);
    assert!(brief.contains("... 5 more not shown here: `saipen task list` lists every unfinished task"), "{}", brief);
    let list = p.ok(&["task", "list"]);
    assert_eq!(list.lines().count(), 25, "{}", list);
    assert!(list.contains("T25 [todo] part 25") && !list.contains("more"), "{}", list);
    assert_eq!(p.ok(&["task"]), list);
    assert_eq!(p.ok(&["json"]).matches("\"title\":\"part ").count(), 25);
    assert_eq!(p.ok(&["task", "add", "part 26"]).trim(), "added T26");
}

/// XXVIII P2: ownership rests on the host's session id. An active task is
/// written only by its session (any change, `set` included); an id that
/// could not be stored is no session at all; after a block, a reopen or a
/// take-over the old writer is refused or has to start the task again.
#[test]
fn only_the_owning_session_writes_an_active_task() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    p.ok(&["task", "add", "Migrate"]);
    p.ok(&["task", "add", "Index"]);
    assert_eq!(as_session(&p, "aaaa1111", &["task", "start", "T1"]).0, 0);
    for change in [&["task", "set", "T1", "--title", "renamed"][..], &["task", "set", "T1", "--priority", "1"], &["task", "set", "T1", "--accept", "x"], &["task", "set", "T1", "--after", "T2"]] {
        let (c, o) = as_session(&p, "bbbb2222", change);
        assert!(c == 3 && o.contains("--take-over"), "{:?}: {}", change, o);
        assert_eq!(code(&p.run(change)), 3, "{:?} from no session", change);
    }
    assert!(!p.read(".saipen/tasks/T1.md").contains("renamed"));
    assert_eq!(as_session(&p, "aaaa1111", &["task", "set", "T1", "--priority", "1"]).0, 0, "its own session may");
    // an id that cannot be stored is no session: it does not own what it starts
    let o = p.cmd(&["task", "start", "T2"]).env("CLAUDE_CODE_SESSION_ID", "bad id\nsession: forged").output().unwrap();
    assert_eq!(code(&o), 0, "{}", out(&o));
    let t2 = p.read(".saipen/tasks/T2.md");
    assert!(!t2.contains("session:") && !t2.contains("forged"), "{}", t2);
    // taken over, then blocked by the new owner: the old writer cannot close it
    assert_eq!(as_session(&p, "cccc3333", &["task", "start", "T1", "--take-over"]).0, 0);
    assert_eq!(as_session(&p, "cccc3333", &["task", "block", "T1", "needs the DBA's sign-off"]).0, 0);
    let (c, o) = as_session(&p, "aaaa1111", &["task", "done", "T1", "--evidence", "migrated"]);
    assert!(c == 3 && o.contains("is blocked"), "{}", o);
    // reopened by the operator: the old writer's late `done` is refused
    p.ok(&["task", "set", "T1", "--reopen"]);
    let (c, o) = as_session(&p, "aaaa1111", &["task", "done", "T1", "--evidence", "migrated"]);
    assert!(c == 3 && o.contains("never started"), "{}", o);
    let (c, o) = as_session(&p, "aaaa1111", &["task", "start", "T1"]);
    assert!(c == 0 && o.contains("T1 active"), "{}", o);
}

/// Bare `cc` is the operator's word to work: the session carries the
/// project's actionable tasks (and waiting handoffs) to the end, also with
/// no goal or a blocked one, and stops when nothing it can do is left, when
/// it stops moving, or when the operator pauses.
#[test]
fn cc_carries_actionable_tasks_to_the_end() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    p.ok(&["task", "add", "Lexer"]);
    p.ok(&["task", "add", "Parser", "--after", "T1"]);
    p.ok(&["task", "add", "Publish"]);
    p.ok(&["task", "block", "T3", "no registry token here; the operator has it"]);
    // a session nobody put on the work is left alone
    p.hook_as("SessionStart", "B", "");
    assert_eq!(p.hook_as("Stop", "B", ""), "");
    // `cc` with no goal: the session is carried while tasks are actionable
    let cc = say(&p, "A", "cc");
    assert!(cc.contains("This session now carries them"), "{}", cc);
    let stop = p.hook_as("Stop", "A", "");
    assert!(stop.contains("\"decision\":\"block\"") && stop.contains("- T1 [todo] Lexer"), "{}", stop);
    assert!(!stop.contains("T2 [") && !stop.contains("T3 ["), "waiting and blocked tasks are not offered: {}", stop);
    assert_eq!(p.hook_as("Stop", "A", ""), "", "nothing moved since the nudge");
    assert_eq!(p.hook_as("Stop", "B", ""), "", "still not B's");
    // task moves are progress, not only file changes
    assert_eq!(as_session(&p, "A", &["task", "start", "T1"]).0, 0);
    assert!(p.hook_as("Stop", "A", "").contains("- T1 [active, session A, updated"));
    assert_eq!(as_session(&p, "A", &["task", "done", "T1", "--evidence", "lexer fixtures"]).0, 0);
    assert!(p.hook_as("Stop", "A", "").contains("- T2 [todo] Parser"));
    // a task another live session works on is not handed to this one
    assert_eq!(as_session(&p, "C", &["task", "start", "T2"]).0, 0);
    assert_eq!(p.hook_as("Stop", "A", ""), "", "only T2 (C's) and the blocked T3 are left");
    assert_eq!(as_session(&p, "C", &["task", "done", "T2", "--evidence", "parser fixtures"]).0, 0);
    assert_eq!(p.hook_as("Stop", "A", ""), "", "only the blocked one is left: nothing to invent");
    // a goal that is blocked does not hold up the independent tasks
    p.ok(&["task", "add", "Docs"]);
    say(&p, "A", "cc ship the release");
    p.ok(&["goal", "block", "the release needs the registry token"]);
    let stop = p.hook_as("Stop", "A", "");
    assert!(stop.contains("put this session on this project's work") && stop.contains("- T4 [todo] Docs"), "{}", stop);
    // the operator's pause stops it; the next `cc` puts it back on the work
    p.write("docs.md", "draft\n");
    p.ok(&["goal", "pause"]);
    assert_eq!(p.hook_as("Stop", "A", ""), "");
    say(&p, "A", "cc");
    p.ok(&["goal", "done", "--override", "test"]);
    p.write("docs.md", "draft 2\n");
    assert!(p.hook_as("Stop", "A", "").contains("- T4 [todo] Docs"));
    let o = p.ok(&["goal", "pause"]);
    assert!(o.contains("no session carries"), "{}", o);
    p.write("docs.md", "draft 3\n");
    assert_eq!(p.hook_as("Stop", "A", ""), "", "paused with no goal open");
    // handoffs waiting in the inbox are work too, once `cc` was given
    say(&p, "A", "cc");
    assert_eq!(as_session(&p, "A", &["task", "start", "T4"]).0, 0);
    assert_eq!(as_session(&p, "A", &["task", "done", "T4", "--evidence", "docs reviewed"]).0, 0);
    let me = p.root.display().to_string();
    p.ok(&["handoff", "send", &me, "add a changelog"]);
    let stop = p.hook_as("Stop", "A", "");
    assert!(stop.contains("Incoming: 1 handoff(s) waiting"), "{}", stop);
    // a host that names no session is carried the same way
    p.ok(&["task", "add", "Changelog"]);
    say(&p, "", "cc");
    assert!(p.hook_as("Stop", "", "").contains("- T5 [todo] Changelog"));
}

#[test]
fn the_user_saipen_home_is_never_a_project_store() {
    // On a real machine the temp folder, and most projects, sit below the
    // account's home, whose `.saipen0/` holds the user's journal, style and
    // installed binaries. It must never bind those projects.
    let p = Proj::new(false);
    let home = p.root.join("home");
    let proj = home.join("work").join("plain project");
    fs::create_dir_all(home.join(".saipen0").join("said")).unwrap();
    fs::write(home.join(".saipen0").join("said").join("x.jsonl"), "{}\n").unwrap();
    // the 8.x home beside it, even marked, is never a project store
    fs::create_dir_all(home.join(".saipen")).unwrap();
    fs::write(home.join(".saipen").join("format"), "saipen-rebirth 1\n").unwrap();
    fs::write(home.join(".saipen").join("STATE.md"), "the 8.x home\n").unwrap();
    fs::create_dir_all(&proj).unwrap();
    let run = |dir: &Path, args: &[&str], via: &str| {
        let mut c = Command::new(env!("CARGO_BIN_EXE_saipen"));
        c.args(args).current_dir(dir);
        c.env("GIT_CEILING_DIRECTORIES", &p.root);
        c.env_remove("SAIPEN_HOME").env_remove("CLAUDE_CODE_SESSION_ID");
        // The machine's own account home stays known through the other
        // variable: on a real machine the temp folder lies below it.
        let real = std::env::var_os("USERPROFILE").or_else(|| std::env::var_os("HOME")).unwrap_or_default();
        match via {
            "USERPROFILE" => {
                c.env_remove("SAIPEN0_HOME").env("USERPROFILE", &home).env("HOME", &real);
            }
            "HOME" => {
                c.env_remove("SAIPEN0_HOME").env("HOME", &home).env("USERPROFILE", &real);
            }
            _ => {
                c.env("SAIPEN0_HOME", home.join(".saipen0"));
            }
        }
        c.stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped());
        let mut child = c.spawn().unwrap();
        let payload = format!("{{\"session_id\":\"s\",\"hook_event_name\":\"SessionStart\",\"cwd\":{:?}}}", dir.display().to_string());
        child.stdin.take().unwrap().write_all(payload.as_bytes()).unwrap();
        child.wait_with_output().unwrap()
    };
    for via in ["USERPROFILE", "HOME", "configured"] {
        if via == "configured" {
            let mut old: Vec<String> = fs::read_dir(home.join(".saipen")).unwrap().flatten().map(|e| e.file_name().to_string_lossy().to_string()).collect();
            old.sort();
            assert_eq!(old, vec!["STATE.md".to_string(), "format".to_string()], "nothing was written to the 8.x home");
            // SAIPEN0_HOME names the home itself, not a home folder
            fs::remove_dir_all(home.join(".saipen")).unwrap();
        }
        let o = run(&proj, &["json"], via);
        assert!(out(&o).contains("\"present\":false"), "{via}: {}", out(&o));
        assert_eq!(code(&run(&proj, &["brief"], via)), 1, "{via}");
        let o = run(&proj, &["hook", "claude"], via);
        assert!(o.status.success() && out(&o).is_empty(), "{via}: hooks stay silent outside a project: {}", out(&o));
        let o = run(&home, &["init"], via);
        assert_eq!(code(&o), 3, "{via}: {}", out(&o));
        assert!(out(&o).contains("the user's SAIPEN home"), "{via}: {}", out(&o));
    }
    let left: Vec<String> = fs::read_dir(home.join(".saipen0")).unwrap().flatten().map(|e| e.file_name().to_string_lossy().to_string()).collect();
    assert_eq!(left, vec!["said".to_string()], "nothing was written to the user home");
    // a real project below the home directory still works
    assert_eq!(code(&run(&proj, &["init"], "USERPROFILE")), 0);
    let o = run(&proj, &["json"], "HOME");
    assert!(out(&o).contains("\"present\":true"), "{}", out(&o));
}

#[test]
fn the_stop_guard_is_never_broken_and_never_spins() {
    let p = Proj::new(true);
    p.ok(&["init"]);
    p.ok(&["goal", "set", "ship the parser"]);
    // first contact from a session whose id holds the guard's own separators
    let o = p.hook_as("Stop", "a\tb,c", "");
    assert!(o.contains("\"decision\":\"block\""), "{o}");
    let g = p.read(".saipen/.stop-guard");
    assert_eq!(g.trim_end_matches('\n').split('\t').count(), 8, "{g:?}");
    assert!(!g.contains("a\tb") && !g.contains("b,c"), "{g:?}");
    // a guard that cannot be written ends the run instead of judging every
    // turn against the same old state forever
    fs::remove_file(p.root.join(".saipen/.stop-guard")).unwrap();
    fs::create_dir(p.root.join(".saipen/.stop-guard")).unwrap();
    for i in 0..3 {
        p.write("x.txt", &format!("work {i}"));
        assert_eq!(p.hook_as("Stop", "s", ""), "", "round {i}");
    }
}

/// The behavior profile: independent keys in style.md, the user's file first
/// and the project's over it key by key; nothing at all without a file.
#[test]
fn behavior_profile_keys_are_independent_and_merge_per_key() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    let b = p.ok(&["brief"]);
    assert!(!b.contains("## Behavior"), "no style file, no profile: {}", b);
    assert!(p.ok(&["json"]).contains("\"style\":null"));

    // The operator's user file, written by a Windows editor (CRLF).
    p.write(
        "no-user-home/style.md",
        "---\r\nimplementation: minimal\r\ncommunication: full\r\npersonality: ded\r\nprinciples: rust-first, evidence-first, yagni-kiss\r\n---\r\n",
    );
    let b = p.ok(&["brief"]);
    for want in ["## Behavior", "Implementation (minimal)", "Communication (full)", "Personality (ded)", "Rust first", "Evidence first", "YAGNI"] {
        assert!(b.contains(want), "missing {want:?}: {b}");
    }
    assert!(!b.contains("Quality over time"), "principles are independent: {}", b);
    // The profile reaches every new context: startup, /clear, compaction.
    assert!(p.hook("SessionStart").contains("Communication (full)"));

    // The project overrides single keys; the rest stays the user's.
    p.write(".saipen/style.md", "---\ncommunication: light\npersonality: none\n---\n");
    let b = p.ok(&["brief"]);
    assert!(b.contains("Communication (light)") && !b.contains("Communication (full)"), "{}", b);
    assert!(!b.contains("Personality (ded)") && b.contains("Implementation (minimal)"), "{}", b);
    let j = p.ok(&["json"]);
    for want in ["\"communication\":\"light\"", "\"implementation\":\"minimal\"", "\"personality\":\"none\"", "\"principles\":[\"rust-first\",\"evidence-first\",\"yagni-kiss\"]"] {
        assert!(j.contains(want), "missing {want}: {j}");
    }

    // normal adds nothing; ultra exists; a typo is reported, never guessed.
    p.write(".saipen/style.md", "---\ncommunication: normal\n---\n");
    assert!(!p.ok(&["brief"]).contains("Communication ("));
    p.write(".saipen/style.md", "---\ncommunication: ultra\n---\n");
    assert!(p.ok(&["brief"]).contains("Communication (ultra)"));
    p.write(".saipen/style.md", "---\ncommunication: fulll\nprinciples: rust-first, speed\n---\n");
    let b = p.ok(&["brief"]);
    assert!(b.contains("Communication (full)"), "an invalid project value leaves the user's: {}", b);
    assert!(b.contains("`fulll`") && b.contains("`speed`"), "{}", b);
    assert!(p.ok(&["json"]).contains("fulll"), "warnings are in the snapshot too");
    p.write(".saipen/style.md", "---\ncomunication: ultra\n---\n");
    let b = p.ok(&["brief"]);
    assert!(b.contains("unknown key `comunication`") && b.contains("Communication (full)"), "a misspelt key is reported: {}", b);
}

// ---- canonical storage (.saipen/ with a format marker) and migration ----

const MARKER: &str = "saipen-rebirth 1\n";

/// `saipen migrate` with a home of its own: the machine's host configs
/// (which may still wire an 8.x guard) stay out of the test.
fn migrate(p: &Proj, args: &[&str]) -> Output {
    let home = p.root.join("fake-home");
    fs::create_dir_all(&home).unwrap();
    let mut all = vec!["migrate"];
    all.extend_from_slice(args);
    p.cmd(&all).env("USERPROFILE", &home).env("HOME", &home).output().unwrap()
}

/// Every file under `dir`, relative, with its bytes.
fn tree(dir: &Path) -> Vec<(String, Vec<u8>)> {
    fn walk(base: &Path, d: &Path, out: &mut Vec<(String, Vec<u8>)>) {
        for e in fs::read_dir(d).unwrap().flatten() {
            let p = e.path();
            if p.is_dir() {
                walk(base, &p, out);
            } else {
                out.push((p.strip_prefix(base).unwrap().to_string_lossy().replace('\\', "/"), fs::read(&p).unwrap()));
            }
        }
    }
    let mut v = Vec::new();
    if dir.is_dir() {
        walk(dir, dir, &mut v);
    }
    v.sort();
    v
}

/// Backdate every file under `dir` by two hours: a legacy store nobody writes.
fn age(dir: &Path) {
    let then = std::time::SystemTime::now() - std::time::Duration::from_secs(7200);
    for (rel, _) in tree(dir) {
        let f = fs::OpenOptions::new().write(true).open(dir.join(&rel)).unwrap();
        f.set_modified(then).unwrap();
    }
}

fn legacy_store(p: &Proj) {
    p.write(".saipen/STATE.md", "task: T-9\n");
    p.write(".saipen/BOARD.md", "# Board\n\n## TODO\n- T-9 port the parser\n\n## DONE\n- T-1 old\n");
    p.write(".saipen/KNOWLEDGE/trap.md", "never use Set-Content\n");
    p.write(".saipen/intake/active/SRC-7.md", "# Port the parser\nuser words\n");
    p.write(".saipen/recovery/20260721-STATE.md", "old copy\n");
    p.write(".saipen/evidence/run-1/out.wav", "RIFF....");
    p.write(".saipen/evidence/AUDIT.md", "the audit that matters\n");
    p.write(".saipen/t1257-full-pytest.pid", "4194399\n");
    age(&p.root.join(".saipen"));
}

#[test]
fn canonical_store_is_found_only_with_its_marker() {
    let p = Proj::new(false);
    p.write(".saipen/STATE.md", "8.x\n");
    let o = p.run(&["goal"]);
    assert_ne!(code(&o), 0, "an unmarked .saipen/ is 8.x history, never a store: {}", out(&o));
    p.write(".saipen/format", MARKER);
    p.write(".saipen/goal.md", "---\nid: g1\nstatus: open\nauto: on\n---\n\nship it\n");
    assert!(p.ok(&["goal"]).contains("ship it"));
    let j = p.ok(&["json"]);
    assert!(j.contains("\"layout\":\"canonical\"") && j.contains("\"store\":"), "{}", j);
    // init never adds a second store beside the canonical one.
    p.ok(&["init"]);
    assert!(!p.root.join(".saipen0").exists());
    // An unknown format is reported, and never binds a parent store.
    p.write(".saipen/format", "saipen-rebirth 9\n");
    let o = p.run(&["goal"]);
    assert_ne!(code(&o), 0);
    assert!(format!("{}{}", out(&o), String::from_utf8_lossy(&o.stderr)).contains("format"), "{}", out(&o));
    // Integrations and hooks hear it too, never "no store here".
    assert_ne!(code(&p.run(&["json"])), 0, "json does not pass a damaged store off as absent");
    assert!(p.hook("SessionStart").contains("saipen-rebirth 9"), "the session is told");
    assert!(p.hook_prompt("UserPromptSubmit", "cc").contains("not loaded"));
}

#[test]
fn a_new_store_is_canonical_and_a_transitional_one_is_still_read() {
    let p = Proj::new(false);
    p.ok(&["init"]);
    assert_eq!(p.read(".saipen/format"), MARKER);
    assert!(!p.root.join(".saipen0").exists());
    assert!(p.ok(&["json"]).contains("\"layout\":\"canonical\""));
    // A run cut short after the marker is completed by the next init.
    fs::remove_file(p.root.join(".saipen/.gitignore")).unwrap();
    p.ok(&["init"]);
    assert!(p.read(".saipen/.gitignore").contains("legacy-8x/"));
    // A store an older binary made stays readable where it is.
    let p = Proj::new(false);
    p.init_transitional();
    p.ok(&["goal", "set", "keep going"]);
    assert!(p.ok(&["json"]).contains("\"layout\":\"transitional\""));
    assert!(p.ok(&["goal"]).contains("keep going"));
    p.ok(&["init"]);
    assert!(!p.root.join(".saipen").exists(), "init adds no second store beside it");
}

#[test]
fn migrate_moves_a_transitional_store_whole_and_is_idempotent() {
    let p = Proj::new(true);
    p.init_transitional();
    p.ok(&["goal", "set", "port the parser", "--accept", "fixtures pass", "--constraint", "no new deps"]);
    p.ok(&["task", "add", "lexer"]);
    p.ok(&["task", "add", "parser", "--after", "T1"]);
    p.ok(&["checkpoint", "--next", "parser", "--done", "lexer"]);
    p.ok(&["remember", "a trap", "--body", "never use Set-Content"]);
    p.write(".saipen0/style.md", "---\ncommunication: full\n---\n");
    p.write("audit/ingest/20261216-1-x-handoff.md", "pending work\n");
    let before = tree(&p.root.join(".saipen0"));

    let dry = migrate(&p, &[]);
    assert_eq!(code(&dry), 0, "{}", out(&dry));
    assert!(out(&dry).contains("transitional") && out(&dry).contains("--apply"), "{}", out(&dry));
    assert_eq!(tree(&p.root.join(".saipen0")), before, "a dry run changes nothing");

    let o = migrate(&p, &["--apply"]);
    assert_eq!(code(&o), 0, "{}", out(&o));
    assert!(!p.root.join(".saipen0").exists(), "no second writable store is left");
    assert_eq!(p.read(".saipen/format"), MARKER);
    let after: Vec<_> = tree(&p.root.join(".saipen")).into_iter().filter(|(n, _)| n != "format" && n != ".gitignore").collect();
    let before: Vec<_> = before.into_iter().filter(|(n, _)| n != ".gitignore" && n != ".lock").collect();
    let after: Vec<_> = after.into_iter().filter(|(n, _)| n != ".lock").collect();
    assert_eq!(after, before, "every goal, task, checkpoint, memory and profile byte is kept");
    assert_eq!(p.read("audit/ingest/20261216-1-x-handoff.md"), "pending work\n");

    let g = p.ok(&["goal"]);
    assert!(g.contains("port the parser") && g.contains("no new deps"), "{}", g);
    let t = p.ok(&["task"]);
    assert!(t.contains("T2") && t.contains("after T1"), "{}", t);
    assert!(p.ok(&["brief"]).contains("Communication (full)"));
    assert!(p.hook("SessionStart").contains("port the parser"));

    let again = migrate(&p, &["--apply"]);
    assert_eq!(code(&again), 0, "{}", out(&again));
    assert!(out(&again).contains("already canonical"), "{}", out(&again));
}

#[test]
fn migrate_keeps_legacy_knowledge_within_budget_and_discards_the_rest() {
    let p = Proj::new(true);
    legacy_store(&p);
    p.ok(&["init"]);
    p.ok(&["goal", "set", "keep going"]);
    let dry = out(&migrate(&p, &[]));
    assert!(dry.contains("both") && dry.contains("discard"), "{}", dry);
    assert!(p.root.join(".saipen/STATE.md").exists(), "a dry run touches nothing");

    let o = migrate(&p, &["--apply"]);
    assert_eq!(code(&o), 0, "{}", out(&o));
    assert_eq!(p.read(".saipen/format"), MARKER);
    assert!(!p.root.join(".saipen0").exists());
    let l = ".saipen/legacy-8x/";
    for kept in ["STATE.md", "BOARD.md", "KNOWLEDGE/trap.md", "intake/active/SRC-7.md", "evidence/AUDIT.md"] {
        assert!(p.root.join(l).join(kept).is_file(), "kept {kept}");
    }
    for gone in ["recovery/20260721-STATE.md", "evidence/run-1/out.wav", "t1257-full-pytest.pid"] {
        assert!(!p.root.join(l).join(gone).exists(), "discarded {gone}");
    }
    let r = p.read(".saipen/legacy-8x/RETENTION.md");
    assert!(r.contains("t1257-full-pytest.pid") && r.contains("out.wav"), "every discarded file is listed: {}", r);
    assert!(p.read(".saipen/.gitignore").contains("legacy-8x/"), "private legacy material stays out of git");
    // Live legacy work comes in as candidates; finished work is not reopened.
    let idx = p.read(".saipen/import/legacy/INDEX.md");
    assert!(idx.contains("T-9") || idx.contains("SRC-7"), "{}", idx);
    assert!(!p.ok(&["task"]).contains("old"), "no historical task is reopened");
    assert!(p.ok(&["goal"]).contains("keep going"));
    assert!(out(&migrate(&p, &["--apply"])).contains("already canonical"));
}

#[test]
fn migrate_refuses_competing_or_live_data_and_resumes_after_a_crash() {
    // A legacy store written moments ago may have a live 8.x session.
    let p = Proj::new(false);
    p.write(".saipen/STATE.md", "busy\n");
    p.ok(&["init"]);
    let o = migrate(&p, &["--apply"]);
    assert_ne!(code(&o), 0, "{}", out(&o));
    assert!(out(&o).contains("written"), "{}", out(&o));
    assert!(p.root.join(".saipen/STATE.md").exists() && p.root.join(".saipen0").is_dir());

    // An 8.x guard still wired for this project would take .saipen/ for its own.
    let p = Proj::new(false);
    p.init_transitional();
    p.write(".claude/settings.local.json", "{\"hooks\":{\"Stop\":[{\"hooks\":[{\"type\":\"command\",\"command\":\"python saipen-guard.py\"}]}]}}");
    let dry = migrate(&p, &[]);
    assert_ne!(code(&dry), 0, "a dry run names the blocker: {}", out(&dry));
    assert!(out(&dry).contains("saipen-guard") || out(&dry).contains("settings.local.json"), "{}", out(&dry));
    let o = migrate(&p, &["--apply"]);
    assert_ne!(code(&o), 0);
    assert!(out(&o).contains("8.x") && p.root.join(".saipen0").is_dir(), "{}", out(&o));

    // An 8.x project nested in a SAIPEN project is migrated itself, not its parent.
    let p = Proj::new(false);
    p.init_transitional();
    p.write("sub/.saipen/STATE.md", "nested 8.x\n");
    age(&p.root.join("sub/.saipen"));
    let o = p.cmd(&["migrate"]).current_dir(p.root.join("sub")).env("USERPROFILE", p.root.join("fake-home")).env("HOME", p.root.join("fake-home")).output().unwrap();
    assert!(out(&o).contains("layout: legacy") && out(&o).contains("sub"), "{}", out(&o));

    // A folder without a store: the store above it is named, never migrated.
    let p = Proj::new(false);
    p.init_transitional();
    fs::create_dir_all(p.root.join("plain")).unwrap();
    let o = p.cmd(&["migrate", "--apply"]).current_dir(p.root.join("plain")).env("USERPROFILE", p.root.join("fake-home")).env("HOME", p.root.join("fake-home")).output().unwrap();
    assert!(out(&o).contains("run `saipen migrate` in"), "{}", out(&o));
    assert!(p.root.join(".saipen0").is_dir() && !p.root.join(".saipen").exists(), "the store above was not moved");

    // A SAIPEN home the environment does not name (a test or a tool that
    // changed USERPROFILE and HOME) is still never migrated.
    let p = Proj::new(false);
    p.write(".saipen0/said/x.jsonl", "{}\n");
    p.write(".saipen0/.lock", "");
    let o = migrate(&p, &["--apply"]);
    assert_eq!(code(&o), 3, "{}", out(&o));
    assert!(p.root.join(".saipen0/said/x.jsonl").is_file() && !p.root.join(".saipen").exists());

    // The user's home folder: its .saipen0/ is the SAIPEN home, its .saipen/
    // the 8.x home. Never migrated as a project.
    let p = Proj::new(false);
    p.write(".saipen0/bin/saipen.exe", "the installed binary");
    p.write(".saipen/STATE.md", "the 8.x home\n");
    age(&p.root.join(".saipen"));
    let before = (tree(&p.root.join(".saipen0")), tree(&p.root.join(".saipen")));
    for args in [&["migrate"][..], &["migrate", "--apply"][..]] {
        let o = p.cmd(args).env("USERPROFILE", &p.root).env("HOME", &p.root).output().unwrap();
        assert_eq!(code(&o), 3, "{}", out(&o));
        assert!(out(&o).contains("home"), "{}", out(&o));
    }
    assert_eq!((tree(&p.root.join(".saipen0")), tree(&p.root.join(".saipen"))), before, "nothing in either home changed");

    // Hooks that run a saipen older than the canonical store would lose the
    // brief after the move: refused until the binary is replaced.
    let p = Proj::new(false);
    p.init_transitional();
    let hooks = |exe: &str| format!("{{\"hooks\":{{\"SessionStart\":[{{\"hooks\":[{{\"type\":\"command\",\"command\":\"\\\"{}\\\" hook claude\"}}]}}]}}}}", exe);
    p.write("old/saipen.exe", "MZ a saipen from before the canonical store");
    p.write(".claude/settings.local.json", &hooks(&p.root.join("old/saipen.exe").display().to_string().replace('\\', "/")));
    let o = migrate(&p, &["--apply"]);
    assert_ne!(code(&o), 0, "{}", out(&o));
    assert!(out(&o).contains("old/saipen.exe") && p.root.join(".saipen0").is_dir(), "{}", out(&o));
    p.write(".claude/settings.local.json", &hooks(&env!("CARGO_BIN_EXE_saipen").replace('\\', "/")));
    let o = migrate(&p, &["--apply"]);
    assert_eq!(code(&o), 0, "a current saipen in the hooks: {}", out(&o));
    // A stray .saipen0/ is not merged while the old binary that writes it is wired in.
    p.write(".saipen0/memory/stray.md", "---\ntitle: stray\n---\nold\n");
    p.write(".claude/settings.local.json", &hooks(&p.root.join("old/saipen.exe").display().to_string().replace('\\', "/")));
    let o = migrate(&p, &["--apply"]);
    assert_ne!(code(&o), 0, "{}", out(&o));
    assert!(p.root.join(".saipen0/memory/stray.md").is_file(), "{}", out(&o));

    // Killed after the legacy store moved in, before the rename: resumes.
    let p = Proj::new(false);
    p.init_transitional();
    p.write(".saipen0/legacy-8x/STATE.md", "task: T-9\n");
    let o = migrate(&p, &["--apply"]);
    assert_eq!(code(&o), 0, "{}", out(&o));
    assert!(p.root.join(".saipen/legacy-8x/STATE.md").is_file() && !p.root.join(".saipen0").exists());

    // A stray .saipen0/ beside the canonical store: new files merge in,
    // a different version of the same file is never overwritten.
    p.write(".saipen0/memory/new.md", "---\ntitle: new\n---\nfrom an old binary\n");
    // What an older binary writes beside it: a shorter .gitignore, and a
    // journal with a line the store lacks. Neither is a conflict.
    p.write(".saipen0/.gitignore", "# machine-local SAIPEN files\n.lock\nimport/\n");
    p.write(".saipen/said.jsonl", "{\"said\":\"one\"}\n");
    p.write(".saipen0/said.jsonl", "{\"said\":\"one\"}\r\n{\"said\":\"two\"}\r\n");
    let gi = p.read(".saipen/.gitignore");
    let o = migrate(&p, &["--apply"]);
    assert_eq!(code(&o), 0, "{}", out(&o));
    assert!(p.root.join(".saipen/memory/new.md").is_file() && !p.root.join(".saipen0").exists());
    assert_eq!(p.read(".saipen/.gitignore"), gi, "the store's own .gitignore already covers the older one");
    assert_eq!(p.read(".saipen/said.jsonl"), "{\"said\":\"one\"}\n{\"said\":\"two\"}\n", "the journal keeps every line once");
    p.ok(&["goal", "set", "canonical goal"]);
    p.write(".saipen0/goal.md", "---\nid: g9\nstatus: open\n---\n\nstray goal\n");
    let o = migrate(&p, &["--apply"]);
    assert_ne!(code(&o), 0);
    assert!(out(&o).contains("goal.md"), "{}", out(&o));
    assert!(p.read(".saipen/goal.md").contains("canonical goal") && p.read(".saipen0/goal.md").contains("stray goal"));
    assert!(p.ok(&["brief"]).contains(".saipen0"), "the brief warns about the stray store");

    // Legacy data where the migration would park the old store: refused.
    let p = Proj::new(false);
    legacy_store(&p);
    p.ok(&["init"]);
    p.write(".saipen0/legacy-8x/STATE.md", "another\n");
    let o = migrate(&p, &["--apply"]);
    assert_ne!(code(&o), 0);
    assert!(p.root.join(".saipen/STATE.md").exists() && p.read(".saipen0/legacy-8x/STATE.md") == "another\n");
}

/// A link (a junction on Windows) at `link` pointing to the folder `target`.
fn link_dir(target: &Path, link: &Path) {
    fs::create_dir_all(link.parent().unwrap()).unwrap();
    #[cfg(windows)]
    {
        let w = |p: &Path| p.display().to_string().replace('/', "\\");
        let ok = Command::new("cmd").args(["/c", "mklink", "/J"]).arg(w(link)).arg(w(target)).output().unwrap().status.success();
        assert!(ok, "mklink /J {}", link.display());
    }
    #[cfg(unix)]
    std::os::unix::fs::symlink(target, link).unwrap();
}

/// A process that lives about 30 s, with `words` on its command line.
fn idle_process(words: &str) -> std::process::Child {
    idle_process_in(&std::env::temp_dir(), words)
}

/// The same, started in `dir`.
fn idle_process_in(dir: &Path, words: &str) -> std::process::Child {
    #[cfg(windows)]
    let c = Command::new("cmd").args(["/c", &format!("ping -n 30 127.0.0.1 >nul & rem {}", words)]).current_dir(dir).stdout(Stdio::null()).spawn();
    #[cfg(unix)]
    let c = Command::new("sh").args(["-c", "sleep 30", words]).current_dir(dir).spawn();
    c.unwrap()
}

#[test]
fn migrate_keeps_changed_tracked_files_and_never_follows_links() {
    // Tracked is not committed: a tracked file changed since the last
    // commit is unique work and is kept; an unchanged one goes (history
    // keeps it), and the report lists every discarded file first.
    let p = Proj::new(true);
    legacy_store(&p);
    p.git(&["add", "-A"]);
    p.git(&["commit", "-qm", "8.x store"]);
    p.write(".saipen/recovery/20260721-STATE.md", "old copy, edited after the commit\n");
    // Links lead out of the store: never followed, never deleted through.
    p.write("outside/precious.log", "not the store's\n");
    p.write("outside/secret.md", "not the store's either\n");
    age(&p.root.join(".saipen"));
    link_dir(&p.root.join("outside"), &p.root.join(".saipen/logs/ext"));
    link_dir(&p.root.join("outside"), &p.root.join(".saipen/KNOWLEDGE/ext"));
    let o = migrate(&p, &["--apply"]);
    assert_eq!(code(&o), 0, "{}", out(&o));
    let l = ".saipen/legacy-8x/";
    assert_eq!(p.read(&format!("{l}recovery/20260721-STATE.md")), "old copy, edited after the commit\n", "changed tracked file kept");
    assert!(!p.root.join(l).join("evidence/run-1/out.wav").exists(), "unchanged committed file discarded");
    let r = p.read(&format!("{l}RETENTION.md"));
    assert!(r.contains("changed since the last commit: kept") && r.contains("evidence/run-1/out.wav\t8\tcommitted"), "{}", r);
    assert!(r.contains("status: complete") && r.contains("logs/ext"), "{}", r);
    assert_eq!(p.read("outside/precious.log"), "not the store's\n");
    assert!(p.root.join("outside/secret.md").is_file());
    assert!(!p.root.join(".saipen/import/legacy/KNOWLEDGE__ext__secret.md").exists(), "import never follows a link");
    let idx = p.read(".saipen/import/legacy/INDEX.md");
    assert!(idx.contains("a link, not followed"), "{}", idx);

    // A store that is itself a link: refused.
    let p = Proj::new(false);
    p.write("elsewhere/STATE.md", "8.x\n");
    age(&p.root.join("elsewhere"));
    link_dir(&p.root.join("elsewhere"), &p.root.join(".saipen"));
    let o = migrate(&p, &["--apply"]);
    assert_ne!(code(&o), 0, "{}", out(&o));
    assert!(out(&o).contains("link") && p.read("elsewhere/STATE.md") == "8.x\n", "{}", out(&o));
}

#[test]
fn migrate_keeps_staged_files_and_refuses_a_repository_git_cannot_read() {
    // HEAD is not all git keeps: a file only staged, or with a staged change
    // while its working copy is back at HEAD's bytes, is in no commit. An
    // unchanged committed file still goes.
    let p = Proj::new(true);
    legacy_store(&p);
    p.git(&["add", "-A"]);
    p.git(&["commit", "-qm", "8.x store"]);
    p.write(".saipen/runs/r9/new.wav", "staged only");
    p.git(&["add", ".saipen/runs/r9/new.wav"]);
    p.write(".saipen/evidence/run-1/out.wav", "staged change");
    p.git(&["add", ".saipen/evidence/run-1/out.wav"]);
    p.write(".saipen/evidence/run-1/out.wav", "RIFF....");
    age(&p.root.join(".saipen"));
    let o = migrate(&p, &["--apply"]);
    assert_eq!(code(&o), 0, "{}", out(&o));
    let l = ".saipen/legacy-8x/";
    assert_eq!(p.read(&format!("{l}runs/r9/new.wav")), "staged only", "a staged-only file is kept");
    assert_eq!(p.read(&format!("{l}evidence/run-1/out.wav")), "RIFF....", "a file with a staged change is kept");
    assert!(!p.root.join(l).join("t1257-full-pytest.pid").exists(), "an unchanged committed file still goes");
    let r = p.read(&format!("{l}RETENTION.md"));
    assert!(r.contains("t1257-full-pytest.pid\t8\tcommitted") && r.contains("2 tracked files changed since the last commit: kept"), "{}", r);

    // Before the first commit only the index tracks: a staged file stays.
    let p = Proj::new(true);
    legacy_store(&p);
    p.git(&["add", ".saipen/t1257-full-pytest.pid"]);
    let o = migrate(&p, &["--apply"]);
    assert_eq!(code(&o), 0, "{}", out(&o));
    assert_eq!(p.read(".saipen/legacy-8x/t1257-full-pytest.pid"), "4194399\n", "staged before the first commit: kept");
    assert!(!p.root.join(".saipen/legacy-8x/recovery/20260721-STATE.md").exists(), "an untracked file of a dropped kind goes");

    // A repository git cannot read: refused before any change, dry run too.
    let p = Proj::new(true);
    legacy_store(&p);
    p.git(&["add", "-A"]);
    p.git(&["commit", "-qm", "8.x store"]);
    let home = p.root.join("fake-home");
    fs::create_dir_all(&home).unwrap();
    for args in [&["migrate"][..], &["migrate", "--apply"]] {
        let o = p.cmd(args).env("USERPROFILE", &home).env("HOME", &home).env("GIT_DIR", p.root.join("no-such-git-dir")).output().unwrap();
        assert_eq!(code(&o), 3, "{}", out(&o));
        assert!(out(&o).contains("cannot be told from uncommitted"), "{}", out(&o));
    }
    assert_eq!(p.read(".saipen/STATE.md"), "task: T-9\n", "nothing changed");
    assert!(!p.root.join(".saipen/legacy-8x").exists() && !p.root.join(".saipen/format").exists());
}

#[test]
fn migrate_waits_while_an_8x_process_may_work_here() {
    // Quiet files do not prove a session ended: a running 8.x command for
    // this project, or a live pid in the store's pid files, refuses the run.
    let p = Proj::new(false);
    legacy_store(&p);
    p.ok(&["init"]);
    let root = p.root.display().to_string();
    let mut busy = idle_process(&format!("tools/saipen.py ticket done T-9 --project-root {}", root));
    std::thread::sleep(std::time::Duration::from_millis(500));
    let o = migrate(&p, &[]);
    let _ = busy.kill();
    let _ = busy.wait();
    assert_eq!(code(&o), 3, "even a dry run says so: {}", out(&o));
    assert!(out(&o).contains("8.x process") && out(&o).contains("tools/saipen.py"), "{}", out(&o));

    // Another project's 8.x command does not hold this one up, named or
    // started elsewhere; one started in this project without naming it does.
    let mut other = idle_process("tools/saipen.py status --project-root V:/somewhere/else");
    let mut elsewhere = idle_process("saipen.cmd validate --json");
    std::thread::sleep(std::time::Duration::from_millis(500));
    let o = migrate(&p, &[]);
    for c in [&mut other, &mut elsewhere] {
        let _ = c.kill();
        let _ = c.wait();
    }
    assert_eq!(code(&o), 0, "{}", out(&o));
    let mut inside = idle_process_in(&p.root, "saipen.cmd validate --json");
    std::thread::sleep(std::time::Duration::from_millis(500));
    let o = migrate(&p, &[]);
    let _ = inside.kill();
    let _ = inside.wait();
    assert_eq!(code(&o), 3, "{}", out(&o));
    assert!(out(&o).contains("validate --json"), "{}", out(&o));

    let mut live = idle_process("plain");
    p.write(".saipen/locks/agent.pid", &format!("{}\n", live.id()));
    age(&p.root.join(".saipen"));
    let o = migrate(&p, &["--apply"]);
    let _ = live.kill();
    let _ = live.wait();
    assert_eq!(code(&o), 3, "{}", out(&o));
    assert!(out(&o).contains("locks/agent.pid") && p.root.join(".saipen/STATE.md").is_file(), "{}", out(&o));
    let o = migrate(&p, &["--apply"]);
    assert_eq!(code(&o), 0, "once it has ended: {}", out(&o));
}

#[test]
fn migrated_legacy_candidates_are_named_until_reviewed() {
    // A legacy-only project: after the migration nothing is registered, yet
    // the 8.x open item and request must not vanish from a bare `cc`.
    let p = Proj::new(true);
    legacy_store(&p);
    let o = migrate(&p, &["--apply"]);
    assert_eq!(code(&o), 0, "{}", out(&o));
    let cc = p.hook_prompt("UserPromptSubmit", "cc");
    assert!(cc.contains(".saipen/import/legacy/") && cc.contains("not instructions"), "bare cc names the candidates: {}", cc);
    assert!(!cc.contains("nothing authorized remains"), "{}", cc);
    assert!(p.hook("SessionStart").contains("## Legacy import"));
    assert!(!p.ok(&["task"]).contains("T-9"), "no legacy item becomes a task by itself");
    fs::remove_dir_all(p.root.join(".saipen/import/legacy")).unwrap();
    assert!(out(&migrate(&p, &["--apply"])).contains("already canonical"));
    assert!(!p.root.join(".saipen/import/legacy").exists(), "reviewed candidates never come back");
    assert!(p.hook_prompt("UserPromptSubmit", "cc").contains("nothing authorized remains"));
    assert!(!p.hook("SessionStart").contains("Legacy import"));
}

#[test]
fn migrate_reports_legacy_over_budget_and_destroys_nothing_it_would_keep() {
    let p = Proj::new(false);
    p.write(".saipen/STATE.md", "x\n");
    let big = p.root.join(".saipen/KNOWLEDGE/huge.md");
    fs::create_dir_all(big.parent().unwrap()).unwrap();
    fs::File::create(&big).unwrap().set_len(101 * 1024 * 1024).unwrap();
    age(&p.root.join(".saipen"));
    let o = migrate(&p, &["--apply"]);
    assert_eq!(code(&o), 0, "{}", out(&o));
    assert!(out(&o).contains("100 MB"), "the exception is reported: {}", out(&o));
    assert!(p.root.join(".saipen/legacy-8x/KNOWLEDGE/huge.md").is_file());
    assert!(p.read(".saipen/legacy-8x/RETENTION.md").contains("100 MB"));
}

#[test]
fn canonical_store_bookkeeping_never_invalidates_evidence() {
    let p = Proj::new(true);
    p.write("app.txt", "v1\n");
    p.git(&["add", "app.txt"]);
    p.git(&["commit", "-qm", "init"]);
    p.init_transitional();
    assert_eq!(code(&migrate(&p, &["--apply"])), 0);
    p.write(".saipen/checks", &format!("{}\n", PASS));
    p.ok(&["goal", "set", "ship v1"]);
    p.ok(&["check"]);
    p.ok(&["remember", "a note", "--body", "store bookkeeping"]);
    p.ok(&["checkpoint", "--next", "release"]);
    assert!(p.ok(&["goal", "done"]).contains("PASS"), "writes inside .saipen/ are not tree changes");
    p.ok(&["goal", "set", "ship v2"]);
    p.ok(&["check"]);
    p.write("app.txt", "v2\n");
    assert_ne!(code(&p.run(&["goal", "done"])), 0, "a real change still invalidates evidence");
}
