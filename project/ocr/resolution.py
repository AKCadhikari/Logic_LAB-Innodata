"""Content-aware GLM image sizing. Complex or uncertain pages keep full detail."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from math import isfinite

from utils.textutil import LANGUAGE_SCRIPTS


_PLAIN_LAYOUT = frozenset({"text", "title", "header", "footer", "page_number"})


@dataclass(frozen=True)
class ResolutionPlan:
    edge: int
    max_edge: int
    tier: str
    reasons: tuple[str, ...]
    features: dict

    def as_dict(self) -> dict:
        return asdict(self)


def _span_metrics(page) -> tuple[int, int, float | None, float]:
    """Return native span chars, span count, character-weighted p10 font size, and tiny-text ratio."""
    sizes: list[tuple[float, int]] = []
    total = 0
    tiny = 0
    span_count = 0
    try:
        blocks = page.get_text("dict").get("blocks", [])
        for block in blocks:
            if block.get("type") != 0:
                continue
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    text = span.get("text", "")
                    length = len(text.strip())
                    size = float(span.get("size", 0))
                    if not length or not isfinite(size) or size <= 0:
                        continue
                    sizes.append((size, length))
                    total += length
                    span_count += 1
                    if size < 7.5:
                        tiny += length
    except (AttributeError, TypeError, ValueError, RuntimeError):
        return 0, 0, None, 1.0
    if not total:
        return 0, span_count, None, 1.0
    target = max(1, int(total * .10))
    seen = 0
    percentile = None
    for size, weight in sorted(sizes):
        seen += weight
        if seen >= target:
            percentile = size
            break
    return total, span_count, percentile, tiny / total


def _has_parallel_columns(detections: list[dict], page_width: float) -> bool:
    boxes = []
    for detection in detections:
        if detection.get("class_name") not in {"text", "list", "ref_text"}:
            continue
        box = detection.get("display_bbox") or detection.get("bbox")
        if isinstance(box, (list, tuple)) and len(box) == 4:
            try:
                x0, y0, x1, y1 = map(float, box)
            except (TypeError, ValueError):
                continue
            if all(isfinite(value) for value in (x0, y0, x1, y1)) and x1 > x0 and y1 > y0:
                boxes.append((x0, y0, x1, y1))
    for index, left in enumerate(boxes):
        for right in boxes[index + 1:]:
            overlap = min(left[3], right[3]) - max(left[1], right[1])
            shorter = min(left[3] - left[1], right[3] - right[1])
            gap = max(left[0] - right[2], right[0] - left[2], 0.0)
            if shorter > 0 and overlap / shorter >= .20 and gap > max(16.0, page_width * .045):
                return True
    return False


def plan_resolution(page, settings, *, language: str = "und", diagnostics: dict | None = None,
                    layout: dict | None = None) -> ResolutionPlan:
    """Choose a render edge from page evidence; never downscale when detail is uncertain."""
    diagnostics = diagnostics or {}
    layout = layout or {}
    maximum = max(256, int(settings.glm_ocr_max_edge))
    reduced = min(maximum, max(256, int(getattr(settings, "glm_ocr_adaptive_min_edge", 1200))))
    intermediate = min(maximum, max(reduced, int(getattr(settings, "glm_ocr_adaptive_mid_edge", 1500))))
    features: dict = {"language": language or "und"}
    reasons: list[str] = []

    if not getattr(settings, "glm_ocr_adaptive_resolution", True) or reduced >= maximum:
        reasons.append("adaptive reduction disabled or no lower configured edge")
        return ResolutionPlan(maximum, maximum, "full", tuple(reasons), features)

    native_language = diagnostics.get("native_language") or {}
    script = native_language.get("script")
    known_script = LANGUAGE_SCRIPTS.get((language or "und").casefold())
    script = script or known_script or "und"
    direction = native_language.get("direction", "ltr")
    features.update(script=script, direction=direction,
                    native_health=diagnostics.get("health"), layout_status=layout.get("status"))
    hold_reasons = []
    if script != "latin" or direction != "ltr" or language in {"mul", "ar"}:
        hold_reasons.append("script, direction, or language is mixed or non-Latin")
    if diagnostics.get("appears_scanned") or diagnostics.get("mixed_content"):
        hold_reasons.append("scanned or mixed-content page")
    if diagnostics.get("health") == "absent":
        hold_reasons.append("no reliable native page structure")
    native_chars = max(1, int(diagnostics.get("native_chars") or 0))
    unmapped = int(diagnostics.get("native_unmapped_characters") or 0)
    features["native_unmapped_ratio"] = round(unmapped / native_chars, 4)
    if unmapped / native_chars > .10:
        hold_reasons.append("native text mapping is too damaged to confirm the visible script")

    detections = layout.get("detections") or []
    if layout.get("status") != "completed" or not detections:
        hold_reasons.append("complete layout evidence is unavailable")
    classes = sorted({item.get("class_name") for item in detections if item.get("class_name")})
    features["layout_classes"] = classes
    complex_classes = sorted(set(classes) - _PLAIN_LAYOUT)
    if complex_classes:
        hold_reasons.append("layout contains detail-sensitive regions: " + ", ".join(complex_classes))
    if _has_parallel_columns(detections, float(getattr(page.rect, "width", 0) or 0)):
        hold_reasons.append("multiple columns need full-page reading-order detail")

    char_count, span_count, p10_font, tiny_ratio = _span_metrics(page)
    try:
        drawings = len(page.get_drawings())
        images = len(page.get_images(full=True))
    except (AttributeError, RuntimeError):
        drawings, images = 0, 1
    density = float(diagnostics.get("text_density") or 0)
    image_coverage = float(diagnostics.get("image_coverage") or 0)
    features.update(native_span_chars=char_count, native_spans=span_count,
                    font_p10_pt=round(p10_font, 2) if p10_font is not None else None,
                    tiny_text_char_ratio=round(tiny_ratio, 4), drawings=drawings, images=images,
                    text_density=round(density, 2), image_coverage=round(image_coverage, 3))
    if char_count < 100 or span_count < 4:
        hold_reasons.append("insufficient native text-size evidence")
    if p10_font is None or p10_font < 7.5 or tiny_ratio > .02:
        hold_reasons.append("small text occupies a material part of the page")
    if density > 90:
        hold_reasons.append("dense text page")
    if image_coverage > .05 or images or drawings > 12:
        hold_reasons.append("images or vector content may contain fine detail")

    if hold_reasons:
        reasons.extend(hold_reasons)
        return ResolutionPlan(maximum, maximum, "full", tuple(reasons), features)

    language_confidence = float(native_language.get("confidence") or 0)
    features["language_confidence"] = round(language_confidence, 3)
    if language not in {"", "und", "mul"} and known_script == "latin" and language_confidence >= .6:
        reasons.append("single-column Latin prose with verified language and readable text size")
        return ResolutionPlan(reduced, maximum, "reduced", tuple(reasons), features)

    reasons.append("simple Latin layout, but language confidence is limited; use an intermediate render")
    return ResolutionPlan(intermediate, maximum, "intermediate", tuple(reasons), features)
