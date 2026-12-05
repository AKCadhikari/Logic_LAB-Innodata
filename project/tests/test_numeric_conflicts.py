from ocr.automatic import suitable_for_tesseract, try_tesseract
from quality.numeric_conflicts import numeric_conflicts
from xml_engine.completeness import numeric_values


def test_numeric_conflict_is_detected_in_matching_local_context():
    left = "The carefully reviewed laboratory report records exactly 120 samples."
    right = "The carefully reviewed laboratory report records exactly 170 samples."
    assert numeric_conflicts(left, right)


def test_reordered_page_text_and_equal_values_do_not_create_numeric_conflict():
    left = "Page 1 lists 10 items. Page 2 lists 20 items."
    reordered = "Page 2 lists 20 items. Page 1 lists 10 items."
    assert numeric_conflicts(left, reordered) == []
    assert numeric_conflicts("Annual report 2024 records 71 units.",
                             "Annual report 2024 records 71 units.") == []


def test_same_context_numeric_conflict_is_language_independent():
    left = "El informe anual registra exactamente 120 muestras."
    right = "El informe anual registra exactamente 170 muestras."
    assert numeric_conflicts(left, right)


def test_missing_value_is_reported_when_sentence_context_aligns():
    assert numeric_conflicts("The annual report records 120 samples.",
                             "The annual report records samples.")


def test_page_figure_and_decimal_formatting_differences_are_not_conflicts():
    left = "Page 1: Figure 2 reports a coefficient of 1.20."
    right = "Page 3: Figure 5 reports a coefficient of 1,2."
    assert numeric_conflicts(left, right) == []
    assert numeric_conflicts("Equation 1 gives x = 5.0.", "Equation 2 gives x = 5.00.") == []
    assert numeric_conflicts("The formula is x² = 4.", "The formula is x2 = 4.") == []


def test_dates_percentages_measurements_and_scientific_values_are_compared():
    assert numeric_conflicts("The sample was collected on 2024-03-02.",
                             "The sample was collected on 2024-03-03.")
    assert numeric_conflicts("The measured rate was 12.5% in each cohort.",
                             "The measured rate was 13.5% in each cohort.")
    assert numeric_conflicts("The measured length was 12 mm in each cohort.",
                             "The measured length was 13 mm in each cohort.")
    assert numeric_conflicts("The value was 1.2e-3 in the report.",
                             "The value was 1.3e-3 in the report.")
    assert numeric_conflicts("The measure was 1,234 units in each cohort.",
                             "The measure was 1.234 units in each cohort.")
    assert numeric_conflicts("The value was 1.2 \u00d7 10\u207b\u00b3 in the report.",
                             "The value was 1.2e-3 in the report.") == []


def test_numeric_inventory_does_not_join_a_page_number_to_the_next_word():
    assert numeric_values("ACADEME | SPRING 2021 | 15\nstarved") == {"2021": 1, "15": 1}
    assert numeric_values("The delay was 15s.") == {"15s": 1}
    assert numeric_values("DOI csd.21847Development") == {}


def test_arabic_indic_decimal_and_percent_values_normalize_without_losing_scale():
    arabic_value = "\u0661\u0662\u066b\u0665\u066a"
    assert numeric_values(arabic_value) == numeric_values("12.5%")
    assert numeric_conflicts(f"The measured rate was {arabic_value} in each cohort.",
                             "The measured rate was 13.5% in each cohort.")


def test_arabic_visual_variants_match_source_without_changing_exported_text():
    from utils.textutil import match_normalize
    from rapidfuzz.fuzz import ratio

    pdf_text = "\u0627\u0644\u0645\u0648\u0635\u0644\u060c \u0627\u0644\u0639\u0631\u0627\u0642"
    slide_text = "\u0627\u0644\u0640\u0645\u0648\u0635\u0644\u060c \u0627\u0644\u0639\u0631\u0627\u0642" + chr(0x200F)
    assert ratio(match_normalize(pdf_text), match_normalize(slide_text)) == 100
    assert slide_text != match_normalize(slide_text)


def test_numeric_parser_is_shared_with_pptx_correction_context():
    from powerpoint.amend import NUMBER_TOKEN, numeric_context_signature

    original = "The cohort rate was 12.5% on 2024-03-02 at 1.2 x 10-3 mg/L."
    source = "The cohort rate was 12.5% on 2024-03-03 at 1.2 x 10-3 mg/L."
    assert len(list(NUMBER_TOKEN.finditer(original))) == 3
    assert numeric_context_signature(original)[0] == numeric_context_signature(source)[0]
    assert numeric_context_signature(original)[1] != numeric_context_signature(source)[1]


def test_arabic_alignment_uses_visual_variants_for_matching_but_keeps_source_spelling():
    from collections import Counter
    from comparison.differ import align_correct

    source = ("\u062a\u0633\u062c\u0644 \u0627\u0644\u062f\u0631\u0627\u0633\u0629 \u0642\u064a\u0645\u0629 12.5% "
              "\u0641\u064a \u0627\u0644\u0645\u0648\u0635\u0644 \u0628\u0639\u062f \u0645\u0631\u0627\u062c\u0639\u0629 "
              "\u0627\u0644\u0642\u064a\u0627\u0633\u0627\u062a \u0645\u0646 \u0641\u0631\u064a\u0642 "
              "\u0627\u0644\u0639\u0645\u0644 \u0648\u062a\u062d\u0644\u064a\u0644 \u0627\u0644\u0646\u062a\u0627\u0626\u062c")
    slide = ("\u062a\u0633\u062c\u0644 \u0627\u0644\u062f\u0631\u0627\u0633\u0629 \u0642\u064a\u0645\u0629 13.5% "
             "\u0641\u064a \u0627\u0644\u0640\u0645\u0648\u0635\u0644 \u0628\u0639\u062f \u0645\u0631\u0627\u062c\u0639\u0629 "
             "\u0627\u0644\u0642\u064a\u0627\u0633\u0627\u062a \u0645\u0646 \u0641\u0631\u064a\u0642 "
             "\u0627\u0644\u0639\u0645\u0644 \u0648\u062a\u062d\u0644\u064a\u0644 \u0627\u0644\u0646\u062a\u0627\u0626\u062c")
    result = align_correct(slide, source, Counter(), trusted_native=True)
    assert result.mode == "high"
    assert result.new_text == slide.replace("13.5%", "12.5%")
    assert any(edit["type"] == "number_error" and edit["applied"] for edit in result.edits)


def test_automatic_tesseract_requires_known_simple_layout_and_latin_pack(settings):
    diag = {"appears_scanned": False, "health": "corrupt", "image_coverage": 0.0,
            "native_language": {"script": "latin"}}
    layout = {"status": "completed", "detections": [{"class_name": "text"}, {"class_name": "title"}]}
    assert suitable_for_tesseract("en", diag, layout, {"eng"}, settings)
    assert not suitable_for_tesseract("ar", diag, layout, {"ara"}, settings)
    assert not suitable_for_tesseract("en", diag,
                                     {"status": "completed", "detections": [{"class_name": "equation"}]},
                                     {"eng"}, settings)
    assert not suitable_for_tesseract("en", diag, {"status": "failed", "detections": []}, {"eng"}, settings)
    assert not suitable_for_tesseract("en", {**diag, "appears_scanned": True}, layout, {"eng"}, settings)
    assert not suitable_for_tesseract("en", {**diag, "mixed_content": True}, layout, {"eng"}, settings)


def test_automatic_tesseract_can_select_script_matched_korean_candidate_with_review(settings, monkeypatch):
    from layout.model import Line
    from ocr import automatic

    diag = {"health": "suspicious", "appears_scanned": False, "mixed_content": False,
            "image_coverage": .1, "native_unmapped_characters": 1, "native_decoding_risk": True,
            "native_chars": 140, "native_language": {"script": "hangul"}, "scripts": {"hangul": 136}}
    layout = {"status": "completed", "detections": [{"class_name": "text"}]}
    assert suitable_for_tesseract("ko", diag, layout, {"kor", "eng"}, settings)
    monkeypatch.setattr(automatic.tesseract, "ocr_page", lambda *_args, **_kwargs:
                        ([Line("이 문서는 정확합니다.", (10, 10, 170, 35), conf=99)], {"langs": "kor+eng"}))
    result, attempt = automatic.try_tesseract(
        type("Page", (), {"number": 0})(), "ko", 200, diag, layout, settings, {"kor", "eng"},
        native_text="이 문서는 일부 글자가 누락되었습니다.")
    assert result is not None and attempt["status"] == "accepted"
    assert attempt["info"]["requires_review"]
    assert "source verification" in attempt["info"]["review_reason"]


def test_automatic_tesseract_rejects_structured_reference_layouts(settings):
    diag = {"appears_scanned": False, "health": "corrupt", "image_coverage": 0.0,
            "native_language": {"script": "latin"}}
    single_column = {"status": "completed", "detections": [
        {"class_name": "ref_text", "bbox": [30, 50, 520, 90]},
        {"class_name": "ref_text", "bbox": [30, 100, 520, 140]},
    ]}
    two_columns = {"status": "completed", "detections": [
        {"class_name": "ref_text", "bbox": [30, 50, 230, 90]},
        {"class_name": "ref_text", "bbox": [300, 50, 520, 90]},
    ]}
    assert not suitable_for_tesseract("en", diag, single_column, {"eng"}, settings)
    assert not suitable_for_tesseract("en", diag, two_columns, {"eng"}, settings)


def test_high_confidence_threshold_rejects_confident_but_unverified_ocr(settings, audit, monkeypatch):
    from layout.model import Line
    from ocr import automatic

    diag = {"page": 1, "health": "corrupt", "native_chars": 200,
            "native_unmapped_characters": 0, "native_decoding_risk": False,
            "image_coverage": 0.0, "appears_scanned": False,
            "native_language": {"script": "latin"}}
    settings.ocr_automatic_tesseract_min_confidence = 98.0
    layout = {"status": "completed", "detections": [{"class_name": "text"}]}
    text = "Smith and Jones. 2020. A reference article on a relevant topic with reliable findings."
    lines = [Line(text=text, bbox=(10, i * 20, 500, i * 20 + 16), conf=(60 if i < 3 else 96))
             for i in range(20)]
    monkeypatch.setattr(automatic.tesseract, "ocr_page", lambda *args, **kwargs: (lines, {"langs": "eng"}))

    class Page:
        number = 0

    result, attempt = try_tesseract(Page(), "en", 200, diag, layout, settings, {"eng"})
    assert result is None
    assert attempt["status"] == "rejected"
    assert attempt["low_confidence_line_ratio"] == 0.15
    assert any("below the automatic routing threshold" in issue for issue in attempt["issues"])


def test_low_confidence_tesseract_candidate_is_rejected_for_ai_fallback(settings, monkeypatch):
    from layout.model import Line
    from ocr import automatic

    settings.ocr_automatic_tesseract_min_confidence = 90
    diag = {"page": 1, "health": "corrupt", "native_chars": 200,
            "native_unmapped_characters": 0, "native_decoding_risk": False,
            "image_coverage": 0.0, "appears_scanned": False,
            "native_language": {"script": "latin"}}
    layout = {"status": "completed", "detections": [{"class_name": "text"}]}
    monkeypatch.setattr(automatic.tesseract, "ocr_page", lambda *args, **kwargs:
                        ([Line(text="The report records 120 samples with careful review.",
                               bbox=(10, 10, 200, 30), conf=60)], {"langs": "eng"}))

    class Page:
        number = 0

    result, attempt = try_tesseract(Page(), "en", 200, diag, layout, settings, {"eng"})
    assert result is None
    assert attempt["status"] == "rejected"
    assert attempt["confidence"] == 60
    assert any("below the automatic routing threshold" in issue for issue in attempt["issues"])


def test_rejected_local_candidate_falls_back_to_configured_ai_route(tmp_path, settings, audit, monkeypatch):
    import pymupdf
    from agents import orchestrator
    from layout.model import Block
    from ocr.recognition import Recognition

    settings.doclayout_enabled = False
    settings.docling_enabled = False
    settings.ocr_backend = "automatic"
    settings.ocr_automatic_tesseract_enabled = True
    source = tmp_path / "fallback.pdf"
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((60, 80), "A general document sentence with a number 120.")
        pdf.save(source)

    diagnostic = {"page": 1, "width": 595, "height": 842, "rotation": 0,
                  "native_chars": 80, "health": "corrupt", "decision": "ocr", "ocr_required": True,
                  "native_unmapped_characters": 0, "native_decoding_risk": False,
                  "image_coverage": 0, "native_language": {"script": "latin"},
                  "scripts": {"latin": 20}, "lang_hint": "en", "reasons": []}
    monkeypatch.setattr(orchestrator, "analyze_page", lambda *_: dict(diagnostic))
    monkeypatch.setattr(orchestrator, "detect_layout", lambda *_, **__: [
        {"status": "completed", "detections": [{"id": "test-text", "class_name": "text",
                                                   "bbox": [0, 0, 10, 10], "confidence": 0.5}]}
    ])
    monkeypatch.setattr(orchestrator, "try_tesseract", lambda *_, **__: (
        None, {"engine": "tesseract", "status": "rejected", "issues": ["low confidence"],
              "seconds": 0.1, "confidence": 60, "execution_ids": []}
    ))

    class Router:
        calls = 0

        def __init__(self, *_):
            pass

        def recover_unmapped_text(self, *_):
            return None

        def recognise(self, *_args, **_kwargs):
            self.calls += 1
            return Recognition(1, "glm-ocr", blocks=[Block("p", "The verified AI fallback result.")]), {
                "engine": "glm-ocr", "status": "accepted", "attempts": [],
                "requires_review": False, "confidence": 95,
            }

        def close(self):
            pass

    monkeypatch.setattr(orchestrator, "OCRRouter", Router)
    report = orchestrator.process_pdf(source, settings, tmp_path / "out", tmp_path / "run", audit)
    page_result = report["page_log"][0]
    assert page_result["ocr"]["engine"] == "glm-ocr"
    assert [item["engine"] for item in page_result["ocr"]["attempts"]] == ["tesseract"]
    assert "low confidence" in page_result["ocr"]["attempts"][0]["issues"]
