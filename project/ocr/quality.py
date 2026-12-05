"""Conservative OCR acceptance checks. A pass says nothing about factual correctness."""
from __future__ import annotations

import re
from collections import Counter

from config.settings import Settings
from diagnostics.page_diagnostics import text_health
from ocr.recognition import Recognition
from layout.region_association import coverage
from utils.textutil import norm_ws


def validate_recognition(result: Recognition, page: int, diagnostics: dict, settings: Settings) -> list[str]:
    issues = list(result.issues)
    if result.page != page or result.page < 1:
        issues.append("OCR response is missing the expected page reference.")
    text = result.text().strip()
    size = len(re.sub(r"\s+", "", text))
    if not size:
        return [*issues, "No OCR content was recognised."]
    if size < settings.ocr_min_chars or len(text) > settings.ocr_max_chars:
        issues.append("Recognised text length is outside the configured range.")
    if warning := (result.raw.get("preprocessing") or {}).get("resolution_warning"):
        issues.append(warning)
    if (diagnostics.get("health") == "corrupt" and diagnostics.get("native_chars", 0) > 100
            and size < diagnostics["native_chars"] * settings.ocr_min_native_ratio):
        issues.append("Recognised text may be incomplete compared with the visible text layer.")
    health = text_health(text)
    if "\ufffd" in text or health["ctrl"] + health["pua"] + health["moji"] / len(text) > settings.ocr_max_corruption_ratio:
        issues.append("Recognised text contains unusual control or replacement characters.")
    tokens = re.findall(r"\w+|[^\w\s]", text.casefold())
    windows = Counter(zip(*(tokens[offset:] for offset in range(6))))
    repeated = sum(count - 2 for count in windows.values() if count > 2)
    if len(tokens) >= 24 and repeated / len(tokens) > settings.ocr_max_repeat_ratio:
        issues.append("Recognised text contains excessive duplicated sequences.")
    if result.confidence is not None and result.engine == "paddleocr" and result.confidence < settings.ocr_min_paddle_confidence * 100:
        issues.append("Recognition scores are below the configured PaddleOCR threshold.")
    return issues


def layout_review_findings(result: Recognition, detections: list[dict], *, scanned: bool) -> list[str]:
    """Identify source checks for review without editing model text or geometry."""
    findings = []
    seen = {}
    for item in [*result.lines, *result.blocks]:
        if not item.text or not item.bbox:
            continue
        text = norm_ws(item.text)
        previous = seen.setdefault(text, [])
        if any(min(coverage(item.bbox, box), coverage(box, item.bbox)) >= .85 for box in previous):
            findings.append("OCR repeated text at overlapping source coordinates.")
            break
        previous.append(item.bbox)
    if not scanned:
        return findings
    strong = [item for item in detections if item["confidence"] >= .80]
    if any(item["class_name"] == "table" for item in strong) and not any(
            block.tag == "table" and block.cells for block in result.blocks):
        findings.append("A probable scanned table has no recognized cell grid.")
    if any(item["class_name"] in {"equation", "equation_block"} for item in strong) and not any(
            block.kind == "equation" for block in result.blocks):
        findings.append("A probable scanned equation has no transcription to verify.")
    positioned = [item.bbox for item in [*result.lines, *result.blocks] if item.bbox]
    key = "display_bbox" if result.raw.get("coordinate_space") == "rendered-page-points" else "bbox"
    if positioned and any(
            not any(coverage(box, item[key]) >= .50 for box in positioned)
            for item in strong if item["class_name"] in {"text", "title"} and key in item):
        findings.append("A probable source text region is missing from the positioned OCR output.")
    return findings
