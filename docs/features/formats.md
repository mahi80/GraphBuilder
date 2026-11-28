# Document formats ("ingest any data")

`parse_document(filename, data) -> list[Page]` (`backend/graphbuilder/pipeline/ingest.py`) now reads Office files,
spreadsheets, tabular text, e-mail, legacy-encoded text and, with optional external services, scanned PDFs, images and
audio. All readers live in `backend/graphbuilder/pipeline/formats.py`. No new API routes and no tables: every existing
ingestion path (upload, inbox folder, CLI, connectors) that calls `parse_document` gets the new formats.

## What is accepted

| Kind | Extensions | Pages returned | How it is rendered |
|---|---|---|---|
| PDF | `.pdf` (or `%PDF-` magic) | one per page | text layer; pages without text go to OCR when configured |
| Word | `.docx .docm .dotx`, `.odt` | one (`number = null`) | headings as `#`..`######`, paragraphs, lists (`- ` / `1. `, indented by level), tables as pipe rows, footnotes/endnotes at the end; tracked deletions dropped |
| PowerPoint | `.pptx .pptm .ppsx`, `.odp` | one per slide, in presentation order | `# title`, text boxes, bullets by level, tables as pipe rows, `Notes:` + speaker notes |
| Spreadsheet | `.xlsx .xlsm .xltx`, `.ods`, `.xls`* | one per non-empty sheet (`number` = sheet position) | `# Sheet: <name>` then the table (see below); dates as ISO, percentages as `12.5%`, booleans `TRUE/FALSE` |
| Delimited text | `.csv .tsv .tab` | one | delimiter sniffed (`,` `;` tab `\|`); same table rendering; single-column files stay plain text |
| Text | `.txt .md .markdown .log .text .rst .yaml .yml`, no extension | one | unchanged (Markdown is kept as is) |
| HTML | `.html .htm` | one | tags stripped, scripts/styles removed |
| JSON | `.json .jsonl .ndjson` | one | pretty-printed (2 spaces, Unicode kept); JSON Lines: one pretty record per paragraph; invalid JSON kept as text |
| E-mail | `.eml` | one | `From/To/Cc/Date/Subject`, `Attachments: names`, then the plain (or HTML → text) body; attachments are not parsed |
| Images | `.png .jpg .jpeg .tif .tiff .webp .gif .bmp` | one (multi-frame TIFF: one per frame, needs Pillow) | OCR service transcription (Markdown) |
| Audio | `.mp3 .wav .m4a .ogg .flac .webm .mp4 .mpga` | one | transcription; `Speaker [hh:mm:ss]: text` turns when the reply has speaker segments |

\* `.xls` needs the optional `xlrd` package. `.doc` and `.ppt` are rejected with advice to save as docx/pptx.
A zip-based file is identified by its contents, so a mis-named or extension-less Office file still works.

`ingest.SUPPORTED_EXTENSIONS` is the full sorted tuple; build upload accept-lists from it:

```
.bmp .csv .doc .docm .docx .dotx .eml .flac .gif .htm .html .jpeg .jpg .json .jsonl .log .m4a .markdown .md .mp3 .mp4
.mpga .ndjson .odp .ods .odt .ogg .pdf .png .ppsx .ppt .pptm .pptx .rst .tab .text .tif .tiff .tsv .txt .wav .webm
.webp .xls .xlsm .xlsx .xltx .yaml .yml
```
(plus the DITA/zip types the upload route already handles: `.dita .ditamap .bookmap .xml .zip`).

### Table rendering (spreadsheets, CSV/TSV)

* The first row with at least half of the widest row's cells filled is the header; rows above it are kept as text lines.
  Empty header cells are named `Column B`, `Column C`, ...
* Up to 2,000 characters: a pipe table (`| a | b |`, `| --- | --- |`, rows).
* Larger: one record per row, separated by blank lines, so every chunk keeps its column names:

  ```
  Row 17
  Customer: Asha
  Limit: 250000
  ```
* Truncation is always stated at the top of the page, e.g.
  `[Truncated: only the first 5,001 of 120,000 rows of this sheet were ingested. Split the file, or raise GB_FORMATS_MAX_ROWS, to ingest the rest.]`

### Text encodings

UTF-8/UTF-16/UTF-32 BOM → UTF-16 without BOM (NUL pattern) → strict UTF-8 → damaged UTF-8 (bad bytes become `�`) →
charset-normalizer when installed (needs 16+ non-ASCII bytes; East-Asian guesses for mostly-ASCII text are ignored) →
Windows-1252 → Latin-1. Decoding never raises.

## Using it (existing routes)

```
POST /api/workspaces/{ws}/documents      multipart: file=<any supported file>, extract=true|false
201 {"document_id": "...", "duplicate": false, "job_id": "...", "filename": "policy.docx"}
```

| Status | When | Example `detail` |
|---|---|---|
| 415 | type not supported, service not configured, corrupt / protected / oversized Office file | `unsupported file type '.exe' (supported: pdf, docx, pptx, xlsx, xls, ods, odt, odp, csv, tsv, txt, md, html, json, jsonl, eml; images (png, jpg, tiff) when GB_OCR_URL/GB_OCR_MODEL are set; audio (mp3, wav, m4a) when GB_TRANSCRIBE_URL/GB_TRANSCRIBE_MODEL are set)` |
| 415 | image without OCR | `'.png' images need OCR, which is not configured: set GB_OCR_URL and GB_OCR_MODEL (and GB_OCR_API_KEY_ENV, the name of the environment variable holding the key)` |
| 415 | audio without transcription | `'.mp3' audio needs transcription, which is not configured: set GB_TRANSCRIBE_URL and GB_TRANSCRIBE_MODEL (...)` |
| 415 | scanned PDF, OCR off | `PDF has no extractable text (scanned?). Run OCR first, or set GB_OCR_URL and GB_OCR_MODEL so scanned pages are read automatically.` |
| 415 | legacy file | `legacy binary '.doc' files are not supported; open the file in Word / PowerPoint / LibreOffice, save it as docx (or PDF) and upload again` |
| 415 | zip bomb | `'.xlsx' file expands to 900 MB (limit 500 MB, GB_FORMATS_MAX_UNZIPPED_MB); refusing to open it (possible zip bomb)` |
| 422 | OCR / transcription service failed | `could not read scan.png: OCR service answered HTTP 401: ...` |

In code: `parse_document(filename, data, client=None)`; `client` is an optional `httpx.Client` used only for
OCR/transcription (tests inject `httpx.MockTransport`). Parsing errors raise `UnsupportedDocument`; a failing external
service raises `formats.ExternalServiceError`.

## Settings (environment variables, all optional)

| Variable | Default | Meaning |
|---|---|---|
| `GB_OCR_URL` | unset = OCR off | OpenAI-compatible vision endpoint: a base URL (`.../v1`) or the full `.../chat/completions` URL (query string allowed, e.g. Azure `api-version`) |
| `GB_OCR_MODEL` | unset | model name sent as `model` |
| `GB_OCR_API_KEY_ENV` | unset | NAME of the environment variable holding the key (sent as `Authorization: Bearer` and `api-key`) |
| `GB_OCR_TIMEOUT` | 120 | seconds per call |
| `GB_OCR_MAX_MB` / `GB_OCR_MAX_PAGES` | 20 / 200 | largest image sent; most text-less PDF pages (or TIFF frames) sent per file |
| `GB_TRANSCRIBE_URL` | unset = off | OpenAI-compatible base URL or full `.../audio/transcriptions` URL |
| `GB_TRANSCRIBE_MODEL` | unset | model name |
| `GB_TRANSCRIBE_API_KEY_ENV` | unset | NAME of the environment variable holding the key |
| `GB_TRANSCRIBE_RESPONSE_FORMAT` | `verbose_json` | set e.g. `diarized_json` or `text` if the model requires it |
| `GB_TRANSCRIBE_LANGUAGE` | unset | optional language hint |
| `GB_TRANSCRIBE_TIMEOUT` / `GB_TRANSCRIBE_MAX_MB` | 120 / 25 | seconds per call; largest audio file |
| `GB_FORMATS_MAX_ROWS` | 5000 | data rows kept per sheet / CSV (plus the header) |
| `GB_FORMATS_MAX_COLS` | 200 | columns kept per sheet / CSV |
| `GB_FORMATS_MAX_UNZIPPED_MB` | 500 | total uncompressed size of an Office archive |
| `GB_FORMATS_MAX_PART_MB` | 50 | one XML part loaded whole (Word body, a slide, styles) |
| `GB_FORMATS_MAX_ZIP_ENTRIES` | 5000 | entries in an Office archive |

OCR request: `POST {GB_OCR_URL}` with `{"model", "temperature": 0, "messages": [{"role": "user", "content":
[{"type": "text", "text": <transcribe-to-markdown prompt>}, {"type": "image_url", "image_url": {"url":
"data:image/png;base64,..."}}]}]}`; the reply's `choices[0].message.content` is the page text.
Transcription request: multipart `file`, `model`, `response_format` (+ `language`); reply `{"text", "segments":
[{"start", "text", "speaker"}]}` or plain text. Calls retry (3 attempts) through `graphbuilder.http_retry`.

Scanned PDFs: pages with no text layer are OCRed. Without a rasteriser, only pages stored as one JPEG scan (typical
scanner output) can be sent; install the optional `pypdfium2` + `Pillow` packages to render any page.

## Safety and limits

* Zip archives are checked before reading: entry count, total uncompressed size, encrypted entries.
* XML containing `<!DOCTYPE` or `<!ENTITY` is rejected (no entity expansion, no external entities); `defusedxml` is
  used when installed. Sheets and shared strings are stream-parsed, so large workbooks stay flat in memory.
* Cell text is capped at 4,000 characters. The general upload size cap (`max_upload_mb`) still applies first.

## Not covered

RTF, `.doc`/`.ppt`/`.xlsb`, Word headers/footers/comments, chart and SmartArt text, images inside Office files,
e-mail attachments, `.msg`. Word files have no reliable page numbers, so citations for DOCX/ODT have no page.
