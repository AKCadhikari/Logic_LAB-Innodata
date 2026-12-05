"""Bounded GLM corroboration for a scan with one independently detected region."""
from __future__ import annotations

from dataclasses import replace

import pymupdf
from rapidfuzz import fuzz

from layout.region_association import coverage
from ocr import glm
from ocr.preprocessing import prepare
from ocr.recognition import RecognitionError
from utils import execution_audit as audit
from utils.textutil import norm_ws


TEXT_REGIONS = {"text", "title", "ref_text", "aside_text", "header", "footer", "page_number",
                "image_caption", "table_caption", "image_footnote", "table_footnote", "page_footnote", "list"}


def single_region(layout, settings):
    if not settings.glm_ocr_layout_recovery or (layout or {}).get("status") != "completed":
        return None
    regions = [region for region in layout.get("detections", ()) if region.get("confidence", 0) >= .65]
    if any(region.get("class_name") in {"equation", "equation_block", "algorithm", "code", "image", "image_block"}
           for region in regions):
        return None
    tables = [region for region in regions if region.get("class_name") == "table"]
    text = sorted((region for region in regions if region.get("class_name") in TEXT_REGIONS),
                  key=lambda region: region["confidence"], reverse=True)
    if tables:
        if len(tables) == 1 and all(coverage(item["bbox"], tables[0]["bbox"]) >= .90 for item in text):
            return tables[0]
        return None
    distinct = []
    for item in text:
        if not any(min(coverage(item["bbox"], prior["bbox"]), coverage(prior["bbox"], item["bbox"])) >= .85
                   for prior in distinct):
            distinct.append(item)
    if len(distinct) != 1:
        return None
    return distinct[0]


def corroborate(page, result, settings, region, language, native_text, validate):
    """Return a checked alternative and diagnostics without replacing the original reading."""
    bounds = pymupdf.Rect(region["bbox"])
    mode = "table" if region["class_name"] == "table" else "text"
    padding = min(12, max(3, bounds.height * .13))
    clip = tuple(bounds + (-padding, -padding, padding, padding))
    image = prepare(page, max(settings.ocr_dpi, 260), settings, language=language, region=clip, kind=mode,
                    max_edge=max(256, settings.glm_ocr_max_edge))
    metadata = {"region_id": region["id"], "region_bbox": list(bounds), "task": mode,
                "preprocessing": image.details, "issues": [], "execution_ids": []}
    # Keep one bounded attempt so a difficult crop cannot add another full page timeout.
    bounded = replace(settings, glm_ocr_timeout_s=min(settings.glm_ocr_timeout_s, 45))
    try:
        with audit.details(preprocessing=image.details, layout_region_id=region["id"]):
            alternative = glm.recognise_image(image.png(), page.number + 1, bounded, mode,
                                              input_reference=f"pdf/page/{page.number + 1}/{region['id']}")
    except RecognitionError as error:
        metadata.update(status=error.status, issues=[str(error)])
        return None, metadata
    alternative.raw["preprocessing"] = image.details
    issues = validate(alternative, native_text)
    original = norm_ws(result.text())
    candidate = norm_ws(alternative.text())
    metadata.update(status="rejected" if issues else "compared", issues=issues,
                    execution_ids=alternative.execution_ids,
                    similarity=round(fuzz.ratio(original, candidate) / 100, 4),
                    exact_agreement=original == candidate)
    for block in alternative.blocks:
        block.source_reference["ocr_input_region"] = region["id"]
        block.source_reference["ocr_input_region_bbox"] = list(bounds)
    if len(alternative.blocks) == 1 and not alternative.lines:
        alternative.blocks[0].bbox = tuple(bounds)
        alternative.blocks[0].source_reference["geometry_precision"] = "layout-region"
    return alternative, metadata
