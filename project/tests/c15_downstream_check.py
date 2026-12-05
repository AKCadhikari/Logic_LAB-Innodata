"""Run an isolated native table through extraction, repair and final export."""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
PROJECT = ROOT / "project"
sys.path.insert(0, str(PROJECT))


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(output: Path) -> dict:
    import pymupdf
    from lxml import etree
    from pptx import Presentation
    from pptx.util import Inches

    from config.settings import Settings
    from agents.orchestrator import process_pdf
    from layout.model import ir_from_dict
    from main import publish_batch_document
    from utils.logs import AuditLog
    from xml_engine.validate import validate_xml

    output = output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    inputs, extraction_dir, work_dir, delivery_dir, logs = (
        output / "input", output / "extraction", output / "work", output / "delivered", output / "logs")
    for folder in (inputs, extraction_dir, work_dir, delivery_dir, logs):
        folder.mkdir(parents=True, exist_ok=True)
    pdf_path = inputs / "c15-native-table.pdf"
    source_pptx = inputs / "c15-source-presentation.pptx"

    with pymupdf.open() as pdf:
        page = pdf.new_page(width=595, height=842)
        page.insert_text((55, 70), "Table 1. Source-grounded multilingual measurements", fontsize=14)
        page.insert_text((55, 105), "Values shown in the source table are authoritative.", fontsize=10)
        left, middle, right = 90, 300, 510
        top, row_height = 175, 52
        bottom = top + 3 * row_height
        for x in (left, middle, right):
            page.draw_line((x, top), (x, bottom), color=(0.15, 0.15, 0.15), width=0.8)
        for y in (top, top + row_height, top + 2 * row_height, bottom):
            page.draw_line((left, y), (right, y), color=(0.15, 0.15, 0.15), width=0.8)
        rows = [("API 42", "Symbol"), ("12.5", "Value 123"), ("$50", "Total")]
        insertion = []
        for row, (ltr, rtl) in enumerate(rows):
            y0 = top + row * row_height
            font_name = "hebo" if row == 0 else "helv"
            page.insert_text((left + 8, y0 + 22), ltr, fontsize=12, fontname=font_name)
            page.insert_text((middle + 8, y0 + 40), rtl, fontsize=12, fontname=font_name)
            insertion.append({"row": row, "left_text": ltr, "right_text": rtl})
        pdf.save(pdf_path)

    with pymupdf.open(pdf_path) as pdf:
        source_text = pdf[0].get_text("text")
        if any(token not in source_text for token in ("API 42", "12.5", "$50", "Symbol", "Value 123", "Total")):
            raise RuntimeError("The fixture PDF text layer does not contain the independently specified table text.")

    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    table = slide.shapes.add_table(3, 2, Inches(0.8), Inches(1.5), Inches(8.4), Inches(2.6)).table
    source_deck_rows = [("API 42", "Symbol"), ("12.5", "Value 128"), ("$50", "Total")]
    for row, values in enumerate(source_deck_rows):
        for col, value in enumerate(values):
            cell = table.cell(row, col)
            cell.text = value
            cell.margin_left = Inches(0.06)
            cell.margin_right = Inches(0.06)
    presentation.save(source_pptx)

    settings = Settings(schema_profile="brief", ocr_enabled=False, doclayout_enabled=False,
                        docling_enabled=False, pp_structure_v3_enabled=False,
                        use_cache=False, resume=False, workspace_workers=1)
    audit = AuditLog(logs / "audit.jsonl")
    extraction = process_pdf(pdf_path, settings, extraction_dir, work_dir, audit)
    if not extraction.get("ok"):
        raise RuntimeError(f"Native extraction failed: {extraction.get('error')}")
    ir_path = work_dir / "ir" / f"{pdf_path.stem}.json"
    ir = ir_from_dict(json.loads(ir_path.read_text(encoding="utf-8")))
    source_tables = [block for page_ir in ir.pages for block in page_ir.blocks if block.tag == "table"]
    if not source_tables:
        raise RuntimeError("The generated PDF did not produce a native table block.")
    extraction_record = {**extraction, "source_review_approved": True}
    result, amendment = publish_batch_document(pdf_path, extraction_record, [source_pptx], delivery_dir,
                                               work_dir, settings, audit)
    if not result.get("outputs", {}).get("xml") or not result.get("outputs", {}).get("pptx"):
        raise RuntimeError(f"The isolated export did not deliver both artifacts: {result.get('error')}")

    xml_path = Path(result["outputs"]["xml"]["path"])
    pptx_path = Path(result["outputs"]["pptx"]["path"])
    xml_bytes = xml_path.read_bytes()
    root = etree.fromstring(xml_bytes)
    xml_table = root.find(".//table")
    xml_rows = [["".join(cell.itertext()) for cell in row] for row in xml_table.findall(".//tr")]
    bold_header_runs = ["".join(node.itertext()) for node in root.xpath(".//thead/tr/th/strong")]
    xml_validation = validate_xml(xml_bytes, 1, settings)
    repaired = Presentation(pptx_path)
    delivered_table = next(shape.table for shape in repaired.slides[0].shapes if shape.has_table)
    delivered_cell = delivered_table.cell(1, 1).text
    summary = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "isolated_source_pdf": str(pdf_path), "source_pdf_sha256": _sha(pdf_path),
        "source_pptx": str(source_pptx), "source_pptx_sha256": _sha(source_pptx),
        "native_extraction_ok": extraction["ok"],
        "native_source_table_count": len(source_tables),
        "native_table_source": source_tables[0].source,
        "native_table_cell_count": len(source_tables[0].cells),
        "native_table_bold_header_cells": [cell.text for cell in source_tables[0].cells
                                            if cell.row == 0 and any(span.bold for span in cell.spans)],
        "native_table_cells_by_geometry": [
            {"row": cell.row, "column": cell.col, "text": cell.text,
             "bbox": cell.bbox, "inline_runs": len(cell.spans)} for cell in source_tables[0].cells],
        "pdf_insert_htmlbox": insertion,
        "delivered_status": result.get("status"),
        "xml_path": str(xml_path), "xml_sha256": _sha(xml_path),
        "pptx_path": str(pptx_path), "pptx_sha256": _sha(pptx_path),
        "xml_utf8_declaration": xml_bytes.splitlines()[0].decode("ascii"),
        "xml_schema_valid": xml_validation["xsd"]["valid"],
        "xml_validation_issues": xml_validation["issues"],
        "serialized_table_dir": xml_table.get("dir"),
        "serialized_rows": xml_rows,
        "serialized_bold_header_runs": bold_header_runs,
        "correction_status": amendment.get("status") if amendment else None,
        "corrections_applied": amendment.get("applied", 0) if amendment else 0,
        "corrections_reviewed": amendment.get("review", 0) if amendment else 0,
        "corrected_pptx_cell": delivered_cell,
        "corrupted_source_pptx_cell": source_deck_rows[1][1],
        "source_cell_restored": delivered_cell == "Value 123",
        "physical_delivery_verified": xml_path.is_file() and pptx_path.is_file(),
        "bold_header_styles_preserved": bold_header_runs == ["API 42", "Symbol"],
        "output_files": [{"path": str(path), "bytes": path.stat().st_size, "sha256": _sha(path)}
                         for path in (xml_path, pptx_path)],
    }
    report_path = output / "c15-downstream-evidence.json"
    summary["acceptance"] = "passed" if all((
        summary["native_extraction_ok"], summary["native_source_table_count"] == 1,
        summary["delivered_status"] in {"completed", "completed_with_warnings"},
        summary["xml_schema_valid"], not summary["xml_validation_issues"],
        summary["physical_delivery_verified"], summary["source_cell_restored"],
        summary["corrections_applied"] >= 1, summary["bold_header_styles_preserved"],
    )) else "failed"
    report_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if summary["acceptance"] != "passed":
        raise RuntimeError(f"C15 downstream acceptance did not pass; inspect {report_path}")
    return {"report": str(report_path), **summary}


if __name__ == "__main__":
    target = ROOT / "artifacts" / "verification" / "c15" / ("pipeline-" + uuid4().hex[:8])
    print(json.dumps(run(target), ensure_ascii=False, indent=2))
