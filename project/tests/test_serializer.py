from lxml import etree
from layout.model import DocIR, PageIR, Block, Span, Cell
from xml_engine.serializer import to_xml


def _xml(blocks, settings, lang="en"):
    return etree.fromstring(to_xml(DocIR("d", "d.pdf", lang, [PageIR(1, 595, 842, blocks)]), settings))


def test_inline_formatting(settings):
    spans = [Span("H"), Span("2", sub=True), Span("O is "), Span("vital", bold=True), Span(" and "), Span("old", strike=True), Span(" x"), Span("2", sup=True)]
    b = Block(tag="p", text="H2O is vital and old x2", spans=spans, kind="body")
    p = _xml([b], settings).find(".//p")
    assert p.find("sub").text == "2" and p.find("strong").text == "vital" and p.find("del").text == "old" and p.find("sup").text == "2"
    assert "".join(p.itertext()) == "H2O is vital and old x2"


def test_uniformly_bold_and_italic_runs_keep_inline_markup(settings):
    text = "This entire source paragraph is bold."
    block = Block("p", text, kind="body", spans=[Span(text, bold=True, italic=True)])
    paragraph = _xml([block], settings).find(".//p")
    assert paragraph.findtext("strong/em") == text
    assert " ".join("".join(paragraph.itertext()).split()) == text


def test_table_structure_spans_and_header(settings):
    cells = [Cell("Group", 0, 0, colspan=2, header=True), Cell("C", 0, 2, header=True),
             Cell("a", 1, 0), Cell("b", 1, 1), Cell("tall", 1, 2, rowspan=2), Cell("c", 2, 0), Cell("d", 2, 1)]
    t = _xml([Block(tag="table", cells=cells, caption="Table 1. Demo")], settings).find(".//table")
    assert t.find("caption").text == "Table 1. Demo"
    assert t.find("thead/tr/th").get("colspan") == "2"
    assert t.xpath(".//td[@rowspan='2']")[0].text == "tall"
    assert len(t.findall("tbody/tr")) == 2


def test_struck_table_cell_uses_deletion_markup(settings):
    table = _xml([Block("table", cells=[Cell("Old value", 0, 0, strike=True),
                                         Cell("Current value", 0, 1)])], settings).find(".//table")
    assert table.find(".//td/del").text == "Old value"
    assert table.findall(".//td")[1].text == "Current value"


def test_figure_alt_and_caption_and_lang(settings):
    fig = Block(tag="figure", alt="Diagram of a pipeline", caption="Figure 1. Pipeline")
    ar = Block(tag="p", text="نص عربي", lang="ar", kind="body")
    r = _xml([fig, ar], settings)
    assert r.find(".//figure/img").get("alt") == "Diagram of a pipeline" and r.find(".//figcaption").text == "Figure 1. Pipeline"
    assert r.find(".//p").get("lang") == "ar"


def test_profile_and_lang_format(settings):
    settings.schema_profile = "example"; settings.lang_format = "name"
    r = _xml([Block(tag="p", text="x")], settings)
    assert r.get("lang") == "english" and r.find("page").get("num") == "1" and r.find("page").get("width")
def test_sample_profile_preserves_mixed_case_markup_and_line_boxes(settings):
    from xml_engine.validate import validate_xml

    settings.schema_profile = "sample"
    block = Block("p", "ALEX PATEL¹ and Ada Lee", bbox=(50, 80, 160, 105), kind="byline",
                  size=9, line_boxes=[(50, 80, 160, 89), (60, 95, 90, 105)],
                  spans=[Span("ALEX PATEL"), Span("¹"), Span(" and "), Span("Ada Lee", small_caps=True)])
    doc = DocIR("paper", "paper.pdf", "en", [PageIR(1, 500, 700, [block])])
    data = to_xml(doc, settings)
    node = etree.fromstring(data).find("header/p")
    assert node.get("sub_bboxes") == "50.00,80.00,160.00,89.00|60.00,95.00,90.00,105.00"
    assert [child.tag for child in node] == ["all-caps", "sup", "small-caps"]
    assert node.findtext("sup") == "1"
    assert "".join(node.itertext()) == block.text.replace("¹", "1")
    assert not validate_xml(data, 1, settings)["issues"]


def test_sample_profile_uses_reference_inline_names_and_unicode_capital_runs(settings):
    from xml_engine.validate import validate_xml

    settings.schema_profile = "sample"
    text = "URBANISTICKÝ OBVOD ČÍSLO 01 and note"
    block = Block("p", text, bbox=(50, 80, 400, 95), kind="body", size=10,
                  spans=[Span("URBANISTICKÝ OBVOD ", bold=True), Span("ČÍSLO", underline=True),
                         Span(" 01 and "), Span("note", italic=True)])
    data = to_xml(DocIR("plan", "plan.pdf", "sk", [PageIR(1, 500, 700, [Block("h2", "Úvod", kind="section_heading",
                                                                             bbox=(50, 40, 120, 55)), block])]),
                  settings)
    node = etree.fromstring(data).find(".//p")

    assert [child.tag for child in node] == ["bold", "underline", "italic"]
    assert node.findtext("bold/all-caps") == "URBANISTICKÝ OBVOD"
    assert node.findtext("underline/all-caps") == "ČÍSLO"
    assert node.findtext("italic") == "note"
    assert "".join(node.itertext()) == text
    assert not node.xpath(".//strong|.//em|.//u")
    assert not validate_xml(data, 1, settings)["issues"]


def test_sample_profile_treats_whole_block_emphasis_as_block_typography(settings):
    settings.schema_profile = "sample"
    block = Block("p", "International Journal, A. B. Smith", bbox=(50, 80, 400, 95), kind="body",
                  spans=[Span("International Journal, A. B. Smith", bold=True)])
    node = etree.fromstring(to_xml(DocIR("d", "d.pdf", "en", [PageIR(1, 500, 700, [
        Block("h2", "Intro", kind="section_heading", bbox=(50, 40, 120, 55)), block])]), settings)).find(".//p")

    assert node.find("bold") is None
    assert [child.text for child in node.findall("all-caps")] == ["A. B."]


def test_brief_profile_keeps_html_inline_names(settings):
    settings.schema_profile = "brief"
    block = Block("p", "plain strong", kind="body", spans=[Span("plain "), Span("strong", bold=True)])
    assert _xml([block], settings).findtext(".//p/strong") == "strong"
