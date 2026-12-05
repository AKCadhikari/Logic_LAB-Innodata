"""Regressions for opt-in raster preprocessing and draft-only crop recovery."""
from dataclasses import replace

import cv2
import numpy as np
import pymupdf
import pytest

from config.settings import Settings
from layout.model import Block, Line
from ocr import glm, layout_recovery, preprocessing
from ocr.quality import layout_review_findings
from ocr.recognition import Recognition
from ocr.router import OCRRouter


def test_auto_preserves_native_digital_pixels():
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((48, 65), "A reliable digital source with embedded text.", fontsize=12)
        rendered = preprocessing.prepare(page, 200, Settings(ocr_preprocessing="auto"), max_edge=900)
        assert rendered.details["profile"] == "digital"
        assert rendered.details["operations"] == []
        assert rendered.pixels is rendered.original
        assert max(rendered.pixels.shape) <= 900


def test_lost_character_edges_are_detected():
    image = np.full((120, 300), 255, np.uint8)
    cv2.putText(image, "260 kPa", (24, 63), cv2.FONT_HERSHEY_SIMPLEX, 1, 0, 2)
    retained, _ = preprocessing.protected_detail(image, np.full_like(image, 255))
    assert retained == 0
    assert preprocessing.protected_detail(image, image) == (1, 1)


def test_rotated_page_crop_recovers_original_display_coordinates():
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=300, height=200)
        page.insert_text((52, 59), "Source crop.")
        page.set_rotation(90)
        region = (40, 40, 151, 80)
        display = pymupdf.Rect(region) * page.rotation_matrix
        image = preprocessing.prepare(page, 180, Settings(ocr_preprocessing="small-text"), region=region)
        assert image.display_point(0, 0) == pytest.approx((display.x0, display.y0), abs=1 / image.scale)
        assert image.display_point(image.pixels.shape[1], image.pixels.shape[0]) == pytest.approx(
            (display.x1, display.y1), abs=1 / image.scale)


def test_orientation_expands_and_keeps_inverse_mapping(monkeypatch):
    monkeypatch.setattr(preprocessing, "detect_orientation", lambda *_: (90, "Latin", 15))
    monkeypatch.setattr(preprocessing, "estimate_skew", lambda *_: 0)
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=200, height=90)
        page.insert_text((30, 40), "Recognize text.")
        settings = Settings(ocr_preprocessing="scan", ocr_preprocess_orientation=True)
        image = preprocessing.prepare(page, 144, settings)
        assert image.details["operations"][-1] == "orientation"
        assert image.pixels.shape == image.original.shape[::-1]
        assert np.array_equal(image.pixels, cv2.rotate(image.original, cv2.ROTATE_90_CLOCKWISE))
        assert image.display_point(image.pixels.shape[1], 0) == pytest.approx((0, 0))


def region(name="text", bounds=(15, 30, 300, 80), identifier="p1-r1"):
    return {"id": identifier, "class_name": name, "bbox": bounds, "confidence": .95}


def test_layout_region_selection_deduplicates_and_protects_composite_pages():
    settings = Settings(glm_ocr_layout_recovery=True)
    layout = {"status": "completed", "detections": [region(), region(identifier="p1-r2")]}
    assert layout_recovery.single_region(layout, settings)["id"] == "p1-r1"
    assert layout_recovery.single_region(layout, replace(settings, glm_ocr_layout_recovery=False)) is None
    layout["detections"].append(region("table", (30, 90, 275, 150)))
    assert layout_recovery.single_region(layout, settings) is None


def test_crop_recovery_stays_review_required(monkeypatch, tmp_path):
    monkeypatch.setattr(glm, "model_info", lambda _: {"ready": True})
    monkeypatch.setattr(glm, "recognise", lambda *_, **__: Recognition(1, "glm-ocr"))
    source_text = "The verified serial is A-326."
    cropped = Recognition(1, "glm-ocr", blocks=[Block("p", source_text)], execution_ids=["crop"])
    monkeypatch.setattr(glm, "recognise_image", lambda *_, **__: cropped)
    settings = Settings(ocr_backend="glm-ocr", glm_ocr_layout_recovery=True)
    router = OCRRouter(settings, tmp_path)
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        result, info = router.recognise(
            page, "en", 200, {"appears_scanned": True, "health": "absent"}, lambda _: None,
            layout={"status": "completed", "detections": [region()]})
    assert result.text() == source_text
    assert result.blocks[0].source_reference["geometry_precision"] == "layout-region"
    assert info["requires_review"]
    assert info["attempts"][0]["layout_corroboration"]["status"] == "selected_for_review"


def test_isolated_table_uses_table_prompt_and_keeps_cells_for_review(monkeypatch, tmp_path):
    monkeypatch.setattr(glm, "model_info", lambda _: {"ready": True})
    monkeypatch.setattr(glm, "recognise", lambda *_, **__: Recognition(1, "glm-ocr", blocks=[Block("p", "Text only")]))

    def recognize_image(_, number, _settings, mode, **_options):
        assert mode == "table"
        return Recognition(number, "glm-ocr", blocks=[glm.table_block("<table><tr><td>A</td><td>260</td></tr></table>")])

    monkeypatch.setattr(glm, "recognise_image", recognize_image)
    settings = Settings(ocr_backend="glm-ocr", glm_ocr_layout_recovery=True)
    with pymupdf.open() as pdf:
        result, info = OCRRouter(settings, tmp_path).recognise(
            pdf.new_page(), "en", 200, {"appears_scanned": True, "health": "absent"}, lambda _: None,
            layout={"status": "completed", "detections": [region("table")]})
    assert info["requires_review"]
    assert [cell.text for cell in result.blocks[0].cells] == ["A", "260"]


def test_layout_review_reports_duplicate_geometry_and_missing_structure():
    line = Line("Repeated", (20, 40, 200, 60))
    result = Recognition(1, "paddleocr", lines=[line, line])
    findings = layout_review_findings(
        result, [region("table"), region("equation"), region("text", (20, 100, 200, 140))], scanned=True)
    assert len(findings) == 4
