<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../../assets/saipen-wordmark-dark.png">
  <img src="../../assets/saipen-wordmark-light.png" alt="SAIPEN" width="480">
</picture>

# AI 負責思考，SAIPEN 負責記憶。

[![Rust](https://img.shields.io/badge/Rust-1.89%2B-D4B86A?style=flat-square&logo=rust&logoColor=white)](../../Cargo.toml) [![dependencies](https://img.shields.io/badge/dependencies-0-D4B86A?style=flat-square)](../../Cargo.lock) [![license](https://img.shields.io/badge/license-MIT-D4B86A?style=flat-square)](../../LICENSE)

[English](../../README.md) · [Eesti](../../docs/readme/et.md) · [Русский](../../docs/readme/ru.md) · [Дедовский](../../docs/readme/ru-ded.md) · [Українська](../../docs/readme/uk.md) · [日本語](../../docs/readme/ja.md) · [简体中文](../../docs/readme/zh-Hans.md) · **繁體中文** · [Español](../../docs/readme/es.md) · [Français](../../docs/readme/fr.md) · [Deutsch](../../docs/readme/de.md) · [Português (Brasil)](../../docs/readme/pt-BR.md) · [Italiano](../../docs/readme/it.md) · [한국어](../../docs/readme/ko.md) · [العربية](../../docs/readme/ar.md) · [हिन्दी](../../docs/readme/hi.md) · [Türkçe](../../docs/readme/tr.md) · [Polski](../../docs/readme/pl.md) · [Bahasa Indonesia](../../docs/readme/id.md) · [Tiếng Việt](../../docs/readme/vi.md) · [Nederlands](../../docs/readme/nl.md)
</div>

---

重新開啟工作階段後，程式助理忘了原本的需求？SAIPEN 將目標、進度和驗證結果保存在專案中，讓下次工作階段接續上次的進度。

## 它能做什麼？

保存原始目標、檢查點與可重用的知識。將驗證結果與檔案樹的指紋綁定，避免把舊程式碼的測試通過當成新程式碼正確的證明。

## 快速開始

安裝 Rust 1.89 或更新版本。前三個指令用於取得及安裝 SAIPEN，然後進入自己的專案目錄。在 `.saipen0/checks` 中逐行加入實際的驗證指令。

```sh
git clone https://github.com/vacterro/saipen.git
cd saipen
cargo install --path . --locked
```

> [!NOTE]
> **Windows:** Rust 的預設工具鏈會透過 Visual Studio C++ Build Tools 進行連結。沒有它們，`cargo install` 會因 `linker link.exe not found` 而停止。請安裝 Build Tools（「Desktop development with C++」工作負載），或改用 Rust 自包含的 GNU 工具鏈：
> `rustup toolchain install stable-x86_64-pc-windows-gnu --profile minimal`，然後 `cargo +stable-x86_64-pc-windows-gnu install --path . --locked`

在自己的專案目錄中執行（將範例目標換成自己的目標）：

```sh
saipen init
saipen goal set "Improve the parser" --accept "all fixtures pass"
```

```sh
saipen check
saipen goal done
saipen
```

在 Claude Code 中，從固定的安裝位置執行 `saipen init --claude`。在聊天輸入 `cc <任務>`，恢復時輸入 `cc`。其他助理可在工作階段開始時讀取 `saipen` 的輸出。

## 重要事項

SAIPEN 不是模型，也不是背景執行代理；工作階段結束後工作就會停止。驗證只證明指令實際檢查的內容。0.0.1 是新一代版本，不修改舊 `.saipen/`。停用時請將 `.saipen0/` 改名為 `.saipen0-off/`，不要刪除記憶。

## 深入了解

[Technical reference (EN)](../../README.reference.md) · [Interface (EN)](../../docs/INTERFACE.md) · [Handoffs (EN)](../../docs/HANDOFF.md) · [Benchmark (EN)](../../docs/BENCHMARK.md) · [Migration (EN)](../../docs/MIGRATION.md) · [Issues](https://github.com/vacterro/saipen/issues)

[MIT](../../LICENSE) · [English technical reference / Translation feedback](../../README.reference.md)
