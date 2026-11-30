"""PaddleOCR-VL v1 document parsing through the native PaddleX CPU pipeline."""
from __future__ import annotations

import hashlib
import json
import os
import threading
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from layout.model import Block
from ocr import glm
from ocr.recognition import Recognition, RecognitionError
from utils import execution_audit as audit

ENGINE = "paddleocr-vl"
PIPELINE_VERSION = "v1"
MODEL_NAME = "PaddleOCR-VL-0.9B"
_PIPELINE = None
_PIPELINE_LOCK = threading.RLock()


def cache_root() -> Path:
    return Path(os.environ.get("PADDLE_PDX_CACHE_HOME") or Path.home() / ".paddlex")


def _weights_present(folder: Path) -> bool:
    return (folder / "inference.yml").is_file() and any(
        (folder / name).is_file() for name in ("inference.pdiparams", "model.safetensors", "model.pdparams")
    )


def model_info(settings) -> dict:
    vl_dir = cache_root() / "official_models" / "PaddleOCR-VL"
    layout_dir = cache_root() / "official_models" / "PP-DocLayoutV2"
    vl_installed = _weights_present(vl_dir)
    layout_installed = _weights_present(layout_dir)
    missing = []
    try:
        from paddlex.utils.deps import EXTRAS, is_dep_available

        missing = sorted(name for name in EXTRAS["ocr"] if not is_dep_available(name))
    except (ImportError, KeyError):
        missing = ["paddlex[ocr]"]
    versions = {}
    for package in ("paddleocr", "paddlex", "paddlepaddle"):
        try:
            versions[package] = version(package)
        except PackageNotFoundError:
            pass
    installed = vl_installed and layout_installed
    runtime_installed = all(package in versions for package in ("paddleocr", "paddlex", "paddlepaddle"))
    supported_source = settings.paddle_vl_model_source.casefold() in {"huggingface", "aistudio", "bos", "modelscope"}
    supported_pipeline = settings.paddle_vl_pipeline_version == PIPELINE_VERSION
    ready = installed and not missing and runtime_installed and supported_source and supported_pipeline
    if not supported_pipeline:
        reason = f"This DocuSync adapter supports PaddleOCR-VL pipeline v1, not {settings.paddle_vl_pipeline_version}."
    elif not supported_source:
        reason = f"Unsupported PaddleX model source: {settings.paddle_vl_model_source}."
    elif missing:
        reason = "PaddleX OCR runtime dependencies are missing: " + ", ".join(missing)
    elif not vl_installed:
        reason = f"The PaddleOCR-VL v1 model weights are missing from {vl_dir}."
    elif not layout_installed:
        reason = f"The PaddleOCR-VL v1 layout model weights are missing from {layout_dir}."
    elif not runtime_installed:
        reason = "PaddleOCR and PaddleX runtime packages are not installed."
    else:
        reason = None
    digest_source = [PIPELINE_VERSION, versions, vl_dir.name, layout_dir.name]
    for folder in (vl_dir, layout_dir):
        for name in ("inference.yml", "inference.pdiparams", "model.safetensors", "model.pdparams"):
            path = folder / name
            if path.is_file():
                stat = path.stat()
                digest_source.append((name, stat.st_size, stat.st_mtime_ns))
    digest = hashlib.sha256(repr(digest_source).encode()).hexdigest() if installed else None
    return {"model": MODEL_NAME, "pipeline_version": PIPELINE_VERSION, "runtime": "paddlex",
            "connected": True, "installed": installed, "layout_installed": layout_installed,
            "ready": ready, "runtime_installed": runtime_installed, "digest": digest,
            "versions": versions, "reason": reason,
            "model_source": settings.paddle_vl_model_source, "device": settings.paddle_vl_device,
            "loaded": _PIPELINE is not None}


def _pipeline(settings):
    global _PIPELINE
    with _PIPELINE_LOCK:
        if _PIPELINE is None:
            if settings.paddle_vl_pipeline_version != PIPELINE_VERSION:
                raise RecognitionError(
                    f"This DocuSync adapter supports PaddleOCR-VL pipeline {PIPELINE_VERSION} only.",
                    unavailable=True,
                )
            os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "True")
            os.environ.setdefault("PADDLE_PDX_CACHE_HOME", str(cache_root()))
            os.environ["PADDLE_PDX_MODEL_SOURCE"] = settings.paddle_vl_model_source
            try:
                from paddleocr import PaddleOCRVL

                _PIPELINE = PaddleOCRVL(
                    pipeline_version=settings.paddle_vl_pipeline_version,
                    device=settings.paddle_vl_device,
                    vl_rec_backend="native",
                    use_doc_orientation_classify=False,
                    use_doc_unwarping=False,
                    use_layout_detection=True,
                    use_queues=False,
                )
            except Exception as error:
                raise RecognitionError(
                    f"PaddleOCR-VL could not initialize its native PaddleX pipeline ({type(error).__name__}).",
                    unavailable=True,
                ) from error
        return _PIPELINE


def _parse_result(page_number: int, data: dict, scale_x: float, scale_y: float) -> Recognition:
    items = data.get("parsing_res_list")
    if not isinstance(items, list):
        raise RecognitionError("PaddleOCR-VL returned no document parsing blocks.")
    result = Recognition(page_number, ENGINE, raw={
        "model": MODEL_NAME, "pipeline_version": PIPELINE_VERSION,
        "runtime": "paddlex", "parsing_res_list": items,
    })
    heading_labels = {"doc_title": ("h1", "title"), "paragraph_title": ("h2", "section_heading")}
    for order, item in enumerate(items):
        if not isinstance(item, dict):
            raise RecognitionError("PaddleOCR-VL returned a malformed document block.")
        label = str(item.get("block_label") or "text").casefold()
        content = item.get("block_content")
        if not isinstance(content, str) or not content.strip():
            continue
        bbox = item.get("block_bbox")
        box = None
        if bbox is not None:
            if (not isinstance(bbox, (list, tuple)) or len(bbox) != 4
                    or any(not isinstance(value, (int, float)) for value in bbox)):
                raise RecognitionError("PaddleOCR-VL returned an invalid document block box.")
            x0, y0, x1, y1 = bbox
            box = (min(x0, x1) * scale_x, min(y0, y1) * scale_y,
                   max(x0, x1) * scale_x, max(y0, y1) * scale_y)
        parsed = glm.parse(page_number, {"response": content, "done": True, "done_reason": "stop"}, engine=ENGINE)
        if parsed.issues:
            raise RecognitionError("PaddleOCR-VL returned invalid structured content: " + "; ".join(parsed.issues))
        blocks = parsed.blocks or [Block("p", content.strip(), kind=label)]
        for block in blocks:
            if label in heading_labels and block.tag == "p":
                block.tag, block.kind = heading_labels[label]
            elif label in {"display_formula", "inline_formula", "formula"}:
                block.kind = "equation"
            elif label == "table" and block.kind == "body":
                block.kind = "table"
            block.bbox = box
            block.source = "ocr"
            block.ocr_engine = ENGINE
            block.conf = 0
            block.reading_order = order
            result.blocks.append(block)
    if not result.blocks:
        raise RecognitionError("PaddleOCR-VL completed without recognizing document text.")
    return result


def recognise(page, dpi, settings):
    import numpy as np
    import pymupdf

    max_edge = max(256, settings.glm_ocr_max_edge)
    scale = min(dpi / 72, max_edge / max(page.rect.width, page.rect.height))
    try:
        pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csRGB, alpha=False)
        rgb = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)[..., :3]
        image = rgb[..., ::-1].copy()
    except (RuntimeError, ValueError) as error:
        raise RecognitionError("The source page could not be rendered for PaddleOCR-VL.") from error
    number = page.number + 1
    with audit.execution("page_ocr", "paddlex", MODEL_NAME, page=number, language=settings.ocr_language or "auto",
                         input_type="rendered_bgr_pixels", input_sha256=audit.digest(image.tobytes()),
                         input_reference=f"pdf/page/{number}/render", image_shape=list(image.shape),
                         prompt_template="PaddleOCRVL/v1/document-parse") as event:
        try:
            with _PIPELINE_LOCK:
                rows = list(_pipeline(settings).predict(image))
            if len(rows) != 1:
                raise RecognitionError(f"PaddleOCR-VL returned {len(rows)} results for one page.")
            raw_page = rows[0].json
            data = json.loads(raw_page) if isinstance(raw_page, str) else raw_page
            if isinstance(data, dict) and isinstance(data.get("res"), dict):
                data = data["res"]
            if not isinstance(data, dict):
                raise RecognitionError("PaddleOCR-VL returned an invalid page result.")
            result = _parse_result(number, data, page.rect.width / pix.width, page.rect.height / pix.height)
            result.raw["model"] = MODEL_NAME
            if event:
                audit.response(event, data, executed=True)
                result.execution_ids.append(event["execution_id"])
            return result
        except RecognitionError:
            raise
        except Exception as error:
            raise RecognitionError(
                f"PaddleOCR-VL inference failed ({type(error).__name__}).", status="rejected"
            ) from error
