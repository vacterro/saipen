<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../../assets/saipen-wordmark-dark.png">
  <img src="../../assets/saipen-wordmark-light.png" alt="SAIPEN" width="480">
</picture>

# A IA pensa. O SAIPEN lembra.

[![Rust](https://img.shields.io/badge/Rust-1.89%2B-D4B86A?style=flat-square&logo=rust&logoColor=white)](../../Cargo.toml) [![dependencies](https://img.shields.io/badge/dependencies-0-D4B86A?style=flat-square)](../../Cargo.lock) [![license](https://img.shields.io/badge/license-MIT-D4B86A?style=flat-square)](../../LICENSE)

[English](../../README.md) · [Eesti](../../docs/readme/et.md) · [Русский](../../docs/readme/ru.md) · [Дедовский](../../docs/readme/ru-ded.md) · [Українська](../../docs/readme/uk.md) · [日本語](../../docs/readme/ja.md) · [简体中文](../../docs/readme/zh-Hans.md) · [繁體中文](../../docs/readme/zh-Hant.md) · [Español](../../docs/readme/es.md) · [Français](../../docs/readme/fr.md) · [Deutsch](../../docs/readme/de.md) · **Português (Brasil)** · [Italiano](../../docs/readme/it.md) · [한국어](../../docs/readme/ko.md) · [العربية](../../docs/readme/ar.md) · [हिन्दी](../../docs/readme/hi.md) · [Türkçe](../../docs/readme/tr.md) · [Polski](../../docs/readme/pl.md) · [Bahasa Indonesia](../../docs/readme/id.md) · [Tiếng Việt](../../docs/readme/vi.md) · [Nederlands](../../docs/readme/nl.md)
</div>

---

Seu agente de código esquece os requisitos após reiniciar a sessão? O SAIPEN guarda objetivo, progresso e resultados das verificações no projeto para que a próxima sessão possa continuar.

## O que ele faz?

Preserva o objetivo original, o ponto de retomada e o conhecimento reutilizável. Vincula os resultados a uma impressão digital da árvore de arquivos: testes antigos não comprovam que o código novo está correto.

## Primeiros passos

Instale Rust 1.89 ou mais recente. Os três primeiros comandos baixam e instalam o SAIPEN; depois entre no seu projeto. Adicione comandos reais de verificação a `.saipen0/checks`, um por linha.

```sh
git clone https://github.com/vacterro/saipen.git
cd saipen
cargo install --path . --locked
```

> [!NOTE]
> **Windows:** A toolchain padrão do Rust faz link com o Visual Studio C++ Build Tools. Sem eles, `cargo install` para com `linker link.exe not found`. Instale o Build Tools (a carga de trabalho «Desktop development with C++») ou use a toolchain GNU autocontida do Rust:
> `rustup toolchain install stable-x86_64-pc-windows-gnu --profile minimal` e depois `cargo +stable-x86_64-pc-windows-gnu install --path . --locked`

No diretório do seu projeto (troque o objetivo de exemplo pelo seu):

```sh
saipen init
saipen goal set "Improve the parser" --accept "all fixtures pass"
```

```sh
saipen check
saipen goal done
saipen
```

No Claude Code, execute `saipen init --claude` a partir de uma instalação estável. Digite `cc <tarefa>` no chat ou `cc` para retomar. Para outros agentes, forneça a saída de `saipen` no início da sessão.

## Vale lembrar

O SAIPEN não é um modelo nem um agente em segundo plano. O trabalho para quando a sessão termina. As verificações provam apenas o que realmente examinam. 0.0.1 é uma nova geração e não altera `.saipen/`. Para desativar, renomeie `.saipen0/` para `.saipen0-off/`, sem apagar a memória.

## Saiba mais

[Technical reference (EN)](../../README.reference.md) · [Interface (EN)](../../docs/INTERFACE.md) · [Handoffs (EN)](../../docs/HANDOFF.md) · [Benchmark (EN)](../../docs/BENCHMARK.md) · [Migration (EN)](../../docs/MIGRATION.md) · [Issues](https://github.com/vacterro/saipen/issues)

[MIT](../../LICENSE) · [English technical reference / Translation feedback](../../README.reference.md)
