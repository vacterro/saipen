<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../../assets/saipen-wordmark-dark.png">
  <img src="../../assets/saipen-wordmark-light.png" alt="SAIPEN" width="480">
</picture>

# L’IA pensa. SAIPEN ricorda.

[![Rust](https://img.shields.io/badge/Rust-1.89%2B-D4B86A?style=flat-square&logo=rust&logoColor=white)](../../Cargo.toml) [![dependencies](https://img.shields.io/badge/dependencies-0-D4B86A?style=flat-square)](../../Cargo.lock) [![license](https://img.shields.io/badge/license-MIT-D4B86A?style=flat-square)](../../LICENSE)

[English](../../README.md) · [Eesti](../../docs/readme/et.md) · [Русский](../../docs/readme/ru.md) · [Дедовский](../../docs/readme/ru-ded.md) · [Українська](../../docs/readme/uk.md) · [日本語](../../docs/readme/ja.md) · [简体中文](../../docs/readme/zh-Hans.md) · [繁體中文](../../docs/readme/zh-Hant.md) · [Español](../../docs/readme/es.md) · [Français](../../docs/readme/fr.md) · [Deutsch](../../docs/readme/de.md) · [Português (Brasil)](../../docs/readme/pt-BR.md) · **Italiano** · [한국어](../../docs/readme/ko.md) · [العربية](../../docs/readme/ar.md) · [हिन्दी](../../docs/readme/hi.md) · [Türkçe](../../docs/readme/tr.md) · [Polski](../../docs/readme/pl.md) · [Bahasa Indonesia](../../docs/readme/id.md) · [Tiếng Việt](../../docs/readme/vi.md) · [Nederlands](../../docs/readme/nl.md)
</div>

---

Il tuo agente di codice dimentica i requisiti dopo un riavvio? SAIPEN conserva obiettivo, avanzamento e risultati delle verifiche nel progetto, così la sessione successiva può riprendere il lavoro.

## Cosa fa?

Conserva l’obiettivo originale, il punto di ripresa e le conoscenze riutilizzabili. Collega le verifiche a un’impronta dell’albero dei file: un vecchio test riuscito non dimostra che il nuovo codice sia corretto.

## Per iniziare

Installa Rust 1.89 o successivo. I primi tre comandi scaricano e installano SAIPEN; poi entra nel tuo progetto. Aggiungi i comandi di verifica reali a `.saipen0/checks`, uno per riga.

```sh
git clone https://github.com/vacterro/saipen.git
cd saipen
cargo install --path . --locked
```

> [!NOTE]
> **Windows:** La toolchain predefinita di Rust esegue il linking con Visual Studio C++ Build Tools. Senza di esse, `cargo install` si ferma con `linker link.exe not found`. Installa le Build Tools (il carico di lavoro «Desktop development with C++») oppure usa invece la toolchain GNU autonoma di Rust:
> `rustup toolchain install stable-x86_64-pc-windows-gnu --profile minimal` e poi `cargo +stable-x86_64-pc-windows-gnu install --path . --locked`

Nella cartella del tuo progetto (sostituisci l’obiettivo di esempio con il tuo):

```sh
saipen init
saipen goal set "Improve the parser" --accept "all fixtures pass"
```

```sh
saipen check
saipen goal done
saipen
```

In Claude Code esegui `saipen init --claude` da un’installazione stabile. Scrivi `cc <attività>` in chat oppure `cc` per riprendere. Per gli altri agenti, fornisci l’output di `saipen` all’inizio della sessione.

## Da sapere

SAIPEN non è un modello né un agente in background. Il lavoro si ferma alla chiusura della sessione. Le verifiche provano solo ciò che controllano realmente. 0.0.1 è una nuova generazione e non modifica `.saipen/`. Per disattivarla, rinomina `.saipen0/` in `.saipen0-off/` senza cancellare la memoria.

## Approfondimenti

[Technical reference (EN)](../../README.reference.md) · [Interface (EN)](../../docs/INTERFACE.md) · [Handoffs (EN)](../../docs/HANDOFF.md) · [Benchmark (EN)](../../docs/BENCHMARK.md) · [Migration (EN)](../../docs/MIGRATION.md) · [Issues](https://github.com/vacterro/saipen/issues)

[MIT](../../LICENSE) · [English technical reference / Translation feedback](../../README.reference.md)
