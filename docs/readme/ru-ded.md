<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../../assets/saipen-wordmark-dark.png">
  <img src="../../assets/saipen-wordmark-light.png" alt="SAIPEN" width="480">
</picture>

# ИИ соображает. SAIPEN не даёт ему забыть, какого чёрта он сюда пришёл.

[![Rust](https://img.shields.io/badge/Rust-1.89%2B-D4B86A?style=flat-square&logo=rust&logoColor=white)](../../Cargo.toml) [![dependencies](https://img.shields.io/badge/dependencies-0-D4B86A?style=flat-square)](../../Cargo.lock) [![license](https://img.shields.io/badge/license-MIT-D4B86A?style=flat-square)](../../LICENSE)

[English](../../README.md) · [Eesti](../../docs/readme/et.md) · [Русский](../../docs/readme/ru.md) · **Дедовский** · [Українська](../../docs/readme/uk.md) · [日本語](../../docs/readme/ja.md) · [简体中文](../../docs/readme/zh-Hans.md) · [繁體中文](../../docs/readme/zh-Hant.md) · [Español](../../docs/readme/es.md) · [Français](../../docs/readme/fr.md) · [Deutsch](../../docs/readme/de.md) · [Português (Brasil)](../../docs/readme/pt-BR.md) · [Italiano](../../docs/readme/it.md) · [한국어](../../docs/readme/ko.md) · [العربية](../../docs/readme/ar.md) · [हिन्दी](../../docs/readme/hi.md) · [Türkçe](../../docs/readme/tr.md) · [Polski](../../docs/readme/pl.md) · [Bahasa Indonesia](../../docs/readme/id.md) · [Tiếng Việt](../../docs/readme/vi.md) · [Nederlands](../../docs/readme/nl.md)
</div>

---

Знакомо, внучек? Агент бодро копал код, чат перезапустился, и теперь этот электронный философ спрашивает, чем мы вообще занимались. Вот для этого и нужен SAIPEN. Не новый начальник, не бюрократ с печатью, а нормальная записная книжка с проверками.

## Три вещи, без цирка

Цель хранит то, что ты поручил. Контрольная точка говорит, откуда продолжать. Память бережёт полезные знания, а проверки не дают вчерашним зелёным галочкам притворяться сегодняшней правдой.

## Заводим трактор

Поставь Rust 1.89 или новее. Первые три команды скачивают и устанавливают SAIPEN. Потом зайди в свой проект. Запиши настоящие тестовые команды в `.saipen0/checks`, по одной на строку. Не выдумывай тесты ради красивого отчёта.

```sh
git clone https://github.com/vacterro/saipen.git
cd saipen
cargo install --path . --locked
```

> [!NOTE]
> **Windows:** У Rust по умолчанию инструментарий линкуется через Visual Studio C++ Build Tools. Нет их — `cargo install` встанет с `linker link.exe not found`. Ставь Build Tools (нагрузка «Desktop development with C++») или бери самодостаточную GNU-цепочку Rust:
> `rustup toolchain install stable-x86_64-pc-windows-gnu --profile minimal` а потом `cargo +stable-x86_64-pc-windows-gnu install --path . --locked`

Теперь в своём проекте, а не в репозитории SAIPEN. Цель подставь свою:

```sh
saipen init
saipen goal set "Improve the parser" --accept "all fixtures pass"
```

```sh
saipen check
saipen goal done
saipen
```

В Claude Code сделай `saipen init --claude` со стабильной установкой. В чат пиши `cc <задача>`, а после перезапуска просто `cc`. В других агентах показывай вывод `saipen` при старте сессии.

## Не перепутай молоток с экскаватором

SAIPEN не думает за модель и не пашет ночью сам по себе после закрытия сессии. Тест проверяет только то, что проверяет. 0.0.1 — новое поколение, старую `.saipen/` не трогает. Захочешь выключить — переименуй `.saipen0/` в `.saipen0-off/`. Не стирай память, а то сам себе устроишь амнезию.

## Для тех, кто хочет заглянуть под капот

[Technical reference (EN)](../../README.reference.md) · [Interface (EN)](../../docs/INTERFACE.md) · [Handoffs (EN)](../../docs/HANDOFF.md) · [Benchmark (EN)](../../docs/BENCHMARK.md) · [Migration (EN)](../../docs/MIGRATION.md) · [Issues](https://github.com/vacterro/saipen/issues)

[MIT](../../LICENSE) · [English technical reference / Translation feedback](../../README.reference.md)
