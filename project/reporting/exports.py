"""Publish versioned document outputs and a report for each export attempt."""
from __future__ import annotations

import json
import logging
import re
from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from time import monotonic
from zipfile import ZIP_DEFLATED, ZipFile

import pymupdf

from diagnostics.profile import BLOCK_LANGUAGE_WARNING, PAGE_LANGUAGE_WARNING
from powerpoint.package import validate_deck
from powerpoint.language import presentation_language_report
from xml_engine.assets import inspect_assets, relative_path, validate_archive
from quality.conformance import tree
from lxml import etree
from xml_engine.serializer import to_xml
from xml_engine.validate import validate_xml, verify_unicode
from xml_engine.completeness import compare_content
from quality.source_validation import (CRITICAL, NOT_EXECUTED, RECOVERABLE, reconcile_native_reading_order,
                                       source_review_checks, validation_report)
from reporting.execution import reports as execution_reports


def output_stem(filename: str) -> str:
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", PureWindowsPath(filename).stem).strip(" .")
    stem = stem[:100].rstrip(" .") or "document"
    return f"_{stem}" if PureWindowsPath(stem).is_reserved() else stem


def requires_manual_review(extraction: dict, completeness: dict) -> bool:
    quality = extraction.get("multilingual_validation", {})
    unresolved_source = completeness.get("source_review") and not extraction.get("source_review_approved")
    return bool(quality.get("blocking_pages") or completeness.get("issues") or unresolved_source)


def _accepted_ocr_language_warning(page) -> bool:
    if not page.requires_review or page.source != "ocr":
        return False
    ocr = page.diag.get("ocr", {})
    reasons = set(page.diag.get("review_reasons", ()))
    return (ocr.get("status") == "accepted" and not ocr.get("requires_review") and reasons
            and reasons <= {BLOCK_LANGUAGE_WARNING, PAGE_LANGUAGE_WARNING})


def classify_source_review(document, completeness):
    review_pages = set()
    for page in document.pages:
        if not page.requires_review:
            continue
        if not _accepted_ocr_language_warning(page):
            review_pages.add(page.n)
    visual_formulas = {item["node"] for item in completeness.get("mathematics", []) if item["has_source_crop"]}
    review, warnings = [], []
    for item in completeness["source_review"]:
        kind = item["kind"]
        # An accepted OCR page or a verified source crop can still be exported with a warning.
        nonblocking = (kind == "source_extraction_requires_review" and item["page"] not in review_pages
                       or kind == "unverified_formula_transcription" and item["node"] in visual_formulas)
        (warnings if nonblocking else review).append(item)
    return {**completeness, "source_review": review}, warnings


def write_report(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_suffix(".tmp")
    staged.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    staged.replace(path)


def file_info(path: Path) -> dict:
    length = path.stat().st_size
    if length == 0:
        raise ValueError(f"{path.name} is empty.")
    return {"filename": path.name, "path": str(path), "size_bytes": length, "valid": True}


def correction_record(document_id: str, item: dict) -> dict:
    source = item.get("source") or {}
    review = item.get("action") == "review" or item.get("validation_status") == "visible_write_back_failure" or (
        item.get("action") is None and not item.get("new") and "change_type" in item)
    return {"document_id": document_id, "page": source.get("page"), "slide": item.get("slide"),
            "shape_id": item.get("shape_id"), "paragraph": item.get("paragraph"),
            "original_content": item.get("old", item.get("old_content", "")),
            "updated_content": item.get("new", "" if review else item.get("new_content", "")),
            "source_pdf_reference": source or None, "reason": item.get("reason"),
            "confidence": item.get("confidence"), "status": "MANUAL_REVIEW_REQUIRED" if review else "CORRECT",
            "manual_review_required": review, "change_type": item.get("change_type"),
            "validation_status": item.get("validation_status"), "error_id": item.get("error_id")}


def materialize_assets(data: bytes, assets: dict, pdf_path: str, folder: Path, *, deduplicate: bool = True) -> bytes:
    seen, aliases = {}, {}
    with pymupdf.open(pdf_path) as pdf:
        for name, (page, box) in assets.items():
            if not relative_path(name):
                raise ValueError("Generated asset path is not portable.")
            source = pdf[page - 1]
            clip = pymupdf.Rect(box) * source.rotation_matrix
            if clip.is_empty or not source.rect.contains(clip):
                raise ValueError("An image crop lies outside its source page.")
            pixels = source.get_pixmap(dpi=180, clip=clip, alpha=False).tobytes("png")
            fingerprint = sha256(pixels).digest()
            if deduplicate and fingerprint in seen:
                aliases[name] = seen[fingerprint]
                continue
            seen[fingerprint] = name
            asset = folder / name
            asset.parent.mkdir(parents=True, exist_ok=True)
            asset.write_bytes(pixels)
    if not aliases:
        return data
    root = tree(data)
    for image in root.xpath("//img[@src]"):
        if image.get("src") in aliases:
            image.set("src", aliases[image.get("src")])
    return etree.tostring(root, encoding="UTF-8", xml_declaration=True, pretty_print=True)


def save_original_images(data, ir, locations, folder, asset_report):
    """Keep embedded picture bytes beside the positioned render used by the XML."""
    candidates = [(block, locations.get(id(block))) for page in ir.pages for block in page.blocks
                  if block.tag == "figure" and block.source_reference.get("image", {}).get("xref")]
    asset_report["original_files"] = []
    if not candidates:
        return
    root = tree(data)
    references = {item["xml_node"]: item for item in asset_report["references"]}
    with pymupdf.open(ir.path) as pdf:
        for block, path in candidates:
            nodes = root.xpath(path + "/img") if path else []
            if not nodes:
                continue
            image = nodes[0]
            entry = references.get(root.getroottree().getpath(image))
            if not entry or not entry["src"]:
                continue
            xref = block.source_reference["image"]["xref"]
            try:
                info = pdf.extract_image(xref)
                ext = info.get("ext") if info else None
                if ext not in {"png", "jpeg", "jpg", "jp2", "webp", "tiff", "bmp", "gif"} or not info["image"]:
                    raise ValueError("The embedded image encoding has no portable original file.")
                asset = Path(entry["src"])
                original = asset.parent / "originals" / (asset.stem + "." + ext)
                if not relative_path(original.as_posix()):
                    raise ValueError("The original image path is invalid.")
                target = folder / original
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(info["image"])
                entry["original"] = {"file": original.as_posix(), "pdf_object": xref, "format": ext,
                                     "width": info["width"], "height": info["height"],
                                     "sha256": sha256(info["image"]).hexdigest()}
                asset_report["original_files"].append(original.as_posix())
            except (OSError, RuntimeError, ValueError) as error:
                entry["original"] = {"status": "unavailable", "pdf_object": xref, "reason": str(error)}


def publish_document(folder: Path, stem: str, ir, settings, extraction: dict, report: dict,
                     transform, *, analyze=None, xml_only: bool = False, progress=None,
                     final_package: bool = False) -> dict:
    """Write validated XML first, then publish the deck and the final status."""
    folder.mkdir(parents=True, exist_ok=False)
    xml_path = folder / f"{stem}.xml"
    deck_path = folder / f"{stem}_{'repaired' if final_package else 'updated'}.pptx"
    validation = {"xml": {"valid": False}, "pptx": {"valid": False}}
    outputs = {"xml": None, "pptx": None}
    result = {**report, "output_folder": str(folder), "outputs": outputs, "applied": [], "review": [],
              "status": "failed", "xml_profile": settings.schema_profile}
    phases = result["export_phases"] = {}

    def stage(name, status, started):
        phases[name] = {"status": status, "seconds": round(monotonic() - started, 2)}
        if status == "running":
            phases[name]["at"] = datetime.now(timezone.utc).isoformat()
        if progress:
            progress(phases.copy())

    assets = {}
    completeness = {"status": "unavailable"}
    data = None
    presentation = None
    corrections = []
    audited_edits = []
    verification_executions = []
    quality = extraction.get("multilingual_validation", {})
    if extraction.get("source_review_approved"):
        quality = {**quality, "source_review_approved": True}
    elif final_package:
        # Language metadata alone must not hold an otherwise accepted OCR page
        # in review. Any other source warning stays blocking below.
        accepted_warning_pages = {page.n for page in ir.pages if _accepted_ocr_language_warning(page)}
        quality = {**quality, "blocking_pages": sorted(
            set(quality.get("blocking_pages", [])) - accepted_warning_pages)}
    from layout.native import suppress_page_background_images

    suppressed_page_images = suppress_page_background_images(ir)
    if suppressed_page_images:
        result["source_page_scans_excluded_from_figure_xml"] = suppressed_page_images
    source_order_recovery = reconcile_native_reading_order(ir)
    if (extraction.get("source_review_approved") and
            source_order_recovery.get("status") in {NOT_EXECUTED, RECOVERABLE}):
        prior_status = source_order_recovery["status"]
        source_order_recovery = {**source_order_recovery, "status": "non_critical_warning",
                                 "prior_status": prior_status, "reviewed_by_user": True,
                                 "unresolved_pages": [],
                                 "pages": [{**page, "status": "non_critical_warning",
                                            "reviewed_by_user": True}
                                           if page.get("status") in {NOT_EXECUTED, RECOVERABLE} else page
                                           for page in source_order_recovery.get("pages", [])]}
    unresolved_source_pages = set(source_order_recovery.get("unresolved_pages", []))
    if source_order_recovery.get("status") in {NOT_EXECUTED, CRITICAL}:
        unresolved_source_pages.update(page.n for page in ir.pages)
    recovery_by_page = {item.get("page"): item for item in source_order_recovery.get("pages", [])
                        if item.get("page") is not None}
    for page in ir.pages:
        if page.n in unresolved_source_pages:
            detail = recovery_by_page.get(page.n, {})
            message = detail.get("reason") or "The original PDF source text could not be verified."
            page.diag.setdefault("review_reasons", []).append(message)
            page.diag["source_order_check"] = detail
    quality = {**quality, "source_order_recovery": source_order_recovery,
               "blocking_pages": sorted(set(quality.get("blocking_pages", [])) | unresolved_source_pages)}
    result["source_order_recovery"] = source_order_recovery
    staged = xml_path.with_suffix(".tmp")
    xml_started = monotonic()
    stage("xml_generation" if final_package else "validation", "running", xml_started)
    validation_started = xml_started
    try:
        if not extraction.get("ok"):
            raise ValueError("The source PDF extraction did not pass validation.")
        ir.meta["asset_stem"] = stem
        locations = {}
        data = to_xml(ir, settings, locations=locations, assets=assets)
        staged.write_bytes(data)
        if final_package:
            stage("xml_generation", "completed", xml_started)
            asset_started = monotonic()
            stage("assets", "running", asset_started)
            if assets:
                data = materialize_assets(data, assets, ir.path, folder)
                staged.write_bytes(data)
            stage("assets", "completed", asset_started)
            validation_started = monotonic()
            stage("validation", "running", validation_started)
        validation["xml"].update(validate_xml(staged.read_bytes(), len(ir.pages), settings))
        if not validation["xml"]["well_formed"] or validation["xml"]["issues"]:
            raise ValueError("The document XML failed structural validation.")
        unicode_check = verify_unicode(data, ir, locations)
        quality = {**quality, "xml": unicode_check}
        if unicode_check["unconfirmed_nodes"] and quality.get("status") != "manual_review_required":
            quality["status"] = "validation_partial"
        if assets and not final_package:
            data = materialize_assets(data, assets, ir.path, folder)
            staged.write_bytes(data)
        asset_report = inspect_assets(data, folder)
        validation["xml"]["assets"] = asset_report
        validation["xml"]["source_geometry_review"] = [
            {"page": page.n, "reason": reason, "status": "MANUAL_REVIEW_REQUIRED"}
            for page in ir.pages for reason in page.diag.get("equation_review", [])
        ]
        if not asset_report["valid"]:
            raise ValueError("The generated XML refers to unresolved image assets.")
        if not final_package:
            save_original_images(data, ir, locations, folder, asset_report)
        completeness = compare_content(data, ir, locations, sample=settings.schema_profile == "sample")
        quality["completeness"] = {"status": completeness["status"], "issues": len(completeness["issues"]),
                                   "source_review": len(completeness["source_review"])}
        if completeness["status"] == "review_required" and quality.get("status") != "manual_review_required":
            quality["status"] = "validation_partial"
        if completeness["issues"]:
            quality["blocking_pages"] = sorted(set(quality.get("blocking_pages", [])) |
                                               {row["page"] for row in completeness["issues"] if row["page"]})
        staged.replace(xml_path)
        outputs["xml"] = file_info(xml_path)
        validation["xml"]["valid"] = True
    except Exception:
        logging.getLogger(__name__).exception("XML export failed")
        result["error"] = "XML generation or validation failed."
        validation["xml"]["error"] = result["error"]
    finally:
        staged.unlink(missing_ok=True)
        for name in ("xml_generation", "assets"):
            if phases.get(name, {}).get("status") == "running":
                stage(name, "failed", asset_started if name == "assets" else xml_started)
        if "validation" in phases:
            stage("validation", "completed" if outputs["xml"] else "failed", validation_started)

    source_gate = completeness
    if final_package and outputs["xml"]:
        source_gate, result["source_warnings"] = classify_source_review(ir, completeness)
    else:
        result["source_warnings"] = []
    blocking_pages = quality.get("blocking_pages", [])
    review_report = {"issues": completeness.get("issues", []),
                     "items": source_gate.get("source_review", []),
                     "blocking_pages": blocking_pages}
    review_report["checks"] = source_review_checks(ir, completeness, review_report, blocking_pages)
    review_counts = Counter(item["status"] for item in review_report["checks"])
    review_report["summary"] = {
        "total": len(review_report["checks"]), "passed": review_counts["passed"],
        "warnings": review_counts["non_critical_warning"],
        "recoverable_errors": review_counts["recoverable_error"],
        "critical_errors": review_counts["critical_error"],
        "not_executed": review_counts["validation_not_executed"],
        "not_applicable": review_counts["not_applicable"],
    }
    if extraction.get("source_review_approved"):
        if review_report["items"]:
            review_report["reviewed_items"] = [
                {**item, "status": "passed", "reviewed_by_user": True}
                for item in review_report["items"]
            ]
            review_report["items"] = []
        for check in review_report["checks"]:
            if check["status"] == RECOVERABLE:
                check["status"] = "passed"
                check["reviewed_by_user"] = True
                check["evidence"] = {"reviewed_by_user": True, "prior_evidence": check.get("evidence")}
        review_counts = Counter(item["status"] for item in review_report["checks"])
        review_report["summary"] = {
            "total": len(review_report["checks"]), "passed": review_counts["passed"],
            "warnings": review_counts["non_critical_warning"],
            "recoverable_errors": review_counts["recoverable_error"],
            "critical_errors": review_counts["critical_error"],
            "not_executed": review_counts["validation_not_executed"],
            "not_applicable": review_counts["not_applicable"],
        }
    manual_review_required = bool(outputs["xml"] and (requires_manual_review(extraction, source_gate)
                                                        or unresolved_source_pages))
    if manual_review_required and not review_report["checks"]:
        review_report["checks"].append({"category": "source_validation_not_executed",
                                        "status": "validation_not_executed", "page": None, "node": None,
                                        "reason": "The export gate blocked this document but no source check evidence was saved.",
                                        "evidence": {"blocking_pages": blocking_pages}})
        review_report["summary"] = {"total": 1, "passed": 0, "warnings": 0,
                                    "recoverable_errors": 0, "critical_errors": 0,
                                    "not_executed": 1, "not_applicable": 0}
    result["source_review"] = review_report
    # A non-critical warning may accompany a downloadable ZIP. A source-review
    # item, content issue, or blocked page still requires recovery or approval;
    # otherwise numeric/name/location disagreements could escape as "final".
    # A final export may contain only source-supported edits and ship as a draft
    # when the remaining checks are recoverable. Critical and unexecuted checks
    # are still blocked after presentation validation below.
    recoverable_source_review = bool(final_package)
    if manual_review_required:
        outputs["xml"]["draft"] = True
        result.update(
            status="completed_with_warnings" if recoverable_source_review else "manual_review_required",
            error=("Draft outputs include unresolved source-review warnings; verify the listed pages before final use."
                   if recoverable_source_review else
                   "The source evidence could not be validated safely, so PowerPoint export remains blocked.")
        )
        validation["pptx"]["status"] = ("draft_with_source_warnings" if recoverable_source_review
                                          else "blocked_by_source_review")
        if final_package and analyze:
            analysis_started = monotonic()
            stage("pptx_analysis", "running", analysis_started)
            try:
                from powerpoint.package import temporary_parent_for

                prefix = "a-"
                scratch_parent = temporary_parent_for(folder, deck_path.name, prefix=prefix)
                with TemporaryDirectory(prefix=prefix, dir=scratch_parent) as scratch:
                    analysis = analyze(Path(scratch) / deck_path.name)
                result["slide_analysis"] = {
                    "status": "completed_with_source_review",
                    "slides": analysis.get("slides"),
                    "candidate_corrections": analysis.get("candidate_corrections", 0),
                    "object_inventory": analysis.get("object_inventory", {}),
                    "slide_source_alignment": analysis.get("slide_source_alignment", []),
                }
                result["slides"] = analysis.get("slides")
                stage("pptx_analysis", "completed", analysis_started)
            except Exception:
                logging.getLogger(__name__).exception("PowerPoint slide analysis failed while source review was pending")
                stage("pptx_analysis", "failed", analysis_started)
        if not recoverable_source_review:
            blocked_at = monotonic()
            for name in ("pptx_correction", "final_validation", "zip"):
                stage(name, "blocked", blocked_at)
    if outputs["xml"] and xml_only and not manual_review_required:
        result["status"] = "xml_only"
        validation["pptx"]["status"] = "skipped"
    elif outputs["xml"] and not xml_only and (not manual_review_required or recoverable_source_review):
        pptx_started = monotonic()
        stage("pptx", "running", pptx_started)
        try:
            presentation = transform(deck_path)
            final_started = monotonic()
            if final_package:
                stage("final_validation", "running", final_started)
            slide_count = validate_deck(deck_path, presentation["slides"])
            outputs["pptx"] = file_info(deck_path)
            validation["pptx"].update(valid=True, slides=slide_count)
            validation["pptx"]["slide_numbering"] = presentation.get("slide_numbering", [])
            quality = {**quality, "presentation": presentation_language_report(deck_path)}
            result.update({key: value for key, value in presentation.items()
                           if key not in {"status", "records", "verification_executions"}})
            records = presentation.get("records")
            if records is None:
                records = [*({**item, "action": "applied"} for item in presentation["applied"]),
                           *({**item, "action": "review"} for item in presentation["review"])]
            audited_edits = [item for item in records if item.get("action") == "applied"]
            verification_executions = presentation.get("verification_executions", [])
            corrections = [correction_record(report["document_id"], item) for item in records]
            result["presentation_status"] = presentation["status"]
            result["status"] = "completed"
            if final_package:
                stage("final_validation", "completed", final_started)
        except Exception:
            logging.getLogger(__name__).exception("PowerPoint export failed")
            result.update(status="partial", error="PowerPoint generation or validation failed. The XML is available.")
            validation["pptx"]["error"] = result["error"]
            outputs["pptx"] = None
            validation["pptx"]["valid"] = False
            if phases.get("final_validation", {}).get("status") == "running":
                stage("final_validation", "failed", final_started)
            deck_path.unlink(missing_ok=True)
        finally:
            stage("pptx", "completed" if outputs["pptx"] else "failed", pptx_started)

    result["source_validation"] = validation_report(
        ir, data, validation.get("xml", {}), validation.get("xml", {}).get("assets"),
        completeness, quality, review_report, result.get("source_warnings", []), presentation,
        pptx_applicable=bool(transform) and not xml_only,
        source_order_recovery=source_order_recovery,
    )
    unresolved_checks = [check for check in result["source_validation"]["checks"]
                         if check["status"] in {"recoverable_error", "critical_error", "validation_not_executed"}]
    hard_checks = [check for check in unresolved_checks
                   if check["status"] in {"critical_error", "validation_not_executed"}]
    if final_package and result["status"] == "completed" and hard_checks:
        for check in unresolved_checks:
            issue = {"kind": check["category"], "status": check["status"],
                     "page": check.get("page"), "node": check.get("node"),
                     "reason": "Validation did not pass: " + check["category"].replace("_", " ") + ".",
                     "evidence": check.get("evidence", [])}
            review_report["issues"].append(issue)
            if not any(item.get("category") == check["category"] for item in review_report["checks"]):
                review_report["checks"].append({"category": check["category"], "status": check["status"],
                                                "page": check.get("page"), "node": check.get("node"),
                                                "reason": issue["reason"], "evidence": issue["evidence"]})
        review_counts = Counter(item["status"] for item in review_report["checks"])
        review_report["summary"] = {
            "total": len(review_report["checks"]), "passed": review_counts["passed"],
            "warnings": review_counts["non_critical_warning"],
            "recoverable_errors": review_counts["recoverable_error"],
            "critical_errors": review_counts["critical_error"],
            "not_executed": review_counts["validation_not_executed"],
            "not_applicable": review_counts["not_applicable"],
        }
        result.update(status="manual_review_required",
                      error="A required source validation check did not pass. Review its page and source evidence.")
        outputs["xml"]["draft"] = True
        outputs["pptx"] = None
        validation["pptx"]["status"] = "blocked_by_source_validation"
        deck_path.unlink(missing_ok=True)
        presentation = None
        result["source_review"] = review_report
    elif final_package and manual_review_required and outputs["pptx"] and outputs["xml"]:
        result.update(status="completed_with_warnings",
                      error="A draft PowerPoint and ZIP were generated. Review the source warnings before final use.")
        outputs["xml"]["draft"] = True
        validation["pptx"]["status"] = "completed_with_warnings"
    if result["status"] == "completed" and result["source_validation"]["status"] == "completed_with_warnings":
        result["status"] = "completed_with_warnings"
    result["validation"] = validation
    result["content_validation"] = quality
    result["xml_assets"] = validation["xml"]["assets"]["files"] if outputs["xml"] else []
    originals = validation["xml"]["assets"].get("original_files", []) if outputs["xml"] else []
    result["archive"] = None
    manual_correction_reviews = [item for item in corrections if item.get("status") == "MANUAL_REVIEW_REQUIRED"]
    if final_package and outputs["xml"] and manual_correction_reviews:
        # A generated deck with unresolved correction candidates is a usable
        # draft, never a final package, even when PDF source validation passed.
        outputs["xml"]["draft"] = True
        if result["status"] == "completed":
            result.update(status="completed_with_warnings",
                          error=(f"The draft PowerPoint contains {len(manual_correction_reviews)} corrections "
                                 "that need visual review."))
        validation["pptx"]["status"] = "completed_with_warnings"
    reports = {
        "ocr_report.json": {"summary": extraction.get("processing_counts"), "pages": extraction.get("page_log", [])},
        "validation_report.json": validation,
        "correction_report.json": {"document_id": report["document_id"], "corrections": corrections},
        "document_profile.json": extraction.get("document_profile", {}),
        "multilingual_validation_report.json": quality,
        "reports/xml_validation_report.json": validation["xml"],
        "reports/content_completeness_report.json": {key: value for key, value in completeness.items() if key != "formatting"},
        "reports/formatting_report.json": completeness.get("formatting", {}),
        "reports/image_asset_report.json": validation["xml"].get("assets", {"valid": False}),
        "reports/source_validation_report.json": result["source_validation"],
        "manifest.json": {"document_id": report["document_id"], "xml_profile": settings.schema_profile,
                          "status": result["status"], "outputs": {key: item["filename"] if item else None
                                                                 for key, item in outputs.items()},
                          "images": result["xml_assets"], "image_originals": originals,
                          "draft": bool(outputs["xml"] and outputs["xml"].get("draft")),
                          "manual_review_required": bool(manual_review_required or manual_correction_reviews),
                          "source_review_required": bool(manual_review_required),
                          "manual_correction_review_count": len(manual_correction_reviews),
                          "review_required": bool(manual_review_required or manual_correction_reviews)},
    }
    if outputs["xml"]:
        from layout.math_structure import equation_catalog
        reports["reports/equations.json"] = equation_catalog(ir, xml_path.read_bytes(), locations)
    evidence = extraction.get("execution_evidence", {})
    evidence = {**evidence, "executions": [*evidence.get("executions", []), *verification_executions]}
    reports.update(execution_reports(ir, evidence,
                                     xml_path.read_bytes() if outputs["xml"] else None,
                                     locations if outputs["xml"] else None,
                                     edits=audited_edits, analysis=result.get("analysis"),
                                     pptx=deck_path if outputs["pptx"] else None))
    complete = result["status"] in {"completed", "completed_with_warnings"}
    if complete or (not final_package and outputs["xml"] and result["xml_assets"] and not outputs["pptx"]):
        archive = folder / (f"{stem}_Final_Output.zip" if final_package else f"{stem}.zip")
        temp_zip = archive.with_suffix(".tmp")
        deck_name = deck_path.name if complete else None
        qa_files = [name for name in result.get("qa_artifacts", []) if relative_path(name)
                    and (folder / name).resolve().is_relative_to(folder.resolve()) and (folder / name).is_file()]
        files = [xml_path.name, *([deck_name] if deck_name else []), *result["xml_assets"], *originals, *qa_files]
        zip_started = monotonic()
        if final_package:
            files = [xml_path.name, deck_path.name, *result["xml_assets"]]
            stage("zip", "running", zip_started)
            package_reports = {
                # The final archive is the delivery artifact, so carry forward
                # the same validation, extraction, and execution evidence that
                # is written beside the outputs on disk. The package-specific
                # records below replace their pre-package snapshots.
                **reports,
                "manifest.json": {
                    "document_id": report["document_id"],
                    "status": result["status"],
                    "draft": bool(outputs["xml"].get("draft") or manual_correction_reviews),
                    "outputs": {key: item["filename"] if item else None for key, item in outputs.items()},
                    "images": result["xml_assets"],
                    "correction_count": len(corrections),
                    "applied_corrections": sum(item["status"] == "CORRECT" for item in corrections),
                    "manual_review_required": bool(manual_review_required or manual_correction_reviews),
                    "source_review_required": manual_review_required,
                    "manual_correction_review_count": len(manual_correction_reviews),
                    "review_required": bool(manual_review_required or manual_correction_reviews),
                },
                "source_review_report.json": {
                    "status": "review_required" if manual_review_required or manual_correction_reviews else "clear",
                    "source_review_status": "review_required" if manual_review_required else "clear",
                    "source_review_required": manual_review_required,
                    "manual_correction_review_count": len(manual_correction_reviews),
                    "manual_correction_reviews": manual_correction_reviews,
                    "blocking_pages": review_report.get("blocking_pages", []),
                    "summary": review_report.get("summary", {}),
                    "items": review_report.get("items", []),
                    "issues": review_report.get("issues", []),
                    "checks": review_report.get("checks", []),
                },
                "correction_report.json": {
                    "document_id": report["document_id"],
                    "corrections": corrections,
                    "applied": [item for item in corrections if item["status"] == "CORRECT"],
                    "manual_review_required": [item for item in corrections
                                               if item["status"] == "MANUAL_REVIEW_REQUIRED"],
                },
            }
            if manual_review_required or manual_correction_reviews or result["status"] == "completed_with_warnings":
                pages = ", ".join(map(str, review_report.get("blocking_pages", []))) or "none"
                package_reports["SOURCE_REVIEW_WARNING.txt"] = (
                    "DocuSync AI draft package\n"
                    f"Status: {result['status']}\n"
                    f"Human review required: {'yes' if manual_review_required or manual_correction_reviews else 'no'}\n"
                    f"Pages requiring source review: {pages}\n"
                    f"PowerPoint corrections requiring review: {len(manual_correction_reviews)}\n"
                    "See source_review_report.json and correction_report.json for details.\n"
                )
        else:
            package_reports = None
        try:
            archive_deck_name = f"{stem}.pptx" if final_package and deck_name else deck_name
            aliases = {deck_name: archive_deck_name} if final_package and deck_name else None
            write_zip(temp_zip, folder, files, None if final_package else package_reports,
                      aliases=aliases)
            validation["zip"] = validate_archive(temp_zip, xml_path.name, archive_deck_name,
                                                 allow_directories=False)
            if not validation["zip"]["valid"]:
                raise ValueError("Image references are missing after extracting the ZIP.")
            if not final_package:
                reports["processing_report.json"] = {**result, "metadata": ir.meta,
                                                      "extraction_seconds": extraction.get("seconds")}
                validation["zip"]["entries"] = len(files) + len(reports)
                write_zip(temp_zip, folder, files, reports)
                if not validate_archive(temp_zip, xml_path.name, deck_name)["valid"]:
                    raise ValueError("Final ZIP validation failed.")
            temp_zip.replace(archive)
            result["archive"] = file_info(archive)
        except Exception:
            logging.getLogger(__name__).exception("ZIP export failed")
            message = "ZIP validation failed. The validated XML and its image folder are available."
            if complete:
                result.update(status="partial", error=message)
            validation["zip"] = {"valid": False, "error": message}
        finally:
            temp_zip.unlink(missing_ok=True)
            if final_package:
                stage("zip", "completed" if result["archive"] else "failed", zip_started)
    reports["processing_report.json"] = {**result, "metadata": ir.meta if ir else {},
                                          "extraction_seconds": extraction.get("seconds")}
    for name, values in reports.items():
        write_report(folder / name, values)
    return result


def write_zip(target, folder: Path, files: list[str], reports: dict | None = None, *, directories=(),
              aliases: dict[str, str] | None = None) -> None:
    with ZipFile(target, "w", compression=ZIP_DEFLATED) as archive:
        for relative in dict.fromkeys(files):
            if not relative_path(relative) or not (folder / relative).resolve().is_relative_to(folder.resolve()):
                raise ValueError("An archive member is outside its output folder.")
            archive_name = (aliases or {}).get(relative, relative)
            if not relative_path(archive_name):
                raise ValueError("An archive alias is not a portable relative path.")
            archive.write(folder / relative, archive_name)
        for name, data in (reports or {}).items():
            if isinstance(data, str):
                archive.writestr(name, data.encode("utf-8"))
            else:
                archive.writestr(name, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        for name in directories:
            if not relative_path(name):
                raise ValueError("An archive directory is outside its output folder.")
            archive.writestr(name + "/", b"")


def write_clean_final_zip(target, folder: Path, report: dict) -> dict:
    """Rebuild a user download from validated outputs without internal reports."""
    outputs = report.get("outputs") or {}
    xml_item, deck_item = outputs.get("xml"), outputs.get("pptx")
    if not (xml_item and xml_item.get("valid") and deck_item and deck_item.get("valid")):
        raise ValueError("A clean final package requires validated XML and PowerPoint outputs.")
    xml_name, deck_name = xml_item.get("filename"), deck_item.get("filename")
    if not all(isinstance(name, str) and relative_path(name) for name in (xml_name, deck_name)):
        raise ValueError("The saved output filenames are invalid.")
    xml_path, deck_path = ((folder / name).resolve() for name in (xml_name, deck_name))
    base = folder.resolve()
    if any(not path.is_relative_to(base) or not path.is_file() for path in (xml_path, deck_path)):
        raise ValueError("A validated output is missing from its saved export folder.")
    asset_report = inspect_assets(xml_path.read_bytes(), folder)
    if not asset_report.get("valid"):
        raise ValueError("The XML has unresolved image references.")
    assets = asset_report.get("files", [])
    if any(not isinstance(name, str) or not relative_path(name)
           or not (folder / name).resolve().is_relative_to(base) or not (folder / name).is_file()
           for name in assets):
        raise ValueError("A referenced image asset is unavailable.")
    stem = output_stem(xml_name)
    xml_alias, deck_alias = f"{stem}.xml", f"{stem}.pptx"
    write_zip(target, folder, [xml_name, deck_name, *assets],
              aliases={xml_name: xml_alias, deck_name: deck_alias})
    validation = validate_archive(target, xml_alias, deck_alias)
    if not validation.get("valid"):
        raise ValueError("The clean output ZIP failed XML asset validation.")
    return {"xml": xml_alias, "pptx": deck_alias, "assets": assets, "validation": validation}
