from types import SimpleNamespace

import fitz

from config.settings import Settings
from layout.model import Block
from ocr import pp_structure_v3
from ocr.recognition import Recognition, RecognitionError
from ocr.router import OCRRouter


def test_targeted_recovery_configuration_is_validated():
    cfg = Settings.load(pp_structure_max_pages_per_document=-1, pp_structure_render_dpi=800,
                        pp_structure_min_confidence="invalid", pp_structure_min_agreement=3)
    assert cfg.pp_structure_max_pages_per_document == 0
    assert cfg.pp_structure_render_dpi == 300
    assert cfg.pp_structure_min_confidence == 92.0
    assert cfg.pp_structure_min_agreement == 1.0


def _result(text, engine, confidence=None):
    return Recognition(1, engine, blocks=[Block("p", text, kind="body", source="ocr", ocr_engine=engine)],
                       confidence=confidence, raw={"model": engine, "recognition_line_count": 1})


def test_parse_result_keeps_layout_geometry_and_recognition_confidence():
    data = {
        "parsing_res_list": [
            {"block_label": "paragraph_title", "block_content": "Page running title", "block_bbox": [10, 10, 190, 30], "block_order": 1},
            {"block_label": "text", "block_content": "A verified result is 42 percent.", "block_bbox": [20, 80, 300, 130], "block_order": 2},
        ],
        "overall_ocr_res": {
            "rec_texts": ["A verified result is 42 percent."], "rec_scores": [.995],
            "rec_polys": [[[22, 84], [294, 84], [294, 108], [22, 108]]],
        },
    }
    result = pp_structure_v3.parse_result(1, data, .5, .5, 360, Settings())
    assert result.confidence == 99.5
    assert len(result.blocks) == 2
    assert result.blocks[0].tag == "header"
    assert result.blocks[1].bbox == (11, 42, 147, 54)
    assert result.blocks[1].conf == 99.5
    assert result.blocks[1].line_boxes == [(11, 42, 147, 54)]


def test_algorithm_layout_keeps_paragraphs_and_uses_each_lines_geometry():
    data = {
        "parsing_res_list": [{
            "block_label": "algorithm", "block_content": "Initialize values\n\nReturn result",
            "block_bbox": [10, 10, 190, 150], "block_order": 1,
        }],
        "overall_ocr_res": {
            "rec_texts": ["Initialize values", "Return result"],
            "rec_scores": [.98, .96],
            "rec_boxes": [[20, 20, 150, 40], [25, 110, 140, 130]],
        },
    }
    result = pp_structure_v3.parse_result(1, data, .5, .5, 360, Settings())
    assert [block.text for block in result.blocks] == ["Initialize values", "Return result"]
    assert result.blocks[0].bbox == (10, 10, 75, 20)
    assert result.blocks[1].bbox == (12.5, 55, 70, 65)
    assert result.blocks[0].bbox != result.blocks[1].bbox
    assert all(block.source_reference["line_text_match"] == 1.0 for block in result.blocks)


def test_pp_layout_preserves_uncaptioned_figure_region_for_asset_cropping():
    data = {
        "parsing_res_list": [{
            "block_label": "figure", "block_content": "", "block_bbox": [20, 40, 180, 140],
            "block_order": 1,
        }],
        "overall_ocr_res": {"rec_texts": [], "rec_scores": [], "rec_boxes": []},
    }
    result = pp_structure_v3.parse_result(1, data, .5, .5, 360, Settings())
    assert len(result.blocks) == 1
    assert result.blocks[0].tag == "figure"
    assert result.blocks[0].kind == "figure"
    assert result.blocks[0].bbox == (10, 20, 90, 70)
    assert result.blocks[0].alt == "Figure"


def test_targeted_pp_recovery_selects_only_confident_agreeing_numeric_candidate(tmp_path, monkeypatch):
    settings = Settings(ocr_backend="automatic", pp_structure_v3_enabled=True)
    router = OCRRouter(settings, tmp_path)
    current = _result("The final value equals 42 percent.", "glm-ocr")
    candidate = _result("The final value equals 42 percent", pp_structure_v3.ENGINE, 99.1)
    monkeypatch.setattr(pp_structure_v3, "model_info", lambda _settings: {"ready": True, "artifacts": {}})
    monkeypatch.setattr(pp_structure_v3, "recognise", lambda *_args: candidate)
    monkeypatch.setattr(router.paddle, "close", lambda: None)
    monkeypatch.setattr("ocr.router.ollama.release_models", lambda *_args, **_kwargs: [])
    document = fitz.open()
    page = document.new_page()
    recovered, info = router._targeted_pp_recovery(
        page, "en", 200, {"health": "corrupt", "native_chars": 0}, current,
        {"attempts": [{"engine": "glm-ocr", "status": "accepted"}], "requires_review": False})
    assert recovered is candidate
    assert recovered.engine == pp_structure_v3.ENGINE
    assert info["pp_structure_v3"]["selected"] is True
    assert info["pp_structure_v3"]["numeric_tokens_agree"] is True
    document.close()


def test_targeted_pp_conflicting_numbers_stay_with_review(tmp_path, monkeypatch):
    settings = Settings(ocr_backend="automatic", pp_structure_v3_enabled=True)
    router = OCRRouter(settings, tmp_path)
    current = _result("The final value equals 42 percent.", "glm-ocr")
    candidate = _result("The final value equals 43 percent", pp_structure_v3.ENGINE, 99.1)
    monkeypatch.setattr(pp_structure_v3, "model_info", lambda _settings: {"ready": True, "artifacts": {}})
    monkeypatch.setattr(pp_structure_v3, "recognise", lambda *_args: candidate)
    monkeypatch.setattr(router.paddle, "close", lambda: None)
    monkeypatch.setattr("ocr.router.ollama.release_models", lambda *_args, **_kwargs: [])
    document = fitz.open()
    page = document.new_page()
    selected, info = router._targeted_pp_recovery(
        page, "en", 200, {"health": "corrupt", "native_chars": 0}, current,
        {"attempts": [], "requires_review": False})
    assert selected is current
    assert info["requires_review"] is True
    assert info["pp_structure_v3"]["numeric_tokens_agree"] is False
    document.close()


def test_pp_timeout_opens_document_local_circuit(tmp_path, monkeypatch):
    settings = Settings(ocr_backend="automatic", pp_structure_v3_enabled=True)
    router = OCRRouter(settings, tmp_path)
    current = _result("A supported source passage.", "glm-ocr")
    monkeypatch.setattr(pp_structure_v3, "model_info", lambda _settings: {"ready": True, "artifacts": {}})
    calls = []

    def timeout(*_args):
        calls.append(1)
        raise RecognitionError("PP-StructureV3 page deadline expired.", status="timeout")

    monkeypatch.setattr(pp_structure_v3, "recognise", timeout)
    monkeypatch.setattr(router.paddle, "close", lambda: None)
    monkeypatch.setattr("ocr.router.ollama.release_models", lambda *_args, **_kwargs: [])
    document = fitz.open()
    page = document.new_page()
    diagnostics = {"health": "corrupt", "native_chars": 0}
    first, info = router._targeted_pp_recovery(
        page, "en", 200, diagnostics, current, {"attempts": [], "requires_review": False})
    second, second_info = router._targeted_pp_recovery(
        page, "en", 200, diagnostics, current, {"attempts": [], "requires_review": False})
    assert first is current and second is current
    assert info["attempts"][-1]["document_circuit_opened"] is True
    assert second_info["attempts"][-1]["status"] == "skipped_document_circuit_open"
    assert router.pp_circuit_open and len(calls) == 1
    document.close()
