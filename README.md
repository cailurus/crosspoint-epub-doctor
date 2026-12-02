# crosspoint-epub-doctor

An Agent Skill for diagnosing and fixing EPUB books before transferring them to e-readers running [CrossPoint Reader](https://github.com/crosspoint-reader/crosspoint-reader) firmware (such as Xteink X3 / X4).

这是一个面向 [CrossPoint Reader](https://github.com/crosspoint-reader/crosspoint-reader) 固件（如阅星曈 X3 / X4）的 **AI Agent Skill**，用于在传书前一键体检并修复 EPUB 电子书的常见兼容性问题。

## Why this exists / 使用背景

On resource-constrained e-readers like ESP32-C3 (Xteink X3 / X4), CrossPoint Reader uses a strict streaming XML parser (`expat`) and memory-bounded image decoders (`JPEGDEC`). Many EPUB files that open fine on phones or desktop apps fail or look broken on the device:

- **`Failed to index - invalid book`**: caused by malformed XHTML chapters (commonly unclosed `<div>`/`<section>` tags on copyright pages, unclosed `<br>` tags, bare `&`, or HTML named entities like `&nbsp;`).
- **Severely blurry covers or illustrations**: caused by **Progressive JPEG (`SOF2`)**, which `JPEGDEC` is forced to decode at 1/8 resolution on ESP32-C3.
- **Other device pitfalls**: unsupported formats (WebP, CMYK JPEG, interlaced PNG/GIF), oversized cover images that stall indexing, extensionless spine chapter files, DRM/encryption, or filenames containing scripts missing from the installed SD font.

Handing this skill to your AI coding/chat agent (Codex, Antigravity, Claude Code, Cursor, etc.) lets it accurately diagnose EPUB files locally and generate clean, device-ready copies without touching the originals.

## Quick Start / 安装与使用

### Install as an Agent Skill

```bash
# Clone into your local workspace
git clone https://github.com/cailurus/crosspoint-epub-doctor.git

# Symlink into the shared Agent Skills directory (works with Codex, Antigravity, etc.)
mkdir -p ~/.agents/skills
ln -s "$(pwd)/crosspoint-epub-doctor/skills/crosspoint-epub-doctor" ~/.agents/skills/crosspoint-epub-doctor
```

Or with [`skills`](https://github.com/vercel-labs/skills):

```bash
npx skills add cailurus/crosspoint-epub-doctor
```

Once installed, simply ask your AI agent things like:

- *"Check the EPUB files in my Downloads folder for CrossPoint X3 issues."*
- *"帮我体检一下下载目录里的几本 epub，看看传到阅星曈 X3 会不会报错或封面模糊，顺手修一下。"*

### Direct CLI Usage

```bash
# Audit one or more EPUBs (Python 3 stdlib only, zero external dependencies)
python3 skills/crosspoint-epub-doctor/scripts/crosspoint_epub_doctor.py audit ~/Downloads/

# Repair issues into clean "[fixed].epub" copies (originals untouched)
python3 skills/crosspoint-epub-doctor/scripts/crosspoint_epub_doctor.py fix ~/Downloads/book.epub
```

## Dependencies / 依赖说明

- **Diagnosis (`audit`) & XML repair**: **Python 3 standard library only** (zero `pip` / `npm` packages).
- **Image repair (Progressive JPEG → Baseline JPEG, etc.)**: automatically uses **macOS built-in `sips`** (zero install), or detects `Pillow`, `ImageMagick` (`magick`/`convert`), or `ffmpeg` on Linux/Windows.

## License

MIT
