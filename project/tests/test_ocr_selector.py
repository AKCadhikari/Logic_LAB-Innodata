from dataclasses import replace

import pymupdf
import pytest

from config.settings import Settings
from layout.model import Block
from ocr import glm, paddle
from ocr.recognition import Recognition, RecognitionError
from ocr.router import OCRRouter, should_open_glm_circuit
from layout.model import Line
from ocr.summary import observed_runs


def glm_result(text):
    return glm.parse(1, {"done": True, "model": "glm-ocr:q8_0", "response": text})


def paddle_result(text, score=.97):
    return paddle.parse(1, [[text], [score], [[[10, 12], [240, 12], [240, 28], [10, 28]]]], 144, "latin-fixture")


@pytest.mark.parametrize("failure", ["unavailable", "timeout", "empty"])
def test_strict_glm_records_failures_without_running_paddle(tmp_path, monkeypatch, failure):
    monkeypatch.setattr(glm, "model_info", lambda _: {"ready": failure != "unavailable", "reason": "Model absent."})
    def recognise(*args):
        if failure == "timeout":
            raise RecognitionError("Ollama inference timed out.", status="timeout")
        return glm_result("")
    monkeypatch.setattr(glm, "recognise", recognise)
    monkeypatch.setattr(paddle.PaddleOCR, "recognise", lambda *args: pytest.fail("Strict GLM must stop after GLM."))
    router = OCRRouter(Settings(ocr_backend="glm-ocr"), tmp_path)
    with pymupdf.open() as pdf:
        output, debug = router.recognise(pdf.new_page(), "en", 180, {}, lambda _: None)
    assert output is None and debug["requires_review"]
    assert debug["selected_engine"] == "glm-ocr"
    assert [attempt["engine"] for attempt in debug["attempts"]] == ["glm-ocr"]


def test_paddle_only_uses_job_language_and_never_contacts_ollama(tmp_path, monkeypatch):
    monkeypatch.setattr(glm, "model_info", lambda _: pytest.fail("Strict Paddle must not contact Ollama."))
    languages = []
    def recognise(self, page, language, dpi):
        languages.append(language)
        return paddle_result("Pump pressure remained within tolerance.")
    monkeypatch.setattr(paddle.PaddleOCR, "recognise", recognise)
    router = OCRRouter(Settings(ocr_backend="paddleocr", paddle_ocr_unknown_lang="fr"), tmp_path)
    with pymupdf.open() as pdf:
        output, debug = router.recognise(pdf.new_page(), "und", 180, {}, lambda _: None)
    assert languages == ["fr"]
    assert output.engine == debug["selected_engine"] == "paddleocr"
    assert output.duration_ms is not None and output.lines[0].bbox


def test_reversed_automatic_primary_falls_back_when_paddle_unavailable(tmp_path, monkeypatch):
    def unavailable(*args):
        raise RecognitionError("Paddle weights are missing.", unavailable=True)
    monkeypatch.setattr(paddle.PaddleOCR, "recognise", unavailable)
    monkeypatch.setattr(glm, "model_info", lambda _: {"ready": True})
    monkeypatch.setattr(glm, "recognise", lambda *args: glm_result("The system recorded pressure of 42 kPa."))
    router = OCRRouter(Settings(ocr_automatic_primary="paddleocr", ocr_automatic_secondary="glm-ocr"), tmp_path)
    with pymupdf.open() as pdf:
        output, debug = router.recognise(pdf.new_page(), "en", 180, {}, lambda _: None)
    assert output.engine == "glm-ocr" and debug["selected_engine"] == "automatic"
    assert "weights are missing" in debug["fallback_reason"]
    assert [attempt["engine"] for attempt in debug["attempts"]] == ["paddleocr", "glm-ocr"]


def test_automatic_conflict_preserves_one_result_and_requires_review(tmp_path, monkeypatch):
    text = "The system recorded pressure of 42 kPa."
    monkeypatch.setattr(paddle.PaddleOCR, "recognise", lambda *args: paddle_result(text, .70))
    monkeypatch.setattr(glm, "model_info", lambda _: {"ready": True})
    monkeypatch.setattr(glm, "recognise", lambda *args: glm_result(text.replace("42", "12")))
    router = OCRRouter(Settings(ocr_automatic_primary="paddleocr", ocr_automatic_secondary="glm-ocr"), tmp_path)
    with pymupdf.open() as pdf:
        output, debug = router.recognise(pdf.new_page(), "en", 180, {}, lambda _: None)
    assert output.text() == text and debug["requires_review"]
    assert "disagree" in debug["review_reason"]


def test_non_latin_vision_result_without_native_corroboration_requires_review(tmp_path, monkeypatch):
    korean = "이 문서는 문서 인식 정확도를 검증합니다."
    settings = Settings(ocr_automatic_primary="glm-ocr", ocr_automatic_secondary="paddleocr-vl",
                        ocr_automatic_tertiary="")
    router = OCRRouter(settings, tmp_path)
    monkeypatch.setattr(glm, "model_info", lambda _: {"ready": True})
    monkeypatch.setattr(glm, "recognise", lambda *_args, **_kwargs:
                        Recognition(1, "glm-ocr", blocks=[Block("p", korean)], confidence=92,
                                    raw={"model": "fixture-glm"}))
    monkeypatch.setattr("ocr.router._result_issues", lambda *_args:
                        ([], {"language": "ko", "script": "hangul", "scripts": {"hangul": 17},
                              "direction": "ltr", "base_direction": "ltr", "confidence": .95}))
    monkeypatch.setattr("ocr.router.paddle_vl.model_info",
                        lambda _: pytest.fail("A non-Latin uncorroborated result must stop before PaddleOCR-VL."))

    with pymupdf.open() as pdf:
        page = pdf.new_page()
        output, info = router.recognise(page, "ko", 180,
                                        {"health": "absent", "native_chars": 0,
                                         "native_unmapped_characters": 0,
                                         "native_language": {"script": "hangul", "confidence": .9}},
                                        lambda _engine: None)

    assert output is not None and output.text() == korean
    assert info["requires_review"]
    assert "Non-Latin vision OCR lacks corroboration" in info["review_reason"]


def test_text_rich_duplicate_full_page_result_skips_expensive_vl(tmp_path, monkeypatch):
    duplicate = "Quarterly pressure report sensor value 42 " * 30
    recovered = ("The independently checked pressure value remained stable at forty two kilopascals. "
                 "Operators reviewed the reading against the source table and confirmed the recorded range. "
                 "The report also preserves the surrounding multilingual notes and equation references.")
    settings = Settings(ocr_automatic_primary="glm-ocr", ocr_automatic_secondary="paddleocr-vl",
                        ocr_automatic_tertiary="paddleocr")
    router = OCRRouter(settings, tmp_path)
    monkeypatch.setattr(glm, "model_info", lambda _: {"ready": True})
    monkeypatch.setattr(glm, "recognise", lambda *_args, **_kwargs:
                        Recognition(1, "glm-ocr", blocks=[Block("p", duplicate)], confidence=91))
    monkeypatch.setattr("ocr.router.paddle_vl.model_info",
                        lambda _: pytest.fail("Redundant full-page PaddleOCR-VL should be skipped."))
    monkeypatch.setattr(paddle.PaddleOCR, "recognise", lambda *args:
                        paddle.parse(1, [[recovered], [.98],
                                         [[[10, 12], [240, 12], [240, 28], [10, 28]]]], 144, "latin-fixture"))
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((40, 40), "Native text is retained and supports source cross-checking.")
        output, info = router.recognise(page, "en", 180,
            {"health": "healthy", "native_chars": 500, "image_coverage": 0,
             "native_decoding_risk": False, "native_language": {"script": "latin", "confidence": .9}},
            lambda _: None)
    assert output and output.engine == "paddleocr"
    assert info["attempts"][1]["status"] == "skipped"
    assert "duplicate full-page output" in info["attempts"][1]["route_reason"]


def test_digital_equation_dense_glm_result_skips_fullpage_vl_without_clearing_review(tmp_path, monkeypatch):
    formulas = [rf"|f(\tau_{i}, \xi_{i})| \leq g(\tau) + C" for i in range(4)]
    glm_output = Recognition(1, "glm-ocr", blocks=[Block("p", text, kind="equation") for text in formulas],
                            confidence=72, raw={"model": "fixture-glm"})
    settings = Settings(ocr_automatic_primary="glm-ocr", ocr_automatic_secondary="paddleocr-vl",
                        ocr_automatic_tertiary="")
    router = OCRRouter(settings, tmp_path)
    monkeypatch.setattr(glm, "model_info", lambda _: {"ready": True})
    monkeypatch.setattr(glm, "recognise", lambda *_args, **_kwargs: glm_output)
    monkeypatch.setattr("ocr.router._result_issues",
                        lambda *_args: ([], {"language": "en", "script": "latin", "scripts": {"latin": 60},
                                            "direction": "ltr", "base_direction": "ltr", "confidence": .95}))
    monkeypatch.setattr("ocr.router.pp_structure_v3.model_info", lambda _: {"ready": False})
    monkeypatch.setattr("ocr.router.paddle_vl.model_info",
                        lambda _: pytest.fail("A timed-out full-page VL parse should be skipped for native math."))

    with pymupdf.open() as pdf:
        output, info = router.recognise(
            pdf.new_page(), "en", 180,
            {"health": "corrupt", "native_chars": 2551, "native_unmapped_characters": 0,
             "native_decoding_risk": False, "appears_scanned": False, "image_coverage": 0.0},
            lambda _engine: None)

    assert output is glm_output
    assert output.text() == "\n".join(formulas)
    assert info["requires_review"]
    assert [attempt["status"] for attempt in info["attempts"]] == ["accepted", "skipped"]
    assert info["attempts"][-1]["route_reason"] == "native text available and at least four display-equation candidates"
    assert "localized equation and source validation" in info["attempts"][-1]["fallback_reason"]



def test_automatic_arabic_prefers_configured_vision_engine_over_tesseract(tmp_path, monkeypatch):
    arabic = "\u0627\u0644\u0636\u063a\u0637 \u0627\u0644\u0645\u0633\u062c\u0644 \u0664\u0662 \u0643\u064a\u0644\u0648\u0628\u0627\u0633\u0643\u0627\u0644"
    result = Recognition(1, "paddleocr", blocks=[Block("p", arabic)], confidence=92,
                         raw={"model": "fixture-arabic"})
    router = OCRRouter(Settings(ocr_automatic_primary="paddleocr", ocr_automatic_secondary="glm-ocr",
                               ocr_automatic_tertiary=""), tmp_path)
    monkeypatch.setattr(paddle.PaddleOCR, "recognise", lambda *args: result)
    monkeypatch.setattr(router, "recognise_arabic_tesseract",
                        lambda *args: pytest.fail("A validated configured vision result should stop routing."))
    monkeypatch.setattr(glm, "model_info", lambda _: pytest.fail("The primary model result was already accepted."))

    with pymupdf.open() as pdf:
        output, debug = router.recognise(pdf.new_page(), "ar", 180,
                                         {"appears_scanned": True, "native_chars": 0}, lambda _: None)

    assert output.engine == "paddleocr" and output.text() == arabic
    assert [attempt["engine"] for attempt in debug["attempts"]] == ["paddleocr"]
    assert not debug["requires_review"]


def test_automatic_arabic_tesseract_fallback_keeps_scanned_text_in_review(tmp_path, monkeypatch):
    arabic = "\u0627\u0644\u0636\u063a\u0637 \u0627\u0644\u0645\u0633\u062c\u0644 \u0664\u0662 \u0643\u064a\u0644\u0648\u0628\u0627\u0633\u0643\u0627\u0644"
    tesseract_result = Recognition(1, "tesseract", blocks=[Block("p", arabic)], confidence=92,
                                   raw={"model": "ara"})
    router = OCRRouter(Settings(ocr_automatic_primary="paddleocr", ocr_automatic_secondary="glm-ocr",
                               ocr_automatic_tertiary=""), tmp_path)
    monkeypatch.setattr(paddle.PaddleOCR, "recognise",
                        lambda *args: (_ for _ in ()).throw(RecognitionError("Paddle weights are missing.", unavailable=True)))
    monkeypatch.setattr(glm, "model_info", lambda _: {"ready": False, "reason": "GLM is unavailable."})
    monkeypatch.setattr(router, "recognise_arabic_tesseract", lambda *args: tesseract_result)

    with pymupdf.open() as pdf:
        output, debug = router.recognise(pdf.new_page(), "ar", 180,
                                         {"appears_scanned": True, "native_chars": 0}, lambda _: None)

    assert output.engine == "tesseract" and output.text() == arabic
    assert [attempt["engine"] for attempt in debug["attempts"]] == ["paddleocr", "glm-ocr", "tesseract"]
    assert debug["requires_review"]
    assert "no embedded text to corroborate" in debug["review_reason"]


@pytest.mark.parametrize(("language", "scripts", "expected"), [
    ("ar", {"latin": 24, "arab": 0}, {"ara", "eng"}),
    ("ar", {"latin": 0, "arab": 35}, {"ara"}),
])
def test_arabic_tesseract_uses_english_pack_when_native_page_has_latin(
        tmp_path, monkeypatch, language, scripts, expected):
    settings = Settings(ocr_backend="automatic", ocr_language=language)
    router = OCRRouter(settings, tmp_path)
    router.arabic_packs = {"ara", "eng"}
    observed = {}

    def recognize(page, code, dpi, options, packs, **kwargs):
        observed.update(language=code, packs=set(packs))
        return [Line("قراءة English", (10, 10, 100, 30), conf=91)], {"langs": "+".join(sorted(packs))}

    monkeypatch.setattr("ocr.router.tesseract.ocr_page", recognize)
    with pymupdf.open() as pdf:
        result = router.recognise_arabic_tesseract(
            pdf.new_page(), 200, {"scripts": scripts, "appears_scanned": True})
    assert observed == {"language": "ar", "packs": expected}
    assert result.engine == "tesseract"

def test_slow_failed_glm_attempt_meets_document_circuit_threshold():
    failed = {"document_inference_attempted": True, "status": "rejected", "seconds": 196}
    assert should_open_glm_circuit("glm-ocr", failed, timeout_s=300)
    assert not should_open_glm_circuit("glm-ocr", {**failed, "seconds": 149}, timeout_s=300)
    assert not should_open_glm_circuit("glm-ocr", {**failed, "status": "accepted"}, timeout_s=300)
    assert not should_open_glm_circuit("glm-ocr", {**failed, "document_inference_attempted": False}, timeout_s=300)


def test_document_circuit_skips_later_glm_fallbacks(tmp_path, monkeypatch):
    settings = Settings(ocr_automatic_primary="paddleocr", ocr_automatic_secondary="glm-ocr",
                        ocr_automatic_tertiary="")
    router = OCRRouter(settings, tmp_path)
    monkeypatch.setattr("ocr.router.should_open_glm_circuit", lambda engine, *_: engine == "glm-ocr")
    monkeypatch.setattr(glm, "model_info", lambda _: {"ready": True})
    glm_calls = []
    def timeout(*args):
        glm_calls.append(1)
        raise RecognitionError("Ollama inference timed out.", status="timeout")
    monkeypatch.setattr(glm, "recognise", timeout)
    monkeypatch.setattr(paddle.PaddleOCR, "recognise", lambda self, page, language, dpi:
                        paddle.parse(page.number + 1, [["A measured pressure reading."], [.70],
                                    [[[10, 12], [240, 12], [240, 28], [10, 28]]]], 144, "latin-fixture"))

    source = tmp_path / "two-pages.pdf"
    with pymupdf.open() as created:
        created.new_page()
        created.new_page()
        created.save(source)
    with pymupdf.open(source) as pdf:
        first = pdf.load_page(0)
        second = pdf.load_page(1)
        result1, info1 = router.recognise(first, "en", 180, {}, lambda _: None)
        result2, info2 = router.recognise(second, "en", 180, {}, lambda _: None)

    assert result1.engine == result2.engine == "paddleocr"
    assert info1["attempts"][-1]["status"] == "timeout"
    assert info2["attempts"][-1]["status"] == "skipped"
    assert info2["requires_review"] and "earlier page" in info2["fallback_reason"]
    assert len(glm_calls) == 1


def test_metrics_exclude_test_and_replayed_executions():
    base = {"task": "page_ocr", "provider": "ollama", "ocr_engine": "glm-ocr", "executed": True,
            "validation": "passed", "model": "glm-ocr:q8_0", "duration_ms": 71,
            "request_status": "sent", "response_status": "received", "completed_at": "2026-01-01"}
    live = {**base, "execution_id": "real", "mode": "DOCUMENT_PROCESSING"}
    mocked = {**base, "execution_id": "mock", "mode": "MOCKED_TEST"}
    results = [{"execution_evidence": {"executions": [live, mocked]}},
               {"execution_evidence": {"executions": [live]}}]
    row = observed_runs(results)["glm-ocr"]
    assert row["requests"] == 1 and row["duration_ms"] == 71 and row["last_success"]["model"] == "glm-ocr:q8_0"
    historical = {**live, "execution_id": "historical-only", "historical": True}
    assert observed_runs([{"execution_evidence": {"executions": [historical]}}]) == {}
