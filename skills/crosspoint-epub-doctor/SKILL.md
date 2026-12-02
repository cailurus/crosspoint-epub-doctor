---
name: crosspoint-epub-doctor
description: >-
  Diagnose and repair EPUB books before transferring them to e-readers running
  CrossPoint Reader firmware (such as Xteink X3 / X4). Use when checking or
  fixing "Failed to index - invalid book" errors, blurry cover/illustration
  images (Progressive JPEG SOF2), malformed XHTML chapters, unsupported image
  encodings, oversized covers, DRM/encryption, or other CrossPoint EPUB issues.
---

# CrossPoint EPUB Doctor

Audit and fix EPUB files for e-readers running [CrossPoint Reader](https://github.com/crosspoint-reader/crosspoint-reader) firmware (ESP32-C3 / Xteink X3, X4, and other FreeInk devices).

## When to Use

- The user wants to check one or more `.epub` files before transferring them to a CrossPoint device.
- A book shows **`Failed to index - invalid book`** on the device (or fails on cover/copyright/chapter 1 while later chapters work).
- A book's **cover or illustration looks unusually blurry** on the e-reader even though it looks sharp on desktop (typically Progressive JPEG `SOF2` decoded at 1/8 resolution by `JPEGDEC`).
- A book takes a very long time to generate its cover or fails to display embedded images.

## Workflow

Always locate the bundled script next to this `SKILL.md`:

```bash
SCRIPT="<path-to-this-skill>/scripts/crosspoint_epub_doctor.py"
```

### 1. Audit First (Read-Only, Zero Dependencies)

Run `audit` on the target `.epub` file(s) or directory:

```bash
python3 "$SCRIPT" audit <file-or-dir> [<more-paths>...]
# Add --json for structured output
```

What `audit` checks (matching CrossPoint's on-device constraints):
1. **Strict `expat` XML validation** on OPF, NCX, and **all OPF `spine` chapters** (including extensionless chapter files like `Chapter_2`) in both plain and namespace-aware modes — pinpoints the exact file, line, column, and snippet that triggers `Failed to index - invalid book`.
2. **Image encoding inspection** across all embedded images:
   - **Progressive JPEG (`SOF2`)**: CrossPoint's `JPEGDEC` forces `JPEG_SCALE_EIGHTH` (1/8 resolution), making covers/images severely blurry.
   - **CMYK JPEG**, **WebP / AVIF**, **interlaced PNG / GIF**, or **mismatched magic bytes**.
   - **Oversized images** (> 1800 px wide, > 2400 px tall, or > 500 KB) that slow down first-time cover/page rendering.
3. **Container & metadata checks**:
   - `mimetype` ordering & uncompressed `ZIP_STORED` requirement, unsupported ZIP compression methods, `META-INF/encryption.xml` (distinguishing font obfuscation from DRM).
   - Non-UTF-8 files, oversized single chapters (> 300 KB), missing spine or image references, embedded fonts (unused on ESP32-C3), and filenames containing extra scripts (e.g. Hangul in a Chinese book) that may render as boxes when only a Simplified Chinese SD font is installed.

### 2. Summarize Clearly Before Modifying

Report a concise table/list per book covering:
- Indexing (`expat` XML) errors (exact chapter + line + cause)
- Image encoding problems (especially Progressive JPEG `SOF2` on covers)
- Notable hints (oversized cover, extensionless chapters, filename scripts)

If the user asked only to inspect, stop here and offer to run `fix`.

### 3. Repair Cleanly (Preserve Originals)

When the user asks to fix the book(s), run:

```bash
python3 "$SCRIPT" fix <book.epub>
# Optional flags:
#   --output <path>       Write to a specific path (default: "<stem> [fixed].epub")
#   --max-width <px>      Also downscale oversized images (e.g. 528 for X3, 480 for X4)
#   --quality <1-95>      Baseline JPEG quality (default: 92)
#   --clean-filename      Strip Z-Library suffixes and tidy the output filename
#   --in-place            Overwrite the original file (only if explicitly requested)
```

What `fix` does automatically:
- **Never modifies the original file** unless `--in-place` is explicitly passed.
- **Fixes malformed XHTML** using pure Python stdlib (resolving HTML named entities, escaping bare `&`, closing HTML void elements like `<br>`, and closing unclosed parent/wrapper tags in LIFO order while preserving XML declarations and CDATA) — or `lxml` / `bs4` if needed. Every repaired chapter is strictly re-validated with `xml.parsers.expat`.
- **Fixes Progressive (`SOF2`) / CMYK / interlaced / WebP images** into verified **Baseline (`SOF0`) RGB JPEG**, automatically choosing the best available backend on the host:
  1. `Pillow` (`PIL.Image`)
  2. macOS built-in `sips` (via lossless PNG round-trip so ImageIO emits true `SOF0`)
  3. ImageMagick (`magick` / `convert -interlace none`)
  4. `ffmpeg`
- **Re-packages cleanly** with `mimetype` first (`ZIP_STORED`) and runs a full post-write `audit` check before reporting success.

### 4. Manual Fallback & Device Tips

- **If automatic XML repair declines a heavily broken chapter**: inspect the exact line & snippet reported by `audit`, make a minimal targeted XML fix to that chapter without dropping text, repackage, and re-run `audit` to confirm 0 `expat` errors.
- **If no image backend is installed on Linux/Windows**: tell the user to install `pip install pillow` (or ImageMagick) and re-run `fix`, or run the book through CrossPoint's browser-side EPUB Optimizer.
- **Replacing a book already on the device**: remind the user that if they replace an existing book whose cover was previously blurry, they should run **Settings → Reader → Clear Reading Cache** (or delete the old book first) so CrossPoint regenerates the cached cover `.bmp`.
