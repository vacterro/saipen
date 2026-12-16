<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../../assets/saipen-wordmark-dark.png">
  <img src="../../assets/saipen-wordmark-light.png" alt="SAIPEN" width="480">
</picture>

# AI सोचता है। SAIPEN याद रखता है।

[![Rust](https://img.shields.io/badge/Rust-1.89%2B-D4B86A?style=flat-square&logo=rust&logoColor=white)](../../Cargo.toml) [![dependencies](https://img.shields.io/badge/dependencies-0-D4B86A?style=flat-square)](../../Cargo.lock) [![license](https://img.shields.io/badge/license-MIT-D4B86A?style=flat-square)](../../LICENSE)

[English](../../README.md) · [Eesti](../../docs/readme/et.md) · [Русский](../../docs/readme/ru.md) · [Дедовский](../../docs/readme/ru-ded.md) · [Українська](../../docs/readme/uk.md) · [日本語](../../docs/readme/ja.md) · [简体中文](../../docs/readme/zh-Hans.md) · [繁體中文](../../docs/readme/zh-Hant.md) · [Español](../../docs/readme/es.md) · [Français](../../docs/readme/fr.md) · [Deutsch](../../docs/readme/de.md) · [Português (Brasil)](../../docs/readme/pt-BR.md) · [Italiano](../../docs/readme/it.md) · [한국어](../../docs/readme/ko.md) · [العربية](../../docs/readme/ar.md) · **हिन्दी** · [Türkçe](../../docs/readme/tr.md) · [Polski](../../docs/readme/pl.md) · [Bahasa Indonesia](../../docs/readme/id.md) · [Tiếng Việt](../../docs/readme/vi.md) · [Nederlands](../../docs/readme/nl.md)
</div>

---

क्या आपका कोडिंग एजेंट सत्र दोबारा शुरू होने पर ज़रूरतें भूल जाता है? SAIPEN लक्ष्य, प्रगति और जाँच के नतीजे प्रोजेक्ट में सहेजता है ताकि अगला सत्र काम जारी रख सके।

## यह क्या करता है?

मूल लक्ष्य, दोबारा शुरू करने का बिंदु और उपयोगी ज्ञान सुरक्षित रखता है। जाँच के नतीजों को फ़ाइल ट्री के फ़िंगरप्रिंट से जोड़ता है, ताकि पुराने सफल टेस्ट नए कोड की शुद्धता का प्रमाण न बनें।

## शुरुआत करें

Rust 1.89 या नया संस्करण इंस्टॉल करें। पहली तीन कमांड SAIPEN को डाउनलोड और इंस्टॉल करती हैं; फिर अपने प्रोजेक्ट में जाएँ। `.saipen0/checks` में असली जाँच कमांड एक-एक पंक्ति में जोड़ें।

```sh
git clone https://github.com/vacterro/saipen.git
cd saipen
cargo install --path . --locked
```

> [!NOTE]
> **Windows:** Rust की डिफ़ॉल्ट टूलचेन Visual Studio C++ Build Tools के साथ लिंक करती है। इनके बिना `cargo install` `linker link.exe not found` के साथ रुक जाता है। Build Tools (वर्कलोड «Desktop development with C++») इंस्टॉल करें, या इसके बजाय Rust की सेल्फ-कंटेन्ड GNU टूलचेन इस्तेमाल करें:
> `rustup toolchain install stable-x86_64-pc-windows-gnu --profile minimal` और फिर `cargo +stable-x86_64-pc-windows-gnu install --path . --locked`

अपने प्रोजेक्ट की डायरेक्टरी में (उदाहरण लक्ष्य की जगह अपना लक्ष्य लिखें):

```sh
saipen init
saipen goal set "Improve the parser" --accept "all fixtures pass"
```

```sh
saipen check
saipen goal done
saipen
```

Claude Code में स्थायी इंस्टॉलेशन से `saipen init --claude` चलाएँ। चैट में `cc <कार्य>` लिखें और काम जारी रखने के लिए `cc` लिखें। अन्य एजेंटों को सत्र की शुरुआत में `saipen` का आउटपुट दें।

## ध्यान दें

SAIPEN कोई मॉडल या बैकग्राउंड एजेंट नहीं है। सत्र समाप्त होते ही काम रुक जाता है। जाँच केवल उसी चीज़ को प्रमाणित करती है जिसे वह जाँचती है। 0.0.1 नई पीढ़ी है और पुराने `.saipen/` को नहीं बदलती। बंद करने के लिए `.saipen0/` का नाम `.saipen0-off/` करें, मेमोरी न मिटाएँ।

## और पढ़ें

[Technical reference (EN)](../../README.reference.md) · [Interface (EN)](../../docs/INTERFACE.md) · [Handoffs (EN)](../../docs/HANDOFF.md) · [Benchmark (EN)](../../docs/BENCHMARK.md) · [Migration (EN)](../../docs/MIGRATION.md) · [Issues](https://github.com/vacterro/saipen/issues)

[MIT](../../LICENSE) · [English technical reference / Translation feedback](../../README.reference.md)
