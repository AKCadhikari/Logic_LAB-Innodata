"""Bulk intake, queue and validated downloads for the local workspace."""
from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
import re
from tempfile import SpooledTemporaryFile
from zipfile import ZipFile

from flask import Blueprint, current_app, jsonify, request, send_file
from werkzeug.exceptions import HTTPException

from reporting.exports import output_stem
from ui.bulk import MAX_FILE_BYTES, pairing
from ui.workspace_routes import (browser_owner, download_saved_xml, export_file, fail, http_error,
                                 requested_ocr, set_browser_cookie, validate_presentation_upload, workspace)
from xml_engine.assets import relative_path

bulk_api = Blueprint("bulk", __name__, url_prefix="/api/bulk")
bulk_api.after_request(set_browser_cookie)
bulk_api.register_error_handler(HTTPException, http_error)


def validate_file(path, kind):
    import pymupdf
    from lxml.etree import XMLSyntaxError

    if kind == "pdf":
        with path.open("rb") as stream:
            is_pdf = stream.read(5) == b"%PDF-"
        if is_pdf:
            try:
                with pymupdf.open(path) as document:
                    if document.is_pdf and (document.needs_pass or document.page_count):
                        return None
            except (RuntimeError, ValueError):
                pass
        return "This file is not a readable PDF."
    try:
        with path.open("rb") as stream:
            if stream.read(2) == b"PK":
                stream.seek(0)
                return validate_presentation_upload(stream)
    except (XMLSyntaxError, RuntimeError, NotImplementedError):
        pass
    return "This file is not a valid PowerPoint presentation."


@bulk_api.get("/batches")
def batches():
    return jsonify(batches=workspace().bulk.batches(browser_owner(create=True)))


@bulk_api.post("/batches")
def create_batch():
    request.max_content_length = 4 * 1024 * 1024
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("id"), str) or not re.fullmatch("[a-f0-9]{32}", body["id"]):
        return fail("Select a valid folder collection.", 400)
    phase = body.get("phase", "2")
    if phase not in ("1", "2"):
        return fail("Choose Phase 1 or Phase 2.", 400)
    worker = workspace().bulk
    owner = browser_owner(create=True)
    engine, language = body.get("ocr_engine"), body.get("ocr_language")
    if engine is not None and not isinstance(engine, str):
        return fail("Choose a supported OCR engine.", 400)
    try:
        engine, language = requested_ocr(engine, language)
        if not worker.create(body["id"], owner, phase, engine, language, body.get("folders")):
            return fail("Batch not found.", 404)
    except ValueError as error:
        return fail(str(error), 400)
    return jsonify(batch_view(body["id"], owner)[0]), 201


@bulk_api.put("/batches/<batch_id>/files/<file_id>")
def upload(batch_id, file_id):
    request.max_content_length = MAX_FILE_BYTES + 1024 * 1024
    files = request.files.getlist("file")
    if len(files) != 1 or len(request.files) != 1:
        return fail("Upload one selected file at a time.", 400)
    try:
        status = workspace().bulk.save_file(batch_id, file_id, browser_owner(), files[0].stream, validate_file)
    except OSError:
        current_app.logger.exception("Could not save a file for bulk processing")
        return fail("The selected file could not be saved. Check available disk space and try again.", 500)
    return jsonify(status=status) if status else fail("File not found.", 404)


@bulk_api.post("/batches/<batch_id>/start")
def start(batch_id):
    try:
        result = workspace().bulk.start(batch_id, browser_owner())
    except ValueError as error:
        return fail(str(error), 409)
    return (jsonify(started=True), 202) if result else fail("Batch not found.", 404)


@bulk_api.post("/batches/<batch_id>/cancel")
@bulk_api.post("/batches/<batch_id>/jobs/<job_id>/cancel")
def cancel(batch_id, job_id=None):
    worker = workspace().bulk
    owner = browser_owner()
    if job_id and not worker.owns_job(batch_id, job_id, owner):
        return fail("Folder not found.", 404)
    count = worker.cancel(batch_id, owner, job_id)
    return jsonify(canceled=count) if count is not None else fail("Batch not found.", 404)


@bulk_api.post("/batches/<batch_id>/jobs/<job_id>/control/<action>")
def control(batch_id, job_id, action):
    worker = workspace().bulk
    owner = browser_owner()
    if action not in {"pause", "resume", "stop"}:
        return fail("Unsupported job control.", 400)
    if not worker.owns_job(batch_id, job_id, owner):
        return fail("Folder not found.", 404)
    result = workspace().control_job(job_id, _latest_job_id(job_id), action)
    if not result:
        return fail("The processing job is no longer available.", 404)
    return jsonify(result), 202 if result.get("accepted") else 409


def _latest_job_id(document_id):
    with workspace().db() as db:
        row = db.execute("SELECT MAX(id) FROM jobs WHERE document_id=?", (document_id,)).fetchone()
        return row[0]


@bulk_api.post("/batches/<batch_id>/jobs/<job_id>/retry")
def retry(batch_id, job_id):
    worker = workspace().bulk
    if not worker.owns_job(batch_id, job_id, browser_owner()):
        return fail("Folder not found.", 404)
    body = request.get_json(silent=True) if request.is_json else {}
    if body is None:
        body = {}
    if not isinstance(body, dict):
        return fail("Send retry OCR options as an object.", 400)
    try:
        engine, language = requested_ocr(body.get("ocr_engine"), body.get("ocr_language"))
    except ValueError as error:
        return fail(str(error), 400)
    if worker.retry(job_id, engine=engine, language=language):
        return jsonify(queued=True), 202
    public, _ = batch_view(batch_id, browser_owner())
    repair_missing = any(job["id"] == job_id and job["can_retry"] for job in public["jobs"])
    if not repair_missing or not worker.retry(job_id, engine=engine, language=language, missing_outputs=True):
        return fail("This job cannot be retried in its current state.", 409)
    return jsonify(queued=True), 202


@bulk_api.post("/batches/<batch_id>/jobs/<job_id>/publication/retry")
def retry_publication(batch_id, job_id):
    ws = workspace()
    owner = browser_owner()
    if not ws.bulk.owns_job(batch_id, job_id, owner):
        return fail("Folder not found.", 404)
    result = ws.retry_phase2_publication(job_id, owner)
    if result is None:
        return fail("Document not found.", 404)
    return jsonify(result), 200 if result.get("status") in {
        "published", "unchanged", "review_required", "not_ready"
    } else 409


def validated_exports(root, attempts, *, legacy_roots=()):
    """Find validated artifacts from newest to oldest, including review-marked drafts."""
    root = root.resolve()
    allowed_roots = {root, *(Path(item).resolve() for item in legacy_roots)}
    for attempt in attempts:
        folder = Path(attempt["folder"]).resolve()
        if folder.parent not in allowed_roots:
            continue
        saved = json.loads(attempt["outputs"])
        outputs = {}
        for kind in ("xml", "pptx"):
            item = saved.get(kind)
            if not item or not item["valid"]:
                continue
            target = export_file(folder, item["filename"])
            try:
                if not target or target.stat().st_size != item["size_bytes"]:
                    continue
            except OSError:
                continue
            related = json.loads(attempt["assets"]) if kind == "xml" else []
            assets = {part: export_file(folder, part) for part in related if relative_path(part)}
            if len(assets) == len(related) and all(assets.values()):
                outputs[kind] = (target, assets)
        if outputs:
            yield outputs


def job_status(batch, row, issues, pending, outputs):
    if not batch["started"]:
        return "checking" if pending else "needs_review" if issues else "ready"
    if row["duplicate_of"]:
        return "duplicate"
    if issues:
        return "needs_review"
    if row["pending"] or row["active"] and row["attempt_status"] == "queued":
        return "queued"
    if row["attempt_status"] == "running":
        return "processing"
    if row["attempt_status"] == "paused":
        return "paused"
    if row["attempt_status"] == "stopped":
        return "stopped"
    if row["canceled"]:
        return "canceled"
    if (row["attempt_status"] == "review" and row["final_status"] == "completed_with_warnings"
            and row["archive_ready"] and row["deck_ready"] and row["xml_ready"] and len(outputs) == 2):
        return "completed_with_warnings"
    if row["attempt_status"] == "review" and not row["error"] and len(outputs) == 2:
        return "source_review"
    if not row["error"] and row["attempt_status"] == "completed" and len(outputs) == 2:
        return "completed_with_warnings" if row["warnings"] or row["submission_status"] == "completed_with_warnings" else "completed"
    return "partial" if outputs else "failed"


def json_array(value):
    if not value:
        return []
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def has_unresolved_source_warnings(source_review, source_warnings):
    if source_warnings:
        return True
    if not isinstance(source_review, dict):
        return False
    if source_review.get("blocking_pages"):
        return True
    resolved = {"passed", "resolved", "approved", "cleared", "dismissed", "not_applicable"}

    def unresolved(entry):
        if isinstance(entry, dict):
            if entry.get("applicable") is False:
                return False
            state = str(entry.get("status") or "").strip().casefold().replace(" ", "_")
            return state not in resolved
        return bool(entry)

    status = str(source_review.get("status") or "").strip().casefold().replace(" ", "_")
    if status in {"needs_source_review", "manual_review_required", "review_required", "unresolved"}:
        return True
    if status in resolved or status in {"", "completed", "valid", "success"}:
        pass
    elif status:
        return True
    for key in ("items", "issues", "checks"):
        if any(unresolved(entry) for entry in (source_review.get(key) or [])):
            return True
    summary = source_review.get("summary")
    if isinstance(summary, dict):
        for key in ("recoverable_errors", "warnings", "critical_errors"):
            try:
                if int(summary.get(key) or 0) > 0:
                    return True
            except (TypeError, ValueError):
                if summary.get(key):
                    return True
    return False


def source_warning_text(job):
    review = job.get("source_review") or {}
    warnings = job.get("source_warnings") or []
    pages = sorted({int(page) for page in review.get("blocking_pages", [])
                    if str(page).isdigit() and int(page) > 0})
    lines = ["Source evidence needs review.",
             "Verify the original PDF before treating extracted content or PowerPoint corrections as final."]
    if pages:
        lines.append("Pages requiring source review: " + ", ".join(map(str, pages)))
    details = []
    for item in [*warnings, *(review.get("items") or []), *(review.get("issues") or [])]:
        if not isinstance(item, dict):
            continue
        page = item.get("page")
        kind = item.get("kind") or item.get("code") or item.get("type") or "source_evidence_review"
        label = f"Page {page}: {kind}" if isinstance(page, int) else str(kind)
        if label not in details:
            details.append(label)
    if details:
        lines.extend(["", "Unresolved checks:", *[f"- {item}" for item in details]])
    if job.get("correction_review_count"):
        lines.append(f"PowerPoint corrections requiring review: {job['correction_review_count']}")
    return "\n".join(lines) + "\n"


def batch_view(batch_id, owner):
    ws = workspace()
    snapshot = ws.bulk.snapshot(batch_id, owner)
    if not snapshot:
        return None
    batch, rows, all_files, exports = snapshot
    summary, counts = Counter(), Counter()
    jobs, artifacts = [], {}
    for row in rows:
        key = row["id"]
        files = all_files[key]
        groups, issues, pending = pairing(row, files)
        summary.update({"folders": 1, "complete_pairs": int(not pending and not issues),
                        "duplicate": int(bool(row["duplicate_of"])),
                        "missing_pdf": int(not groups["pdf"]), "missing_pptx": int(not groups["pptx"]),
                        "review": int(bool(issues))})
        for file in files:
            summary.update({file["kind"] if file["status"] == "valid" else file["status"]: 1})
        previous = exports.get(key)
        outputs = {}
        if previous:
            root = ws.history_export_dir(batch["phase"], row["source_pdf"], row["bulk_path"])
            legacy_roots = ()
            if legacy := ws.legacy_phase_output_dir(batch["phase"]):
                legacy_roots = (legacy / (row["bulk_path"] or output_stem(row["source_pdf"])),)
            for candidate in validated_exports(root, previous, legacy_roots=legacy_roots):
                if len(candidate) == 2:
                    outputs = candidate
                    break
                if not outputs:
                    outputs = candidate
        status = job_status(batch, row, issues, pending, outputs)
        counts[status] += 1
        base = f"/api/bulk/batches/{batch_id}/jobs/{key}"
        error = row["error"] or row["export_error"]
        source_review = json.loads(row["source_review"]) if row["source_review"] else None
        source_validation = json.loads(row["source_validation"]) if row["source_validation"] else None
        correction_reviews = json_array(row["correction_reviews"])
        source_warnings = json_array(row["source_warnings"])
        has_source_warnings = has_unresolved_source_warnings(source_review, source_warnings)
        applied_corrections = json_array(row["applied_corrections"])
        visual_checks = sum(item.get("render_verification") in {
            "unconfirmed", "visual_check_pending", "no_visual_change_in_renderer", "requires_visual_equation_check"
        } for item in applied_corrections)
        if status in {"failed", "partial"} and not error:
            if row["attempt_status"] == "completed":
                error = "One or more saved outputs are missing or have changed."
            elif row["attempt_error"] in {"PDF is encrypted and requires a password.",
                                         "The PDF could not be processed. Check that the original opens.",
                                         "One or more PDF pages could not be read.",
                                         "The extracted document failed XML validation.",
                                         "The processing worker stopped. Restart the workspace and retry.",
                                         "Processing was interrupted. Retry to start a new attempt."}:
                error = row["attempt_error"]
            else:
                error = "The processing attempt failed. Check the source files and retry."
        jobs.append({"id": key, "folder": row["folder"], "status": status, "issues": issues,
                     "files": [{k: file[k] for k in ("id", "name", "kind", "status", "error")} for file in files],
                     "pdf": [file["name"] for file in groups["pdf"]],
                     "pptx": [file["name"] for file in groups["pptx"]],
                     "stage": row["stage"] if row["attempt_status"] != "queued" else None,
                     "pending": row["pending"],
                     "control": row["attempt_control"],
                     "pages": row["done"], "page_count": row["total"],
                     "slide": row["slide"], "slide_count": row["slides"],
                     "started": row["started"], "finished": row["finished"] or row["attempt_finished"],
                     "error": error, "warnings": row["warnings"] or 0,
                     "source_review": source_review,
                     "draft_output": bool(row["final_draft"] or
                                          (status == "completed_with_warnings" and row["attempt_status"] == "review"
                                           and row["final_status"] == "completed_with_warnings")),
                     "source_validation": source_validation,
                     "source_warnings": source_warnings,
                      "has_source_warnings": has_source_warnings,
                     "publication_status": row["publication_status"],
                     "publication_error": row["publication_error"],
                     "correction_review_count": len(correction_reviews), "visual_check_count": visual_checks,
                     "view": f"/?job={key}" if row["bulk_path"] else None,
                     "downloads": {kind: f"{base}/download/{kind}" for kind in outputs},
                     "can_retry": status in {"failed", "source_review", "canceled", "partial"} or
                                  bool(status == "completed_with_warnings" and row["attempt_status"] == "review")})
        if outputs:
            artifacts[key] = outputs
    count_keys = ("queued", "processing", "paused", "stopped", "completed", "completed_with_warnings",
                  "failed", "partial", "canceled", "source_review", "duplicate")
    summary_keys = ("folders", "pdf", "pptx", "complete_pairs", "missing_pdf", "missing_pptx", "invalid", "review", "pending")
    public = {**batch, "summary": {key: summary[key] for key in summary_keys},
              "counts": {"total": len(rows), **{key: counts[key] for key in count_keys}},
              "jobs": jobs, "download": f"/api/bulk/batches/{batch_id}/download" if artifacts else None}
    return public, artifacts


@bulk_api.get("/batches/<batch_id>")
def batch(batch_id):
    found = batch_view(batch_id, browser_owner())
    return jsonify(found[0]) if found else fail("Batch not found.", 404)


@bulk_api.get("/batches/<batch_id>/jobs/<job_id>/download/<kind>")
def download(batch_id, job_id, kind):
    found = batch_view(batch_id, browser_owner())
    item = found[1].get(job_id, {}).get(kind) if found else None
    if not item:
        return fail("The validated output is not available.", 404)
    path, _ = item
    if kind == "xml":
        return download_saved_xml(path)
    job = next((entry for entry in found[0]["jobs"] if entry["id"] == job_id), {})
    stem = output_stem(job.get("pdf", [path.stem])[0])
    return send_file(path, as_attachment=True, download_name=f"{stem}.pptx")


@bulk_api.get("/batches/<batch_id>/download")
def download_all(batch_id):
    found = batch_view(batch_id, browser_owner())
    if not found:
        return fail("Batch not found.", 404)
    public, artifacts = found
    if not artifacts:
        return fail("There are no validated results to download yet.", 409)
    archive = SpooledTemporaryFile(max_size=1024 * 1024)
    try:
        with ZipFile(archive, "w") as zip_file:
            for job in public["jobs"]:
                outputs = artifacts.get(job["id"], {})
                if not {"xml", "pptx"} <= set(outputs) or not job.get("pdf"):
                    continue
                folder = str(job.get("folder", "")).replace("\\", "/").strip("/")
                if not relative_path(folder):
                    raise ValueError("A bulk document folder is not a safe relative path.")
                stem = output_stem(job["pdf"][0])
                xml_path, xml_assets = outputs["xml"]
                deck_path, _ = outputs["pptx"]
                if any(not path.is_file() for path in [xml_path, deck_path, *xml_assets.values()]):
                    raise ValueError("A validated bulk output or referenced image is missing.")
                zip_file.write(xml_path, f"{folder}/{stem}.xml")
                zip_file.write(deck_path, f"{folder}/{stem}.pptx")
                for relative, asset in xml_assets.items():
                    if not relative_path(relative):
                        raise ValueError("A bulk image path is not a safe relative path.")
                    zip_file.write(asset, f"{folder}/{relative}")
        archive.seek(0)
    except (OSError, ValueError):
        archive.close()
        current_app.logger.exception("Could not package the bulk results")
        return fail("The bulk ZIP could not be created. Check available disk space and retry.", 500)
    return send_file(archive, mimetype="application/zip", as_attachment=True, download_name="Bulk_Results.zip")
