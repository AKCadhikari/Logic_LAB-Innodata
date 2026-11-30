"""Route a page through its job's selected OCR engines."""
from __future__ import annotations

import json
import inspect
import re
import time
from pathlib import Path
from subprocess import TimeoutExpired
from typing import Callable

from config.settings import Settings
from ocr import engine as tesseract
from ocr import glm, paddle, paddle_vl
from ocr.quality import validate_recognition
from ocr.recognition import ENGINE_MODES, OCR_ENGINES, Recognition, RecognitionError
from utils.textutil import ISO_TO_TESS, LANGUAGE_SCRIPTS, language_profile, norm_cmp, xml_script_digits
from utils import execution_audit as audit


ARABIC_LOCAL_CONFLICT = "Local recognizers disagree on text, order, or numerical values."


def skip_unreliable_arabic_fallback(engine, language, attempts, provisional) -> bool:
    """Avoid a slow GLM retry when two accepted local Arabic readings already conflict."""
    if (engine != "glm-ocr" or language != "ar" or not provisional
            or provisional[1].get("review_reason") != ARABIC_LOCAL_CONFLICT):
        return False
    accepted_local = {attempt.get("engine") for attempt in attempts
                      if attempt.get("status") == "accepted"}
    return {"tesseract", "paddleocr"}.issubset(accepted_local)


def should_open_glm_circuit(engine, attempt, timeout_s) -> bool:
    """Open the document-local circuit after a slow, unsuccessful GLM inference."""
    return (engine == "glm-ocr" and attempt.get("document_inference_attempted")
            and attempt.get("status") in {"timeout", "rejected"}
            and attempt.get("seconds", 0) >= max(60, timeout_s * 0.5))


class OCRRouter:
    def __init__(self, settings: Settings, evidence: Path):
        self.settings = settings
        self.evidence = evidence
        self.paddle = paddle.PaddleOCR(settings)
        self.model_status = {}
        self.glm_circuit_open = False
        self.glm_circuit_reason = ""
        self.arabic_packs = None
        mode = settings.ocr_backend
        order = (settings.ocr_automatic_primary, settings.ocr_automatic_secondary, settings.ocr_automatic_tertiary)
        if mode not in ENGINE_MODES or (mode == "automatic" and (
                any(engine not in OCR_ENGINES for engine in order[:2]) or (order[2] and order[2] not in OCR_ENGINES))):
            raise ValueError("Invalid OCR engine selection or Automatic fallback configuration.")
        self.engines = tuple(dict.fromkeys(filter(None, order))) if mode == "automatic" else (mode,)
        self.vision_engines = {"glm-ocr": glm, paddle_vl.ENGINE: paddle_vl}
        self.models = {"glm-ocr": settings.glm_ocr_model, paddle_vl.ENGINE: settings.paddle_vl_model}

    def recognise_arabic_tesseract(self, page, dpi, diagnostics):
        if self.arabic_packs is None:
            self.arabic_packs = tesseract.available_langs(self.settings)
        if "ara" not in self.arabic_packs:
            raise RecognitionError("Tesseract's Arabic language pack is unavailable.", unavailable=True)
        packs = {"ara"} if self.settings.ocr_language == "ar" else {"ara", "eng"} & self.arabic_packs
        scan = bool(diagnostics.get("appears_scanned"))
        try:
            lines, evidence = tesseract.ocr_page(page, "ar", dpi, self.settings, packs, orient=scan, deskew=scan)
        except TimeoutExpired as error:
            raise RecognitionError("Tesseract Arabic OCR timed out.", status="timeout") from error
        confidence = sum(line.conf for line in lines) / len(lines) if lines else None
        raw = {**evidence, "model": evidence.get("langs", "ara"),
               "regions": [{"text": line.text, "bbox": line.bbox, "confidence": line.conf} for line in lines]}
        return Recognition(page.number + 1, "tesseract", lines=lines, confidence=confidence, raw=raw,
                           issues=["OCR may have missed visible Arabic lines."] if evidence.get("possible_text_omission") else [],
                           execution_ids=evidence.get("selected_execution_ids", []))

    def recover_unmapped_text(self, page, dpi: int, diagnostics: dict, status: Callable[[str], None]):
        """Read damaged PDF text from pixels using the installed pack for the detected language."""
        if self.settings.ocr_backend != "automatic" or not diagnostics.get("native_unmapped_characters"):
            return None
        language = diagnostics.get("lang_hint", "und")
        pack = ISO_TO_TESS.get(language)
        if pack is None:
            return None
        packs = tesseract.available_langs(self.settings)
        if pack not in packs:
            return None
        native_language = diagnostics["native_language"]
        script = native_language["script"]
        scripts = native_language["scripts"]
        if script != "latin" and scripts.get("latin", 0) < scripts.get(script, 0) * .02:
            packs = {pack}
        status("tesseract")
        try:
            lines, evidence = tesseract.ocr_page(page, language, max(260, dpi), self.settings, packs,
                                              orient=False, deskew=False)
        except (OSError, RuntimeError, ValueError, TimeoutExpired):
            return None
        candidate = Recognition(page.number + 1, "tesseract", lines=lines,
                                execution_ids=evidence.get("selected_execution_ids", []))
        profile = language_profile(candidate.text(), language)
        confidence = sum(line.conf for line in lines) / max(1, len(lines))
        issues = validate_recognition(candidate, page.number + 1, diagnostics, self.settings)
        if evidence.get("possible_text_omission"):
            issues.append("OCR may have missed visible Arabic lines.")
        accepted = profile["script"] in {script, LANGUAGE_SCRIPTS.get(language)} and confidence >= 75 and not issues
        audit.mark(candidate.execution_ids, validation="passed" if accepted else "rejected",
                   detected_language=profile["language"])
        if not accepted:
            return None
        if language == "ar":
            candidate.raw = {"model": evidence.get("langs", pack),
                             "regions": [{"text": line.text, "bbox": line.bbox, "confidence": line.conf}
                                         for line in lines]}
            try:
                self._save(candidate, 1)
            except OSError:
                evidence["evidence_error"] = "Could not write the raw OCR response to the run folder."
        return lines, {**evidence, "engine": "tesseract", "status": "accepted",
                       "confidence": round(confidence, 1), "requires_review": False,
                       "language": profile, "selected_engine": "automatic",
                       "recovery_reason": "Visual OCR recovered text from a PDF page with missing Unicode mappings."}

    def recognise(self, page, language: str, dpi: int, diag: dict,
                  status: Callable[[str], None], *, event: Callable[[dict], None] | None = None,
                  probe: bool = False) -> tuple[Recognition | None, dict]:
        page_number = page.number + 1
        attempts = []
        observed = ""
        provisional = None
        engines = self.engines
        probe_arabic = False
        unmapped = int(diag.get("native_unmapped_characters") or 0)
        native_chars = max(1, int(diag.get("native_chars") or 0))
        suspect_mapping = unmapped >= 80 and unmapped / native_chars >= .1
        if self.settings.ocr_backend == "automatic" or suspect_mapping:
            if suspect_mapping or language == "und" and diag.get("appears_scanned"):
                if self.arabic_packs is None:
                    self.arabic_packs = tesseract.available_langs(self.settings)
                if "ara" in self.arabic_packs:
                    try:
                        detected = tesseract.pick_language(page, self.settings, self.arabic_packs)
                    except (OSError, RuntimeError, ValueError, TimeoutExpired):
                        detected = "und"
                    if detected == "ar":
                        language = "ar"
                    probe_arabic = detected == "und" or suspect_mapping and detected != "ar"
        if language == "ar":
            primary = (("paddleocr", "tesseract") if self.settings.ocr_language == "ar"
                       else ("tesseract", "paddleocr"))
            engines = tuple(dict.fromkeys((*primary, *engines)))
        elif probe_arabic:
            engines = tuple(dict.fromkeys(("tesseract", "arabic-paddle", *engines)))
        arabic_paddle_tried = False
        for engine_index, engine in enumerate(engines):
            if engine == "glm-ocr" and self.glm_circuit_open:
                fallback_reason = self.glm_circuit_reason
                attempt = {"engine": engine, "model": self.models.get(engine), "status": "skipped",
                           "issues": [fallback_reason], "fallback_reason": fallback_reason}
                attempts.append(attempt)
                if event:
                    event(attempt)
                break
            if skip_unreliable_arabic_fallback(engine, language, attempts, provisional):
                fallback_reason = provisional[1]["review_reason"]
                self.glm_circuit_open = True
                self.glm_circuit_reason = (
                    "GLM-OCR was skipped after a slow, rejected Arabic conflict fallback; "
                    "later pages in this document require manual review."
                )
                attempt = {
                    "engine": engine,
                    "model": self.models.get(engine),
                    "status": "skipped",
                    "issues": ["Accepted local Arabic recognizers disagree; manual review is required."],
                    "fallback_reason": fallback_reason,
                }
                attempts.append(attempt)
                if event:
                    event(attempt)
                break
            if engine == "arabic-paddle":
                if language_profile(observed)["scripts"].get("arab", 0) < 8:
                    continue
                engine, language = "paddleocr", "ar"
                arabic_paddle_tried = True
            elif engine == "paddleocr" and arabic_paddle_tried:
                continue
            fallback_reason = None
            if engine_index:
                previous = attempts[-1]
                fallback_reason = (provisional[1]["review_reason"] if provisional else
                                   f"{previous['engine']} {previous['status']}: " + " ".join(previous["issues"]))
            status(engine)
            model = self.models.get(engine)
            if event and fallback_reason:
                event({"engine": engine, "model": model, "status": "switching", "fallback_reason": fallback_reason})
            repeats = 1 + min(2, max(0, self.settings.glm_ocr_retries)) if engine == "glm-ocr" else 1
            for _ in range(repeats):
                started = time.monotonic()
                result = None
                failure_status = "rejected"
                input_language = language
                inference_attempted = False
                audit_start = audit.cursor()
                try:
                    with audit.details(selected_ocr_engine=self.settings.ocr_backend, ocr_engine=engine,
                                       fallback_reason=fallback_reason):
                        adapter = self.vision_engines.get(engine)
                        if adapter:
                            if engine not in self.model_status:
                                self.model_status[engine] = adapter.model_info(self.settings)
                            state = self.model_status[engine]
                            # The synthetic probe can confirm the server's explicit image rejection.
                            if not state["ready"]:
                                raise RecognitionError(state["reason"], unavailable=True)
                            inference_attempted = True
                            if event:
                                event({"engine": engine, "model": model, "status": "requesting",
                                       "fallback_reason": fallback_reason})
                            with audit.details(model_digest=state.get("digest")):
                                if engine == "glm-ocr":
                                    def on_progress(text):
                                        if event:
                                            event({"engine": engine, "model": model, "status": "streaming",
                                                   "preview_text": text, "preview_source": "ocr"})
                                    try:
                                        parameters = inspect.signature(adapter.recognise).parameters.values()
                                        supports_progress = any(
                                            parameter.name == "progress"
                                            or parameter.kind == inspect.Parameter.VAR_KEYWORD
                                            for parameter in parameters
                                        )
                                    except (TypeError, ValueError):
                                        supports_progress = True
                                    if event and supports_progress:
                                        result = adapter.recognise(page, dpi, self.settings, progress=on_progress)
                                    else:
                                        result = adapter.recognise(page, dpi, self.settings)
                                else:
                                    result = adapter.recognise(page, dpi, self.settings)
                        elif engine == "tesseract":
                            input_language = "ar"
                            result = self.recognise_arabic_tesseract(page, dpi, diag)
                        else:
                            input_language = self.paddle_language(language, observed, diag)
                            render_dpi = max(dpi, self.settings.ocr_arabic_dpi) if input_language == "ar" else dpi
                            if event:
                                model = paddle.models(self.settings, input_language)[1].name
                                result = self.paddle.recognise(page, input_language, render_dpi, lambda status: event(
                                    {"engine": engine, "model": model, "status": status,
                                     "fallback_reason": fallback_reason}))
                            else:
                                result = self.paddle.recognise(page, input_language, render_dpi)
                    issues = validate_recognition(result, page_number, diag, self.settings)
                    observed = result.text()
                    expected = diag.get("native_language", {})
                    detected = language_profile(result.text(), language)
                    if engine == "tesseract" and probe_arabic and (
                            detected["scripts"].get("arab", 0) < 8 or (result.confidence or 0) < 80):
                        issues.append("An Arabic scan could not be confirmed reliably.")
                        observed = ""
                    if ((diag.get("health") in {"healthy", "suspicious"} or diag.get("native_unmapped_characters"))
                            and expected.get("confidence", 0) >= .6
                            and expected.get("script") not in detected["scripts"]):
                        issues.append("OCR lost the script detected in the native PDF text.")
                    if (self.settings.ocr_language == "ar" and expected.get("script") in {None, "und", "arab"}
                            and detected["scripts"].get("latin", 0) >= 8 and "arab" not in detected["scripts"]):
                        issues.append("OCR returned Latin text for an Arabic page. Verify the page language.")
                except RecognitionError as error:
                    issues = [str(error)]
                    failure_status = error.status
                except (OSError, ValueError, RuntimeError, TypeError, KeyError, IndexError):
                    issues = [f"{engine} returned an invalid result or stopped."]
                if result is not None:
                    model = result.model or model
                attempt = {"engine": engine, "model": model, "status": "accepted" if not issues else failure_status,
                           "issues": issues, "seconds": round(time.monotonic() - started, 2),
                           "input_language": input_language}
                if result is not None and engine == "paddleocr":
                    attempt["dpi"] = result.raw.get("dpi")
                if engine == "glm-ocr":
                    attempt["language_configuration"] = "model-default"
                elif engine == paddle_vl.ENGINE:
                    attempt["pipeline_version"] = self.settings.paddle_vl_pipeline_version
                if fallback_reason:
                    attempt["fallback_reason"] = fallback_reason
                ids = audit.ids_since(audit_start)
                profile = language_profile(result.text(), input_language) if result is not None else {}
                audit.mark(ids, validation="rejected" if issues else "passed", validation_issue_count=len(issues),
                           detected_language=profile.get("language"))
                if ids:
                    attempt["execution_ids"] = ids
                    attempt["inference_ms"] = round(sum(item["duration_ms"] for item in audit.since(audit_start)), 2)
                if result is not None and not result.execution_ids:
                    result.execution_ids = ids
                if engine == "glm-ocr":
                    attempt["document_inference_attempted"] = inference_attempted
                attempts.append(attempt)
                if event:
                    event(attempt)
                if should_open_glm_circuit(engine, attempt, self.settings.glm_ocr_timeout_s):
                    self.glm_circuit_open = True
                    self.glm_circuit_reason = (
                        f"GLM-OCR took {attempt['seconds']:.0f}s and failed on an earlier page; "
                        "later pages in this document require manual review."
                    )
                if result is not None and (self.settings.audit_private_responses or input_language == "ar"):
                    try:
                        self._save(result, len(attempts))
                    except OSError:
                        attempt["evidence_error"] = "Could not write the raw OCR response to the run folder."
                if result is not None and not issues:
                    result.language, result.duration_ms = profile, round((time.monotonic() - started) * 1000, 2)
                    info = {"engine": engine, "status": "accepted", "attempts": attempts,
                            "confidence": result.confidence, "requires_review": False,
                            "model": model, "language": profile, "selected_execution_ids": result.execution_ids,
                            "selected_engine": self.settings.ocr_backend, "fallback_reason": fallback_reason}
                    if engine == "tesseract":
                        info.update({key: result.raw[key] for key in ("langs", "rotate", "skew", "osd_script")
                                     if key in result.raw})
                    moderate_language = profile["language"] != "und" and profile["confidence"] < .6
                    if engine in self.vision_engines and (profile["direction"] in {"mixed", "rtl"} or moderate_language):
                        info.update(requires_review=True, review_reason="OCR language or direction requires independent verification.")
                    if result.confidence is not None and result.confidence < 80:
                        info.update(requires_review=True, review_reason="OCR confidence requires corroboration.")
                    if info.get("review_reason"):
                        result.warnings.append(info["review_reason"])
                    if provisional:
                        from rapidfuzz import fuzz
                        a, b = provisional[0].text(), result.text()
                        similarity = fuzz.ratio(norm_cmp(a), norm_cmp(b))
                        info["fallback_similarity"] = round(similarity / 100, 3)
                        if (info["fallback_similarity"] < self.settings.ocr_min_fallback_similarity
                                or re.findall(r"\d+", xml_script_digits(a)) != re.findall(r"\d+", xml_script_digits(b))):
                            provisional[1].update(fallback_similarity=info["fallback_similarity"], fallback_reason=fallback_reason,
                                                  review_reason="Local recognizers disagree on text, order, or numerical values.")
                            if engine_index < len(engines) - 1:
                                break
                            return provisional
                    if info["requires_review"] and engine_index < len(engines) - 1:
                        provisional = provisional or (result, info)
                        break
                    return result, info
                if failure_status == "unavailable":
                    break
        if provisional:
            provisional[1]["fallback_reason"] = fallback_reason
            return provisional
        return None, {"engine": None, "status": "review_required", "attempts": attempts, "requires_review": True,
                      "selected_engine": self.settings.ocr_backend, "fallback_reason": fallback_reason}

    def paddle_language(self, language, observed, diagnostics):
        if self.settings.paddle_ocr_lang or language != "und":
            return self.settings.paddle_ocr_lang or language
        profile = language_profile(observed) if observed else diagnostics.get("native_language", {})
        if profile.get("language") not in {None, "und", "mul"}:
            return profile["language"]
        script = profile.get("script")
        if script == "arab":
            return "ar"
        if script not in {None, "und", "latin"}:
            return "und"
        return self.settings.paddle_ocr_unknown_lang or "und"

    def _save(self, result: Recognition, attempt: int) -> None:
        self.evidence.mkdir(parents=True, exist_ok=True)
        path = self.evidence / f"page-{result.page:04d}-{attempt}-{result.engine}.json"
        path.write_text(json.dumps({"page": result.page, "engine": result.engine, "raw": result.raw},
                                   ensure_ascii=False), encoding="utf-8")

    def close(self) -> None:
        self.paddle.close()
