"""Page-by-page PaddleOCR with a bounded local CPU worker."""
from __future__ import annotations

import importlib.util
import ipaddress
import math
import multiprocessing
import os
import socket
import sys
import time
import unicodedata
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
ARABIC_DETECTOR = "PP-OCRv5_mobile_det"
MODEL_FILES = ("inference.yml", "inference.json", "inference.pdiparams")
ARABIC_MARKS = tuple(map(chr, (0x064B, 0x064C, 0x064D, 0x064E, 0x064F, 0x0650, 0x0651, 0x0652, 0x0670)))
RECOGNIZERS = {"ja": "PP-OCRv5_mobile_rec", "zh": "PP-OCRv5_mobile_rec",
               "ko": "korean_PP-OCRv5_mobile_rec", "ar": ARABIC_RECOGNIZER}
LANGUAGES = LATIN | RECOGNIZERS.keys()


def models(settings: Settings, language: str) -> tuple[Path, Path]:
    language = settings.paddle_ocr_lang or language
    root = Path(sys.prefix) / "ocr-models"
    name = "latin_PP-OCRv5_mobile_rec" if language in LATIN else RECOGNIZERS.get(language, "")
    if not name and not settings.paddle_rec_model_dir:
        raise RecognitionError("PaddleOCR has no configured recogniser for this language.", unavailable=True)
    detector = Path(settings.paddle_det_model_dir or root / ARABIC_DETECTOR)
    recogniser = Path(settings.paddle_rec_model_dir or root / name)
    if language == "ar" and (detector.name != ARABIC_DETECTOR or recogniser.name != ARABIC_RECOGNIZER):
        raise RecognitionError(
            f"Arabic PaddleOCR requires the {ARABIC_DETECTOR} detector paired with the "
            f"{ARABIC_RECOGNIZER} recogniser.", unavailable=True)
    return detector, recogniser


def model_files(folder: Path) -> dict:
    """Return the local inference files required to avoid PaddleX model downloads."""
    files = {name: (folder / name).is_file() and (folder / name).stat().st_size > 0 for name in MODEL_FILES}
    return {"complete": all(files.values()), "files": files,
            "missing": [name for name, present in files.items() if not present]}


def arabic_dictionary(path: Path) -> dict:
    """Inspect the installed PP-OCRv5 Arabic decoder dictionary without loading a model."""
    try:
        import yaml

        config = yaml.safe_load((path / "inference.yml").read_text(encoding="utf-8")) or {}
        raw = config.get("PostProcess", {}).get("character_dict", [])
        characters = set(raw if isinstance(raw, (list, tuple)) else str(raw))
    except Exception:
        characters = set()
    arabic_marks = {char for char in characters
                    if "\u0600" <= char <= "\u06ff" and unicodedata.category(char).startswith("M")}
    missing_marks = [f"U+{ord(char):04X}" for char in ARABIC_MARKS if char not in characters]
    latin_letters = sum(chr(code) in characters for code in (*range(65, 91), *range(97, 123)))
    arabic_indic_digits = sum(chr(code) in characters for code in range(0x0660, 0x066a))
    eastern_arabic_digits = sum(chr(code) in characters for code in range(0x06f0, 0x06fa))
    arabic_letters = sum("\u0600" <= char <= "\u06ff" and unicodedata.category(char) == "Lo"
                         for char in characters)
    return {
        "available": bool(characters) and latin_letters == 52 and not missing_marks
                     and arabic_indic_digits == 10 and eastern_arabic_digits == 10,
        "character_count": len(characters), "arabic_letter_count": arabic_letters,
        "arabic_mark_count": len(arabic_marks), "latin_letter_count": latin_letters,
        "arabic_indic_digit_count": arabic_indic_digits,
        "eastern_arabic_digit_count": eastern_arabic_digits,
        "required_arabic_marks_missing": missing_marks,
    }


def readiness(settings: Settings, language: str = "en") -> dict:
    installed = all(importlib.util.find_spec(module) for module in ("paddle", "paddleocr", "paddlex"))
    try:
        detector, recogniser = models(settings, language)
    except RecognitionError as error:
        return {"ready": False, "installed": installed, "model_available": False, "reason": str(error)}
    detector_assets, recogniser_assets = model_files(detector), model_files(recogniser)
    dictionary = arabic_dictionary(recogniser) if (settings.paddle_ocr_lang or language) == "ar" else None
    provisioned = detector_assets["complete"] and recogniser_assets["complete"]
    model_ready = provisioned and (dictionary is None or dictionary["available"])
    reason = ("PaddleOCR CPU runtime dependencies (paddle, paddleocr, paddlex) are not installed."
              if not installed else
              f"PaddleOCR local detector/recogniser assets are incomplete: "
              f"{detector.name} missing {detector_assets['missing']}; "
              f"{recogniser.name} missing {recogniser_assets['missing']}."
              if not provisioned else
              "The Arabic recogniser dictionary is missing required Arabic marks, Latin letters or digits."
              if dictionary is not None and not dictionary["available"] else None)
    versions = {}
    for package in ("paddleocr", "paddlepaddle", "paddlex"):
        try:
            versions[package] = version(package)
        except PackageNotFoundError:
            continue
    return {"ready": reason is None, "installed": installed, "model_available": model_ready,
            "versions": versions,
            "reason": reason, "model": recogniser.name, "language": settings.paddle_ocr_lang or language,
            "detector": detector.name, "recogniser": recogniser.name,
            "detector_path": str(detector.resolve()), "recogniser_path": str(recogniser.resolve()),
            "detector_files": detector_assets, "recogniser_files": recogniser_assets,
            "dictionary": dictionary}


def available_languages(settings: Settings) -> list[str]:
    from dataclasses import replace

    discovered = replace(settings, paddle_ocr_lang="")
    return [language for language in sorted(LANGUAGES) if readiness(discovered, language)["ready"]]


def _deny_external_network() -> None:
    """Keep the isolated OCR process offline; local model files are mandatory."""
    original_getaddrinfo = socket.getaddrinfo
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    def is_loopback(host) -> bool:
        if isinstance(host, bytes):
            host = host.decode("ascii", errors="ignore")
        if isinstance(host, str) and host.casefold() == "localhost":
            return True
        try:
            return ipaddress.ip_address(host).is_loopback
        except (TypeError, ValueError):
            return False

    def offline_getaddrinfo(host, *args, **kwargs):
        if not is_loopback(host):
            raise OSError("External network access is disabled in the local PaddleOCR worker.")
        return original_getaddrinfo(host, *args, **kwargs)

    def offline_connect(sock, address):
        host = address[0] if isinstance(address, tuple) and address else address
        if not is_loopback(host):
            raise OSError("External network access is disabled in the local PaddleOCR worker.")
        return original_connect(sock, address)

    def offline_connect_ex(sock, address):
        try:
            offline_connect(sock, address)
            return 0
        except OSError as error:
            return error.errno or 101

    socket.getaddrinfo = offline_getaddrinfo
    socket.socket.connect = offline_connect
    socket.socket.connect_ex = offline_connect_ex


def worker(connection, detector: Path, recogniser: Path, det_limit: int = 0) -> None:
    try:
        _deny_external_network()
        os.environ["PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK"] = "True"
        cache = Path(sys.prefix) / "ocr-models" / "paddle-cache"
        os.environ["PADDLE_PDX_CACHE_HOME"] = str(cache)
        os.environ["PADDLE_HOME"] = str(cache / "paddle")
        os.environ["MPLCONFIGDIR"] = str(cache / "matplotlib")
        cache.mkdir(parents=True, exist_ok=True)
        import cv2
        import paddle
        from paddleocr import PaddleOCR

        paddle.set_device("cpu")

        side_limit = det_limit or (1280 if recogniser.name == ARABIC_RECOGNIZER else 0)
        detection_options = ({"text_det_limit_side_len": side_limit, "text_det_limit_type": "max"}
                             if side_limit else {})
        ocr = PaddleOCR(device="cpu", use_doc_orientation_classify=False, use_doc_unwarping=False,
                        use_textline_orientation=False, enable_mkldnn=False, cpu_threads=2,
                        text_detection_model_name=detector.name, text_detection_model_dir=str(detector),
                        text_recognition_model_name=recogniser.name, text_recognition_model_dir=str(recogniser),
                        **detection_options)
        runtime = {
            "device": paddle.device.get_device(), "device_requested": "cpu",
            "cuda_compiled": bool(paddle.is_compiled_with_cuda()),
            "network_policy": "external connections blocked; explicit local model directories only",
            "detector": {"name": detector.name, "path": str(detector.resolve())},
            "recogniser": {"name": recogniser.name, "path": str(recogniser.resolve())},
            "versions": {package: version(package) for package in ("paddleocr", "paddlepaddle", "paddlex")},
        }
        connection.send({"ready": True, "runtime": runtime})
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
        self.runtime = None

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
            startup = self._receive(deadline)
            self.runtime = startup.get("runtime")
            if not self.runtime or self.runtime.get("device") != "cpu":
                self.close()
                raise RecognitionError("PaddleOCR did not confirm the CPU Arabic OCR runtime.")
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
                             detector=status.get("detector"), recogniser=status.get("recogniser"),
                             runtime=self.runtime,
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
            result.raw.update(worker_load_seconds=round(load_seconds, 3), inference_seconds=round(inference_seconds, 3),
                              runtime=self.runtime)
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
