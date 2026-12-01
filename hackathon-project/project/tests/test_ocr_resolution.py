import pymupdf

from config.settings import Settings
from ocr import glm
from ocr.recognition import Recognition
from ocr.resolution import plan_resolution
from ocr.router import OCRRouter


def _plain_page(size=10):
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    lines = ["A representative single-column paragraph contains a complete source sentence.",
             "Additional ordinary text gives the layout planner enough genuine line evidence.",
             "Readable Latin prose continues without formulas, tables, or a second column.",
             "The final line makes this synthetic page useful for a focused policy test."]
    for index, text in enumerate(lines):
        page.insert_text((40, 60 + index * 24), text, fontsize=size)
    return doc, page


def _plain_context():
    diagnostics = {"health": "healthy", "native_language": {"language": "en", "script": "latin",
                   "direction": "ltr", "confidence": .95}, "text_density": 20,
                   "image_coverage": 0, "scripts": {"latin": 80}}
    layout = {"status": "completed", "detections": [{"class_name": "text", "bbox": [30, 40, 500, 180]}]}
    return diagnostics, layout


def test_plain_verified_latin_text_uses_reduced_edge(settings):
    doc, page = _plain_page()
    diagnostics, layout = _plain_context()
    plan = plan_resolution(page, settings, language="en", diagnostics=diagnostics, layout=layout)
    assert plan.edge == 1200 and plan.tier == "reduced"
    doc.close()


def test_uncertain_language_uses_intermediate_edge(settings):
    doc, page = _plain_page()
    diagnostics, layout = _plain_context()
    diagnostics["native_language"]["confidence"] = 0
    plan = plan_resolution(page, settings, language="und", diagnostics=diagnostics, layout=layout)
    assert plan.edge == 1500 and plan.tier == "intermediate"
    doc.close()


def test_small_text_and_structured_regions_keep_full_edge(settings):
    doc, page = _plain_page(size=6)
    diagnostics, layout = _plain_context()
    assert plan_resolution(page, settings, language="en", diagnostics=diagnostics, layout=layout).edge == 1800
    layout["detections"].append({"class_name": "equation", "bbox": [50, 200, 500, 260]})
    assert plan_resolution(page, settings, language="en", diagnostics=diagnostics, layout=layout).edge == 1800
    doc.close()


def test_non_latin_or_mixed_language_keeps_full_edge(settings):
    doc, page = _plain_page()
    diagnostics, layout = _plain_context()
    diagnostics["native_language"].update(script="arab", direction="rtl")
    assert plan_resolution(page, settings, language="ar", diagnostics=diagnostics, layout=layout).edge == 1800
    diagnostics["native_language"].update(script="latin", direction="ltr")
    assert plan_resolution(page, settings, language="mul", diagnostics=diagnostics, layout=layout).edge == 1800
    doc.close()


def test_missing_layout_and_columns_keep_full_edge(settings):
    doc, page = _plain_page()
    diagnostics, layout = _plain_context()
    assert plan_resolution(page, settings, language="en", diagnostics=diagnostics).edge == 1800
    layout["detections"] = [
        {"class_name": "text", "bbox": [20, 50, 250, 350]},
        {"class_name": "text", "bbox": [330, 50, 560, 350]},
    ]
    assert plan_resolution(page, settings, language="en", diagnostics=diagnostics, layout=layout).edge == 1800
    doc.close()


def test_low_resolution_validation_failure_retries_at_full_edge(settings, tmp_path, monkeypatch):
    settings.ocr_backend = "glm-ocr"
    router = OCRRouter(settings, tmp_path)
    monkeypatch.setattr(glm, "model_info", lambda _: {"ready": True, "digest": "fixture"})
    observed_edges = []

    def recognise(page, dpi, selected_settings):
        observed_edges.append(selected_settings.glm_ocr_max_edge)
        result = glm.parse(1, {"done": True, "done_reason": "stop", "model": settings.glm_ocr_model,
                               "response": "A validated source paragraph with enough words."})
        if len(observed_edges) == 1:
            result.issues.append("A low-resolution extraction issue.")
        return result

    monkeypatch.setattr(glm, "recognise", recognise)
    doc, page = _plain_page()
    diagnostics, layout = _plain_context()
    result, info = router.recognise(page, "en", 200, diagnostics, lambda _: None, layout=layout)
    assert observed_edges == [1200, 1800]
    assert result is not None and not info["requires_review"]
    assert info["attempts"][0]["adaptive_resolution"]["escalation"]["scope"] == "page"
    router.close()
    doc.close()
