"""Quality-gated local OCR routing for simple, clearly Latin document pages."""
from __future__ import annotations

import time
import math
from subprocess import TimeoutExpired

from ocr import engine as tesseract
from ocr.quality import validate_recognition
from ocr.recognition import Recognition
from diagnostics.page_diagnostics import text_health
from quality.numeric_conflicts import numeric_conflicts
from utils.textutil import ISO_TO_TESS, LANGUAGE_SCRIPTS, language_profile
from utils import execution_audit as audit


_SIMPLE_LAYOUT_CLASSES = frozenset({"text", "title", "header", "footer", "page_number"})
_LOW_CONFIDENCE_LINE = 70.0
_MAX_LOW_CONFIDENCE_LINE_RATIO = 0.15


def _has_parallel_text_columns(detections: list[dict]) -> bool:
    """Keep local OCR away from layouts whose reading order depends on columns."""
    boxes = []
    for item in detections:
        if item.get("class_name") not in {"text", "list", "ref_text"}:
            continue
        box = item.get("display_bbox") or item.get("bbox")
        if isinstance(box, (list, tuple)) and len(box) == 4:
            try:
                x0, y0, x1, y1 = map(float, box)
            except (TypeError, ValueError):
                continue
            if x1 > x0 and y1 > y0:
                boxes.append((x0, y0, x1, y1))
    if len(boxes) < 2:
        return False
    page_width = max(box[2] for box in boxes) - min(box[0] for box in boxes)
    if page_width <= 0:
        return True
    min_gap = max(16.0, page_width * 0.045)
    for index, left in enumerate(boxes):
        for right in boxes[index + 1:]:
            vertical_overlap = min(left[3], right[3]) - max(left[1], right[1])
            min_height = min(left[3] - left[1], right[3] - right[1])
            horizontal_gap = max(left[0] - right[2], right[0] - left[2], 0.0)
            if min_height > 0 and vertical_overlap / min_height >= 0.20 and horizontal_gap > min_gap:
                return True
    return False


def _native_is_reliable(diag: dict, text: str) -> bool:
    health = text_health(text)
    return (health["chars"] > 0 and health["ctrl"] <= .002 and health["pua"] <= .001
            and not health["moji"] and not diag.get("native_decoding_risk")
            and not diag.get("appears_scanned") and not diag.get("mixed_content")
            and not diag.get("native_unmapped_characters")
            and int(diag.get("native_chars") or 0) > 0)


def _candidate_language(language: str, diag: dict, installed: set[str], page, settings) -> str | None:
    if language == "und":
        native = diag.get("native_language", {})
        script_language = {"hangul": "ko", "kana": "ja"}.get(native.get("script"))
        if script_language:
            language = script_language
        else:
            if native.get("script") != "latin" or diag.get("scripts", {}).get("arab", 0):
                return None
            try:
                language = tesseract.pick_language(page, settings, installed)
            except (OSError, RuntimeError, ValueError, TimeoutExpired):
                return None
    pack = ISO_TO_TESS.get(language)
    if (not pack or LANGUAGE_SCRIPTS.get(language) not in {"latin", "hangul", "kana"}
            or pack not in installed):
        return None
    return language


def suitable_for_tesseract(language: str, diag: dict, layout: dict,
                           installed: set[str], settings) -> bool:
    """Fail closed unless layout, language, and source-page characteristics are known."""
    if not getattr(settings, "ocr_automatic_tesseract_enabled", True):
        return False
    if (not installed or diag.get("appears_scanned") or diag.get("mixed_content")
            or diag.get("health") == "absent"):
        return False
    if float(diag.get("image_coverage") or 0) > 0.35:
        return False
    if layout.get("status") != "completed":
        return False
    detections = layout.get("detections") or []
    labels = [item.get("class_name") for item in detections]
    if not labels or any(label not in _SIMPLE_LAYOUT_CLASSES for label in labels):
        return False
    if _has_parallel_text_columns(detections):
        return False
    # Unknown language is probed only when the damaged text layer still gives
    # independent Latin-script evidence; unsupported/non-Latin pages stay on AI.
    if language == "und" and diag.get("native_language", {}).get("script") not in {"latin", "hangul", "kana"}:
        return False
    pack = ISO_TO_TESS.get(language)
    if language == "und":
        script_language = {"hangul": "ko", "kana": "ja"}.get(diag.get("native_language", {}).get("script"))
        if script_language:
            pack = ISO_TO_TESS.get(script_language)
        else:
            return True  # _candidate_language performs a visual language probe.
    return bool(pack and LANGUAGE_SCRIPTS.get(language if language != "und" else script_language)
                in {"latin", "hangul", "kana"} and pack in installed)


def try_tesseract(page, language: str, dpi: int, diag: dict, layout: dict,
                  settings, installed: set[str], native_text: str = ""):
    """Return (recognition, attempt); recognition is None when OCR is unsuitable or rejected."""
    if not suitable_for_tesseract(language, diag, layout, installed, settings):
        return None, None

    started = time.monotonic()
    audit_start = audit.cursor()
    issues = []
    result = None
    evidence = {}
    input_language = _candidate_language(language, diag, installed, page, settings)
    if input_language is None:
        return None, None
    try:
        packs = {ISO_TO_TESS[input_language]}
        if input_language != "en" and "eng" in installed:
            packs.add("eng")
        lines, evidence = tesseract.ocr_page(page, input_language, dpi, settings, packs,
                                              orient=False, deskew=False)
        confidence = sum(line.conf for line in lines) / len(lines) if lines else 0.0
        low_confidence_ratio = (sum(line.conf < _LOW_CONFIDENCE_LINE for line in lines) / len(lines)
                                if lines else 1.0)
        text = "\n".join(line.text for line in lines)
        profile = language_profile(text, input_language)
        result = Recognition(page.number + 1, "tesseract", lines=lines,
                             confidence=confidence,
                             raw={**evidence, "model": evidence.get("langs", ISO_TO_TESS[input_language])},
                             execution_ids=evidence.get("selected_execution_ids", []),
                             language=profile)
        issues.extend(validate_recognition(result, page.number + 1, diag, settings))
        minimum = float(getattr(settings, "ocr_automatic_tesseract_min_confidence", 98.0))
        if not math.isfinite(minimum) or not 0 <= minimum <= 100:
            issues.append("The automatic Tesseract confidence threshold is invalid.")
        elif not math.isfinite(confidence) or confidence < minimum:
            issues.append("Tesseract confidence is below the automatic routing threshold.")
        if low_confidence_ratio > _MAX_LOW_CONFIDENCE_LINE_RATIO:
            issues.append("Too many recognized lines have low confidence for automatic selection.")
        expected_script = LANGUAGE_SCRIPTS.get(input_language)
        script_count = profile.get("scripts", {}).get(expected_script, 0)
        minimum_script_chars = 20 if expected_script == "latin" else (8 if expected_script == "hangul" else 4)
        if (expected_script not in {"latin", "hangul", "kana"} or profile.get("direction") != "ltr"
                or script_count < minimum_script_chars):
            issues.append("The recognized script or direction is outside the automatic Tesseract route.")
        if expected_script == "latin" and profile.get("scripts", {}).get("latin", 0) < 20:
            issues.append("The page does not contain enough Latin text to verify this OCR route.")
        if profile.get("language") not in {"und", "mul", input_language}:
            issues.append("The recognized language conflicts with the selected Tesseract language pack.")
        if _native_is_reliable(diag, native_text) and numeric_conflicts(native_text, text):
            issues.append("Tesseract conflicts with a number in reliable embedded text context.")
    except (OSError, RuntimeError, ValueError, TimeoutExpired) as error:
        issues.append(f"Tesseract candidate failed: {type(error).__name__}.")

    ids = (list(result.execution_ids) if result and result.execution_ids
           else [row["execution_id"] for row in audit.since(audit_start)])
    attempt = {
        "engine": "tesseract", "model": evidence.get("langs", ISO_TO_TESS[input_language]),
        "status": "accepted" if result is not None and not issues else "rejected",
        "issues": issues, "seconds": round(time.monotonic() - started, 2),
        "confidence": round(result.confidence, 1) if result and result.confidence is not None else None,
        "low_confidence_line_ratio": round(low_confidence_ratio, 3) if result else None,
        "input_language": input_language, "execution_ids": ids,
        "inference_ms": round(sum(row["duration_ms"] for row in audit.since(audit_start)), 2),
        "route_reason": "simple layout, installed script-matched language pack, and confidence-gated OCR",
    }
    audit.mark(ids, validation="passed" if attempt["status"] == "accepted" else "rejected",
               validation_issue_count=len(issues), detected_language=(result.language or {}).get("language") if result else None)
    if attempt["status"] != "accepted":
        return None, attempt

    result.duration_ms = round((time.monotonic() - started) * 1000, 2)
    needs_source_review = input_language in {"ko", "ja"} and not _native_is_reliable(diag, native_text)
    info = {**evidence, "engine": "tesseract", "status": "accepted", "requires_review": needs_source_review,
            "confidence": round(result.confidence, 1), "language": result.language,
            "selected_engine": "automatic", "selected_execution_ids": ids,
            "model": attempt["model"], "automatic_route": attempt["route_reason"]}
    if needs_source_review:
        info["review_reason"] = "Non-Latin OCR on a page without reliable native text needs visual source verification."
    return result, {**attempt, "info": info}
