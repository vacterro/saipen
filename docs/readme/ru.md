<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../../assets/saipen-wordmark-dark.png">
  <img src="../../assets/saipen-wordmark-light.png" alt="SAIPEN" width="480">
</picture>

# ИИ думает. SAIPEN помнит.

[![Rust](https://img.shields.io/badge/Rust-1.89%2B-D4B86A?style=flat-square&logo=rust&logoColor=white)](../../Cargo.toml) [![dependencies](https://img.shields.io/badge/dependencies-0-D4B86A?style=flat-square)](../../Cargo.lock) [![license](https://img.shields.io/badge/license-MIT-D4B86A?style=flat-square)](../../LICENSE)

[English](../../README.md) · [Eesti](../../docs/readme/et.md) · **Русский** · [Дедовский](../../docs/readme/ru-ded.md) · [Українська](../../docs/readme/uk.md) · [日本語](../../docs/readme/ja.md) · [简体中文](../../docs/readme/zh-Hans.md) · [繁體中文](../../docs/readme/zh-Hant.md) · [Español](../../docs/readme/es.md) · [Français](../../docs/readme/fr.md) · [Deutsch](../../docs/readme/de.md) · [Português (Brasil)](../../docs/readme/pt-BR.md) · [Italiano](../../docs/readme/it.md) · [한국어](../../docs/readme/ko.md) · [العربية](../../docs/readme/ar.md) · [हिन्दी](../../docs/readme/hi.md) · [Türkçe](../../docs/readme/tr.md) · [Polski](../../docs/readme/pl.md) · [Bahasa Indonesia](../../docs/readme/id.md) · [Tiếng Việt](../../docs/readme/vi.md) · [Nederlands](../../docs/readme/nl.md)
</div>

---

Агент забыл половину требований после перезапуска? Приходится снова объяснять, где остановились? SAIPEN сохраняет цель, прогресс и результаты проверок прямо в проекте, чтобы следующая сессия продолжала работу, а не начинала знакомство заново.

## Что он делает?

Хранит исходную цель, контрольную точку и полезные знания. Привязывает результаты проверок к текущему дереву файлов: вчерашний зелёный тест не доказывает, что сегодняшний код исправен.

## Быстрый старт

Установите Rust 1.89 или новее. Первые три команды скачивают и устанавливают SAIPEN; затем перейдите в свой проект. Добавьте настоящие команды проверки в `.saipen0/checks`, по одной на строку.

```sh
git clone https://github.com/vacterro/saipen.git
cd saipen
cargo install --path . --locked
```

> [!NOTE]
> **Windows:** Стандартная цепочка инструментов Rust линкуется с помощью Visual Studio C++ Build Tools. Без них `cargo install` останавливается с `linker link.exe not found`. Установите Build Tools (рабочая нагрузка «Desktop development with C++») или используйте вместо них самодостаточную GNU-цепочку инструментов Rust:
> `rustup toolchain install stable-x86_64-pc-windows-gnu --profile minimal`, а затем `cargo +stable-x86_64-pc-windows-gnu install --path . --locked`

В каталоге своего проекта (замените пример цели на свою):

```sh
saipen init
saipen goal set "Improve the parser" --accept "all fixtures pass"
```

```sh
saipen check
saipen goal done
saipen
```

Для Claude Code выполните `saipen init --claude` из стабильной установки. Напишите в чате `cc <задача>`, а для продолжения — `cc`. Для других агентов передавайте вывод `saipen` в начале сессии.

## Важно знать

SAIPEN не модель и не фоновый исполнитель: когда сессия заканчивается, работа останавливается. Проверки доказывают только то, что реально проверили. 0.0.1 — новое поколение; старый `.saipen/` не затрагивается. Чтобы отключить интеграцию, переименуйте `.saipen0/` в `.saipen0-off/`, не удаляйте память.

## Подробнее

[Technical reference (EN)](../../README.reference.md) · [Interface (EN)](../../docs/INTERFACE.md) · [Handoffs (EN)](../../docs/HANDOFF.md) · [Benchmark (EN)](../../docs/BENCHMARK.md) · [Migration (EN)](../../docs/MIGRATION.md) · [Issues](https://github.com/vacterro/saipen/issues)

[MIT](../../LICENSE) · [English technical reference / Translation feedback](../../README.reference.md)
