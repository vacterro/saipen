<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../../assets/saipen-wordmark-dark.png">
  <img src="../../assets/saipen-wordmark-light.png" alt="SAIPEN" width="480">
</picture>

# Die KI denkt. SAIPEN erinnert sich.

[![Rust](https://img.shields.io/badge/Rust-1.89%2B-D4B86A?style=flat-square&logo=rust&logoColor=white)](../../Cargo.toml) [![dependencies](https://img.shields.io/badge/dependencies-0-D4B86A?style=flat-square)](../../Cargo.lock) [![license](https://img.shields.io/badge/license-MIT-D4B86A?style=flat-square)](../../LICENSE)

[English](../../README.md) · [Eesti](../../docs/readme/et.md) · [Русский](../../docs/readme/ru.md) · [Дедовский](../../docs/readme/ru-ded.md) · [Українська](../../docs/readme/uk.md) · [日本語](../../docs/readme/ja.md) · [简体中文](../../docs/readme/zh-Hans.md) · [繁體中文](../../docs/readme/zh-Hant.md) · [Español](../../docs/readme/es.md) · [Français](../../docs/readme/fr.md) · **Deutsch** · [Português (Brasil)](../../docs/readme/pt-BR.md) · [Italiano](../../docs/readme/it.md) · [한국어](../../docs/readme/ko.md) · [العربية](../../docs/readme/ar.md) · [हिन्दी](../../docs/readme/hi.md) · [Türkçe](../../docs/readme/tr.md) · [Polski](../../docs/readme/pl.md) · [Bahasa Indonesia](../../docs/readme/id.md) · [Tiếng Việt](../../docs/readme/vi.md) · [Nederlands](../../docs/readme/nl.md)
</div>

---

Vergisst dein Coding-Agent nach einem Neustart die Anforderungen? SAIPEN speichert Ziel, Fortschritt und Prüfergebnisse im Projekt, damit die nächste Sitzung weiterarbeiten kann.

## Was macht SAIPEN?

Es bewahrt das ursprüngliche Ziel, den Wiedereinstiegspunkt und wiederverwendbares Wissen. Prüfergebnisse werden an einen Fingerabdruck des Dateibaums gebunden; alte Testerfolge beweisen nicht die Korrektheit neuer Änderungen.

## Erste Schritte

Installiere Rust 1.89 oder neuer. Die ersten drei Befehle laden SAIPEN herunter und installieren es. Wechsle anschließend in dein Projekt. Trage echte Prüfbefehle in `.saipen0/checks` ein, einen pro Zeile.

```sh
git clone https://github.com/vacterro/saipen.git
cd saipen
cargo install --path . --locked
```

> [!NOTE]
> **Windows:** Die Standard-Toolchain von Rust linkt mit den Visual Studio C++ Build Tools. Ohne sie bricht `cargo install` mit `linker link.exe not found` ab. Installiere die Build Tools (die Workload „Desktop development with C++“) oder nutze stattdessen Rusts eigenständige GNU-Toolchain:
> `rustup toolchain install stable-x86_64-pc-windows-gnu --profile minimal` und danach `cargo +stable-x86_64-pc-windows-gnu install --path . --locked`

Im eigenen Projektverzeichnis (ersetze das Beispielziel durch dein eigenes):

```sh
saipen init
saipen goal set "Improve the parser" --accept "all fixtures pass"
```

```sh
saipen check
saipen goal done
saipen
```

In Claude Code: `saipen init --claude` aus einer stabilen Installation ausführen. Im Chat `cc <Aufgabe>` eingeben, zum Fortsetzen `cc`. Anderen Agenten zu Sitzungsbeginn die Ausgabe von `saipen` bereitstellen.

## Gut zu wissen

SAIPEN ist weder ein Modell noch ein Hintergrundagent. Mit dem Sitzungsende endet die Arbeit. Prüfungen belegen nur, was tatsächlich geprüft wurde. 0.0.1 ist eine neue Generation und lässt `.saipen/` unverändert. Zum Abschalten `.saipen0/` in `.saipen0-off/` umbenennen, nicht löschen.

## Mehr erfahren

[Technical reference (EN)](../../README.reference.md) · [Interface (EN)](../../docs/INTERFACE.md) · [Handoffs (EN)](../../docs/HANDOFF.md) · [Benchmark (EN)](../../docs/BENCHMARK.md) · [Migration (EN)](../../docs/MIGRATION.md) · [Issues](https://github.com/vacterro/saipen/issues)

[MIT](../../LICENSE) · [English technical reference / Translation feedback](../../README.reference.md)
