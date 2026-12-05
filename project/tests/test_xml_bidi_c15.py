from lxml import etree

from config.settings import Settings
from diagnostics.profile import decorate_document
from layout.model import Block, Cell, DocIR, PageIR, Span
from utils.textutil import table_base_direction
from xml_engine.serializer import to_xml
from xml_engine.validate import validate_xml, verify_unicode


def _doc(blocks, *, profile="brief", width=600):
    settings = Settings(schema_profile=profile)
    document = DocIR("c15-fixture", "fixture.pdf", "mul", [PageIR(1, width, 800, blocks)])
    decorate_document(document)
    return document, settings


def test_utf8_unicode_and_mixed_direction_xml_round_trip():
    paragraph = "هذا تقرير API 42 (القيمة ١٢٣) / $50 — 2026-12-05 https://example.test، Δx² ≤ ½"
    cjk = "中文内容、日本語、한국어"
    blocks = [Block("p", paragraph, kind="body"),
              Block("p", "مهم bold ²", kind="body", spans=[
                  Span("مهم "), Span("bold", bold=True), Span(" "), Span("²", sup=True)]),
              Block("p", cjk, kind="body")]
    document, settings = _doc(blocks)
    locations = {}
    data = to_xml(document, settings, locations=locations)

    assert data.startswith(b"<?xml") and b"encoding='UTF-8'" in data.splitlines()[0]
    root = etree.fromstring(data)
    assert ["".join(node.itertext()) for node in root.findall(".//p")] == [paragraph, "مهم bold ²", cjk]
    assert root.find(".//p").get("dir") == "rtl"
    assert not root.xpath(".//span[@dir] | .//strong[@dir] | .//em[@dir]")
    assert root.find(".//strong").text == "bold"
    assert root.find(".//sup").text == "²"
    assert validate_xml(data, 1, settings)["issues"] == []
    assert verify_unicode(data, document, locations)["status"] == "text_preserved"


def test_arabic_native_table_direction_uses_whole_grid_not_first_cell():
    cells = [
        Cell("API 42", 0, 0, header=True, bbox=(10, 20, 80, 40)), Cell("الرمز", 0, 1, header=True),
        Cell("12.5", 1, 0), Cell("القيمة ١٢٣", 1, 1),
        Cell("", 2, 0), Cell("الملاحظة", 2, 1),
    ]
    table = Block("table", cells=cells, kind="table", source="native")
    document, settings = _doc([Block("p", "English heading for this page."), table])
    data = to_xml(document, settings)
    node = etree.fromstring(data).find(".//table")
    rows = node.findall(".//tr")

    assert document.pages[0].language["base_direction"] == "ltr"
    assert node.get("dir") == "rtl"
    assert [["".join(cell.itertext()) for cell in row] for row in rows] == [
        ["الرمز", "API 42"], ["القيمة ١٢٣", "12.5"], ["الملاحظة", ""]]
    assert rows[0].find("th").get("dir") == "rtl"
    assert rows[0].find("th[@x0='10.0']") is not None
    assert validate_xml(data, 1, settings)["issues"] == []


def test_numeric_first_and_merged_cells_keep_rtl_relationships():
    cells = [Cell("245", 0, 0, header=True), Cell("الرصيد", 0, 1, header=True),
             Cell("محفظة", 1, 0, colspan=2, header=True), Cell("English API", 1, 2),
             Cell("١٢", 2, 0), Cell("الإجمالي", 2, 1), Cell("", 2, 2)]
    document, settings = _doc([Block("table", cells=cells, source="native")])
    data = to_xml(document, settings)
    table = etree.fromstring(data).find(".//table")
    rows = table.findall(".//tr")

    assert table.get("dir") == "rtl"
    assert [["".join(cell.itertext()) for cell in row] for row in rows] == [
        ["الرصيد", "245"], ["English API", "محفظة"], ["", "الإجمالي", "١٢"]]
    assert rows[1].find("th").get("colspan") == "2"
    assert validate_xml(data, 1, settings)["issues"] == []


def test_ltr_grid_keeps_local_arabic_cell_direction_and_ocr_order():
    ltr_cells = [Cell("Name", 0, 0, header=True), Cell("Label", 0, 1, header=True),
                 Cell("Ada", 1, 0), Cell("القيمة", 1, 1)]
    ltr, settings = _doc([Block("table", cells=ltr_cells, source="native")])
    ltr_xml = to_xml(ltr, settings)
    ltr_table = etree.fromstring(ltr_xml).find(".//table")
    assert ltr_table.get("dir") == "ltr"
    assert ["".join(cell.itertext()) for cell in ltr_table.findall(".//th")] == ["Name", "Label"]
    assert ltr_table.findall(".//td")[1].get("dir") == "rtl"

    ocr_cells = [Cell("API", 0, 0, header=True), Cell("الرمز", 0, 1, header=True)]
    ocr, settings = _doc([Block("table", cells=ocr_cells, source="ocr")])
    ocr_table = etree.fromstring(to_xml(ocr, settings)).find(".//table")
    assert ocr_table.get("dir") == "rtl"
    assert ["".join(cell.itertext()) for cell in ocr_table.findall(".//th")] == ["API", "الرمز"]


def test_table_direction_is_not_first_cell_dependent():
    from types import SimpleNamespace

    grids = [
        [SimpleNamespace(row=0, col=0, text=""), SimpleNamespace(row=0, col=1, text="الوصف")],
        [SimpleNamespace(row=0, col=0, text="42"), SimpleNamespace(row=0, col=1, text="القيمة")],
        [SimpleNamespace(row=0, col=0, text="English"), SimpleNamespace(row=0, col=1, text="Arabic العربية")],
    ]
    assert [table_base_direction(grid, "ltr") for grid in grids] == ["rtl", "rtl", "rtl"]


def test_sample_profile_uses_utf8_and_preserves_bidi_markup():
    document, sample_settings = _doc([Block("p", "عربي English ١٢٣", kind="body")], profile="sample")
    data = to_xml(document, sample_settings)
    assert data.startswith(b"<?xml") and b"encoding='UTF-8'" in data.splitlines()[0]
    assert "عربي English ١٢٣" in etree.fromstring(data).xpath("string(.)")
    assert validate_xml(data, 1, sample_settings)["issues"] == []


def test_native_cell_style_runs_are_retained_when_source_text_aligns():
    from layout.native import _cell_spans

    class SourcePage:
        @staticmethod
        def get_text(mode, clip=None):
            assert mode == "dict"
            return {"blocks": [{"type": 0, "lines": [{"spans": [
                {"text": "Bold", "font": "Arial-BoldMT", "flags": 16, "size": 11},
                {"text": " Plain", "font": "Arial", "flags": 0, "size": 11},
            ]}]}]}

    spans = _cell_spans(SourcePage(), (0, 0, 100, 20), "Bold Plain")
    assert "".join(span.text for span in spans) == "Bold Plain"
    assert spans[0].bold and not spans[-1].bold
    table = Block("table", cells=[Cell("Bold Plain", 0, 0, spans=spans)])
    document, settings = _doc([table])
    data = to_xml(document, settings)
    assert etree.fromstring(data).findtext(".//td/strong") == "Bold "
    assert "".join(etree.fromstring(data).find(".//td").itertext()) == "Bold Plain"
    assert validate_xml(data, 1, settings)["issues"] == []


def test_source_backed_pptx_text_edit_keeps_logical_arabic_and_marks_rtl(tmp_path):
    from collections import defaultdict
    from pptx import Presentation
    from pptx.util import Inches
    from powerpoint.amend import record_text_edit
    from powerpoint.package import open_deck, qn, write_deck

    source = tmp_path / "source.pptx"
    target = tmp_path / "corrected.pptx"
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    paragraph = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(1)).text_frame.paragraphs[0]
    paragraph.text = "Old reading 42"
    deck.save(source)

    reopened = open_deck(source)
    slide = reopened.slides[0]
    paragraph = slide.shapes[0].text_frame.paragraphs[0]
    expected = "القيمة API 42: ١٢٣ USD"
    edits = defaultdict(list)
    record_text_edit(slide, paragraph, expected, edits)
    write_deck(source, target, edits, len(reopened.slides))

    corrected = Presentation(target)
    output_paragraph = corrected.slides[0].shapes[0].text_frame.paragraphs[0]
    assert output_paragraph.text == expected
    properties = output_paragraph._p.find(qn("a:pPr"))
    assert properties is not None and properties.get("rtl") == "1" and properties.get("algn") == "r"
