<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/saipen-wordmark-dark.png">
  <img src="assets/saipen-wordmark-light.png" alt="SAIPEN" width="480">
</picture>

# AI does the thinking. SAIPEN remembers.

**A small, local memory and continuity toolkit for AI coding agents.**

[![Rust](https://img.shields.io/badge/Rust-1.89%2B-D4B86A?style=flat-square&logo=rust&logoColor=white)](Cargo.toml) [![dependencies](https://img.shields.io/badge/dependencies-0-D4B86A?style=flat-square)](Cargo.lock) [![license](https://img.shields.io/badge/license-MIT-D4B86A?style=flat-square)](LICENSE)

### 🌍 Read in your language

**English** · [Eesti](docs/readme/et.md) · [Русский](docs/readme/ru.md) · [Дедовский](docs/readme/ru-ded.md) · [Українська](docs/readme/uk.md) · [日本語](docs/readme/ja.md) · [简体中文](docs/readme/zh-Hans.md) · [繁體中文](docs/readme/zh-Hant.md) · [Español](docs/readme/es.md) · [Français](docs/readme/fr.md) · [Deutsch](docs/readme/de.md) · [Português (Brasil)](docs/readme/pt-BR.md) · [Italiano](docs/readme/it.md) · [한국어](docs/readme/ko.md) · [العربية](docs/readme/ar.md) · [हिन्दी](docs/readme/hi.md) · [Türkçe](docs/readme/tr.md) · [Polski](docs/readme/pl.md) · [Bahasa Indonesia](docs/readme/id.md) · [Tiếng Việt](docs/readme/vi.md) · [Nederlands](docs/readme/nl.md)

[Quick start](#quick-start) · [How it works](#how-it-works) · [Claude Code & other hosts](#connect-your-agent) · [Technical reference](README.reference.md)
</div>

---

Ever reopened an AI coding session and discovered that your agent forgot the goal, the constraints, or what it was doing? Or watched it announce “done” when the tests hadn't run on the current code?

**SAIPEN helps your agent pick up where it left off.** No new AI model, database, or background service. Just a small Rust CLI and readable Markdown in your project.

## How it works

| Problem | What SAIPEN keeps |
| --- | --- |
| The agent forgets the assignment | Your original goal and acceptance criteria |
| A session ends or the context is compacted | A checkpoint: what is done and what comes next |
| Useful lessons get lost | Searchable project memory, recalled when needed |
| The agent says “done” too early | Check results tied to the current file tree |

**You set the goal. The agent chooses how to work. SAIPEN keeps the thread.**

## Quick start

You need [Rust 1.89 or newer](https://rustup.rs/) and Git. Install the CLI from source:

```sh
git clone https://github.com/vacterro/saipen.git
cd saipen
cargo install --path . --locked
```

> [!NOTE]
> **Windows:** Rust's default toolchain links with the Visual Studio C++ Build Tools. Without them `cargo install` stops with `linker link.exe not found`. Install the Build Tools (the "Desktop development with C++" workload), or use Rust's self-contained GNU toolchain instead:
> `rustup toolchain install stable-x86_64-pc-windows-gnu --profile minimal` and then `cargo +stable-x86_64-pc-windows-gnu install --path . --locked`

In your own project directory (replace the example goal with your own):

```sh
saipen init
saipen goal set "Improve the parser" --accept "all fixtures pass"
```

After installing, switch to your own project before running `saipen init`. If you already have another SAIPEN generation on your PATH, use the exact new executable path instead.

Put your project's real check commands in `.saipen/checks`, one per line (for example `cargo test` in a Rust project). Then run:

```sh
saipen check
saipen goal done
saipen
```

`goal done` normally requires current-tree evidence. A failed, stale, or invalid check is not a pass. The [technical reference](README.reference.md#use) explains the ad-hoc checks, explicit evidence and override exceptions.

## Connect your agent

**Claude Code:** from a stable installed binary, run `saipen init --claude` in the project. In chat, type `cc <your task>` to capture a goal, or just `cc` to resume after restarting or clearing the session. SAIPEN's hooks provide the brief and encourage continued progress within the active host session.

**Codex, OpenCode, Gemini and other hosts:** run `saipen` at session start and provide its output to the model. For programmatic integration, use `saipen json` ([schema and interface](docs/INTERFACE.md)).

**Working with other agents:** send and claim Markdown handoffs through `audit/ingest/`. See the [handoff guide](docs/HANDOFF.md).

## Your project stays yours

The goal, checkpoint and memory are readable files under `.saipen/`. SAIPEN stores check results there as well. It is not a model or a background worker; work stops when the host session ends. Checks only prove what their commands actually tested. Project memory does not guarantee that the model will interpret every requirement correctly.

## Why a new 0.0.1?

This is a new, intentionally small Rust generation, not a downgrade of 8.x. No external Rust dependencies, no mandatory phases or crews. The previous generation is [archived](https://github.com/vacterro/saipen/tree/archive/saipen-8.1.3-public). Its `.saipen/` stays untouched until you run `saipen migrate`, which parks it inside the new store. Read the [migration guide](docs/MIGRATION.md) before switching an existing installation.

To disable 0.x without losing knowledge, rename `.saipen/` to `.saipen-off/`. **Do not delete your memory.**

## See the evidence, not just the promises

The [benchmark](docs/BENCHMARK.md) documents startup, hooks, concurrency and a small interrupted-session pilot, including limitations. This is early-stage software, not a guarantee of better results for every task or model.

## Explore, contribute, make it better

[Technical reference (EN)](README.reference.md) · [Interface (EN)](docs/INTERFACE.md) · [Handoffs (EN)](docs/HANDOFF.md) · [Benchmark (EN)](docs/BENCHMARK.md) · [Migration (EN)](docs/MIGRATION.md) · [Issues](https://github.com/vacterro/saipen/issues)

Bug reports, reproducible examples and translation corrections are welcome. Localized pages are friendly introductory guides; the English technical reference is the detailed behavioral specification. Translations are AI-assisted and welcome native-speaker review.

<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/saipen-emblem-dark.png">
  <img src="assets/saipen-emblem-light.png" alt="SAIPEN emblem" width="120">
</picture>

*Keep the goal. Keep the progress. Keep going.*

[MIT License](LICENSE)
</div>
