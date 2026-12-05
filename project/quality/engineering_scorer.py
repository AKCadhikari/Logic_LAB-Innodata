"""Source-grounded estimate of the published Engineering XML score.

The evaluator's report publishes the axis weights, bbox/text alignment gates,
and per-golden-element denominator, but not its executable scoring code. This
module mirrors those published rules and labels the unprovided axis formulas
as estimates; it must not be presented as an official mark.
"""
from __future__ import annotations

import re
from pathlib import Path

from lxml import etree
from rapidfuzz import fuzz


WEIGHTS = {
    "text_fidelity": 0.30,
    "classification": 0.20,
    "inline_markup": 0.15,
    "structure": 0.15,
    "tag": 0.12,
    "coverage": 0.08,
}
SEMANTIC_TAGS = {
    "p", "li", "h1", "h2", "h3", "h4", "h5", "h6", "reference",
    "title", "th", "td", "table", "figure", "figure_wrap", "img",
    "figcaption", "caption", "page_header", "page_footer", "header",
    "footer", "list", "ol", "ul", "blockquote", "pre", "algorithm",
    "equation", "formula", "footnote", "footnote_ref", "aside",
}
INLINE_TAGS = {
    "strong", "em", "u", "del", "ins", "sup", "sub", "br", "code",
    "a", "span", "all-caps", "small-caps", "fragment",
    "bold", "italic", "underline",
}
_WS = re.compile(r"\s+")


def _tag(node: etree._Element) -> str:
    return etree.QName(node).localname.casefold()


def _text(node: etree._Element) -> str:
    if _tag(node) == "img":
        # Image alternatives are visual metadata, not OCR text units.
        return ""
    else:
        value = "".join(node.itertext())
    return _WS.sub(" ", value).strip()


def _box(node: etree._Element) -> tuple[float, float, float, float] | None:
    raw = node.get("bbox")
    if raw:
        parts = re.split(r"[,;\s]+", raw.strip())
    else:
        parts = [node.get(key) for key in ("x0", "y0", "x1", "y1")]
    try:
        if len(parts) == 4 and all(part is not None for part in parts):
            values = tuple(float(value) for value in parts)
            if values[0] < values[2] and values[1] < values[3]:
                return values  # type: ignore[return-value]
    except (TypeError, ValueError):
        pass
    return None


def _page(node: etree._Element) -> str | None:
    current = node
    while current is not None:
        value = current.get("page") or current.get("num") or current.get("n")
        if value is not None:
            return value
        current = current.getparent()
    return None


def _iou(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    x0, y0 = max(a[0], b[0]), max(a[1], b[1])
    x1, y1 = min(a[2], b[2]), min(a[3], b[3])
    intersection = max(0.0, x1 - x0) * max(0.0, y1 - y0)
    area_a = (a[2] - a[0]) * (a[3] - a[1])
    area_b = (b[2] - b[0]) * (b[3] - b[1])
    return intersection / max(area_a + area_b - intersection, 1e-9)


def _markup(node: etree._Element) -> tuple[str, ...]:
    return tuple(_tag(child) for child in node.iterdescendants()
                 if isinstance(child.tag, str) and _tag(child) in INLINE_TAGS)


def _nodes(root: etree._Element) -> list[dict]:
    result = []
    for order, node in enumerate(root.iter()):
        if not isinstance(node.tag, str) or _tag(node) not in SEMANTIC_TAGS:
            continue
        box = _box(node)
        if box is None:
            continue
        text = _text(node)
        # An image is a semantic visual element even when its alt is empty.
        if not text and _tag(node) != "img":
            continue
        ancestors = []
        for parent in node.iterancestors():
            if isinstance(parent.tag, str) and _tag(parent) in (SEMANTIC_TAGS | {"section", "body"}):
                ancestors.append((_tag(parent), parent.get("kind", "")))
        result.append({
            "node": node, "tag": _tag(node), "kind": node.get("kind"),
            "text": text, "page": _page(node), "box": box,
            "markup": _markup(node), "ancestors": tuple(reversed(ancestors)),
            "order": order,
        })
    return result


def _parse(path_or_bytes) -> etree._Element:
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, dtd_validation=False)
    if isinstance(path_or_bytes, bytes):
        return etree.fromstring(path_or_bytes, parser=parser)
    return etree.parse(str(Path(path_or_bytes)), parser=parser).getroot()


def compare(predicted, reference, *, iou_threshold: float = 0.5,
            text_threshold: float = 0.85) -> dict:
    """Compare XML using published alignment gates and weighted axis estimate."""
    gold_root, pred_root = _parse(reference), _parse(predicted)
    gold, pred = _nodes(gold_root), _nodes(pred_root)
    candidates = []
    for gi, expected in enumerate(gold):
        for pi, actual in enumerate(pred):
            if expected["page"] != actual["page"]:
                continue
            overlap = _iou(expected["box"], actual["box"])
            if overlap < iou_threshold:
                continue
            text_score = (fuzz.ratio(expected["text"], actual["text"]) / 100.0
                          if expected["text"] and actual["text"] else 1.0
                          if not expected["text"] and not actual["text"] else 0.0)
            if expected["text"] and actual["text"] and text_score < text_threshold:
                continue
            candidates.append((-(overlap + text_score), -text_score, gi, pi, overlap, text_score))
    candidates.sort()
    matched_gold: dict[int, tuple[int, float, float]] = {}
    matched_pred: set[int] = set()
    for _, _, gi, pi, overlap, text_score in candidates:
        if gi in matched_gold or pi in matched_pred:
            continue
        matched_gold[gi] = (pi, overlap, text_score)
        matched_pred.add(pi)

    count = len(gold)
    matched_count = len(matched_gold)
    scores = {name: 0.0 for name in WEIGHTS}
    if count:
        scores["coverage"] = matched_count / count
        scores["text_fidelity"] = sum(item[2] for item in matched_gold.values()) / count
        scores["tag"] = sum(gold[gi]["tag"] == pred[pi]["tag"]
                             for gi, (pi, _, _) in matched_gold.items()) / count
        classified_gold = sum(bool(item["kind"]) for item in gold)
        if classified_gold:
            scores["classification"] = sum(
                bool(gold[gi]["kind"]) and gold[gi]["kind"] == pred[pi]["kind"]
                for gi, (pi, _, _) in matched_gold.items()) / classified_gold
        markup_hits = sum(gold[gi]["markup"] == pred[pi]["markup"]
                          for gi, (pi, _, _) in matched_gold.items())
        scores["inline_markup"] = markup_hits / count
        structure_hits = 0
        aligned_order = sorted(matched_gold.items())
        pred_rank = {}
        pages = {item["page"] for item in gold}
        for page in pages:
            page_predictions = sorted(pi for gi, (pi, _, _) in matched_gold.items()
                                      if gold[gi]["page"] == page)
            pred_rank.update({(page, pi): rank for rank, pi in enumerate(page_predictions)})
        for gi, (pi, _, _) in matched_gold.items():
            expected_parent = gold[gi]["ancestors"]
            actual_parent = pred[pi]["ancestors"]
            # This proxy checks semantic ancestor tag paths and relative order
            # among matched siblings; the evaluator's unpublished exact formula
            # may differ.
            if expected_parent != actual_parent:
                continue
            expected_prior = sum(1 for other_gi, _ in aligned_order
                                 if other_gi < gi and gold[other_gi]["page"] == gold[gi]["page"])
            actual_prior = pred_rank[(gold[gi]["page"], pi)]
            if expected_prior == actual_prior:
                structure_hits += 1
        scores["structure"] = structure_hits / count

    active_weights = dict(WEIGHTS)
    if not any(item["kind"] for item in gold):
        active_weights.pop("classification")
        remainder = sum(active_weights.values())
        active_weights = {name: weight / remainder for name, weight in active_weights.items()}
    estimate = sum(scores[name] * weight for name, weight in active_weights.items())
    details = []
    for gi, expected in enumerate(gold):
        match = matched_gold.get(gi)
        details.append({
            "gold_tag": expected["tag"], "gold_kind": expected["kind"],
            "gold_page": expected["page"], "gold_text": expected["text"][:180],
            "matched": match is not None,
            "pred_tag": pred[match[0]]["tag"] if match else None,
            "pred_kind": pred[match[0]]["kind"] if match else None,
            "text_similarity": round(match[2], 4) if match else None,
            "bbox_iou": round(match[1], 4) if match else None,
        })
    return {
        "status": "independent_estimate_not_official",
        "alignment": {"bbox_iou_min": iou_threshold, "text_similarity_min": text_threshold},
        "weights": active_weights,
        "axis_scores": {name: round(value, 4) for name, value in scores.items()},
        "estimated_weighted_score_0_to_1": round(estimate, 4),
        "estimated_mark_out_of_30": round(estimate * 30, 3),
        "gold_elements": count, "candidate_elements": len(pred),
        "aligned_elements": matched_count,
        "unmatched_gold_elements": count - matched_count,
        "unmatched_candidate_elements": len(pred) - matched_count,
        "gold_kind_coverage": sum(bool(item["kind"]) for item in gold) / max(count, 1),
        "matches": details,
    }
