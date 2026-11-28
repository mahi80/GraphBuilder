"""Document formats: Office (zip + XML), tabular text, encodings, JSON, e-mail and the safety guards."""

from __future__ import annotations

import io
import json
import sys
import types
import zipfile

import pytest

from graphbuilder.pipeline import formats
from graphbuilder.pipeline.ingest import SUPPORTED_EXTENSIONS, Page, UnsupportedDocument, chunk_pages, parse_document

W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
A = ('xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
     'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
     'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"')
S = ('xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
     'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"')
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
ODF = ('xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
       'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
       'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
       'xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0" '
       'xmlns:presentation="urn:oasis:names:tc:opendocument:xmlns:presentation:1.0"')


def zipped(files: dict[str, str | bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, body in files.items():
            z.writestr(name, body)
    return buf.getvalue()


def rels(*items: tuple[str, str, str]) -> str:
    body = "".join(f'<Relationship Id="{i}" Type="{REL}/{t}" Target="{target}"/>' for i, t, target in items)
    return f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{body}</Relationships>'


def wp(text: str, style: str = "", num: tuple[int, int] | None = None, extra: str = "") -> str:
    ppr = (f'<w:pStyle w:val="{style}"/>' if style else "") + extra
    if num:
        ppr += f'<w:numPr><w:ilvl w:val="{num[1]}"/><w:numId w:val="{num[0]}"/></w:numPr>'
    return f"<w:p><w:pPr>{ppr}</w:pPr><w:r><w:t>{text}</w:t></w:r></w:p>"


def docx(body: str, **parts: str) -> bytes:
    files = {
        "_rels/.rels": rels(("rId1", "officeDocument", "word/document.xml")),
        "word/document.xml": f"<w:document {W}><w:body>{body}</w:body></w:document>",
        "word/styles.xml": f"""<w:styles {W}>
          <w:style w:styleId="Heading1"><w:name w:val="heading 1"/></w:style>
          <w:style w:styleId="berschrift2"><w:name w:val="heading 2"/></w:style>
          <w:style w:styleId="Deep"><w:name w:val="Deep"/><w:pPr><w:outlineLvl w:val="2"/></w:pPr></w:style>
          <w:style w:styleId="Bul"><w:name w:val="List Bullet"/></w:style>
          <w:style w:styleId="NumStyle"><w:name w:val="Steps"/><w:pPr><w:numPr><w:numId w:val="2"/></w:numPr></w:pPr></w:style>
          <w:style w:styleId="Title"><w:name w:val="Title"/></w:style></w:styles>""",
        "word/numbering.xml": f"""<w:numbering {W}>
          <w:abstractNum w:abstractNumId="0"><w:lvl w:ilvl="0"><w:numFmt w:val="bullet"/></w:lvl></w:abstractNum>
          <w:abstractNum w:abstractNumId="1"><w:lvl w:ilvl="0"><w:numFmt w:val="decimal"/></w:lvl>
            <w:lvl w:ilvl="1"><w:numFmt w:val="lowerLetter"/></w:lvl></w:abstractNum>
          <w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>
          <w:num w:numId="2"><w:abstractNumId w:val="1"/></w:num></w:numbering>""",
    }
    files.update({k.replace("__", "/"): v for k, v in parts.items()})
    return zipped(files)


# ── DOCX ────────────────────────────────────────────────────────────────────
def test_docx_headings_paragraphs_lists_tables_and_notes():
    body = (
        wp("Credit Policy", "Title") + wp("Scope", "Heading1") + wp("Applies to all cards.")
        + wp("Regional rules", "berschrift2") + wp("Details", "Deep") + wp("Outline", extra='<w:outlineLvl w:val="3"/>')
        + wp("Unstyled heading", "Heading3")
        + wp("first bullet", num=(1, 0)) + wp("second bullet", num=(1, 0)) + wp("styled bullet", "Bul")
        + wp("step one", num=(2, 0)) + wp("sub step", num=(2, 1)) + wp("step two", num=(2, 0)) + wp("step three", "NumStyle")
        + "<w:p><w:r><w:t>kept</w:t><w:tab/><w:t>tab</w:t><w:br/><w:t>line</w:t><w:noBreakHyphen/></w:r>"
          "<w:del><w:r><w:delText>DELETED</w:delText></w:r></w:del><w:ins><w:r><w:t> inserted</w:t></w:r></w:ins></w:p>"
        + "<w:p></w:p>"
        + "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>Fee</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>Amount</w:t></w:r></w:p></w:tc></w:tr>"
          "<w:tr><w:tc><w:p><w:r><w:t>Late | fee</w:t></w:r></w:p><w:p><w:r><w:t>(monthly)</w:t></w:r></w:p></w:tc>"
          "<w:sdt><w:sdtContent><w:tc><w:p><w:r><w:t>500</w:t></w:r></w:p></w:tc></w:sdtContent></w:sdt></w:tr>"
          "<w:tr><w:tc><w:p/></w:tc></w:tr></w:tbl>"
        + "<w:tbl><w:tr><w:tc><w:p/></w:tc></w:tr></w:tbl>"
        + "<w:sdt><w:sdtContent>" + wp("inside content control") + "</w:sdtContent></w:sdt>"
    )
    notes = (f'<w:footnotes {W}><w:footnote w:type="separator" w:id="0"><w:p><w:r><w:t>sep</w:t></w:r></w:p></w:footnote>'
             '<w:footnote w:id="1"><w:p><w:r><w:t>See RBI circular.</w:t></w:r></w:p></w:footnote></w:footnotes>')
    (page,) = parse_document("Policy.DOCX", docx(body, word__footnotes_xml="", **{"word/footnotes.xml": notes}))
    text = page.text
    assert page.number is None
    assert text.startswith("# Credit Policy\n\n# Scope\n\nApplies to all cards.\n\n## Regional rules\n\n### Details\n\n#### Outline")
    assert "### Unstyled heading" in text
    assert "- first bullet\n- second bullet\n- styled bullet\n1. step one\n  1. sub step\n2. step two\n3. step three" in text
    assert "kept\ttab\nline- inserted" in text and "DELETED" not in text
    assert "| Fee | Amount |\n| --- | --- |\n| Late \\| fee (monthly) | 500 |" in text
    assert "inside content control" in text
    assert text.endswith("## Footnotes\n\n1. See RBI circular.") and "sep" not in text
    assert chunk_pages([page])                                            # feeds the normal chunker


def test_docx_without_optional_parts_and_empty_document():
    bare = zipped({"word/document.xml": f"<w:document {W}><w:body>{wp('Only text', 'Heading2')}</w:body></w:document>"})
    assert parse_document("bare.docx", bare)[0].text == "## Only text"
    with pytest.raises(UnsupportedDocument, match="no text"):
        parse_document("empty.docx", docx("<w:p/>"))
    with pytest.raises(UnsupportedDocument, match="not a Word, PowerPoint, Excel"):
        parse_document("odd.docx", zipped({"other.xml": "<a/>"}))
    with pytest.raises(UnsupportedDocument, match="'xl/worksheets/sheet1.xml' is missing|no cell values"):
        parse_document("odd.xlsx", zipped({"xl/workbook.xml": f'<workbook {S}><sheets><sheet name="a" r:id="rId1"/></sheets></workbook>'}))


# ── PPTX ────────────────────────────────────────────────────────────────────
def sp(text_xml: str, ph: str = "") -> str:
    nv = "<p:nvSpPr><p:nvPr>" + (f'<p:ph type="{ph}"/>' if ph else "") + "</p:nvPr></p:nvSpPr>"
    return f"<p:sp>{nv}<p:txBody>{text_xml}</p:txBody></p:sp>"


def ap(text: str, lvl: int = 0) -> str:
    return f'<a:p><a:pPr lvl="{lvl}"/><a:r><a:t>{text}</a:t></a:r></a:p>'


def slide(shapes: str) -> str:
    return f"<p:sld {A}><p:cSld><p:spTree>{shapes}</p:spTree></p:cSld></p:sld>"


def pptx(slides: list[str], notes: dict[int, str] | None = None, broken_order: bool = False) -> bytes:
    ids = "".join(f'<p:sldId id="{255 + i}" r:id="rId{i}"/>' for i in range(len(slides), 0, -1))   # reversed on purpose
    files = {
        "_rels/.rels": rels(("rId1", "officeDocument", "ppt/presentation.xml")),
        "ppt/presentation.xml": f"<p:presentation {A}><p:sldIdLst>{'' if broken_order else ids}</p:sldIdLst></p:presentation>",
        "ppt/_rels/presentation.xml.rels": rels(*[(f"rId{i}", "slide", f"slides/slide{i}.xml") for i in range(1, len(slides) + 1)]),
    }
    for i, s in enumerate(slides, start=1):
        files[f"ppt/slides/slide{i}.xml"] = s
        if notes and i in notes:
            files[f"ppt/slides/_rels/slide{i}.xml.rels"] = rels(("rId9", "notesSlide", f"../notesSlides/notesSlide{i}.xml"))
            files[f"ppt/notesSlides/notesSlide{i}.xml"] = (
                f"<p:notes {A}><p:cSld><p:spTree>{sp(ap('7'), 'sldNum')}{sp(ap(notes[i]), 'body')}</p:spTree></p:cSld></p:notes>")
    return zipped(files)


def test_pptx_one_page_per_slide_in_presentation_order_with_notes_and_tables():
    table = ("<p:graphicFrame><a:graphic><a:graphicData><a:tbl>"
             "<a:tr><a:tc><a:txBody>" + ap("Tier") + "</a:txBody></a:tc><a:tc><a:txBody>" + ap("Limit") + "</a:txBody></a:tc></a:tr>"
             "<a:tr><a:tc><a:txBody>" + ap("Gold") + "</a:txBody></a:tc><a:tc><a:txBody>" + ap("5 lakh") + "</a:txBody></a:tc></a:tr>"
             "</a:tbl></a:graphicData></a:graphic></p:graphicFrame>")
    s1 = slide(sp(ap("Card tiers"), "title") + sp(ap("Overview") + ap("Gold tier", 1) + ap("Details", 2)
               + "<a:p><a:r><a:t>line</a:t></a:r><a:br/><a:fld><a:t>field</a:t></a:fld></a:p><a:p/>", "body")
               + "<p:grpSp>" + sp(ap("grouped box")) + "</p:grpSp>" + sp(ap("3"), "sldNum") + "<p:sp><p:nvSpPr/></p:sp>" + table)
    s2 = slide(sp(ap("Second slide"), "ctrTitle"))
    pages = parse_document("deck.pptx", pptx([s1, s2], notes={1: "Mention the RBI cap."}))
    assert [p.number for p in pages] == [1, 2]
    assert pages[0].text == "# Second slide"                              # sldIdLst order wins over file names
    text = pages[1].text
    assert text.startswith("# Card tiers\n\nOverview\n- Gold tier\n  - Details\nline\nfield\n\ngrouped box")
    assert "| Tier | Limit |\n| --- | --- |\n| Gold | 5 lakh |" in text
    assert text.endswith("Notes:\nMention the RBI cap.") and "\n3" not in text and "7" not in text


def test_pptx_falls_back_to_file_order_and_rejects_textless_decks():
    pages = parse_document("deck.pptx", pptx([slide(sp(ap("one"))), slide(sp(ap("two")))], notes={2: "n"}, broken_order=True))
    assert [p.text for p in pages] == ["one", "two\n\nNotes:\nn"]
    with pytest.raises(UnsupportedDocument, match="no text"):
        parse_document("deck.pptx", pptx([slide("")]))


# ── XLSX ────────────────────────────────────────────────────────────────────
def xlsx(sheets: dict[str, str], shared: list[str] | None = None, date1904: bool = False, dims: str = "") -> bytes:
    names = list(sheets)
    files = {
        "_rels/.rels": rels(("rId1", "officeDocument", "/xl/workbook.xml")),
        "xl/workbook.xml": f'<workbook {S}><workbookPr date1904="{int(date1904)}"/><sheets>'
        + "".join(f'<sheet name="{n}" sheetId="{i}" r:id="rId{i}"/>' for i, n in enumerate(names, start=1))
        + "</sheets></workbook>",
        "xl/_rels/workbook.xml.rels": rels(*[(f"rId{i}", "worksheet", f"worksheets/sheet{i}.xml") for i in range(1, len(names) + 1)],
                                           ("rId90", "styles", "styles.xml"), ("rId91", "sharedStrings", "sharedStrings.xml")),
        "xl/styles.xml": f'<styleSheet {S}><numFmts count="2"><numFmt numFmtId="164" formatCode="yyyy\\-mm\\-dd hh:mm"/>'
        '<numFmt numFmtId="165" formatCode="0.0%"/><numFmt numFmtId="166" formatCode="&quot;days&quot; 0"/></numFmts>'
        '<cellXfs count="6"><xf numFmtId="0"/><xf numFmtId="14"/><xf numFmtId="164"/><xf numFmtId="165"/><xf numFmtId="9"/>'
        '<xf numFmtId="166"/></cellXfs></styleSheet>',
    }
    if shared is not None:
        files["xl/sharedStrings.xml"] = f"<sst {S}>" + "".join(shared) + "</sst>"
    for i, n in enumerate(names, start=1):
        files[f"xl/worksheets/sheet{i}.xml"] = f"<worksheet {S}>{dims}<sheetData>{sheets[n]}</sheetData></worksheet>"
    return zipped(files)


def test_xlsx_shared_inline_numbers_dates_percent_and_booleans():
    shared = ["<si><t>Customer</t></si>", "<si><r><t>Open</t></r><r><t>ed</t></r><rPh><t>PHONETIC</t></rPh></si>", "<si><t>Asha</t></si>"]
    rows = (
        '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c><c r="C1" t="inlineStr"><is><t>Limit</t></is></c>'
        '<c r="D1" t="str"><v>Rate</v></c><c r="E1" t="str"><v>Active</v></c><c r="F1" t="str"><v>Seen</v></c>'
        '<c r="G1" t="str"><v>Share</v></c><c r="H1" t="str"><v>Days</v></c><c r="I1" t="str"><v>At</v></c></row>'
        '<row r="2"><c r="A2" t="s"><v>2</v></c><c r="B2" s="1"><v>45000</v></c><c r="C2"><v>250000</v></c>'
        '<c r="D2"><v>0.30000000000000004</v></c><c r="E2" t="b"><v>1</v></c><c r="F2" s="2"><v>45000.75</v></c>'
        '<c r="G2" s="3"><v>0.125</v></c><c r="H2" s="5"><v>12</v></c><c r="I2" s="1"><v>0.5</v></c></row>'
        '<row r="4"><c t="s"><v>99</v></c><c t="e"><v>#N/A</v></c><c r="C4" s="4"><v>0.5</v></c><c r="D4" t="n"><v>oops</v></c>'
        '<c r="E4" t="b"><v>0</v></c><c r="F4" s="1"><v>1e99</v></c><c r="G4" t="inlineStr"/></row>'
        '<row r="5"><c r="A5" s="1"/></row>'
    )
    pages = parse_document("book.xlsx", xlsx({"Accounts": rows, "Blank": "", "Notes": '<row><c t="inlineStr"><is><t>solo</t></is></c></row>'},
                                             shared))
    assert [p.number for p in pages] == [1, 3]                            # empty sheet dropped, numbering kept
    text = pages[0].text
    assert text.startswith("# Sheet: Accounts\n\n| Customer | Opened | Limit | Rate | Active | Seen | Share | Days | At |")
    assert "| Asha | 2023-03-15 | 250000 | 0.3 | TRUE | 2023-03-15 18:00:00 | 12.5% | 12 | 12:00:00 |" in text
    assert "|  | #N/A | 50% | oops | FALSE | 1e+99 |" in text and "PHONETIC" not in text
    assert pages[1].text == "# Sheet: Notes\n\n| solo |"
    assert "1904-01-02" in parse_document("mac.xlsx", xlsx({"S": '<row><c s="1"><v>1</v></c><c><v>2</v></c></row>'}, date1904=True))[0].text


def test_xlsx_large_sheet_is_truncated_with_note_and_rendered_as_records(monkeypatch):
    monkeypatch.setenv("GB_FORMATS_MAX_ROWS", "60")
    monkeypatch.setenv("GB_FORMATS_MAX_COLS", "3")
    head = '<row r="1"><c t="inlineStr"><is><t>Report for March</t></is></c></row>' \
           '<row r="2">' + "".join(f'<c t="inlineStr"><is><t>{h}</t></is></c>' for h in ("Id", "", "Remark", "Dropped")) + "</row>"
    body = "".join(f'<row r="{r}"><c><v>{r}</v></c><c><v>{r * 2}</v></c><c t="inlineStr"><is><t>long remark text number {r}'
                   f' about the account</t></is></c><c><v>9</v></c></row>' for r in range(3, 203))
    (page,) = parse_document("big.xlsx", xlsx({"Data": head + body}, dims='<dimension ref="A1:D202"/>'))
    assert page.text.startswith("# Sheet: Data\n\n[Truncated: only the first 61 of 202 rows of this sheet were ingested.")
    assert "GB_FORMATS_MAX_ROWS" in page.text and "columns beyond the first 3 were ignored" in page.text
    assert "\n\nReport for March\n\nRow 3\nId: 3\nColumn B: 6\nRemark: long remark text number 3 about the account\n\nRow 4\n" in page.text
    assert "Row 61\n" in page.text and "Row 62\n" not in page.text and "Dropped" not in page.text


def test_xlsx_without_values_and_binary_workbook():
    with pytest.raises(UnsupportedDocument, match="no cell values"):
        parse_document("empty.xlsx", xlsx({"S": ""}))
    with pytest.raises(UnsupportedDocument, match="xlsb"):
        parse_document("b.xlsb.xlsx", zipped({"xl/workbook.bin": b"\x00"}))
    with pytest.raises(UnsupportedDocument, match="not a Word, PowerPoint, Excel"):
        parse_document("z.xlsx", zipped({"readme.txt": "hi"}))


# ── OpenDocument ────────────────────────────────────────────────────────────
def odf(body: str, mimetype: str | None) -> bytes:
    files = {"content.xml": f"<office:document-content {ODF}><office:body>{body}</office:body></office:document-content>"}
    if mimetype:
        files["mimetype"] = f"application/vnd.oasis.opendocument.{mimetype}"
    return zipped(files)


def cell(text: str = "", **attrs: str) -> str:
    extra = " ".join(f'{"office" if "value" in k else "table"}:{k.replace("_", "-")}="{v}"' for k, v in attrs.items())
    return f"<table:table-cell {extra}>" + (f"<text:p>{text}</text:p>" if text else "") + "</table:table-cell>"


RICH = 'Card<text:s text:c="2"/>Gold<text:line-break/>x<text:tab/>y'


def test_ods_sheets_repeats_typed_values_and_caps(monkeypatch):
    sheet1 = ('<table:table table:name="Rates">'
              f'<table:table-row>{cell("Product")}{cell("Rate")}{cell("From")}{cell("", number_columns_repeated="1000")}</table:table-row>'
              f'<table:table-row table:number-rows-repeated="2">{cell(RICH)}'
              f'{cell("", value_type="float", value="3.5")}{cell("", date_value="2024-04-01")}</table:table-row>'
              '<table:table-row table:number-rows-repeated="100000"><table:table-cell table:number-columns-repeated="1024"/></table:table-row>'
              f'<table:table-row>{cell("Loan")}<table:covered-table-cell/>{cell("", time_value="PT1H")}</table:table-row>'
              "</table:table>")
    sheet2 = '<table:table table:name="Empty"><table:table-row><table:table-cell/></table:table-row></table:table>'
    data = odf(f"<office:spreadsheet>{sheet1}{sheet2}</office:spreadsheet>", "spreadsheet")
    (page,) = parse_document("rates.ods", data)
    assert page.number == 1 and page.text.startswith("# Sheet: Rates\n\n| Product | Rate | From |\n| --- | --- | --- |")
    assert page.text.count("| Card  Gold x\ty | 3.5 | 2024-04-01 |") == 2 and "| Loan |  | PT1H |" in page.text
    monkeypatch.setenv("GB_FORMATS_MAX_ROWS", "1")
    monkeypatch.setenv("GB_FORMATS_MAX_COLS", "2")
    capped = parse_document("rates.ods", data)[0].text
    assert "[Truncated: only the first 2" in capped and "columns beyond the first 2" in capped and "Loan" not in capped
    with pytest.raises(UnsupportedDocument, match="all sheets are empty"):
        parse_document("e.ods", odf(f"<office:spreadsheet>{sheet2}</office:spreadsheet>", None))


def test_odt_and_odp_text():
    body = ('<office:text><text:tracked-changes><text:p>old</text:p></text:tracked-changes>'
            '<text:h text:outline-level="2">Terms</text:h><text:h/><text:p>Para <text:span>one</text:span> tail</text:p><text:p/>'
            '<text:section><text:p>In section</text:p></text:section>'
            '<text:list><text:list-item><text:p>item a</text:p><text:list><text:list-item><text:p>nested</text:p></text:list-item>'
            '</text:list></text:list-item><text:list-item><text:p>item b</text:p></text:list-item></text:list><text:list/>'
            f'<table:table><table:table-row>{cell("K")}{cell("V")}</table:table-row><table:table-row>{cell("a")}{cell("1")}'
            '</table:table-row></table:table><table:table/></office:text>')
    (page,) = parse_document("terms.odt", odf(body, "text"))
    assert page.text == ("## Terms\n\nPara one tail\n\nIn section\n\n- item a\n  - nested\n- item b\n\n"
                         "| K | V |\n| --- | --- |\n| a | 1 |")
    slides = ('<office:presentation><draw:page><draw:frame><draw:text-box><text:p>Slide one</text:p></draw:text-box></draw:frame>'
              '<presentation:notes><draw:frame><draw:text-box><text:p>speak slowly</text:p></draw:text-box></draw:frame>'
              '</presentation:notes></draw:page><draw:page/></office:presentation>')
    pages = parse_document("deck.odp", odf(slides, "presentation"))
    assert [(p.number, p.text) for p in pages] == [(1, "Slide one\n\nNotes:\nspeak slowly"), (2, "")]
    assert parse_document("deck.odp", odf(slides, None))[0].text.startswith("Slide one")       # extension decides without mimetype
    with pytest.raises(UnsupportedDocument, match="no text"):
        parse_document("blank.odt", odf("<office:text/>", "text"))
    with pytest.raises(UnsupportedDocument, match="no body"):
        parse_document("blank.odt", odf("", "text"))


# ── sniffing, legacy formats ────────────────────────────────────────────────
def test_kind_is_taken_from_content_not_from_the_name():
    book = xlsx({"S": '<row><c t="inlineStr"><is><t>a</t></is></c><c><v>1</v></c></row>'})
    assert "| a | 1 |" in parse_document("upload", book)[0].text                # no extension
    assert "| a | 1 |" in parse_document("old-name.xls", book)[0].text          # xlsx saved as .xls
    assert "| a | 1 |" in parse_document("wrong.docx", book)[0].text


def test_legacy_binary_formats_give_conversion_advice(monkeypatch):
    ole = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64
    for name, hint in (("a.doc", "docx"), ("a.ppt", "pptx")):
        with pytest.raises(UnsupportedDocument, match=f"save it as {hint}"):
            parse_document(name, ole)
    monkeypatch.setitem(sys.modules, "xlrd", None)                               # import xlrd → ImportError
    with pytest.raises(UnsupportedDocument, match="xlrd.*save the file as xlsx"):
        parse_document("a.xls", ole)
    with pytest.raises(UnsupportedDocument, match="password-protected or in the legacy binary"):
        parse_document("locked.xlsx", ole)
    with pytest.raises(UnsupportedDocument, match="need an extension"):
        parse_document("mystery", ole)


def test_xls_through_optional_xlrd(monkeypatch):
    class Cell:
        def __init__(self, value, ctype=1):
            self.value, self.ctype = value, ctype

    class Sheet:
        name = "Legacy"

        def __init__(self, grid):
            self.grid, self.nrows, self.ncols = grid, len(grid), max((len(r) for r in grid), default=0)

        def cell(self, r, c):
            return self.grid[r][c]

    grid = [[Cell("Name"), Cell("Joined"), Cell("Score"), Cell("Ok")], [Cell(""), Cell(""), Cell(""), Cell("")],
            [Cell("Ravi"), Cell(45000.0, 3), Cell(7.0, 2), Cell(1, 4)], [Cell("Mina"), Cell(45001.0, 3), Cell(7.25, 2), Cell(0, 4)]]

    def open_workbook(file_contents):
        if file_contents == b"bad":
            raise ValueError("not an xls")
        return types.SimpleNamespace(datemode=0, sheets=lambda: [Sheet(grid), Sheet([])])

    monkeypatch.setitem(sys.modules, "xlrd", types.SimpleNamespace(open_workbook=open_workbook))
    (page,) = parse_document("old.xls", b"\xd0\xcf\x11\xe0 data")
    assert "| Ravi | 2023-03-15 | 7 | TRUE |" in page.text and "| Mina | 2023-03-16 | 7.25 | FALSE |" in page.text
    monkeypatch.setenv("GB_FORMATS_MAX_ROWS", "1")
    monkeypatch.setenv("GB_FORMATS_MAX_COLS", "2")
    capped = parse_document("old.xls", b"x")[0].text
    assert "only the first 2 of 4 rows" in capped and "Mina" not in capped and "columns beyond" in capped
    with pytest.raises(UnsupportedDocument, match="not an xls"):
        parse_document("old.xls", b"bad")


# ── CSV / TSV ───────────────────────────────────────────────────────────────
def test_csv_delimiters_encodings_and_rendering(monkeypatch):
    assert parse_document("a.csv", b"name,city\nAsha,Noida\n")[0].text == "| name | city |\n| --- | --- |\n| Asha | Noida |"
    semi = "nom;ville\nZoé;Orléans\n\"a;b\";\"multi\nline\"\n".encode("cp1252")
    assert parse_document("fr.csv", semi)[0].text.splitlines()[2:] == ["| Zoé | Orléans |", "| a;b | multi line |"]
    assert "| x | y |" in parse_document("t.tsv", b"x\ty\n1\t2\n")[0].text
    assert "| p | q |" in parse_document("pipe.csv", "﻿p|q\n1|2\n".encode())[0].text       # BOM stripped
    assert "| k | v |" in parse_document("u16.csv", "k,v\n1,2\n".encode("utf-16"))[0].text
    assert parse_document("one.csv", b"just a line\nand another\n")[0].text == "just a line\nand another\n"   # single column
    assert parse_document("empty.csv", b"")[0].text == "" and parse_document("blank.tsv", b"\n\n")[0].text == "\n\n"
    assert parse_document("odd.tsv", b"a b c\nd e f\n")[0].text.startswith("a b c")
    huge = b"a,b\n" + b"x" * 200_000 + b",1\n"                                # field larger than the csv module limit
    assert parse_document("huge.csv", huge)[0].text.startswith("a,b")
    monkeypatch.setenv("GB_FORMATS_MAX_ROWS", "2")
    monkeypatch.setenv("GB_FORMATS_MAX_COLS", "2")
    capped = parse_document("big.csv", b"a,b,c\n" + b"".join(b"%d,%d,z\n" % (i, i) for i in range(10)))[0].text
    assert capped.startswith("[Truncated: only the first 3 of 11 rows of this file were ingested.") and "| 1 | 1 |" in capped
    assert "| 2 | 2 |" not in capped and "columns beyond the first 2" in capped and "z" not in capped.split("]")[-1]


def test_wide_csv_becomes_records_that_survive_chunking():
    rows = "\n".join(f"{i},Customer {i},{'remark ' * 12}" for i in range(1, 80))
    (page,) = parse_document("customers.csv", ("id,name,remark\n" + rows).encode())
    assert page.text.startswith("Row 2\nid: 1\nname: Customer 1\nremark: remark")
    chunks = chunk_pages([page])
    assert len(chunks) > 1 and all(c.text.lstrip().startswith("Row ") or "name: " in c.text for c in chunks)


def test_render_table_edge_cases():
    assert formats.render_table(formats.Table(rows=[(1, ["", " "])])) == ""
    long = formats.render_table(formats.Table(rows=[(1, ["h"]), (2, ["x" * 5000])]))
    assert long.endswith("…") and formats._col_name(27) == "AB" and formats._col_index("AB12") == 27
    assert formats._env_int("GB_NOPE", 7) == 7


# ── text, markdown, HTML, JSON, e-mail ──────────────────────────────────────
def test_text_decoding_never_crashes(monkeypatch):
    assert formats.decode_text(b"") == ""
    assert parse_document("a.txt", "naïve".encode("utf-8-sig"))[0].text == "naïve"
    assert parse_document("a.txt", "héllo wörld".encode("utf-16"))[0].text.lstrip("﻿") == "héllo wörld"
    assert formats.decode_text("﻿abc".encode("utf-32")).lstrip("﻿") == "abc"
    assert formats.decode_text("plain ascii text here".encode("utf-16-le")) == "plain ascii text here"      # no BOM
    assert formats.decode_text("plain ascii text here".encode("utf-16-be")) == "plain ascii text here"
    assert formats.decode_text(b"caf\xc3\xa9 \xff").startswith("café")                # damaged UTF-8 stays UTF-8
    legacy = "Prix: 45 € – délai «court», façon naïve".encode("cp1252")
    assert parse_document("legacy.txt", legacy)[0].text == "Prix: 45 € – délai «court», façon naïve"
    assert isinstance(parse_document("junk.log", bytes(range(256)) * 3)[0].text, str)
    monkeypatch.setitem(sys.modules, "charset_normalizer", None)                     # detector not installed
    assert formats.decode_text(legacy) == "Prix: 45 € – délai «court», façon naïve"
    assert formats.decode_text(b"\x81\x8d caf\xe9") == "\x81\x8d café"               # not valid cp1252 → latin-1
    md = b"# Title\n\n* item\n\n| a | b |\n"
    assert parse_document("README.md", md)[0].text == md.decode() and parse_document("n.yaml", b"a: 1")[0].text == "a: 1"


def test_html_json_jsonl_and_eml():
    page = parse_document("p.html", "<table><tr><td>Zoé</td></tr><tr><td>B</td></tr></table>".encode("cp1252"))[0]
    assert "Zoé" in page.text and "\n" in page.text.strip()
    assert parse_document("a.json", b'{"name":"Asha","tags":["x","y"],"city":"\xe0\xa4\xa8"}')[0].text == json.dumps(
        {"name": "Asha", "tags": ["x", "y"], "city": "न"}, indent=2, ensure_ascii=False)
    assert parse_document("bad.json", b"{not json")[0].text == "{not json"
    lines = b'{"id":1}\n\nnot json\n{"id":2,"n":{"a":1}}\n'
    expected = '{\n  "id": 1\n}\n\nnot json\n\n{\n  "id": 2,\n  "n": {\n    "a": 1\n  }\n}'
    assert parse_document("events.jsonl", lines)[0].text == expected
    assert parse_document("events.json", lines)[0].text == expected                  # JSON Lines saved as .json
    assert parse_document("x.ndjson", b"plain\ntext")[0].text == "plain\ntext"
    eml = (b"From: Asha <asha@example.com>\r\nTo: ops@example.com\r\nSubject: Fee waiver\r\nDate: Mon, 02 Nov 2026 10:00:00 +0530\r\n"
           b"MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=B\r\n\r\n--B\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
           b"<p>Please waive the <b>late fee</b>.</p>\r\n--B\r\nContent-Type: application/pdf\r\n"
           b"Content-Disposition: attachment; filename=statement.pdf\r\n\r\nJVBERi0=\r\n--B--\r\n")
    text = parse_document("mail.eml", eml)[0].text
    assert text.startswith("From: Asha <asha@example.com>\nTo: ops@example.com\nDate: Mon, 02 Nov 2026 10:00:00 +0530\nSubject: Fee waiver")
    assert "Attachments: statement.pdf" in text and "Please waive the  late fee ." in text and "<p>" not in text
    weird = b"Subject: hi\r\nContent-Type: text/plain; charset=x-nope\r\n\r\ncaf\xe9 body\r\n"
    assert "body" in parse_document("w.eml", weird)[0].text
    assert parse_document("headers-only.eml", b"Subject: s\r\nContent-Type: image/png\r\n\r\n")[0].text.strip() == "Subject: s"


# ── safety ──────────────────────────────────────────────────────────────────
def test_zip_bomb_entry_count_and_encryption_guards(monkeypatch):
    with pytest.raises(UnsupportedDocument, match="'.docx' file: not a valid Office"):
        parse_document("a.docx", b"PK")
    monkeypatch.setenv("GB_FORMATS_MAX_UNZIPPED_MB", "1")
    bomb = docx(wp("x"), **{"word/media/pad.bin": b"\x00" * (2 * 2**20)})          # ~2 KB on disk, 2 MB unpacked
    assert len(bomb) < 20_000
    with pytest.raises(UnsupportedDocument, match="expands to 2 MB.*zip bomb"):
        parse_document("bomb.docx", bomb)
    monkeypatch.setenv("GB_FORMATS_MAX_ZIP_ENTRIES", "3")
    with pytest.raises(UnsupportedDocument, match="internal entries"):
        parse_document("many.docx", docx(wp("x")))
    monkeypatch.delenv("GB_FORMATS_MAX_ZIP_ENTRIES")
    monkeypatch.delenv("GB_FORMATS_MAX_UNZIPPED_MB")
    locked = bytearray(docx(wp("x")))
    for sig, off in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):                       # set the "encrypted" flag bit
        i = locked.find(sig)
        while i >= 0:
            locked[i + off] |= 1
            i = locked.find(sig, i + 4)
    with pytest.raises(UnsupportedDocument, match="password-protected"):
        parse_document("locked.docx", bytes(locked))
    monkeypatch.setenv("GB_FORMATS_MAX_PART_MB", "1")
    with pytest.raises(UnsupportedDocument, match="larger than 1 MB"):
        parse_document("fat.docx", docx(wp("y" * (2 * 2**20))))
    monkeypatch.setenv("GB_FORMATS_MAX_PART_MB", "not-a-number")
    assert formats.limits()["max_part_mb"] == 50


@pytest.mark.parametrize("defused", [True, False])
def test_xml_entities_and_doctypes_are_rejected(monkeypatch, defused):
    if not defused:
        monkeypatch.setattr(formats, "_DefusedET", None)                            # plain ElementTree path
    assert parse_document("ok.docx", docx(wp("fine")))[0].text == "fine"
    lol = ('<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;">]>'
           f"<w:document {W}><w:body><w:p><w:r><w:t>&lol2;</w:t></w:r></w:p></w:body></w:document>")
    xxe = ('<?xml version="1.0"?><!DOCTYPE d [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
           f"<w:document {W}><w:body><w:p><w:r><w:t>&x;</w:t></w:r></w:p></w:body></w:document>")
    for evil in (lol, xxe, xxe.encode("utf-16")):
        with pytest.raises(UnsupportedDocument, match="DOCTYPE/ENTITY"):
            parse_document("evil.docx", zipped({"word/document.xml": evil}))
    with pytest.raises(UnsupportedDocument, match="DOCTYPE/ENTITY"):
        parse_document("evil.xlsx", xlsx({"S": '<row><c t="s"><v>0</v></c></row>'},
                                         shared=['<!DOCTYPE a [<!ENTITY e "boom">]><si><t>&e;</t></si>']))
    with pytest.raises(UnsupportedDocument, match="could not read 'word/document.xml'"):
        parse_document("broken.docx", zipped({"word/document.xml": "<w:document><unclosed>"}))


def test_supported_lists_and_unsupported_message():
    for ext in (".docx", ".pptx", ".xlsx", ".xls", ".ods", ".csv", ".tsv", ".md", ".html", ".jsonl", ".eml", ".png", ".mp3", ".pdf"):
        assert ext in SUPPORTED_EXTENSIONS
    with pytest.raises(UnsupportedDocument, match=r"unsupported file type '\.exe' \(supported: pdf, docx, pptx, xlsx.*GB_OCR_URL"):
        parse_document("setup.exe", b"MZ")
    assert parse_document("noext", b"hello") == [Page(None, "hello")]
