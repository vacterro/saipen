<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../../assets/saipen-wordmark-dark.png">
  <img src="../../assets/saipen-wordmark-light.png" alt="SAIPEN" width="480">
</picture>

# AI mõtleb. SAIPEN mäletab.

[![Rust](https://img.shields.io/badge/Rust-1.89%2B-D4B86A?style=flat-square&logo=rust&logoColor=white)](../../Cargo.toml) [![dependencies](https://img.shields.io/badge/dependencies-0-D4B86A?style=flat-square)](../../Cargo.lock) [![license](https://img.shields.io/badge/license-MIT-D4B86A?style=flat-square)](../../LICENSE)

[English](../../README.md) · **Eesti** · [Русский](../../docs/readme/ru.md) · [Дедовский](../../docs/readme/ru-ded.md) · [Українська](../../docs/readme/uk.md) · [日本語](../../docs/readme/ja.md) · [简体中文](../../docs/readme/zh-Hans.md) · [繁體中文](../../docs/readme/zh-Hant.md) · [Español](../../docs/readme/es.md) · [Français](../../docs/readme/fr.md) · [Deutsch](../../docs/readme/de.md) · [Português (Brasil)](../../docs/readme/pt-BR.md) · [Italiano](../../docs/readme/it.md) · [한국어](../../docs/readme/ko.md) · [العربية](../../docs/readme/ar.md) · [हिन्दी](../../docs/readme/hi.md) · [Türkçe](../../docs/readme/tr.md) · [Polski](../../docs/readme/pl.md) · [Bahasa Indonesia](../../docs/readme/id.md) · [Tiếng Việt](../../docs/readme/vi.md) · [Nederlands](../../docs/readme/nl.md)
</div>

---

Kas su koodiagent unustab pärast vestluse lõppu, mida te kokku leppisite? SAIPEN hoiab projekti eesmärgi, järgmise sammu ja kontrollide tulemused kettal. Sa ei pea iga kord kõike uuesti seletama.

## Mida see teeb?

Säilitab eesmärgi ja nõuded, jätkamispunkti ning korduskasutatavad teadmised. Seob kontrollide tulemused puu sõrmejäljega, et vana õnnestumine ei tõestaks uue versiooni õigsust.

## Alusta siit

Paigalda Rust 1.89 või uuem. Käivita esimesed kolm käsku lähtekoodi kataloogi loomiseks ja paigaldamiseks; seejärel liigu oma projekti. Lisa olemasolevad kontrollid faili `.saipen0/checks`, üks käsk rea kohta.

```sh
git clone https://github.com/vacterro/saipen.git
cd saipen
cargo install --path . --locked
```

> [!NOTE]
> **Windows:** Rusti vaiketööriistakett linkib Visual Studio C++ Build Toolsiga. Ilma nendeta peatub `cargo install` veaga `linker link.exe not found`. Paigalda Build Tools (töökoormus „Desktop development with C++“) või kasuta selle asemel Rusti iseseisvat GNU tööriistaketti:
> `rustup toolchain install stable-x86_64-pc-windows-gnu --profile minimal` ja seejärel `cargo +stable-x86_64-pc-windows-gnu install --path . --locked`

Oma projekti kataloogis (asenda näidiseesmärk enda omaga):

```sh
saipen init
saipen goal set "Improve the parser" --accept "all fixtures pass"
```

```sh
saipen check
saipen goal done
saipen
```

Claude Code'is käivita `saipen init --claude` püsivalt paigaldatud binaariga. Kirjuta vestlusse `cc <ülesanne>` või jätkamiseks `cc`. Teiste agentide puhul kuva seansi alguses käsu `saipen` väljund.

## Mida tasub teada

SAIPEN ei ole mudel ega taustal töötav agent. Seansi lõppedes töö peatub. Kontroll tõendab ainult seda, mida käsk tegelikult kontrollis. 0.0.1 on uus põlvkond; vana `.saipen/` jääb puutumata. Väljalülitamiseks nimeta `.saipen0/` ümber `.saipen0-off/`, ära kustuta mälu.

## Loe edasi

[Technical reference (EN)](../../README.reference.md) · [Interface (EN)](../../docs/INTERFACE.md) · [Handoffs (EN)](../../docs/HANDOFF.md) · [Benchmark (EN)](../../docs/BENCHMARK.md) · [Migration (EN)](../../docs/MIGRATION.md) · [Issues](https://github.com/vacterro/saipen/issues)

[MIT](../../LICENSE) · [English technical reference / Translation feedback](../../README.reference.md)
