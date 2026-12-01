from lxml import etree
import pymupdf

from diagnostics.profile import EQUATION_WITHOUT_GEOMETRY, EQUATION_WITHOUT_TRANSCRIPTION
from layout.equations import position_numbered_equations, recognise_formulas, reconcile_displays
from layout.model import Block, DocIR, Line, PageIR
from ocr import glm
from ocr.recognition import Recognition
from xml_engine.serializer import to_xml
from xml_engine.validate import validate_xml


def test_numbered_displays_anchor_unnumbered_ocr_formulas_between_text_blocks():
    first, second = Block("p", r"\vec D=4", kind="equation"), Block("p", r"\vec X=5", kind="equation")
    page = PageIR(1, 500, 700, [
        Block("p", "Earlier text", bbox=(50, 70, 250, 95)), first, second,
        Block("p", "Following text", bbox=(50, 190, 250, 220)),
    ], source="ocr")
    lines = [Line("B=4 (2.1)", (150, 110, 435, 130), conf=35), Line("K=5 (2.2)", (150, 140, 435, 160))]
    assert position_numbered_equations(page, lines, ["geometry"]) == 2
    assert (first.marker, second.marker) == ("2.1", "2.2")
    assert first.bbox == lines[0].bbox and second.bbox == lines[1].bbox


def test_xml_keeps_formula_crops_and_only_marks_agreed_transcriptions(monkeypatch, settings):
    agree = r"\vec{D}=|\vec{C}\cdot\vec{X}^{*}(t)-\vec{X}(t)|"
    responses = iter([agree, agree.replace("=", " = "), r"\vec{X}(t+1)=D", r"\vec{X}(t+1)=B"])
    monkeypatch.setattr(glm, "model_info", lambda _settings: {"ready": True})
    monkeypatch.setattr(glm, "recognise_image", lambda image, page, *_args, **_kwargs: Recognition(
        page, "glm-ocr", blocks=[Block("p", next(responses), kind="equation")]))
    settings.schema_profile = "sample"
    settings.ocr_backend = "glm-ocr"
    page = PageIR(1, 500, 700, [
        Block("p", "B=4 (2.1)", bbox=(120, 90, 430, 105), source="ocr", kind="equation"),
        Block("p", "K=5 (2.2)", bbox=(120, 120, 430, 135), source="ocr", kind="equation"),
    ], source="ocr")
    with pymupdf.open() as document:
        source = document.new_page(width=500, height=700)
        recognise_formulas(source, page, settings)
    assets = {}
    xml = to_xml(DocIR("paper", "paper.pdf", "en", [page]), settings, assets=assets)
    one, two = etree.fromstring(xml).xpath("//img[@type='formula']")
    assert one.get("formula_encoding") == "latex" and one.get("alt") == agree
    assert two.get("formula_status") == "review_required" and two.get("alt") == "Equation from source PDF"
    assert one.get("equation_number") == "2.1" and len(assets) == 2
    validation = validate_xml(xml, 1, settings)
    assert validation["formulas"] == 2 and validation["formula_transcriptions"] == 1
    assert validation["formulas_for_review"] == 1 and not validation["issues"]


def test_page_ocr_and_first_formula_crop_agreement_skips_second_raster(monkeypatch, settings):
    latex = r"\vec{X}(t+1)=\vec{X}(t)-\vec{A}\cdot\vec{D}"
    calls = []
    monkeypatch.setattr(glm, "model_info", lambda _settings: {"ready": True})

    def recognise(image, page, *_args, **_kwargs):
        calls.append(page)
        return Recognition(page, "glm-ocr", blocks=[Block("p", latex, kind="equation")],
                           execution_ids=["formula-crop-exec"])

    monkeypatch.setattr(glm, "recognise_image", recognise)
    settings.ocr_enabled = True
    settings.ocr_backend = "glm-ocr"
    page = PageIR(1, 500, 700, [Block("p", latex, bbox=(80, 120, 400, 160),
                                      source="ocr", kind="equation")], source="ocr",
                  diag={"ocr": {"status": "accepted", "requires_review": False,
                                 "selected_execution_ids": ["page-ocr-exec"]}})
    with pymupdf.open() as document:
        source = document.new_page(width=500, height=700)
        source.insert_text((80, 145), "X(t+1) = X(t) - A . D")
        recognise_formulas(source, page, settings)
    formula = page.blocks[0].source_reference["formula"]
    assert calls == [1]
    assert formula["status"] == "page_crop_agreement"
    assert formula["verification"] == "full_page_ocr_and_region_crop"
    assert formula["corroborating_page_execution_ids"] == ["page-ocr-exec"]
    settings.schema_profile = "sample"
    xml = to_xml(DocIR("page-crop-agreement", "source.pdf", "en", [page]), settings, assets={})
    assert etree.fromstring(xml).find(".//img").get("formula_status") == "two_pass_agreement"
    assert not validate_xml(xml, 1, settings)["issues"]


def test_reconcile_saved_duplicate_refreshes_only_equation_review():
    before = Block("p", "The formula follows.", bbox=(10, 90, 170, 110))
    alternate = Block("p", r"q=\vec{p}+4", source="ocr", kind="equation")
    positioned = Block("figure", r"q=\overrightarrow{p}+4", source="ocr", kind="equation",
                       marker="2", bbox=(90, 140, 270, 160),
                       source_reference={"formula": {"status": "two_pass_agreement", "number": "2", "reason": ""}})
    after = Block("p", "The next paragraph begins.", bbox=(10, 180, 190, 200))
    for extra in ([], ["Layout geometry requires independent review."]):
        diag = {"layout": {"status": "completed"}, "ocr": {"status": "accepted"},
                "review_reasons": [EQUATION_WITHOUT_GEOMETRY, EQUATION_WITHOUT_TRANSCRIPTION, *extra]}
        page = PageIR(1, 595, 842, [before, alternate, positioned, after], source="ocr", requires_review=True, diag=diag)
        reconcile_displays(page)
        assert page.blocks == [before, positioned, after]
        assert alternate.text in positioned.source_reference["alternate_transcriptions"]
        assert page.diag["review_reasons"] == extra and page.requires_review == bool(extra)
