<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../../assets/saipen-wordmark-dark.png">
  <img src="../../assets/saipen-wordmark-light.png" alt="SAIPEN" width="480">
</picture>

# L’IA réfléchit. SAIPEN se souvient.

[![Rust](https://img.shields.io/badge/Rust-1.89%2B-D4B86A?style=flat-square&logo=rust&logoColor=white)](../../Cargo.toml) [![dependencies](https://img.shields.io/badge/dependencies-0-D4B86A?style=flat-square)](../../Cargo.lock) [![license](https://img.shields.io/badge/license-MIT-D4B86A?style=flat-square)](../../LICENSE)

[English](../../README.md) · [Eesti](../../docs/readme/et.md) · [Русский](../../docs/readme/ru.md) · [Дедовский](../../docs/readme/ru-ded.md) · [Українська](../../docs/readme/uk.md) · [日本語](../../docs/readme/ja.md) · [简体中文](../../docs/readme/zh-Hans.md) · [繁體中文](../../docs/readme/zh-Hant.md) · [Español](../../docs/readme/es.md) · **Français** · [Deutsch](../../docs/readme/de.md) · [Português (Brasil)](../../docs/readme/pt-BR.md) · [Italiano](../../docs/readme/it.md) · [한국어](../../docs/readme/ko.md) · [العربية](../../docs/readme/ar.md) · [हिन्दी](../../docs/readme/hi.md) · [Türkçe](../../docs/readme/tr.md) · [Polski](../../docs/readme/pl.md) · [Bahasa Indonesia](../../docs/readme/id.md) · [Tiếng Việt](../../docs/readme/vi.md) · [Nederlands](../../docs/readme/nl.md)
</div>

---

Votre agent de code oublie les exigences après un redémarrage ? SAIPEN conserve l’objectif, l’avancement et les résultats des vérifications dans le projet pour que la prochaine session puisse reprendre le travail.

## À quoi sert-il ?

Il conserve l’objectif initial, le point de reprise et les connaissances réutilisables. Les vérifications sont liées à une empreinte de l’arborescence : une ancienne réussite ne prouve pas que le nouveau code est correct.

## Premiers pas

Installez Rust 1.89 ou une version ultérieure. Les trois premières commandes téléchargent et installent SAIPEN ; placez-vous ensuite dans votre projet. Ajoutez vos commandes de vérification à `.saipen0/checks`, une par ligne.

```sh
git clone https://github.com/vacterro/saipen.git
cd saipen
cargo install --path . --locked
```

> [!NOTE]
> **Windows:** La toolchain par défaut de Rust effectue l’édition de liens avec les Visual Studio C++ Build Tools. Sans elles, `cargo install` s’arrête avec `linker link.exe not found`. Installez les Build Tools (la charge de travail « Desktop development with C++ ») ou utilisez plutôt la toolchain GNU autonome de Rust :
> `rustup toolchain install stable-x86_64-pc-windows-gnu --profile minimal` puis `cargo +stable-x86_64-pc-windows-gnu install --path . --locked`

Dans le dossier de votre projet (remplacez l’objectif d’exemple par le vôtre) :

```sh
saipen init
saipen goal set "Improve the parser" --accept "all fixtures pass"
```

```sh
saipen check
saipen goal done
saipen
```

Avec Claude Code, lancez `saipen init --claude` depuis une installation stable. Saisissez `cc <tâche>` dans le chat, ou `cc` pour reprendre. Pour les autres agents, fournissez la sortie de `saipen` au début de la session.

## À savoir

SAIPEN n’est ni un modèle ni un agent d’arrière-plan. Le travail s’arrête avec la session. Une vérification ne prouve que ce qu’elle examine réellement. La version 0.0.1 est une nouvelle génération ; l’ancien `.saipen/` reste intact. Pour désactiver SAIPEN, renommez `.saipen0/` en `.saipen0-off/` sans effacer la mémoire.

## En savoir plus

[Technical reference (EN)](../../README.reference.md) · [Interface (EN)](../../docs/INTERFACE.md) · [Handoffs (EN)](../../docs/HANDOFF.md) · [Benchmark (EN)](../../docs/BENCHMARK.md) · [Migration (EN)](../../docs/MIGRATION.md) · [Issues](https://github.com/vacterro/saipen/issues)

[MIT](../../LICENSE) · [English technical reference / Translation feedback](../../README.reference.md)
