"""Document formats: OCR (images, scanned PDFs) and audio transcription through injected HTTP clients, and uploads."""

from __future__ import annotations

import base64
import io
import json
import logging
import sys
import types

import httpx
import pytest
from pypdf import PdfWriter
from pypdf.generic import DictionaryObject, NameObject, NumberObject, StreamObject

from graphbuilder.pipeline import formats
from graphbuilder.pipeline.formats import ExternalServiceError
from graphbuilder.pipeline.ingest import UnsupportedDocument, parse_document

from .test_formats import docx, wp, xlsx

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
JPEG = b"\xff\xd8\xff\xe0 fake scan"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for k in ("GB_OCR_URL", "GB_OCR_MODEL", "GB_OCR_API_KEY_ENV", "GB_TRANSCRIBE_URL", "GB_TRANSCRIBE_MODEL",
              "GB_TRANSCRIBE_API_KEY_ENV", "GB_TRANSCRIBE_LANGUAGE", "GB_TRANSCRIBE_RESPONSE_FORMAT"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr("time.sleep", lambda _s: None)


def ocr_on(monkeypatch, url="https://vision.example/v1"):
    monkeypatch.setenv("GB_OCR_URL", url)
    monkeypatch.setenv("GB_OCR_MODEL", "vision-1")
    monkeypatch.setenv("GB_OCR_API_KEY_ENV", "MY_OCR_KEY")
    monkeypatch.setenv("MY_OCR_KEY", "s3cret")


def ocr_client(reply=None, seen=None, status=200):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if seen is not None:
            seen.append((request, body))
        content = reply(len(seen) if seen is not None else 0) if callable(reply) else reply
        return httpx.Response(status, json={"choices": [{"message": {"content": content}}]})

    return httpx.Client(transport=httpx.MockTransport(handler))


def scanned_pdf(pages: list[bytes | None], text_first: bool = False) -> bytes:
    """PDF whose pages hold one JPEG each (None = an empty page with nothing to OCR)."""
    w = PdfWriter()
    for jpeg in pages:
        page = w.add_blank_page(200, 200)
        if jpeg is not None:
            img = StreamObject()
            img._data = jpeg
            img.update({NameObject("/Type"): NameObject("/XObject"), NameObject("/Subtype"): NameObject("/Image"),
                        NameObject("/Width"): NumberObject(100), NameObject("/Height"): NumberObject(100),
                        NameObject("/Filter"): NameObject("/DCTDecode")})
            small = StreamObject()
            small._data = b"\xff\xd8\xff tiny"
            small.update({NameObject("/Subtype"): NameObject("/Image"), NameObject("/Width"): NumberObject(2),
                          NameObject("/Height"): NumberObject(2), NameObject("/Filter"): NameObject("/DCTDecode")})
            other = StreamObject()
            other._data = b"raw"
            other.update({NameObject("/Subtype"): NameObject("/Image"), NameObject("/Filter"): NameObject("/FlateDecode")})
            page[NameObject("/Resources")] = DictionaryObject({NameObject("/XObject"): DictionaryObject({
                NameObject("/Im0"): w._add_object(small), NameObject("/Im1"): w._add_object(img),
                NameObject("/Im2"): w._add_object(other)})})
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


# ── not configured ──────────────────────────────────────────────────────────
def test_images_audio_and_scans_explain_which_settings_are_missing():
    with pytest.raises(UnsupportedDocument, match="GB_OCR_URL and GB_OCR_MODEL.*GB_OCR_API_KEY_ENV"):
        parse_document("scan.png", PNG)
    with pytest.raises(UnsupportedDocument, match="GB_TRANSCRIBE_URL and GB_TRANSCRIBE_MODEL"):
        parse_document("call.mp3", b"ID3")
    with pytest.raises(UnsupportedDocument, match="OCR first, or set GB_OCR_URL and GB_OCR_MODEL"):
        parse_document("scan.pdf", scanned_pdf([JPEG]))
    with pytest.raises(UnsupportedDocument, match="OCR is not configured"):
        formats.ocr_image(PNG)
    assert formats.ocr_config() is None and formats.transcribe_config() is None


# ── OCR ─────────────────────────────────────────────────────────────────────
def test_image_goes_to_the_vision_endpoint_as_a_data_url(monkeypatch):
    ocr_on(monkeypatch)
    seen: list = []
    client = ocr_client("```markdown\n# Invoice 42\n\n| Item | Amount |\n```", seen)
    (page,) = parse_document("invoice.JPG", JPEG, client=client)
    assert page.number is None and page.text == "# Invoice 42\n\n| Item | Amount |"
    request, body = seen[0]
    assert str(request.url) == "https://vision.example/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer s3cret" and request.headers["api-key"] == "s3cret"
    assert body["model"] == "vision-1" and body["temperature"] == 0
    text_part, image_part = body["messages"][0]["content"]
    assert "Markdown" in text_part["text"]
    assert image_part["image_url"]["url"] == "data:image/jpeg;base64," + base64.b64encode(JPEG).decode()
    # full endpoint URL is used as is; no key configured → no auth header; content parts are joined; magic-byte sniffing
    monkeypatch.setenv("GB_OCR_URL", "https://x.openai.azure.com/deployments/v/chat/completions?api-version=2024-06-01")
    monkeypatch.delenv("GB_OCR_API_KEY_ENV")
    seen.clear()
    parts = [{"type": "text", "text": "part one "}, {"type": "text", "text": "part two"}, "ignored"]
    assert parse_document("photo", PNG, client=ocr_client(parts, seen))[0].text == "part one part two"
    assert str(seen[0][0].url).endswith("/chat/completions?api-version=2024-06-01") and "authorization" not in seen[0][0].headers
    assert seen[0][1]["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_ocr_errors_are_reported_plainly(monkeypatch):
    ocr_on(monkeypatch)
    with pytest.raises(UnsupportedDocument, match="no text in the image"):
        parse_document("blank.png", PNG, client=ocr_client(""))
    with pytest.raises(ExternalServiceError, match="OCR service answered HTTP 401"):
        parse_document("a.png", PNG, client=ocr_client("x", status=401))
    bad_shape = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"choices": []})))
    with pytest.raises(ExternalServiceError, match="unexpected reply"):
        parse_document("a.png", PNG, client=bad_shape)

    def down(request):
        raise httpx.ConnectError("refused")

    with pytest.raises(ExternalServiceError, match="unreachable"):
        parse_document("a.png", PNG, client=httpx.Client(transport=httpx.MockTransport(down)))
    monkeypatch.setenv("GB_OCR_MAX_MB", "1")
    with pytest.raises(UnsupportedDocument, match="OCR limit is 1 MB"):
        parse_document("huge.png", PNG + b"\x00" * (2 * 2**20), client=ocr_client("x"))


def test_tiff_is_sent_as_is_without_pillow_and_split_into_frames_with_it(monkeypatch):
    ocr_on(monkeypatch)
    seen: list = []
    monkeypatch.setitem(sys.modules, "PIL", None)
    assert parse_document("fax.tiff", b"II*\x00data", client=ocr_client("fax text", seen))[0].text == "fax text"
    assert seen[0][1]["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/tiff;base64,")

    class FakeImage:
        n_frames = 2
        frame = 0

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def seek(self, i):
            self.frame = i

        def convert(self, mode):
            return self

        def save(self, buf, fmt):
            buf.write(b"PNG-frame-%d" % self.frame)

    pil = types.ModuleType("PIL")
    pil.Image = types.SimpleNamespace(open=lambda f: FakeImage())
    monkeypatch.setitem(sys.modules, "PIL", pil)
    seen.clear()
    pages = parse_document("fax.tif", b"II*\x00data", client=ocr_client(lambda n: f"page {n}", seen))
    assert [(p.number, p.text) for p in pages] == [(1, "page 1"), (2, "page 2")]
    assert base64.b64decode(seen[1][1]["messages"][0]["content"][1]["image_url"]["url"].split(",")[1]) == b"PNG-frame-1"


def test_scanned_pdf_uses_embedded_page_scans_when_no_rasteriser_is_installed(monkeypatch, caplog):
    ocr_on(monkeypatch)
    monkeypatch.setitem(sys.modules, "pypdfium2", None)
    seen: list = []
    pages = parse_document("scan.pdf", scanned_pdf([JPEG, None, JPEG]), client=ocr_client(lambda n: f"scan text {n}", seen))
    assert [(p.number, p.text) for p in pages] == [(1, "scan text 1"), (2, ""), (3, "scan text 2")]
    sent = seen[0][1]["messages"][0]["content"][1]["image_url"]["url"]
    assert sent == "data:image/jpeg;base64," + base64.b64encode(JPEG).decode()         # the largest JPEG on the page
    with pytest.raises(UnsupportedDocument, match="no PDF rasteriser is installed.*pypdfium2"):
        parse_document("vector.pdf", scanned_pdf([None]), client=ocr_client("unused"))
    with pytest.raises(UnsupportedDocument, match="OCR found none either"):
        parse_document("blank.pdf", scanned_pdf([JPEG]), client=ocr_client(""))
    monkeypatch.setenv("GB_OCR_MAX_PAGES", "1")
    seen.clear()
    with caplog.at_level(logging.WARNING):
        pages = parse_document("long.pdf", scanned_pdf([JPEG, JPEG]), client=ocr_client("first only", seen))
    assert [p.text for p in pages] == ["first only", ""] and len(seen) == 1 and "GB_OCR_MAX_PAGES" in caplog.text


def test_scanned_pdf_is_rasterised_when_pypdfium2_is_installed(monkeypatch):
    ocr_on(monkeypatch)

    class Bitmap:
        def __init__(self, i):
            self.i = i

        def to_pil(self):
            return types.SimpleNamespace(save=lambda buf, fmt: buf.write(b"render-%d" % self.i))

    class Doc:
        def __init__(self, data):
            assert data.startswith(b"%PDF")

        def __getitem__(self, i):
            return types.SimpleNamespace(render=lambda scale: Bitmap(i))

    pil = types.ModuleType("PIL")
    pil.Image = object()
    monkeypatch.setitem(sys.modules, "PIL", pil)
    monkeypatch.setitem(sys.modules, "pypdfium2", types.SimpleNamespace(PdfDocument=Doc))
    seen: list = []
    pages = parse_document("vector.pdf", scanned_pdf([None, None]), client=ocr_client(lambda n: f"p{n}", seen))
    assert [p.text for p in pages] == ["p1", "p2"]
    url = seen[1][1]["messages"][0]["content"][1]["image_url"]["url"]
    assert url.startswith("data:image/png;base64,") and base64.b64decode(url.split(",")[1]) == b"render-1"


def test_pdf_with_some_text_pages_is_kept_when_ocr_is_off():
    from .test_cov_misc import _pdf

    w = PdfWriter(clone_from=io.BytesIO(_pdf("Chapter one")))
    w.add_blank_page(200, 200)
    buf = io.BytesIO()
    w.write(buf)
    pages = parse_document("mixed.pdf", buf.getvalue())
    assert "Chapter one" in pages[0].text and pages[1].text == ""


# ── transcription ───────────────────────────────────────────────────────────
def transcribe_on(monkeypatch):
    monkeypatch.setenv("GB_TRANSCRIBE_URL", "https://stt.example/v1/")
    monkeypatch.setenv("GB_TRANSCRIBE_MODEL", "whisper-x")


def stt_client(reply, seen=None, status=200):
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(status, text=reply) if isinstance(reply, str) else httpx.Response(status, json=reply)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_audio_transcript_keeps_speaker_labels(monkeypatch):
    transcribe_on(monkeypatch)
    monkeypatch.setenv("GB_TRANSCRIBE_LANGUAGE", "en")
    monkeypatch.setenv("GB_TRANSCRIBE_API_KEY_ENV", "STT_KEY")
    monkeypatch.setenv("STT_KEY", "k1")
    seen: list = []
    reply = {"text": "ignored when speakers exist", "segments": [
        {"start": 0.0, "speaker": "A", "text": " Good morning."}, {"start": 2.5, "speaker": "A", "text": "Let us begin."},
        {"start": 3725.2, "speaker": 1, "text": "Thanks."}, {"start": "n/a", "speaker": None, "text": "(inaudible)"},
        {"start": 9, "speaker": "A", "text": "  "}, "junk"]}
    (page,) = parse_document("Board call (final).m4a", b"\x00audio", client=stt_client(reply, seen))
    assert page.text == ("A [00:00:00]: Good morning. Let us begin.\n\nSpeaker 1 [01:02:05]: Thanks.\n\n"
                         "Unknown speaker: (inaudible)")
    request = seen[0]
    assert str(request.url) == "https://stt.example/v1/audio/transcriptions" and request.headers["authorization"] == "Bearer k1"
    form = request.content
    assert b'name="model"\r\n\r\nwhisper-x' in form and b'name="response_format"\r\n\r\nverbose_json' in form
    assert b'name="language"\r\n\r\nen' in form and b'filename="Board_call__final_.m4a"' in form and b"\x00audio" in form


def test_audio_without_speakers_plain_text_replies_and_errors(monkeypatch):
    transcribe_on(monkeypatch)
    assert parse_document("a.wav", b"RIFF", client=stt_client({"text": " hello world "}))[0].text == "hello world"
    segs = {"segments": [{"text": "one"}, {"text": " two "}]}
    assert parse_document("a.mp3", b"ID3", client=stt_client(segs))[0].text == "one two"
    monkeypatch.setenv("GB_TRANSCRIBE_RESPONSE_FORMAT", "text")
    seen: list = []
    assert parse_document("a.mp3", b"ID3", client=stt_client("plain transcript\n", seen))[0].text == "plain transcript"
    assert b'name="response_format"\r\n\r\ntext' in seen[0].content
    with pytest.raises(UnsupportedDocument, match="no speech"):
        parse_document("silence.mp3", b"ID3", client=stt_client({"text": ""}))
    with pytest.raises(ExternalServiceError, match="transcription service answered HTTP 400: bad audio"):
        parse_document("a.mp3", b"ID3", client=stt_client("bad audio", status=400))
    monkeypatch.setenv("GB_TRANSCRIBE_MAX_MB", "1")
    with pytest.raises(UnsupportedDocument, match="transcription limit is 1 MB"):
        parse_document("long.wav", b"\x00" * (2 * 2**20), client=stt_client({"text": "x"}))
    assert formats.transcript_text(None) == "" and formats._hms(None) == ""


def test_default_client_is_the_shared_retrying_one(monkeypatch):
    ocr_on(monkeypatch)
    used = []
    monkeypatch.setattr(formats.http_retry, "shared_client", lambda timeout: used.append(timeout) or ocr_client("shared"))
    assert formats.ocr_image(PNG) == "shared" and used == [120.0]


# ── through the upload API ──────────────────────────────────────────────────
def test_office_files_upload_through_the_api(client, monkeypatch):
    assert client.post("/api/workspaces", json={"id": "acme", "name": "Acme Bank", "seed": "bfsi"}).status_code == 201
    ws = "/api/workspaces/acme"
    word = docx(wp("Card Policy", "Heading1") + wp("Late fees are capped at 500 rupees per month."))
    r = client.post(f"{ws}/documents", files={"file": ("policy.docx", word, "application/octet-stream")}, data={"extract": "false"})
    assert r.status_code == 201, r.text
    book = xlsx({"Fees": '<row><c t="inlineStr"><is><t>Fee</t></is></c><c t="inlineStr"><is><t>Cap</t></is></c></row>'
                         '<row><c t="inlineStr"><is><t>Late</t></is></c><c><v>500</v></c></row>'})
    r = client.post(f"{ws}/documents", files={"file": ("fees.xlsx", book, "application/octet-stream")}, data={"extract": "false"})
    assert r.status_code == 201, r.text
    names = {d["filename"] for d in client.get(f"{ws}/documents").json()}
    assert {"policy.docx", "fees.xlsx"} <= names
    r = client.post(f"{ws}/documents", files={"file": ("scan.png", PNG, "image/png")})
    assert r.status_code == 415 and "GB_OCR_URL" in r.json()["detail"]
    r = client.post(f"{ws}/documents", files={"file": ("broken.docx", b"PK\x03\x04 nope", "application/octet-stream")})
    assert r.status_code == 415 and "not a valid Office" in r.json()["detail"]
    ocr_on(monkeypatch)
    monkeypatch.setattr(formats.http_retry, "shared_client", lambda timeout: ocr_client("x", status=401))
    r = client.post(f"{ws}/documents", files={"file": ("scan2.png", PNG + b"1", "image/png")})
    assert r.status_code == 422 and "OCR service answered HTTP 401" in r.json()["detail"]
