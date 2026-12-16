<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../../assets/saipen-wordmark-dark.png">
  <img src="../../assets/saipen-wordmark-light.png" alt="SAIPEN" width="480">
</picture>

# AI suy nghĩ. SAIPEN ghi nhớ.

[![Rust](https://img.shields.io/badge/Rust-1.89%2B-D4B86A?style=flat-square&logo=rust&logoColor=white)](../../Cargo.toml) [![dependencies](https://img.shields.io/badge/dependencies-0-D4B86A?style=flat-square)](../../Cargo.lock) [![license](https://img.shields.io/badge/license-MIT-D4B86A?style=flat-square)](../../LICENSE)

[English](../../README.md) · [Eesti](../../docs/readme/et.md) · [Русский](../../docs/readme/ru.md) · [Дедовский](../../docs/readme/ru-ded.md) · [Українська](../../docs/readme/uk.md) · [日本語](../../docs/readme/ja.md) · [简体中文](../../docs/readme/zh-Hans.md) · [繁體中文](../../docs/readme/zh-Hant.md) · [Español](../../docs/readme/es.md) · [Français](../../docs/readme/fr.md) · [Deutsch](../../docs/readme/de.md) · [Português (Brasil)](../../docs/readme/pt-BR.md) · [Italiano](../../docs/readme/it.md) · [한국어](../../docs/readme/ko.md) · [العربية](../../docs/readme/ar.md) · [हिन्दी](../../docs/readme/hi.md) · [Türkçe](../../docs/readme/tr.md) · [Polski](../../docs/readme/pl.md) · [Bahasa Indonesia](../../docs/readme/id.md) · **Tiếng Việt** · [Nederlands](../../docs/readme/nl.md)
</div>

---

Trợ lý lập trình quên yêu cầu sau khi khởi động lại phiên làm việc? SAIPEN lưu mục tiêu, tiến độ và kết quả kiểm tra trong dự án để phiên tiếp theo có thể tiếp tục công việc.

## SAIPEN làm gì?

Lưu mục tiêu ban đầu, điểm tiếp tục và kiến thức có thể tái sử dụng. Kết quả kiểm tra gắn với dấu vân tay của cây tệp: kiểm tra cũ thành công không chứng minh mã mới đúng.

## Bắt đầu nhanh

Cài Rust 1.89 trở lên. Ba lệnh đầu tải và cài đặt SAIPEN; sau đó chuyển sang dự án của bạn. Thêm các lệnh kiểm tra thực tế vào `.saipen0/checks`, mỗi dòng một lệnh.

```sh
git clone https://github.com/vacterro/saipen.git
cd saipen
cargo install --path . --locked
```

> [!NOTE]
> **Windows:** Toolchain mặc định của Rust liên kết bằng Visual Studio C++ Build Tools. Không có chúng, `cargo install` dừng với `linker link.exe not found`. Hãy cài Build Tools (workload «Desktop development with C++») hoặc dùng toolchain GNU tự chứa của Rust thay thế:
> `rustup toolchain install stable-x86_64-pc-windows-gnu --profile minimal` rồi `cargo +stable-x86_64-pc-windows-gnu install --path . --locked`

Trong thư mục dự án của bạn (thay mục tiêu ví dụ bằng mục tiêu của bạn):

```sh
saipen init
saipen goal set "Improve the parser" --accept "all fixtures pass"
```

```sh
saipen check
saipen goal done
saipen
```

Trong Claude Code, chạy `saipen init --claude` từ vị trí cài đặt ổn định. Nhập `cc <nhiệm vụ>` trong chat hoặc `cc` để tiếp tục. Với trợ lý khác, cung cấp đầu ra của `saipen` khi bắt đầu phiên.

## Điều cần biết

SAIPEN không phải mô hình hay tác nhân chạy nền. Công việc dừng khi phiên kết thúc. Kiểm tra chỉ chứng minh những gì thực sự được kiểm tra. 0.0.1 là thế hệ mới, không sửa `.saipen/` cũ. Để tắt, đổi tên `.saipen0/` thành `.saipen0-off/`, đừng xóa bộ nhớ.

## Đọc thêm

[Technical reference (EN)](../../README.reference.md) · [Interface (EN)](../../docs/INTERFACE.md) · [Handoffs (EN)](../../docs/HANDOFF.md) · [Benchmark (EN)](../../docs/BENCHMARK.md) · [Migration (EN)](../../docs/MIGRATION.md) · [Issues](https://github.com/vacterro/saipen/issues)

[MIT](../../LICENSE) · [English technical reference / Translation feedback](../../README.reference.md)
