<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../../assets/saipen-wordmark-dark.png">
  <img src="../../assets/saipen-wordmark-light.png" alt="SAIPEN" width="480">
</picture>

# ШІ думає. SAIPEN пам’ятає.

[![Rust](https://img.shields.io/badge/Rust-1.89%2B-D4B86A?style=flat-square&logo=rust&logoColor=white)](../../Cargo.toml) [![dependencies](https://img.shields.io/badge/dependencies-0-D4B86A?style=flat-square)](../../Cargo.lock) [![license](https://img.shields.io/badge/license-MIT-D4B86A?style=flat-square)](../../LICENSE)

[English](../../README.md) · [Eesti](../../docs/readme/et.md) · [Русский](../../docs/readme/ru.md) · [Дедовский](../../docs/readme/ru-ded.md) · **Українська** · [日本語](../../docs/readme/ja.md) · [简体中文](../../docs/readme/zh-Hans.md) · [繁體中文](../../docs/readme/zh-Hant.md) · [Español](../../docs/readme/es.md) · [Français](../../docs/readme/fr.md) · [Deutsch](../../docs/readme/de.md) · [Português (Brasil)](../../docs/readme/pt-BR.md) · [Italiano](../../docs/readme/it.md) · [한국어](../../docs/readme/ko.md) · [العربية](../../docs/readme/ar.md) · [हिन्दी](../../docs/readme/hi.md) · [Türkçe](../../docs/readme/tr.md) · [Polski](../../docs/readme/pl.md) · [Bahasa Indonesia](../../docs/readme/id.md) · [Tiếng Việt](../../docs/readme/vi.md) · [Nederlands](../../docs/readme/nl.md)
</div>

---

Агент забув вимоги після перезапуску? SAIPEN зберігає мету, прогрес і результати перевірок у проєкті, щоб наступний сеанс продовжив роботу без повторного пояснення.

## Що він робить?

Зберігає початкову мету, точку продовження та корисні знання. Пов’язує результати перевірок із поточним деревом файлів, щоб старий успішний тест не підтверджував нові зміни.

## Швидкий старт

Встановіть Rust 1.89 або новіший. Перші три команди завантажують і встановлюють SAIPEN; потім перейдіть до власного проєкту. Додайте команди перевірки до `.saipen0/checks`, по одній на рядок.

```sh
git clone https://github.com/vacterro/saipen.git
cd saipen
cargo install --path . --locked
```

> [!NOTE]
> **Windows:** Стандартний інструментарій Rust лінкується через Visual Studio C++ Build Tools. Без них `cargo install` зупиняється з `linker link.exe not found`. Встановіть Build Tools (робоче навантаження «Desktop development with C++») або використайте натомість самодостатній GNU-інструментарій Rust:
> `rustup toolchain install stable-x86_64-pc-windows-gnu --profile minimal`, а потім `cargo +stable-x86_64-pc-windows-gnu install --path . --locked`

У каталозі свого проєкту (замініть приклад мети власною):

```sh
saipen init
saipen goal set "Improve the parser" --accept "all fixtures pass"
```

```sh
saipen check
saipen goal done
saipen
```

Для Claude Code виконайте `saipen init --claude` зі стабільної інсталяції. Напишіть у чаті `cc <завдання>` або `cc` для продовження. Для інших агентів передавайте вивід `saipen` на початку сеансу.

## Важливо

SAIPEN не є моделлю чи фоновим агентом. Робота зупиняється після завершення сеансу. Перевірка доводить лише те, що фактично перевірено. 0.0.1 — нове покоління, старий `.saipen/` не змінюється. Для вимкнення перейменуйте `.saipen0/` на `.saipen0-off/`, не видаляйте пам’ять.

## Докладніше

[Technical reference (EN)](../../README.reference.md) · [Interface (EN)](../../docs/INTERFACE.md) · [Handoffs (EN)](../../docs/HANDOFF.md) · [Benchmark (EN)](../../docs/BENCHMARK.md) · [Migration (EN)](../../docs/MIGRATION.md) · [Issues](https://github.com/vacterro/saipen/issues)

[MIT](../../LICENSE) · [English technical reference / Translation feedback](../../README.reference.md)
