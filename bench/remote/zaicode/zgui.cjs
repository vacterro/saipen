// Drives the packaged ZAICODE desktop app (its real window, not the
// app-server alone) through one or more sessions in a SAIPEN project, the way
// an operator does: open the project, start a new session (the sidebar's "New
// task"), type a message into the composer, press send. Uses Playwright's
// Electron support over CDP, as ZAICODE's own packaged-UI checks do
// (packages/desktop/scripts/verify-*.cjs), with a disposable profile so nothing
// of a real ZAICODE profile is touched.
//
//   node zgui.cjs --exe <ZAICODE.exe> --proj <project> --out <dir> --cli <zcode.cjs> --saipen <saipen.exe>
//     [--root C:\saipen-test\zlive] [--node <node.exe>]
//     [--sessions cc,cc] [--minutes 40] [--label g] [--playwright <dir>] [--debug]
//
// Before the app starts, the profile gets the relay of <root>\provider_config.json
// as its only provider (<profile>\.zaicode\v2\config.json, where the desktop reads
// providers) and the project's workspace hooks are trusted for it with
// ZAICODE's own `hooks trust review/grant`, as in stage A. A "Startup
// preparation failed" screen is met as the app tells an operator to: exit and
// reopen, once, recorded in `launches`. Each entry of --sessions is one session
// with that message (the first in the window's first session); it ends when its
// turn has completed and SAIPEN's tasks have not changed for a minute, or at the
// time limit. The desktop keeps no hook rows, so each session's hooks are read
// from what its runtime did: the hook contexts in the model's input and
// turn.completed in its log. Writes <out>/gui.json, screenshots and page text.
"use strict";
const { execFileSync, spawnSync } = require("node:child_process");
const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");

function option(name, fallback) {
  const at = process.argv.indexOf(name);
  return at >= 0 ? process.argv[at + 1] : fallback;
}
const exe = option("--exe");
const proj = option("--proj");
const out = option("--out");
const cli = option("--cli");
const root = option("--root", "C:\\saipen-test\\zlive");
const node = option("--node", "C:\\saipen-test\\node\\node-v24.14.0-win-x64\\node.exe");
// the binary under test, the one the project's hooks run: a default would read the store with another one
const saipen = option("--saipen");
if (!saipen) {
  console.error("zgui: --saipen <saipen.exe> is required");
  process.exit(2);
}
const sessions = option("--sessions", "cc").split(",");
const minutes = Number(option("--minutes", "40"));
const label = option("--label", "g");
if (process.argv.includes("--debug")) process.env.DEBUG = "pw:browser*";
const { _electron } = require(option("--playwright", path.join(__dirname, "node_modules", "playwright-core")));

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const sha256 = (file) => crypto.createHash("sha256").update(fs.readFileSync(file)).digest("hex");
fs.mkdirSync(out, { recursive: true });
const profile = path.join(root, `gui-${label}`);
fs.rmSync(profile, { recursive: true, force: true });
fs.mkdirSync(profile, { recursive: true });

function profileEnv() {
  const env = {
    ...process.env,
    ZCODE_DESKTOP_APPLICATION_NAME: `ZAICODE scenario Z ${label}`,
    ZCODE_DESKTOP_HOME_DIR: profile,
    ZCODE_DESKTOP_USER_DATA_DIR: profile,
    ZCODE_DESKTOP_SESSION_DATA_DIR: path.join(profile, "session"),
    ZCODE_DATA_BASE_DIR: profile,
    ZCODE_HOME: path.join(profile, ".zcode"),
    HOME: profile,
    USERPROFILE: profile,
    APPDATA: path.join(profile, "AppData", "Roaming"),
    LOCALAPPDATA: path.join(profile, "AppData", "Local"),
    ZCODE_PERSONAL_PROVIDER_CONFIG_FILE: path.join(root, "provider_config.json"),
    ZCODE_ZAICODE_MODE: "1",
    ZAICODE_CUSTOMIZATION_DIR: path.join(profile, "customization"),
    ZAICODE_UPDATES: "off",
  };
  delete env.TZ; // an inherited TZ makes the packaged app relaunch itself once
  for (const key of Object.keys(env)) {
    if (/^(CLAUDE|CODEX|ANTHROPIC|OPENAI|GEMINI|GOOGLE_API|AI_AGENT|ELECTRON_RUN_AS_NODE|SAIPEN_)/i.test(key)) delete env[key];
  }
  return env;
}
const env = profileEnv();

// The desktop reads its providers from <home>/.zaicode/v2/config.json (as ZAICODE's
// own GUI gates write it); the relay and model come from the CLI's provider file.
function desktopProvider() {
  const pc = JSON.parse(fs.readFileSync(path.join(root, "provider_config.json"), "utf8").replace(/^\uFEFF/, "")).config;
  const model = pc.defaultModelSelection.modelId;
  const baseURL = pc.providerConfigRules.providerRules[0].config.api.baseUrl;
  const config = {
    provider: {
      relay: {
        id: "relay", name: "relay", kind: "openai-compatible", apiFormat: "openai-chat-completions",
        apiKeyRequired: false, source: "custom", enabled: true,
        options: { baseURL, apiKey: "the-relay-adds-the-key" },
        models: {
          [model]: {
            id: model, name: model, attachment: false, tool_call: true,
            limit: { context: 1000000, output: 32768 },
            modalities: { input: ["text"], output: ["text"] },
            kinds: ["openai-compatible"], defaultKind: "openai-compatible",
          },
        },
      },
    },
  };
  const dir = path.join(profile, ".zaicode", "v2");
  fs.mkdirSync(dir, { recursive: true });
  fs.writeFileSync(path.join(dir, "config.json"), JSON.stringify(config, null, 2));
  return { baseURL, model };
}

function trust() {
  const run = (...args) => {
    const p = spawnSync(node, [cli, "hooks", "trust", ...args, "--json"], { cwd: proj, env, encoding: "utf8", timeout: 180_000 });
    try {
      return JSON.parse(p.stdout);
    } catch {
      return { exit: p.status, stdout: String(p.stdout).slice(-400), stderr: String(p.stderr).slice(-400) };
    }
  };
  const review = run("review", "--workspace", proj);
  const grant = review.bundleDigest ? run("grant", "--workspace", proj, "--all-current", "--bundle-digest", review.bundleDigest) : null;
  return { review: review.reasonCode ?? review, grant: grant?.reasonCode ?? grant, items: grant?.items?.length ?? 0 };
}

function saipenJson() {
  try {
    return JSON.parse(execFileSync(saipen, ["json"], { cwd: proj, encoding: "utf8", timeout: 60_000, windowsHide: true }));
  } catch {
    return null;
  }
}

function dbFile() {
  for (const c of [path.join(profile, ".zaicode", "cli", "db", "db.sqlite"), path.join(profile, ".zcode", "cli", "db", "db.sqlite")]) {
    if (fs.existsSync(c)) return c;
  }
  const stack = [profile];
  while (stack.length) {
    const d = stack.pop();
    for (const e of fs.readdirSync(d, { withFileTypes: true })) {
      const p = path.join(d, e.name);
      if (e.isDirectory()) stack.push(p);
      else if (e.name === "db.sqlite") return p;
    }
  }
  return null;
}

// The session ids the profile's database knows (recorded for the verdict).
function dbSessions() {
  const file = dbFile();
  if (!file) return { file: null, sessions: [] };
  const { DatabaseSync } = require("node:sqlite");
  const db = new DatabaseSync(file, { readOnly: true });
  const ids = new Set();
  try {
    for (const { name } of db.prepare("select name from sqlite_master where type = 'table'").all()) {
      let rows;
      try {
        rows = db.prepare(`select * from "${name}"`).all();
      } catch {
        continue;
      }
      for (const row of rows) for (const v of Object.values(row)) if (typeof v === "string" && /^sess_[0-9a-f-]{36}$/.test(v)) ids.add(v);
    }
  } finally {
    db.close();
  }
  return { file, sessions: [...ids] };
}

// The desktop keeps no hook rows; what its runtime did is in two places of the profile:
// the model's input (each hook's additional context is a reminder naming its event, and a
// Stop that blocks adds one) and the log (turn.completed when a Stop lets the turn end).
const rolloutDir = path.join(profile, ".zcode", "cli", "rollout");
const logDir = path.join(profile, ".zcode", "cli", "log");

function rollouts() {
  try {
    return Object.fromEntries(fs.readdirSync(rolloutDir).filter((f) => /^model-io-sess_[0-9a-f-]+\.jsonl$/.test(f))
      .map((f) => [f.slice("model-io-".length, -".jsonl".length), fs.statSync(path.join(rolloutDir, f)).mtimeMs]));
  } catch {
    return {};
  }
}

// The session a message went to: the one whose model input changed after it was sent.
function sessionSince(snapshot, t0) {
  const now = rollouts();
  const moved = Object.entries(now).filter(([id, m]) => m >= t0 && m !== snapshot[id]).sort((a, b) => b[1] - a[1]);
  return moved.length ? moved[0][0] : null;
}

function turnsCompleted(session, t0) {
  let n = 0;
  try {
    for (const f of fs.readdirSync(logDir).filter((f) => f.endsWith(".jsonl"))) {
      for (const line of fs.readFileSync(path.join(logDir, f), "utf8").split("\n")) {
        if (!line.includes('"turn.completed"') || !line.includes(session)) continue;
        try {
          const r = JSON.parse(line);
          if (r.event === "turn.completed" && r.sessionId === session && Date.parse(r.timestamp) >= t0) n++;
        } catch {}
      }
    }
  } catch {}
  return n;
}

const msgText = (m) => (typeof m?.content === "string" ? m.content
  : Array.isArray(m?.content) ? m.content.map((x) => (typeof x === "string" ? x : x?.text ?? "")).join(" ") : "");

function turnHooks(session, text, t0) {
  let rows = [];
  try {
    rows = fs.readFileSync(path.join(rolloutDir, `model-io-${session}.jsonl`), "utf8").split("\n").filter((l) => l.trim()).map((l) => JSON.parse(l));
  } catch {}
  const msgs = rows[rows.length - 1]?.request?.messages ?? [];
  let at = -1;
  for (let i = msgs.length - 1; i >= 0; i--) {
    if (msgs[i].role === "user" && msgText(msgs[i]).trim() === text) {
      at = i;
      break;
    }
  }
  const hooks = [];
  if (at >= 0) {
    let from = at - 1;
    while (from >= 0 && msgs[from].role === "user" && /hook additional context/.test(msgText(msgs[from]))) from--;
    for (let i = from + 1; i < at; i++) {
      const m = msgText(msgs[i]).match(/(SessionStart|UserPromptSubmit) hook additional context/);
      if (m) hooks.push([m[1], "success"]);
    }
    for (let i = at + 1; i < msgs.length; i++) {
      if (msgs[i].role === "user" && /Stop hook additional context/.test(msgText(msgs[i]))) hooks.push(["Stop", "blocked"]);
    }
  }
  const turns = turnsCompleted(session, t0);
  if (at >= 0 && turns > 0) hooks.push(["Stop", "success"]);
  return { hooks, model_requests: rows.length, turns_completed: turns };
}

async function mainWindow(app) {
  const deadline = Date.now() + 180_000;
  for (;;) {
    const page = app.windows().find((w) => !w.isClosed() && w.url().includes("/out/renderer/index.html"));
    if (page) return page;
    if (Date.now() > deadline) throw new Error("the packaged app opened no main window");
    await sleep(500);
  }
}

async function newSession(page) {
  // the sidebar's "New task" (task-new-button) is what an operator clicks; Ctrl+N opens the palette
  for (const selector of ['[data-testid="task-new-button"]', '[data-testid="conversation-new-task"]', '[data-testid="v4-new-session"]', '[data-testid="v4-session-new"]', '[data-testid="v4-new-task"]',
    'button:has-text("New session")', 'button:has-text("New task")']) {
    const target = page.locator(selector).first();
    if ((await target.count()) === 0) continue;
    await target.click({ timeout: 10_000 }).catch(() => undefined);
    await sleep(2_500);
    if ((await page.locator('[data-testid="v4-composer"]').count()) > 0) return selector;
  }
  return null; // zverify then fails G2: it must be another session than G1
}

async function send(page, text) {
  const input = page.locator('[data-testid="v4-composer-input"], [data-testid="v4-composer"] textarea, [data-testid="v4-composer"] [contenteditable="true"]').first();
  if ((await input.count()) === 0) return "no composer input";
  await input.click({ timeout: 15_000 });
  await input.fill(text, { timeout: 15_000 });
  await sleep(300);
  await page.locator('[data-testid="v4-composer-send"]').first().click({ timeout: 15_000 });
  // Sent means the composer took it: the input empties. A click it ignored is not a send.
  for (let i = 0; i < 30; i++) {
    await sleep(500);
    const left = await input.evaluate((el) => ("value" in el ? el.value : el.innerText) ?? "").catch(() => "");
    if (!left.trim()) return "sent";
  }
  return "not sent: the composer still holds the text";
}

const fingerprint = (j) => JSON.stringify((j?.tasks ?? []).map((t) => [t.id, t.status, t.updated])) + (j?.tree?.fingerprint ?? "");

(async () => {
  const result = { exe, exe_sha256: sha256(exe), project: proj, profile, started: new Date().toISOString(), provider: desktopProvider(), trust: trust(), sessions: [] };
  // Starts the app and waits for its window. A "Startup preparation failed" screen is
  // met the way the app tells an operator to: exit and reopen, once; each launch is
  // recorded and zverify judges a reopen on its own.
  const open = async () => {
    const a = await _electron.launch({
      executablePath: exe,
      args: [`--user-data-dir=${profile}`, "--open-workspace", proj, "--disable-renderer-backgrounding", "--disable-background-timer-throttling"],
      env,
      cwd: profile,
      timeout: 300_000,
    });
    const p = await mainWindow(a);
    await p.waitForFunction(() => document.body.innerText.trim().length > 100 && !document.body.innerText.includes("will open when preparation finishes"), null, { timeout: 180_000 });
    return { a, p };
  };
  let app;
  let page;
  result.launches = [];
  try {
    for (let n = 1; n <= 2; n++) {
      ({ a: app, p: page } = await open());
      const body = await page.evaluate(() => document.body.innerText);
      const failed = body.includes("Startup preparation failed") || body.includes("Diagnostic ID:");
      result.launches.push(failed ? `startup preparation failed: ${body.replace(/\s+/g, " ").slice(0, 300)}` : "ready");
      if (!failed) break;
      await page.screenshot({ path: path.join(out, `gui-0-failed-${n}.png`) });
      if (n === 2) break;
      await app.close().catch(() => undefined);
      await sleep(5_000);
    }
  } catch (e) {
    result.error = `launch: ${String(e?.message ?? e).slice(0, 3000)}`;
    await app?.close().catch(() => undefined);
    fs.writeFileSync(path.join(out, "gui.json"), JSON.stringify(result, null, 1));
    console.log(JSON.stringify({ error: result.error.slice(0, 300) }));
    process.exit(1);
  }
  const pid = app.process().pid;
  try {
    await page.screenshot({ path: path.join(out, "gui-0-open.png") });
    for (const [i, text] of sessions.entries()) {
      const s = { message: text, opened: i === 0 ? "the window's first session" : await newSession(page), t0: Date.now() };
      const snapshot = rollouts();
      s.sent = await send(page, text);
      await page.screenshot({ path: path.join(out, `gui-${i + 1}-sent.png`) });
      let last = fingerprint(saipenJson());
      let changed = Date.now();
      const deadline = Date.now() + minutes * 60_000;
      for (;;) {
        await sleep(10_000);
        const now = fingerprint(saipenJson());
        if (now !== last) {
          last = now;
          changed = Date.now();
        }
        s.session = s.session ?? sessionSince(snapshot, s.t0);
        if (s.session && turnsCompleted(s.session, s.t0) > 0 && Date.now() - changed > 60_000) break;
        if (!s.session && Date.now() - changed > 240_000) {
          s.ended_by = "no change for 4 minutes and no model request";
          break;
        }
        if (Date.now() > deadline) {
          s.timeout = true;
          break;
        }
      }
      Object.assign(s, s.session ? turnHooks(s.session, text, s.t0) : { hooks: [] });
      s.hook_sessions = s.session ? [s.session] : [];
      s.seconds = Math.round((Date.now() - s.t0) / 1000);
      const j = saipenJson();
      s.tree = j?.tree?.fingerprint ?? null;
      s.tasks = (j?.tasks ?? []).map((t) => [t.id, t.status, t.session ?? null]);
      await page.screenshot({ path: path.join(out, `gui-${i + 1}-end.png`) });
      fs.writeFileSync(path.join(out, `gui-${i + 1}-page.txt`), await page.evaluate(() => document.body.innerText));
      result.sessions.push(s);
    }
    const l = dbSessions();
    result.db = l.file;
    result.db_sessions = l.sessions;
  } catch (e) {
    result.error = String(e?.stack ?? e).slice(0, 1500);
  } finally {
    await app.close().catch(() => undefined);
    try {
      execFileSync("taskkill.exe", ["/PID", String(pid), "/T", "/F"], { stdio: "ignore", windowsHide: true });
    } catch {
      // already gone
    }
    result.ended = new Date().toISOString();
    fs.writeFileSync(path.join(out, "gui.json"), JSON.stringify(result, null, 1));
    console.log(JSON.stringify({ error: result.error ?? null, sessions: result.sessions.map((s) => ({ sent: s.sent, hooks: s.hooks, seconds: s.seconds, timeout: !!s.timeout })) }));
  }
})();
