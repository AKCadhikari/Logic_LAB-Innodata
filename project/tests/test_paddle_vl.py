import json

import pymupdf
import pytest

from config.settings import Settings
from ocr import glm, paddle, paddle_vl
from ocr.recognition import RecognitionError
from ocr.router import OCRRouter


def test_native_pipeline_is_not_ready_without_model_assets(tmp_path, monkeypatch):
    monkeypatch.setattr(paddle_vl, "cache_root", lambda: tmp_path)
    info = paddle_vl.model_info(Settings())
    assert info["runtime_installed"]
    assert not info["installed"] and not info["ready"]
    assert "model weights are missing" in info["reason"]


def test_native_document_blocks_are_consumed_with_model_provenance(monkeypatch):
    settings = Settings()
    data = {"parsing_res_list": [
        {"block_label": "text", "block_content": "Known inspection number 42.", "block_bbox": [10, 20, 300, 55]},
        {"block_label": "paragraph_title", "block_content": "Invoice total", "block_bbox": [10, 70, 300, 110]},
    ]}
    def predict(_pix, _settings):
        return data
    monkeypatch.setattr(paddle_vl, "_predict_with_deadline", predict)
    with pymupdf.open() as pdf:
        result = paddle_vl.recognise(pdf.new_page(), 175, settings)
    assert result.text() == "Known inspection number 42.\nInvoice total"
    assert result.engine == result.blocks[0].ocr_engine == "paddleocr-vl"
    assert result.blocks[1].tag == "h2"
    assert result.blocks[0].bbox is not None
    assert result.raw["model"] == "PaddleOCR-VL-0.9B"
    assert result.raw["pipeline_version"] == "v1"


def test_native_pipeline_timeout_is_reported_as_timeout(tmp_path, monkeypatch):
    class HangingWorker:
        pid = 999999
        returncode = None

        def __init__(self, *args, **kwargs):
            pass

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = -15

        def wait(self, timeout=None):
            return self.returncode

        def kill(self):
            self.returncode = -9

    monkeypatch.setattr(paddle_vl.subprocess, "Popen", HangingWorker)
    with pymupdf.open() as pdf:
        with pytest.raises(RecognitionError) as failure:
            paddle_vl.recognise(pdf.new_page(), 175, Settings(paddle_vl_timeout_s=1))
    assert getattr(failure.value, "status", None) == "timeout"
    assert "worker_start" in str(failure.value)


def test_strict_native_mode_stops_when_runtime_is_not_ready(tmp_path, monkeypatch):
    settings = Settings(ocr_backend="paddleocr-vl")
    reason = "PaddleOCR-VL v1 model weights are missing."
    monkeypatch.setattr(paddle_vl, "model_info", lambda _: {"ready": False, "installed": False, "reason": reason})
    monkeypatch.setattr(paddle_vl, "recognise", lambda *_: (_ for _ in ()).throw(AssertionError("unready adapter was called")))
    router = OCRRouter(settings, tmp_path)
    with pymupdf.open() as pdf:
        result, info = router.recognise(pdf.new_page(), "en", 175, {}, lambda _: None)
    assert result is None and info["requires_review"]
    assert [attempt["engine"] for attempt in info["attempts"]] == ["paddleocr-vl"]
    assert reason in info["attempts"][0]["issues"][0]


def test_automatic_fallback_preserves_native_unavailable_reason(tmp_path, monkeypatch):
    settings = Settings()
    monkeypatch.setattr(glm, "model_info", lambda _: {"ready": False, "reason": "Ollama is unavailable."})
    monkeypatch.setattr(paddle_vl, "model_info", lambda _: {"ready": False, "reason": "PaddleX v1 assets are missing."})

    def recognise(*_):
        return paddle.parse(1, [["The pressure remained stable."], [.97],
                                [[[5, 10], [200, 10], [200, 25], [5, 25]]]], 144, "local-rec")

    monkeypatch.setattr(paddle.PaddleOCR, "recognise", recognise)
    router, events = OCRRouter(settings, tmp_path), []
    with pymupdf.open() as pdf:
        result, info = router.recognise(pdf.new_page(), "en", 175, {}, lambda _: None, event=events.append)
    assert result.engine == "paddleocr" and info["selected_engine"] == "automatic"
    assert [attempt["engine"] for attempt in info["attempts"]] == ["glm-ocr", "paddleocr-vl", "paddleocr"]
    assert "PaddleX v1 assets are missing" in info["fallback_reason"]
    assert [item["engine"] for item in events if item["status"] == "switching"] == ["paddleocr-vl", "paddleocr"]
