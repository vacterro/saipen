<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../../assets/saipen-wordmark-dark.png">
  <img src="../../assets/saipen-wordmark-light.png" alt="SAIPEN" width="480">
</picture>

# AI が考え、SAIPEN が覚える。

[![Rust](https://img.shields.io/badge/Rust-1.89%2B-D4B86A?style=flat-square&logo=rust&logoColor=white)](../../Cargo.toml) [![dependencies](https://img.shields.io/badge/dependencies-0-D4B86A?style=flat-square)](../../Cargo.lock) [![license](https://img.shields.io/badge/license-MIT-D4B86A?style=flat-square)](../../LICENSE)

[English](../../README.md) · [Eesti](../../docs/readme/et.md) · [Русский](../../docs/readme/ru.md) · [Дедовский](../../docs/readme/ru-ded.md) · [Українська](../../docs/readme/uk.md) · **日本語** · [简体中文](../../docs/readme/zh-Hans.md) · [繁體中文](../../docs/readme/zh-Hant.md) · [Español](../../docs/readme/es.md) · [Français](../../docs/readme/fr.md) · [Deutsch](../../docs/readme/de.md) · [Português (Brasil)](../../docs/readme/pt-BR.md) · [Italiano](../../docs/readme/it.md) · [한국어](../../docs/readme/ko.md) · [العربية](../../docs/readme/ar.md) · [हिन्दी](../../docs/readme/hi.md) · [Türkçe](../../docs/readme/tr.md) · [Polski](../../docs/readme/pl.md) · [Bahasa Indonesia](../../docs/readme/id.md) · [Tiếng Việt](../../docs/readme/vi.md) · [Nederlands](../../docs/readme/nl.md)
</div>

---

セッションを再開したら、AI エージェントが前の要件を忘れていた。そんな経験はありませんか？ SAIPEN は目標、進捗、検証結果をプロジェクト内に保存し、次のセッションで作業を引き継げるようにします。

## できること

元の目標、再開地点、役立つ知識を保存します。検証結果をファイルツリーの指紋に結び付け、古い成功結果を新しいコードの証明として扱いません。

## はじめ方

Rust 1.89 以降を用意してください。最初の3つのコマンドで取得・インストールし、その後自分のプロジェクトに移動します。`.saipen0/checks` に実際の検証コマンドを1行ずつ追加してください。

```sh
git clone https://github.com/vacterro/saipen.git
cd saipen
cargo install --path . --locked
```

> [!NOTE]
> **Windows:** Rust のデフォルトツールチェーンは Visual Studio C++ Build Tools とリンクします。これらがないと `cargo install` は `linker link.exe not found` で停止します。Build Tools（「Desktop development with C++」ワークロード）をインストールするか、代わりに Rust の自己完結型 GNU ツールチェーンを使用してください:
> `rustup toolchain install stable-x86_64-pc-windows-gnu --profile minimal` を実行し、次に `cargo +stable-x86_64-pc-windows-gnu install --path . --locked`

自分のプロジェクトのディレクトリで実行します（目標は自分のものに置き換えてください）：

```sh
saipen init
saipen goal set "Improve the parser" --accept "all fixtures pass"
```

```sh
saipen check
saipen goal done
saipen
```

Claude Code では固定のインストール先から `saipen init --claude` を実行し、チャットで `cc <タスク>`、再開時は `cc` と入力します。他のエージェントにはセッション開始時に `saipen` の出力を渡します。

## 知っておきたいこと

SAIPEN はモデルでもバックグラウンド実行エージェントでもありません。セッションが終了すると作業も停止します。検証が証明するのは実際に確認した範囲だけです。0.0.1 は新世代で、旧 `.saipen/` は変更しません。無効化するには `.saipen0/` を `.saipen0-off/` に改名し、記憶は削除しないでください。

## 詳しく読む

[Technical reference (EN)](../../README.reference.md) · [Interface (EN)](../../docs/INTERFACE.md) · [Handoffs (EN)](../../docs/HANDOFF.md) · [Benchmark (EN)](../../docs/BENCHMARK.md) · [Migration (EN)](../../docs/MIGRATION.md) · [Issues](https://github.com/vacterro/saipen/issues)

[MIT](../../LICENSE) · [English technical reference / Translation feedback](../../README.reference.md)
