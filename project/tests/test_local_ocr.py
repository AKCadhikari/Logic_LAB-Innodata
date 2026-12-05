from __future__ import annotations

from base64 import b64decode
import json

import pymupdf
import pytest
from lxml import etree
from pydantic import ValidationError

import agents.orchestrator as orchestrator
from agents.orchestrator import process_pdf
from layout.docling_adapter import apply_regions
from layout.model import Block, DocIR, PageIR, ir_from_dict
from ocr import glm, paddle
from ocr.recognition import Recognition, RecognitionError
from ocr.router import OCRRouter


def test_severe_arabic_mapping_recovery_preserves_clean_native_latin_regions(tmp_path, monkeypatch):
    from layout.model import Line
    from ocr.router import merge_native_ocr_regions

    clean_latin = Line("Cryptosporidium baileyi", (110, 100, 245, 120), source="native")
    damaged_native = Line("\ufffd\x01\ufffd", (245, 100, 310, 120), source="native")
    recognized = [Line("\u0627\u0644\u0645\u0648\u0635\u0644 Ja gall", (110, 100, 310, 120),
                       source="ocr", rtl=True, conf=94)]
    monkeypatch.setattr("layout.native.extract_lines", lambda _page: [clean_latin, damaged_native])

    merged, details = merge_native_ocr_regions(object(), recognized, "arab")
    text = " ".join(line.text for line in merged)
    assert "Cryptosporidium baileyi" in text
    assert "\u0627\u0644\u0645\u0648\u0635\u0644" in text
    assert "Ja gall" not in text
    assert details["latin_ocr_regions_replaced"] == 1
    assert details["unresolved_corrupt_regions"] == 0


def test_severe_mapping_with_false_latin_hint_uses_arabic_only_draft_probe(tmp_path, settings, monkeypatch):
    from layout.model import Line
    from ocr import router as router_module

    settings.ocr_backend = "automatic"
    settings.ocr_language = ""
    arabic = ("\u0627\u0644\u0645\u0648\u0635\u0644 \u0645\u062f\u064a\u0646\u0629 "
              "\u0641\u064a \u0627\u0644\u0639\u0631\u0627\u0642 \u062a\u0633\u062c\u0644 "
              "\u0627\u0644\u062f\u0631\u0627\u0633\u0629 \u0642\u064a\u0645\u0627\u064b "
              "\u0645\u0647\u0645\u0629 \u0645\u0646 \u0627\u0644\u0645\u0635\u062f\u0631 "
              "\u0648\u062a\u062d\u0644\u064a\u0644 \u0645\u0646\u0627\u0637\u0642 "
              "\u0627\u0644\u0646\u0634\u0627\u0637 \u0627\u0644\u0645\u062e\u062a\u0644\u0641\u0629 "
              "\u0648\u0645\u0642\u0627\u0631\u0646\u0629 \u0627\u0644\u0646\u062a\u0627\u0626\u062c.")
    ocr_lines = [Line(arabic, (80, 100, 470, 125), conf=58, source="ocr", rtl=True)]
    clean_latin = Line("Cryptosporidium baileyi", (100, 100, 260, 125), source="native")
    corrupt_native = Line("\ufffd\x01\ufffd", (260, 100, 350, 125), source="native")
    monkeypatch.setattr(router_module.tesseract, "available_langs", lambda _settings: {"ara", "eng"})
    monkeypatch.setattr(router_module.paddle.PaddleOCR, "recognise",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(
                            RecognitionError("Arabic PaddleOCR is unavailable.", unavailable=True)))
    calls = []

    def recognize(page, language, dpi, _settings, packs, **kwargs):
        calls.append((language, dpi, set(packs), kwargs))
        return ocr_lines, {"langs": "ara", "possible_text_omission": False, "selected_execution_ids": []}

    monkeypatch.setattr(router_module.tesseract, "ocr_page", recognize)
    monkeypatch.setattr("layout.native.extract_lines", lambda _page: [clean_latin, corrupt_native])
    router = OCRRouter(settings, tmp_path)
    selected = router.recover_unmapped_text(
        type("Page", (), {"number": 0})(), 200,
        {"native_unmapped_characters": 120, "native_chars": 200, "pua_ratio": 0,
         "ocr_language_hint": "en", "lang_hint": "en",
         "native_language": {"script": "latin", "scripts": {"latin": 80}},
         "health": "corrupt"}, lambda _engine: None)

    assert selected is not None
    lines, info = selected
    extracted = " ".join(line.text for line in lines)
    assert len(calls) == 1 and calls[0][0] == "ar" and calls[0][2] == {"ara"}
    assert "\u0627\u0644\u0645\u0648\u0635\u0644" in extracted
    assert "Cryptosporidium baileyi" in extracted
    assert info["status"] == "accepted" and info["requires_review"] is True
    assert "verify the OCR-only regions" in info["review_reason"]


def test_severe_arabic_mapping_uses_paddle_candidate_and_keeps_review_gate(tmp_path, settings, monkeypatch):
    from layout.model import Line
    from ocr import router as router_module

    settings.ocr_backend = "automatic"
    settings.ocr_language = ""
    arabic = ("دراسة تجريبية توثق النتائج العلمية وتحافظ على ترتيب النص العربي في الصفحة "
              "مع الأرقام والمصطلحات الإنجليزية والتحقق من تفاصيل المصدر قبل اعتماد النتيجة. "
              "هذه فقرة طويلة كافية لاختبار الاستخراج واستعادة محتوى الصفحة باللغة العربية.")
    candidate = Recognition(1, "paddleocr", lines=[
        Line(arabic, (100, 100, 420, 125), source="ocr", conf=95, rtl=True)], confidence=95,
        raw={"model": paddle.ARABIC_RECOGNIZER}, execution_ids=["arabic-paddle-exec"])
    calls = []
    monkeypatch.setattr(router_module.paddle.PaddleOCR, "recognise",
                        lambda _engine, page, language, dpi: calls.append((language, dpi)) or candidate)
    monkeypatch.setattr(router_module.tesseract, "ocr_page",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("Paddle candidate passed")))
    clean_latin = Line("Cryptosporidium baileyi", (110, 100, 245, 120), source="native")
    corrupt_native = Line("\ufffd\x01\ufffd", (245, 100, 310, 120), source="native")
    monkeypatch.setattr("layout.native.extract_lines", lambda _page: [clean_latin, corrupt_native])

    router = OCRRouter(settings, tmp_path)
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        selected = router.recover_unmapped_text(
            page, 200,
            {"native_unmapped_characters": 120, "native_chars": 200, "pua_ratio": .6,
             "ocr_language_hint": "en", "lang_hint": "en",
             "native_language": {"script": "latin", "confidence": .8, "scripts": {"latin": 80}},
             "health": "corrupt"}, lambda _engine: None)

    assert calls == [("ar", 300)]
    assert selected is not None
    lines, info = selected
    text = " ".join(line.text for line in lines)
    assert arabic in text
    assert "Cryptosporidium baileyi" in text
    assert info["engine"] == "paddleocr" and info["status"] == "accepted"
    assert info["requires_review"] is True and info["native_mapping_unverified"] is True
    assert info["selected_execution_ids"] == ["arabic-paddle-exec"]


def fixture_pdf(path, *, scanned):
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((60, 70), "Verification of a scanned document and its scientific details.", fontsize=16)
        if scanned:
            with pymupdf.open() as output:
                output.new_page().insert_image(page.rect, pixmap=page.get_pixmap(dpi=150))
                output.save(path)
        else:
            pdf.save(path)


def test_targeted_retry_reuses_only_compatible_unchanged_pages(tmp_path, settings, audit, monkeypatch):
    source = tmp_path / "unseen-pair-source.pdf"
    with pymupdf.open() as document:
        for number in range(1, 4):
            page = document.new_page()
            page.insert_text((60, 70), f"Unseen field report page {number}", fontsize=16)
            page.insert_text((60, 120), f"Measured value {number * 17} units; record {number} verified.")
        document.save(source)

    settings.ocr_enabled = False
    settings.doclayout_enabled = False
    settings.docling_enabled = False
    settings.ocr_retry_pages = ()
    first_work = tmp_path / "first-run"
    first = process_pdf(source, settings, tmp_path / "first-output", first_work, audit)
    saved_ir = ir_from_dict(json.loads((first_work / "ir" / f"{source.stem}.json").read_text(encoding="utf-8")))

    retry_settings = type(settings)(**settings.to_dict())
    retry_settings.ocr_retry_pages = (2,)
    assert orchestrator.page_reuse_settings_compatible(settings, retry_settings)
    rerouted_settings = type(settings)(**settings.to_dict())
    rerouted_settings.ocr_retry_pages = (2,)
    rerouted_settings.ocr_backend = "paddleocr-vl"
    assert orchestrator.page_reuse_settings_compatible(settings, rerouted_settings)
    changed_decision = type(settings)(**settings.to_dict())
    changed_decision.ocr_retry_pages = (2,)
    changed_decision.ocr_min_native_ratio += 0.01
    assert not orchestrator.page_reuse_settings_compatible(settings, changed_decision)
    changed_mapping_threshold = type(settings)(**settings.to_dict())
    changed_mapping_threshold.ocr_retry_pages = (2,)
    changed_mapping_threshold.native_unmapped_compare_max_ratio += 0.001
    assert not orchestrator.page_reuse_settings_compatible(settings, changed_mapping_threshold)
    analyzed = []
    original_analyze = orchestrator.analyze_page
    monkeypatch.setattr(orchestrator, "analyze_page",
                        lambda page, *args: (analyzed.append(page.number + 1) or original_analyze(page, *args)))
    stages = []
    second = process_pdf(source, retry_settings, tmp_path / "retry-output", tmp_path / "retry-run", audit,
                         processing=stages.append, previous_ir=saved_ir,
                         previous_execution_evidence=first.get("execution_evidence"))
    assert analyzed == [2]
    assert {event["page"] for event in stages if event.get("reused_cached")} == {1, 3}
    assert second["page_log"][0]["reused"] and second["page_log"][2]["reused"]

    changed_settings = type(settings)(**settings.to_dict())
    changed_settings.ocr_retry_pages = (2,)
    changed_settings.heading_ratio += 0.05
    assert not orchestrator.page_reuse_settings_compatible(settings, changed_settings)
    analyzed.clear()
    changed_stages = []
    process_pdf(source, changed_settings, tmp_path / "changed-output", tmp_path / "changed-run", audit,
                processing=changed_stages.append, previous_ir=saved_ir)
    assert analyzed == [1, 2, 3]
    assert not any(event.get("reused_cached") for event in changed_stages)

    changed_source = tmp_path / "changed-source.pdf"
    with pymupdf.open() as document:
        for number in range(1, 4):
            page = document.new_page()
            page.insert_text((60, 70), f"Changed unseen report page {number}", fontsize=16)
            page.insert_text((60, 120), f"Measured value {number * 19} units; record {number} verified.")
        document.save(changed_source)
    analyzed.clear()
    changed_stages = []
    process_pdf(changed_source, retry_settings, tmp_path / "source-changed-output", tmp_path / "source-changed-run",
                audit, processing=changed_stages.append, previous_ir=saved_ir)
    assert analyzed == [1, 2, 3]
    assert not any(event.get("reused_cached") for event in changed_stages)


def test_sparse_unmapped_page_keeps_native_text_without_full_page_ocr(tmp_path, settings, audit, monkeypatch):
    source = tmp_path / "mostly-readable-source.pdf"
    with pymupdf.open() as document:
        page = document.new_page()
        page.insert_text((60, 80), "The original source contains readable scientific text and values.", fontsize=16)
        page.insert_text((60, 120), "Verified content must remain unchanged when OCR is uncertain.", fontsize=12)
        document.save(source)

    settings.doclayout_enabled = settings.docling_enabled = False
    settings.ocr_enabled = True
    original_analyze = orchestrator.analyze_page

    def partial_mapping(page, *args):
        diagnostic = original_analyze(page, *args)
        diagnostic.update(health="suspicious", decision="compare", ocr_required=True,
                          native_unmapped_characters=2, native_unmapped_compare=True)
        return diagnostic

    class Router:
        def __init__(self, *_args):
            pass

        def recover_unmapped_text(self, *_args):
            return None

        def recognise(self, *_args, **_kwargs):
            pytest.fail("Partial Unicode damage must not trigger destructive full-page OCR.")

        def close(self):
            pass

    monkeypatch.setattr(orchestrator, "analyze_page", partial_mapping)
    monkeypatch.setattr(orchestrator, "OCRRouter", Router)
    output = tmp_path / "partial-output"
    result = process_pdf(source, settings, output, tmp_path / "partial-work", audit)
    root = etree.parse(str(output / "mostly-readable-source.xml")).getroot()
    extracted = "".join(root.itertext())
    assert "readable scientific text and values" in extracted
    assert result["page_log"][0]["source"] == "native"
    assert result["page_log"][0]["ocr"]["requires_review"]


def test_manual_ocr_selection_can_process_sparse_unmapped_page(tmp_path, settings, audit, monkeypatch):
    source = tmp_path / "manual-ocr-source.pdf"
    with pymupdf.open() as document:
        page = document.new_page()
        page.insert_text((60, 80), "The original text is mostly readable but contains uncertain glyphs.", fontsize=16)
        page.insert_text((60, 120), "A manually selected engine should still be allowed to inspect it.", fontsize=12)
        document.save(source)

    settings.doclayout_enabled = settings.docling_enabled = False
    settings.ocr_backend = "glm-ocr"
    original_analyze = orchestrator.analyze_page

    def partial_mapping(page, *args):
        diagnostic = original_analyze(page, *args)
        diagnostic.update(health="suspicious", decision="compare", ocr_required=True,
                          native_unmapped_characters=2, native_unmapped_compare=True)
        return diagnostic

    candidate = Recognition(1, "glm-ocr", blocks=[Block("p", "Manually selected OCR result.")], confidence=92,
                            language={"language": "en", "script": "latin", "scripts": {"latin": 26},
                                      "direction": "ltr", "base_direction": "ltr", "confidence": .9})

    class Router:
        calls = 0

        def __init__(self, *_args):
            pass

        def recover_unmapped_text(self, *_args):
            return None

        def recognise(self, *_args, **_kwargs):
            self.calls += 1
            return candidate, {"engine": "glm-ocr", "status": "accepted", "attempts": [],
                               "confidence": 92, "requires_review": False,
                               "selected_execution_ids": [], "selected_engine": "glm-ocr",
                               "language": candidate.language}

        def close(self):
            pass

    router = Router()
    monkeypatch.setattr(orchestrator, "analyze_page", partial_mapping)
    monkeypatch.setattr(orchestrator, "OCRRouter", lambda *_args: router)
    result = process_pdf(source, settings, tmp_path / "manual-output", tmp_path / "manual-work", audit)
    assert router.calls == 1
    assert result["page_log"][0]["source"] == "native"
    assert result["page_log"][0]["ocr"]["engine"] == "glm-ocr"


def test_native_ocr_numeric_disagreement_is_reviewed_for_any_language(tmp_path, settings, audit, monkeypatch):
    source = tmp_path / "unseen-numeric-conflict.pdf"
    with pymupdf.open() as document:
        page = document.new_page()
        page.insert_text((60, 80), "Annual report 2024 records exactly 17 units.", fontsize=16)
        document.save(source)

    settings.doclayout_enabled = False
    settings.docling_enabled = False
    settings.ocr_enabled = True
    settings.ocr_backend = "automatic"
    native_page = {"page": 1, "health": "corrupt", "decision": "ocr", "ocr_required": True,
                   "native_chars": 200, "native_unmapped_characters": 0, "width": 595, "height": 842,
                   "image_coverage": 0.1, "native_language": {"script": "latin", "confidence": 0.9,
                   "direction": "ltr"}, "scripts": {"latin": 35}, "reasons": [], "rotation": 0}
    monkeypatch.setattr(orchestrator, "analyze_page", lambda *args: dict(native_page))
    candidate = Recognition(1, "glm-ocr", blocks=[Block("p", "Annual report 2024 records exactly 71 units.")],
                           confidence=94, raw={"model": "fixture-glm"}, language={"language": "en",
                           "script": "latin", "scripts": {"latin": 41}, "direction": "ltr",
                           "base_direction": "ltr", "confidence": 0.9})

    class Router:
        def __init__(self, *_args):
            pass

        def recover_unmapped_text(self, *_args):
            return None

        def recognise(self, *_args, **_kwargs):
            return candidate, {"engine": "glm-ocr", "status": "accepted", "attempts": [],
                               "confidence": 94, "requires_review": False,
                               "selected_execution_ids": [], "selected_engine": "automatic",
                               "language": candidate.language}

        def close(self):
            pass

    monkeypatch.setattr(orchestrator, "OCRRouter", Router)
    report = process_pdf(source, settings, tmp_path / "numeric-output", tmp_path / "numeric-run", audit)
    saved = ir_from_dict(json.loads((tmp_path / "numeric-run" / "ir" / f"{source.stem}.json").read_text(encoding="utf-8")))
    page = saved.pages[0]
    assert report["page_log"][0]["ocr"]["requires_review"]
    assert "numeric values" in page.diag["ocr"]["review_reason"]


def test_native_pages_bypass_both_engines(tmp_path, settings, audit, monkeypatch):
    settings.docling_enabled = False
    def fail(*args):
        pytest.fail("Native text must not invoke OCR.")
    monkeypatch.setattr(glm, "model_info", fail)
    monkeypatch.setattr(paddle.PaddleOCR, "recognise", fail)
    source = tmp_path / "native.pdf"
    fixture_pdf(source, scanned=False)
    report = process_pdf(source, settings, tmp_path / "out", tmp_path / "run", audit)
    assert report["ok"] and not report["page_log"][0]["ocr_required"]


@pytest.mark.parametrize(("ocr_value", "review_required"), [("170", True), ("120", False)])
def test_native_vs_ocr_numeric_comparison_preserves_text_and_review_status(
    tmp_path, settings, audit, monkeypatch, ocr_value, review_required
):
    settings.docling_enabled = False
    settings.ocr_automatic_tesseract_enabled = False  # isolate the mocked AI comparison path
    native_text = (
        "This carefully reviewed laboratory report records 120 samples. Each sample was checked twice, "
        "and all measurements were independently reviewed before approval by the laboratory team."
    )
    ocr_text = native_text.replace("120", ocr_value)
    source = tmp_path / "numeric-conflict.pdf"
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_textbox(pymupdf.Rect(60, 70, 535, 260), native_text, fontsize=11)
        pdf.save(source)

    def diagnostics(page, settings, metadata_language="und"):
        return {
            "page": 1, "width": page.rect.width, "height": page.rect.height, "rotation": 0,
            "native_chars": len(page.get_text()), "health": "suspicious", "decision": "compare",
            "ocr_required": True, "native_decoding_risk": False, "mixed_content": False,
            "image_coverage": 0, "lang_hint": "en", "native_language": {},
            "reasons": [], "review_reasons": [],
        }

    def recognize(self, page, language, dpi, diag, status, **kwargs):
        return Recognition(1, "glm-ocr", blocks=[Block("p", ocr_text, source="ocr")]), {
            "engine": "glm-ocr", "status": "accepted", "requires_review": False,
            "attempts": [], "confidence": None,
        }

    monkeypatch.setattr(orchestrator, "analyze_page", diagnostics)
    monkeypatch.setattr(OCRRouter, "recognise", recognize)
    report = process_pdf(source, settings, tmp_path / "out", tmp_path / "run", audit)

    page_result = report["page_log"][0]
    xml = etree.parse(str(tmp_path / "out" / "numeric-conflict.xml"))
    extracted = " ".join(xml.getroot().itertext())
    assert page_result["source"] == "native"
    assert page_result["ocr"]["requires_review"] is review_required
    assert page_result["review_required"] is review_required
    assert "records 120 samples" in extracted
    if review_required:
        assert f"records {ocr_value} samples" not in extracted


def test_glm_page_flows_through_ir_and_xml(tmp_path, settings, audit, monkeypatch):
    settings.docling_enabled = False
    settings.doclayout_enabled = False
    settings.audit_private_responses = True
    monkeypatch.setattr(glm, "model_info", lambda settings: {"ready": True})
    def recognise(page, dpi, settings):
        raw = {"done": True, "model": "glm-ocr:q8_0",
               "response": "# Sample heading\n\nA documented result.\n\n"
                           "<table><tr><th>Metric</th><th>Value</th></tr><tr><td>μ</td><td>42</td></tr></table>"
                           "\n\n$$E = mc^2$$"}
        return glm.parse(page.number + 1, raw)
    monkeypatch.setattr(glm, "recognise", recognise)
    monkeypatch.setattr(paddle.PaddleOCR, "recognise", lambda *args: pytest.fail("Accepted GLM result already exists."))
    source = tmp_path / "scan.pdf"
    fixture_pdf(source, scanned=True)
    stages = []
    result = process_pdf(source, settings, tmp_path / "out", tmp_path / "run", audit, processing=stages.append)
    assert result["ok"] and result["page_log"][0]["ocr"]["engine"] == "glm-ocr"
    assert [(step["stage"], step["state"]) for step in stages if "state" in step] == [
        ("diagnostics", "running"), ("diagnostics", "completed"), ("rendering", "skipped"),
        ("detection", "skipped"), ("ocr", "running"), ("ocr", "completed"), ("association", "running"),
        ("association", "skipped"), ("layout", "running"), ("layout", "completed"),
        ("validation", "running"), ("validation", "completed"),
    ]
    extracted = next(step for step in stages if step["stage"] == "extracted")
    assert extracted["counts"] == {"required": 1, "glm_ocr": 1, "paddle_ocr": 0, "failed": 0, "review": 0}
    xml = etree.parse(str(tmp_path / "out" / "scan.xml"))
    assert xml.findtext(".//table/tbody/tr/td") == "μ"
    assert xml.findtext(".//p[@kind='equation']") == "E = mc^2"
    assert (tmp_path / "run" / "recognition" / "scan" / "page-0001-1-glm-ocr.json").is_file()
    assert result["page_log"][0]["confidence"] is None


@pytest.mark.parametrize("failure", ["timeout", "empty", "table"])
def test_paddle_runs_after_failed_glm_only(tmp_path, settings, monkeypatch, failure):
    monkeypatch.setattr(glm, "model_info", lambda settings: {"ready": True})
    def recognise(page, dpi, settings):
        if failure == "timeout":
            raise RecognitionError("GLM-OCR timed out.", status="timeout")
        content = "" if failure == "empty" else "<table><tr><td>Incomplete</td></tr>"
        return glm.parse(1, {"done": True, "response": content})
    monkeypatch.setattr(glm, "recognise", recognise)
    monkeypatch.setattr(paddle.PaddleOCR, "recognise", lambda *args:
                        paddle.parse(1, [["Verified words"], [.98], [[[10, 12], [80, 12], [80, 23], [10, 23]]]], 144, "test"))
    calls = []
    with pymupdf.open() as pdf:
        result, info = OCRRouter(settings, tmp_path).recognise(pdf.new_page(), "en", 180, {}, calls.append)
    assert calls == ["glm-ocr", "paddleocr"] and info["engine"] == "paddleocr"
    assert info["attempts"][0]["status"] == ("timeout" if failure == "timeout" else "rejected")
    assert info["attempts"][0]["model"] == settings.glm_ocr_model
    assert result.lines[0].bbox == (5, 6, 40, 11.5)


def test_failed_page_remains_in_xml_and_is_marked_for_review(tmp_path, settings, audit, monkeypatch):
    settings.docling_enabled = False
    monkeypatch.setattr(glm, "model_info", lambda settings: {"ready": False, "reason": "GLM-OCR offline"})
    def unavailable(*args):
        raise RecognitionError("PaddleOCR unavailable.", unavailable=True)
    monkeypatch.setattr(paddle.PaddleOCR, "recognise", unavailable)
    source = tmp_path / "scan.pdf"
    fixture_pdf(source, scanned=True)
    result = process_pdf(source, settings, tmp_path / "out", tmp_path / "run", audit)
    assert result["ok"] and result["page_log"][0]["review_required"] and result["quality"]["review_pages"] == [1]
    xml = etree.parse(str(tmp_path / "out" / "scan.xml"))
    assert xml.find("page").get("n") == "1"


def test_evidence_write_failure_does_not_trigger_fallback(tmp_path, settings, monkeypatch):
    settings.audit_private_responses = True
    monkeypatch.setattr(glm, "model_info", lambda settings: {"ready": True})
    monkeypatch.setattr(glm, "recognise", lambda *args: glm.parse(1, {"done": True, "response": "Valid OCR text"}))
    monkeypatch.setattr(paddle.PaddleOCR, "recognise", lambda *args: pytest.fail("GLM-OCR produced valid text."))
    evidence = tmp_path / "blocked"
    evidence.touch()
    with pymupdf.open() as pdf:
        result, info = OCRRouter(settings, evidence).recognise(pdf.new_page(), "en", 180, {}, lambda _: None)
    assert result.text() == "Valid OCR text" and info["engine"] == "glm-ocr"
    assert info["attempts"][0]["evidence_error"]


def test_docling_enrichment_keeps_ocr_text_and_uses_matched_geometry():
    page = PageIR(1, 612, 792, [Block("p", "Same extracted title", source="ocr")], source="ocr")
    region = {"kind": "title", "text": "Same extracted title", "bbox": (40, 42, 100, 65)}
    assert apply_regions(page, [region]) == 1
    assert (page.blocks[0].text, page.blocks[0].tag, page.blocks[0].bbox) == (
        "Same extracted title", "h1", region["bbox"])


def test_docling_native_unicode_loss_cannot_veto_visual_ocr():
    box = (42, 50, 400, 70)
    visual = "هذا المستند يحتوي على بيانات مهمة للقراءة."
    region = {"kind": "text", "text": "Damaged text reconstructed from an unmapped font.", "bbox": box}
    for missing in (0, 4):
        page = PageIR(1, 612, 792, [Block("p", visual, bbox=box, source="ocr")], source="ocr",
                      diag={"native_unmapped_characters": missing})
        apply_regions(page, [region])
        assert page.blocks[0].text == visual
        assert page.requires_review == (not missing)


def test_ir_rejects_disordered_pages_and_invalid_geometry():
    doc = DocIR("example", "example.pdf", pages=[PageIR(1, 612, 792)]).to_dict()
    doc["pages"][0]["n"] = 2
    with pytest.raises(ValidationError, match="numbered"):
        ir_from_dict(doc)
    with pytest.raises(ValidationError, match="Bounding box"):
        Block("p", "invalid", bbox=(30, 20, 10, 40))


@pytest.mark.parametrize(("mode", "content", "tag"), [
    ("text", "Sample PDF text", "p"),
    ("table", "<table><tr><td>Value</td><td>42</td></tr></table>", "table"),
    ("formula", "$$E = mc^2$$", "p"),
])
def test_glm_uses_native_image_endpoint_and_configured_model(settings, monkeypatch, mode, content, tag):
    def respond(config, path, payload):
        assert config is settings and path == "/api/generate"
        assert payload["model"] == "glm-ocr:latest"
        assert payload["keep_alive"] == settings.glm_ocr_keep_alive and not payload["stream"]
        assert payload["prompt"] == f"{mode.capitalize()} Recognition:"
        assert b64decode(payload["images"][0]) == b"test-image"
        return {"response": content, "done": True}
    settings.glm_ocr_model = "glm-ocr:latest"
    monkeypatch.setattr(glm, "request_json", respond)
    result = glm.recognise_image(b"test-image", 3, settings, mode)
    assert result.page == 3 and result.blocks[0].tag == tag and not result.issues
