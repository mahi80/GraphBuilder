"""Readers for every document format GraphBuilder ingests ("ingest any data").

`parse(filename, data)` turns one file into `Page`s of plain / markdown-style text:

* Office files (DOCX, PPTX, XLSX, ODS, ODT, ODP) are zip + XML and are read with the standard library only.
* CSV / TSV / spreadsheets share one tabular renderer (small tables as pipe tables, large ones as "column: value"
  records so every chunk still carries its column names).
* Text is decoded with BOM detection and legacy-encoding fallbacks; bad bytes never raise.
* Scanned PDFs, images and audio go to optional OpenAI-compatible services configured by environment variables
  (off by default): GB_OCR_URL / GB_OCR_MODEL and GB_TRANSCRIBE_URL / GB_TRANSCRIBE_MODEL.

Safety: zip archives are size- and entry-capped before anything is read, XML with DOCTYPE / ENTITY declarations is
rejected (and parsed with defusedxml when installed), and every external call has a size cap.
"""

from __future__ import annotations

import base64
import csv
import html
import io
import json
import logging
import mimetypes
import os
import posixpath
import re
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from xml.etree import ElementTree as ET  # noqa: S405 - input is screened by _GuardedReader; defusedxml used when present

import httpx

from .. import http_retry
from .ingest import (
    AUDIO_TYPES,
    EMAIL_TYPES,
    HTML_TYPES,
    IMAGE_TYPES,
    JSON_TYPES,
    LEGACY_OFFICE_TYPES,
    OFFICE_TYPES,
    SUPPORTED_SUMMARY,
    TABULAR_TEXT_TYPES,
    TEXT_TYPES,
    Page,
    UnsupportedDocument,
    _ext,
)

try:  # pragma: no cover - exercised through _iterparse in both states
    from defusedxml import ElementTree as _DefusedET
except Exception:  # pragma: no cover
    _DefusedET = None

log = logging.getLogger(__name__)

PIPE_TABLE_MAX_CHARS = 2000          # larger tables are written as "column: value" records (chunk-friendly)
MAX_CELL_CHARS = 4000
_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_IMAGE_MAGIC = ((b"\x89PNG\r\n\x1a\n", ".png"), (b"\xff\xd8\xff", ".jpg"), (b"II*\x00", ".tiff"), (b"MM\x00*", ".tiff"))
OCR_PROMPT = (
    "Transcribe this page to Markdown. Keep the reading order, headings, lists and tables (as pipe tables). "
    "Do not summarise, translate or add commentary; note figures as a short [figure: ...] line. "
    "Return only the transcription, or an empty reply if the page is blank."
)


class ExternalServiceError(RuntimeError):
    """The OCR / transcription service was configured but the call failed."""


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, "") or default))
    except ValueError:
        return default


def limits() -> dict[str, int]:
    """Current caps (read from the environment on every call so deployments and tests can change them)."""
    return {
        "max_rows": _env_int("GB_FORMATS_MAX_ROWS", 5000),             # data rows kept per sheet / CSV
        "max_cols": _env_int("GB_FORMATS_MAX_COLS", 200),
        "max_unzipped_mb": _env_int("GB_FORMATS_MAX_UNZIPPED_MB", 500),  # whole archive, uncompressed
        "max_part_mb": _env_int("GB_FORMATS_MAX_PART_MB", 50),         # one XML part that is loaded whole
        "max_zip_entries": _env_int("GB_FORMATS_MAX_ZIP_ENTRIES", 5000),
        "ocr_max_mb": _env_int("GB_OCR_MAX_MB", 20),
        "ocr_max_pages": _env_int("GB_OCR_MAX_PAGES", 200),
        "transcribe_max_mb": _env_int("GB_TRANSCRIBE_MAX_MB", 25),
    }


# ── text decoding ───────────────────────────────────────────────────────────
def decode_text(data: bytes) -> str:
    """Bytes → text without ever raising: BOMs, then UTF-8, then charset-normalizer (if installed), then
    Windows-1252 / Latin-1. Mostly-valid UTF-8 with a few damaged bytes stays UTF-8 (bad bytes become U+FFFD)."""
    if not data:
        return ""
    for bom, enc in ((b"\xef\xbb\xbf", "utf-8-sig"), (b"\xff\xfe\x00\x00", "utf-32"), (b"\x00\x00\xfe\xff", "utf-32"),
                     (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16")):
        if data.startswith(bom):
            return data.decode(enc, errors="replace")
    head = data[:4096]
    if len(head) >= 8:  # UTF-16 without a BOM: every other byte is NUL for Latin text
        even, odd, half = head[0::2].count(0), head[1::2].count(0), len(head) // 2
        if odd > 0.4 * half and even < 0.05 * half:
            return data.decode("utf-16-le", errors="replace")
        if even > 0.4 * half and odd < 0.05 * half:
            return data.decode("utf-16-be", errors="replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    lossy = data.decode("utf-8", errors="replace")
    bad = lossy.count("�")
    good = sum(1 for ch in lossy if ord(ch) > 127) - bad
    if good > 0 and good >= bad:
        return lossy
    try:
        from charset_normalizer import from_bytes

        sample = data[:200_000]
        high = sum(1 for b in sample if b > 127)
        if high < 16:                                    # too little evidence for a detector: assume Windows-1252
            return data.decode("cp1252")
        best = from_bytes(sample).best()
        enc = (best.encoding or "").lower() if best is not None else ""
        # East-Asian text is dense in high bytes; a multi-byte guess for mostly-ASCII bytes is a misdetection
        if enc and enc not in ("ascii", "utf_8") and not (high < 0.3 * len(sample) and enc.startswith(_MULTIBYTE)):
            return data.decode(enc, errors="replace")
    except Exception:  # not installed, or the detector failed: fall through to the fixed fallbacks
        pass
    try:
        return data.decode("cp1252")
    except UnicodeDecodeError:
        return data.decode("latin-1")


_MULTIBYTE = ("big5", "gb", "hz", "shift_jis", "euc_", "cp932", "cp949", "cp950", "johab", "iso2022", "utf_16", "utf_32")


def html_to_text(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style).*?</\1>", " ", raw)
    raw = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</h\d>|</li>|</tr>", "\n", raw)
    return html.unescape(re.sub(r"<[^>]+>", " ", raw))


# ── tabular rendering (CSV, TSV, XLSX, XLS, ODS) ────────────────────────────
@dataclass
class Table:
    rows: list[tuple[int, list[str]]]      # (row number in the source, cell texts); empty rows already dropped
    total_rows: int | None = None          # rows in the source when known
    truncated: bool = False                # more rows existed than max_rows
    cols_truncated: bool = False


def _col_name(i: int) -> str:
    name = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        name = chr(65 + r) + name
    return name


def _cell(v: str) -> str:
    v = re.sub(r"\s*[\r\n]+\s*", " ", v).strip()
    return v[:MAX_CELL_CHARS] + "…" if len(v) > MAX_CELL_CHARS else v


def _pipe_row(cells: list[str]) -> str:
    return "| " + " | ".join(c.replace("|", "\\|") for c in cells) + " |"


def render_table(table: Table, what: str = "table") -> str:
    """Header row + rows. Small tables become a pipe table; large ones one "column: value" record per row, separated
    by blank lines, so a chunk cut anywhere still names its columns. Rows above the header are kept as text lines."""
    rows = [(n, [_cell(c) for c in cells]) for n, cells in table.rows]
    rows = [(n, cells) for n, cells in rows if any(cells)]
    if not rows:
        return ""
    width = max(len(c) for _, c in rows)
    rows = [(n, c + [""] * (width - len(c))) for n, c in rows]
    filled = [sum(1 for c in cells if c) for _, cells in rows[:50]]
    need = max(1, (max(filled) + 1) // 2)
    head = next((i for i, f in enumerate(filled[:10]) if f >= need), 0)
    parts: list[str] = [" ".join(c for c in cells if c) for _, cells in rows[:head]]
    header, body = rows[head][1], rows[head + 1:]
    names = [h or f"Column {_col_name(i)}" for i, h in enumerate(header)]
    pipe = [_pipe_row(names), _pipe_row(["---"] * width)] + [_pipe_row(c) for _, c in body]
    if not body:
        parts.append(_pipe_row(header))
    elif sum(len(line) + 1 for line in pipe) <= PIPE_TABLE_MAX_CHARS:
        parts.append("\n".join(pipe))
    else:
        parts.extend(f"Row {n}\n" + "\n".join(f"{names[i]}: {v}" for i, v in enumerate(cells) if v) for n, cells in body)
    notes = []
    if table.truncated:
        of = f" of {table.total_rows:,}" if table.total_rows and table.total_rows > len(rows) else ""
        notes.append(f"[Truncated: only the first {len(rows):,}{of} rows of this {what} were ingested. "
                     "Split the file, or raise GB_FORMATS_MAX_ROWS, to ingest the rest.]")
    if table.cols_truncated:
        notes.append(f"[Truncated: columns beyond the first {limits()['max_cols']} were ignored (GB_FORMATS_MAX_COLS).]")
    return "\n\n".join(notes + parts)


def _sheet_pages(sheets: list[tuple[str, Table]], kind: str) -> list[Page]:
    pages = []
    for i, (name, table) in enumerate(sheets, start=1):
        body = render_table(table, "sheet")
        if body:
            pages.append(Page(i, f"# Sheet: {name}\n\n{body}"))
    if not pages:
        raise UnsupportedDocument(f"{kind} has no cell values to ingest (all sheets are empty)")
    return pages


def _sniff_delimiter(text: str, ext: str) -> str:
    sample = text[:20000]
    lines = [ln for ln in sample.splitlines() if ln.strip()][:20]
    if not lines:
        return "\t" if ext in (".tsv", ".tab") else ","
    try:
        return csv.Sniffer().sniff("\n".join(lines), delimiters=",;\t|").delimiter
    except csv.Error:
        counts = {d: lines[0].count(d) for d in ("\t", ",", ";", "|")}
        best = max(counts, key=lambda d: counts[d])
        return best if counts[best] else ("\t" if ext in (".tsv", ".tab") else ",")


def parse_delimited(data: bytes, ext: str = ".csv") -> list[Page]:
    text = decode_text(data).lstrip("﻿")
    lim = limits()
    delim = _sniff_delimiter(text, ext)
    table = Table(rows=[])
    try:
        for n, row in enumerate(csv.reader(io.StringIO(text, newline=""), delimiter=delim), start=1):
            if not any(c.strip() for c in row):
                continue
            if len(table.rows) > lim["max_rows"]:       # header + max_rows data rows are kept
                table.truncated = True
                table.total_rows = (table.total_rows or len(table.rows)) + 1
                continue
            if len(row) > lim["max_cols"]:
                row, table.cols_truncated = row[: lim["max_cols"]], True
            table.rows.append((n, row))
    except csv.Error:                                    # not really delimited data (huge fields, stray NULs): keep text
        return [Page(None, text)]
    if not table.rows or max(len(r) for _, r in table.rows) < 2:
        return [Page(None, text)]                        # one column: nothing to gain from table rendering
    return [Page(None, render_table(table, "file"))]


# ── JSON / JSONL / e-mail ───────────────────────────────────────────────────
def _pretty(value: Any) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False)


def parse_json(data: bytes, ext: str) -> list[Page]:
    text = decode_text(data).lstrip("﻿")
    if ext == ".json":
        try:
            return [Page(None, _pretty(json.loads(text)))]
        except (ValueError, RecursionError):
            pass                                         # maybe JSON Lines saved as .json; else keep the raw text
    records, parsed = [], 0
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            records.append(_pretty(json.loads(line)))
            parsed += 1
        except (ValueError, RecursionError):
            records.append(line)
    return [Page(None, "\n\n".join(records) if parsed else text)]


def parse_eml(data: bytes) -> list[Page]:
    import email
    import email.policy

    msg = email.message_from_bytes(data, policy=email.policy.default)
    lines = []
    for h in ("From", "To", "Cc", "Date", "Subject"):
        try:
            if msg[h]:
                lines.append(f"{h}: {msg[h]}")
        except Exception:                                # malformed header: skip it, keep the rest
            continue
    body_text = ""
    body = msg.get_body(preferencelist=("plain", "html"))
    if body is not None:
        try:
            body_text = body.get_content()
        except Exception:                                # unknown charset / broken transfer encoding
            payload = body.get_payload(decode=True)
            body_text = decode_text(payload if isinstance(payload, bytes) else b"")
        if body.get_content_type() == "text/html":
            body_text = html_to_text(body_text)
    names = [a.get_filename() for a in msg.iter_attachments()]
    if any(names):
        lines.append("Attachments: " + ", ".join(n for n in names if n))
    return [Page(None, "\n".join(lines) + "\n\n" + body_text.strip())]


# ── safe zip + XML access ───────────────────────────────────────────────────
_FORBIDDEN_XML = tuple(n.encode(enc) for n in ("<!DOCTYPE", "<!ENTITY") for enc in ("utf-8", "utf-16-le", "utf-16-be"))


class _GuardedReader:
    """File-like wrapper that refuses XML containing DOCTYPE / ENTITY declarations (no entity expansion, no external
    entities) and stops reading past `limit` bytes."""

    def __init__(self, raw: Any, limit: int, name: str):
        self.raw, self.limit, self.name, self.seen, self.tail = raw, limit, name, 0, b""

    def read(self, n: int = -1) -> bytes:
        chunk = self.raw.read(n if n and n > 0 else 1 << 16)
        self.seen += len(chunk)
        if self.seen > self.limit:
            raise UnsupportedDocument(f"'{self.name}' inside the file is larger than {self.limit // 2**20} MB uncompressed")
        window = self.tail + chunk
        if any(needle in window for needle in _FORBIDDEN_XML):
            raise UnsupportedDocument(f"'{self.name}' contains a DOCTYPE/ENTITY declaration, which is not allowed "
                                      "(XML entity expansion is blocked for safety)")
        self.tail = window[-24:]
        return chunk


def open_archive(data: bytes, ext: str) -> zipfile.ZipFile:
    """Open an Office zip after checking it is not a zip bomb (entry count and total uncompressed size)."""
    lim = limits()
    if data.startswith(_OLE_MAGIC):
        raise UnsupportedDocument(f"could not read '{ext}' file: it is password-protected or in the legacy binary Office "
                                  "format. Remove the password / save it as a current docx, xlsx or pptx and upload again.")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
        infos = zf.infolist()
    except (zipfile.BadZipFile, OSError, ValueError) as e:
        raise UnsupportedDocument(f"could not read '{ext}' file: not a valid Office (zip) file - it may be corrupt or "
                                  "incomplete") from e
    if len(infos) > lim["max_zip_entries"]:
        raise UnsupportedDocument(f"'{ext}' file has {len(infos)} internal entries (limit {lim['max_zip_entries']}); refusing "
                                  "to open it")
    total = sum(i.file_size for i in infos)
    if total > lim["max_unzipped_mb"] * 2**20:
        raise UnsupportedDocument(f"'{ext}' file expands to {total // 2**20} MB (limit {lim['max_unzipped_mb']} MB, "
                                  "GB_FORMATS_MAX_UNZIPPED_MB); refusing to open it (possible zip bomb)")
    if any(i.flag_bits & 0x1 for i in infos):
        raise UnsupportedDocument(f"'{ext}' file is password-protected; remove the password and upload again")
    return zf


def _iterparse(source: Any, events: tuple[str, ...]) -> Iterator[tuple[str, ET.Element]]:
    if _DefusedET is not None:
        return _DefusedET.iterparse(source, events=events)
    return ET.iterparse(source, events=events)  # noqa: S314 - DOCTYPE/ENTITY already rejected by _GuardedReader


def _xml_events(zf: zipfile.ZipFile, name: str, events: tuple[str, ...] = ("end",),
                limit: int | None = None) -> Iterator[tuple[str, ET.Element]]:
    """Stream-parse one archive member. Any XML problem becomes UnsupportedDocument."""
    cap = limit if limit is not None else limits()["max_unzipped_mb"] * 2**20
    try:
        with zf.open(name) as raw:
            yield from _iterparse(_GuardedReader(raw, cap, name), events)
    except UnsupportedDocument:
        raise
    except KeyError as e:
        raise UnsupportedDocument(f"file is incomplete: '{name}' is missing inside it") from e
    except Exception as e:  # ParseError, defusedxml errors, zlib / CRC errors
        raise UnsupportedDocument(f"could not read '{name}' inside the file: {type(e).__name__}: {e}") from e


def _xml_root(zf: zipfile.ZipFile, name: str, optional: bool = False) -> ET.Element | None:
    """Load one member as a whole tree (capped by GB_FORMATS_MAX_PART_MB)."""
    if optional and name not in zf.namelist():
        return None
    cap = limits()["max_part_mb"] * 2**20
    root = None
    for _ev, el in _xml_events(zf, name, ("start",), cap):
        if root is None:
            root = el
    return root


def _ln(tag: Any) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _attr(el: ET.Element, name: str, default: str = "") -> str:
    for k, v in el.attrib.items():
        if k == name or k.endswith("}" + name):
            return v
    return default


def _child(el: ET.Element | None, *path: str) -> ET.Element | None:
    for name in path:
        if el is None:
            return None
        el = next((c for c in el if _ln(c.tag) == name), None)
    return el


def _rid(el: ET.Element) -> str:
    """The r:id relationship attribute (not the plain `id`)."""
    return next((v for k, v in el.attrib.items() if k.endswith("}id")), "")


def _val(el: ET.Element | None, default: str = "") -> str:
    """The w:val attribute of an optional element."""
    return _attr(el, "val", default) if el is not None else default


def _children(el: ET.Element | None, name: str) -> list[ET.Element]:
    return [c for c in el if _ln(c.tag) == name] if el is not None else []


def _rels(zf: zipfile.ZipFile, part: str) -> dict[str, tuple[str, str]]:
    """Relationships of a part: id → (type, resolved target path)."""
    base, fname = posixpath.split(part)
    root = _xml_root(zf, posixpath.join(base, "_rels", fname + ".rels"), optional=True)
    out = {}
    for r in _children(root, "Relationship"):
        target = r.get("Target", "")
        if r.get("TargetMode") == "External" or not target:
            continue
        path = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join(base, target))
        out[r.get("Id", "")] = (r.get("Type", ""), path)
    return out


def _main_part(zf: zipfile.ZipFile, default: str) -> str:
    for typ, target in _rels(zf, "").values():
        if typ.endswith("/officeDocument") and target in zf.namelist():
            return target
    return default


def _int(v: Any, default: int = 0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


# ── DOCX ────────────────────────────────────────────────────────────────────
_SKIP_W = {"delText", "instrText", "Fallback", "pPr", "rPr", "del", "moveFrom"}


def _w_text(el: ET.Element) -> str:
    """Text of a paragraph / cell: runs, tabs and line breaks; skips deleted (tracked) text and field codes."""
    out: list[str] = []

    def walk(node: ET.Element) -> None:
        for ch in node:
            tag = _ln(ch.tag)
            if tag in _SKIP_W:
                continue
            if tag == "t":
                out.append(ch.text or "")
            elif tag == "tab":
                out.append("\t")
            elif tag in ("br", "cr"):
                out.append("\n")
            elif tag == "noBreakHyphen":
                out.append("-")
            elif tag == "p":                             # paragraphs of a cell / text box
                walk(ch)
                out.append("\n")
            else:
                walk(ch)

    walk(el)
    return "".join(out).strip()


def _heading_level(name: str) -> int | None:
    m = re.match(r"(?i)heading\s*(\d)$", name.strip())
    if m:
        return max(1, min(6, int(m.group(1))))
    return {"title": 1, "subtitle": 2}.get(name.strip().lower())


@dataclass
class _DocxStyle:
    heading: int | None = None
    num_id: str = ""
    ilvl: int = 0
    list_kind: str = ""


def _docx_styles(zf: zipfile.ZipFile, part: str) -> dict[str, _DocxStyle]:
    root = _xml_root(zf, part, optional=True)
    styles: dict[str, _DocxStyle] = {}
    for st in _children(root, "style"):
        sid, name = _attr(st, "styleId"), _val(_child(st, "name"))
        info = _DocxStyle(heading=_heading_level(name) or _heading_level(sid))
        ppr = _child(st, "pPr")
        lvl = _child(ppr, "outlineLvl")
        if info.heading is None and _int(_val(lvl), 9) < 6:
            info.heading = _int(_val(lvl)) + 1
        num = _child(ppr, "numPr", "numId")
        if num is not None:
            info.num_id, info.ilvl = _val(num), _int(_val(_child(ppr, "numPr", "ilvl")))
        low = name.lower()
        info.list_kind = "bullet" if low.startswith("list bullet") else "number" if low.startswith("list number") else ""
        styles[sid] = info
    return styles


def _docx_numbering(zf: zipfile.ZipFile, part: str) -> dict[tuple[str, int], str]:
    """(numId, level) → number format ("bullet", "decimal", ...)."""
    root = _xml_root(zf, part, optional=True)
    abstract: dict[str, dict[int, str]] = {}
    for a in _children(root, "abstractNum"):
        abstract[_attr(a, "abstractNumId")] = {
            _int(_attr(lv, "ilvl")): _val(_child(lv, "numFmt"), "decimal")
            for lv in _children(a, "lvl")
        }
    out = {}
    for n in _children(root, "num"):
        for lvl, fmt in abstract.get(_val(_child(n, "abstractNumId")), {}).items():
            out[(_attr(n, "numId"), lvl)] = fmt
    return out


def _w_table(tbl: ET.Element) -> str:
    rows = []
    for tr in _children(tbl, "tr"):
        cells = [_cell(_w_text(tc)) for tc in tr.iter() if _ln(tc.tag) == "tc" and _is_direct_cell(tr, tc)]
        if any(cells):
            rows.append(cells)
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    lines = [_pipe_row(rows[0])]
    if len(rows) > 1:
        lines += [_pipe_row(["---"] * width)] + [_pipe_row(r) for r in rows[1:]]
    return "\n".join(lines)


def _is_direct_cell(tr: ET.Element, tc: ET.Element) -> bool:
    # cells sit directly under the row, or under a content control (w:sdt / w:sdtContent) in the row
    return any(tc is c for c in tr) or any(tc is c for s in tr if _ln(s.tag) == "sdt" for g in s for c in g)


class _DocxWriter:
    def __init__(self, styles: dict[str, _DocxStyle], numbering: dict[tuple[str, int], str]):
        self.styles, self.numbering = styles, numbering
        self.blocks: list[tuple[str, str]] = []           # (kind, text); kind "li" lines are joined by single newlines
        self.counters: dict[str, list[int]] = {}

    def body(self, parent: ET.Element) -> None:
        for el in parent:
            tag = _ln(el.tag)
            if tag == "p":
                self.paragraph(el)
            elif tag == "tbl":
                table = _w_table(el)
                if table:
                    self.blocks.append(("tbl", table))
            elif tag in ("sdt", "sdtContent", "ins", "moveTo", "customXml", "smartTag"):
                self.body(el)

    def paragraph(self, p: ET.Element) -> None:
        text = _w_text(p)
        if not text:
            return
        ppr = _child(p, "pPr")
        style_el = _child(ppr, "pStyle")
        style = self.styles.get(_val(style_el), _DocxStyle())
        heading = style.heading or _heading_level(_val(style_el))      # style id as a fallback when styles.xml is absent
        lvl_el = _child(ppr, "outlineLvl")
        if heading is None and _int(_val(lvl_el), 9) < 6:
            heading = _int(_val(lvl_el)) + 1
        if heading:
            self.blocks.append(("h", "#" * heading + " " + " ".join(text.split())))
            return
        num_el, ilvl_el = _child(ppr, "numPr", "numId"), _child(ppr, "numPr", "ilvl")
        num_id = _val(num_el) if num_el is not None else style.num_id
        ilvl = _int(_val(ilvl_el)) if ilvl_el is not None else style.ilvl
        if (num_id and num_id != "0") or style.list_kind:
            fmt = self.numbering.get((num_id, ilvl), "bullet" if style.list_kind != "number" else "decimal")
            if fmt in ("bullet", "none"):
                marker = "-"
            else:
                counts = self.counters.setdefault(num_id, [])
                del counts[ilvl + 1:]
                counts.extend([0] * (ilvl + 1 - len(counts)))
                counts[ilvl] += 1
                marker = f"{counts[ilvl]}."
            self.blocks.append(("li", "  " * ilvl + f"{marker} {text}"))
            return
        self.blocks.append(("p", text))

    def text(self) -> str:
        out, prev = [], ""
        for kind, text in self.blocks:
            out.append(("\n" if kind == "li" and prev == "li" else "\n\n") + text)
            prev = kind
        return "".join(out).strip()


def parse_docx(zf: zipfile.ZipFile) -> list[Page]:
    main = _main_part(zf, "word/document.xml")
    root = _xml_root(zf, main)
    rels = {typ.rsplit("/", 1)[-1]: target for typ, target in _rels(zf, main).values()}
    base = posixpath.dirname(main)
    writer = _DocxWriter(_docx_styles(zf, rels.get("styles", posixpath.join(base, "styles.xml"))),
                         _docx_numbering(zf, rels.get("numbering", posixpath.join(base, "numbering.xml"))))
    body = _child(root, "body")
    writer.body(body if body is not None else root)
    for kind, label in (("footnotes", "Footnotes"), ("endnotes", "Endnotes")):
        notes = _xml_root(zf, rels.get(kind, posixpath.join(base, f"{kind}.xml")), optional=True)
        texts = [t for n in _children(notes, kind[:-1]) if _attr(n, "type") not in ("separator", "continuationSeparator")
                 for t in [_w_text(n)] if t]
        if texts:
            writer.blocks.append(("h", f"## {label}"))
            writer.blocks.extend(("li", f"{i}. {t}") for i, t in enumerate(texts, start=1))
    text = writer.text()
    if not text:
        raise UnsupportedDocument("Word document has no text to ingest (it may contain only images; export it to PDF and "
                                  "use OCR)")
    return [Page(None, text)]


# ── PPTX ────────────────────────────────────────────────────────────────────
_PH_SKIP = {"sldNum", "dt", "ftr", "hdr", "sldImg"}


def _a_paragraphs(tx: ET.Element) -> list[tuple[int, str]]:
    out = []
    for p in _children(tx, "p"):
        bits: list[str] = []
        for ch in p:
            tag = _ln(ch.tag)
            if tag in ("r", "fld"):
                bits.extend(t.text or "" for t in _children(ch, "t"))
            elif tag == "br":
                bits.append("\n")
        text = "".join(bits).strip()
        if text:
            ppr = _child(p, "pPr")
            out.append((_int(ppr.get("lvl")) if ppr is not None else 0, text))
    return out


def _slide_blocks(node: ET.Element, blocks: list[str], titles: list[str]) -> None:
    for el in node:
        tag = _ln(el.tag)
        if tag == "sp":
            ph = next((x for x in el.iter() if _ln(x.tag) == "ph"), None)
            kind = ph.get("type", "body") if ph is not None else ""
            tx = _child(el, "txBody")
            if kind in _PH_SKIP or tx is None:
                continue
            paras = _a_paragraphs(tx)
            if kind in ("title", "ctrTitle") and paras:
                titles.append(" ".join(" ".join(t.split()) for _, t in paras))
            elif paras:
                blocks.append("\n".join(t if lvl < 1 else "  " * (lvl - 1) + "- " + t for lvl, t in paras))
        elif tag == "graphicFrame":
            for tbl in (x for x in el.iter() if _ln(x.tag) == "tbl"):
                rows = [[_cell(" ".join(t for tx in _children(tc, "txBody") for _, t in _a_paragraphs(tx)))
                         for tc in _children(tr, "tc")] for tr in _children(tbl, "tr")]
                rows = [r for r in rows if any(r)]
                if rows:
                    width = max(len(r) for r in rows)
                    rows = [r + [""] * (width - len(r)) for r in rows]
                    blocks.append("\n".join([_pipe_row(rows[0]), _pipe_row(["---"] * width)] + [_pipe_row(r) for r in rows[1:]]))
        elif tag != "Fallback":
            _slide_blocks(el, blocks, titles)


def parse_pptx(zf: zipfile.ZipFile) -> list[Page]:
    main = _main_part(zf, "ppt/presentation.xml")
    rels = _rels(zf, main)
    root = _xml_root(zf, main, optional=True)
    slides = [rels[_rid(s)][1] for s in _children(_child(root, "sldIdLst"), "sldId") if _rid(s) in rels]
    slides = [s for s in slides if s in zf.namelist()]
    if not slides:  # damaged presentation.xml: fall back to file order
        slides = sorted((n for n in zf.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
                        key=lambda n: _int(re.findall(r"\d+", n)[-1]))
    pages = []
    for i, part in enumerate(slides, start=1):
        blocks: list[str] = []
        titles: list[str] = []
        _slide_blocks(_xml_root(zf, part), blocks, titles)
        text = "\n\n".join([f"# {t}" for t in titles[:1]] + titles[1:] + blocks)
        notes_part = next((t for typ, t in _rels(zf, part).values() if typ.endswith("/notesSlide")), None)
        if notes_part and notes_part in zf.namelist():
            note_blocks: list[str] = []
            _slide_blocks(_xml_root(zf, notes_part), note_blocks, note_blocks)
            if note_blocks:
                text = (text + "\n\n" if text else "") + "Notes:\n" + "\n".join(note_blocks)
        pages.append(Page(i, text))
    if not any(p.text for p in pages):
        raise UnsupportedDocument("presentation has no text to ingest (slides may be images only; export to PDF and use OCR)")
    return pages


# ── XLSX ────────────────────────────────────────────────────────────────────
_BUILTIN_DATE_FMTS = set(range(14, 23)) | set(range(27, 37)) | set(range(45, 48)) | set(range(50, 59))


def _fmt_kind(fmt_id: int, code: str) -> str:
    if fmt_id in _BUILTIN_DATE_FMTS:
        return "date"
    if fmt_id in (9, 10):
        return "pct"
    bare = re.sub(r'\[[^\]]*\]|"[^"]*"|\\.', "", code).lower()
    if bare and "general" not in bare and re.search(r"[dmyhs]", bare):
        return "date"
    return "pct" if "%" in bare else ""


def _number_text(f: float) -> str:
    return str(int(f)) if f.is_integer() and abs(f) < 1e15 else f"{f:.15g}"


def serial_to_text(serial: float, date1904: bool = False) -> str:
    """Excel date serial → ISO text (date, date-time, or time of day for values below 1)."""
    try:
        dt = (datetime(1904, 1, 1) if date1904 else datetime(1899, 12, 30)) + timedelta(seconds=round(serial * 86400))
    except (OverflowError, ValueError):
        return _number_text(serial)
    if 0 <= serial < 1:
        return dt.strftime("%H:%M:%S")
    return dt.strftime("%Y-%m-%d") if (dt.hour, dt.minute, dt.second) == (0, 0, 0) else dt.strftime("%Y-%m-%d %H:%M:%S")


def _col_index(ref: str) -> int:
    n = 0
    for ch in ref:
        if not ch.isalpha():
            break
        n = n * 26 + (ord(ch.upper()) - 64)
    return n - 1


def _si_text(si: ET.Element) -> str:
    bits = []
    for ch in si:
        tag = _ln(ch.tag)
        if tag == "t":
            bits.append(ch.text or "")
        elif tag == "r":
            bits.extend(t.text or "" for t in _children(ch, "t"))
    return "".join(bits)


def _xlsx_cell(c: ET.Element, shared: list[str], kinds: list[str], date1904: bool) -> str:
    t = c.get("t", "n")
    v_el = _child(c, "v")
    v = (v_el.text or "") if v_el is not None else ""
    if t == "inlineStr":
        is_el = _child(c, "is")
        return _si_text(is_el) if is_el is not None else v
    if t == "s":
        i = _int(v, -1)
        return shared[i] if 0 <= i < len(shared) else ""
    if t == "b":
        return {"1": "TRUE", "0": "FALSE"}.get(v, v)
    if t != "n" or not v:
        return v
    try:
        f = float(v)
    except ValueError:
        return v
    s = _int(c.get("s"), -1)
    kind = kinds[s] if 0 <= s < len(kinds) else ""
    if kind == "date":
        return serial_to_text(f, date1904)
    return _number_text(f * 100) + "%" if kind == "pct" else _number_text(f)


def _xlsx_sheet(zf: zipfile.ZipFile, part: str, shared: list[str], kinds: list[str], date1904: bool) -> Table:
    lim = limits()
    table = Table(rows=[])
    sheet_data, prev = None, 0
    for ev, el in _xml_events(zf, part, ("start", "end")):
        tag = _ln(el.tag)
        if ev == "start":
            if tag == "sheetData":
                sheet_data = el
            continue
        if tag == "dimension":
            m = re.search(r"(\d+)$", el.get("ref", ""))
            table.total_rows = int(m.group(1)) if m else None
        elif tag == "row":
            prev = n = _int(el.get("r"), prev + 1)
            cells: dict[int, str] = {}
            ci = -1
            for c in _children(el, "c"):
                ci = _col_index(c.get("r", "")) if c.get("r") else ci + 1
                if ci >= lim["max_cols"]:
                    table.cols_truncated = True
                    continue
                val = _xlsx_cell(c, shared, kinds, date1904)
                if val.strip():
                    cells[max(ci, 0)] = val
            if cells:
                if len(table.rows) > lim["max_rows"]:
                    table.truncated = True
                    break
                table.rows.append((n, [cells.get(i, "") for i in range(max(cells) + 1)]))
            if sheet_data is not None:
                sheet_data.clear()                       # keep memory flat on very large sheets
    return table


def parse_xlsx(zf: zipfile.ZipFile) -> list[Page]:
    main = _main_part(zf, "xl/workbook.xml")
    root = _xml_root(zf, main)
    rels = _rels(zf, main)
    by_type = {typ.rsplit("/", 1)[-1]: target for typ, target in rels.values()}
    base = posixpath.dirname(main)
    shared: list[str] = []
    shared_part = by_type.get("sharedStrings", posixpath.join(base, "sharedStrings.xml"))
    if shared_part in zf.namelist():
        for _ev, el in _xml_events(zf, shared_part):
            if _ln(el.tag) == "si":
                shared.append(_si_text(el))
                el.clear()
    kinds: list[str] = []
    styles = _xml_root(zf, by_type.get("styles", posixpath.join(base, "styles.xml")), optional=True)
    codes = {_int(f.get("numFmtId")): f.get("formatCode", "") for f in _children(_child(styles, "numFmts"), "numFmt")}
    for xf in _children(_child(styles, "cellXfs"), "xf"):
        fid = _int(xf.get("numFmtId"))
        kinds.append(_fmt_kind(fid, codes.get(fid, "")))
    pr = _child(root, "workbookPr")
    date1904 = pr is not None and pr.get("date1904", "0").lower() in ("1", "true")
    sheets = []
    for sh in _children(_child(root, "sheets"), "sheet"):
        target = rels.get(_rid(sh), ("", ""))[1]
        if target in zf.namelist() and "/chartsheets/" not in target:
            sheets.append((sh.get("name", f"Sheet{len(sheets) + 1}"), _xlsx_sheet(zf, target, shared, kinds, date1904)))
    return _sheet_pages(sheets, "workbook")


# ── OpenDocument (ODS, ODT, ODP) ────────────────────────────────────────────
def _odf_text(el: ET.Element) -> str:
    out = [el.text or ""]
    for ch in el:
        tag = _ln(ch.tag)
        if tag == "s":
            out.append(" " * max(1, _int(_attr(ch, "c"), 1)))
        elif tag == "tab":
            out.append("\t")
        elif tag == "line-break":
            out.append("\n")
        elif tag not in ("annotation", "note-citation", "tracked-changes", "page-number", "page-count"):
            out.append(_odf_text(ch))
        out.append(ch.tail or "")
    return "".join(out)


def _ods_row(row: ET.Element, max_cols: int) -> tuple[list[str], bool]:
    cells: list[str] = []
    over = False
    for c in row:
        if _ln(c.tag) not in ("table-cell", "covered-table-cell"):
            continue
        text = "\n".join(_odf_text(p) for p in _children(c, "p")).strip()
        if not text:
            text = _attr(c, "date-value") or _attr(c, "time-value") or _attr(c, "value") or _attr(c, "string-value")
        rep = max(1, _int(_attr(c, "number-columns-repeated"), 1))
        room = max_cols - len(cells)
        if rep > room:
            over = over or bool(text)
            rep = max(room, 0)
        cells.extend([text] * rep)
    while cells and not cells[-1]:
        cells.pop()
    return cells, over


def parse_ods(zf: zipfile.ZipFile) -> list[Page]:
    lim = limits()
    sheets: list[tuple[str, Table]] = []
    table: Table | None = None
    n = 0
    for ev, el in _xml_events(zf, "content.xml", ("start", "end")):
        tag = _ln(el.tag)
        if ev == "start":
            if tag == "table":
                table, n = Table(rows=[]), 0
                sheets.append((_attr(el, "name", f"Sheet{len(sheets) + 1}"), table))
            continue
        if tag == "table-row" and table is not None:
            rep = max(1, _int(_attr(el, "number-rows-repeated"), 1))
            cells, over = _ods_row(el, lim["max_cols"])
            table.cols_truncated = table.cols_truncated or over
            if cells:
                for k in range(rep):
                    if len(table.rows) > lim["max_rows"]:
                        table.truncated = True
                        break
                    table.rows.append((n + k + 1, cells))
            n += rep
            el.clear()
    return _sheet_pages(sheets, "spreadsheet")


def _odf_blocks(node: ET.Element, blocks: list[str], depth: int = 0) -> None:
    for el in node:
        tag = _ln(el.tag)
        if tag == "h":
            text = " ".join(_odf_text(el).split())
            if text:
                blocks.append("#" * max(1, min(6, _int(_attr(el, "outline-level"), 1))) + " " + text)
        elif tag == "p":
            text = _odf_text(el).strip()
            if text:
                blocks.append(text)
            _odf_blocks(el, blocks, depth)               # text boxes / frames anchored in the paragraph
        elif tag == "list":
            items: list[str] = []
            for item in (x for x in el if _ln(x.tag) in ("list-item", "list-header")):
                sub: list[str] = []
                _odf_blocks(item, sub, depth + 1)
                items.extend(s if s.lstrip().startswith("- ") else "  " * depth + "- " + s for b in sub for s in b.split("\n"))
            if items:
                blocks.append("\n".join(items))
        elif tag == "table":
            rows = [r for r in (_ods_row(tr, 200)[0] for tr in el.iter() if _ln(tr.tag) == "table-row") if r]
            if rows:
                width = max(len(r) for r in rows)
                rows = [[_cell(c) for c in r] + [""] * (width - len(r)) for r in rows]
                blocks.append("\n".join([_pipe_row(rows[0]), _pipe_row(["---"] * width)] + [_pipe_row(r) for r in rows[1:]]))
        elif tag not in ("notes", "tracked-changes", "annotation", "forms", "sequence-decls"):
            _odf_blocks(el, blocks, depth)


def parse_odf_text(zf: zipfile.ZipFile, slides: bool) -> list[Page]:
    root = _xml_root(zf, "content.xml")
    body = _child(root, "body")
    container = next(iter(body), None) if body is not None else None
    if container is None:
        raise UnsupportedDocument("OpenDocument file has no body to ingest")
    pages: list[Page] = []
    if slides:
        for i, page in enumerate(_children(container, "page"), start=1):
            blocks: list[str] = []
            _odf_blocks(page, blocks)
            notes: list[str] = []
            for nt in _children(page, "notes"):
                _odf_blocks(nt, notes)
            pages.append(Page(i, "\n\n".join(blocks + (["Notes:\n" + "\n".join(notes)] if notes else []))))
    else:
        blocks = []
        _odf_blocks(container, blocks)
        pages.append(Page(None, "\n\n".join(blocks)))
    if not any(p.text for p in pages):
        raise UnsupportedDocument("OpenDocument file has no text to ingest")
    return pages


def parse_office(data: bytes, ext: str) -> list[Page]:
    """Any zip-based Office file. The kind is taken from the archive contents, so a mis-named file still works."""
    with open_archive(data, ext) as zf:
        names = set(zf.namelist())
        mimetype = zf.read("mimetype")[:200].decode("ascii", "replace") if "mimetype" in names else ""
        if "word/document.xml" in names:
            return parse_docx(zf)
        if "ppt/presentation.xml" in names or any(n.startswith("ppt/slides/") for n in names):
            return parse_pptx(zf)
        if "xl/workbook.xml" in names:
            return parse_xlsx(zf)
        if "content.xml" in names:
            if "spreadsheet" in mimetype or (not mimetype and ext == ".ods"):
                return parse_ods(zf)
            return parse_odf_text(zf, slides="presentation" in mimetype or (not mimetype and ext == ".odp"))
        if any(n.endswith(".bin") and n.startswith("xl/") for n in names):
            raise UnsupportedDocument(f"could not read '{ext}' file: binary workbooks (xlsb) are not supported; save it as "
                                      "xlsx and upload again")
    raise UnsupportedDocument(f"could not read '{ext}' file: it is a zip archive but not a Word, PowerPoint, Excel or "
                              "OpenDocument file")


# ── legacy binary Office ────────────────────────────────────────────────────
def parse_legacy(data: bytes, ext: str) -> list[Page]:
    if data.startswith(b"PK"):                           # new format saved under an old extension
        return parse_office(data, ext)
    modern = {".xls": "xlsx", ".doc": "docx", ".ppt": "pptx"}.get(ext, "a current Office format")
    if ext != ".xls":
        raise UnsupportedDocument(f"legacy binary '{ext}' files are not supported; open the file in Word / PowerPoint / "
                                  f"LibreOffice, save it as {modern} (or PDF) and upload again")
    try:
        import xlrd
    except ImportError as e:
        raise UnsupportedDocument("legacy '.xls' workbooks need the optional 'xlrd' package (pip install xlrd); "
                                  "otherwise save the file as xlsx and upload again") from e
    lim = limits()
    try:
        book = xlrd.open_workbook(file_contents=data)
    except Exception as e:
        raise UnsupportedDocument(f"could not read '.xls' file: {e}. Save it as xlsx and upload again") from e
    sheets = []
    for sheet in book.sheets():
        table = Table(rows=[], total_rows=sheet.nrows)
        for r in range(sheet.nrows):
            cells = []
            for c in range(min(sheet.ncols, lim["max_cols"])):
                cell = sheet.cell(r, c)
                v = cell.value
                if cell.ctype == 3:                      # XL_CELL_DATE
                    v = serial_to_text(float(v), bool(book.datemode))
                elif cell.ctype == 4:                    # XL_CELL_BOOLEAN
                    v = "TRUE" if v else "FALSE"
                elif isinstance(v, float):
                    v = _number_text(v)
                cells.append(str(v))
            if any(c.strip() for c in cells):
                if len(table.rows) > lim["max_rows"]:
                    table.truncated = True
                    break
                table.rows.append((r + 1, cells))
        table.cols_truncated = sheet.ncols > lim["max_cols"]
        sheets.append((sheet.name, table))
    return _sheet_pages(sheets, "workbook")


# ── OCR and transcription (optional external services) ──────────────────────
@dataclass
class ServiceConfig:
    url: str
    model: str
    api_key: str = ""
    timeout: float = 120.0


def _service(prefix: str, suffix: str) -> ServiceConfig | None:
    url, model = os.environ.get(f"{prefix}_URL", "").strip(), os.environ.get(f"{prefix}_MODEL", "").strip()
    if not url or not model:
        return None
    if not url.split("?")[0].rstrip("/").endswith(suffix):
        url = url.rstrip("/") + suffix
    key_env = os.environ.get(f"{prefix}_API_KEY_ENV", "").strip()
    return ServiceConfig(url, model, os.environ.get(key_env, "") if key_env else "", float(_env_int(f"{prefix}_TIMEOUT", 120)))


def ocr_config() -> ServiceConfig | None:
    return _service("GB_OCR", "/chat/completions")


def transcribe_config() -> ServiceConfig | None:
    return _service("GB_TRANSCRIBE", "/audio/transcriptions")


def _headers(cfg: ServiceConfig) -> dict[str, str]:
    if not cfg.api_key:
        return {}
    return {"Authorization": f"Bearer {cfg.api_key}", "api-key": cfg.api_key}


def _call(cfg: ServiceConfig, client: httpx.Client | None, what: str, **kw: Any) -> httpx.Response:
    client = client or http_retry.shared_client(cfg.timeout)
    try:
        r = http_retry.post(client, cfg.url, attempts=3, what=what, headers=_headers(cfg), **kw)
    except httpx.HTTPError as e:
        raise ExternalServiceError(f"{what} service is unreachable ({type(e).__name__}); check the configured URL") from e
    if r.status_code >= 400:
        raise ExternalServiceError(f"{what} service answered HTTP {r.status_code}: {r.text[:300]}")
    return r


def ocr_image(image: bytes, mime: str = "image/png", *, client: httpx.Client | None = None,
              cfg: ServiceConfig | None = None) -> str:
    """Send one page image to the configured vision chat-completions endpoint; returns its markdown transcription."""
    cfg = cfg or ocr_config()
    if cfg is None:
        raise UnsupportedDocument("OCR is not configured: set GB_OCR_URL and GB_OCR_MODEL (and GB_OCR_API_KEY_ENV, the name "
                                  "of the environment variable holding the key) to read images and scanned PDFs")
    cap = limits()["ocr_max_mb"]
    if len(image) > cap * 2**20:
        raise UnsupportedDocument(f"image is {len(image) // 2**20} MB; the OCR limit is {cap} MB (GB_OCR_MAX_MB)")
    url = f"data:{mime};base64,{base64.b64encode(image).decode('ascii')}"
    body = {"model": cfg.model, "temperature": 0, "messages": [{"role": "user", "content": [
        {"type": "text", "text": OCR_PROMPT}, {"type": "image_url", "image_url": {"url": url}}]}]}
    r = _call(cfg, client, "OCR", json=body)
    try:
        content = r.json()["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as e:
        raise ExternalServiceError("OCR service returned an unexpected reply (no choices[0].message.content)") from e
    if isinstance(content, list):                        # content parts
        content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
    text = str(content or "").strip()
    m = re.fullmatch(r"```[a-zA-Z]*\n(.*?)\n?```", text, flags=re.S)
    return (m.group(1) if m else text).strip()


def _image_frames(data: bytes, ext: str) -> list[tuple[bytes, str]]:
    """Images as (bytes, mime). TIFF / BMP are converted to PNG when Pillow is installed (one per TIFF frame)."""
    mime = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".tif": "image/tiff", ".tiff": "image/tiff"}.get(ext, f"image/{ext[1:]}")
    if ext not in (".tif", ".tiff", ".bmp"):
        return [(data, mime)]
    try:
        from PIL import Image
    except ImportError:
        return [(data, mime)]                            # many vision servers accept these directly
    frames = []
    with Image.open(io.BytesIO(data)) as im:
        for i in range(min(getattr(im, "n_frames", 1), limits()["ocr_max_pages"])):
            im.seek(i)
            buf = io.BytesIO()
            im.convert("RGB").save(buf, "PNG")
            frames.append((buf.getvalue(), "image/png"))
    return frames


def parse_image(data: bytes, ext: str, *, client: httpx.Client | None = None) -> list[Page]:
    cfg = ocr_config()
    if cfg is None:
        raise UnsupportedDocument(f"'{ext}' images need OCR, which is not configured: set GB_OCR_URL and GB_OCR_MODEL (and "
                                  "GB_OCR_API_KEY_ENV, the name of the environment variable holding the key)")
    frames = _image_frames(data, ext)
    texts = [ocr_image(img, mime, client=client, cfg=cfg) for img, mime in frames]
    if not any(texts):
        raise UnsupportedDocument("OCR found no text in the image")
    return [Page(None, texts[0])] if len(texts) == 1 else [Page(i, t) for i, t in enumerate(texts, start=1)]


def _hms(seconds: Any) -> str:
    try:
        s = int(float(seconds))
    except (TypeError, ValueError):
        return ""
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def transcript_text(payload: Any) -> str:
    """Text of a transcription reply. Segments that carry a speaker become "Speaker [hh:mm:ss]: text" turns."""
    if not isinstance(payload, dict):
        return str(payload or "").strip()
    segments = [s for s in payload.get("segments") or [] if isinstance(s, dict) and str(s.get("text", "")).strip()]
    if not any(s.get("speaker") not in (None, "") for s in segments):
        return str(payload.get("text") or " ".join(str(s["text"]).strip() for s in segments)).strip()
    turns: list[list[Any]] = []
    for s in segments:
        raw = s.get("speaker")
        who = "Unknown speaker" if raw in (None, "") else str(raw)
        who = f"Speaker {who}" if who.isdigit() else who
        if turns and turns[-1][0] == who:
            turns[-1][2] += " " + str(s["text"]).strip()
        else:
            turns.append([who, _hms(s.get("start")), str(s["text"]).strip()])
    return "\n\n".join(f"{who} [{at}]: {text}" if at else f"{who}: {text}" for who, at, text in turns)


def parse_audio(filename: str, data: bytes, ext: str, *, client: httpx.Client | None = None) -> list[Page]:
    cfg = transcribe_config()
    if cfg is None:
        raise UnsupportedDocument(f"'{ext}' audio needs transcription, which is not configured: set GB_TRANSCRIBE_URL and "
                                  "GB_TRANSCRIBE_MODEL (and GB_TRANSCRIBE_API_KEY_ENV, the name of the environment variable "
                                  "holding the key)")
    cap = limits()["transcribe_max_mb"]
    if len(data) > cap * 2**20:
        raise UnsupportedDocument(f"audio file is {len(data) // 2**20} MB; the transcription limit is {cap} MB "
                                  "(GB_TRANSCRIBE_MAX_MB). Split or compress it and upload again")
    form = {"model": cfg.model, "response_format": os.environ.get("GB_TRANSCRIBE_RESPONSE_FORMAT", "").strip() or "verbose_json"}
    if os.environ.get("GB_TRANSCRIBE_LANGUAGE", "").strip():
        form["language"] = os.environ["GB_TRANSCRIBE_LANGUAGE"].strip()
    mime = mimetypes.guess_type("x" + ext)[0] or "application/octet-stream"
    name = re.sub(r"[^A-Za-z0-9._-]", "_", posixpath.basename(filename.replace("\\", "/"))) or "audio" + ext
    r = _call(cfg, client, "transcription", data=form, files={"file": (name, data, mime)})
    try:
        payload: Any = r.json()
    except ValueError:
        payload = r.text                                 # response_format=text
    text = transcript_text(payload)
    if not text:
        raise UnsupportedDocument("transcription found no speech in the audio file")
    return [Page(None, text)]


# ── PDF ─────────────────────────────────────────────────────────────────────
def _embedded_scan(page: Any) -> tuple[bytes, str] | None:
    """The largest JPEG embedded in a PDF page (scanners store each page as one), without any rasteriser."""
    best: tuple[int, bytes] | None = None
    try:
        xobjects = page["/Resources"]["/XObject"].get_object()
        for ref in xobjects.values():
            obj = ref.get_object()
            filters = obj.get("/Filter")
            filters = [str(f) for f in filters] if isinstance(filters, list) else [str(filters)]
            if obj.get("/Subtype") != "/Image" or filters[-1] not in ("/DCTDecode", "/DCT"):
                continue
            raw = obj.get_data() if len(filters) > 1 else obj._data
            area = _int(obj.get("/Width")) * _int(obj.get("/Height"))
            if raw and (best is None or area > best[0]):
                best = (area, bytes(raw))
    except Exception:  # no resources / unusual structure: nothing we can use
        return None
    return (best[1], "image/jpeg") if best else None


def _rasteriser(data: bytes) -> Callable[[int], tuple[bytes, str]] | None:
    """Page → PNG renderer when the optional pypdfium2 + Pillow packages are installed, else None."""
    try:
        import pypdfium2
        from PIL import Image  # noqa: F401 - pypdfium2 needs Pillow to export the bitmap
    except ImportError:
        return None
    doc = pypdfium2.PdfDocument(data)

    def render(i: int) -> tuple[bytes, str]:
        buf = io.BytesIO()
        doc[i].render(scale=2).to_pil().save(buf, "PNG")
        return buf.getvalue(), "image/png"

    return render


def parse_pdf(data: bytes, *, client: httpx.Client | None = None) -> list[Page]:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    pages = [Page(i + 1, (p.extract_text() or "").strip()) for i, p in enumerate(reader.pages)]
    empty = [i for i, p in enumerate(pages) if not p.text]
    if not empty:
        return pages
    cfg = ocr_config()
    if cfg is None:
        if len(empty) == len(pages):
            raise UnsupportedDocument("PDF has no extractable text (scanned?). Run OCR first, or set GB_OCR_URL and "
                                      "GB_OCR_MODEL so scanned pages are read automatically.")
        return pages
    render = _rasteriser(data)
    cap = limits()["ocr_max_pages"]
    no_image = 0
    for i in empty[:cap]:
        image = render(i) if render else _embedded_scan(reader.pages[i])
        if image is None:
            no_image += 1
            continue
        pages[i].text = ocr_image(image[0], image[1], client=client, cfg=cfg)
    if len(empty) > cap:
        log.warning("PDF has %d pages without text; only the first %d were sent to OCR (GB_OCR_MAX_PAGES)", len(empty), cap)
    if not any(p.text for p in pages):
        if no_image:
            raise UnsupportedDocument("scanned PDF could not be read: no PDF rasteriser is installed, so pages cannot be "
                                      "turned into images for OCR (only pages stored as one JPEG scan work without it). "
                                      "Install the optional 'pypdfium2' and 'Pillow' packages, or upload the pages as "
                                      "PNG/JPEG images.")
        raise UnsupportedDocument("PDF has no extractable text and OCR found none either")
    return pages


# ── dispatcher ──────────────────────────────────────────────────────────────
def parse(filename: str, data: bytes, *, client: httpx.Client | None = None) -> list[Page]:
    """Parse any supported file into pages. `client` is only used for OCR / transcription calls (tests inject one)."""
    ext = _ext(filename)
    if ext == ".pdf" or data[:5] == b"%PDF-":
        return parse_pdf(data, client=client)
    if ext == "":                                        # no extension: look at the first bytes
        if data.startswith(b"PK\x03\x04"):
            return parse_office(data, ext)
        if data.startswith(_OLE_MAGIC):
            raise UnsupportedDocument("legacy binary Office files (doc, xls, ppt) need an extension and, except xls with "
                                      "'xlrd' installed, must be saved as docx / xlsx / pptx first")
        ext = next((e for magic, e in _IMAGE_MAGIC if data.startswith(magic)), "")
    if ext in OFFICE_TYPES:
        return parse_office(data, ext)
    if ext in LEGACY_OFFICE_TYPES:
        return parse_legacy(data, ext)
    if ext in IMAGE_TYPES:
        return parse_image(data, ext, client=client)
    if ext in AUDIO_TYPES:
        return parse_audio(filename, data, ext, client=client)
    if ext in HTML_TYPES:
        return [Page(None, html_to_text(decode_text(data)))]
    if ext in TABULAR_TEXT_TYPES:
        return parse_delimited(data, ext)
    if ext in JSON_TYPES:
        return parse_json(data, ext)
    if ext in EMAIL_TYPES:
        return parse_eml(data)
    if ext in TEXT_TYPES or ext == "":
        return [Page(None, decode_text(data))]
    raise UnsupportedDocument(f"unsupported file type '{ext}' (supported: {SUPPORTED_SUMMARY})")
