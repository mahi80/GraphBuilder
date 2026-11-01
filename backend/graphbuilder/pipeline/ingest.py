"""Document parsing, PII redaction and chunking."""

from __future__ import annotations

import html
import io
import re
from dataclasses import dataclass

TEXT_TYPES = {".txt", ".md", ".markdown", ".csv", ".json", ".tsv", ".log"}
HTML_TYPES = {".html", ".htm"}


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


def parse_document(filename: str, data: bytes) -> list[Page]:
    ext = _ext(filename)
    if ext == ".pdf" or data[:5] == b"%PDF-":
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        pages = [Page(i + 1, (p.extract_text() or "").strip()) for i, p in enumerate(reader.pages)]
        if not any(p.text for p in pages):
            raise UnsupportedDocument("PDF has no extractable text (scanned?). Run OCR first.")
        return pages
    if ext in HTML_TYPES:
        raw = data.decode("utf-8", errors="replace")
        raw = re.sub(r"(?is)<(script|style).*?</\1>", " ", raw)
        raw = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</h\d>|</li>", "\n", raw)
        return [Page(None, html.unescape(re.sub(r"<[^>]+>", " ", raw)))]
    if ext in TEXT_TYPES or ext == "":
        return [Page(None, data.decode("utf-8", errors="replace"))]
    raise UnsupportedDocument(f"unsupported file type '{ext}' (supported: pdf, txt, md, html, csv, json)")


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
