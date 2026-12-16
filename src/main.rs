//! SAIPEN 0.0.1: project memory, goal, recoverable state and honest
//! verification for autonomous coding agents. The model does the thinking.

mod brief;
mod check;
mod goal;
mod hook;
mod inbox;
mod json;
mod legacy;
mod memory;
mod migrate;
mod said;
mod shortcuts;
mod store;
mod task;

use std::io::Read;
use std::path::PathBuf;
use store::Store;

const USAGE: &str = "\
saipen 0.0.1 - memory, goal, recovery and evidence for coding agents

  saipen [brief]                      session brief (what a model should see first)
  saipen init [--claude]              create .saipen/ here (and Claude Code hooks)
  saipen migrate [--apply]            move the store to the canonical .saipen/ (dry run without --apply)
  saipen goal                         show the goal
  saipen goal set <text|-> [--accept A]... [--constraint C]... [--manual]   (- reads stdin)
  saipen goal done [--evidence E] [--override WHY]
  saipen goal block <why> | pause | resume   (pause: no session carries work on its own until `cc`)
  saipen checkpoint [--next N] [--done D]... [--note N]...
  saipen remember <title> [--body B|-] [--kind K] [--tags a,b] [--hypothesis] [--id ID]
  saipen recall <words> [-n 5] [--all] [--json]
  saipen stale <id> [--note WHY]      mark a memory entry obsolete
  saipen check [-- <command>]         run the store's checks file (or one command), record evidence
  saipen import-legacy [--from DIR]   copy 8.x knowledge in as candidates (read-only)
  saipen task [list] [--all]          every registered task not done, in working order (--all: done ones too)
  saipen task add <title> [--do <text|->] [--after T1,T2] [--priority N] [--accept A]...
  saipen task show <id>  |  task start <id> [--take-over]  |  task note <id> <progress>  |  task block <id> <why>
  saipen task done <id> --evidence E  |  task set <id> [--title T] [--priority N] [--after IDS|-] [--accept A]... [--reopen]
  saipen handoff [list]               incoming work waiting in audit/ingest/ (names only)
  saipen handoff take <name> [--as-goal [--replace]]   claim it; --as-goal: it becomes the goal, verbatim
  saipen handoff done <name> --result R   handled: into audit/archive/ with the result appended
  saipen handoff release <name>       give a taken handoff back
  saipen handoff send <dir> <text|-> [--title T]   deliver a handoff into <dir>/audit/ingest/
  saipen json                         machine-readable snapshot (schema saipen.v1)
  saipen hook claude                  Claude Code hook adapter (stdin JSON)
  saipen version

exit: 0 ok, 1 error, 2 usage, 3 refused (e.g. done without evidence)";

const VALUED: &[&str] = &[
    "--accept", "--constraint", "--body", "--kind", "--tags", "--next", "--done", "--note", "--evidence",
    "--override", "--from", "-n", "--id", "--goal", "--result", "--title", "--do", "--after", "--priority",
];
/// Options that may come more than once; each value counts (`--after T2
/// --after T3` waits for both). Any other option given twice is refused:
/// silently keeping one of two values is how a dependency got lost.
const REPEATABLE: &[&str] = &["--accept", "--constraint", "--done", "--note", "--after"];

#[derive(Default)]
struct Cli {
    pos: Vec<String>,
    opts: Vec<(String, String)>,
    flags: Vec<String>,
    rest: Vec<String>,
}

impl Cli {
    fn parse(args: Vec<String>) -> Result<Cli, String> {
        let mut c = Cli::default();
        let mut it = args.into_iter();
        while let Some(a) = it.next() {
            if a == "--" {
                c.rest = it.collect();
                break;
            } else if VALUED.contains(&a.as_str()) {
                let v = it.next().ok_or_else(|| format!("{} needs a value", a))?;
                if !REPEATABLE.contains(&a.as_str()) && c.opts.iter().any(|(n, _)| *n == a) {
                    return Err(format!("{} given twice: give it once", a));
                }
                c.opts.push((a, v));
            } else if a.starts_with("--") {
                c.flags.push(a);
            } else {
                c.pos.push(a);
            }
        }
        Ok(c)
    }
    fn opt(&self, k: &str) -> Option<&str> {
        self.opts.iter().find(|(n, _)| n == k).map(|(_, v)| v.as_str())
    }
    /// A repeatable list option as one list: `--after T2 --after T3` is `T2, T3`.
    fn joined(&self, k: &str) -> Option<String> {
        let v = self.all(k);
        (!v.is_empty()).then(|| v.join(", "))
    }
    fn all(&self, k: &str) -> Vec<String> {
        self.opts.iter().filter(|(n, _)| n == k).map(|(_, v)| v.clone()).collect()
    }
    fn flag(&self, k: &str) -> bool {
        self.flags.iter().any(|f| f == k)
    }
    fn text(&self, from: usize) -> String {
        self.pos.get(from..).map(|p| p.join(" ")).unwrap_or_default()
    }
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let code = match run(args) {
        Ok(c) => c,
        Err(Fail::Usage(m)) => {
            eprintln!("saipen: {}\n\n{}", m, USAGE);
            2
        }
        Err(Fail::Error(m)) => {
            eprintln!("saipen: {}", m);
            1
        }
    };
    std::process::exit(code);
}

enum Fail {
    Usage(String),
    Error(String),
}

impl From<String> for Fail {
    fn from(s: String) -> Fail {
        Fail::Error(s)
    }
}
impl From<&str> for Fail {
    fn from(s: &str) -> Fail {
        Fail::Error(s.to_string())
    }
}
impl From<std::io::Error> for Fail {
    fn from(e: std::io::Error) -> Fail {
        Fail::Error(e.to_string())
    }
}

fn cwd() -> PathBuf {
    std::env::current_dir().unwrap_or_else(|_| PathBuf::from("."))
}

fn need_store() -> Result<Store, Fail> {
    match Store::locate(&cwd()) {
        Ok(Some(st)) => Ok(st),
        Ok(None) => Err(Fail::Error(format!("no {} store here or above; run `saipen init` in the project root", store::CANONICAL))),
        Err(why) => Err(Fail::Error(why)),
    }
}

fn run(args: Vec<String>) -> Result<i32, Fail> {
    let cmd = args.first().cloned().unwrap_or_else(|| "brief".into());
    let cli = Cli::parse(args.into_iter().skip(1).collect()).map_err(Fail::Usage)?;
    match cmd.as_str() {
        "brief" => {
            print!("{}", brief::render(&need_store()?));
            Ok(0)
        }
        "init" => init(&cli),
        "goal" => goal_cmd(&cli),
        "checkpoint" | "cp" => {
            let st = need_store()?;
            if cli.opt("--next").is_none() && cli.all("--done").is_empty() && cli.all("--note").is_empty() {
                return Err(Fail::Usage("checkpoint needs --next, --done or --note".into()));
            }
            let _lock = st.lock()?;
            if let Some(refused) = not_this_goal(&st, &cli) {
                return Ok(refused);
            }
            let s = goal::checkpoint(&st, goal::Checkpoint { next: cli.opt("--next"), done: cli.all("--done"), notes: cli.all("--note") })?;
            println!("checkpoint saved {} | next: {}", s.get("updated").unwrap_or(""), store::one_line(&store::section(&s.body, "Next")));
            Ok(0)
        }
        "remember" => {
            let st = need_store()?;
            let title = cli.text(0);
            let body = match cli.opt("--body") {
                Some("-") => {
                    let mut s = String::new();
                    std::io::stdin().read_to_string(&mut s).map_err(|e| e.to_string())?;
                    s
                }
                Some(b) => b.to_string(),
                None => String::new(),
            };
            let _lock = st.lock()?;
            let status = if cli.flag("--hypothesis") { Some("hypothesis") } else if cli.flag("--fact") { Some("fact") } else { None };
            let (id, created) = memory::remember(
                &st,
                memory::Remember { title: &title, body: &body, kind: cli.opt("--kind"), status, tags: cli.opt("--tags"), id: cli.opt("--id") },
            )?;
            println!("{} memory `{}`", if created { "added" } else { "updated" }, id);
            Ok(0)
        }
        "recall" => {
            let st = need_store()?;
            let q = cli.text(0);
            if q.trim().is_empty() {
                return Err(Fail::Usage("recall needs words".into()));
            }
            let n: usize = cli.opt("-n").and_then(|v| v.parse().ok()).unwrap_or(5);
            let hits = memory::recall(&st, &q, cli.flag("--all"));
            if cli.flag("--json") {
                let items: Vec<String> = hits.iter().take(n).map(|(s, e)| entry_json(e, Some(*s), true)).collect();
                println!("{{\"schema\":\"saipen.v1\",\"query\":{},\"results\":[{}]}}", json::esc(&q), items.join(","));
                return Ok(0);
            }
            if hits.is_empty() {
                println!("no memory matches '{}'", q);
            }
            for (score, e) in hits.iter().take(n) {
                println!("== {} [{}, {}] `{}` ({})", e.title(), e.kind(), e.status(), e.id, score);
                println!("{}\n", e.doc.body.trim());
            }
            Ok(0)
        }
        "stale" => {
            let st = need_store()?;
            let id = cli.pos.first().ok_or_else(|| Fail::Usage("stale needs an id".into()))?;
            if !memory::valid_id(id) {
                return Err(Fail::Usage(format!("'{}' is not a memory id", id)));
            }
            // `--note` repeats for `checkpoint`; here it holds one value.
            if cli.all("--note").len() > 1 {
                return Err(Fail::Usage("--note given twice: give it once".into()));
            }
            let _lock = st.lock()?;
            memory::set_status(&st, id, "stale", cli.opt("--note"))?;
            println!("memory `{}` marked stale", id);
            Ok(0)
        }
        "check" => {
            let st = need_store()?;
            let cmds = if !cli.rest.is_empty() {
                vec![cli.rest.join(" ")]
            } else {
                let c = check::configured(&st);
                if c.is_empty() {
                    return Err(Fail::Usage(format!("no commands in {}/{}; give one: saipen check -- <command>", st.name(), check::CHECKS)));
                }
                c
            };
            let runs = check::run(&st, &cmds)?;
            println!("{}", check::tail(&st, 30));
            let mut code = 0;
            for r in &runs {
                let note = match r.fingerprint.as_str() {
                    "moved" => " [tree changed while it ran: not evidence]",
                    "unknown" => " [tree not fingerprinted: not evidence]",
                    _ => "",
                };
                println!("{} {} ({} ms){}", if r.exit == 0 { "PASS" } else { "FAIL" }, r.cmd, r.ms, note);
                if r.exit != 0 {
                    code = 1;
                }
            }
            println!("full output: {}/{}", st.name(), check::LAST);
            Ok(code)
        }
        "import-legacy" => {
            let st = need_store()?;
            // In a canonical store the 8.x material sits parked inside it.
            let from = cli.opt("--from").map(PathBuf::from).unwrap_or_else(|| {
                if st.name() == store::CANONICAL { st.path(migrate::LEGACY) } else { st.root.join(store::CANONICAL) }
            });
            let _lock = st.lock()?;
            let rep = legacy::import(&st, &from)?;
            println!("imported {} candidate files into {} (skipped {})", rep.files.len(), rep.dest.display(), rep.skipped.len());
            for sk in &rep.skipped {
                println!("  skipped {}", sk);
            }
            println!("next: read {}/INDEX.md and promote what is still true with `saipen remember`", rep.dest.display());
            Ok(0)
        }
        "handoff" => handoff(&cli),
        "migrate" => {
            // Only the folder it runs in, never a store found above it: a
            // nested 8.x project is itself the project, and a walk upward
            // could reach a store nobody meant to move.
            let here = cwd();
            let out = migrate::run(&here, cli.flag("--apply")).map_err(Fail::Error)?;
            print!("{}", out.text);
            if store::layout(&here) == store::Layout::Plain {
                if let Ok(Some(st)) = Store::locate(&here) {
                    println!("the nearest store is {}: run `saipen migrate` in {}", st.dir.display(), st.root.display());
                }
            }
            Ok(out.code)
        }
        "task" | "tasks" => task_cmd(&cli),
        "json" => {
            match Store::locate(&cwd()).map_err(Fail::Error)? {
                None => println!("{{\"schema\":\"saipen.v1\",\"version\":{},\"present\":false}}", json::esc(env!("CARGO_PKG_VERSION"))),
                Some(st) => {
                    // Under the store lock every writer's read-modify-write
                    // is either wholly in the snapshot or wholly out of it.
                    // Without it (read-only store, lock held for over 20 s)
                    // goal and checkpoint still come from one goal read.
                    let _lock = st.lock().ok();
                    println!("{}", snapshot_json(&st));
                }
            }
            Ok(0)
        }
        "hook" => match cli.pos.first().map(|s| s.as_str()) {
            Some("claude") => Ok(hook::claude()),
            _ => Err(Fail::Usage("supported hosts: claude".into())),
        },
        "version" | "--version" | "-V" => {
            println!("saipen {}", env!("CARGO_PKG_VERSION"));
            Ok(0)
        }
        "help" | "--help" | "-h" => {
            println!("{}", USAGE);
            Ok(0)
        }
        other => Err(Fail::Usage(format!("unknown command '{}'", other))),
    }
}

fn goal_cmd(cli: &Cli) -> Result<i32, Fail> {
    let st = need_store()?;
    let action = cli.pos.first().map(|s| s.as_str()).unwrap_or("show");
    let _lock = if action == "show" { None } else { Some(st.lock()?) };
    if action != "show" && action != "set" {
        if let Some(refused) = not_this_goal(&st, cli) {
            return Ok(refused);
        }
    }
    match action {
        "show" => {
            match goal::load_goal(&st) {
                None => println!("no goal set"),
                Some(g) => {
                    for k in ["id", "status", "auto", "created", "updated", "blocked", "closed", "closed_by", "evidence"] {
                        if let Some(v) = g.get(k) {
                            println!("{}: {}", k, v);
                        }
                    }
                    for (label, items) in [("constraint", goal::constraints(&g)), ("accept", goal::acceptance(&g))] {
                        for i in items {
                            println!("{}: {}", label, i);
                        }
                    }
                    println!("\n{}", goal::objective(&g));
                }
            }
            Ok(0)
        }
        "set" => {
            let mut text = cli.text(1);
            if text == "-" {
                text.clear();
                std::io::stdin().read_to_string(&mut text).map_err(|e| e.to_string())?;
            }
            let replaced = goal::set(&st, &text, &cli.all("--constraint"), &cli.all("--accept"), cli.flag("--manual"))?;
            know_this_session(&st);
            if let Some(r) = replaced {
                println!("previous goal moved to history: {}", r);
            }
            println!("goal set ({})", if cli.flag("--manual") { "manual" } else { "autonomous" });
            Ok(0)
        }
        "done" => match goal::done(&st, cli.opt("--evidence"), cli.opt("--override"))? {
            goal::DoneVerdict::Accepted(e) => {
                println!("goal done. evidence: {}", e);
                let ib = inbox::scan(&st.root);
                if !ib.taken.is_empty() {
                    println!("note: taken handoffs not archived yet: {}. Archive each that this work handled: saipen handoff done <name> --result \"...\"", ib.taken.join(", "));
                }
                if !ib.pending.is_empty() {
                    println!("note: {} handoff(s) wait in {}/: {}", ib.pending.len(), inbox::INGEST, ib.pending.join(", "));
                }
                let all = task::load_all(&st);
                let open = task::order(&all);
                if !open.is_empty() {
                    println!("note: registered tasks not done: {}", open.iter().map(|t| format!("{} ({})", t.id(), t.status())).collect::<Vec<_>>().join(", "));
                }
                Ok(0)
            }
            goal::DoneVerdict::Refused(p) => {
                println!("REFUSED: the goal is not proven done");
                for x in p {
                    println!("- {}", x);
                }
                println!("fix and re-run `saipen check`, or close visibly with --override \"<reason>\"");
                Ok(3)
            }
        },
        "block" => {
            let why = cli.text(1);
            if why.trim().is_empty() {
                return Err(Fail::Usage("goal block needs the reason (what external dependency, who can resolve it)".into()));
            }
            goal::set_flag(&st, Some("blocked"), None, Some(&why))?;
            println!("goal blocked: {}", store::one_line(&why));
            Ok(0)
        }
        "pause" => {
            // The operator's stop: no session carries the goal, the tasks or
            // the inbox on its own any more.
            hook::withdraw(&st);
            match goal::load_goal(&st) {
                Some(g) if g.get("status") != Some("done") => {
                    goal::set_flag(&st, None, Some("off"), None)?;
                    println!("goal paused: autonomous continuation off until `saipen goal resume` or `cc`");
                }
                _ => println!("paused: no session carries the registered tasks or the inbox on its own until the next `cc`"),
            }
            Ok(0)
        }
        "resume" => {
            goal::set_flag(&st, Some("open"), Some("on"), None)?;
            know_this_session(&st);
            println!("goal open, autonomous continuation on");
            Ok(0)
        }
        other => Err(Fail::Usage(format!("unknown goal action '{}'", other))),
    }
}

fn task_cmd(cli: &Cli) -> Result<i32, Fail> {
    let st = need_store()?;
    let action = cli.pos.first().map(|s| s.as_str()).unwrap_or("list");
    let id = || cli.pos.get(1).map(|s| s.as_str()).ok_or_else(|| Fail::Usage(format!("task {} needs a task id", action)));
    // A refusal and a task that is not there alike: exit 3, nothing written.
    let outcome = |o: Result<task::Outcome, String>| match o {
        Ok(task::Outcome::Done(m)) => {
            println!("{}", m);
            0
        }
        Ok(task::Outcome::Refused(m)) | Err(m) => {
            println!("REFUSED: {}", m);
            3
        }
    };
    match action {
        "list" => {
            let all = task::load_all(&st);
            if cli.flag("--all") {
                for t in &all {
                    println!("{}", task::line(&all, t));
                }
            } else {
                // Every unfinished task: only the model's context is capped.
                let open = task::order(&all);
                if open.is_empty() {
                    println!("no unfinished tasks{}", if all.is_empty() { "" } else { " (--all lists the done ones)" });
                }
                for t in open {
                    println!("{}", task::line(&all, t));
                }
            }
            Ok(0)
        }
        "show" => {
            let all = task::load_all(&st);
            let t = match task::find(&all, id()?) {
                Ok(t) => t,
                Err(e) => return Ok(outcome(Err(e))),
            };
            println!("{}", task::line(&all, t));
            for a in t.doc.all("accept") {
                println!("accept: {}", a);
            }
            println!("file: {}\n\n{}", task::path(&st, t).display(), t.doc.body.trim());
            Ok(0)
        }
        "add" => {
            let body = match cli.opt("--do") {
                Some("-") => {
                    let mut s = String::new();
                    std::io::stdin().read_to_string(&mut s).map_err(|e| e.to_string())?;
                    s
                }
                Some(b) => b.to_string(),
                None => String::new(),
            };
            let _lock = st.lock()?;
            let new = task::New {
                title: &cli.text(1),
                body: &body,
                after: &cli.joined("--after").unwrap_or_default(),
                priority: cli.opt("--priority"),
                accept: cli.all("--accept"),
            };
            Ok(outcome(task::add(&st, new).map(|tid| task::Outcome::Done(format!("added {}", tid)))))
        }
        "start" => {
            let _lock = st.lock()?;
            Ok(outcome(task::change(&st, id()?, task::Change::Start { take_over: cli.flag("--take-over") })))
        }
        "note" | "block" => {
            let text = cli.text(2);
            if !text.chars().any(char::is_alphanumeric) {
                return Err(Fail::Usage(if action == "block" {
                    "task block needs the reason: what it waits for and who can resolve it".into()
                } else {
                    "task note needs the progress text".into()
                }));
            }
            let _lock = st.lock()?;
            let what = if action == "note" { task::Change::Note(&text) } else { task::Change::Block(&text) };
            Ok(outcome(task::change(&st, id()?, what)))
        }
        "done" => {
            let evidence = cli.opt("--evidence").filter(|e| !e.trim().is_empty());
            let Some(evidence) = evidence else {
                return Err(Fail::Usage("task done needs --evidence \"what shows it is done\"".into()));
            };
            let _lock = st.lock()?;
            let checks = if check::configured(&st).is_empty() && check::runs(&st).is_empty() {
                String::new()
            } else {
                let ev = goal::evidence(&st);
                match ev.problems.first() {
                    None => "checks pass on this tree".to_string(),
                    Some(p) => format!("checks not proven on this tree: {}", store::one_line(p)),
                }
            };
            Ok(outcome(task::change(&st, id()?, task::Change::Finish { evidence, checks })))
        }
        "set" => {
            let _lock = st.lock()?;
            let after = cli.joined("--after");
            let what = task::Change::Set {
                title: cli.opt("--title"),
                priority: cli.opt("--priority"),
                after: after.as_deref(),
                accept: cli.all("--accept"),
                reopen: cli.flag("--reopen"),
            };
            Ok(outcome(task::change(&st, id()?, what)))
        }
        other => Err(Fail::Usage(format!("unknown task action '{}'", other))),
    }
}

/// The inbox lives at the project root: the store's root, or here when the
/// project has no store (the convention works without SAIPEN).
fn handoff(cli: &Cli) -> Result<i32, Fail> {
    let root = Store::find(&cwd()).map(|s| s.root).unwrap_or_else(cwd);
    let name = || cli.pos.get(1).map(|s| s.as_str()).ok_or_else(|| Fail::Usage("handoff take|done|release needs a name".into()));
    match cli.pos.first().map(|s| s.as_str()).unwrap_or("list") {
        "list" => {
            let ib = inbox::scan(&root);
            if ib.is_empty() {
                println!("no handoffs in {}/", inbox::INGEST);
            }
            for n in &ib.pending {
                println!("waiting  {}/{}.md", inbox::INGEST, n);
            }
            for n in &ib.taken {
                println!("taken    {}/{}.taken.md", inbox::INGEST, n);
            }
            Ok(0)
        }
        "take" if cli.flag("--as-goal") => {
            let st = need_store()?;
            let _lock = st.lock()?;
            if let Some(g) = goal::load_goal(&st).filter(|g| goal::is_open(g) || g.get("status") == Some("blocked")) {
                if !cli.flag("--replace") {
                    println!(
                        "REFUSED: goal {} is open; a handoff does not replace it on its own. Finish or close it first, fold the handoff in without --as-goal, or add --replace if the operator said so.",
                        goal::id(&g)
                    );
                    return Ok(3);
                }
            }
            // A handoff already taken is adopted here: no goal is open, so the
            // session that took it is gone (crash, kill, closed window).
            let (s, path) = inbox::take(&root, name()?, true)?;
            let text = match store::read_text(&path) {
                Some(t) if !t.trim().is_empty() => t,
                _ => {
                    let _ = inbox::release(&root, &s);
                    return Err(Fail::Error(format!("{} is empty or unreadable; given back", path.display())));
                }
            };
            let origin = format!(
                "From handoff {}/{}.taken.md. When it is handled, archive it: saipen handoff done {} --result \"...\"",
                inbox::INGEST, s, s
            );
            if let Err(e) = goal::set(&st, &text, &[origin], &[], false) {
                let _ = inbox::release(&root, &s);
                return Err(Fail::Error(format!("could not record the goal ({}); handoff given back", e)));
            }
            know_this_session(&st);
            let gid = goal::load_goal(&st).map(|g| goal::id(&g)).unwrap_or_default();
            println!("handoff {} taken; it is now goal {} (verbatim, autonomous)", s, gid);
            Ok(0)
        }
        "take" => {
            // With a store, a claim lives inside a goal: otherwise nobody could
            // tell a live claim from one whose session died (`--as-goal` adopts those).
            if let Some(st) = Store::find(&cwd()) {
                if !goal::load_goal(&st).is_some_and(|g| goal::is_open(&g) || g.get("status") == Some("blocked")) {
                    println!("REFUSED: no goal is open here. Take it on with `saipen handoff take <name> --as-goal`: it becomes the goal and survives a crash.");
                    return Ok(3);
                }
            }
            let (s, path) = inbox::take(&root, name()?, false)?;
            println!("handoff {} taken: read {} and fold it into the current work", s, path.display());
            Ok(0)
        }
        "release" => {
            let s = inbox::release(&root, name()?)?;
            println!("handoff {} waits again in {}/", s, inbox::INGEST);
            Ok(0)
        }
        "done" => {
            let result = cli.opt("--result").ok_or_else(|| Fail::Usage("handoff done needs --result \"what was done, or why not\"".into()))?;
            match inbox::done(&root, name()?, result)? {
                inbox::Done::Archived(p) => println!("archived: {}", p.display()),
                inbox::Done::Already(p) => println!("already archived (an earlier or concurrent done): {}; this result was not added", p.display()),
            }
            Ok(0)
        }
        "send" => {
            let target = cli.pos.get(1).ok_or_else(|| Fail::Usage("handoff send needs the target project directory".into()))?;
            let mut text = cli.text(2);
            if text == "-" {
                text.clear();
                std::io::stdin().read_to_string(&mut text).map_err(|e| e.to_string())?;
            }
            let dest = inbox::send(std::path::Path::new(target), &text, cli.opt("--title"))?;
            println!("delivered: {}", dest.display());
            Ok(0)
        }
        other => Err(Fail::Usage(format!("unknown handoff action '{}'", other))),
    }
}

/// A goal set or resumed from an agent's shell: that session knows it and
/// carries the project's work, as after `cc`.
fn know_this_session(st: &store::Store) {
    if let (Some(g), Some(sid)) = (goal::load_goal(st), hook::env_session()) {
        hook::know(st, &goal::id(&g), &sid);
        hook::authorize(st, &goal::id(&g), &sid);
    }
}

/// `--goal ID` on a write: refused (exit 3, nothing written) when another
/// goal has replaced that one, so a late writer cannot touch its successor.
fn not_this_goal(st: &store::Store, cli: &Cli) -> Option<i32> {
    let want = cli.opt("--goal")?;
    let have = goal::load_goal(st).map(|g| goal::id(&g)).unwrap_or_default();
    if have == want {
        return None;
    }
    println!(
        "REFUSED: goal {} is no longer current (current: {}); nothing written. Read the brief before going on.",
        want,
        if have.is_empty() { "none" } else { &have }
    );
    Some(3)
}

const GITIGNORE: &str = "# machine-local SAIPEN files\n.lock\n.stop-guard\nchecks.log\nlast-check.log\nimport/\n.*.tmp\nsaid.jsonl\nsaid.jsonl.lock\n# the parked 8.x store: private, never published\nlegacy-8x/\n";
const CHECKS_TEMPLATE: &str = "# One verification command per line, run from the project root by `saipen check`.\n\
# `saipen goal done` requires each to pass on the current tree. Examples:\n\
# cargo test\n# python -m pytest -q\n# npm test\n";

fn init(cli: &Cli) -> Result<i32, Fail> {
    let root = cwd();
    let lay = store::layout(&root);
    if let store::Layout::Damaged(why) = &lay {
        println!("REFUSED: damaged SAIPEN store here: {}. Nothing was changed.", why);
        return Ok(3);
    }
    // A new store is canonical (.saipen/). Beside an 8.x .saipen/ it starts as
    // .saipen0/ until `saipen migrate` parks the 8.x store and renames it.
    let canonical = matches!(lay, store::Layout::Plain | store::Layout::Canonical | store::Layout::Parallel);
    let st = if canonical { Store::canonical(&root) } else { Store::at(&root) };
    // Neither name in the folder that holds the SAIPEN home is a project store.
    if store::is_user_home(&st.dir) || store::is_user_home(&root.join(store::DIR)) {
        println!(
            "REFUSED: {} holds the user's SAIPEN home (journal, style, installed binaries), not a project store. Run `saipen init` in a project folder.",
            root.display()
        );
        return Ok(3);
    }
    let fresh = !st.dir.is_dir();
    // The marker first: a .saipen/ without it reads as 8.x history. The rest
    // only where missing, so a run cut short is completed by the next one.
    if canonical && !st.path(store::MARKER).exists() {
        st.write(store::MARKER, &format!("{}\n", store::FORMAT))?;
    }
    if !st.path(".gitignore").exists() {
        st.write(".gitignore", GITIGNORE)?;
    }
    if !st.path(check::CHECKS).exists() {
        st.write(check::CHECKS, CHECKS_TEMPLATE)?;
    }
    std::fs::create_dir_all(st.path("memory")).map_err(|e| e.to_string())?;
    if fresh {
        println!("created {}", st.dir.display());
    } else {
        println!("{} already exists; nothing overwritten", st.dir.display());
    }
    if matches!(lay, store::Layout::Legacy | store::Layout::Both) {
        println!("an 8.x .saipen/ is here: untouched. `saipen migrate --apply` parks it inside the store and moves the store to .saipen/; `saipen import-legacy` brings its knowledge in as candidates");
        println!("8.x hooks (guard of 2026-12-15 or later) stand down here while .saipen0/ exists; rollback without losing memory: rename .saipen0/ to .saipen0-off/ (rename back to return)");
    }
    if cli.flag("--claude") {
        let exe = std::env::current_exe().map_err(|e| e.to_string())?;
        if exe.components().any(|c| c.as_os_str() == "target") {
            println!("warning: the hooks will name a cargo build output ({}); a rebuild replaces it, and on Windows a running hook blocks the rebuild. Copy the binary to a stable place (e.g. ~/.saipen0/bin/) and run init --claude from there.", exe.display());
        }
        let cmd = format!("\\\"{}\\\" hook claude", exe.display().to_string().replace('\\', "/"));
        let snippet = format!(
            "{{\n  \"hooks\": {{\n    \"SessionStart\": [{{\"hooks\": [{{\"type\": \"command\", \"command\": \"{c}\"}}]}}],\n    \"Stop\": [{{\"hooks\": [{{\"type\": \"command\", \"command\": \"{c}\"}}]}}],\n    \"UserPromptSubmit\": [{{\"hooks\": [{{\"type\": \"command\", \"command\": \"{c}\"}}]}}]\n  }}\n}}\n",
            c = cmd
        );
        let target = root.join(".claude").join("settings.local.json");
        if target.exists() {
            println!("{} exists; merge these hooks into it:\n{}", target.display(), snippet);
        } else {
            store::write_atomic(&target, &snippet).map_err(|e| e.to_string())?;
            println!("wrote Claude Code hooks to {}", target.display());
        }
    }
    Ok(0)
}

fn entry_json(e: &memory::Entry, score: Option<u32>, body: bool) -> String {
    let tags: Vec<String> = e.tags().iter().map(|t| json::esc(t)).collect();
    let mut s = format!(
        "{{\"id\":{},\"title\":{},\"kind\":{},\"status\":{},\"tags\":[{}],\"updated\":{}",
        json::esc(&e.id),
        json::esc(e.title()),
        json::esc(e.kind()),
        json::esc(e.status()),
        tags.join(","),
        json::esc(e.updated())
    );
    if let Some(sc) = score {
        s.push_str(&format!(",\"score\":{}", sc));
    }
    if body {
        s.push_str(&format!(",\"body\":{}", json::esc(e.doc.body.trim())));
    }
    s.push('}');
    s
}

fn snapshot_json(st: &Store) -> String {
    let jlist = |v: &[String]| v.iter().map(|x| json::esc(x)).collect::<Vec<_>>().join(",");
    let opt = |v: Option<&str>| v.map(json::esc).unwrap_or_else(|| "null".into());
    let current = goal::load_goal(st);
    let goal = match &current {
        None => "null".to_string(),
        Some(g) => format!(
            "{{\"id\":{},\"status\":{},\"auto\":{},\"created\":{},\"updated\":{},\"objective\":{},\"constraints\":[{}],\"acceptance\":[{}],\"blocked\":{},\"closed\":{},\"closed_by\":{},\"evidence\":{}}}",
            json::esc(&goal::id(g)),
            json::esc(g.get("status").unwrap_or("")),
            g.get("auto") != Some("off"),
            json::esc(g.get("created").unwrap_or("")),
            json::esc(g.get("updated").unwrap_or("")),
            json::esc(&goal::objective(g)),
            jlist(&goal::constraints(g)),
            jlist(&goal::acceptance(g)),
            opt(g.get("blocked")),
            opt(g.get("closed")),
            opt(goal::closed_by(g)),
            opt(g.get("evidence")),
        ),
    };
    let s = goal::load_state_of(st, current.as_ref());
    let list = |name: &str| jlist(&store::bullets(&store::section(&s.body, name)));
    let state = format!(
        "{{\"goal\":{},\"updated\":{},\"head\":{},\"next\":{},\"done\":[{}],\"notes\":[{}]}}",
        opt(s.get("goal")),
        json::esc(s.get("updated").unwrap_or("")),
        json::esc(s.get("head").unwrap_or("")),
        json::esc(&goal::next(&s)),
        list("Done"),
        list("Notes")
    );
    let mem: Vec<String> = memory::load_all(st).iter().map(|e| entry_json(e, None, false)).collect();
    let fp = check::fingerprint(&st.root);
    let tree = match &fp {
        Ok(f) => format!("{{\"fingerprint\":{},\"error\":null}}", json::esc(f)),
        Err(e) => format!("{{\"fingerprint\":null,\"error\":{}}}", json::esc(e)),
    };
    let runs = check::runs(st);
    let checks: Vec<String> = runs
        .iter()
        .rev()
        .take(20)
        .map(|r| {
            format!(
                "{{\"ts\":{},\"cmd\":{},\"exit\":{},\"ms\":{},\"fingerprint\":{},\"current\":{}}}",
                json::esc(&r.ts),
                json::esc(&r.cmd),
                r.exit,
                r.ms,
                json::esc(&r.fingerprint),
                fp.as_ref().map(|f| *f == r.fingerprint).unwrap_or(false)
            )
        })
        .collect();
    let ev = goal::evidence_at(st, &fp);
    let ib = inbox::scan(&st.root);
    let all = task::load_all(st);
    let tasks: Vec<String> = all
        .iter()
        .map(|t| {
            format!(
                "{{\"id\":{},\"title\":{},\"status\":{},\"priority\":{},\"after\":[{}],\"waiting_on\":[{}],\"accept\":[{}],\"progress\":{},\"blocked\":{},\"evidence\":{},\"session\":{},\"created\":{},\"updated\":{},\"closed\":{},\"body\":{}}}",
                json::esc(&t.id()),
                json::esc(t.get("title")),
                json::esc(t.status()),
                t.priority().map(|p| p.to_string()).unwrap_or_else(|| "null".into()),
                jlist(&t.after()),
                jlist(&task::waiting_on(&all, t)),
                jlist(&t.doc.all("accept")),
                opt(t.doc.get("progress")),
                opt(t.doc.get("blocked")),
                opt(t.doc.get("evidence")),
                opt(t.doc.get("session")),
                json::esc(t.get("created")),
                json::esc(t.get("updated")),
                opt(t.doc.get("closed")),
                json::esc(t.doc.body.trim())
            )
        })
        .collect();
    let order: Vec<String> = task::order(&all).iter().map(|t| t.id()).collect();
    let style = match brief::profile(st) {
        None => "null".to_string(),
        Some(pr) => format!(
            "{{\"sources\":[{}],\"implementation\":{},\"communication\":{},\"personality\":{},\"principles\":[{}],\"reply_language\":{},\"max_lines\":{},\"voice\":{},\"warnings\":[{}]}}",
            jlist(&pr.sources),
            json::esc(pr.get("implementation").unwrap_or("default")),
            json::esc(pr.get("communication").unwrap_or("normal")),
            json::esc(pr.get("personality").unwrap_or("none")),
            jlist(&pr.principles()),
            opt(pr.get("reply_language").filter(|l| !l.is_empty() && *l != "auto")),
            pr.get("max_lines").and_then(|n| n.parse::<u32>().ok()).map(|n| n.to_string()).unwrap_or_else(|| "null".into()),
            !pr.voice.is_empty(),
            jlist(&pr.warnings)
        ),
    };
    format!(
        "{{\"schema\":\"saipen.v1\",\"version\":{},\"present\":true,\"root\":{},\"store\":{},\"layout\":{},\"goal\":{},\"checkpoint\":{},\"memory\":[{}],\"tree\":{},\"checks_configured\":[{}],\"checks_recent\":[{}],\"evidence\":{{\"proof\":[{}],\"problems\":[{}]}},\"inbox\":{{\"pending\":[{}],\"taken\":[{}]}},\"tasks\":[{}],\"task_order\":[{}],\"style\":{}}}",
        json::esc(env!("CARGO_PKG_VERSION")),
        json::esc(&st.root.display().to_string()),
        json::esc(&st.dir.display().to_string()),
        json::esc(store::layout(&st.root).name()),
        goal,
        state,
        mem.join(","),
        tree,
        jlist(&check::configured(st)),
        checks.join(","),
        jlist(&ev.proof),
        jlist(&ev.problems),
        jlist(&ib.pending),
        jlist(&ib.taken),
        tasks.join(","),
        jlist(&order),
        style
    )
}
