#!/usr/bin/env python3
"""CrossPoint EPUB Doctor: audit and fix EPUB files for CrossPoint Reader devices.

Audit and XML repair rely ONLY on the Python 3 standard library.
Image conversion (e.g. Progressive SOF2 JPEG -> Baseline SOF0 JPEG) automatically
uses whichever backend is available: Pillow, macOS sips, ImageMagick, or ffmpeg.
"""

from __future__ import annotations

import argparse
import html.entities
import json
import os
import posixpath
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple
from xml.parsers import expat

HTML_VOID_ELEMENTS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
}
XML_PREDEFINED_ENTITIES = {"amp", "lt", "gt", "quot", "apos"}
IMG_EXTENSIONS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".avif", ".heic", ".svg")
FONT_EXTENSIONS = (".ttf", ".otf", ".woff", ".woff2", ".ttc")


@dataclass
class Issue:
    severity: str  # "error" | "warning" | "info"
    code: str
    message: str
    file: Optional[str] = None
    line: Optional[int] = None
    column: Optional[int] = None
    snippet: Optional[str] = None


@dataclass
class AuditReport:
    path: str
    size_bytes: int
    spine_count: int = 0
    image_count: int = 0
    cover_href: Optional[str] = None
    issues: List[Issue] = field(default_factory=list)

    @property
    def has_errors(self) -> bool:
        return any(i.severity == "error" for i in self.issues)

    @property
    def has_warnings(self) -> bool:
        return any(i.severity == "warning" for i in self.issues)

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "size_bytes": self.size_bytes,
            "spine_count": self.spine_count,
            "image_count": self.image_count,
            "cover_href": self.cover_href,
            "ok": not self.has_errors and not self.has_warnings,
            "issues": [
                {k: v for k, v in i.__dict__.items() if v is not None}
                for i in self.issues
            ],
        }


# ---------------------------------------------------------------------------
# Binary image header inspection (zero external dependencies)
# ---------------------------------------------------------------------------

def inspect_jpeg(data: bytes) -> Optional[Tuple[Optional[int], int, int, int]]:
    """Return (sof_marker, width, height, components) or None if not a JPEG."""
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return None
    i = 2
    n = len(data)
    while i < n - 1:
        while i < n and data[i] == 0xFF:
            i += 1
        if i >= n:
            break
        marker = data[i]
        i += 1
        if marker in (0xD9, 0xDA):  # EOI / SOS
            break
        if marker == 0x00 or marker == 0x01 or (0xD0 <= marker <= 0xD7):
            continue
        if i + 2 > n:
            break
        seg_len = (data[i] << 8) | data[i + 1]
        if seg_len < 2 or i + seg_len > n:
            break
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            if i + 8 <= n:
                height = (data[i + 3] << 8) | data[i + 4]
                width = (data[i + 5] << 8) | data[i + 6]
                comps = data[i + 7]
                return (marker, width, height, comps)
        i += seg_len
    return (None, 0, 0, 0)


def inspect_png(data: bytes) -> Optional[Tuple[int, int, int, int, int]]:
    """Return (width, height, bit_depth, color_type, interlace) or None."""
    if len(data) < 29 or data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        return None
    width, height = struct.unpack(">II", data[16:24])
    bit_depth, color_type, _comp, _filt, interlace = data[24:29]
    return (width, height, bit_depth, color_type, interlace)


def inspect_gif(data: bytes) -> Optional[Tuple[int, int, bool]]:
    """Return (width, height, interlaced) or None."""
    if len(data) < 10 or data[:6] not in (b"GIF87a", b"GIF89a"):
        return None
    width, height = struct.unpack("<HH", data[6:10])
    interlaced = False
    idx = data.find(b"\x2c", 13)
    if idx >= 0 and idx + 9 < len(data):
        interlaced = bool(data[idx + 9] & 0x40)
    return (width, height, interlaced)


# ---------------------------------------------------------------------------
# Strict Expat validation (matches CrossPoint's on-device parser)
# ---------------------------------------------------------------------------

def validate_xml_expat(raw: bytes) -> Optional[Tuple[str, int, int, str]]:
    """Return (mode, line, col, message) on first Expat error, or None if valid."""
    payload = raw[3:] if raw.startswith(b"\xef\xbb\xbf") else raw
    for mode, ns in (("plain", None), ("ns", " ")):
        parser = expat.ParserCreate(namespace_separator=ns)
        try:
            parser.Parse(payload, True)
        except expat.ExpatError as exc:
            return (mode, exc.lineno, exc.offset, str(exc))
    return None


def extract_line_snippet(text: str, line_no: int, radius: int = 2) -> str:
    lines = text.splitlines()
    start = max(1, line_no - radius)
    end = min(len(lines), line_no + radius)
    out = []
    for idx in range(start, end + 1):
        marker = ">>" if idx == line_no else "  "
        content = lines[idx - 1]
        if len(content) > 160:
            content = content[:157] + "..."
        out.append(f"{marker} {idx:4d}: {content}")
    return "\n".join(out)


# ---------------------------------------------------------------------------
# EPUB OPF / path helpers
# ---------------------------------------------------------------------------

def resolve_zip_path(base_file: str, href: str) -> str:
    href_clean = href.split("#", 1)[0].split("?", 1)[0]
    try:
        from urllib.parse import unquote
        href_clean = unquote(href_clean)
    except Exception:
        pass
    base_dir = posixpath.dirname(base_file)
    joined = posixpath.join(base_dir, href_clean) if base_dir else href_clean
    return posixpath.normpath(joined).lstrip("/")


def find_opf_path(zf: zipfile.ZipFile) -> Optional[str]:
    names = set(zf.namelist())
    container = next((n for n in names if n.lower() == "meta-inf/container.xml"), None)
    if container:
        try:
            cxml = zf.read(container).decode("utf-8", "replace")
            m = re.search(r'full-path=["\']([^"\']+)["\']', cxml)
            if m and m.group(1) in names:
                return m.group(1)
        except Exception:
            pass
    return next((n for n in sorted(names) if n.lower().endswith(".opf")), None)


def parse_opf(zf: zipfile.ZipFile, opf_path: str) -> Tuple[Dict[str, Tuple[str, str, str]], List[str], Optional[str]]:
    """Return (manifest_by_id, spine_paths, cover_href)."""
    raw = zf.read(opf_path)
    root = ET.fromstring(raw)
    manifest: Dict[str, Tuple[str, str, str]] = {}
    cover_id: Optional[str] = None
    cover_href: Optional[str] = None

    for el in root.iter():
        tag = el.tag.split("}")[-1]
        if tag == "meta" and el.attrib.get("name") == "cover":
            cover_id = el.attrib.get("content")
        elif tag == "item":
            iid = el.attrib.get("id", "")
            href = el.attrib.get("href", "")
            mtype = el.attrib.get("media-type", "")
            props = el.attrib.get("properties", "")
            full = resolve_zip_path(opf_path, href)
            manifest[iid] = (full, mtype, props)
            if "cover-image" in props.split():
                cover_href = full

    if not cover_href and cover_id and cover_id in manifest:
        cover_href = manifest[cover_id][0]

    spine_paths: List[str] = []
    for el in root.iter():
        if el.tag.split("}")[-1] == "itemref":
            idref = el.attrib.get("idref", "")
            if idref in manifest:
                spine_paths.append(manifest[idref][0])

    return manifest, spine_paths, cover_href


# ---------------------------------------------------------------------------
# Audit implementation
# ---------------------------------------------------------------------------

def audit_epub(path: str) -> AuditReport:
    report = AuditReport(path=path, size_bytes=os.path.getsize(path))
    basename = os.path.basename(path)

    if len(basename.encode("utf-8")) > 120:
        report.issues.append(Issue(
            "info", "LONG_FILENAME",
            f"Filename is long ({len(basename.encode('utf-8'))} UTF-8 bytes); consider shortening it.",
        ))
    if re.search(r"[\uAC00-\uD7A3]", basename) and re.search(r"[\u4E00-\u9FFF]", basename):
        report.issues.append(Issue(
            "info", "MIXED_SCRIPT_FILENAME",
            "Filename mixes Hangul and Chinese characters; Hangul may appear as boxes in Browse Files with a Simplified Chinese-only font.",
        ))

    if not zipfile.is_zipfile(path):
        report.issues.append(Issue("error", "INVALID_ZIP", "File is not a valid ZIP/EPUB archive."))
        return report

    with zipfile.ZipFile(path, "r") as zf:
        infos = zf.infolist()
        names = set(zf.namelist())

        if not infos or infos[0].filename != "mimetype":
            report.issues.append(Issue("info", "MIMETYPE_ORDER", "'mimetype' is missing or not the first ZIP entry."))
        elif infos[0].compress_type != zipfile.ZIP_STORED:
            report.issues.append(Issue("info", "MIMETYPE_COMPRESSED", "'mimetype' should be stored uncompressed (ZIP_STORED)."))

        bad_comp = [i.filename for i in infos if i.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)]
        if bad_comp:
            report.issues.append(Issue("error", "UNSUPPORTED_ZIP_COMPRESSION", f"Unsupported ZIP compression method in {bad_comp[:5]}."))

        enc_path = next((n for n in names if n.lower() == "meta-inf/encryption.xml"), None)
        if enc_path:
            enc_txt = zf.read(enc_path).decode("utf-8", "replace")
            if "font" in enc_txt.lower() and ("ns.adobe.com/pdf/enc" in enc_txt or "idpf.org/2008/embedding" in enc_txt):
                report.issues.append(Issue("info", "FONT_OBFUSCATION", "Contains encryption.xml for embedded font obfuscation (book text itself is not DRM-locked).", file=enc_path))
            else:
                report.issues.append(Issue("error", "DRM_ENCRYPTED", "Contains META-INF/encryption.xml that may indicate DRM-encrypted content.", file=enc_path))

        opf_path = find_opf_path(zf)
        spine_paths: List[str] = []
        if not opf_path or opf_path not in names:
            report.issues.append(Issue("error", "MISSING_OPF", "Could not locate OPF package document."))
        else:
            try:
                manifest, spine_paths, report.cover_href = parse_opf(zf, opf_path)
                report.spine_count = len(spine_paths)
                missing_spine = [p for p in spine_paths if p not in names]
                if missing_spine:
                    report.issues.append(Issue("error", "MISSING_SPINE_FILE", f"Spine references missing files: {missing_spine[:5]}"))
                extless = [p for p in spine_paths if not p.lower().endswith((".xhtml", ".html", ".htm", ".xml"))]
                if extless:
                    report.issues.append(Issue(
                        "info", "EXTENSIONLESS_CHAPTERS",
                        f"{len(extless)} spine chapter(s) lack .xhtml/.html extension (e.g. {extless[0]}). CrossPoint firmware reads them via OPF, though extension-based tools may skip them.",
                    ))
            except Exception as exc:
                report.issues.append(Issue("error", "OPF_PARSE_ERROR", f"Failed to parse OPF: {exc}", file=opf_path))

        # Validate all spine items + OPF + NCX + XHTML/HTML/XML files with strict expat
        xml_targets = set(p for p in spine_paths if p in names)
        if opf_path and opf_path in names:
            xml_targets.add(opf_path)
        for info in infos:
            if info.filename.lower().endswith((".xhtml", ".html", ".htm", ".ncx", ".xml")):
                xml_targets.add(info.filename)

        svg_pages: List[str] = []
        img_refs: List[Tuple[str, str, str]] = []

        for fn in sorted(xml_targets):
            raw = zf.read(fn)
            raw_nb = raw[3:] if raw.startswith(b"\xef\xbb\xbf") else raw
            if fn in spine_paths and len(raw) > 300 * 1024:
                report.issues.append(Issue(
                    "warning", "LARGE_CHAPTER",
                    f"Single chapter is {len(raw) // 1024} KB (>300 KB), which can stress ESP32-C3 RAM during indexing.",
                    file=fn,
                ))
            try:
                text = raw_nb.decode("utf-8")
            except UnicodeDecodeError:
                report.issues.append(Issue("error", "NON_UTF8_ENCODING", "File is not valid UTF-8.", file=fn))
                text = raw_nb.decode("gb18030", "replace")

            err = validate_xml_expat(raw)
            if err:
                mode, line_no, col_no, msg = err
                report.issues.append(Issue(
                    "error", "EXPAT_XML_ERROR",
                    f"Strict XML parser ({mode}) failed — will trigger 'Failed to index - invalid book' on CrossPoint: {msg}",
                    file=fn, line=line_no, column=col_no,
                    snippet=extract_line_snippet(text, line_no),
                ))

            if fn in spine_paths or fn.lower().endswith((".xhtml", ".html", ".htm")):
                low_txt = text.lower()
                if "<svg" in low_txt and "<image" in low_txt:
                    svg_pages.append(fn)
                for m in re.finditer(r'(?:src|href)=["\']([^"\']+\.(?:jpg|jpeg|png|gif|webp|bmp|avif|heic))["\']', text, re.I):
                    ref = m.group(1)
                    if not ref.startswith(("http:", "https:", "data:")):
                        img_refs.append((fn, ref, resolve_zip_path(fn, ref)))

        if svg_pages:
            report.issues.append(Issue("info", "SVG_IMAGE_PAGES", f"SVG-wrapped image page(s): {svg_pages[:4]}"))

        # Check all images & embedded fonts
        embedded_fonts: List[Tuple[str, int]] = []
        for info in infos:
            fn = info.filename
            low = fn.lower()
            if low.endswith(FONT_EXTENSIONS):
                embedded_fonts.append((fn, info.file_size))
                continue
            if not low.endswith(IMG_EXTENSIONS):
                continue
            report.image_count += 1
            data = zf.read(fn)
            is_cover = (report.cover_href is not None and fn == report.cover_href) or ("cover" in low)
            role = "cover" if is_cover else "image"

            if low.endswith((".webp", ".avif", ".heic")):
                report.issues.append(Issue("error", "UNSUPPORTED_IMAGE_FORMAT", f"Unsupported {role} format ({os.path.splitext(low)[1]}).", file=fn))
            elif low.endswith((".jpg", ".jpeg")):
                info_jpg = inspect_jpeg(data)
                if info_jpg is None:
                    report.issues.append(Issue("error", "INVALID_JPEG_HEADER", f"File has JPEG extension but invalid magic bytes ({data[:8].hex()}).", file=fn))
                else:
                    sof, w, h, comps = info_jpg
                    if sof == 0xC2:
                        report.issues.append(Issue(
                            "warning", "PROGRESSIVE_JPEG",
                            f"Progressive JPEG (SOF2, {w}x{h}, {len(data) // 1024} KB) [{role}] — CrossPoint JPEGDEC decodes progressive JPEGs at 1/8 resolution, causing severe blurriness.",
                            file=fn,
                        ))
                    if comps == 4:
                        report.issues.append(Issue(
                            "warning", "CMYK_JPEG",
                            f"CMYK 4-channel JPEG ({w}x{h}) [{role}] — convert to RGB Baseline JPEG for reliable display.",
                            file=fn,
                        ))
                    if w > 1800 or h > 2400 or len(data) > 500 * 1024:
                        report.issues.append(Issue(
                            "info", "OVERSIZED_IMAGE",
                            f"Large {role} ({w}x{h}, {len(data) // 1024} KB) — first-time rendering on ESP32-C3 may take several seconds.",
                            file=fn,
                        ))
            elif low.endswith(".png"):
                info_png = inspect_png(data)
                if info_png is None:
                    report.issues.append(Issue("error", "INVALID_PNG_HEADER", f"Invalid PNG header [{role}].", file=fn))
                else:
                    w, h, _bd, _ct, interlace = info_png
                    if interlace != 0:
                        report.issues.append(Issue("warning", "INTERLACED_PNG", f"Interlaced PNG ({w}x{h}) [{role}] — not supported on device.", file=fn))
                    if w > 1800 or h > 2400 or len(data) > 500 * 1024:
                        report.issues.append(Issue("info", "OVERSIZED_IMAGE", f"Large PNG {role} ({w}x{h}, {len(data) // 1024} KB).", file=fn))
            elif low.endswith(".gif"):
                info_gif = inspect_gif(data)
                if info_gif and info_gif[2]:
                    report.issues.append(Issue("warning", "INTERLACED_GIF", f"Interlaced GIF ({info_gif[0]}x{info_gif[1]}) [{role}] — not supported on device.", file=fn))

        missing_imgs = [(f, r) for f, r, resolved in img_refs if resolved not in names]
        if missing_imgs:
            report.issues.append(Issue("warning", "MISSING_IMAGE_REF", f"{len(missing_imgs)} broken image reference(s), e.g. {missing_imgs[0][0]} -> {missing_imgs[0][1]}"))

        if embedded_fonts:
            total_kb = sum(sz for _, sz in embedded_fonts) // 1024
            report.issues.append(Issue("info", "EMBEDDED_FONTS", f"{len(embedded_fonts)} embedded font file(s) ({total_kb} KB); ESP32-C3 X3/X4 ignores embedded fonts."))

    return report


# ---------------------------------------------------------------------------
# Pure-Python zero-dependency XHTML repair (conservative, expat-verified)
# ---------------------------------------------------------------------------

_START_TAG_RE = re.compile(r"<([A-Za-z][A-Za-z0-9:._-]*)(?=[\s/>]|$)")
_END_TAG_RE = re.compile(r"</([A-Za-z][A-Za-z0-9:._-]*)[\t\n\f\r ]*>")
_ENTITY_RE = re.compile(r"&(?:#\d+|#x[0-9A-Fa-f]+|([A-Za-z][A-Za-z0-9]*));")


def _escape_text_entities(chunk: str) -> str:
    """Resolve HTML5 named entities to UTF-8 and escape bare ampersands."""
    def repl_entity(match: re.Match) -> str:
        full = match.group(0)
        name = match.group(1)
        if name is None or name in XML_PREDEFINED_ENTITIES:
            return full
        resolved = html.entities.html5.get(name + ";")
        if resolved is not None:
            return resolved.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        return full

    chunk = _ENTITY_RE.sub(repl_entity, chunk)
    # Escape any remaining bare '&' not starting a valid XML entity / numeric char ref
    chunk = re.sub(r"&(?!(?:#\d+|#x[0-9A-Fa-f]+|[A-Za-z][A-Za-z0-9]*);)", "&amp;", chunk)
    return chunk


def _scan_tag_end(src: str, start: int) -> Tuple[int, bool]:
    """Scan from after tag name to closing '>'. Returns (gt_index, is_self_closing)."""
    j = start
    n = len(src)
    quote = ""
    after_eq = False
    in_unquoted = False
    while j < n:
        ch = src[j]
        if quote:
            if ch == quote:
                quote = ""
        elif ch == ">":
            return j, (src[j - 1] == "/" and not in_unquoted)
        elif ch in ('"', "'"):
            if after_eq or not in_unquoted:
                quote = ch
                after_eq = False
        elif ch == "=":
            if not in_unquoted:
                after_eq = True
        elif ch in (" ", "\t", "\n", "\r", "\f"):
            in_unquoted = False
        elif after_eq:
            after_eq = False
            in_unquoted = True
        j += 1
    return -1, False


def _repair_xhtml_stdlib(raw: bytes) -> Optional[bytes]:
    """Conservatively repair common EPUB XHTML errors using only Python stdlib."""
    had_bom = raw.startswith(b"\xef\xbb\xbf")
    payload = raw[3:] if had_bom else raw
    try:
        src = payload.decode("utf-8")
    except UnicodeDecodeError:
        return None

    out: List[str] = []
    stack: List[str] = []
    i = 0
    n = len(src)

    while i < n:
        lt = src.find("<", i)
        if lt < 0:
            out.append(_escape_text_entities(src[i:]))
            break
        if lt > i:
            out.append(_escape_text_entities(src[i:lt]))

        if src.startswith("<!--", lt):
            close = src.find("-->", lt + 4)
            if close < 0:
                return None
            out.append(src[lt:close + 3])
            i = close + 3
            continue

        if src.startswith("<![CDATA[", lt):
            close = src.find("]]>", lt + 9)
            if close < 0:
                return None
            out.append(src[lt:close + 3])
            i = close + 3
            continue

        if src.startswith("<?", lt):
            close = src.find("?>", lt + 2)
            if close < 0:
                return None
            out.append(src[lt:close + 2])
            i = close + 2
            continue

        if lt + 1 < n and src[lt + 1] == "!":
            if re.match(r"<!doctype(?=[\s>]|$)", src[lt:lt + 10], re.I):
                gt = src.find(">", lt + 9)
                subset = src.find("[", lt + 9)
                if gt < 0:
                    return None
                if 0 <= subset < gt:
                    end_sub = src.find("]>", subset)
                    if end_sub < 0:
                        return None
                    out.append(src[lt:end_sub + 2])
                    i = end_sub + 2
                else:
                    out.append(src[lt:gt + 1])
                    i = gt + 1
                continue
            return None

        if lt + 1 < n and src[lt + 1] == "/":
            m_end = _END_TAG_RE.match(src, lt)
            if not m_end:
                out.append("&lt;")
                i = lt + 1
                continue
            close_name = m_end.group(1)
            close_low = close_name.lower()
            if close_low in HTML_VOID_ELEMENTS and close_low not in (s.lower() for s in stack):
                # Stray </br> or </img> for an already self-closed void tag -> drop
                i = m_end.end()
                continue
            # Find matching open tag on stack (case-insensitive)
            match_idx = -1
            for k in range(len(stack) - 1, -1, -1):
                if stack[k].lower() == close_low:
                    match_idx = k
                    break
            if match_idx >= 0:
                # Close any unclosed inner tags in LIFO order
                while len(stack) - 1 > match_idx:
                    unclosed = stack.pop()
                    out.append(f"</{unclosed}>")
                matched_open = stack.pop()
                out.append(f"</{matched_open}>")
            # Else stray unmatched closing tag -> drop safely
            i = m_end.end()
            continue

        m_start = _START_TAG_RE.match(src, lt)
        if not m_start:
            out.append("&lt;")
            i = lt + 1
            continue

        tag_name = m_start.group(1)
        lower_name = tag_name.lower()
        gt, is_self_closing = _scan_tag_end(src, m_start.end())
        if gt < 0:
            return None

        raw_tag = src[lt:gt + 1]
        # Fix bare '&' inside attribute values too
        raw_tag = _escape_text_entities(raw_tag)

        if is_self_closing:
            out.append(raw_tag)
            i = gt + 1
            continue

        if lower_name in HTML_VOID_ELEMENTS:
            out.append(raw_tag[:-1].rstrip() + " />")
            i = gt + 1
            continue

        out.append(raw_tag)
        stack.append(tag_name)
        i = gt + 1

        # Skip raw text content inside <style> / <script> cleanly
        if lower_name in ("style", "script"):
            end_re = re.compile(rf"</{lower_name}[\t\n\f\r ]*>", re.I)
            m_close = end_re.search(src, i)
            if not m_close:
                return None
            body = src[i:m_close.start()]
            # Escape bare '&' and '<' outside CDATA inside style/script if needed
            if "<![CDATA[" not in body:
                body = _escape_text_entities(body)
            out.append(body)
            out.append(f"</{stack.pop()}>")
            i = m_close.end()

    # Close any remaining open tags at EOF
    while stack:
        out.append(f"</{stack.pop()}>")

    repaired = "".join(out).encode("utf-8")
    if validate_xml_expat(repaired) is not None:
        return None
    return repaired


def repair_xhtml_bytes(raw: bytes) -> Optional[Tuple[bytes, str]]:
    """Try to repair malformed XHTML bytes; return (repaired_bytes, method) or None."""
    fixed = _repair_xhtml_stdlib(raw)
    if fixed is not None:
        return (fixed, "stdlib-xml-repair")

    # Optional fallback: lxml.html if installed
    try:
        import lxml.etree as lx_etree  # type: ignore
        import lxml.html as lx_html  # type: ignore

        payload = raw[3:] if raw.startswith(b"\xef\xbb\xbf") else raw
        src_text = payload.decode("utf-8")
        xml_decl = ""
        m_decl = re.match(r"^\s*(<\?xml[^?]*\?>)\s*", src_text, re.I)
        if m_decl:
            xml_decl = m_decl.group(1) + "\n"
            src_text = src_text[m_decl.end():]
        doc = lx_html.fromstring(src_text)
        serialized = xml_decl.encode("utf-8") + lx_etree.tostring(doc, encoding="utf-8", method="xml")
        if validate_xml_expat(serialized) is None:
            return (serialized, "lxml-html")
    except Exception:
        pass

    return None


# ---------------------------------------------------------------------------
# Cross-platform image conversion to Baseline (SOF0) RGB JPEG
# ---------------------------------------------------------------------------

def detect_image_backend() -> Optional[str]:
    try:
        import PIL.Image  # type: ignore  # noqa: F401
        return "pillow"
    except ImportError:
        pass
    if sys.platform == "darwin" and shutil.which("sips"):
        return "sips"
    if shutil.which("magick"):
        return "magick"
    if shutil.which("convert"):
        return "convert"
    if shutil.which("ffmpeg"):
        return "ffmpeg"
    return None


def convert_to_baseline_jpeg(
    data: bytes,
    src_ext: str,
    quality: int = 92,
    max_width: Optional[int] = None,
    backend: Optional[str] = None,
) -> Tuple[bytes, str]:
    backend = backend or detect_image_backend()
    if not backend:
        raise RuntimeError(
            "No image conversion backend found. Install Pillow (`pip install pillow`) "
            "or ImageMagick (`magick`), or run on macOS (uses built-in `sips`)."
        )

    if backend == "pillow":
        from io import BytesIO
        from PIL import Image  # type: ignore

        img = Image.open(BytesIO(data))
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        if max_width and img.width > max_width:
            new_h = max(1, round(img.height * (max_width / img.width)))
            img = img.resize((max_width, new_h), Image.Resampling.LANCZOS)
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=quality, progressive=False, optimize=True)
        out = buf.getvalue()
    else:
        with tempfile.TemporaryDirectory() as td:
            src_path = os.path.join(td, "in" + (src_ext or ".img"))
            dst_path = os.path.join(td, "out.jpg")
            with open(src_path, "wb") as f:
                f.write(data)

            if backend == "sips":
                # Round-trip through lossless PNG so macOS ImageIO drops progressive SOF2
                mid_path = os.path.join(td, "mid.png")
                subprocess.run(["sips", "-s", "format", "png", src_path, "--out", mid_path],
                               check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                cmd = ["sips", "-s", "format", "jpeg", "-s", "formatOptions", str(quality)]
                if max_width:
                    cmd += ["--resampleWidth", str(max_width)]
                cmd += [mid_path, "--out", dst_path]
                subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            elif backend in ("magick", "convert"):
                cmd = [backend, src_path, "-colorspace", "sRGB", "-interlace", "none", "-quality", str(quality)]
                if max_width:
                    cmd += ["-resize", f"{max_width}x>"]
                cmd.append(dst_path)
                subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            elif backend == "ffmpeg":
                vf = [f"scale='min({max_width},iw)':-2"] if max_width else []
                cmd = ["ffmpeg", "-y", "-i", src_path]
                if vf:
                    cmd += ["-vf", ",".join(vf)]
                cmd += ["-q:v", "2", dst_path]
                subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                raise RuntimeError(f"Unsupported backend: {backend}")

            with open(dst_path, "rb") as f:
                out = f.read()

    info = inspect_jpeg(out)
    if not info or info[0] not in (0xC0, 0xC1):
        raise RuntimeError(f"Converted image is not Baseline JPEG (SOF={info[0] if info else None})")
    return out, backend


# ---------------------------------------------------------------------------
# EPUB Fixer
# ---------------------------------------------------------------------------

def clean_epub_stem(filename: str) -> str:
    stem, _ = os.path.splitext(filename)
    stem = re.sub(r"[_\s]*(?:z[_-]?library|1lib|z[_-]?lib)[^.]*$", "", stem, flags=re.I)
    stem = re.sub(r"\s*=\s*[\uAC00-\uD7A3_\s]+", "", stem)
    stem = re.sub(r"[_\s]+", " ", stem).strip(" _-,.")
    return stem or "book"


def fix_epub(
    src_path: str,
    dst_path: Optional[str] = None,
    in_place: bool = False,
    fix_xml: bool = True,
    fix_images: bool = True,
    max_width: Optional[int] = None,
    quality: int = 92,
    clean_filename: bool = False,
) -> Tuple[str, List[str], AuditReport]:
    before = audit_epub(src_path)
    actions: List[str] = []
    replacements: Dict[str, bytes] = {}
    img_backend = detect_image_backend()

    with zipfile.ZipFile(src_path, "r") as zf:
        if fix_xml:
            xml_err_files = sorted({i.file for i in before.issues if i.code == "EXPAT_XML_ERROR" and i.file})
            for fn in xml_err_files:
                raw = zf.read(fn)
                res = repair_xhtml_bytes(raw)
                if res:
                    repaired_bytes, method = res
                    replacements[fn] = repaired_bytes
                    actions.append(f"XML repaired ({method}): {fn}")
                else:
                    actions.append(f"XML repair declined (needs manual check): {fn}")

        if fix_images:
            target_codes = {"PROGRESSIVE_JPEG", "CMYK_JPEG", "INTERLACED_PNG", "INTERLACED_GIF"}
            if max_width:
                target_codes.add("OVERSIZED_IMAGE")
            img_files = sorted({i.file for i in before.issues if i.code in target_codes and i.file})
            for fn in img_files:
                ext = os.path.splitext(fn)[1].lower()
                # Only rewrite in-place when original is JPEG (keeps OPF media-type & hrefs intact)
                if ext in (".jpg", ".jpeg"):
                    out_bytes, used = convert_to_baseline_jpeg(
                        zf.read(fn), ext, quality=quality, max_width=max_width, backend=img_backend
                    )
                    replacements[fn] = out_bytes
                    actions.append(f"Image -> Baseline SOF0 JPEG ({used}): {fn}")
                else:
                    actions.append(f"Image skipped (extension change needed for {ext}): {fn}")

    if not replacements:
        return src_path, actions, before

    if in_place:
        target = src_path
    elif dst_path:
        target = dst_path
    else:
        parent = os.path.dirname(src_path) or "."
        base = os.path.basename(src_path)
        stem = clean_epub_stem(base) if clean_filename else os.path.splitext(base)[0]
        target = os.path.join(parent, f"{stem} [fixed].epub")

    # Write atomically via temp file in same directory
    tmp_fd, tmp_path = tempfile.mkstemp(prefix=".epub_fix_", suffix=".epub", dir=os.path.dirname(target) or ".")
    os.close(tmp_fd)
    try:
        with zipfile.ZipFile(src_path, "r") as zin, zipfile.ZipFile(tmp_path, "w") as zout:
            infos = sorted(zin.infolist(), key=lambda x: (0 if x.filename == "mimetype" else 1))
            for info in infos:
                data = replacements.get(info.filename, zin.read(info.filename))
                zi = zipfile.ZipInfo(info.filename, date_time=info.date_time)
                zi.compress_type = zipfile.ZIP_STORED if info.filename == "mimetype" else zipfile.ZIP_DEFLATED
                zi.external_attr = info.external_attr
                if zi.compress_type == zipfile.ZIP_STORED:
                    zout.writestr(zi, data, compress_type=zipfile.ZIP_STORED)
                else:
                    zout.writestr(zi, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=8)
        os.replace(tmp_path, target)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise

    after = audit_epub(target)
    return target, actions, after


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def collect_epubs(paths: List[str]) -> List[str]:
    result: List[str] = []
    for p in paths:
        if os.path.isdir(p):
            for name in sorted(os.listdir(p)):
                if name.lower().endswith(".epub"):
                    result.append(os.path.join(p, name))
        elif os.path.isfile(p):
            result.append(p)
        else:
            print(f"Warning: path not found: {p}", file=sys.stderr)
    return result


def print_report(report: AuditReport) -> None:
    name = os.path.basename(report.path)
    print("=" * 72)
    print(f"EPUB: {name} ({report.size_bytes / 1024:.1f} KB)")
    print(f"Stats: {report.spine_count} spine chapters, {report.image_count} images, cover={report.cover_href or 'undeclared'}")

    errors = [i for i in report.issues if i.severity == "error"]
    warnings = [i for i in report.issues if i.severity == "warning"]
    infos = [i for i in report.issues if i.severity == "info"]

    if not errors and not warnings:
        print("Status: OK (all spine chapters pass strict expat XML; no problematic image encodings)")
    else:
        for sev_label, group in (("ERRORS", errors), ("WARNINGS", warnings)):
            if not group:
                continue
            print(f"{sev_label}:")
            for item in group:
                loc = f" [{item.file}" + (f":{item.line}:{item.column}" if item.line else "") + "]" if item.file else ""
                print(f"  - ({item.code}){loc} {item.message}")
                if item.snippet:
                    for sline in item.snippet.splitlines():
                        print(f"      {sline}")

    if infos:
        print("NOTES:")
        for item in infos:
            loc = f" [{item.file}]" if item.file else ""
            print(f"  - ({item.code}){loc} {item.message}")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Audit and fix EPUB files for CrossPoint Reader e-readers.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_audit = sub.add_parser("audit", help="Inspect EPUB file(s) or directory without modifying anything.")
    p_audit.add_argument("paths", nargs="+", help="EPUB file(s) or directory containing EPUB files.")
    p_audit.add_argument("--json", action="store_true", help="Output JSON report.")

    p_fix = sub.add_parser("fix", help="Repair XML and image compatibility issues into a clean copy.")
    p_fix.add_argument("paths", nargs="+", help="EPUB file(s) to repair.")
    p_fix.add_argument("-o", "--output", help="Output path (valid only when fixing a single EPUB).")
    p_fix.add_argument("--in-place", action="store_true", help="Overwrite original EPUB in place.")
    p_fix.add_argument("--max-width", type=int, default=None, help="Downscale oversized JPEG images to this max width (e.g. 528 for X3).")
    p_fix.add_argument("--quality", type=int, default=92, help="Baseline JPEG quality 1-95 (default: 92).")
    p_fix.add_argument("--clean-filename", action="store_true", help="Strip Z-Library suffixes and tidy output filename.")
    p_fix.add_argument("--no-xml", action="store_true", help="Skip malformed XHTML repair.")
    p_fix.add_argument("--no-images", action="store_true", help="Skip image re-encoding.")

    args = parser.parse_args(argv)
    epubs = collect_epubs(args.paths)
    if not epubs:
        print("No EPUB files found.", file=sys.stderr)
        return 2

    if args.cmd == "audit":
        reports = [audit_epub(p) for p in epubs]
        if args.json:
            print(json.dumps([r.to_dict() for r in reports], ensure_ascii=False, indent=2))
        else:
            for r in reports:
                print_report(r)
        return 1 if any(r.has_errors for r in reports) else 0

    if args.cmd == "fix":
        if args.output and len(epubs) != 1:
            print("Error: --output can only be used with a single input EPUB.", file=sys.stderr)
            return 2
        exit_code = 0
        for p in epubs:
            target, actions, after = fix_epub(
                p,
                dst_path=args.output,
                in_place=args.in_place,
                fix_xml=not args.no_xml,
                fix_images=not args.no_images,
                max_width=args.max_width,
                quality=args.quality,
                clean_filename=args.clean_filename,
            )
            print("=" * 72)
            print(f"Input:  {p}")
            print(f"Output: {target}")
            if actions:
                for act in actions:
                    print(f"  * {act}")
            else:
                print("  * No automatic fixes needed.")
            if after.has_errors or after.has_warnings:
                exit_code = 1
                print_report(after)
            else:
                print("Post-fix audit: PASS (0 errors, 0 warnings)")
        return exit_code

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
