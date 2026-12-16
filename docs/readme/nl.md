<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../../assets/saipen-wordmark-dark.png">
  <img src="../../assets/saipen-wordmark-light.png" alt="SAIPEN" width="480">
</picture>

# AI denkt. SAIPEN onthoudt.

[![Rust](https://img.shields.io/badge/Rust-1.89%2B-D4B86A?style=flat-square&logo=rust&logoColor=white)](../../Cargo.toml) [![dependencies](https://img.shields.io/badge/dependencies-0-D4B86A?style=flat-square)](../../Cargo.lock) [![license](https://img.shields.io/badge/license-MIT-D4B86A?style=flat-square)](../../LICENSE)

[English](../../README.md) · [Eesti](../../docs/readme/et.md) · [Русский](../../docs/readme/ru.md) · [Дедовский](../../docs/readme/ru-ded.md) · [Українська](../../docs/readme/uk.md) · [日本語](../../docs/readme/ja.md) · [简体中文](../../docs/readme/zh-Hans.md) · [繁體中文](../../docs/readme/zh-Hant.md) · [Español](../../docs/readme/es.md) · [Français](../../docs/readme/fr.md) · [Deutsch](../../docs/readme/de.md) · [Português (Brasil)](../../docs/readme/pt-BR.md) · [Italiano](../../docs/readme/it.md) · [한국어](../../docs/readme/ko.md) · [العربية](../../docs/readme/ar.md) · [हिन्दी](../../docs/readme/hi.md) · [Türkçe](../../docs/readme/tr.md) · [Polski](../../docs/readme/pl.md) · [Bahasa Indonesia](../../docs/readme/id.md) · [Tiếng Việt](../../docs/readme/vi.md) · **Nederlands**
</div>

---

Vergeet je codeeragent na een herstart de vereisten? SAIPEN bewaart het doel, de voortgang en de controleresultaten in het project, zodat de volgende sessie verder kan.

## Wat doet het?

Bewaart het oorspronkelijke doel, het hervattingspunt en herbruikbare kennis. Koppelt controleresultaten aan een vingerafdruk van de bestandenstructuur: oude succesvolle tests bewijzen niet dat nieuwe code klopt.

## Snel aan de slag

Installeer Rust 1.89 of nieuwer. De eerste drie opdrachten downloaden en installeren SAIPEN; ga daarna naar je project. Voeg echte controleopdrachten toe aan `.saipen0/checks`, één per regel.

```sh
git clone https://github.com/vacterro/saipen.git
cd saipen
cargo install --path . --locked
```

> [!NOTE]
> **Windows:** De standaardtoolchain van Rust linkt met de Visual Studio C++ Build Tools. Zonder deze stopt `cargo install` met `linker link.exe not found`. Installeer de Build Tools (de workload „Desktop development with C++“) of gebruik in plaats daarvan de zelfstandige GNU-toolchain van Rust:
> `rustup toolchain install stable-x86_64-pc-windows-gnu --profile minimal` en daarna `cargo +stable-x86_64-pc-windows-gnu install --path . --locked`

In je eigen projectmap (vervang het voorbeelddoel door je eigen doel):

```sh
saipen init
saipen goal set "Improve the parser" --accept "all fixtures pass"
```

```sh
saipen check
saipen goal done
saipen
```

Voer in Claude Code `saipen init --claude` uit vanuit een stabiele installatie. Typ `cc <taak>` in de chat of `cc` om verder te gaan. Geef andere agenten bij het begin van de sessie de uitvoer van `saipen`.

## Goed om te weten

SAIPEN is geen model en geen achtergrondagent. Het werk stopt wanneer de sessie eindigt. Controles bewijzen alleen wat ze werkelijk testen. 0.0.1 is een nieuwe generatie en wijzigt `.saipen/` niet. Hernoem `.saipen0/` naar `.saipen0-off/` om uit te schakelen, verwijder het geheugen niet.

## Meer lezen

[Technical reference (EN)](../../README.reference.md) · [Interface (EN)](../../docs/INTERFACE.md) · [Handoffs (EN)](../../docs/HANDOFF.md) · [Benchmark (EN)](../../docs/BENCHMARK.md) · [Migration (EN)](../../docs/MIGRATION.md) · [Issues](https://github.com/vacterro/saipen/issues)

[MIT](../../LICENSE) · [English technical reference / Translation feedback](../../README.reference.md)
