"""Route a page through its job's selected OCR engines."""
from __future__ import annotations

import json
import inspect
import re
import time
from dataclasses import replace
from pathlib import Path
from subprocess import TimeoutExpired
from typing import Callable

from rapidfuzz import fuzz
from config.settings import Settings
from ocr import engine as tesseract
from ocr import glm, layout_recovery, paddle, paddle_vl, pp_structure_v3
from ocr.quality import layout_review_findings, validate_recognition
from ocr.resolution import plan_resolution
from quality.numeric_conflicts import numeric_conflicts
from ocr.recognition import ENGINE_MODES, OCR_ENGINES, Recognition, RecognitionError
from utils.textutil import ISO_TO_TESS, LANGUAGE_SCRIPTS, language_profile, match_normalize, norm_cmp, xml_script_digits
from utils import execution_audit as audit, ollama


ARABIC_LOCAL_CONFLICT = "Local recognizers disagree on text, order, or numerical values."


def skip_unreliable_arabic_fallback(engine, language, attempts, provisional) -> bool:
    """Avoid a slow GLM retry when two accepted local Arabic readings already conflict."""
    if (engine != "glm-ocr" or language != "ar" or not provisional
            or provisional[1].get("review_reason") != ARABIC_LOCAL_CONFLICT):
        return False
    accepted_local = {attempt.get("engine") for attempt in attempts
                      if attempt.get("status") == "accepted"}
    return {"tesseract", "paddleocr"}.issubset(accepted_local)


def skip_fullpage_vl_for_native_formula_page(engine, settings, diagnostics, provisional) -> bool:
    """Keep a GLM formula reading for source validation instead of starting a slow full-page VL pass.

    This is limited to digital, text-rich pages where the primary model already
    found several display equations. Scanned pages and ordinary prose pages keep
    the configured PaddleOCR-VL fallback.
    """
    if (engine != paddle_vl.ENGINE or settings.ocr_backend != "automatic" or not provisional
            or provisional[1].get("engine") != "glm-ocr"):
        return False
    candidate = provisional[0]
    equations = sum(block.kind == "equation" for block in candidate.blocks)
    return (equations >= 4 and int(diagnostics.get("native_chars") or 0) >= 200
            and not diagnostics.get("appears_scanned")
            and not diagnostics.get("native_decoding_risk")
            and float(diagnostics.get("image_coverage") or 0) < .20)


def should_open_glm_circuit(engine, attempt, timeout_s) -> bool:
    """Open the document-local circuit after a slow, unsuccessful GLM inference."""
    return (engine == "glm-ocr" and attempt.get("document_inference_attempted")
            and attempt.get("status") in {"timeout", "rejected"}
            and attempt.get("seconds", 0) >= max(60, timeout_s * 0.5))


def _result_issues(result, page_number, diagnostics, settings, language, engine, probe_arabic,
                   native_text=""):
    issues = validate_recognition(result, page_number, diagnostics, settings)
    detected = language_profile(result.text(), language)
    if engine == "tesseract" and probe_arabic and (
            detected["scripts"].get("arab", 0) < 8 or (result.confidence or 0) < 80):
        issues.append("An Arabic scan could not be confirmed reliably.")
    expected = diagnostics.get("native_language", {})
    if ((diagnostics.get("health") in {"healthy", "suspicious"} or diagnostics.get("native_unmapped_characters"))
            and expected.get("confidence", 0) >= .6
            and expected.get("script") not in detected["scripts"]):
        issues.append("OCR lost the script detected in the native PDF text.")
    if (settings.ocr_language == "ar" and expected.get("script") in {None, "und", "arab"}
            and detected["scripts"].get("latin", 0) >= 8 and "arab" not in detected["scripts"]):
        issues.append("OCR returned Latin text for an Arabic page. Verify the page language.")
    if (engine == "glm-ocr" and native_text and diagnostics.get("health") == "healthy"
            and not diagnostics.get("native_decoding_risk") and not diagnostics.get("native_unmapped_characters")
            and numeric_conflicts(native_text, result.text())):
        issues.append("OCR numeric values conflict with reliable embedded PDF text.")
    return issues, detected


def merge_native_ocr_regions(page, recognized, expected_script="arab"):
    """Keep clean native regions; use OCR only for damaged text in overlapping regions."""
    from layout import native
    from diagnostics.page_diagnostics import text_health

    native_lines = native.extract_lines(page)
    trusted = []
    for line in native_lines:
        health = text_health(line.text)
        if (health["chars"] and health["ctrl"] <= .002 and health["pua"] <= .001
                and not health["moji"] and (sum(char.isalpha() for char in line.text) >= 2
                                             or sum(char.isdigit() for char in line.text) >= 2)):
            trusted.append(line)
    trusted_ids = {id(line) for line in trusted}
    corrupt = [line for line in native_lines if line.text.strip() and id(line) not in trusted_ids]

    def overlap(a, b):
        x0, y0, x1, y1 = a.bbox
        u0, v0, u1, v1 = b.bbox
        width = max(0.0, min(x1, u1) - max(x0, u0))
        height = max(0.0, min(y1, v1) - max(y0, v0))
        return width * height / max(1.0, min((x1 - x0) * (y1 - y0), (u1 - u0) * (v1 - v0)))

    merged, represented_native, covered_corrupt, latin_replaced = [], set(), set(), 0
    for line in recognized:
        covered_corrupt.update(id(original) for original in corrupt if overlap(line, original) >= .28)
        near = [(overlap(line, original), original) for original in trusted]
        near = [(score, original) for score, original in near if score >= .28]
        same_script = [(score, original) for score, original in near
                       if language_profile(original.text).get("script") == expected_script]
        if same_script:
            same_script.sort(key=lambda pair: pair[0], reverse=True)
            best_score, original = same_script[0]
            similarity = fuzz.token_set_ratio(match_normalize(original.text), match_normalize(line.text))
            if best_score >= .65 and similarity >= 82:
                merged.append(original)
                represented_native.add(id(original))
                continue
        latin_native = [(score, original) for score, original in near
                        if language_profile(original.text).get("script") == "latin"]
        if latin_native and language_profile(line.text).get("scripts", {}).get("latin", 0):
            # Arabic-only OCR can hallucinate Latin words in mixed-script lines.
            # Retain the source's intact Latin span and remove OCR Latin tokens
            # from that same visual region; leave all other OCR content reviewable.
            filtered = re.sub(r"(?<![A-Za-z])[A-Za-z]+(?:[-'’][A-Za-z]+)*(?![A-Za-z])", " ", line.text)
            filtered = re.sub(r"\s+", " ", filtered).strip()
            latin_replaced += 1
            if not filtered:
                continue
            line = replace(line, text=filtered, rtl=True)
        merged.append(line)

    for line in trusted:
        if id(line) in represented_native:
            continue
        if any(overlap(line, candidate) >= .65 and
               language_profile(candidate.text).get("script") == language_profile(line.text).get("script")
               and fuzz.token_set_ratio(match_normalize(line.text), match_normalize(candidate.text)) >= 82
               for candidate in merged):
            continue
        merged.append(line)

    unresolved = [line for line in corrupt if id(line) not in covered_corrupt]
    merged.extend(unresolved)

    direction = expected_script == "arab"
    merged.sort(key=lambda line: (round((line.bbox[1] + line.bbox[3]) / 2, 1),
                                  -line.bbox[0] if direction else line.bbox[0],
                                  line.source != "native"))
    return merged, {"native_lines_preserved": sum(line.source == "native" for line in merged),
                    "ocr_lines_used": sum(line.source == "ocr" for line in merged),
                    "latin_ocr_regions_replaced": latin_replaced,
                    "corrupt_native_regions": len(corrupt),
                    "unresolved_corrupt_regions": len(unresolved)}


class OCRRouter:
    def __init__(self, settings: Settings, evidence: Path):
        self.settings = settings
        self.evidence = evidence
        self.paddle = paddle.PaddleOCR(settings)
        self.model_status = {}
        self.glm_circuit_open = False
        self.glm_circuit_reason = ""
        self.pp_pages_attempted = 0
        self.pp_circuit_open = False
        self.pp_circuit_reason = ""
        self.ollama_models_touched = False
        self.arabic_packs = None
        mode = settings.ocr_backend
        order = (settings.ocr_automatic_primary, settings.ocr_automatic_secondary, settings.ocr_automatic_tertiary)
        if mode not in ENGINE_MODES or (mode == "automatic" and (
                any(engine not in OCR_ENGINES for engine in order[:2]) or (order[2] and order[2] not in OCR_ENGINES))):
            raise ValueError("Invalid OCR engine selection or Automatic fallback configuration.")
        self.engines = tuple(dict.fromkeys(filter(None, order))) if mode == "automatic" else (mode,)
        self.vision_engines = {"glm-ocr": glm, paddle_vl.ENGINE: paddle_vl}
        self.models = {"glm-ocr": settings.glm_ocr_model, paddle_vl.ENGINE: settings.paddle_vl_model}

    def _release_ollama_for_cpu_model(self):
        """Free Ollama model memory before starting an isolated Paddle inference."""
        self.ollama_models_touched = True
        errors = []
        for url in dict.fromkeys((self.settings.glm_ocr_url, self.settings.ollama_url)):
            if not url:
                continue
            try:
                ollama.release_models(url, timeout=10)
            except ollama.OllamaError as error:
                # No running local Ollama API means no resident model to release.
                if error.status != "unavailable" or "Could not verify loaded" not in str(error):
                    errors.append(str(error))
        if errors:
            raise RecognitionError("Inactive Ollama models could not be released before CPU OCR: "
                                   + "; ".join(errors), unavailable=True)

    def _targeted_pp_recovery(self, page, language, dpi, diagnostics, current, info, *, event=None, status=None):
        """Use PP-Structure only on damaged/uncertain pages and require cross-model agreement."""
        settings = self.settings
        risky = (diagnostics.get("health") in {"corrupt", "suspicious"}
                 or diagnostics.get("appears_scanned")
                 or int(diagnostics.get("native_unmapped_characters") or 0) > 0)
        if self.pp_circuit_open:
            attempt = {"engine": pp_structure_v3.ENGINE, "model": pp_structure_v3.MODEL_NAME,
                       "status": "skipped_document_circuit_open",
                       "issues": [self.pp_circuit_reason or
                                  "A previous PP-StructureV3 page timed out in this document."],
                       "trigger": "document-local timeout circuit breaker"}
            info = {**info, "attempts": [*info.get("attempts", []), attempt]}
            if event:
                event(attempt)
            return current, info
        if (settings.ocr_backend != "automatic" or not settings.pp_structure_v3_enabled or not risky
                or current.engine not in {"glm-ocr", paddle_vl.ENGINE}
                or (current.confidence is not None and current.confidence >= settings.pp_structure_min_confidence)
                or self.pp_pages_attempted >= max(0, int(settings.pp_structure_max_pages_per_document))):
            return current, info
        availability = pp_structure_v3.model_info(settings)
        if not availability["ready"]:
            return current, info

        self.pp_pages_attempted += 1
        self.paddle.close()
        self.ollama_models_touched = True
        if status:
            status(pp_structure_v3.ENGINE)
        attempt = {"engine": pp_structure_v3.ENGINE, "model": pp_structure_v3.MODEL_NAME,
                   "status": "requesting", "trigger": "corrupt or uncorroborated OCR page"}
        if event:
            event(attempt)
        started = time.monotonic()
        audit_start = audit.cursor()
        try:
            candidate = pp_structure_v3.recognise(page, settings.pp_structure_render_dpi, settings)
            candidate.language = language_profile(candidate.text(), language)
            issues, detected = _result_issues(candidate, page.number + 1, diagnostics, settings,
                                               language, pp_structure_v3.ENGINE, False, page.get_text("text"))
            current_text = pp_structure_v3.body_text(current) if current.blocks else current.text()
            candidate_text = pp_structure_v3.body_text(candidate)
            agreement = (fuzz.token_set_ratio(norm_cmp(current_text), norm_cmp(candidate_text)) / 100
                         if current_text.strip() and candidate_text.strip() else 0.0)
            current_numbers = re.findall(r"\d+", xml_script_digits(current_text))
            candidate_numbers = re.findall(r"\d+", xml_script_digits(candidate_text))
            numbers_agree = current_numbers == candidate_numbers
            threshold = float(settings.pp_structure_min_confidence)
            if candidate.confidence is None or candidate.confidence < threshold:
                issues.append("PP-StructureV3 recognition confidence is below the configured recovery threshold.")
            if agreement < float(settings.pp_structure_min_agreement):
                issues.append("Independent OCR readings disagree below the configured agreement threshold.")
            if not numbers_agree:
                issues.append("Independent OCR readings disagree on numeric tokens.")
            accepted = not issues
            ids = audit.ids_since(audit_start)
            attempt = {"engine": pp_structure_v3.ENGINE, "model": pp_structure_v3.MODEL_NAME,
                       "status": "accepted" if accepted else "rejected", "issues": issues,
                       "seconds": round(time.monotonic() - started, 2),
                       "inference_seconds": candidate.raw.get("inference_seconds"),
                       "confidence": round(candidate.confidence, 2) if candidate.confidence is not None else None,
                       "independent_token_agreement": round(agreement, 4),
                       "numeric_tokens_agree": numbers_agree, "execution_ids": ids}
            audit.mark(ids, validation="passed" if accepted else "rejected",
                       validation_issue_count=len(issues), detected_language=detected.get("language"))
            if event:
                event(attempt)
            attempts = [*info.get("attempts", []), attempt]
            if accepted:
                candidate.duration_ms = round((time.monotonic() - started) * 1000, 2)
                info = {**info, "attempts": attempts, "engine": pp_structure_v3.ENGINE,
                        "model": pp_structure_v3.MODEL_NAME, "confidence": candidate.confidence,
                        "language": candidate.language, "selected_engine": "automatic",
                        "selected_execution_ids": candidate.execution_ids,
                        "recovery_reason": ("PP-StructureV3 replaced the lower-confidence OCR using independent "
                                            "text and numeric agreement, with page geometry retained."),
                        "pp_structure_v3": {"selected": True, "candidate_confidence": candidate.confidence,
                                            "independent_token_agreement": round(agreement, 4),
                                            "numeric_tokens_agree": numbers_agree,
                                            "layout_block_count": len(candidate.blocks),
                                            "recognition_line_count": candidate.raw.get("recognition_line_count"),
                                            "model_artifacts": availability["artifacts"]}}
                return candidate, info
            info = {**info, "attempts": attempts,
                    "pp_structure_v3": {"selected": False, "candidate_confidence": candidate.confidence,
                                        "independent_token_agreement": round(agreement, 4),
                                        "numeric_tokens_agree": numbers_agree,
                                        "issues": issues,
                                        "model_artifacts": availability["artifacts"]}}
            if candidate.confidence is not None and candidate.confidence >= threshold and (
                    agreement < float(settings.pp_structure_min_agreement) or not numbers_agree):
                info.update(requires_review=True,
                            review_reason="PP-StructureV3 and the selected OCR conflict; both readings were retained for source review.")
                candidate.raw["retained_as_review_candidate"] = True
                info["review_candidate_text_sha256"] = audit.digest(candidate.text().encode("utf-8"))
                info["review_candidate_model"] = pp_structure_v3.MODEL_NAME
            return current, info
        except RecognitionError as error:
            attempt = {"engine": pp_structure_v3.ENGINE, "model": pp_structure_v3.MODEL_NAME,
                       "status": error.status, "issues": [str(error)],
                       "seconds": round(time.monotonic() - started, 2)}
            if error.status == "timeout":
                # A full page deadline was already spent without a candidate.
                # Avoid repeating the same slow model call on later pages of
                # this document, while keeping PP-Structure available to later jobs.
                self.pp_circuit_open = True
                self.pp_circuit_reason = str(error)[:300]
                attempt["document_circuit_opened"] = True
            info = {**info, "attempts": [*info.get("attempts", []), attempt]}
            if event:
                event(attempt)
            return current, info

    def recognise_arabic_tesseract(self, page, dpi, diagnostics):
        if self.arabic_packs is None:
            self.arabic_packs = tesseract.available_langs(self.settings)
        if "ara" not in self.arabic_packs:
            raise RecognitionError("Tesseract's Arabic language pack is unavailable.", unavailable=True)
        has_latin_evidence = int((diagnostics.get("scripts") or {}).get("latin", 0)) >= 8
        use_english = (self.settings.ocr_language == "ar-en"
                       or self.settings.ocr_language == "ar" and has_latin_evidence
                       or self.settings.ocr_language not in {"ar", "ar-en"})
        packs = ({"ara", "eng"} if use_english else {"ara"}) & self.arabic_packs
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

    def _probe_arabic_mapping(self, page, dpi, diagnostics, installed, status):
        """Use a constrained visual probe when damaged glyphs falsely look Latin.

        A script-heavy Arabic result may be used as draft extraction only; it is
        always review-required because this probe cannot establish factual
        correctness. Clean native regions are merged back by page coordinates.
        """
        if "ara" not in installed:
            return None
        status("tesseract")
        try:
            lines, evidence = tesseract.ocr_page(
                page, "ar", max(260, dpi), self.settings, {"ara"}, orient=False, deskew=False)
        except (OSError, RuntimeError, ValueError, TimeoutExpired):
            return None
        candidate = Recognition(page.number + 1, "tesseract", lines=lines,
                                execution_ids=evidence.get("selected_execution_ids", []))
        text = candidate.text()
        profile = language_profile(text, "ar")
        script_counts = profile.get("scripts", {})
        script_total = sum(script_counts.values())
        arabic_chars = int(script_counts.get("arab", 0))
        confidence = sum(line.conf for line in lines) / max(1, len(lines))
        minimum_chars = max(40, round(int(diagnostics.get("native_chars") or 0) * .10))
        if (profile.get("script") != "arab" or arabic_chars < minimum_chars
                or arabic_chars / max(1, script_total) < .55 or confidence < 50):
            audit.mark(candidate.execution_ids, validation="rejected", detected_language=profile["language"],
                       reason="The isolated Arabic script probe was not sufficiently supported.")
            return None

        expected = {**diagnostics, "native_language": {"script": "arab", "confidence": .6}}
        issues = validate_recognition(candidate, page.number + 1, expected, self.settings)
        if issues:
            audit.mark(candidate.execution_ids, validation="rejected", detected_language=profile["language"],
                       issues=issues)
            return None
        raw_regions = [{"text": line.text, "bbox": line.bbox, "confidence": line.conf} for line in lines]
        candidate.raw = {**evidence, "model": "ara", "regions": raw_regions}
        try:
            self._save(candidate, 1)
        except OSError:
            evidence["evidence_error"] = "Could not write the raw OCR response to the run folder."
        merged, preservation = merge_native_ocr_regions(page, lines, "arab")
        audit.mark(candidate.execution_ids, validation="review_required", detected_language=profile["language"],
                   review_reason="The native glyph mapping is damaged; Arabic OCR is a draft requiring visual verification.")
        info = {**evidence, **preservation, "engine": "tesseract", "status": "accepted",
                "confidence": round(confidence, 1), "requires_review": True,
                "language": profile, "selected_engine": "automatic",
                "review_reason": "Arabic OCR recovered a strongly Arabic-script page from damaged native glyph mappings; verify the OCR-only regions against the PDF.",
                "recovery_reason": "An Arabic-only visual probe recovered text from a severely unmapped page while retaining clean native regions."}
        if evidence.get("possible_text_omission"):
            info["review_reason"] += " The OCR engine also reported possible omitted lines."
        return merged, info

    def _recover_arabic_mapping_with_paddle(self, page, dpi, diagnostics, status):
        """Use the installed Arabic recognizer for severely unmapped Arabic pages.

        A usable OCR result improves the draft, but the damaged embedded text
        layer means the source still needs visual review before validation can pass.
        """
        status("paddleocr")
        try:
            candidate = self.paddle.recognise(
                page, "ar", max(dpi, self.settings.ocr_arabic_dpi))
        except (OSError, RuntimeError, ValueError, RecognitionError, TimeoutExpired):
            return None
        text = candidate.text()
        profile = language_profile(text, "ar")
        arabic_chars = int(profile.get("scripts", {}).get("arab", 0))
        native_profile = diagnostics.get("native_language") or {}
        validation_diag = diagnostics
        if native_profile.get("script") != "arab":
            # A damaged ToUnicode map can make English remnants look like the
            # page's only script. Do not reject Arabic OCR for that bad hint.
            validation_diag = {**diagnostics,
                               "native_language": {"script": "arab", "confidence": .6}}
        issues = validate_recognition(candidate, page.number + 1, validation_diag, self.settings)
        if profile.get("script") not in {"arab", "mul"} or arabic_chars < 8:
            issues.append("PaddleOCR did not recover a supported amount of Arabic-script text.")
        if issues:
            audit.mark(candidate.execution_ids, validation="rejected", detected_language=profile["language"],
                       issues=issues)
            return None

        merged, preservation = merge_native_ocr_regions(page, candidate.lines, "arab")
        try:
            self._save(candidate, 1)
        except OSError:
            candidate.raw["evidence_error"] = "Could not write the raw Arabic OCR response to the run folder."
        reason = ("The PDF's Arabic glyph mapping is damaged. Verify OCR-only text, right-to-left order, "
                  "and numbers against the original page.")
        audit.mark(candidate.execution_ids, validation="review_required", detected_language=profile["language"],
                   review_reason=reason)
        info = {**preservation, "engine": "paddleocr", "model": candidate.model,
                "status": "accepted", "confidence": round(candidate.confidence or 0, 1),
                "requires_review": True, "language": profile, "selected_engine": "automatic",
                "selected_execution_ids": candidate.execution_ids, "review_reason": reason,
                "recovery_reason": "Arabic-capable PaddleOCR recovered mixed-script text from severely unmapped PDF glyphs.",
                "native_mapping_unverified": True}
        return merged, info

    def recover_unmapped_text(self, page, dpi: int, diagnostics: dict, status: Callable[[str], None]):
        """Recover damaged glyph mappings and merge clean native text by visual region."""
        unmapped = int(diagnostics.get("native_unmapped_characters") or 0)
        native_chars = max(1, int(diagnostics.get("native_chars") or 0))
        severe_mapping = unmapped / native_chars >= .10 or float(diagnostics.get("pua_ratio") or 0) >= .10
        if self.settings.ocr_backend != "automatic" or not (unmapped or severe_mapping):
            return None
        language = diagnostics.get("ocr_language_hint") or diagnostics.get("lang_hint", "und")
        native_profile = diagnostics.get("native_language") or {}
        if language == "und" and native_profile.get("script") in {"arab", "hangul", "kana"}:
            language = {"arab": "ar", "hangul": "ko", "kana": "ja"}[native_profile["script"]]
        if language == "ar" and severe_mapping:
            recovered = self._recover_arabic_mapping_with_paddle(page, dpi, diagnostics, status)
            if recovered is not None:
                return recovered
        if (severe_mapping and language not in {"ar", "fa", "ur"}
                and native_profile.get("script") == "latin"
                and self.settings.ocr_language in {"", "auto"}):
            paddle_probe = self._recover_arabic_mapping_with_paddle(page, dpi, diagnostics, status)
            if paddle_probe is not None:
                return paddle_probe
            installed = (self.arabic_packs if self.arabic_packs is not None
                         else tesseract.available_langs(self.settings))
            self.arabic_packs = installed
            probe = self._probe_arabic_mapping(page, dpi, diagnostics, installed, status)
            if probe is not None:
                return probe
        pack = ISO_TO_TESS.get(language)
        if pack is None:
            return None
        packs = tesseract.available_langs(self.settings)
        if pack not in packs:
            return None
        native_language = diagnostics.get("native_language") or {}
        script = native_language.get("script", "und")
        scripts = native_language.get("scripts") or {}
        if language == "ar" and severe_mapping and self.settings.ocr_language not in {"ar-en"}:
            # A damaged Arabic font can leave enough Latin fragments to fool
            # automatic pack selection. Use the installed Arabic recognizer
            # alone; clean Latin PDF spans are merged back by their geometry.
            packs = {"ara"}
        elif script != "latin" and scripts.get("latin", 0) < scripts.get(script, 0) * .02:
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
        validation_diag = diagnostics
        expected_script = LANGUAGE_SCRIPTS.get(language, script)
        if severe_mapping and expected_script and native_language.get("script") != expected_script:
            # Native language classification is itself untrustworthy when a
            # material share of the text layer has no Unicode mapping.
            validation_diag = {**diagnostics, "native_language": {"script": expected_script, "confidence": .6}}
        issues = validate_recognition(candidate, page.number + 1, validation_diag, self.settings)
        if evidence.get("possible_text_omission"):
            issues.append("OCR may have missed visible Arabic lines.")
        expected_chars = profile.get("scripts", {}).get(expected_script or "", 0)
        accepted = (profile["script"] in {script, expected_script} and confidence >= 75 and not issues
                    and (expected_script not in {"arab", "hangul", "kana"} or expected_chars >= 8))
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
        merged_lines, preservation = (merge_native_ocr_regions(page, lines, expected_script)
                                      if severe_mapping else (lines, {}))
        unresolved = int(preservation.get("unresolved_corrupt_regions", 0))
        review = bool(unresolved or confidence < 90 or language in {"ar", "ja", "ko"})
        info = {**evidence, **preservation, "engine": "tesseract", "status": "accepted",
                "confidence": round(confidence, 1), "requires_review": review,
                "language": profile, "selected_engine": "automatic",
                "recovery_reason": "Visual OCR recovered damaged glyph regions while retaining clean native text."
                if preservation else "Visual OCR recovered text from a PDF page with missing Unicode mappings."}
        if review:
            info["review_reason"] = (
                "OCR-only regions require source review; clean native text was retained and unresolved glyph regions were reported."
                if unresolved else "OCR recovery needs a visual source check; clean native regions were preserved.")
        return merged_lines, info

    def recognise(self, page, language: str, dpi: int, diag: dict,
                  status: Callable[[str], None], *, event: Callable[[dict], None] | None = None,
                  probe: bool = False, layout: dict | None = None) -> tuple[Recognition | None, dict]:
        page_number = page.number + 1
        attempts = []
        observed = ""
        provisional = None
        engines = self.engines
        resolution_language = language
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
                    if detected != "und":
                        resolution_language = detected
                    probe_arabic = detected == "und" or suspect_mapping and detected != "ar"
        verified_arabic_pack = False
        if language == "ar":
            if self.settings.ocr_language == "ar-en":
                if self.arabic_packs is None:
                    try:
                        self.arabic_packs = tesseract.available_langs(self.settings)
                    except (OSError, RuntimeError, ValueError, TimeoutExpired):
                        self.arabic_packs = set()
                verified_arabic_pack = {"ara", "eng"}.issubset(self.arabic_packs)
            if verified_arabic_pack:
                # Use Tesseract for explicitly requested Arabic+English only when
                # both language packs are installed; the result still needs script
                # and confidence checks and remains reviewable without source text.
                engines = tuple(dict.fromkeys(("tesseract", *engines, "paddleocr")))
            else:
                # Arabic pages have a language-specific local recognizer. Put it
                # ahead of general vision models; fall through when it is weak.
                engines = tuple(dict.fromkeys(("paddleocr", *engines, "tesseract")))
        elif probe_arabic:
            # This is a constrained language probe, not a speed winner: accept only
            # a high-confidence Arabic-script reading, otherwise try vision models.
            engines = tuple(dict.fromkeys(("tesseract", *engines, "arabic-paddle")))
        arabic_paddle_tried = False
        for engine_index, engine in enumerate(engines):
            if skip_fullpage_vl_for_native_formula_page(engine, self.settings, diag, provisional):
                reason = ("Skipped full-page PaddleOCR-VL on a text-rich equation page after GLM-OCR had already "
                          "segmented the display formulas. Keep that reading for localized equation and source "
                          "validation instead of repeating the full-page CPU parse.")
                attempt = {"engine": engine, "model": self.models.get(engine), "status": "skipped",
                           "issues": [reason], "fallback_reason": reason,
                           "route_reason": "native text available and at least four display-equation candidates"}
                attempts.append(attempt)
                if event:
                    event(attempt)
                continue
            if (engine == paddle_vl.ENGINE and attempts and diag.get("native_chars", 0) >= 200
                    and not diag.get("appears_scanned") and not diag.get("mixed_content")
                    and not diag.get("native_decoding_risk") and float(diag.get("image_coverage") or 0) < .20
                    and any(attempt.get("engine") == "glm-ocr"
                            and any("duplicated" in str(issue).casefold() for issue in attempt.get("issues", []))
                            for attempt in attempts)):
                reason = ("Skipped full-page PaddleOCR-VL because GLM-OCR found excessive repeated text on a "
                          "text-rich page; native text, layout, and equation-region validation remain available.")
                attempt = {"engine": engine, "model": self.models.get(engine), "status": "skipped",
                           "issues": [reason], "fallback_reason": reason,
                           "route_reason": "duplicate full-page output with substantial native text"}
                attempts.append(attempt)
                if event:
                    event(attempt)
                continue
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
            repeats = (1 + min(2, max(0, self.settings.glm_ocr_retries))
                       if engine == "glm-ocr" and self.settings.ocr_backend != "automatic" else 1)
            resolution_plan = (plan_resolution(page, self.settings, language=resolution_language, diagnostics=diag,
                                               layout=layout)
                               if engine == "glm-ocr" else None)
            engine_settings = (replace(self.settings, glm_ocr_max_edge=resolution_plan.edge)
                               if resolution_plan and resolution_plan.edge != self.settings.glm_ocr_max_edge
                               else self.settings)
            for _ in range(repeats):
                started = time.monotonic()
                result = None
                failure_status = "rejected"
                input_language = language
                inference_attempted = False
                audit_start = audit.cursor()
                resolution_superseded_ids = []
                crop_superseded_ids = []
                crop_only_ids = []
                crop_check = None
                review_findings = []
                resolution_trace = resolution_plan.as_dict() if resolution_plan else None
                try:
                    with audit.details(selected_ocr_engine=self.settings.ocr_backend, ocr_engine=engine,
                                       fallback_reason=fallback_reason):
                        adapter = self.vision_engines.get(engine)
                        if adapter:
                            if engine == "glm-ocr":
                                # The previous local Paddle worker must not stay
                                # resident beside Ollama's CPU inference model.
                                self.paddle.close()
                                self.ollama_models_touched = True
                            elif engine == paddle_vl.ENGINE:
                                self.paddle.close()
                                self._release_ollama_for_cpu_model()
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
                                        result = adapter.recognise(page, dpi, engine_settings, progress=on_progress)
                                    else:
                                        result = adapter.recognise(page, dpi, engine_settings)
                                else:
                                    result = adapter.recognise(page, dpi, self.settings)
                        elif engine == "tesseract":
                            input_language = "ar"
                            result = self.recognise_arabic_tesseract(page, dpi, diag)
                        else:
                            input_language = self.paddle_language(language, observed, diag)
                            render_dpi = max(dpi, self.settings.ocr_arabic_dpi) if input_language == "ar" else dpi
                            self._release_ollama_for_cpu_model()
                            if event:
                                model = paddle.models(self.settings, input_language)[1].name
                                result = self.paddle.recognise(page, input_language, render_dpi, lambda status: event(
                                    {"engine": engine, "model": model, "status": status,
                                     "fallback_reason": fallback_reason}))
                            else:
                                result = self.paddle.recognise(page, input_language, render_dpi)
                    issues, detected = _result_issues(result, page_number, diag, self.settings, language,
                                                       engine, probe_arabic, page.get_text("text"))
                    observed = result.text()
                except RecognitionError as error:
                    issues = [str(error)]
                    failure_status = error.status
                except (OSError, ValueError, RuntimeError, TypeError, KeyError, IndexError):
                    issues = [f"{engine} returned an invalid result or stopped."]
                if (engine == "glm-ocr" and result is not None and issues and resolution_plan
                        and resolution_plan.edge < resolution_plan.max_edge):
                    low_result, low_issues = result, list(issues)
                    low_text = norm_cmp(low_result.text())
                    high_audit_start = audit.cursor()
                    high_result, high_issues = None, []
                    try:
                        if event:
                            event({"engine": engine, "model": model, "status": "resolution_escalation",
                                   "from_edge": resolution_plan.edge, "to_edge": resolution_plan.max_edge,
                                   "scope": "page", "reason": "lower-resolution OCR failed validation"})
                        with audit.details(selected_ocr_engine=self.settings.ocr_backend, ocr_engine=engine,
                                           fallback_reason="adaptive-resolution validation escalation"):
                            high_settings = replace(self.settings, glm_ocr_max_edge=resolution_plan.max_edge)
                            high_result = adapter.recognise(page, dpi, high_settings)
                        high_issues, _ = _result_issues(high_result, page_number, diag, self.settings,
                                                        language, engine, probe_arabic, page.get_text("text"))
                    except (RecognitionError, OSError, ValueError, RuntimeError, TypeError, KeyError, IndexError) as error:
                        high_issues = [f"High-resolution GLM retry failed: {type(error).__name__}."]
                    high_ids = audit.ids_since(high_audit_start)
                    high_text = norm_cmp(high_result.text()) if high_result is not None else ""
                    resolution_trace = {**resolution_plan.as_dict(), "escalation": {
                        "from_edge": resolution_plan.edge, "to_edge": resolution_plan.max_edge,
                        "scope": "page", "low_issue_count": len(low_issues),
                        "high_issue_count": len(high_issues), "text_changed": bool(high_text and high_text != low_text),
                        "execution_ids": high_ids}}
                    if high_result is not None and len(high_issues) <= len(low_issues):
                        result, issues = high_result, high_issues
                        resolution_superseded_ids = list(low_result.execution_ids)
                        if high_text and high_text != low_text:
                            issues.append("The high-resolution retry changed recognized text; verify it against the PDF.")
                    else:
                        result, issues = low_result, low_issues
                        resolution_superseded_ids = high_ids
                region = (layout_recovery.single_region(layout, self.settings)
                          if engine == "glm-ocr" and result is not None and diag.get("appears_scanned") else None)
                missing_table = bool(region and region["class_name"] == "table"
                                     and not any(block.tag == "table" and block.cells for block in result.blocks))
                if region and (issues or self.settings.ocr_language == "ar-en" or language == "ar" or missing_table):
                    crop_start = audit.cursor()
                    try:
                        alternative, crop_check = layout_recovery.corroborate(
                            page, result, engine_settings, region, language, page.get_text("text"),
                            lambda value, native: _result_issues(value, page_number, diag, self.settings, language,
                                                                 engine, probe_arabic, native)[0])
                        crop_only_ids = audit.ids_since(crop_start)
                        if alternative and (self.settings.audit_private_responses or language == "ar"):
                            try:
                                self._save(result, f"{len(attempts) + 1}-whole-page")
                                self._save(alternative, f"{len(attempts) + 1}-region")
                            except OSError:
                                crop_check["evidence_error"] = "Could not save the separate OCR candidates."
                        if alternative and not crop_check["issues"]:
                            if issues or missing_table:
                                crop_superseded_ids = list(result.execution_ids)
                                result, issues = alternative, []
                                crop_only_ids = []
                                crop_check["status"] = "selected_for_review"
                                review_findings.append(
                                    "A detected region supplied a missing table grid or recovered a rejected page reading. "
                                    "Verify the draft against the full source.")
                            elif not crop_check["exact_agreement"]:
                                review_findings.append("Whole-page OCR and the detected text crop disagree. Verify text and numbers.")
                    except (OSError, ValueError, RuntimeError, TypeError, KeyError) as error:
                        crop_only_ids = audit.ids_since(crop_start)
                        crop_check = {"region_id": region["id"], "status": "failed", "error_type": type(error).__name__}
                if result is not None and resolution_plan is not None and isinstance(result.raw, dict):
                    result.raw["adaptive_resolution"] = resolution_trace
                if result is not None:
                    model = result.model or model
                attempt = {"engine": engine, "model": model, "status": "accepted" if not issues else failure_status,
                           "issues": issues, "seconds": round(time.monotonic() - started, 2),
                           "input_language": input_language}
                if result is not None and engine == "paddleocr":
                    attempt["dpi"] = result.raw.get("dpi")
                if result is not None and result.raw.get("preprocessing"):
                    attempt["preprocessing"] = result.raw["preprocessing"]
                if crop_check:
                    attempt["layout_corroboration"] = crop_check
                if engine == "glm-ocr":
                    attempt["language_configuration"] = "model-default"
                    if resolution_plan is not None:
                        attempt["adaptive_resolution"] = resolution_trace
                elif engine == paddle_vl.ENGINE:
                    attempt["pipeline_version"] = self.settings.paddle_vl_pipeline_version
                if fallback_reason:
                    attempt["fallback_reason"] = fallback_reason
                ids = audit.ids_since(audit_start)
                profile = language_profile(result.text(), input_language) if result is not None else {}
                if resolution_superseded_ids:
                    audit.mark(resolution_superseded_ids, validation="superseded_by_resolution_escalation",
                               validation_issue_count=len(issues), resolution_selected=False)
                if crop_superseded_ids:
                    audit.mark(crop_superseded_ids, validation="superseded_by_region_review")
                if crop_only_ids:
                    audit.mark(crop_only_ids, validation="source_corroboration", corroboration=crop_check["status"])
                selected_ids = [execution_id for execution_id in ids
                                if execution_id not in resolution_superseded_ids and execution_id not in crop_only_ids
                                and execution_id not in crop_superseded_ids]
                audit.mark(selected_ids or ids, validation="rejected" if issues else "passed", validation_issue_count=len(issues),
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
                    stop_after_review = False
                    if engine == "tesseract":
                        info.update({key: result.raw[key] for key in ("langs", "rotate", "skew", "osd_script")
                                     if key in result.raw})
                    moderate_language = profile["language"] != "und" and profile["confidence"] < .6
                    if engine in self.vision_engines and (profile["direction"] in {"mixed", "rtl"} or moderate_language):
                        info.update(requires_review=True, review_reason="OCR language or direction requires independent verification.")
                    non_latin_chars = sum(profile["scripts"].get(script, 0)
                                          for script in ("arab", "hebrew", "devanagari", "sinhala", "tamil",
                                                         "han", "kana", "hangul"))
                    if engine in self.vision_engines and non_latin_chars >= 8:
                        native_available = (bool(page.get_text("text").strip()) and diag.get("health") == "healthy"
                                            and not diag.get("native_unmapped_characters")
                                            and not diag.get("native_decoding_risk") and not diag.get("appears_scanned"))
                        similarity = (fuzz.token_set_ratio(norm_cmp(page.get_text("text")), norm_cmp(result.text())) / 100
                                      if native_available else 0.0)
                        if similarity < self.settings.native_vs_ocr_min_similarity:
                            info.update(requires_review=True,
                                        review_reason="Non-Latin vision OCR lacks corroboration from a reliable native text layer.")
                            stop_after_review = True
                    if result.confidence is not None and result.confidence < 80:
                        info.update(requires_review=True, review_reason="OCR confidence requires corroboration.")
                    if (engine == "tesseract" and diag.get("appears_scanned")
                            and diag.get("native_chars", 0) < self.settings.native_min_chars):
                        info.update(requires_review=True,
                                    review_reason="Tesseract text on a scanned page has no embedded text to corroborate it.")
                    if engine in self.vision_engines and self.settings.ocr_backend == "automatic":
                        result, info = self._targeted_pp_recovery(
                            page, language, dpi, diag, result, info, event=event, status=status)
                    if self.settings.ocr_preprocessing != "original" or self.settings.glm_ocr_layout_recovery:
                        review_findings.extend(layout_review_findings(
                            result, (layout or {}).get("detections", []), scanned=bool(diag.get("appears_scanned"))))
                    if (self.settings.ocr_language == "ar-en" and diag.get("appears_scanned")
                            and re.search(r"\d", result.text())):
                        review_findings.append("Check dates and identifiers in mixed Arabic–English OCR against the original scan.")
                    if review_findings:
                        reasons = list(dict.fromkeys(filter(None, [info.get("review_reason"), *review_findings])))
                        info.update(requires_review=True, review_reason=" ".join(reasons), review_findings=review_findings)
                    if info.get("review_reason"):
                        result.warnings.append(info["review_reason"])
                    if stop_after_review:
                        info["fallback_reason"] = (
                            "Further full-page OCR engines were skipped because no reliable native text was available "
                            "to verify the non-Latin result."
                        )
                        return result, info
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
                    confirmed_arabic_tesseract = (
                        engine == "tesseract" and result.confidence is not None and result.confidence >= 80
                        and detected["scripts"].get("arab", 0) >= 8
                        and (probe_arabic or verified_arabic_pack)
                    )
                    if info["requires_review"] and engine_index < len(engines) - 1 and not confirmed_arabic_tesseract:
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

    def _save(self, result: Recognition, attempt: int | str) -> None:
        self.evidence.mkdir(parents=True, exist_ok=True)
        path = self.evidence / f"page-{result.page:04d}-{attempt}-{result.engine}.json"
        path.write_text(json.dumps({"page": result.page, "engine": result.engine, "raw": result.raw},
                                   ensure_ascii=False), encoding="utf-8")

    def close(self) -> None:
        self.paddle.close()
        if self.ollama_models_touched:
            for url in dict.fromkeys((self.settings.glm_ocr_url, self.settings.ollama_url)):
                if not url:
                    continue
                try:
                    ollama.release_models(url, timeout=10)
                except ollama.OllamaError:
                    pass
            self.ollama_models_touched = False
