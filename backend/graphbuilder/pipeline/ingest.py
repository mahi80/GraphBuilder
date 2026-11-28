"""Document parsing, PII redaction and chunking."""

from __future__ import annotations

import re
from dataclasses import dataclass

TEXT_TYPES = {".txt", ".md", ".markdown", ".csv", ".json", ".tsv", ".log", ".text", ".rst", ".yaml", ".yml"}
HTML_TYPES = {".html", ".htm"}
TABULAR_TEXT_TYPES = {".csv", ".tsv", ".tab"}
JSON_TYPES = {".json", ".jsonl", ".ndjson"}
EMAIL_TYPES = {".eml"}
OFFICE_TYPES = {".docx", ".docm", ".dotx", ".pptx", ".pptm", ".ppsx", ".xlsx", ".xlsm", ".xltx", ".ods", ".odt", ".odp"}
LEGACY_OFFICE_TYPES = {".xls", ".doc", ".ppt"}     # .xls needs the optional xlrd package; .doc/.ppt must be converted
IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp", ".gif", ".bmp"}     # need GB_OCR_URL + GB_OCR_MODEL
AUDIO_TYPES = {".mp3", ".wav", ".m4a", ".ogg", ".flac", ".webm", ".mp4", ".mpga"}     # need GB_TRANSCRIBE_URL + _MODEL
# Every extension parse_document accepts (upload accept-lists and folder scans should be built from this).
SUPPORTED_EXTENSIONS = tuple(sorted(
    {".pdf"} | TEXT_TYPES | HTML_TYPES | TABULAR_TEXT_TYPES | JSON_TYPES | EMAIL_TYPES | OFFICE_TYPES | LEGACY_OFFICE_TYPES
    | IMAGE_TYPES | AUDIO_TYPES
))
SUPPORTED_SUMMARY = (
    "pdf, docx, pptx, xlsx, xls, ods, odt, odp, csv, tsv, txt, md, html, json, jsonl, eml; "
    "images (png, jpg, tiff) when GB_OCR_URL/GB_OCR_MODEL are set; audio (mp3, wav, m4a) when "
    "GB_TRANSCRIBE_URL/GB_TRANSCRIBE_MODEL are set"
)


class UnsupportedDocument(ValueError):
    pass


@dataclass
class Page:
    number: int | None
    text: str


@dataclass
class ChunkSpec:
    seq: int
    page: int | None
    start: int  # character offset in the concatenated document text
    text: str


def _ext(filename: str) -> str:
    m = re.search(r"(\.[A-Za-z0-9]+)$", filename or "")
    return m.group(1).lower() if m else ""


def parse_document(filename: str, data: bytes, *, client=None) -> list[Page]:
    """Turn one uploaded file into pages of text. All formats live in `formats.py`; `client` (an httpx.Client) is
    only used for the optional OCR / transcription services."""
    from . import formats

    return formats.parse(filename, data, client=client)


# ── PII redaction (India-focused + generic) ─────────────────────────────────
_PII = [
    ("CARD", re.compile(r"\b(?:\d{4}[ -]){3}\d{4}\b|\b\d{16}\b")),
    ("AADHAAR", re.compile(r"\b[2-9]\d{3}[ -]?\d{4}[ -]?\d{4}\b")),
    ("PAN", re.compile(r"\b[A-Z]{3}[ABCFGHLJPTK][A-Z]\d{4}[A-Z]\b")),
    ("EMAIL", re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")),
    ("PHONE", re.compile(r"(?<!\d)(?:\+91[ -]?|0)?[6-9]\d{9}(?!\d)")),
]


def redact_pii(text: str) -> tuple[str, dict[str, int]]:
    counts: dict[str, int] = {}
    for label, rx in _PII:
        text, n = rx.subn(f"[{label}]", text)
        if n:
            counts[label] = n
    return text, counts


def _clean(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\x00", "")
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def chunk_pages(pages: list[Page], size: int = 2500, overlap: int = 200) -> list[ChunkSpec]:
    """Paragraph-aware chunking. Chunks never span pages, so page citations stay exact."""
    chunks: list[ChunkSpec] = []
    offset = 0
    for page in pages:
        text = _clean(page.text)
        if not text:
            continue
        paras = re.split(r"\n\s*\n", text)
        buf, buf_start, cursor = "", 0, 0
        for para in paras:
            pos = text.find(para, cursor)
            cursor = pos + len(para)
            if len(para) > size:  # hard-split very long paragraphs on sentence boundaries
                if buf:
                    chunks.append(ChunkSpec(len(chunks), page.number, offset + buf_start, buf))
                    buf = ""
                i = 0
                while i < len(para):
                    end = min(i + size, len(para))
                    if end < len(para):
                        dot = para.rfind(". ", i + size // 2, end)
                        end = dot + 1 if dot > 0 else end
                    chunks.append(ChunkSpec(len(chunks), page.number, offset + pos + i, para[i:end].strip()))
                    i = max(end - overlap, i + 1) if end < len(para) else end
                continue
            if not buf:
                buf, buf_start = para, pos
            elif len(buf) + 2 + len(para) <= size:
                buf += "\n\n" + para
            else:
                chunks.append(ChunkSpec(len(chunks), page.number, offset + buf_start, buf))
                tail = buf[-overlap:] if overlap else ""
                cut = tail.find(" ")
                tail = tail[cut + 1 :] if cut >= 0 else tail
                buf, buf_start = (tail + "\n\n" + para) if tail else para, pos - len(tail) - 2 if tail else pos
        if buf:
            chunks.append(ChunkSpec(len(chunks), page.number, offset + buf_start, buf))
        offset += len(text) + 2
    return chunks
