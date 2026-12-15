<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../../assets/saipen-wordmark-dark.png">
  <img src="../../assets/saipen-wordmark-light.png" alt="SAIPEN" width="480">
</picture>

# الذكاء الاصطناعي يفكر، وSAIPEN يتذكر.

[![Rust](https://img.shields.io/badge/Rust-1.89%2B-D4B86A?style=flat-square&logo=rust&logoColor=white)](../../Cargo.toml) [![dependencies](https://img.shields.io/badge/dependencies-0-D4B86A?style=flat-square)](../../Cargo.lock) [![license](https://img.shields.io/badge/license-MIT-D4B86A?style=flat-square)](../../LICENSE)

[English](../../README.md) · [Eesti](../../docs/readme/et.md) · [Русский](../../docs/readme/ru.md) · [Дедовский](../../docs/readme/ru-ded.md) · [Українська](../../docs/readme/uk.md) · [日本語](../../docs/readme/ja.md) · [简体中文](../../docs/readme/zh-Hans.md) · [繁體中文](../../docs/readme/zh-Hant.md) · [Español](../../docs/readme/es.md) · [Français](../../docs/readme/fr.md) · [Deutsch](../../docs/readme/de.md) · [Português (Brasil)](../../docs/readme/pt-BR.md) · [Italiano](../../docs/readme/it.md) · [한국어](../../docs/readme/ko.md) · **العربية** · [हिन्दी](../../docs/readme/hi.md) · [Türkçe](../../docs/readme/tr.md) · [Polski](../../docs/readme/pl.md) · [Bahasa Indonesia](../../docs/readme/id.md) · [Tiếng Việt](../../docs/readme/vi.md) · [Nederlands](../../docs/readme/nl.md)
</div>

---

هل ينسى مساعد البرمجة المتطلبات بعد إعادة تشغيل الجلسة؟ يحفظ SAIPEN الهدف والتقدم ونتائج التحقق داخل المشروع لكي تتابع الجلسة التالية العمل.

## ماذا يفعل؟

يحفظ الهدف الأصلي ونقطة الاستئناف والمعرفة القابلة لإعادة الاستخدام. ويربط نتائج التحقق ببصمة شجرة الملفات، فلا يُعد نجاح اختبار قديم دليلاً على صحة الشفرة الجديدة.

## ابدأ هنا

ثبّت Rust 1.89 أو أحدث. تقوم الأوامر الثلاثة الأولى بتنزيل SAIPEN وتثبيته، ثم انتقل إلى مشروعك. أضف أوامر التحقق الفعلية إلى `.saipen0/checks`، أمراً واحداً في كل سطر.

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

في Claude Code شغّل `saipen init --claude` من تثبيت ثابت. اكتب `cc <المهمة>` في المحادثة أو `cc` للاستئناف. وفي الأدوات الأخرى، قدّم ناتج `saipen` عند بداية الجلسة.

## معلومات مهمة

SAIPEN ليس نموذجاً ولا وكيلاً يعمل في الخلفية. يتوقف العمل بانتهاء الجلسة. لا يثبت التحقق إلا ما فحصه فعلياً. الإصدار 0.0.1 جيل جديد لا يغيّر `.saipen/`. للتعطيل، غيّر اسم `.saipen0/` إلى `.saipen0-off/` ولا تحذف الذاكرة.

## اقرأ المزيد

[Technical reference (EN)](../../README.reference.md) · [Interface (EN)](../../docs/INTERFACE.md) · [Handoffs (EN)](../../docs/HANDOFF.md) · [Benchmark (EN)](../../docs/BENCHMARK.md) · [Migration (EN)](../../docs/MIGRATION.md) · [Issues](https://github.com/vacterro/saipen/issues)

[MIT](../../LICENSE) · [English technical reference / Translation feedback](../../README.reference.md)
