"""Run bounded, offline Arabic PaddleOCR inference on selected source PDF pages.

This is an evidence tool, not a processing entry point. It never writes beside the
source PDF; results and rendered overlays go only to the caller's output folder.
"""
from __future__ import annotations

import argparse
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import statistics
import unicodedata

import pymupdf
from rapidfuzz.distance import Levenshtein

from config.settings import Settings
from diagnostics.page_diagnostics import text_health
from layout.model import Line, ir_from_dict
from layout.reconstruct import xy_cut
from ocr import paddle
from utils import execution_audit
from utils.textutil import is_rtl, norm_ws


def normalized(text: str) -> str:
    return norm_ws(unicodedata.normalize("NFC", text))


def source_lines(page) -> list[Line]:
    rows = []
    for block in page.get_text("dict", sort=True).get("blocks", []):
        for line in block.get("lines", []):
            text = "".join(span.get("text", "") for span in line.get("spans", []))
            if text.strip():
                rows.append(Line(text, tuple(line["bbox"]), source="native", rtl=is_rtl(text)))
    return rows


def box_iou(a, b) -> float:
    ix0, iy0, ix1, iy1 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
    area_a = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    area_b = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    union = area_a + area_b - inter
    return inter / union if union else 0.0


def align_lines(expected: list[Line], actual: list[Line], threshold: float = .25) -> list[tuple[int, int, float]]:
    candidates = sorted(((box_iou(source.bbox, found.bbox), source_index, found_index)
                         for source_index, source in enumerate(expected)
                         for found_index, found in enumerate(actual)), reverse=True)
    used_source, used_found, matches = set(), set(), []
    for score, source_index, found_index in candidates:
        if score < threshold:
            break
        if source_index in used_source or found_index in used_found:
            continue
        used_source.add(source_index)
        used_found.add(found_index)
        matches.append((source_index, found_index, score))
    return matches


def line_metrics(expected: list[Line], actual: list[Line]) -> dict:
    matches = align_lines(expected, actual)
    used_source = {source for source, _, _ in matches}
    used_actual = {found for _, found, _ in matches}
    char_edits = word_edits = reference_chars = reference_words = 0
    for source_index, found_index, _ in matches:
        reference, output = normalized(expected[source_index].text), normalized(actual[found_index].text)
        char_edits += Levenshtein.distance(reference, output)
        word_edits += Levenshtein.distance(reference.split(), output.split())
        reference_chars += len(reference)
        reference_words += len(reference.split())
    for source_index, source in enumerate(expected):
        if source_index not in used_source:
            text = normalized(source.text)
            char_edits += len(text)
            word_edits += len(text.split())
            reference_chars += len(text)
            reference_words += len(text.split())
    for found_index, found in enumerate(actual):
        if found_index not in used_actual:
            text = normalized(found.text)
            char_edits += len(text)
            word_edits += len(text.split())
    return {
        "cer": round(char_edits / max(1, reference_chars), 6),
        "wer": round(word_edits / max(1, reference_words), 6),
        "matched_lines": len(matches), "source_lines": len(expected), "detected_lines": len(actual),
        "matching_rule": "one-to-one greedy maximum bbox IoU >= 0.25; unmatched source and OCR lines count as deletions/insertions",
    }


def box_metrics(expected: list[Line], actual: list[Line]) -> dict:
    matches = align_lines(expected, actual)
    scores = [score for _, _, score in matches]
    return {"source_lines": len(expected), "detected_lines": len(actual),
            "matched_lines_iou_ge_0_25": len(matches),
            "mean_matched_iou": round(statistics.mean(scores), 4) if scores else None,
            "source_line_match_recall": round(len(matches) / max(1, len(expected)), 4)}


def order_metrics(expected: list[Line], actual: list[Line], width: float) -> dict:
    expected_order = ordered_lines(expected, width)
    actual_order = ordered_lines(actual, width)
    matches = align_lines(expected_order, actual_order)
    ordered_ranks = [source_index for source_index, _, _ in sorted(matches, key=lambda row: row[1])]
    pairs = len(ordered_ranks) * (len(ordered_ranks) - 1) // 2
    inversions = sum(ordered_ranks[left] > ordered_ranks[right]
                     for left in range(len(ordered_ranks)) for right in range(left + 1, len(ordered_ranks)))
    return {"matched_lines": len(ordered_ranks), "pairwise_order_concordance":
            round(1 - inversions / pairs, 4) if pairs else None,
            "meaning": "Spatial line-order concordance against source PDF text line boxes using the application xy_cut RTL ordering."}


def source_reference(page) -> dict:
    text = page.get_text("text", sort=True) or ""
    health = text_health(text)
    # The native Unicode layer is not an accuracy reference if decoding is damaged.
    healthy = (health["chars"] > 0 and health["ctrl"] == 0 and health["pua"] == 0
               and health["moji"] == 0 and "\ufffd" not in text)
    return {"health": health, "usable_for_cer_wer": healthy}


def ordered_lines(lines: list[Line], width: float) -> list[Line]:
    if not lines:
        return []
    heights = [max(1.0, line.bbox[3] - line.bbox[1]) for line in lines]
    groups = xy_cut(lines, statistics.median(heights), width, True)
    return [line for group in groups for line in group]


def save_overlay(page, lines: list[Line], path: Path, dpi: int) -> None:
    from PIL import Image, ImageDraw

    scale = dpi / 72
    pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
    image = Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)
    draw = ImageDraw.Draw(image)
    for index, line in enumerate(lines, 1):
        x0, y0, x1, y1 = (round(value * scale) for value in line.bbox)
        draw.rectangle((x0, y0, x1, y1), outline=(220, 45, 35), width=max(2, dpi // 100))
        draw.text((x0, max(0, y0 - 18)), str(index), fill=(20, 70, 160))
    image.save(path, format="PNG", optimize=True)


def pipeline_smoke(source_page, source_name: str, page_number: int, out: Path, settings: Settings) -> dict:
    """Exercise real OCR -> IR -> XML -> page-faithful PPTX on a raster copy of one source page."""
    from agents.orchestrator import process_pdf
    from lxml import etree
    from powerpoint.from_pdf import render_presentation
    from pptx import Presentation
    from pptx.oxml.ns import qn
    from utils.logs import AuditLog
    from xml_engine.validate import validate_xml

    folder = out / "downstream-pipeline"
    fixture_dir, output_dir = folder / "fixture", folder / "output"
    work_dir, log_dir = folder / "work", folder / "logs"
    for directory in (fixture_dir, output_dir, work_dir, log_dir):
        directory.mkdir(parents=True, exist_ok=True)
    fixture = fixture_dir / f"{Path(source_name).stem}-page-{page_number:04d}-raster.pdf"
    pixmap = source_page.get_pixmap(dpi=settings.ocr_arabic_dpi, alpha=False)
    with pymupdf.open() as raster_pdf:
        target = raster_pdf.new_page(width=source_page.rect.width, height=source_page.rect.height)
        target.insert_image(target.rect, stream=pixmap.tobytes("png"))
        raster_pdf.save(fixture)

    isolated = replace(settings, ocr_backend="paddleocr", ocr_language="ar", paddle_ocr_lang="",
                        ocr_preprocessing="original", doclayout_enabled=False, docling_enabled=False,
                        use_cache=False, resume=False)
    result = process_pdf(fixture, isolated, output_dir, work_dir,
                         AuditLog(log_dir / "audit.jsonl"), document_id=f"c7-{source_name}-p{page_number}")
    xml_path = output_dir / f"{fixture.stem}.xml"
    if not xml_path.is_file():
        raise RuntimeError("The isolated Arabic OCR pipeline did not produce its XML artifact.")
    xml_data = xml_path.read_bytes()
    validation = validate_xml(xml_data, 1, isolated)
    xml_root = etree.fromstring(xml_data)
    xml_text = "".join(xml_root.itertext())
    page_node = xml_root.find("page")

    ir_path = work_dir / "ir" / f"{fixture.stem}.json"
    if not ir_path.is_file():
        raise RuntimeError("The isolated Arabic OCR pipeline did not retain its IR for the presentation smoke test.")
    ir = ir_from_dict(json.loads(ir_path.read_text(encoding="utf-8")))
    pptx_path = output_dir / f"{fixture.stem}.pptx"
    deck_result = render_presentation(ir, pptx_path)
    deck = Presentation(pptx_path)
    notes = deck.slides[0].notes_slide.notes_text_frame
    note_text = notes.text if notes else ""
    rtl_note_paragraphs = []
    if notes:
        for paragraph in notes.paragraphs:
            props = paragraph._p.find(qn("a:pPr"))
            content = "".join(node.text or "" for node in paragraph._p.iter(qn("a:t")))
            if any("\u0600" <= char <= "\u06ff" for char in content):
                rtl_note_paragraphs.append(bool(props is not None and props.get("rtl") in {"1", "true"}))
    return {
        "source_page_used_as_read_only_raster": str(fixture),
        "processing_ok": result.get("ok"), "validation": validation,
        "xml_path": str(xml_path), "xml_bytes": len(xml_data),
        "xml_contains_arabic": any("\u0600" <= char <= "\u06ff" for char in xml_text),
        "xml_page_direction": page_node.get("dir") if page_node is not None else None,
        "xml_sha256": hashlib.sha256(xml_data).hexdigest(),
        "pptx_path": str(pptx_path), "pptx_bytes": pptx_path.stat().st_size,
        "pptx_slides": len(deck.slides), "pptx_result": deck_result,
        "pptx_notes_contain_arabic": any("\u0600" <= char <= "\u06ff" for char in note_text),
        "pptx_rtl_note_paragraphs": rtl_note_paragraphs,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Read-only source PDF")
    parser.add_argument("--pages", type=int, nargs="+", help="One-based pages to evaluate")
    parser.add_argument("--reuse-report", type=Path,
                        help="Re-score a prior run's saved detections against the unchanged source PDF without rerunning OCR")
    parser.add_argument("--pipeline", type=int,
                        help="Also run one isolated OCR-to-XML/PPTX integration check for the selected source page")
    parser.add_argument("--out", type=Path, required=True, help="New or empty evidence directory")
    parser.add_argument("--dpi", type=int, default=300)
    args = parser.parse_args()
    if not args.source.is_file():
        parser.error("The source PDF must exist.")
    if args.pages and any(number < 1 for number in args.pages):
        parser.error("Page numbers are one-based positive integers.")
    if not args.reuse_report and not args.pages:
        parser.error("Provide --pages for an inference run or --reuse-report to score prior detections.")
    if args.out.exists() and any(args.out.iterdir()):
        parser.error("Choose an empty output directory so evidence is never overwritten.")
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "overlays").mkdir(exist_ok=True)

    if args.reuse_report:
        report = json.loads(args.reuse_report.read_text(encoding="utf-8"))
        digest = hashlib.sha256(args.source.read_bytes()).hexdigest()
        if report.get("source_sha256") != digest:
            raise SystemExit("The saved detections and source PDF hashes do not match.")
        with pymupdf.open(args.source) as source:
            for row in report["pages"]:
                page = source[row["page"] - 1]
                reference = source_reference(page)
                expected = source_lines(page)
                found = [Line(item["text"], tuple(item["bbox_pdf_points"]),
                              rtl=bool(item.get("rtl"))) for item in row["detections"]]
                row["reference_health"] = reference["health"]
                row["reference_status"] = ("embedded_text_layer" if reference["usable_for_cer_wer"]
                                            else "unusable_decoding; CER/WER omitted")
                row["metrics"] = line_metrics(expected, found) if reference["usable_for_cer_wer"] else None
                row["bbox_alignment"] = box_metrics(expected, found)
                row["reading_order"] = order_metrics(expected, found, page.rect.width)
                executions = row.get("execution", {}).get("execution_records", [])
                row["actual_inference_verified"] = bool(executions) and all(
                    record.get("provider") == "paddleocr"
                    and record.get("model") == paddle.ARABIC_RECOGNIZER
                    and record.get("executed") is True
                    and record.get("response_status") == "received"
                    for record in executions)
                row["actual_engine"] = "paddleocr" if row["actual_inference_verified"] else None
                row["actual_model"] = paddle.ARABIC_RECOGNIZER if row["actual_inference_verified"] else None
                if args.pipeline == row["page"]:
                    row["downstream_pipeline"] = pipeline_smoke(page, args.source.name, row["page"],
                                                                 args.out, Settings())
        if args.pipeline and not any(row["page"] == args.pipeline for row in report["pages"]):
            raise SystemExit("The requested downstream page is not present in the reused inference report.")
        report["metrics"] = (
            "Source text is scored only when the original PDF's embedded Unicode layer passes the health gate. "
            "CER/WER are computed on one-to-one geometry-matched text lines (greedy maximum bbox IoU >= 0.25); "
            "unmatched reference/output lines count as deletions/insertions. Bbox IoU and pairwise geometric "
            "reading-order concordance are reported separately. Confidence is not accuracy.")
        target = args.out / "report.json"
        target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"scored_report": str(target), "pages": [
            {"page": row["page"], "metrics": row["metrics"], "bbox_alignment": row["bbox_alignment"],
             "reading_order": row["reading_order"]} for row in report["pages"]]}, ensure_ascii=True), flush=True)
        return 0

    settings = replace(Settings(), paddle_ocr_lang="", ocr_preprocessing="original")
    status = paddle.readiness(settings, "ar")
    if not status["ready"]:
        raise SystemExit(f"Arabic PaddleOCR is not ready: {status['reason']}")
    report = {
        "source_name": args.source.name,
        "source_sha256": hashlib.sha256(args.source.read_bytes()).hexdigest(),
        "source_mutated": False, "model_status": status,
        "method": "Direct Arabic PaddleOCR adapter, explicit local detector/recognizer paths, CPU worker, external network blocked.",
        "metrics": "Source text is scored only when the original PDF's embedded Unicode layer passes the health gate. CER/WER are computed on geometry-matched text lines; bbox overlap and geometric reading order are reported separately.",
        "pages": [],
    }
    recognizer = paddle.PaddleOCR(settings)
    try:
        with pymupdf.open(args.source) as source:
            if any(number > source.page_count for number in args.pages):
                raise SystemExit("A requested page is outside the PDF.")
            for number in args.pages:
                page = source[number - 1]
                reference = source_reference(page)
                with execution_audit.scope(f"c7-{args.source.stem}-p{number}",
                                           hashlib.sha256(f"{report['source_sha256']}:{number}".encode()).hexdigest()) as trace:
                    result = recognizer.recognise(page, "ar", args.dpi)
                lines = ordered_lines(result.lines, page.rect.width)
                reference_lines = source_lines(page)
                text = "\n".join(line.text for line in lines)
                row = {
                    "page": number, "page_rect": list(page.rect), "rotation": page.rotation,
                    "actual_engine": result.engine, "actual_model": result.model,
                    "actual_inference_verified": result.engine == "paddleocr"
                                                 and result.model == paddle.ARABIC_RECOGNIZER,
                    "reference_health": reference["health"],
                    "reference_status": "embedded_text_layer" if reference["usable_for_cer_wer"]
                                        else "unusable_decoding; CER/WER omitted",
                    "metrics": line_metrics(reference_lines, result.lines) if reference["usable_for_cer_wer"] else None,
                    "bbox_alignment": box_metrics(reference_lines, lines),
                    "reading_order": order_metrics(reference_lines, result.lines, page.rect.width),
                    "reading_order_lines": [line.text for line in lines],
                    "recognized_text": text,
                    "detections": [{"text": line.text, "bbox_pdf_points": list(line.bbox),
                                    "confidence_not_accuracy": line.conf, "rtl": line.rtl}
                                   for line in result.lines],
                    "execution": {"worker_load_seconds": result.raw.get("worker_load_seconds"),
                                  "inference_seconds": result.raw.get("inference_seconds"),
                                  "runtime": result.raw.get("runtime"),
                                  "execution_records": trace["executions"]},
                }
                report["pages"].append(row)
                save_overlay(page, result.lines, args.out / "overlays" / f"page-{number:04d}.png", args.dpi)
                (args.out / f"page-{number:04d}.txt").write_text(text, encoding="utf-8")
                (args.out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                                      encoding="utf-8")
                if args.pipeline == number:
                    recognizer.close()
                    row["downstream_pipeline"] = pipeline_smoke(page, args.source.name, number, args.out, settings)
                    (args.out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                                          encoding="utf-8")
                print(json.dumps({"page": number, "detections": len(result.lines),
                                  "load_seconds": result.raw.get("worker_load_seconds"),
                                  "inference_seconds": result.raw.get("inference_seconds"),
                                  "metrics": row["metrics"], "bbox_alignment": row["bbox_alignment"],
                                  "runtime": result.raw.get("runtime"),
                                  "downstream_pipeline": row.get("downstream_pipeline")}, ensure_ascii=True), flush=True)
    finally:
        recognizer.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
