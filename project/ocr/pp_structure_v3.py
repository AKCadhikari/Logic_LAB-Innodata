"""Targeted, isolated PP-StructureV3 CPU recovery using already cached weights."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from rapidfuzz import fuzz

from layout.model import Block, Line, Span
from ocr import glm
from ocr.recognition import Recognition, RecognitionError
from utils import execution_audit as audit
from utils.textutil import is_rtl, language_profile

ENGINE = "pp-structure-v3"
MODEL_NAME = "PP-StructureV3"
MODEL_LAYOUT = "PP-DocLayoutV2"
MODEL_DET = "PP-OCRv6_medium_det"
MODEL_REC = "PP-OCRv6_medium_rec"


def cache_root() -> Path:
    return Path(os.environ.get("PADDLE_PDX_CACHE_HOME") or Path.home() / ".paddlex")


def _artifact(folder: Path) -> dict:
    config = folder / "inference.yml"
    model_files = [folder / name for name in ("inference.pdiparams", "model.safetensors", "model.pdparams")
                   if (folder / name).is_file()]
    if not config.is_file() or not model_files:
        return {"ready": False, "directory": str(folder)}
    digest = hashlib.sha256(config.read_bytes()).hexdigest()
    return {"ready": True, "directory": str(folder), "bytes": sum(path.stat().st_size for path in [config, *model_files]),
            "config_sha256": digest}


def model_info(settings=None) -> dict:
    """Report readiness without importing Paddle or downloading model files."""
    if settings is not None and not getattr(settings, "pp_structure_v3_enabled", True):
        return {"ready": False, "available": False, "model": MODEL_NAME, "reason": "Targeted PP-StructureV3 recovery is disabled."}
    runtime = importlib.util.find_spec("paddleocr") is not None and importlib.util.find_spec("paddle") is not None
    try:
        runtime_versions = {name: version(name) for name in ("paddleocr", "paddlex", "paddlepaddle")}
    except PackageNotFoundError:
        runtime_versions = {}
    root = cache_root() / "official_models"
    artifacts = {name: _artifact(root / name) for name in (MODEL_LAYOUT, MODEL_DET, MODEL_REC)}
    ready = runtime and all(value["ready"] for value in artifacts.values())
    if not runtime:
        reason = "PaddleOCR CPU runtime is not installed in this application environment."
    elif not all(value["ready"] for value in artifacts.values()):
        missing = [name for name, value in artifacts.items() if not value["ready"]]
        reason = "Pre-provisioned PP-StructureV3 weights are missing: " + ", ".join(missing)
    else:
        reason = None
    return {"ready": ready, "available": ready, "model": MODEL_NAME, "runtime": "paddleocr-cpu",
            "device": "cpu", "versions": runtime_versions, "artifacts": artifacts,
            "reason": reason}


def _xyxy(raw, scale_x: float, scale_y: float):
    if not isinstance(raw, (list, tuple)):
        return None
    if len(raw) == 4 and all(isinstance(value, (int, float)) for value in raw):
        x0, y0, x1, y1 = map(float, raw)
    elif len(raw) >= 3 and all(isinstance(point, (list, tuple)) and len(point) >= 2 for point in raw):
        xs = [float(point[0]) for point in raw]
        ys = [float(point[1]) for point in raw]
        x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
    else:
        return None
    box = (min(x0, x1) * scale_x, min(y0, y1) * scale_y,
           max(x0, x1) * scale_x, max(y0, y1) * scale_y)
    return box if box[2] > box[0] and box[3] > box[1] else None


def _box_union(boxes):
    boxes = [box for box in boxes if box]
    if not boxes:
        return None
    return (min(box[0] for box in boxes), min(box[1] for box in boxes),
            max(box[2] for box in boxes), max(box[3] for box in boxes))


def _inside(box, region):
    if not box or not region:
        return False
    cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    return region[0] <= cx <= region[2] and region[1] <= cy <= region[3]


def _reading_lines(data: dict, scale_x: float, scale_y: float) -> list[Line]:
    ocr = data.get("overall_ocr_res") or {}
    texts, scores = ocr.get("rec_texts") or [], ocr.get("rec_scores") or []
    boxes = ocr.get("rec_polys") or ocr.get("rec_boxes") or []
    output = []
    for text, score, raw_box in zip(texts, scores, boxes):
        if not isinstance(text, str) or not text.strip():
            continue
        box = _xyxy(raw_box, scale_x, scale_y)
        if not box:
            continue
        confidence = max(0.0, min(100.0, float(score) * 100))
        output.append(Line(text.strip(), box, size=max(1.0, (box[3] - box[1]) * .8),
                           conf=confidence, source="ocr", rtl=is_rtl(text)))
    return output


def _block_kind(label: str, content: str, box, page_height: float, settings):
    label = label.casefold().strip()
    if label in {"figure", "figure_region", "image", "image_region", "picture", "chart"}:
        return "figure", "figure"
    if label in {"table", "table_body"}:
        return "p", "table"
    if label in {"figure_caption", "caption", "chart_title"}:
        return "p", "figure_caption"
    center_y = (box[1] + box[3]) / 2 if box else page_height / 2
    band = float(getattr(settings, "header_band", .075))
    if center_y <= page_height * band:
        return "header", "publication_metadata"
    if center_y >= page_height * (1 - band):
        return "footer", "publication_metadata"
    if label in {"doc_title", "title"}:
        return "h1", "title"
    if label in {"paragraph_title", "section_title", "heading"}:
        return "h2", "section_heading"
    if label in {"algorithm", "code", "pseudocode"}:
        return "p", "pseudocode"
    if label in {"display_formula", "inline_formula", "formula", "equation"}:
        return "p", "equation"
    if label in {"reference", "reference_text", "footnote", "footnote_text"}:
        return "p", "footnote" if "footnote" in label else "reference_entry"
    if label in {"list", "list_item", "text", "paragraph", "footnote_region"}:
        return "p", "body"
    return "p", "body"


def _confidence(lines: list[Line], box) -> float | None:
    values = [line.conf for line in lines if _inside(line.bbox, box)]
    return sum(values) / len(values) if values else None


def _text_key(value: str) -> str:
    return " ".join(re.findall(r"\w+", value.casefold(), flags=re.UNICODE))


def _paragraph_groups(value: str) -> list[str]:
    """Keep the layout model's explicit paragraph boundaries in algorithm regions."""
    return [group.strip() for group in re.split(r"\n\s*\n+", value) if group.strip()]


def _matched_line_group(text: str, lines: list[Line], start: int):
    """Associate a block with contiguous OCR lines so each block gets local geometry."""
    query = _text_key(text)
    if not query or start >= len(lines):
        return [], start, 0.0
    best_score, best_end = 0.0, start
    joined = []
    for end in range(start + 1, min(len(lines), start + 18) + 1):
        joined.append(lines[end - 1].text)
        candidate = _text_key(" ".join(joined))
        score = fuzz.ratio(query, candidate) / 100.0
        if score > best_score or (score == best_score and end < best_end):
            best_score, best_end = score, end
    if best_score < .52:
        return [], start, best_score
    return lines[start:best_end], best_end, best_score


def parse_result(page_number: int, data: dict, scale_x: float, scale_y: float,
                 page_height: float, settings) -> Recognition:
    if isinstance(data.get("res"), dict):
        data = data["res"]
    rows = data.get("parsing_res_list")
    if not isinstance(rows, list):
        raise RecognitionError("PP-StructureV3 returned no layout blocks.")
    lines = _reading_lines(data, scale_x, scale_y)
    recognition = Recognition(page_number, ENGINE, lines=[], raw={
        "model": MODEL_NAME, "device": "cpu", "layout_model": MODEL_LAYOUT,
        "text_detection_model": MODEL_DET, "text_recognition_model": MODEL_REC,
        "parsing_res_list": rows, "overall_ocr_res": data.get("overall_ocr_res", {}),
    })
    ordered = sorted(enumerate(rows), key=lambda item: (
        item[1].get("block_order") if isinstance(item[1], dict) and isinstance(item[1].get("block_order"), int)
        else item[0], item[0]))
    for index, row in ordered:
        if not isinstance(row, dict):
            raise RecognitionError("PP-StructureV3 returned a malformed layout block.")
        content = row.get("block_content")
        content = content if isinstance(content, str) else ""
        box = _xyxy(row.get("block_bbox"), scale_x, scale_y)
        label = str(row.get("block_label") or "text")
        tag, kind = _block_kind(label, content, box, page_height, settings)
        if not content.strip() and (tag != "figure" or not box):
            continue
        local_lines = sorted((line for line in lines if _inside(line.bbox, box)),
                             key=lambda line: (line.bbox[1], line.bbox[0]))
        if tag == "figure":
            # A detected visual region remains recoverable even without caption
            # text; the normal publisher will crop this source bbox to an asset.
            blocks = [Block("figure", content.strip(), kind="figure",
                            alt=content.strip() or "Figure")]
        elif label.casefold().strip() in {"algorithm", "pseudocode"}:
            # The algorithm layout block already contains paragraph boundaries.
            # Passing it through the general OCR markdown parser can duplicate
            # parent text into many list-like blocks with the same large box.
            blocks = [Block("p", text, kind=kind) for text in _paragraph_groups(content)]
        else:
            parsed = glm.parse(page_number, {"response": content, "done": True, "done_reason": "stop"},
                               engine=ENGINE)
            if parsed.issues:
                raise RecognitionError("PP-StructureV3 returned inconsistent structured text.")
            blocks = parsed.blocks or [Block(tag, content.strip(), kind=kind)]
        # Preserve a layout label as a semantic hint while retaining any
        # structure parsed from the block's Markdown-like content.
        line_cursor = 0
        for block in blocks:
            if block.tag == "p" and tag != "p":
                block.tag = tag
            if block.kind in {"", "body"}:
                block.kind = kind
            elif kind == "pseudocode":
                block.kind = kind
            matched_lines, next_cursor, match_score = _matched_line_group(block.text, local_lines, line_cursor)
            if matched_lines:
                line_cursor = next_cursor
            block.bbox = _box_union([line.bbox for line in matched_lines]) or box
            block.line_boxes = [line.bbox for line in matched_lines] or [line.bbox for line in local_lines]
            confidence = (sum(line.conf for line in matched_lines) / len(matched_lines)
                          if matched_lines else _confidence(lines, box))
            block.conf = confidence if confidence is not None else 0
            block.recognition_confidence = block.conf
            block.source = "ocr"
            block.ocr_engine = ENGINE
            block.reading_order = index
            block.source_reference = {"layout_model": MODEL_LAYOUT, "layout_label": label,
                                      "reading_order": row.get("block_order", index),
                                      "recognition_region_count": len(matched_lines) or len(local_lines),
                                      "line_text_match": round(match_score, 4) if matched_lines else None}
            recognition.blocks.append(block)
    if not recognition.blocks:
        raise RecognitionError("PP-StructureV3 completed without recognized document text.")
    confidence_values = [line.conf for line in lines]
    recognition.confidence = sum(confidence_values) / len(confidence_values) if confidence_values else None
    recognition.language = language_profile("\n".join(line.text for line in lines))
    recognition.raw.update({"recognition_line_count": len(lines),
                            "recognition_confidence": recognition.confidence,
                            "layout_block_count": len(recognition.blocks)})
    recognition._pp_lines = lines  # Internal geometry/evidence used by targeted recovery.
    return recognition


def _release_other_models(settings):
    from utils import ollama

    errors = []
    urls = dict.fromkeys((settings.glm_ocr_url, settings.ollama_url))
    for url in urls:
        if not url:
            continue
        try:
            ollama.release_models(url)
        except ollama.OllamaError as error:
            # If Ollama is not running, there is no resident Ollama model to
            # compete for RAM. A running but unqueryable API fails closed.
            if error.status != "unavailable" or "Could not verify loaded" not in str(error):
                errors.append(str(error))
    if errors:
        raise RecognitionError("Could not release inactive Ollama models before PP-StructureV3: " + "; ".join(errors),
                               unavailable=True)


def recognise(page, dpi: int, settings) -> Recognition:
    import pymupdf

    status = model_info(settings)
    if not status["ready"]:
        raise RecognitionError(status["reason"], unavailable=True)
    max_edge = max(256, int(settings.glm_ocr_max_edge))
    requested_dpi = int(getattr(settings, "pp_structure_render_dpi", dpi) or dpi)
    scale = min(max(1, requested_dpi) / 72, max_edge / max(page.rect.width, page.rect.height))
    try:
        pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csRGB, alpha=False)
    except (RuntimeError, ValueError) as error:
        raise RecognitionError("The source page could not be rendered for PP-StructureV3.") from error
    _release_other_models(settings)
    image_sha = audit.digest(pix.samples)
    number = page.number + 1
    with audit.execution("page_ocr", "paddlex", MODEL_NAME, page=number,
                         language=settings.ocr_language or "auto", input_type="rendered_rgb_pixels",
                         input_sha256=image_sha, input_reference=f"pdf/page/{number}/render",
                         image_shape=[pix.height, pix.width, pix.n], model_artifacts=status["artifacts"],
                         runtime_versions=status["versions"]) as event:
        started = time.perf_counter()
        try:
            result_data, inference_seconds = _predict_with_deadline(pix, settings)
            recognition = parse_result(number, result_data, page.rect.width / pix.width,
                                       page.rect.height / pix.height, page.rect.height, settings)
            recognition.raw["inference_seconds"] = inference_seconds
            if event:
                audit.response(event, result_data, executed=True)
                recognition.execution_ids.append(event["execution_id"])
            recognition.duration_ms = round((time.perf_counter() - started) * 1000, 2)
            return recognition
        except RecognitionError:
            raise
        except subprocess.TimeoutExpired as error:
            raise RecognitionError(
                f"PP-StructureV3 exceeded its {settings.pp_structure_timeout_s}s page limit; the isolated worker was stopped.",
                status="timeout") from error
        except Exception as error:
            raise RecognitionError(f"PP-StructureV3 inference failed ({type(error).__name__}).") from error


def _predict_with_deadline(pix, settings):
    limit = max(1, min(int(settings.pp_structure_timeout_s), 900))
    cache = cache_root()
    with tempfile.TemporaryDirectory(prefix="docusync-pp-structure-") as scratch:
        folder = Path(scratch)
        image_path, settings_path, result_path = folder / "page.png", folder / "settings.json", folder / "result.json"
        pix.save(str(image_path))
        settings_path.write_text(json.dumps(settings.to_dict(), ensure_ascii=False), encoding="utf-8")
        project_root = str(Path(__file__).resolve().parents[1])
        env = os.environ.copy()
        env.update({"PYTHONPATH": project_root + os.pathsep + env.get("PYTHONPATH", ""),
                    "PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK": "True",
                    "PADDLE_PDX_MODEL_SOURCE": str(getattr(settings, "paddle_vl_model_source", "bos")).upper(),
                    "PADDLE_PDX_CACHE_HOME": str(cache), "PYTHONIOENCODING": "utf-8"})
        command = [sys.executable, str(Path(__file__).with_name("pp_structure_v3_worker.py")),
                   str(image_path), str(settings_path), str(result_path)]
        completed = subprocess.run(command, cwd=project_root, env=env, capture_output=True,
                                   timeout=limit, check=False)
        if not result_path.is_file():
            detail = completed.stderr.decode("utf-8", errors="replace")[-800:]
            raise RecognitionError("PP-StructureV3 worker exited without a result." + (" " + detail if detail else ""))
        payload = json.loads(result_path.read_text(encoding="utf-8"))
        if completed.returncode or not payload.get("ok"):
            detail = payload.get("error") or completed.stderr.decode("utf-8", errors="replace")[-800:]
            raise RecognitionError("PP-StructureV3 worker failed: " + (detail or "unknown worker error"))
        return payload.get("result"), float(payload.get("inference_seconds") or 0)


def body_text(result: Recognition) -> str:
    """Text evidence excluding running headers and footers already recovered natively."""
    excluded = {"header", "footer", "page_header", "page_footer"}

    def visit(block: Block):
        if block.tag in excluded or block.kind == "publication_metadata":
            return []
        pieces = [block.text, block.caption, *(cell.text for cell in block.cells)]
        for child in block.children:
            pieces.extend(visit(child))
        return [value for value in pieces if value]

    return "\n".join(text for block in result.blocks for text in visit(block))
