"""Document diagnostics, local OCR, layout reconstruction and validated XML."""
from __future__ import annotations
import hashlib, json, os, time, traceback
from dataclasses import asdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Callable

from config.settings import Settings
from diagnostics.page_diagnostics import analyze_page
from diagnostics.page_diagnostics import text_health
from diagnostics.profile import decorate_document, quality_gate
from quality.layout_fidelity import layout_fidelity
from quality.source_validation import reconcile_native_reading_order
from ingestion.discover import describe
from layout.model import PageIR, DocIR, Line, Block, Span, ir_from_dict
from layout import native, reconstruct, kinds, figures, ocr_geometry, equations, pseudocode, doclayout, region_association, running
from layout.docling_adapter import DoclingLayout
from ocr import engine as ocr
from ocr.automatic import try_tesseract
from ocr.paddle import ARABIC_RECOGNIZER
from ocr.router import OCRRouter
from ocr.recognition import ENGINE_MODES
from quality.qa import page_confidence, doc_quality
from quality.numeric_conflicts import numeric_conflicts
from utils.cache import Cache, file_key
from utils.logs import AuditLog
from utils.naming import xml_name
from utils.textutil import ISO_TO_TESS, detect_lang, language_profile, norm_cmp, norm_ws
from reporting.exports import write_report
from reporting import execution as execution_reports
from utils import execution_audit as model_audit
from xml_engine.serializer import to_xml
from xml_engine.validate import validate_xml, verify_unicode
from xml_engine.completeness import compare_content, numeric_values
from xml_engine.assets import inspect_assets


PAGE_REUSE_IGNORED_SETTINGS = {
    "ocr_retry_pages", "workers", "workspace_workers", "use_cache", "cache_dir",
    "audit_private_responses", "resume", "pptx_suffix_rule",
}
RECONSTRUCTION_REVISION = 2
PAGE_REUSE_TARGETED_OCR_SETTINGS = {
    # These are inference choices that a targeted retry intentionally applies to
    # the selected page(s). Keep OCR decision thresholds in the fingerprint.
    "ocr_backend", "ocr_language", "ocr_dpi", "ocr_arabic_dpi", "ocr_dpi_fast",
    "ocr_psm", "ocr_timeout_s", "glm_ocr_url", "glm_ocr_model", "glm_ocr_timeout_s",
    "glm_ocr_keep_alive", "glm_ocr_retries", "glm_ocr_max_edge", "glm_ocr_tokens",
    "paddle_vl_url", "paddle_vl_model", "paddle_vl_pipeline_version", "paddle_vl_model_source",
    "paddle_vl_device", "paddle_vl_timeout_s", "paddle_vl_keep_alive", "paddle_ocr_timeout_s",
    "paddle_det_model_dir", "paddle_rec_model_dir", "paddle_ocr_lang", "paddle_ocr_unknown_lang",
    "tesseract_cmd", "tessdata_dir", "ocr_automatic_tesseract_enabled",
    "ocr_automatic_tesseract_min_confidence", "formula_glm_on_other_engines",
    "formula_pix2tex_checkpoint", "formula_pix2tex_python",
}


def extraction_settings_fingerprint(settings) -> str:
    """Fingerprint PDF-to-IR behavior, excluding attempt-local OCR routing overrides."""
    values = settings.to_dict() if hasattr(settings, "to_dict") else dict(settings)
    compatible = {}
    for key, value in values.items():
        if (key in PAGE_REUSE_IGNORED_SETTINGS or key in PAGE_REUSE_TARGETED_OCR_SETTINGS
                or key.startswith(("amend_", "ollama_"))):
            continue
        compatible[key] = value
    behavior = {"reconstruction_revision": RECONSTRUCTION_REVISION, "settings": compatible}
    payload = json.dumps(behavior, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def ocr_settings_fingerprint(settings) -> str:
    values = settings.to_dict() if hasattr(settings, "to_dict") else dict(settings)
    selected = {key: value for key, value in values.items()
                if key.startswith(("ocr_", "glm_ocr_", "paddle_ocr_", "paddle_vl_", "tesseract_"))
                and key != "ocr_retry_pages"}
    if "native_unmapped_compare_max_ratio" in values:
        selected["native_unmapped_compare_max_ratio"] = values["native_unmapped_compare_max_ratio"]
    payload = json.dumps(selected, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def page_reuse_settings_compatible(previous, current) -> bool:
    """Permit changed OCR choices only for an explicitly targeted retry; invalidate other changes."""
    previous_values = previous.to_dict() if hasattr(previous, "to_dict") else dict(previous)
    current_values = current.to_dict() if hasattr(current, "to_dict") else dict(current)
    if not current_values.get("ocr_retry_pages"):
        return False
    return extraction_settings_fingerprint(previous_values) == extraction_settings_fingerprint(current_values)


def page_ir_fingerprint_compatible(previous_ir: DocIR, expected: str) -> bool:
    """Allow a verified same-source legacy IR during an explicit targeted retry."""
    return (previous_ir.meta.get("extraction_settings_sha256") == expected
            or bool(previous_ir.meta.get("targeted_reuse_verified_by_workspace")))


CHECKPOINT_VERSION = 1


def load_page_checkpoint(path: Path, source_hash: str, settings_hash: str, page_count: int) -> dict[int, PageIR]:
    """Load only individually valid pages whose source and extraction settings still match."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if (payload.get("version") != CHECKPOINT_VERSION or payload.get("source_sha256") != source_hash
                or payload.get("extraction_settings_sha256") != settings_hash
                or payload.get("page_count") != page_count or not isinstance(payload.get("pages"), dict)):
            return {}
    except (OSError, TypeError, ValueError):
        return {}
    pages = {}
    for number, value in payload["pages"].items():
        try:
            page_number = int(number)
            page = PageIR(**value)
            if 1 <= page_number <= page_count and page.n == page_number:
                pages[page_number] = page
        except (TypeError, ValueError, KeyError):
            continue
    return pages


def save_page_checkpoint(path: Path, source_hash: str, settings_hash: str, page_count: int,
                         pages: dict[int, PageIR]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": CHECKPOINT_VERSION, "source_sha256": source_hash,
               "extraction_settings_sha256": settings_hash, "page_count": page_count,
               "pages": {str(number): asdict(page) for number, page in sorted(pages.items())}}
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, path)

def ocr_cache_identity(settings, installed):
    if not settings.use_cache or not installed or not settings.tessdata_dir:
        return None
    from hashlib import sha256

    binary = Path(ocr.find_tesseract(settings)).resolve()
    models = [Path(settings.tessdata_dir) / f"{pack}.traineddata" for pack in sorted(installed)]
    if not binary.is_file() or not all(path.is_file() for path in models):
        return None
    inputs = [file_key(binary), *(file_key(path) for path in models), str(settings.ocr_psm), ocr.cv2.__version__]
    return sha256("|".join(inputs).encode()).hexdigest()


def _lines_to_json(lines):
    return [{**l.__dict__, "spans": [s.__dict__ for s in l.spans]} for l in lines]


def _lines_from_json(arr):
    return [Line(**{**a, "bbox": tuple(a["bbox"]), "spans": [Span(**s) for s in a.get("spans", [])]}) for a in arr]


def _ocr_cached(page, cache, identity, fkey, lang, settings, installed, deskew, dpi):
    key = ("language-order-v2", identity, fkey, f"p{page.number + 1}", f"{dpi}_{lang}_{int(deskew)}")
    hit = cache.get(*key) if identity else None
    if hit:
        return _lines_from_json(hit["lines"]), hit["info"], True
    lines, info = ocr.ocr_page(page, lang, dpi, settings, installed, orient=deskew, deskew=deskew)
    if identity and lines:
        cache.put({"lines": _lines_to_json(lines), "info": info}, *key)
    return lines, info, False


def _text_of(lines) -> str:
    return " ".join(l.text for l in lines)


def _numbers_disagree(native_text, recognized_text):
    return bool(numeric_conflicts(native_text, recognized_text))


def _native_numbers_reliable(diag, native_text):
    health = text_health(native_text)
    return (health["chars"] > 0 and health["ctrl"] <= .002 and health["pua"] <= .001
            and not health["moji"] and not diag.get("native_decoding_risk")
            and not diag.get("appears_scanned") and not diag.get("mixed_content")
            and not diag.get("native_unmapped_characters")
            and int(diag.get("native_chars") or 0) > 0)


def process_pdf(pdf: Path, settings: Settings, out_dir: Path, work_dir: Path, audit: AuditLog,
                deadline: float | None = None, progress: Callable[[int, int], None] | None = None,
                processing: Callable[[dict], None] | None = None, *, document_id=None, bulk_layout_runtime=None,
                previous_ir: DocIR | None = None, previous_execution_evidence: dict | None = None,
                checkpoint_hook: Callable[[int, str], None] | None = None) -> dict:
    private = work_dir / "private-model-responses" if settings.audit_private_responses else None
    with model_audit.scope(document_id or pdf.stem, file_key(pdf), private):
        try:
            result = _process_pdf(pdf, settings, out_dir, work_dir, audit, deadline, progress, processing,
                                  bulk_layout_runtime, previous_ir, previous_execution_evidence, checkpoint_hook)
        except Exception:
            save_execution_reports(work_dir, pdf.stem, {})
            raise
        if "execution_evidence" not in result:
            save_execution_reports(work_dir, pdf.stem, result)
        return result


def _process_pdf(pdf, settings, out_dir, work_dir, audit, deadline, progress, processing, bulk_layout_runtime,
                 previous_ir, previous_execution_evidence, checkpoint_hook):
    with ExitStack() as resources:
        return _extract_pdf(pdf, settings, out_dir, work_dir, audit, deadline, progress, processing, resources,
                            bulk_layout_runtime, previous_ir, previous_execution_evidence, checkpoint_hook)


def _extract_pdf(pdf, settings, out_dir, work_dir, audit, deadline, progress, processing, resources,
                 bulk_layout_runtime, previous_ir, previous_execution_evidence, checkpoint_hook):
    import pymupdf
    from rapidfuzz import fuzz
    t0 = time.time()
    doc_id = pdf.stem
    res = {"doc_id": doc_id, "file": pdf.name, "ok": False, "pages": 0, "error": "", "page_log": []}
    cache = Cache(work_dir / settings.cache_dir, settings.use_cache)
    router = OCRRouter(settings, work_dir / "recognition" / doc_id) if settings.ocr_backend != "tesseract" else None
    layout = DoclingLayout(settings)
    resources.callback(layout.close)
    if router:
        resources.callback(router.close)
    counts = {"required": 0, "glm_ocr": 0, "paddle_ocr": 0, "failed": 0, "review": 0}
    res["processing_counts"] = counts

    def stage(name: str, **values) -> None:
        if processing:
            processing({"stage": name, "counts": dict(counts), **values})

    def extract_figures_checked(page, table_boxes, diagnostics, page_number, lines=None):
        issues = []
        try:
            figures_found = native.extract_figures(page, settings, table_boxes, lines, issues=issues)
        except Exception as error:
            figures_found = []
            issues.append({"stage": "figure_extraction", "error_type": type(error).__name__,
                           "message": str(error)[:500] or "No error detail was provided."})
        if issues:
            diagnostics["figure_extraction"] = {"status": "partial", "figures": len(figures_found),
                                                  "issues": issues}
            reason = "Figure extraction was incomplete; verify the source page before publishing its visuals."
            diagnostics.setdefault("review_reasons", []).append(reason)
            audit.event("extraction", "figure_extraction_warning", doc=doc_id, page=page_number,
                        figures=len(figures_found), issues=issues)
            stage("figure_extraction", page=page_number, state="review_required", figures=len(figures_found),
                  issues=issues)
        else:
            diagnostics["figure_extraction"] = {"status": "completed", "figures": len(figures_found),
                                                  "issues": []}
        return figures_found

    fkey = model_audit.current()["document_sha256"]
    stage("diagnostics", state="running")
    try:
        doc = resources.enter_context(pymupdf.open(str(pdf)))
    except Exception as e:
        audit.event("ingestion", "unreadable", doc=doc_id, error=str(e))
        res["error"] = f"cannot open: {e}"
        _write_xml(out_dir, pdf, b'<?xml version="1.0" encoding="UTF-8"?>\n<document lang="und"/>\n')
        return res
    if not doc.is_pdf:
        res["error"] = "The uploaded file is not a PDF."
        return res
    if doc.needs_pass:
        res["error"] = "PDF is encrypted and requires a password."
        return res
    n = doc.page_count
    if not n:
        res["error"] = "PDF contains no pages."
        return res
    retry_pages = {int(number) for number in settings.ocr_retry_pages if str(number).isdigit()}
    retry_pages = {number for number in retry_pages if 1 <= number <= n}
    reuse_pages = set()
    checkpoint_path = work_dir / "checkpoints" / "page-ir.json"
    extraction_fingerprint = extraction_settings_fingerprint(settings)
    checkpoint_pages = load_page_checkpoint(checkpoint_path, fkey, extraction_fingerprint, n)
    if previous_ir:
        previous_source = previous_ir.meta.get("source_sha256")
        previous_page_count = len(previous_ir.pages)
        current_fingerprint = extraction_settings_fingerprint(settings)
        previous_fingerprint = previous_ir.meta.get("extraction_settings_sha256")
        legacy_fingerprint_reuse = (previous_ir.meta.get("extraction_settings_sha256") != current_fingerprint
                                    and bool(previous_ir.meta.get("targeted_reuse_verified_by_workspace")))
        rejection = ("no_valid_target_pages" if not retry_pages else
                     "source_hash_mismatch" if previous_source != fkey else
                     "page_count_mismatch" if previous_page_count != n else
                     "extraction_settings_changed" if not page_ir_fingerprint_compatible(
                         previous_ir, current_fingerprint) else None)
        if rejection:
            audit.event("cache", "page_ir_reuse_rejected", doc=doc_id, reason=rejection,
                        source_hash_matches=previous_source == fkey, saved_pages=previous_page_count, pages=n)
            previous_ir = None
        else:
            reuse_pages = set(range(1, n + 1)) - retry_pages
            if legacy_fingerprint_reuse and previous_fingerprint != current_fingerprint:
                audit.event("cache", "legacy_page_ir_reused", doc=doc_id,
                            stored_fingerprint=previous_fingerprint,
                            active_fingerprint=current_fingerprint,
                            reused_pages=sorted(reuse_pages),
                            invalidated_retry_pages=sorted(retry_pages),
                            source_hash_matches=True, extraction_settings_compatible=True)
            if previous_execution_evidence:
                trace = model_audit.current()
                trace["executions"].extend({**row, "historical": True}
                                           for row in previous_execution_evidence.get("executions", []))
            for page_number in reuse_pages:
                checkpoint_pages[page_number] = previous_ir.pages[page_number - 1]
    elif checkpoint_pages:
        reuse_pages = set(checkpoint_pages) - retry_pages
        pages = [checkpoint_pages.get(number) or PageIR(n=number, width=1, height=1)
                 for number in range(1, n + 1)]
        previous_ir = DocIR(doc_id=doc_id, path=str(pdf), pages=pages,
                            meta={"source_sha256": fkey,
                                  "extraction_settings_sha256": extraction_fingerprint,
                                  "execution_trace_id": "checkpoint-recovery"})
        audit.event("cache", "page_checkpoint_recovery", doc=doc_id,
                    reused_pages=sorted(reuse_pages), invalidated_retry_pages=sorted(retry_pages))
    if settings.ocr_retry_pages:
        missing_pages = set(range(1, n + 1)) - retry_pages - reuse_pages
        if not retry_pages or missing_pages:
            audit.event("cache", "targeted_retry_blocked", doc=doc_id,
                        retry_pages=sorted(retry_pages), missing_saved_pages=sorted(missing_pages))
            raise ValueError("Flagged-page retry requires valid page targets and saved results for every other page.")
    if progress:
        progress(0, n)
    res["pages"] = n
    installed = ocr.available_langs(settings) if settings.ocr_enabled and settings.ocr_backend in {"tesseract", "automatic"} else set()
    cache_identity = ocr_cache_identity(settings, installed)
    _, metadata_language = doc.xref_get_key(doc.pdf_catalog(), "Lang")
    metadata_language = metadata_language.split("-", 1)[0].lower()
    audit.event("analysis", "start", doc=doc_id, pages=n)
    # ---- Document Analysis agent: per-page diagnostics ------------------------------------------
    diags = []
    for i in range(n):
        if i + 1 in reuse_pages:
            diagnostic = deepcopy(previous_ir.pages[i].diag)
            diagnostic["processing_cache"] = {
                "state": "reused", "kind": "validated_page_ir",
                "source_extraction_fingerprint": previous_ir.meta.get("extraction_settings_sha256")}
            diags.append(diagnostic)
            stage("diagnostics", page=i + 1, reused_cached=True)
            continue
        try:
            diags.append(analyze_page(doc[i], settings, metadata_language))
            stage("diagnostics", page=i + 1, preview_text=doc[i].get_text("text")[:1200],
                  preview_source="native")
        except Exception as e:
            diags.append({"page": i + 1, "health": "error", "decision": "native", "reasons": [str(e)], "native_chars": 0, "width": 595, "height": 842})
            audit.event("analysis", "page_error", doc=doc_id, page=i + 1, error=str(e))
    for diagnostic in diags:
        if diagnostic["page"] not in retry_pages:
            continue
        diagnostic["source_recovery"] = {"targeted": True, "attempt": "automatic_ocr_fallback",
                                         "reason": "A prior source validation check identified this page."}
        diagnostic["decision"] = "ocr"
        diagnostic["ocr_required"] = True
        diagnostic.setdefault("reasons", []).append("Targeted OCR recovery was requested by source validation.")
    counts["required"] = sum(bool(d.get("ocr_required")) for d in diags)
    usable = " ".join(doc[i].get_text()[:3000] for i in range(n) if diags[i]["health"] in ("healthy", "suspicious"))[:24000]
    lang = detect_lang(usable)
    arabic_document = ((metadata_language == "ar" or any(d.get("lang_hint") == "ar" for d in diags))
                       and not any(d.get("scripts", {}).get("latin", 0) > d.get("scripts", {}).get("arab", 0)
                                   for d in diags))
    audit.event("analysis", "doc_language", doc=doc_id, lang=lang, healthy_pages=sum(d["health"] == "healthy" for d in diags),
                decisions={k: sum(d["decision"] == k for d in diags) for k in ("native", "compare", "ocr")})
    stage("diagnostics", state="failed" if any(d["health"] == "error" for d in diags) else "completed")
    layout_options = {"bulk_layout_runtime": bulk_layout_runtime} if bulk_layout_runtime else {}
    layout_selection = (retry_pages if retry_pages else set(range(1, n + 1)) - reuse_pages) if previous_ir else None
    layout_pages = detect_layout(doc, settings, work_dir, stage, audit,
                                 include_pages=layout_selection, **layout_options)
    if previous_ir:
        for page_number in reuse_pages:
            old_layout = previous_ir.pages[page_number - 1].diag.get("layout", {})
            layout_pages[page_number - 1] = {"status": old_layout.get("status", "skipped"),
                                             "detections": old_layout.get("detections", []),
                                             "execution_ids": old_layout.get("execution_ids", []),
                                             "error": old_layout.get("error", "")}
    # ---- OCR & Extraction agent ---------------------------------------------------------------
    stage("ocr", state="running")
    raw = []
    for i in range(n):
        if checkpoint_hook:
            checkpoint_hook(i + 1, "page_start")
        d = diags[i]; tp = time.time()
        if i + 1 in reuse_pages:
            prior_page = previous_ir.pages[i]
            context_lines = [Line(text=block.text, bbox=tuple(block.bbox), size=block.size or 10.0,
                                  bold=any(span.bold for span in block.spans),
                                  italic=any(span.italic for span in block.spans), spans=block.spans,
                                  conf=block.conf, source=block.source,
                                  rtl=block.language.get("direction") == "rtl")
                             for block in prior_page.blocks if block.text.strip() and block.bbox]
            rec = {"n": i + 1, "w": d.get("width", prior_page.width), "h": d.get("height", prior_page.height),
                   "lines": context_lines, "tables": [], "figs": [], "source": prior_page.source,
                   "diag": d, "blocks": None, "cached": True}
            raw.append(rec)
            ocr_info = d.get("ocr", {})
            for engine, key in (("glm-ocr", "glm_ocr"), ("paddleocr", "paddle_ocr"),
                                ("paddleocr-vl", "paddle_vl"), ("tesseract", "tesseract")):
                if ocr_info.get("engine") == engine and ocr_info.get("status") == "accepted":
                    counts[key] = counts.get(key, 0) + 1
            counts["failed"] += bool(d.get("ocr_required") and
                                     (d.get("error") or ocr_info.get("status") == "review_required"))
            counts["review"] += bool(ocr_info.get("requires_review") or d.get("error"))
            res["page_log"].append({"page": i + 1, "source": prior_page.source, "health": d.get("health"),
                                    "native_chars": d.get("native_chars", 0),
                                    "ocr_required": d.get("ocr_required", False), "ocr": ocr_info,
                                    "seconds": 0.0, "reused": True})
            audit.event("cache", "page_ir_reused", doc=doc_id, page=i + 1,
                        source_trace_id=previous_ir.meta.get("execution_trace_id"))
            if progress:
                progress(i + 1, n)
            stage("extracted", page=i + 1, elapsed_seconds=0.0,
                  ocr_required=bool(d.get("ocr_required")), reused_cached=True,
                  preview_text=_text_of(context_lines)[:1200], preview_source=prior_page.source)
            continue
        page_language = d.get("lang_hint", "und")
        unmapped_ratio = int(d.get("native_unmapped_characters") or 0) / max(1, int(d.get("native_chars") or 0))
        native_language_unreliable = (d.get("health") == "corrupt"
                                      and (float(d.get("pua_ratio") or 0) >= .10 or unmapped_ratio >= .10))
        if settings.ocr_language == "ar-en":
            native_language = d.get("native_language", {})
            latin_only = (native_language.get("script") == "latin" and native_language.get("confidence", 0) >= .6
                          and not d.get("scripts", {}).get("arab"))
            page_language = "en" if latin_only else "ar"
        elif settings.ocr_language in {"ar", "en"}:
            page_language = settings.ocr_language
        elif native_language_unreliable and arabic_document:
            # A corrupt symbol-font layer can expose only Latin remnants while
            # neighboring pages establish the document's Arabic script.
            page_language = "ar"
        elif native_language_unreliable and lang in ISO_TO_TESS and lang != "und":
            page_language = lang
        elif page_language == "und" and (arabic_document or (
                d.get("scripts", {}).get("arab", 0) >= 8 and d.get("native_language", {}).get("script") == "arab")):
            page_language = "ar"
        d["ocr_language_requested"] = settings.ocr_language or "auto"
        d["ocr_language_hint"] = page_language
        fast = bool(deadline and time.time() > deadline)
        dpi = settings.ocr_dpi_fast if fast else settings.ocr_dpi
        rec = {"n": i + 1, "w": d["width"], "h": d["height"], "lines": [], "tables": [], "figs": [],
               "source": "native", "diag": d, "blocks": None}
        try:
            page = doc[i]
            decision = d["decision"]
            if fast and decision == "compare":
                decision = "native"; d["reasons"].append("fast mode: compare skipped")
                d["ocr"] = {"engine": None, "status": "skipped", "requires_review": True}
            recovery = None
            if decision == "ocr" and settings.ocr_enabled and router is not None:
                recovery = router.recover_unmapped_text(page, dpi, d,
                    lambda engine: stage("ocr", page=i + 1, engine=engine))
            if d.get("native_unmapped_compare") and settings.ocr_backend == "automatic":
                # A few unmapped glyphs must not cause a full-page OCR result to
                # replace otherwise readable multilingual source text.
                rec["lines"] = native.extract_lines(page)
                d["ocr"] = {"engine": None, "status": "review_required", "requires_review": True,
                            "reason": "A small number of source glyphs are unmapped; native text was preserved."}
                d["reasons"].append("The original text was preserved; verify the unmapped glyphs against the PDF.")
                audit.event("ocr", "selection", doc=doc_id, page=i + 1, **d["ocr"])
            elif recovery:
                rec["lines"], d["ocr"] = recovery
                rec["source"] = "native+ocr" if any(line.source == "native" for line in rec["lines"]) else "ocr"
                if _native_numbers_reliable(d, page.get_text()) and _numbers_disagree(page.get_text(), _text_of(rec["lines"])):
                    d["ocr"].update(requires_review=True,
                                    review_reason="OCR and embedded PDF text disagree on numeric values.")
                rec["figs"] = extract_figures_checked(page, [], d, i + 1)
                audit.event("ocr", "selection", doc=doc_id, page=i + 1, **d["ocr"])
            elif decision != "native" and settings.ocr_enabled and settings.ocr_backend in ENGINE_MODES:
                model_names = {"glm-ocr": settings.glm_ocr_model, "paddleocr-vl": settings.paddle_vl_model}
                local_result, local_attempt = (None, None)
                if settings.ocr_backend == "automatic":
                    stage("ocr", page=i + 1, engine="tesseract", model=page_language)
                    local_result, local_attempt = try_tesseract(
                        page, page_language, dpi, d, layout_pages[i], settings, installed,
                        native_text=page.get_text())
                if local_result:
                    result, info = local_result, local_attempt["info"]
                    info["attempts"] = [{key: value for key, value in local_attempt.items() if key != "info"}]
                    audit.event("ocr", "automatic_local_selection", doc=doc_id, page=i + 1,
                                engine="tesseract", confidence=info.get("confidence"),
                                language=info.get("language", {}).get("language"))
                else:
                    result, info = router.recognise(page, page_language, dpi, d,
                                                   lambda engine: stage("ocr", page=i + 1, engine=engine, model=model_names.get(engine)),
                                                   event=lambda attempt: stage("ocr_attempt", page=i + 1, **attempt),
                                                   layout=layout_pages[i])
                    if local_attempt:
                        prior = {key: value for key, value in local_attempt.items() if key != "info"}
                        info["attempts"] = [prior, *info.get("attempts", [])]
                        info["fallback_reason"] = "The local OCR candidate did not pass its language, layout, and confidence checks."
                        stage("ocr_attempt", page=i + 1, **prior)
                d["ocr"] = info
                if (result and page_language == "und" and result.language.get("scripts", {}).get("arab", 0) >= 8):
                    page_language = d["ocr_language_hint"] = "ar"
                if result and _native_numbers_reliable(d, page.get_text()) and _numbers_disagree(page.get_text(), result.text()):
                    info.update(requires_review=True,
                                review_reason="OCR and embedded PDF text disagree on numeric values.")
                if result and decision == "compare":
                    native_text = page.get_text()
                    ocr_text = result.text()
                    similarity = fuzz.token_set_ratio(norm_cmp(native_text), norm_cmp(ocr_text)) / 100
                    numeric_disagreement = (_native_numbers_reliable(d, native_text)
                                            and _numbers_disagree(native_text, ocr_text))
                    d["compare_similarity"] = round(similarity, 3)
                    d["comparison_candidates"] = {
                        "native": {"characters": len(native_text), "sha256": hashlib.sha256(
                            native_text.encode("utf-8", errors="replace")).hexdigest()},
                        "ocr": {"engine": result.engine, "model": result.model,
                                "characters": len(ocr_text), "sha256": hashlib.sha256(
                                    ocr_text.encode("utf-8", errors="replace")).hexdigest()},
                    }
                    if d.get("native_unmapped_compare") and settings.ocr_backend == "automatic":
                        info.update(requires_review=True,
                                    review_reason="The mostly readable native text contains unmapped glyphs; verify those glyphs against the PDF.")
                        result = None
                    elif d.get("native_decoding_risk"):
                        d["compare_order_similarity"] = round(fuzz.ratio(norm_ws(native_text), norm_ws(ocr_text)) / 100, 3)
                        d["native_order_corroborated"] = norm_ws(native_text) == norm_ws(result.text()) and not info["requires_review"]
                        visual_arabic = (page_language == "ar" and result.engine in {"paddleocr", "tesseract"}
                                         and not info["requires_review"] and result.lines
                                         and all(line.bbox for line in result.lines))
                        if d["native_order_corroborated"] or not visual_arabic:
                            info["requires_review"] |= not d["native_order_corroborated"]
                            result = None
                    elif similarity >= settings.native_vs_ocr_min_similarity:
                        if numeric_disagreement:
                            d["reasons"].append("OCR and native text disagree on numeric values. Review the source before relying on either.")
                            info["requires_review"] = True
                        else:
                            d["reasons"].append("Kept native text after comparing OCR.")
                        result = None
                    else:
                        d["reasons"].append("OCR and native text disagree. Review before relying on the result.")
                        if d.get("native_language", {}).get("direction") in {"rtl", "mixed"}:
                            # The router has already checked script, confidence,
                            # geometry and recognition issues. Keep this candidate
                            # as a review draft so an RTL native decoding failure
                            # does not silently discard a potentially complete
                            # reading. Source disagreement remains a hard review
                            # requirement and both candidates stay traceable.
                            info.update(requires_review=True,
                                        review_reason=("OCR and embedded PDF text disagree on this right-to-left page. "
                                                       "The OCR candidate is retained as a draft; compare it with the source."))
                            d["ocr_candidate_selected_for_review"] = True
                        else:
                            info["requires_review"] = True
                            result = None
                if result and d.get("mixed_content"):
                    similarity = fuzz.partial_ratio(norm_cmp(page.get_text()).strip(), norm_cmp(result.text()))
                    if similarity < settings.native_vs_ocr_min_similarity * 100:
                        d["reasons"].append("The OCR result could not corroborate the sparse native text.")
                        info["requires_review"] = True
                if result and page_language == "ar":
                    recognized = result.text()
                    if d.get("scripts", {}).get("latin", 0) >= 8 and not result.language.get("scripts", {}).get("latin"):
                        d["reasons"].append("OCR did not retain Latin text present in the embedded layer.")
                        info["requires_review"] = True
                    if (result.language.get("direction") == "mixed"
                            and recognized.count("(") != recognized.count(")")):
                        d["reasons"].append("Mixed-direction OCR contains unmatched parentheses. Verify punctuation against the source.")
                        info["requires_review"] = True
                if info.get("review_reason"):
                    d["reasons"].append(info["review_reason"])
                audit.event("ocr", "selection", doc=doc_id, page=i + 1, **info)
                if result:
                    rec["lines"], rec["blocks"], rec["source"] = result.lines, result.blocks or None, "ocr"
                    if result.raw.get("coordinate_space") == "rendered-page-points":
                        info["display_coordinates"] = True
                    if result.engine == "paddleocr" and result.model == ARABIC_RECOGNIZER:
                        low_confidence = sum(line.conf < 65 for line in result.lines)
                        if low_confidence:
                            d["reasons"].append(f"{low_confidence} Arabic OCR regions have low recognition confidence.")
                            info.update(requires_review=True, low_confidence_regions=low_confidence)
                        regions = layout_pages[i]["detections"]
                        if info.get("display_coordinates"):
                            regions = [{**region, "bbox": region["display_bbox"]} for region in regions]
                        rec["lines"] = reconstruct.join_arabic_fragments(rec["lines"], regions)
                    if d["health"] != "absent":
                        rec["figs"] = extract_figures_checked(page, [], d, i + 1)
                        if rec["lines"] and not d["rotation"]:
                            rec["lines"] = native.recover_running_text(page, rec["lines"], settings.header_band)
                else:
                    info.pop("selected_execution_ids", None)
                    rec["lines"] = native.extract_lines(page)
                    if info["requires_review"]:
                        d["reasons"].append("OCR requires manual review. The source page and any native text were retained.")
            elif decision in ("ocr", "compare") and settings.ocr_enabled and settings.ocr_backend == "tesseract" and installed:
                stage("ocr", page=i + 1, engine="tesseract")
                deskew = d["health"] == "absent" and d["image_coverage"] > 0.6
                if page_language == "und":
                    page_language = ocr.pick_language(page, settings, installed)
                    audit.event("ocr", "page_language_by_trial", doc=doc_id, page=i + 1, lang=page_language)
                with model_audit.details(selected_ocr_engine="tesseract", ocr_engine="tesseract"):
                    olines, info, cached = _ocr_cached(page, cache, cache_identity, fkey, page_language, settings,
                                                   installed, deskew, dpi)
                oconf = sum(l.conf for l in olines) / len(olines) if olines else 0.0
                otext = _text_of(olines)
                d["ocr"] = {"engine": "tesseract", "status": "accepted" if olines else "review_required",
                            "requires_review": not bool(olines), "confidence": round(oconf, 1) if olines else None,
                            "dpi": dpi, "langs": info.get("langs"), "conf": round(oconf, 1), "cached": cached,
                            "lines": len(olines), **{k: info[k] for k in ("rotate", "skew", "osd_script", "retry") if k in info}}
                if d.get("appears_scanned") and d.get("native_chars", 0) < settings.native_min_chars:
                    d["ocr"].update(requires_review=True,
                                    review_reason="Tesseract text on a scanned page has no embedded text to corroborate it.")
                    d["reasons"].append(d["ocr"]["review_reason"])
                if decision == "ocr":
                    use_ocr = bool(olines) or d["native_chars"] == 0
                    if not olines and d["health"] != "absent":
                        use_ocr = False; d["reasons"].append("OCR found no text; kept native layer")
                else:   # compare
                    nlines = native.extract_lines(page)
                    sim = fuzz.token_set_ratio(norm_cmp(_text_of(nlines)), norm_cmp(otext)) / 100.0 if olines else 1.0
                    d["compare_similarity"] = round(sim, 3)
                    use_ocr = (not d.get("native_decoding_risk") and bool(olines)
                               and oconf >= 45 and sim < settings.native_vs_ocr_min_similarity)
                    rec["lines"] = nlines
                    audit.event("diagnostics", "compare", doc=doc_id, page=i + 1, similarity=round(sim, 3), ocr_conf=round(oconf, 1), chosen="ocr" if use_ocr else "native")
                if use_ocr:
                    d["ocr"]["selected_execution_ids"] = [] if cached else info.get("selected_execution_ids", [])
                    rec["lines"], rec["source"] = olines, "ocr"
                    if d["health"] != "absent":     # digital page with broken text: keep real figures
                        rec["figs"] = extract_figures_checked(page, [], d, i + 1)
                        if not (d["rotation"] or info.get("rotate") or info.get("skew")):
                            rec["lines"] = native.recover_running_text(page, olines, settings.header_band)
                elif decision == "ocr":
                    rec["lines"] = native.extract_lines(page)
            else:
                rec["lines"] = native.extract_lines(page)
                if decision in ("ocr", "compare"):
                    reason = ("OCR is disabled." if not settings.ocr_enabled
                              else "The configured OCR engine is unavailable.")
                    d["reasons"].append(reason)
                    d["ocr"] = {"engine": None, "status": "review_required", "requires_review": True}
            if rec["source"] == "native" and rec["lines"] and d["health"] in ("healthy", "suspicious"):
                rec["tables"] = native.extract_tables(page, settings, layout_pages[i]["detections"], rec["lines"])
                rec["figs"] = extract_figures_checked(page, [t.bbox for t in rec["tables"]], d, i + 1,
                                                       rec["lines"])
            audit.event("extraction", "page", doc=doc_id, page=i + 1, source=rec["source"], health=d["health"], lines=len(rec["lines"]),
                        tables=len(rec["tables"]), figures=len(rec["figs"]), seconds=round(time.time() - tp, 2))
        except Exception as e:
            audit.event("extraction", "page_error", doc=doc_id, page=i + 1, error=str(e), trace=traceback.format_exc()[-600:])
            d["error"] = str(e)
            d["reasons"].append("A page extraction step failed.")
            if not rec["lines"]:
                try:
                    rec["lines"] = native.extract_lines(doc[i])
                except Exception:
                    pass
        raw.append(rec)
        d["selected_ocr_engine"] = settings.ocr_backend
        ocr_info = d.get("ocr", {})
        for engine, key in (("glm-ocr", "glm_ocr"), ("paddleocr", "paddle_ocr"), ("paddleocr-vl", "paddle_vl"),
                            ("tesseract", "tesseract")):
            if ocr_info.get("engine") == engine and ocr_info.get("status") == "accepted":
                counts[key] = counts.get(key, 0) + 1
        counts["failed"] += bool(d.get("ocr_required") and
                                 (d.get("error") or ocr_info.get("status") == "review_required"))
        counts["review"] += bool(ocr_info.get("requires_review") or d.get("error"))
        unread_scan = (d["decision"] == "ocr" and not rec["lines"] and d.get("image_coverage", 0) > 0.5
                       and (ocr_info.get("status") != "accepted" or "error" in d))
        res["page_log"].append({"page": i + 1, "source": rec["source"], "health": d["health"],
                                "native_chars": d["native_chars"], "ocr_required": d.get("ocr_required", False),
                                "ocr": ocr_info, "seconds": round(time.time() - tp, 2), "unread_scan": unread_scan})
        if progress:
            progress(i + 1, n)
        stage("extracted", page=i + 1, elapsed_seconds=round(time.time() - tp, 3),
              ocr_required=bool(d.get("ocr_required")), preview_text=_text_of(rec["lines"])[:1200],
              preview_source=rec["source"])
    metadata = {key: value for key, value in (doc.metadata or {}).items() if value}
    if router:
        router.close()
    stage("ocr", state="failed" if counts["failed"] else "completed")
    stage("association", state="running")
    for record, detection in zip(raw, layout_pages):
        if record.get("cached"):
            continue
        info = record["diag"].get("ocr", {})
        if not record["diag"].get("rotation") and not any(info.get(k) for k in ("rotate", "skew")):
            region_association.prepare(record, detection["detections"])
    stage("association", state="completed" if settings.doclayout_enabled else "skipped")
    # ---- Layout Reconstruction agent ------------------------------------------------------------------
    stage("layout", state="running")
    ctx = reconstruct.compute_context(raw, settings)
    ctx.lang = lang
    pages: list[PageIR] = []
    running_lines = []
    geometry_packs = ocr.available_langs(settings) if settings.ocr_enabled and (
        any(item["blocks"] for item in raw) or any(
            region["class_name"] in {"image_caption", "table_caption"}
            for evidence in layout_pages for region in evidence["detections"])) else set()
    try:
        for rp in raw:
            if checkpoint_hook:
                checkpoint_hook(rp["n"], "layout_start")
            stage("layout", page=rp["n"])
            if rp.get("cached"):
                pg = previous_ir.pages[rp["n"] - 1]
                pages.append(pg)
                running_lines.append(rp["lines"])
                stage("layout", page=rp["n"], reused_cached=True)
                checkpoint_pages[pg.n] = pg
                save_page_checkpoint(checkpoint_path, fkey, extraction_fingerprint, n, checkpoint_pages)
                if checkpoint_hook:
                    checkpoint_hook(pg.n, "page_complete")
                continue
            source_page = doc[rp["n"] - 1]
            source_width, source_height = source_page.cropbox.width, source_page.cropbox.height
            rtl = False
            try:
                ls = rp["lines"]
                flow = language_profile(_text_of(ls) + " " + " ".join(block.text for block in rp["blocks"] or []))
                rtl = (flow["script"] in {"arab", "hebrew"} or flow["base_direction"] == "rtl"
                       or (rp["diag"].get("ocr_language_hint") == "ar" and flow["script"] == "und"
                           and rp["source"] == "ocr"))
                display_coordinates = rp["diag"].get("ocr", {}).get("display_coordinates")
                width, height = (rp["w"], rp["h"]) if display_coordinates else (source_width, source_height)
                pg = reconstruct.build_page(rp["n"], width, height, ls, rp["tables"],
                                            [] if display_coordinates else rp["figs"],
                                            ctx, settings, rp["source"], doc_rtl=rtl)
                if display_coordinates:
                    def to_source(box):
                        return tuple(pymupdf.Rect(box) * source_page.derotation_matrix)

                    for block in execution_reports.blocks(pg.blocks):
                        if block.bbox:
                            block.bbox = to_source(block.bbox)
                        block.line_boxes = [to_source(box) for box in block.line_boxes]
                    pg.blocks.extend(rp["figs"])
                if rp["blocks"] is not None:
                    pg.blocks = rp["blocks"] + pg.blocks
                for b in pg.blocks:
                    if b.tag == "figure" and not b.alt:
                        b.alt = figures.describe(b, rp["w"], rp["h"], rp["n"])
            except Exception as e:
                audit.event("layout", "page_error", doc=doc_id, page=rp["n"], error=str(e), trace=traceback.format_exc()[-600:])
                pg = PageIR(n=rp["n"], width=rp["w"], height=rp["h"], source=rp["source"])
                pg.blocks = rp["blocks"] or ([Block(tag="p", text=" ".join(l.text for l in rp["lines"]),
                                                    kind="body", source=rp["source"])] if rp["lines"] else [])
                rp["diag"].setdefault("review_reasons", []).append("Layout reconstruction failed.")
            pg.width, pg.height = rp["w"], rp["h"]
            pg.diag = {**rp["diag"], **pg.diag, "source_width": source_width, "source_height": source_height}
            pg.diag["reading_direction"] = "rtl" if rtl else "ltr"
            if pg.source == "native" and pg.diag.get("health") == "healthy":
                pg.diag["native_numeric_inventory"] = dict(numeric_values(doc[pg.n - 1].get_text()))
            ocr_info = pg.diag.get("ocr", {})
            pg.ocr_engine = (ocr_info.get("engine") or "") if pg.source in {"ocr", "native+ocr"} else ""
            pg.requires_review = bool(ocr_info.get("requires_review") or pg.diag.get("error")
                                      or pg.diag.get("review_reasons"))
            if ocr_info.get("requires_review"):
                reason = ocr_info.get("review_reason") or "OCR needs a visual check against the PDF."
                if ocr_info.get("status") == "review_required":
                    reason = "OCR could not recover reliable text. Reprocess using Automatic OCR."
                pg.diag.setdefault("review_reasons", []).append(reason)
            detection = layout_pages[pg.n - 1]
            if detection["status"] == "completed" and detection["detections"]:
                layout_status, regions = "skipped (DocLayout regions available)", []
            else:
                layout_status, regions = layout.enrich(pdf, pg)
            pg.diag["layout"] = {
                **doclayout.layout_provenance(detection, layout_status, len(regions)),
                **detection,
            }
            positioned = []
            if geometry := ocr_geometry.position_page(source_page, pg, settings, geometry_packs, positioned_lines=positioned):
                pg.diag["layout"]["coordinate_alignment"] = geometry
                audit.event("layout", "ocr_coordinate_alignment", page=pg.n, **geometry)
            detections = detection["detections"]
            can_associate = pg.source == "native" or (
                not source_page.rotation and not (ocr_info.get("rotate") or ocr_info.get("skew")))
            try:
                native_lines = ls if rp["source"] == "native" else native.extract_lines(source_page)
                margin_lines = running.native_candidates(source_page, native_lines)
            except (RuntimeError, ValueError):
                margin_lines = []
            ocr_lines = [line for line in ls if line.source == "ocr"] + positioned if can_associate else []
            running_lines.append(margin_lines + ocr_lines)
            if can_associate and detections:
                region_association.add_visuals(pg, detections)
                region_association.merge_figure_panels(pg, detections)
                region_association.associate(pg, detections, classify=True)
            if detection["status"] == "failed":
                pg.requires_review = True
                pg.diag.setdefault("review_reasons", []).append(detection["error"])
            reconstruct.place_visuals(pg)
            if can_associate and detections:
                ocr_geometry.recover_captions(source_page, pg, margin_lines or ocr_lines, settings, geometry_packs)
                region_association.retain_figure_text(pg, detections)
                if rp["blocks"] is not None:
                    reconstruct.order_positioned_blocks(pg, rtl)
            pseudocode.preserve_pseudocode(pg)
            equations.recognise_formulas(doc[pg.n - 1], pg, settings)
            equations.reconcile_displays(pg)
            if can_associate and detections:
                matched = region_association.associate(pg, detections)
                if execution_ids := detection.get("execution_ids"):
                    model_audit.mark(execution_ids, validation="passed", downstream=[
                        {"consumer": "layout_regions", "reference": f"pdf/page/{pg.n}", "matched_regions": matched}
                    ])
            pg.layout_engine = pg.diag["layout"]["engine"]
            if regions and settings.audit_private_responses:
                report = work_dir / "recognition" / doc_id / f"page-{pg.n:04d}-docling.json"
                report.parent.mkdir(parents=True, exist_ok=True)
                report.write_text(json.dumps(regions, ensure_ascii=False), encoding="utf-8")
            for block in pg.blocks:
                if block.source == "ocr" and not block.ocr_engine:
                    block.ocr_engine = pg.ocr_engine
                    block.recognition_confidence = block.conf
                if block.source == "ocr" and block.ocr_engine == pg.ocr_engine and ocr_info.get("selected_execution_ids"):
                    for item in execution_reports.blocks([block]):
                        item.source_reference.setdefault("execution_ids", ocr_info["selected_execution_ids"])
            pg.diag["confidence"] = page_confidence(pg)
            page_result = res["page_log"][pg.n - 1]
            page_result.update(layout={key: value for key, value in pg.diag["layout"].items() if key != "detections"},
                               review_required=pg.requires_review,
                               confidence=pg.diag["confidence"])
            pages.append(pg)
            checkpoint_pages[pg.n] = pg
            save_page_checkpoint(checkpoint_path, fkey, extraction_fingerprint, n, checkpoint_pages)
            if checkpoint_hook:
                checkpoint_hook(pg.n, "page_complete")
        running.apply(pages, running_lines, settings.header_band)
        counts["review"] = sum(page.requires_review for page in pages)
    finally:
        layout.close()
    layout_failed = any(page.diag["layout"]["status"] == "failed"
                        or "Layout reconstruction failed." in page.diag.get("review_reasons", [])
                        or page.diag["layout"]["docling_status"] not in {
                            "applied", "no safe matches", "disabled", "skipped (DocLayout regions available)"
                        }
                        for page in pages)
    stage("layout", state="failed" if layout_failed else "completed")
    dir_ = DocIR(doc_id=doc_id, path=str(pdf), lang=lang, pages=pages,
                 meta={"settings": settings.schema_profile, "pdf_metadata": metadata, "source_sha256": fkey,
                       "extraction_settings_sha256": extraction_settings_fingerprint(settings),
                       "ocr_settings_sha256": ocr_settings_fingerprint(settings),
                       "selected_ocr_engine": settings.ocr_backend,
                       "ocr_metadata_version": 2})
    stage("validation", state="running")
    result = finish_extraction(pdf, dir_, settings, out_dir, work_dir, audit, res, t0)
    stage("validation", state="completed" if result["ok"] else "failed")
    return result


def detect_layout(doc, settings, work_dir, stage, audit, *, bulk_layout_runtime=None, include_pages=None):
    selected = set(range(1, len(doc) + 1)) if include_pages is None else {
        int(number) for number in include_pages if str(number).isdigit() and 1 <= int(number) <= len(doc)}
    pages = [{"status": "skipped" if page not in selected else "disabled", "detections": []}
             for page in range(1, len(doc) + 1)]
    if not settings.doclayout_enabled:
        stage("rendering", state="skipped")
        stage("detection", state="skipped")
        return pages
    if not selected:
        stage("rendering", state="skipped")
        stage("detection", state="skipped")
        return pages
    stage("rendering", state="running")
    work_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="doclayout-", dir=work_dir) as scratch:
        folder = Path(scratch)
        rendered = []
        for i in sorted(selected):
            i -= 1
            try:
                rendered.append(doclayout.render(doc[i], folder, settings.doclayout_image_size))
            except (OSError, RuntimeError, ValueError) as error:
                pages[i].update(status="failed", error=f"Page {i + 1} could not be rendered for layout detection: {error}")
        stage("rendering", state="completed" if len(rendered) == len(selected) else "failed")
        stage("detection", state="running", runtime_status="loading")
        context = (doclayout.bulk_detector.use(settings, bulk_layout_runtime) if bulk_layout_runtime
                   else doclayout.Detector(settings, folder))
        with context as detector:
            initialization_error = None
            for rendered_page in rendered:
                number = rendered_page["page"]
                result = pages[number - 1]
                if not initialization_error and detector.process is None:
                    try:
                        detector.start()
                    except doclayout.LayoutError as error:
                        initialization_error = str(error)
                stage("detection", page=number, runtime_status="error" if initialization_error else "processing")
                try:
                    if initialization_error:
                        raise doclayout.LayoutError(initialization_error)
                    start = model_audit.cursor()
                    regions = detector.detect(rendered_page)
                    result.update(status="completed", detections=regions, inference=detector.last_inference,
                                  execution_ids=model_audit.ids_since(start))
                except doclayout.LayoutError as error:
                    result.update(status="failed", error=str(error))
                    audit.event("layout", "doclayout_error", page=number, error=str(error))
                rendered_page["path"].unlink(missing_ok=True)
    stage("detection", state="failed" if any(p["status"] == "failed" for i, p in enumerate(pages, 1)
                                                if i in selected) else "completed")
    return pages


def refresh_layout(pdf, saved_ir, settings, out_dir, work_dir, audit, result, progress, processing, *,
                   force_detection=False):
    previous = result.get("execution_evidence", {})
    private = work_dir / "private-model-responses" if settings.audit_private_responses else None
    with model_audit.scope(previous.get("document_id", saved_ir.doc_id),
                           saved_ir.meta.get("source_sha256"), private) as trace:
        trace["executions"].extend({**row, "historical": True} for row in previous.get("executions", []))
        return _refresh_layout(pdf, saved_ir, settings, out_dir, work_dir, audit, result, progress, processing,
                               force_detection)


def _refresh_layout(pdf, saved_ir, settings, out_dir, work_dir, audit, result, progress, processing, force_detection):
    """Reconcile only the saved OCR attempt for the same source file."""
    import pymupdf

    start = time.time()
    if saved_ir.meta.get("source_sha256") != file_key(pdf):
        raise ValueError("The source PDF changed. Run a new extraction.")
    packs = ocr.available_langs(settings)
    if not packs and not settings.doclayout_enabled:
        raise RuntimeError("Tesseract is unavailable for layout refresh.")
    result["layout_refresh"] = True
    with pymupdf.open(pdf) as source:
        if len(source) != len(saved_ir.pages):
            raise ValueError("The PDF and the saved extraction have different page counts.")
        refresh = settings.doclayout_enabled and (force_detection or any(
            page.diag.get("layout", {}).get("status") != "completed" for page in saved_ir.pages))
        detections = detect_layout(source, settings, work_dir, lambda name, **detail: processing(
            {"stage": name, **detail}), audit) if refresh else None
        processing({"stage": "layout", "state": "running"})
        running_lines = []
        for page in saved_ir.pages:
            processing({"stage": "layout", "page": page.n})
            original = source[page.n - 1]
            page.diag.update(source_width=original.cropbox.width, source_height=original.cropbox.height)
            current = page.diag.setdefault("layout", {})
            if detections:
                evidence = detections[page.n - 1]
                current = doclayout.reconcile_layout_provenance(current, evidence)
                current["inference_regions"] = len(evidence["detections"])
                current["regions"] = len(evidence["detections"])
                page.diag["layout"] = current
                if evidence.get("error"):
                    page.requires_review = True
                    page.diag.setdefault("review_reasons", []).append(evidence["error"])
            else:
                current = doclayout.reconcile_layout_provenance(current)
                page.diag["layout"] = current
            page.layout_engine = current["engine"]
            positioned = []
            if geometry := ocr_geometry.position_page(original, page, settings, packs, positioned_lines=positioned):
                current["coordinate_alignment"] = geometry
                audit.event("layout", "ocr_coordinate_alignment", page=page.n, **geometry)
            reconstruct.place_visuals(page)
            pseudocode.preserve_pseudocode(page)
            ocr_info = page.diag.get("ocr", {})
            aligned = page.source == "native" or (
                not original.rotation and not (ocr_info.get("rotate") or ocr_info.get("skew")))
            try:
                native_lines = running.native_candidates(original, native.extract_lines(original))
            except (RuntimeError, ValueError):
                native_lines = []
            lines = native_lines + (positioned if aligned else [])
            running_lines.append(lines)
            if current.get("detections") and aligned:
                region_association.merge_figure_panels(page, current["detections"])
                region_association.associate(page, current["detections"], classify=True)
                ocr_geometry.recover_captions(original, page, native_lines or positioned, settings, packs)
                region_association.retain_figure_text(page, current["detections"])
                flow = language_profile(" ".join(block.text for block in page.blocks))
                rtl = flow["script"] in {"arab", "hebrew"} or flow["base_direction"] == "rtl"
                page.diag["reading_direction"] = "rtl" if rtl else "ltr"
                reconstruct.order_positioned_blocks(page, rtl)
            equations.recognise_formulas(original, page, settings)
            equations.reconcile_displays(page)
            if current.get("detections") and aligned:
                region_association.associate(page, current["detections"])
            result["page_log"][page.n - 1]["layout"] = {key: value for key, value in current.items()
                                                         if key != "detections"}
            progress(page.n, len(saved_ir.pages))
        running.apply(saved_ir.pages, running_lines, settings.header_band)
    layout_failed = any(page.diag.get("layout", {}).get("status") == "failed" for page in saved_ir.pages)
    processing({"stage": "layout", "state": "failed" if layout_failed else "completed"})
    processing({"stage": "validation", "state": "running"})
    result = finish_extraction(pdf, saved_ir, settings, out_dir, work_dir, audit, result, start)
    processing({"stage": "validation", "state": "completed" if result["ok"] else "failed"})
    return result


def finish_extraction(pdf, dir_, settings, out_dir, work_dir, audit, res, t0):
    import pymupdf

    doc_id, pages = dir_.doc_id, dir_.pages
    source_text_check = reconcile_native_reading_order(dir_)
    source_page_checks = {row["page"]: row for row in source_text_check.get("pages", []) if row.get("page")}
    unresolved_source_pages = set(source_text_check.get("unresolved_pages", []))
    for page in pages:
        check = source_page_checks.get(page.n)
        if check is None:
            continue
        page.diag["source_text_validation"] = check
        if page.n not in unresolved_source_pages:
            continue
        missing_count = len(check.get("missing_source_tokens", []))
        reason = check.get("reason")
        if missing_count:
            reason = (f"PDF text coverage found {missing_count} source tokens missing from the extracted page; "
                      "verify the page against the original before publishing.")
        reason = reason or "PDF text coverage could not be verified; review the original page before publishing."
        page.requires_review = True
        reasons = page.diag.setdefault("review_reasons", [])
        if reason not in reasons:
            reasons.append(reason)
    list_geometry_recovery = reconstruct.restore_list_item_geometry(dir_)
    if list_geometry_recovery:
        res["list_geometry_recovery"] = list_geometry_recovery
    kinds.assign_kinds(dir_)
    # Running headers and final block classification can change the geometric anchors.
    for page in pages:
        equations.reconcile_displays(page)
    profile = decorate_document(dir_)
    dir_.meta["execution_trace_id"] = model_audit.current()["trace_id"]
    execution_reports.anchor_ir(dir_, model_audit.current()["trace_id"])
    gate = quality_gate(dir_)
    res["processing_counts"]["review"] = len(gate["review_pages"])
    for page in pages:
        res["page_log"][page.n - 1].update(review_required=page.n in gate["review_pages"],
                                           language=page.language,
                                           source_text_validation=page.diag.get("source_text_validation"),
                                           review_reasons=page.diag.get("review_reasons", []),
                                           figure_extraction=page.diag.get("figure_extraction"))
    res.update(document_profile=profile, multilingual_validation=gate)
    profile_dir = work_dir / "profiles" / doc_id
    profile_dir.mkdir(parents=True, exist_ok=True)
    write_report(profile_dir / "document_profile.json", profile)
    write_report(profile_dir / "layout_fidelity_report.json", layout_fidelity(dir_))
    dir_ = ir_from_dict(dir_.to_dict())
    # ---- XML Generation + QA agents -----------------------------------------------------------------------
    assets = {}
    locations = {}
    data = to_xml(dir_, settings, locations=locations, assets=assets)
    val = validate_xml(data, len(pages), settings)
    if not val["well_formed"] or val["issues"]:
        audit.event("xml", "invalid", doc=doc_id, issues=val["issues"])
        res.update(ok=False, validation=val, error="Generated XML failed validation.")
        gate.update(status="processing_failed", xml={"status": "invalid", "issues": val["issues"]})
        write_report(profile_dir / "multilingual_validation_report.json", gate)
        write_report(profile_dir / "xml_validation_report.json", val)
        save_execution_reports(work_dir, doc_id, res, dir_)
        return res
    gate["xml"] = verify_unicode(data, dir_, locations)
    if gate["xml"]["unconfirmed_nodes"] and gate["status"] == "structural_validation_passed":
        gate["status"] = "validation_partial"
    write_report(profile_dir / "multilingual_validation_report.json", gate)
    if assets:
        with pymupdf.open(pdf) as source_pdf:
            for name, (page, box) in assets.items():
                asset_path = out_dir / name
                asset_path.parent.mkdir(parents=True, exist_ok=True)
                original = source_pdf[page - 1]
                clip = pymupdf.Rect(box) * original.rotation_matrix
                original.get_pixmap(dpi=180, clip=clip, alpha=False).save(asset_path)
    _write_xml(out_dir, pdf, data)
    complete = compare_content(data, dir_, locations, sample=settings.schema_profile == "sample")
    write_report(profile_dir / "xml_validation_report.json", {**val, "unicode": gate["xml"]})
    write_report(profile_dir / "content_completeness_report.json",
                 {key: value for key, value in complete.items() if key != "formatting"})
    write_report(profile_dir / "formatting_report.json", complete["formatting"])
    write_report(profile_dir / "image_asset_report.json", inspect_assets(data, out_dir))
    save_execution_reports(work_dir, doc_id, res, dir_, data, locations)
    ir_dir = work_dir / "ir"; ir_dir.mkdir(parents=True, exist_ok=True)
    (ir_dir / f"{doc_id}.json").write_text(json.dumps(dir_.to_dict(), ensure_ascii=False), encoding="utf-8")
    q = doc_quality(dir_, val)
    res.update(ok=val["well_formed"] and not val["issues"], validation=val, quality=q, lang=dir_.lang,
               source_text_validation=source_text_check, seconds=round(time.time() - t0, 2),
               ocr_pages=sum(1 for p in pages if p.source == "ocr"), source_counts={s: sum(1 for p in pages if p.source == s) for s in ("native", "ocr")})
    audit.event("xml", "written", doc=doc_id, seconds=res["seconds"], issues=val["issues"], ocr_pages=res["ocr_pages"])
    return res


def save_execution_reports(work_dir, doc_id, result, ir=None, data=None, locations=None):
    state = model_audit.current()
    result["execution_evidence"] = {key: value for key, value in state.items() if key != "private"}
    folder = work_dir / "execution-audit" / doc_id
    folder.mkdir(parents=True, exist_ok=True)
    for name, report in execution_reports.reports(ir, result["execution_evidence"], data, locations).items():
        write_report(folder / name, report)


def _write_xml(out_dir: Path, pdf: Path, data: bytes):
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = out_dir / (xml_name(pdf) + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, out_dir / xml_name(pdf))


def _job(args):
    pdf, settings_d, out_dir, work_dir, audit_path, deadline = args
    s = Settings(**settings_d)
    audit = AuditLog(audit_path)
    try:
        return process_pdf(Path(pdf), s, Path(out_dir), Path(work_dir), audit, deadline)
    except Exception as e:
        audit.event("orchestrator", "document_failed", doc=Path(pdf).stem, error=str(e), trace=traceback.format_exc()[-800:])
        try:
            _write_xml(Path(out_dir), Path(pdf), b'<?xml version="1.0" encoding="UTF-8"?>\n<document lang="und"/>\n')
        except Exception:
            pass
        return {"doc_id": Path(pdf).stem, "file": Path(pdf).name, "ok": False, "error": str(e), "pages": 0}


def run_pdfs(pdfs: list[Path], settings: Settings, out_dir: Path, work_dir: Path, audit: AuditLog, t_start: float) -> list[dict]:
    workers = settings.workers or (1 if settings.ocr_backend != "tesseract" or settings.docling_enabled or settings.doclayout_enabled
                                   else max(1, min((os.cpu_count() or 2) - 1, 6, len(pdfs) or 1)))
    deadline = t_start + 0.75 * settings.time_budget_s            # after this point OCR drops to fast mode
    audit.event("orchestrator", "batch_start", documents=len(pdfs), workers=workers, soft_deadline_s=round(0.75 * settings.time_budget_s))
    jobs = [(str(p), settings.to_dict(), str(out_dir), str(work_dir), str(audit.path) if audit.path else None, deadline) for p in pdfs]
    results = []
    if workers <= 1 or len(pdfs) <= 1:
        for j in jobs:
            results.append(_job(j))
    else:
        with ProcessPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(_job, j): j for j in jobs}
            for f in as_completed(futs):
                try:
                    results.append(f.result())
                except Exception as e:
                    results.append({"doc_id": Path(futs[f][0]).stem, "ok": False, "error": str(e)})
    results.sort(key=lambda r: r["doc_id"])
    return results
