<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../../assets/saipen-wordmark-dark.png">
  <img src="../../assets/saipen-wordmark-light.png" alt="SAIPEN" width="480">
</picture>

# Yapay zekâ düşünür. SAIPEN hatırlar.

[![Rust](https://img.shields.io/badge/Rust-1.89%2B-D4B86A?style=flat-square&logo=rust&logoColor=white)](../../Cargo.toml) [![dependencies](https://img.shields.io/badge/dependencies-0-D4B86A?style=flat-square)](../../Cargo.lock) [![license](https://img.shields.io/badge/license-MIT-D4B86A?style=flat-square)](../../LICENSE)

[English](../../README.md) · [Eesti](../../docs/readme/et.md) · [Русский](../../docs/readme/ru.md) · [Дедовский](../../docs/readme/ru-ded.md) · [Українська](../../docs/readme/uk.md) · [日本語](../../docs/readme/ja.md) · [简体中文](../../docs/readme/zh-Hans.md) · [繁體中文](../../docs/readme/zh-Hant.md) · [Español](../../docs/readme/es.md) · [Français](../../docs/readme/fr.md) · [Deutsch](../../docs/readme/de.md) · [Português (Brasil)](../../docs/readme/pt-BR.md) · [Italiano](../../docs/readme/it.md) · [한국어](../../docs/readme/ko.md) · [العربية](../../docs/readme/ar.md) · [हिन्दी](../../docs/readme/hi.md) · **Türkçe** · [Polski](../../docs/readme/pl.md) · [Bahasa Indonesia](../../docs/readme/id.md) · [Tiếng Việt](../../docs/readme/vi.md) · [Nederlands](../../docs/readme/nl.md)
</div>

---

Kodlama ajanınız oturumu yeniden başlatınca gereksinimleri unutuyor mu? SAIPEN hedefi, ilerlemeyi ve doğrulama sonuçlarını projede saklar; sonraki oturum kaldığı yerden devam edebilir.

## Ne yapar?

İlk hedefi, devam noktasını ve yeniden kullanılabilir bilgileri korur. Doğrulama sonuçlarını dosya ağacının parmak izine bağlar; eski test başarısı yeni kodun doğruluğunu kanıtlamaz.

## Hızlı başlangıç

Rust 1.89 veya daha yenisini kurun. İlk üç komut SAIPEN'i indirip kurar; ardından kendi projenize geçin. Gerçek doğrulama komutlarını `.saipen0/checks` dosyasına her satıra bir tane ekleyin.

```sh
git clone https://github.com/vacterro/saipen.git
cd saipen
cargo install --path . --locked
```

> [!NOTE]
> **Windows:** Rust'ın varsayılan toolchain'i Visual Studio C++ Build Tools ile bağlantı kurar. Bunlar olmadan `cargo install` şu hatayla durur: `linker link.exe not found`. Build Tools'u („Desktop development with C++“ iş yükü) kurun veya bunun yerine Rust'ın kendi kendine yeten GNU toolchain'ini kullanın:
> `rustup toolchain install stable-x86_64-pc-windows-gnu --profile minimal` ve ardından `cargo +stable-x86_64-pc-windows-gnu install --path . --locked`

Kendi proje dizininizde (örnek hedefi kendi hedefinizle değiştirin):

```sh
saipen init
saipen goal set "Improve the parser" --accept "all fixtures pass"
```

```sh
saipen check
saipen goal done
saipen
```

Claude Code için sabit bir kurulumdan `saipen init --claude` çalıştırın. Sohbete `cc <görev>`, devam etmek için `cc` yazın. Diğer ajanlara oturum başında `saipen` çıktısını verin.

## Bilmeniz gerekenler

SAIPEN bir model ya da arka plan ajanı değildir. Oturum bittiğinde çalışma durur. Doğrulama yalnızca gerçekten denetlenen şeyi kanıtlar. 0.0.1 yeni nesildir; eski `.saipen/` değişmez. Devre dışı bırakmak için `.saipen0/` adını `.saipen0-off/` yapın, belleği silmeyin.

## Daha fazla bilgi

[Technical reference (EN)](../../README.reference.md) · [Interface (EN)](../../docs/INTERFACE.md) · [Handoffs (EN)](../../docs/HANDOFF.md) · [Benchmark (EN)](../../docs/BENCHMARK.md) · [Migration (EN)](../../docs/MIGRATION.md) · [Issues](https://github.com/vacterro/saipen/issues)

[MIT](../../LICENSE) · [English technical reference / Translation feedback](../../README.reference.md)
