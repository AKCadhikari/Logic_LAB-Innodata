"""Locate and transcribe displayed equations with their source-page evidence."""
from dataclasses import replace
import re

import numpy as np
import pymupdf

from layout.model import Block
from ocr import engine, glm
from ocr.recognition import RecognitionError
from utils import execution_audit as audit
from utils.textutil import xml_safe


TAG = re.compile(r"\\tag\s*\{(\d+(?:\.\d+)*)\}\s*$")
NUMBER = re.compile(r"(?:\\tag\s*\{(\d+(?:\.\d+)*)\}|(?<!\S)\((\d+(?:\.\d+)*)\))\s*$")
LOOSE_NUMBER = re.compile(r"\(?\d{1,4}(?:\.\d{1,4})?\)\s*$")
TEX_TOKENS = re.compile(r"\\[A-Za-z]+|\\.|[^\s]")
VECTOR_STAR = re.compile(r"(\\(?:vec|overrightarrow))\s*\{\s*([A-Za-z])\s*\^\s*(?:\{\s*\*\s*\}|\*)\s*\}")


def equation_number(text):
    match = NUMBER.search(text)
    return (match[1] or match[2]) if match else ""


def position_numbered_equations(page, lines, execution_ids):
    """Locate an OCR equation by its printed number, or recover an omitted numbered display."""
    by_number = {}
    for line in lines:
        number = equation_number(line.text)
        x0, _, x1, _ = line.bbox
        if (number and "." in number and line.conf >= 25 and x0 > page.width * .20
                and x1 > page.width * .80 and len(line.text.split()) <= 32
                and re.search(r"[=+−∑√<>]", line.text[:NUMBER.search(line.text).start()])):
            by_number.setdefault(number, []).append(line)
    equations = [block for block in page.blocks if block.kind == "equation"]
    unlocated_unnumbered = any(not block.bbox and not equation_number(block.text) for block in equations)
    by_order = {}
    candidates = sorted(((number, rows[0]) for number, rows in by_number.items() if len(rows) == 1),
                        key=lambda pair: pair[1].bbox[1])
    if candidates and len(candidates) == len(equations) and all(not block.bbox for block in equations):
        positions = {id(block): index for index, block in enumerate(page.blocks)}
        for block, (number, line) in zip(equations, candidates):
            index = positions[id(block)]
            before = next((b for b in reversed(page.blocks[:index]) if b.bbox), None)
            after = next((b for b in page.blocks[index + 1:] if b.bbox), None)
            if (before or after) and (not before or before.bbox[3] <= line.bbox[1] + 4) and (
                    not after or after.bbox[1] >= line.bbox[3] - 4):
                by_order[number] = block
    found = 0
    for number, choices in by_number.items():
        if len(choices) != 1:
            continue
        line = choices[0]
        matches = [block for block in equations if equation_number(block.text) == number
                   or (block.bbox and block.bbox[1] < line.bbox[3] and block.bbox[3] > line.bbox[1])]
        if not matches and number in by_order:
            matches = [by_order[number]]
        if len(matches) > 1:
            continue
        if matches:
            block = matches[0]
            if block.bbox:
                continue
        elif unlocated_unnumbered or line.conf < 48:
            continue
        else:
            if any(block.bbox and block.bbox[1] <= line.bbox[1] and block.bbox[3] >= line.bbox[3]
                   for block in page.blocks):
                continue
            right = next((index for index, block in enumerate(page.blocks)
                          if block.bbox and block.bbox[1] >= line.bbox[3]), None)
            if right is None and not any(block.bbox and block.bbox[3] <= line.bbox[1] for block in page.blocks):
                continue
            block = Block("p", line.text, kind="equation", source="ocr", ocr_engine="tesseract",
                          conf=line.conf, recognition_confidence=line.conf, size=line.size)
            page.blocks.insert(right if right is not None else len(page.blocks), block)
            equations.append(block)
            block.source_reference["execution_ids"] = execution_ids
        block.bbox = line.bbox
        block.marker = number
        block.source_reference.update(geometry_method="positioned-equation-number", geometry_execution_ids=execution_ids)
        found += 1
    return found


def formula_crop(source, bbox, numbered):
    """Include accents around the OCR box and separate an isolated right-hand number."""
    rect = pymupdf.Rect(bbox)
    pad = min(max(rect.height * .16, 2.5), 5)
    box = pymupdf.Rect(rect.x0 - pad, rect.y0 - pad, rect.x1 + pad, rect.y1 + pad) & source.rect
    read_box = pymupdf.Rect(box)
    if numbered and box.width >= 65 and box.height > 0:
        image = source.get_pixmap(dpi=144, clip=box, colorspace=pymupdf.csGRAY, alpha=False)
        raster = np.frombuffer(image.samples, dtype=np.uint8).reshape(image.height, image.width)
        # Ignore neighboring text just above or below the display when measuring the gutter.
        start = max(0, round(rect.y0 * 2 - image.y))
        end = min(image.height, round(rect.y1 * 2 - image.y))
        columns = np.flatnonzero((raster[start:end] < 160).any(axis=0))
        if len(columns):
            cuts = np.flatnonzero(np.diff(columns) >= 22)
            if len(cuts):
                before, after = columns[cuts[-1]:cuts[-1] + 2]
                if before - columns[0] >= 20 and columns[-1] - after <= 66 and after > image.width * .65:
                    read_box.x1 = float(image.x + after - min(12, (after - before) / 2)) / 2
    return box, read_box


def tex_tokens(text):
    tokens = TEX_TOKENS.findall(text)
    depth = 0
    for token in tokens:
        depth += (token == "{") - (token == "}")
        if depth < 0:
            return []
    return [token for token in tokens if token not in {r"\left", r"\right"}] if (
        not depth and xml_safe(text) == text and "\ufffd" not in text) else []


def _display_key(text):
    """Compare common serialization variants of the same display."""
    text = NUMBER.sub("", text)
    text = text.replace(r"\overrightarrow", r"\vec")
    text = re.sub(r"\\(?:begin|end)\{(?:cases|array)\}(?:\{[lcr\s]+\})?", "", text)
    text = re.sub(r"\\(?:left|right|mathrm|text)(?![A-Za-z])|\\[{}]|\\\\", "", text)
    return re.sub(r"[\s{}]", "", text).rstrip(".;")


def reconcile_displays(page):
    """Use a unique, corroborated source crop in place of a matching unlocated OCR display."""
    displays = [block for block in page.blocks if block.kind == "equation" and block.bbox
                and block.source_reference.get("formula", {}).get("status") in
                {"two_pass_agreement", "page_crop_agreement", "native_text", "source_reviewed"}]
    if not displays:
        return
    original = page.blocks
    replacements, consumed = {}, set()
    for index, block in enumerate(original):
        if block.kind != "equation" or block.bbox or block.source != "ocr" or not block.text.strip():
            continue
        before = next((item for item in reversed(original[:index]) if item.bbox
                       and item.kind != "equation" and item.tag not in {"header", "footer"}), None)
        after = next((item for item in original[index + 1:] if item.bbox
                      and item.kind != "equation" and item.tag not in {"header", "footer"}), None)
        key = _display_key(block.text)
        matches = [item for item in displays if id(item) not in consumed and _display_key(item.text) == key
                   and (not before or before.bbox[3] <= item.bbox[1] + 4)
                   and (not after or after.bbox[1] >= item.bbox[3] - 4)]
        if len(key) < 6 or len(matches) != 1 or not (before or after):
            continue
        accepted = matches[0]
        accepted.source_reference.setdefault("alternate_transcriptions", []).append(block.text)
        replacements[id(block)] = accepted
        consumed.add(id(accepted))
        if index + 1 < len(original) and accepted.marker:
            label = original[index + 1]
            if label.tag == "p" and not label.bbox and label.text.strip() == f"({accepted.marker})":
                consumed.add(id(label))
    if replacements:
        from diagnostics.profile import EQUATION_WITHOUT_GEOMETRY, EQUATION_WITHOUT_TRANSCRIPTION

        page.blocks = [replacements.get(id(block), block) for block in original if id(block) not in consumed]
        page.diag["deduplicated_unlocated_displays"] = page.diag.get("deduplicated_unlocated_displays", 0) + len(replacements)
        formula_rows = [block.source_reference["formula"] for block in page.blocks
                        if block.kind == "equation" and "formula" in block.source_reference]
        page.diag["formula_validation"] = formula_rows
        page.diag["equation_review"] = [
            f"Equation {row['number'] or index} requires text review. {row['reason']}"
            for index, row in enumerate(formula_rows, 1) if row["status"] == "review_required"
        ]
        # Refresh only derived equation flags in a persisted extraction. OCR and layout failures still block.
        reasons = page.diag.get("review_reasons", [])
        resolved = set()
        if not any(block.kind == "equation" and not block.bbox for block in page.blocks):
            resolved.add(EQUATION_WITHOUT_GEOMETRY)
        if not page.diag["equation_review"]:
            resolved.add(EQUATION_WITHOUT_TRANSCRIPTION)
        if resolved.intersection(reasons):
            reasons = [reason for reason in reasons if reason not in resolved]
            page.diag["review_reasons"] = reasons
            if (not reasons and not page.diag.get("error")
                    and page.diag.get("layout", {}).get("status") == "completed"
                    and page.diag.get("ocr", {}).get("status") == "accepted"
                    and not page.diag["ocr"].get("requires_review")):
                page.requires_review = False


def recognise_equation_number(source, crop, settings):
    """Read the isolated printed label in two rasterizations."""
    results = []
    start = audit.cursor()
    with audit.details(purpose="equation_number", ocr_engine="tesseract", page=source.number + 1):
        try:
            for dpi in (375, 525):
                raster = source.get_pixmap(dpi=dpi, clip=crop, colorspace=pymupdf.csGRAY, alpha=False)
                pixels = np.frombuffer(raster.samples, dtype=np.uint8).reshape(raster.height, raster.width)
                lines = engine.ocr_image(pixels, "eng", dpi, settings, psm=7, character_whitelist="0123456789.()",
                                         input_reference=f"pdf/page/{source.number + 1}/equation-number/{dpi}dpi")
                match = re.fullmatch(r"\((\d+(?:\.\d+)*)\)", "".join(line.text for line in lines).replace(" ", ""))
                results.append(match[1] if match else "")
        except (OSError, RuntimeError, ValueError, engine.subprocess.TimeoutExpired):
            pass
    ids = audit.ids_since(start)
    if len(results) == 2 and results[0] and results[0] == results[1]:
        audit.mark(ids, validation="passed")
        return results[0], ids
    audit.mark(ids, validation="review_required")
    return "", ids


def recognise_formulas(source, page, settings):
    blocks = [block for block in page.blocks if block.kind == "equation"]
    if not blocks:
        return
    from ocr.glm import model_info
    from layout import formula_ocr
    from layout.math_structure import mathml, signature

    visual = settings.ocr_enabled and page.source == "ocr" and not source.rotation and any(block.bbox for block in blocks)
    allowed = settings.ocr_backend in {"automatic", "glm-ocr"} or settings.formula_glm_on_other_engines
    ready = visual and allowed and model_info(settings)["ready"]
    secondary = visual and bool(settings.formula_pix2tex_checkpoint)
    config = replace(settings, glm_ocr_tokens=min(768, settings.glm_ocr_tokens),
                     glm_ocr_timeout_s=min(45, settings.glm_ocr_timeout_s), glm_ocr_keep_alive="2m")
    rows = []
    for block in blocks:
        old = block.source_reference.get("formula", {})
        if old.get("status") in {"two_pass_agreement", "page_crop_agreement", "native_text", "source_reviewed"}:
            rows.append(old)
            continue
        page_ocr_text = block.text
        page_ocr_signature = None
        page_ocr = page.diag.get("ocr", {})
        if (block.source == "ocr" and page_ocr.get("status") == "accepted"
                and not page_ocr.get("requires_review") and tex_tokens(page_ocr_text)):
            try:
                page_root = mathml(page_ocr_text)
                page_ocr_signature = signature(page_root) if page_root is not None else None
            except (TypeError, ValueError):
                page_ocr_signature = None
        printed = equation_number(block.text)
        number = block.marker or (printed if "." in printed or block.source == "native" else "")
        if number:
            block.marker = number
        original_bbox = old.get("source_bbox") or block.bbox
        record = {"status": "review_required", "number": number, "bbox": block.bbox, "source_bbox": original_bbox,
                  "reason": "No corroborated equation text is available."}
        if block.source == "native" and page.diag.get("health") == "healthy" and tex_tokens(block.text):
            record.update(status="native_text", encoding="unicode", reason="")
        elif block.bbox and (ready or secondary):
            box, read_box = formula_crop(source, original_bbox, number or LOOSE_NUMBER.search(block.text))
            if box.is_empty or read_box.is_empty:
                record["reason"] = "The equation region lies outside the source page."
                block.bbox = None
                record["bbox"] = None
                block.source_reference["formula"] = record
                rows.append(record)
                continue
            if not number and read_box.x1 < box.x1 and engine.find_tesseract(settings):
                label = pymupdf.Rect(read_box.x1, box.y0, box.x1, box.y1)
                number, number_ids = recognise_equation_number(source, label, settings)
                record["number_execution_ids"] = number_ids
                if number:
                    block.marker = record["number"] = number
                    record["number_source"] = "two_renders_of_printed_label"
            results = []
            execution_ids = []
            page_context_agreement = False
            reference = f"pdf/page/{page.n}/equation/{number or len(rows) + 1}"

            def rasterize(dpi):
                dpi = max(1, min(dpi, int(2800 * 72 / max(read_box.width, read_box.height))))
                return source.get_pixmap(dpi=dpi, clip=read_box, colorspace=pymupdf.csGRAY, alpha=False).tobytes("png")

            def add(text, recognizer, ids):
                tag = TAG.search(text)
                latex = VECTOR_STAR.sub(r"\1{\2}^{*}", TAG.sub("", text).strip())
                if tokens := tex_tokens(latex):
                    results.append((latex, tag[1] if tag else "", recognizer, tokens, signature(mathml(latex))))
                    execution_ids.extend(ids)

            if ready:
                with audit.details(purpose="equation_transcription", ocr_engine="glm-ocr"):
                    try:
                        for dpi in (300, 450):
                            result = glm.recognise_image(rasterize(dpi), page.n, config, "formula",
                                                         input_reference=f"{reference}/{dpi}dpi")
                            previous_results = len(results)
                            if not result.issues and len(result.blocks) == 1 and result.blocks[0].kind == "equation":
                                add(result.blocks[0].text.strip(), "glm-ocr", result.execution_ids)
                            if (dpi == 300 and page_ocr_signature is not None
                                    and len(results) > previous_results
                                    and results[-1][4] == page_ocr_signature):
                                # The full-page OCR and the localized crop agree on the parsed
                                # mathematical structure. Keep that evidence and skip the
                                # second DPI inference; a mismatch still runs the original
                                # dual-raster confirmation path.
                                page_context_agreement = True
                                break
                    except (RecognitionError, OSError, RuntimeError, ValueError) as error:
                        ready = False
                        record["reason"] = str(error)
            if secondary:
                for dpi in ((450,) if results else (300, 450)):
                    start = audit.cursor()
                    if text := formula_ocr.recognise(rasterize(dpi), settings, f"{reference}/{dpi}dpi/pix2tex"):
                        add(text, "pix2tex", audit.ids_since(start))
            block.bbox = tuple(box)
            record.update(bbox=block.bbox, execution_ids=execution_ids)
            corroborated = page_context_agreement or (len(results) >= 2 and all(
                row[3] == results[0][3] or (row[4] is not None and row[4] == results[0][4]) for row in results[1:])
            )
            independent = len({row[2] for row in results}) > 1
            if corroborated:
                block.original_text = block.original_text or block.text
                block.text, block.spans, block.ocr_engine = results[0][0], [], results[0][2]
                block.source_reference["execution_ids"] = execution_ids
                tags = {row[1] for row in results if row[1]}
                if len(tags) == 1 and not number and sum(bool(row[1]) for row in results) >= 2:
                    block.marker = record["number"] = tags.pop()
                record.update(status="page_crop_agreement" if page_context_agreement else "two_pass_agreement",
                              encoding="latex", reason="",
                              verification=("full_page_ocr_and_region_crop" if page_context_agreement else
                                            "independent_model_agreement" if independent else "two_rasterizations"))
                if page_context_agreement:
                    record["corroborating_page_execution_ids"] = list(page_ocr.get("selected_execution_ids", []))
                audit.mark(execution_ids, validation="passed")
            else:
                if independent:
                    record["reason"] = "Independent recognizers disagreed on the mathematical structure."
                elif len(results) >= 2:
                    record["reason"] = "The two rendered crops produced different mathematical tokens."
                audit.mark(execution_ids, validation="review_required")
        block.source_reference["formula"] = record
        rows.append(record)
    page.diag["formula_validation"] = rows
    page.diag["equation_review"] = [f"Equation {row['number'] or index} requires text review. {row['reason']}"
                                    for index, row in enumerate(rows, 1) if row["status"] == "review_required"]
