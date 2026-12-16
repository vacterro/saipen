<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../../assets/saipen-wordmark-dark.png">
  <img src="../../assets/saipen-wordmark-light.png" alt="SAIPEN" width="480">
</picture>

# AI myśli. SAIPEN pamięta.

[![Rust](https://img.shields.io/badge/Rust-1.89%2B-D4B86A?style=flat-square&logo=rust&logoColor=white)](../../Cargo.toml) [![dependencies](https://img.shields.io/badge/dependencies-0-D4B86A?style=flat-square)](../../Cargo.lock) [![license](https://img.shields.io/badge/license-MIT-D4B86A?style=flat-square)](../../LICENSE)

[English](../../README.md) · [Eesti](../../docs/readme/et.md) · [Русский](../../docs/readme/ru.md) · [Дедовский](../../docs/readme/ru-ded.md) · [Українська](../../docs/readme/uk.md) · [日本語](../../docs/readme/ja.md) · [简体中文](../../docs/readme/zh-Hans.md) · [繁體中文](../../docs/readme/zh-Hant.md) · [Español](../../docs/readme/es.md) · [Français](../../docs/readme/fr.md) · [Deutsch](../../docs/readme/de.md) · [Português (Brasil)](../../docs/readme/pt-BR.md) · [Italiano](../../docs/readme/it.md) · [한국어](../../docs/readme/ko.md) · [العربية](../../docs/readme/ar.md) · [हिन्दी](../../docs/readme/hi.md) · [Türkçe](../../docs/readme/tr.md) · **Polski** · [Bahasa Indonesia](../../docs/readme/id.md) · [Tiếng Việt](../../docs/readme/vi.md) · [Nederlands](../../docs/readme/nl.md)
</div>

---

Twój agent programistyczny zapomina wymagania po ponownym uruchomieniu sesji? SAIPEN zapisuje cel, postęp i wyniki weryfikacji w projekcie, aby następna sesja mogła kontynuować pracę.

## Co robi?

Zachowuje pierwotny cel, punkt wznowienia i wiedzę do ponownego użycia. Wiąże wyniki weryfikacji z odciskiem drzewa plików: wcześniejszy udany test nie dowodzi poprawności nowego kodu.

## Szybki start

Zainstaluj Rust 1.89 lub nowszy. Pierwsze trzy polecenia pobierają i instalują SAIPEN; potem przejdź do własnego projektu. Dodaj rzeczywiste polecenia weryfikacji do `.saipen0/checks`, po jednym w wierszu.

```sh
git clone https://github.com/vacterro/saipen.git
cd saipen
cargo install --path . --locked
```

> [!NOTE]
> **Windows:** Domyślny toolchain Rusta linkuje z Visual Studio C++ Build Tools. Bez nich `cargo install` zatrzymuje się z `linker link.exe not found`. Zainstaluj Build Tools (obciążenie „Desktop development with C++”) lub użyj zamiast tego samodzielnego toolchaina GNU Rusta:
> `rustup toolchain install stable-x86_64-pc-windows-gnu --profile minimal`, a następnie `cargo +stable-x86_64-pc-windows-gnu install --path . --locked`

W katalogu własnego projektu (zastąp przykładowy cel własnym):

```sh
saipen init
saipen goal set "Improve the parser" --accept "all fixtures pass"
```

```sh
saipen check
saipen goal done
saipen
```

W Claude Code uruchom `saipen init --claude` ze stabilnej instalacji. Wpisz `cc <zadanie>` na czacie lub `cc`, aby wznowić pracę. Innym agentom przekaż wynik `saipen` na początku sesji.

## Warto wiedzieć

SAIPEN nie jest modelem ani agentem działającym w tle. Praca kończy się wraz z sesją. Weryfikacja dowodzi tylko tego, co faktycznie sprawdza. 0.0.1 to nowa generacja, która nie zmienia `.saipen/`. Aby wyłączyć, zmień nazwę `.saipen0/` na `.saipen0-off/`, nie usuwaj pamięci.

## Więcej informacji

[Technical reference (EN)](../../README.reference.md) · [Interface (EN)](../../docs/INTERFACE.md) · [Handoffs (EN)](../../docs/HANDOFF.md) · [Benchmark (EN)](../../docs/BENCHMARK.md) · [Migration (EN)](../../docs/MIGRATION.md) · [Issues](https://github.com/vacterro/saipen/issues)

[MIT](../../LICENSE) · [English technical reference / Translation feedback](../../README.reference.md)
