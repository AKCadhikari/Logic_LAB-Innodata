import pymupdf
from lxml import etree

from config.settings import Settings
from layout.model import DocIR, Line, PageIR, Span
from layout import native
from layout.native import _fully_struck_cell
from xml_engine.serializer import to_xml


def test_table_cell_strike_requires_exact_full_cell_evidence():
    box = (10, 10, 110, 40)
    struck = Line("Obsolete value", box, spans=[Span("Obsolete value", strike=True)])
    partial = Line("Obsolete value", box, spans=[Span("Obsolete", strike=True), Span(" value")])
    unrelated = Line("Other value", box, spans=[Span("Other value", strike=True)])

    assert _fully_struck_cell(box, "Obsolete value", [struck])
    assert not _fully_struck_cell(box, "Obsolete value", [partial])
    assert not _fully_struck_cell(box, "Obsolete value", [struck, struck])
    assert not _fully_struck_cell(box, "Obsolete value", [unrelated])


def test_synthetic_bold_flag_is_retained_without_a_bold_font_name():
    assert native._is_bold("Embedded-Regular", 0, 8)


def test_vector_underline_matches_text_span_and_ignores_page_rule():
    with pymupdf.open() as source:
        page = source.new_page()
        text = "Underlined span"
        size = 12
        width = pymupdf.get_text_length(text, fontsize=size)
        page.insert_text((50, 75), text, fontsize=size)
        page.draw_line((50, 76.5), (50 + width, 76.5), width=.6)
        page.insert_text((50, 110), "Text above a page rule", fontsize=size)
        page.draw_line((40, 111.5), (550, 111.5), width=.6)
        first, second = native.extract_lines(page)
        assert first.spans[0].underline
        assert not second.spans[0].underline


def test_figure_extraction_reports_raster_and_vector_failures(tmp_path, monkeypatch):
    with pymupdf.open() as pdf:
        page = pdf.new_page()

        def fail(*_args, **_kwargs):
            raise RuntimeError("source image map unavailable")

        monkeypatch.setattr(pymupdf.Page, "get_image_info", fail)
        monkeypatch.setattr(pymupdf.Page, "cluster_drawings", fail)
        issues = []
        assert native.extract_figures(page, Settings(), [], issues=issues) == []

    assert {issue["stage"] for issue in issues} == {"raster_images", "vector_drawings"}
    assert all(issue["message"] == "source image map unavailable" for issue in issues)


def test_pdf_table_strike_is_retained_in_xml(tmp_path):
    with pymupdf.open() as source:
        page = source.new_page()
        for y in (50, 90, 130):
            page.draw_line((50, y), (350, y), width=1)
        for x in (50, 200, 350):
            page.draw_line((x, 50), (x, 130), width=1)
        page.insert_text((60, 78), "Old value", fontsize=12)
        page.draw_line((58, 73), (113, 73), color=(1, 0, 0), width=1)
        page.insert_text((210, 78), "Keep value", fontsize=12)
        page.insert_text((60, 118), "New row", fontsize=12)
        page.insert_text((210, 118), "Other data", fontsize=12)
        lines = native.extract_lines(page)
        tables = native.extract_tables(page, Settings(), lines=lines)
        struck = [cell for table in tables for cell in table.cells if cell.text == "Old value"]
        assert len(struck) == 1 and struck[0].strike
        document = DocIR("strike", "strike.pdf", "en", [PageIR(1, page.rect.width, page.rect.height, tables)])
        xml = to_xml(document, Settings())

    root = etree.fromstring(xml)
    assert root.findtext(".//del") == "Old value"
    assert "Keep value" in "".join(root.itertext()) and "Old value" in "".join(root.itertext())
