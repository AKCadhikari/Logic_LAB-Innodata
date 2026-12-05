"""Page-by-page PaddleOCR with a bounded local CPU worker."""
from __future__ import annotations

import importlib.util
import math
import multiprocessing
import os
import sys
import time
from pathlib import Path
from importlib.metadata import PackageNotFoundError, version

from config.settings import Settings
from layout.model import Line
from ocr.engine import render_gray
from ocr.recognition import Recognition, RecognitionError
from utils.textutil import is_rtl
from utils import execution_audit as audit

LATIN = {"en", "fr", "de", "nl", "it", "cs", "sk"}
ARABIC_RECOGNIZER = "arabic_PP-OCRv5_mobile_rec"
RECOGNIZERS = {"ja": "PP-OCRv5_mobile_rec", "zh": "PP-OCRv5_mobile_rec",
               "ko": "korean_PP-OCRv5_mobile_rec", "ar": ARABIC_RECOGNIZER}
LANGUAGES = LATIN | RECOGNIZERS.keys()


def models(settings: Settings, language: str) -> tuple[Path, Path]:
    language = settings.paddle_ocr_lang or language
    root = Path(sys.prefix) / "ocr-models"
    name = "latin_PP-OCRv5_mobile_rec" if language in LATIN else RECOGNIZERS.get(language, "")
    if not name and not settings.paddle_rec_model_dir:
        raise RecognitionError("PaddleOCR has no configured recogniser for this language.", unavailable=True)
    return (Path(settings.paddle_det_model_dir or root / "PP-OCRv5_mobile_det"),
            Path(settings.paddle_rec_model_dir or root / name))


def readiness(settings: Settings, language: str = "en") -> dict:
    installed = bool(importlib.util.find_spec("paddle") and importlib.util.find_spec("paddleocr"))
    try:
        detector, recogniser = models(settings, language)
    except RecognitionError as error:
        return {"ready": False, "installed": installed, "model_available": False, "reason": str(error)}
    provisioned = all((folder / "inference.yml").is_file() for folder in (detector, recogniser))
    reason = ("Install PaddlePaddle CPU and PaddleOCR in this environment." if not installed else
              "PaddleOCR detector or recognition weights are not provisioned." if not provisioned else None)
    versions = {}
    for package in ("paddleocr", "paddlepaddle"):
        try:
            versions[package] = version(package)
        except PackageNotFoundError:
            continue
    return {"ready": reason is None, "installed": installed, "model_available": provisioned,
            "versions": versions,
            "reason": reason, "model": recogniser.name, "language": settings.paddle_ocr_lang or language}


def available_languages(settings: Settings) -> list[str]:
    from dataclasses import replace

    discovered = replace(settings, paddle_ocr_lang="")
    return [language for language in sorted(LANGUAGES) if readiness(discovered, language)["model_available"]]


def worker(connection, detector: Path, recogniser: Path, det_limit: int = 0) -> None:
    try:
        os.environ["PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK"] = "True"
        cache = Path(sys.prefix) / "ocr-models" / "paddle-cache"
        os.environ["PADDLE_PDX_CACHE_HOME"] = str(cache)
        os.environ["PADDLE_HOME"] = str(cache / "paddle")
        os.environ["MPLCONFIGDIR"] = str(cache / "matplotlib")
        cache.mkdir(parents=True, exist_ok=True)
        import cv2
        from paddleocr import PaddleOCR

        side_limit = det_limit or (1280 if recogniser.name == ARABIC_RECOGNIZER else 0)
        detection_options = ({"text_det_limit_side_len": side_limit, "text_det_limit_type": "max"}
                             if side_limit else {})
        ocr = PaddleOCR(device="cpu", use_doc_orientation_classify=False, use_doc_unwarping=False,
                        use_textline_orientation=False, enable_mkldnn=False, cpu_threads=2,
                        text_detection_model_name=detector.name, text_detection_model_dir=str(detector),
                        text_recognition_model_name=recogniser.name, text_recognition_model_dir=str(recogniser),
                        **detection_options)
        connection.send({"ready": True})
        while (image := connection.recv()) is not None:
            result = next(iter(ocr.predict(cv2.cvtColor(image, cv2.COLOR_GRAY2BGR))), {})
            fields = ("rec_texts", "rec_scores", "rec_polys")
            connection.send({"output": [list(result.get(field, [])) for field in fields]})
    except EOFError:
        pass
    except Exception as error:
        connection.send({"error": f"PaddleOCR failed to initialise or process the page ({type(error).__name__})."})
    finally:
        connection.close()


class PaddleOCR:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.process = None
        self.connection = None
        self.weights = None

    def close(self) -> None:
        if self.connection is not None:
            self.connection.close()
            self.connection = None
        if self.process is not None:
            if self.process.is_alive():
                self.process.terminate()
            self.process.join(timeout=2)
            if self.process.is_alive():
                self.process.kill()
                self.process.join(timeout=2)
            self.process.close()
            self.process = None

    def recognise(self, page, language: str, dpi: int, status_update=None) -> Recognition:
        status = readiness(self.settings, language)
        if not status["ready"]:
            raise RecognitionError(status["reason"], unavailable=True)
        weights = models(self.settings, language)
        deadline = time.monotonic() + max(1, self.settings.paddle_ocr_timeout_s)
        load_seconds = 0.0
        if self.process is None or self.weights != weights:
            if status_update:
                status_update("loading")
            self.close()
            context = multiprocessing.get_context("spawn")
            self.connection, child = context.Pipe()
            load_start = time.monotonic()
            self.process = context.Process(target=worker, args=(child, *weights, self.settings.paddle_ocr_det_limit),
                                           daemon=True)
            try:
                self.process.start()
            finally:
                child.close()
            self.weights = weights
            self._receive(deadline)
            load_seconds = time.monotonic() - load_start
        arabic_model = status["model"] == ARABIC_RECOGNIZER
        if arabic_model:
            # Keep detail in the line crops while bounding the full-page raster.
            max_dpi = int(72 * math.sqrt(24_000_000 / page.rect.get_area()))
        else:
            max_dpi = int(1800 * 72 / max(page.rect.width, page.rect.height))
        effective_dpi = min(dpi, max(1, max_dpi))
        prepared = None
        if self.settings.ocr_preprocessing == "original":
            image = render_gray(page, effective_dpi)
        else:
            from ocr.preprocessing import prepare

            prepared = prepare(page, dpi, self.settings, language=language,
                               max_edge=None if arabic_model else 1800)
            image = prepared.pixels
            effective_dpi = prepared.scale * 72
        number = page.number + 1
        preprocessing = prepared.details if prepared else None
        with audit.execution("page_ocr", "paddleocr", status["model"], page=number, language=language,
                             input_type="rendered_grayscale_pixels", input_sha256=audit.digest(image.tobytes()),
                             input_reference=f"pdf/page/{number}/render", image_shape=list(image.shape),
                             runtime_versions=status.get("versions", {}), preprocessing=preprocessing,
                             worker_load_seconds=round(load_seconds, 3)) as event:
            worker_process = None
            before = None
            if event:
                import psutil
                try:
                    worker_process = psutil.Process(self.process.pid)
                    clocks = worker_process.cpu_times()
                    before = clocks.user + clocks.system
                except psutil.Error:
                    pass
                event["request_status"] = "sent"
            if status_update:
                status_update("requesting")
            inference_start = time.monotonic()
            self.connection.send(image)
            payload = self._receive(deadline)
            inference_seconds = time.monotonic() - inference_start
            audit.response(event, payload, executed=True)
            if event and worker_process:
                try:
                    event["worker_rss_bytes"] = worker_process.memory_info().rss
                    if before is not None:
                        clocks = worker_process.cpu_times()
                        event["worker_cpu_seconds"] = round(max(0, clocks.user + clocks.system - before), 3)
                except psutil.Error:
                    pass
            result = parse(number, payload["output"], effective_dpi, status["model"],
                           point=prepared.display_point if prepared else None)
            result.raw.update(worker_load_seconds=round(load_seconds, 3), inference_seconds=round(inference_seconds, 3))
            if preprocessing is not None:
                result.raw["preprocessing"] = preprocessing
            if (arabic_model or prepared) and page.rotation:
                result.raw["coordinate_space"] = "rendered-page-points"
            if event:
                result.execution_ids.append(event["execution_id"])
        return result

    def _receive(self, deadline: float) -> dict:
        if not self.connection.poll(max(0, deadline - time.monotonic())):
            self.close()
            raise RecognitionError("PaddleOCR timed out.", status="timeout")
        try:
            payload = self.connection.recv()
        except EOFError as error:
            self.close()
            raise RecognitionError("The PaddleOCR worker stopped unexpectedly.") from error
        if "error" in payload:
            self.close()
            raise RecognitionError(payload["error"])
        return payload


def parse(page: int, output: list, dpi: float, model: str, *, point=None) -> Recognition:
    result = Recognition(page, "paddleocr", raw={"model": model, "dpi": dpi, "regions": []})
    texts, scores, polygons = output
    if not (len(texts) == len(scores) == len(polygons)):
        result.issues.append("PaddleOCR returned mismatched text, confidence and region counts.")
        return result
    scale = 72 / dpi
    for text, score, polygon in zip(texts, scores, polygons):
        if not isinstance(text, str) or not text.strip():
            continue
        coordinates = [[float(x), float(y)] for x, y in polygon]
        if len(coordinates) < 3:
            result.issues.append("PaddleOCR returned an invalid region.")
            continue
        points = [point(x, y) if point else (x * scale, y * scale) for x, y in coordinates]
        x, y = zip(*points)
        box = (min(x), min(y), max(x), max(y))
        confidence = float(score) * 100
        result.raw["regions"].append({"text": text, "bbox": box, "confidence": confidence})
        result.lines.append(Line(text, box, size=max(1, (box[3] - box[1]) * 0.8),
                                 source="ocr", conf=confidence, rtl=is_rtl(text)))
    if result.lines:
        result.confidence = sum(line.conf for line in result.lines) / len(result.lines)
    return result
