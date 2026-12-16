<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../../assets/saipen-wordmark-dark.png">
  <img src="../../assets/saipen-wordmark-light.png" alt="SAIPEN" width="480">
</picture>

# AI는 생각하고, SAIPEN은 기억합니다.

[![Rust](https://img.shields.io/badge/Rust-1.89%2B-D4B86A?style=flat-square&logo=rust&logoColor=white)](../../Cargo.toml) [![dependencies](https://img.shields.io/badge/dependencies-0-D4B86A?style=flat-square)](../../Cargo.lock) [![license](https://img.shields.io/badge/license-MIT-D4B86A?style=flat-square)](../../LICENSE)

[English](../../README.md) · [Eesti](../../docs/readme/et.md) · [Русский](../../docs/readme/ru.md) · [Дедовский](../../docs/readme/ru-ded.md) · [Українська](../../docs/readme/uk.md) · [日本語](../../docs/readme/ja.md) · [简体中文](../../docs/readme/zh-Hans.md) · [繁體中文](../../docs/readme/zh-Hant.md) · [Español](../../docs/readme/es.md) · [Français](../../docs/readme/fr.md) · [Deutsch](../../docs/readme/de.md) · [Português (Brasil)](../../docs/readme/pt-BR.md) · [Italiano](../../docs/readme/it.md) · **한국어** · [العربية](../../docs/readme/ar.md) · [हिन्दी](../../docs/readme/hi.md) · [Türkçe](../../docs/readme/tr.md) · [Polski](../../docs/readme/pl.md) · [Bahasa Indonesia](../../docs/readme/id.md) · [Tiếng Việt](../../docs/readme/vi.md) · [Nederlands](../../docs/readme/nl.md)
</div>

---

세션을 다시 열었더니 코딩 에이전트가 요구 사항을 잊었나요? SAIPEN은 목표, 진행 상황, 검증 결과를 프로젝트에 저장하여 다음 세션에서 작업을 이어갈 수 있게 합니다.

## 무엇을 하나요?

원래 목표, 재개 지점, 재사용 가능한 지식을 보존합니다. 검증 결과를 파일 트리의 지문과 연결하여 이전 테스트 성공을 새 코드의 정확성으로 오인하지 않게 합니다.

## 빠른 시작

Rust 1.89 이상을 설치하세요. 처음 세 명령으로 SAIPEN을 내려받고 설치한 다음 자신의 프로젝트로 이동합니다. `.saipen0/checks`에 실제 검증 명령을 한 줄씩 추가하세요.

```sh
git clone https://github.com/vacterro/saipen.git
cd saipen
cargo install --path . --locked
```

> [!NOTE]
> **Windows:** Rust의 기본 툴체인은 Visual Studio C++ Build Tools와 링크합니다. 이것이 없으면 `cargo install`이 `linker link.exe not found` 오류로 중지됩니다. Build Tools(«Desktop development with C++» 워크로드)를 설치하거나, 대신 Rust의 자체 포함 GNU 툴체인을 사용하세요:
> `rustup toolchain install stable-x86_64-pc-windows-gnu --profile minimal` 실행 후 `cargo +stable-x86_64-pc-windows-gnu install --path . --locked`

자신의 프로젝트 디렉터리에서 실행하세요(예시 목표를 자신의 목표로 바꾸세요):

```sh
saipen init
saipen goal set "Improve the parser" --accept "all fixtures pass"
```

```sh
saipen check
saipen goal done
saipen
```

Claude Code에서는 안정적인 설치 경로에서 `saipen init --claude`를 실행하세요. 채팅에 `cc <작업>`을 입력하고 재개할 때는 `cc`를 입력합니다. 다른 에이전트에는 세션 시작 시 `saipen` 출력을 제공하세요.

## 알아둘 점

SAIPEN은 모델도 백그라운드 에이전트도 아닙니다. 세션이 끝나면 작업도 중단됩니다. 검증은 실제로 확인한 범위만 증명합니다. 0.0.1은 새 세대이며 기존 `.saipen/`을 수정하지 않습니다. 비활성화하려면 `.saipen0/`을 `.saipen0-off/`로 이름을 바꾸고 기억을 삭제하지 마세요.

## 자세히 보기

[Technical reference (EN)](../../README.reference.md) · [Interface (EN)](../../docs/INTERFACE.md) · [Handoffs (EN)](../../docs/HANDOFF.md) · [Benchmark (EN)](../../docs/BENCHMARK.md) · [Migration (EN)](../../docs/MIGRATION.md) · [Issues](https://github.com/vacterro/saipen/issues)

[MIT](../../LICENSE) · [English technical reference / Translation feedback](../../README.reference.md)
