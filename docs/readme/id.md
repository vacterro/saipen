<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../../assets/saipen-wordmark-dark.png">
  <img src="../../assets/saipen-wordmark-light.png" alt="SAIPEN" width="480">
</picture>

# AI berpikir. SAIPEN mengingat.

[![Rust](https://img.shields.io/badge/Rust-1.89%2B-D4B86A?style=flat-square&logo=rust&logoColor=white)](../../Cargo.toml) [![dependencies](https://img.shields.io/badge/dependencies-0-D4B86A?style=flat-square)](../../Cargo.lock) [![license](https://img.shields.io/badge/license-MIT-D4B86A?style=flat-square)](../../LICENSE)

[English](../../README.md) · [Eesti](../../docs/readme/et.md) · [Русский](../../docs/readme/ru.md) · [Дедовский](../../docs/readme/ru-ded.md) · [Українська](../../docs/readme/uk.md) · [日本語](../../docs/readme/ja.md) · [简体中文](../../docs/readme/zh-Hans.md) · [繁體中文](../../docs/readme/zh-Hant.md) · [Español](../../docs/readme/es.md) · [Français](../../docs/readme/fr.md) · [Deutsch](../../docs/readme/de.md) · [Português (Brasil)](../../docs/readme/pt-BR.md) · [Italiano](../../docs/readme/it.md) · [한국어](../../docs/readme/ko.md) · [العربية](../../docs/readme/ar.md) · [हिन्दी](../../docs/readme/hi.md) · [Türkçe](../../docs/readme/tr.md) · [Polski](../../docs/readme/pl.md) · **Bahasa Indonesia** · [Tiếng Việt](../../docs/readme/vi.md) · [Nederlands](../../docs/readme/nl.md)
</div>

---

Agen pemrograman Anda lupa persyaratan setelah sesi dimulai ulang? SAIPEN menyimpan tujuan, kemajuan, dan hasil pemeriksaan di dalam proyek agar sesi berikutnya dapat melanjutkan pekerjaan.

## Apa fungsinya?

Menyimpan tujuan asli, titik melanjutkan pekerjaan, dan pengetahuan yang dapat digunakan kembali. Hasil pemeriksaan diikat ke sidik jari pohon berkas sehingga tes lama yang lulus bukan bukti bahwa kode baru benar.

## Mulai cepat

Instal Rust 1.89 atau lebih baru. Tiga perintah pertama mengunduh dan memasang SAIPEN; setelah itu masuk ke proyek Anda. Tambahkan perintah pemeriksaan yang sebenarnya ke `.saipen0/checks`, satu per baris.

```sh
git clone https://github.com/vacterro/saipen.git
cd saipen
cargo install --path . --locked
```

> [!NOTE]
> **Windows:** Toolchain default Rust menautkan dengan Visual Studio C++ Build Tools. Tanpanya, `cargo install` berhenti dengan `linker link.exe not found`. Pasang Build Tools (workload «Desktop development with C++»), atau gunakan toolchain GNU mandiri milik Rust sebagai gantinya:
> `rustup toolchain install stable-x86_64-pc-windows-gnu --profile minimal` lalu `cargo +stable-x86_64-pc-windows-gnu install --path . --locked`

Di direktori proyek Anda (ganti contoh tujuan dengan tujuan Anda):

```sh
saipen init
saipen goal set "Improve the parser" --accept "all fixtures pass"
```

```sh
saipen check
saipen goal done
saipen
```

Di Claude Code, jalankan `saipen init --claude` dari instalasi yang stabil. Ketik `cc <tugas>` di chat atau `cc` untuk melanjutkan. Untuk agen lain, berikan keluaran `saipen` saat sesi dimulai.

## Hal penting

SAIPEN bukan model atau agen latar belakang. Pekerjaan berhenti saat sesi berakhir. Pemeriksaan hanya membuktikan hal yang benar-benar diperiksa. 0.0.1 merupakan generasi baru dan tidak mengubah `.saipen/`. Untuk menonaktifkannya, ubah nama `.saipen0/` menjadi `.saipen0-off/`, jangan hapus memorinya.

## Baca lebih lanjut

[Technical reference (EN)](../../README.reference.md) · [Interface (EN)](../../docs/INTERFACE.md) · [Handoffs (EN)](../../docs/HANDOFF.md) · [Benchmark (EN)](../../docs/BENCHMARK.md) · [Migration (EN)](../../docs/MIGRATION.md) · [Issues](https://github.com/vacterro/saipen/issues)

[MIT](../../LICENSE) · [English technical reference / Translation feedback](../../README.reference.md)
