<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../../assets/saipen-wordmark-dark.png">
  <img src="../../assets/saipen-wordmark-light.png" alt="SAIPEN" width="480">
</picture>

# La IA piensa. SAIPEN recuerda.

[![Rust](https://img.shields.io/badge/Rust-1.89%2B-D4B86A?style=flat-square&logo=rust&logoColor=white)](../../Cargo.toml) [![dependencies](https://img.shields.io/badge/dependencies-0-D4B86A?style=flat-square)](../../Cargo.lock) [![license](https://img.shields.io/badge/license-MIT-D4B86A?style=flat-square)](../../LICENSE)

[English](../../README.md) · [Eesti](../../docs/readme/et.md) · [Русский](../../docs/readme/ru.md) · [Дедовский](../../docs/readme/ru-ded.md) · [Українська](../../docs/readme/uk.md) · [日本語](../../docs/readme/ja.md) · [简体中文](../../docs/readme/zh-Hans.md) · [繁體中文](../../docs/readme/zh-Hant.md) · **Español** · [Français](../../docs/readme/fr.md) · [Deutsch](../../docs/readme/de.md) · [Português (Brasil)](../../docs/readme/pt-BR.md) · [Italiano](../../docs/readme/it.md) · [한국어](../../docs/readme/ko.md) · [العربية](../../docs/readme/ar.md) · [हिन्दी](../../docs/readme/hi.md) · [Türkçe](../../docs/readme/tr.md) · [Polski](../../docs/readme/pl.md) · [Bahasa Indonesia](../../docs/readme/id.md) · [Tiếng Việt](../../docs/readme/vi.md) · [Nederlands](../../docs/readme/nl.md)
</div>

---

¿Tu agente de código olvida los requisitos al reiniciar una sesión? SAIPEN guarda el objetivo, el progreso y los resultados de las comprobaciones en el proyecto para que la siguiente sesión pueda continuar.

## ¿Qué hace?

Conserva el objetivo original, el punto de reanudación y el conocimiento reutilizable. Vincula las comprobaciones a una huella del árbol de archivos: un resultado antiguo no demuestra que el código nuevo sea correcto.

## Primeros pasos

Instala Rust 1.89 o posterior. Los tres primeros comandos descargan e instalan SAIPEN; después entra en tu proyecto. Añade los comandos de comprobación reales a `.saipen0/checks`, uno por línea.

```sh
git clone https://github.com/vacterro/saipen.git
cd saipen
cargo install --path . --locked
```

> [!NOTE]
> **Windows:** La toolchain predeterminada de Rust enlaza con Visual Studio C++ Build Tools. Sin ellas, `cargo install` se detiene con `linker link.exe not found`. Instala las Build Tools (la carga de trabajo «Desktop development with C++») o usa en su lugar la toolchain GNU autocontenida de Rust:
> `rustup toolchain install stable-x86_64-pc-windows-gnu --profile minimal` y luego `cargo +stable-x86_64-pc-windows-gnu install --path . --locked`

En el directorio de tu proyecto (sustituye el objetivo de ejemplo por el tuyo):

```sh
saipen init
saipen goal set "Improve the parser" --accept "all fixtures pass"
```

```sh
saipen check
saipen goal done
saipen
```

En Claude Code, ejecuta `saipen init --claude` desde una instalación estable. Escribe `cc <tarea>` en el chat o `cc` para continuar. En otros agentes, proporciona la salida de `saipen` al iniciar la sesión.

## Ten en cuenta

SAIPEN no es un modelo ni un agente en segundo plano. El trabajo se detiene al cerrar la sesión. Las comprobaciones solo demuestran lo que realmente examinan. 0.0.1 es una nueva generación y no modifica `.saipen/`. Para desactivarlo, renombra `.saipen0/` a `.saipen0-off/`, sin borrar la memoria.

## Más información

[Technical reference (EN)](../../README.reference.md) · [Interface (EN)](../../docs/INTERFACE.md) · [Handoffs (EN)](../../docs/HANDOFF.md) · [Benchmark (EN)](../../docs/BENCHMARK.md) · [Migration (EN)](../../docs/MIGRATION.md) · [Issues](https://github.com/vacterro/saipen/issues)

[MIT](../../LICENSE) · [English technical reference / Translation feedback](../../README.reference.md)
