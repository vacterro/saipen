<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../../assets/saipen-wordmark-dark.png">
  <img src="../../assets/saipen-wordmark-light.png" alt="SAIPEN" width="480">
</picture>

# AI 负责思考，SAIPEN 负责记忆。

[![Rust](https://img.shields.io/badge/Rust-1.89%2B-D4B86A?style=flat-square&logo=rust&logoColor=white)](../../Cargo.toml) [![dependencies](https://img.shields.io/badge/dependencies-0-D4B86A?style=flat-square)](../../Cargo.lock) [![license](https://img.shields.io/badge/license-MIT-D4B86A?style=flat-square)](../../LICENSE)

[English](../../README.md) · [Eesti](../../docs/readme/et.md) · [Русский](../../docs/readme/ru.md) · [Дедовский](../../docs/readme/ru-ded.md) · [Українська](../../docs/readme/uk.md) · [日本語](../../docs/readme/ja.md) · **简体中文** · [繁體中文](../../docs/readme/zh-Hant.md) · [Español](../../docs/readme/es.md) · [Français](../../docs/readme/fr.md) · [Deutsch](../../docs/readme/de.md) · [Português (Brasil)](../../docs/readme/pt-BR.md) · [Italiano](../../docs/readme/it.md) · [한국어](../../docs/readme/ko.md) · [العربية](../../docs/readme/ar.md) · [हिन्दी](../../docs/readme/hi.md) · [Türkçe](../../docs/readme/tr.md) · [Polski](../../docs/readme/pl.md) · [Bahasa Indonesia](../../docs/readme/id.md) · [Tiếng Việt](../../docs/readme/vi.md) · [Nederlands](../../docs/readme/nl.md)
</div>

---

重新打开会话后，编码助手忘记了原来的要求？SAIPEN 将目标、进度和验证结果保存在项目中，让下一次会话从上次的位置继续。

## 它能做什么？

保存原始目标、检查点和可复用的知识。将验证结果与文件树的指纹绑定，避免把旧代码的测试通过当成新代码正确的证明。

## 快速开始

安装 Rust 1.89 或更高版本。前三条命令用于获取并安装 SAIPEN，随后进入自己的项目目录。在 `.saipen0/checks` 中逐行添加实际的验证命令。

```sh
git clone https://github.com/vacterro/saipen.git
cd saipen
cargo install --path .
# In your own project directory:
saipen init
saipen goal set "Improve the parser" --accept "all fixtures pass"
saipen checkpoint --done "lexer updated" --next "expression parser"
```

```sh
saipen check
saipen goal done
saipen
```

在 Claude Code 中，从稳定的安装位置运行 `saipen init --claude`。聊天中输入 `cc <任务>`，恢复时输入 `cc`。其他助手可在会话开始时读取 `saipen` 的输出。

## 需要了解

SAIPEN 不是模型，也不是后台执行代理；会话结束后工作会停止。验证只证明命令实际检查的内容。0.0.1 是新一代版本，不修改旧 `.saipen/`。禁用时请将 `.saipen0/` 重命名为 `.saipen0-off/`，不要删除记忆。

## 深入了解

[Technical reference (EN)](../../README.reference.md) · [Interface (EN)](../../docs/INTERFACE.md) · [Handoffs (EN)](../../docs/HANDOFF.md) · [Benchmark (EN)](../../docs/BENCHMARK.md) · [Migration (EN)](../../docs/MIGRATION.md) · [Issues](https://github.com/vacterro/saipen/issues)

[MIT](../../LICENSE) · [English technical reference / Translation feedback](../../README.reference.md)
