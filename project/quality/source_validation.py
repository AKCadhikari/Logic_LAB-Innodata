"""Recorded validation results for PDF-linked XML and repaired presentations."""
from __future__ import annotations

from collections import Counter
import math
from pathlib import Path
import re
import unicodedata

from lxml import etree
from utils.textutil import norm_ws
from xml_engine.completeness import numeric_values


NOT_APPLICABLE = "not_applicable"
PASSED = "passed"
WARNING = "non_critical_warning"
RECOVERABLE = "recoverable_error"
CRITICAL = "critical_error"
NOT_EXECUTED = "validation_not_executed"
FAILURE_STATUSES = {RECOVERABLE, CRITICAL, NOT_EXECUTED}
_WORD = re.compile(r"[^\W_]+(?:['’][^\W_]*)*", re.UNICODE)
_CJK_CHARACTER = re.compile(r"([\u3040-\u30ff\u3400-\u9fff])")
_LINE_HYPHEN = re.compile(r"(?<=\w)[\-\u2010\u2011]\s*\r?\n\s*(?=\w)", re.UNICODE)
_BLOCK_END_HYPHEN = re.compile(r"(?<=\w)[\-\u2010\u2011]\s*$", re.UNICODE)


def _row(category, status, *, applicable=True, expected=0, checked=0, evidence=None):
    return {"category": category, "status": status, "applicable": applicable,
            "expected": expected, "checked": checked, "evidence": evidence or []}


def _tokens(text):
    normalized = unicodedata.normalize("NFKC", text or "").casefold()
    return _WORD.findall(normalized)


def _reflow_tokens(text):
    """Ignore physical wraps in kana and Han while preserving other word boundaries."""
    reflowed = _LINE_HYPHEN.sub("", text or "")
    return _tokens(_CJK_CHARACTER.sub(r" \1 ", reflowed))


def _source_content_tokens(text):
    """Normalize PDF line wrapping while retaining word boundaries for source matching."""
    normalized = unicodedata.normalize("NFKC", text or "").replace("\u00ad", "")
    normalized = _LINE_HYPHEN.sub("", normalized)
    return ["".join(char for char in token if char.isalnum())
            for token in _tokens(normalized) if any(char.isalnum() for char in token)]


def _source_content_present(source_text, xml_tokens):
    """Match complete source words, tolerating footnote spacing and line reflow."""
    source_tokens = _source_content_tokens(source_text)
    if not source_tokens:
        return True
    target = "".join(xml_tokens)
    source = "".join(source_tokens)
    boundaries = {0}
    offset = 0
    for token in xml_tokens:
        offset += len(token)
        boundaries.add(offset)
    start = target.find(source)
    while start >= 0:
        end = start + len(source)
        if start in boundaries and end in boundaries:
            return True
        start = target.find(source, start + 1)
    return False


def _block_text(block):
    parts = []
    if block.caption:
        parts.append(block.caption)
    if block.text:
        parts.append(block.text)
    if block.cells:
        parts.extend(cell.text for cell in block.cells if cell.text)
    elif not block.text:
        parts.extend(_block_text(child) for child in block.children)
    return " ".join(part for part in parts if part)


def _block_sequences(blocks):
    texts = [_block_text(block) for block in blocks]
    sequences = [[] if block.source == "reviewed" else _reflow_tokens(text)
                 for block, text in zip(blocks, texts)]
    for index in range(len(texts) - 1):
        if (_BLOCK_END_HYPHEN.search(texts[index].rstrip()) and sequences[index] and sequences[index + 1]
                and re.match(r"\s*\w", texts[index + 1], re.UNICODE)):
            sequences[index][-1] += sequences[index + 1].pop(0)
    return list(zip(texts, sequences))


def reconcile_native_reading_order(document):
    """Cross-check each IR page against the PDF text layer and safely repair ordering."""
    pages = []
    unresolved = []
    text_pages = []
    scanned_pages = []
    ocr_pages = []
    reordered = []
    source_path = Path(document.path) if document.path else None
    if not source_path or not source_path.is_file():
        return {"status": NOT_EXECUTED, "text_pages": [], "scanned_pages": [], "ocr_pages": [],
                "pages_reordered": [], "unresolved_pages": [page.n for page in document.pages],
                "pages": [{"page": page.n, "status": NOT_EXECUTED,
                           "reason": "The original PDF was unavailable for an independent text-layer check."}
                          for page in document.pages]}

    try:
        import pymupdf

        with pymupdf.open(source_path) as pdf:
            if len(pdf) != len(document.pages):
                return {"status": CRITICAL, "text_pages": [], "scanned_pages": [], "ocr_pages": [],
                        "pages_reordered": [], "unresolved_pages": [page.n for page in document.pages],
                        "pages": [{"page": None, "status": CRITICAL,
                                   "reason": "The PDF and extracted document have different page counts.",
                                   "pdf_pages": len(pdf), "extracted_pages": len(document.pages)}]}
            for page_ir in document.pages:
                if page_ir.source == "ocr":
                    ocr = page_ir.diag.get("ocr", {})
                    if ocr.get("status") == "accepted" and not ocr.get("requires_review"):
                        ocr_pages.append(page_ir.n)
                        pages.append({"page": page_ir.n, "status": WARNING, "source": "accepted_ocr",
                                      "reason": "Accepted OCR was used because the native PDF text layer did not pass source checks."})
                    else:
                        pages.append({"page": page_ir.n, "status": RECOVERABLE, "source": "ocr",
                                      "reason": "OCR output still requires review against the source page."})
                        unresolved.append(page_ir.n)
                    continue

                raw = pdf[page_ir.n - 1].get_text("text")
                # Refresh persisted inventories with the active token rules. Older saved
                # IR can contain false positives such as a page number joined to the
                # next word or the hyphen in an identifier treated as a minus sign.
                if raw:
                    page_ir.diag["native_numeric_inventory"] = dict(numeric_values(raw))
                source_tokens = _reflow_tokens(raw)
                block_sequences = _block_sequences(page_ir.blocks)
                extracted_tokens = [token for _, sequence in block_sequences for token in sequence]
                if not source_tokens:
                    scanned_pages.append(page_ir.n)
                    pages.append({"page": page_ir.n, "status": WARNING,
                                  "reason": "The PDF page has no native text layer; OCR was not independently compared."})
                    continue

                text_pages.append(page_ir.n)
                source_counts = Counter(source_tokens)
                extracted_counts = Counter(extracted_tokens)
                missing = list((source_counts - extracted_counts).elements())
                added = list((extracted_counts - source_counts).elements())
                if missing or added:
                    detail = {"page": page_ir.n, "status": RECOVERABLE,
                              "source_tokens": len(source_tokens), "extracted_tokens": len(extracted_tokens),
                              "missing_source_tokens": missing[:30], "added_extracted_tokens": added[:30]}
                    pages.append(detail)
                    unresolved.append(page_ir.n)
                    continue

                if extracted_tokens == source_tokens:
                    pages.append({"page": page_ir.n, "status": PASSED,
                                  "source_tokens": len(source_tokens), "extracted_tokens": len(extracted_tokens),
                                  "order": "matches native PDF text layer"})
                    continue

                # Reorder only when every text block maps to one unique contiguous
                # location in the PDF text layer. Ambiguous mappings remain reviewable.
                positions = []
                safe = True
                for index, (_, sequence) in enumerate(block_sequences):
                    if not sequence:
                        positions.append((index, None))
                        continue
                    found = [start for start in range(len(source_tokens) - len(sequence) + 1)
                             if source_tokens[start:start + len(sequence)] == sequence]
                    if len(found) != 1:
                        safe = False
                        break
                    positions.append((index, found[0]))
                text_positions = [position for _, position in positions if position is not None]
                if safe and len(text_positions) == len(set(text_positions)):
                    sorted_blocks = iter(page_ir.blocks[block_index]
                                         for block_index, _ in sorted(
                                             ((block_index, position) for block_index, position in positions
                                              if position is not None), key=lambda item: item[1]))
                    page_ir.blocks = [next(sorted_blocks) if position is not None else page_ir.blocks[block_index]
                                      for block_index, position in positions]
                    corrected_tokens = [token for _, sequence in _block_sequences(page_ir.blocks)
                                        for token in sequence]
                    if corrected_tokens == source_tokens:
                        reordered.append(page_ir.n)
                        pages.append({"page": page_ir.n, "status": PASSED,
                                      "source_tokens": len(source_tokens), "extracted_tokens": len(extracted_tokens),
                                      "order": "automatically reconciled to native PDF text layer"})
                        continue

                if source_counts == extracted_counts:
                    pages.append({"page": page_ir.n, "status": WARNING,
                                  "source_tokens": len(source_tokens), "extracted_tokens": len(extracted_tokens),
                                  "reason": "All source words are present, but native text order differs and could not be safely reconciled."})
                    continue

                pages.append({"page": page_ir.n, "status": RECOVERABLE,
                              "source_tokens": len(source_tokens), "extracted_tokens": len(extracted_tokens),
                              "reason": "Native PDF text order differs and could not be safely reconciled."})
                unresolved.append(page_ir.n)
    except (OSError, RuntimeError, ValueError) as error:
        return {"status": NOT_EXECUTED, "text_pages": text_pages, "scanned_pages": scanned_pages,
                "ocr_pages": ocr_pages,
                "pages_reordered": reordered, "unresolved_pages": [page.n for page in document.pages],
                "pages": [{"page": None, "status": NOT_EXECUTED,
                           "reason": f"The PDF text-layer check failed: {error}"}]}

    status = (RECOVERABLE if unresolved else WARNING if scanned_pages or ocr_pages or
              any(page.get("status") == WARNING for page in pages) else PASSED)
    return {"status": status, "text_pages": text_pages, "scanned_pages": scanned_pages, "ocr_pages": ocr_pages,
            "pages_reordered": reordered, "unresolved_pages": unresolved, "pages": pages}


def source_review_checks(document, completeness, review, blocking_pages=()):
    """Turn every source gate item and quality-gated page into a visible check."""
    checks = []
    for item in review.get("items", []):
        status = item.get("status") if item.get("status") in {RECOVERABLE, CRITICAL} else RECOVERABLE
        checks.append({"category": item.get("kind", "source_evidence"), "status": status,
                       "page": item.get("page"), "node": item.get("node"),
                       "reason": item.get("reason") or "Source evidence needs review.",
                       "evidence": item})
    for issue in review.get("issues", []):
        status = issue.get("status") if issue.get("status") in {RECOVERABLE, CRITICAL, NOT_EXECUTED} else RECOVERABLE
        checks.append({"category": issue.get("kind", "content_difference"), "status": status,
                       "page": issue.get("page"), "node": issue.get("node"),
                       "reason": issue.get("reason") or "XML content differs from the extracted source.",
                       "evidence": issue})

    pages = {page.n: page for page in document.pages}
    for number in sorted(set(blocking_pages)):
        page = pages.get(number)
        diagnostics = page.diag if page else {}
        reasons = diagnostics.get("review_reasons") or diagnostics.get("reasons") or []
        if diagnostics.get("error"):
            reasons = [*reasons, diagnostics["error"]]
        if not reasons:
            reasons = ["The page failed the source quality gate; inspect its extraction evidence."]
        status = CRITICAL if diagnostics.get("error") or diagnostics.get("health") == "error" else RECOVERABLE
        evidence = {"page": number, "source": page.source if page else None,
                    "health": diagnostics.get("health"), "review_reasons": list(dict.fromkeys(reasons)),
                    "native_decoding_risk": diagnostics.get("native_decoding_risk"),
                    "native_order_corroborated": diagnostics.get("native_order_corroborated"),
                    "native_text_check": diagnostics.get("source_order_check")}
        checks.append({"category": "page_quality_gate", "status": status, "page": number,
                       "node": None, "reason": " ".join(evidence["review_reasons"]), "evidence": evidence})
    return checks


def _summary(checks):
    counts = Counter(row["status"] for row in checks)
    return {"total": len(checks), "passed": counts[PASSED], "warnings": counts[WARNING],
            "recoverable_errors": counts[RECOVERABLE], "critical_errors": counts[CRITICAL],
            "not_executed": counts[NOT_EXECUTED], "not_applicable": counts[NOT_APPLICABLE]}


def validation_report(document, xml_data, xml_validation, asset_report, completeness, quality,
                      source_review, source_warnings=(), presentation=None, *, pptx_applicable=True,
                      source_order_recovery=None):
    """Record applicable checks and distinguish missing execution from an empty result."""
    checks = []
    completeness = completeness if isinstance(completeness, dict) else {"status": "unavailable"}
    quality = quality if isinstance(quality, dict) else {}
    source_warnings = list(source_warnings or [])
    xml_root = None
    if xml_data:
        try:
            xml_root = etree.fromstring(xml_data, parser=etree.XMLParser(resolve_entities=False, no_network=True))
        except etree.XMLSyntaxError:
            pass
    if not isinstance(xml_validation, dict) or "well_formed" not in xml_validation:
        checks.append(_row("xml_structure", NOT_EXECUTED, evidence=["XML validation produced no result."]))
    elif xml_validation.get("well_formed") and not xml_validation.get("issues"):
        checks.append(_row("xml_structure", PASSED, expected=1, checked=1,
                           evidence=["Generated XML parsed and passed schema checks."]))
    else:
        checks.append(_row("xml_structure", CRITICAL, expected=1, checked=1,
                           evidence=xml_validation.get("issues") or ["XML is not well formed."]))

    asset_count = asset_report.get("total_references") if isinstance(asset_report, dict) else None
    if asset_count is None:
        checks.append(_row("xml_assets", NOT_EXECUTED, evidence=["Asset validation produced no result."]))
    elif asset_count == 0:
        checks.append(_row("xml_assets", NOT_APPLICABLE, applicable=False,
                           evidence=["The XML contains no image references."]))
    elif asset_report.get("valid") and asset_report.get("resolved_references") == asset_count:
        checks.append(_row("xml_assets", PASSED, expected=asset_count, checked=asset_count,
                           evidence=["Every XML image reference resolves to a saved asset."]))
    else:
        checks.append(_row("xml_assets", CRITICAL, expected=asset_count,
                           checked=asset_report.get("resolved_references", 0),
                           evidence=asset_report.get("missing_figure_assets", []) +
                           asset_report.get("missing_equation_assets", []) + asset_report.get("invalid_paths", [])))

    if not isinstance(completeness, dict) or completeness.get("status") == "unavailable":
        checks.append(_row("xml_vs_extracted_content", NOT_EXECUTED,
                           evidence=["Content comparison did not execute."]))
    else:
        totals = completeness.get("totals", {})
        content_kinds = ("paragraph", "heading", "caption", "cell", "formula")
        expected = sum(totals.get(f"{kind}_expected", 0) for kind in content_kinds)
        represented = sum(totals.get(f"{kind}_represented", 0) for kind in content_kinds)
        text_issues = [issue for issue in completeness.get("issues", []) if issue.get("kind") in {
            "missing_paragraph", "missing_heading", "missing_caption", "missing_cell", "content_changed",
            "numerical_discrepancy", "unmatched_xml_content", "duplicate_paragraph", "reordered_content",
            "formula_text_changed", "missing_equation", "missing_figure", "missing_table",
            "table_cell_structure_changed"}]
        if text_issues:
            content_status = RECOVERABLE
        elif expected == 0:
            content_status = NOT_APPLICABLE
        else:
            content_status = PASSED
        checks.append(_row("xml_vs_extracted_content", content_status, applicable=expected > 0,
                           expected=expected, checked=represented,
                           evidence=text_issues[:50] or [{"scope": completeness.get("scope")}]))

        prose_expected = totals.get("paragraph_expected", 0) + totals.get("heading_expected", 0)
        prose_represented = totals.get("paragraph_represented", 0) + totals.get("heading_represented", 0)
        prose_issues = [issue for issue in completeness.get("issues", []) if issue.get("kind") in {
            "missing_paragraph", "missing_heading", "content_changed", "unmatched_xml_content",
            "duplicate_paragraph", "reordered_content"}]
        prose_status = (RECOVERABLE if prose_issues or prose_expected and prose_represented < prose_expected else
                        NOT_APPLICABLE if not prose_expected else PASSED)
        checks.append(_row("headings_and_paragraphs", prose_status, applicable=bool(prose_expected),
                           expected=prose_expected, checked=prose_represented,
                           evidence=prose_issues[:50] or [{"represented": prose_represented,
                                                          "expected": prose_expected}]))

        reading_expected = prose_expected
        order_issues = [issue for issue in completeness.get("issues", [])
                        if issue.get("kind") == "reordered_content"]
        recovery = source_order_recovery if isinstance(source_order_recovery, dict) else {}
        recovery_status = recovery.get("status")
        recovery_pages = recovery.get("pages", [])
        recovery_orders = [page for page in recovery_pages
                           if page.get("status") in {RECOVERABLE, CRITICAL}]
        recovery_warnings = [page for page in recovery_pages if page.get("status") == WARNING]
        reading_status = (RECOVERABLE if order_issues or recovery_orders else
                          NOT_EXECUTED if not recovery or recovery.get("status") == NOT_EXECUTED else
                          WARNING if recovery_warnings else
                          NOT_APPLICABLE if not reading_expected else PASSED)
        reading_evidence = (order_issues[:50] + recovery_orders[:50] or recovery_warnings[:50] or
                            [{"source_order": "Compared XML sequence with the original PDF native text layer",
                              "automatically_reconciled_pages": recovery.get("pages_reordered", [])}])
        checks.append(_row("reading_order", reading_status, applicable=bool(reading_expected),
                           expected=len(document.pages),
                           checked=(len(recovery.get("text_pages", [])) + len(recovery.get("scanned_pages", []))
                                    if recovery else 0),
                           evidence=reading_evidence))

    source_checks = source_review.get("checks", []) if isinstance(source_review, dict) else []
    source_failures = [row for row in source_checks if row.get("status") in FAILURE_STATUSES]
    recovery = source_order_recovery if isinstance(source_order_recovery, dict) else None
    if not isinstance(completeness, dict) or completeness.get("status") == "unavailable":
        source_status = NOT_EXECUTED
    elif any(row.get("status") == CRITICAL for row in source_failures):
        source_status = CRITICAL
    elif source_failures or recovery and recovery.get("status") in {RECOVERABLE, CRITICAL}:
        source_status = RECOVERABLE
    elif (not recovery or recovery.get("status") == NOT_EXECUTED or source_warnings):
        source_status = NOT_EXECUTED if not recovery or recovery.get("status") == NOT_EXECUTED else WARNING
    elif recovery.get("status") == WARNING:
        source_status = WARNING
    else:
        source_status = PASSED
    checks.append(_row("pdf_source_evidence", source_status, expected=max(1, len(document.pages)),
                       checked=(len(recovery.get("text_pages", [])) + len(recovery.get("scanned_pages", []))
                                if recovery and recovery.get("status") != NOT_EXECUTED else 0),
                       evidence=source_checks[:50] or list(source_warnings)[:50] or
                       ([{"basis": "The PDF native text layer was compared with extracted content.",
                          "source_order_recovery": recovery.get("status")}]
                        if recovery else
                        [{"basis": "No independent PDF text-layer evidence was available."}])))

    if not recovery:
        pdf_text_status = NOT_EXECUTED
    elif recovery.get("reviewed_by_user"):
        pdf_text_status = WARNING
    elif recovery.get("status") == NOT_EXECUTED:
        pdf_text_status = NOT_EXECUTED
    elif recovery.get("status") == CRITICAL:
        pdf_text_status = CRITICAL
    elif recovery.get("unresolved_pages"):
        pdf_text_status = RECOVERABLE
    elif not recovery.get("text_pages"):
        pdf_text_status = NOT_APPLICABLE
    elif recovery.get("scanned_pages"):
        pdf_text_status = WARNING
    else:
        pdf_text_status = PASSED
    checks.append(_row("pdf_native_text_content", pdf_text_status,
                       applicable=bool(recovery and recovery.get("text_pages")),
                       expected=len(document.pages), checked=len(recovery.get("text_pages", [])) if recovery else 0,
                       evidence=(recovery.get("pages", [])[:50] if recovery else
                                 ["Original PDF text-layer comparison was not executed."])))

    content_issues = completeness.get("issues", [])
    issue_kinds = Counter(issue.get("kind") for issue in content_issues)
    source_kinds = Counter(row.get("category") for row in source_failures)
    warning_kinds = Counter(row.get("kind", row.get("category")) for row in source_warnings)
    numeric_expected = completeness.get("totals", {}).get("numeric_expected", 0)
    numeric_findings = sum(issue_kinds[kind] for kind in ("numerical_discrepancy",)) + sum(
        count for kind, count in (source_kinds + warning_kinds).items() if "numeric" in (kind or ""))
    numeric_warning = sum(count for kind, count in warning_kinds.items() if "numeric" in str(kind or ""))
    numeric_status = (RECOVERABLE if numeric_findings else WARNING if numeric_warning else
                      NOT_APPLICABLE if not numeric_expected else PASSED)
    checks.append(_row("numerical_values", numeric_status, applicable=bool(numeric_expected or numeric_warning),
                       expected=numeric_expected, checked=numeric_expected if not numeric_findings else 0,
                       evidence=[row for row in [*source_checks, *source_warnings]
                                 if "numeric" in str(row.get("category", row.get("kind", "")))] or
                       [issue for issue in completeness.get("issues", []) if issue.get("kind") == "numerical_discrepancy"]))

    mathematics = completeness.get("mathematics", [])
    equation_findings = [row for row in source_failures
                         if "formula" in str(row.get("category", row.get("kind", ""))) or
                         "equation" in str(row.get("category", row.get("kind", "")))]
    equation_warnings = [row for row in source_warnings
                         if "formula" in str(row.get("category", row.get("kind", ""))) or
                         "equation" in str(row.get("category", row.get("kind", "")))]
    equation_expected = len(mathematics)
    xml_formula_count = xml_validation.get("formulas") if isinstance(xml_validation, dict) else None
    formula_count_mismatch = (xml_formula_count is not None and xml_formula_count != equation_expected)
    equation_status = (NOT_EXECUTED if xml_formula_count is None else CRITICAL if formula_count_mismatch else
                       RECOVERABLE if equation_findings else WARNING if equation_warnings else
                       NOT_APPLICABLE if not equation_expected else PASSED)
    equation_evidence = equation_findings[:50] or equation_warnings[:50] or mathematics[:50]
    if formula_count_mismatch:
        equation_evidence = [{"source_equations": equation_expected, "xml_equations": xml_formula_count}]
    checks.append(_row("mathematical_equations", equation_status, applicable=bool(equation_expected),
                       expected=equation_expected, checked=(xml_formula_count if xml_formula_count is not None else 0),
                       evidence=equation_evidence))

    totals = completeness.get("totals", {})
    for name, key in (("figures", "figures"), ("tables", "tables")):
        expected = totals.get(f"{key}_expected", 0)
        represented = totals.get(f"{key}_represented", 0)
        related = [issue for issue in completeness.get("issues", []) if key[:-1] in issue.get("kind", "")]
        status = (RECOVERABLE if related or expected and represented < expected else
                  NOT_APPLICABLE if not expected else PASSED)
        checks.append(_row(name, status, applicable=bool(expected), expected=expected, checked=represented,
                           evidence=related or [{"represented": represented, "expected": expected}]))

    caption_expected = totals.get("caption_expected", 0)
    caption_represented = totals.get("caption_represented", 0)
    caption_issues = [issue for issue in content_issues if issue.get("kind") == "missing_caption"]
    checks.append(_row("figure_and_table_captions",
                       RECOVERABLE if caption_issues or caption_expected and caption_represented < caption_expected else
                       NOT_APPLICABLE if not caption_expected else PASSED,
                       applicable=bool(caption_expected), expected=caption_expected, checked=caption_represented,
                       evidence=caption_issues or [{"represented": caption_represented,
                                                   "expected": caption_expected}]))

    def source_blocks(predicate):
        found = []

        def visit(block):
            if predicate(block):
                found.append(block)
            for child in block.children:
                visit(child)

        for page in document.pages:
            for block in page.blocks:
                visit(block)
        return found

    author_blocks = source_blocks(lambda block: block.kind in {"author", "byline", "affiliation"})
    author_values = [block.text for block in author_blocks if block.text.strip()]
    xml_text = norm_ws(" ".join(xml_root.itertext())) if xml_root is not None else ""
    xml_content_tokens = _source_content_tokens(xml_text)
    author_missing = ([value for value in author_values
                       if not _source_content_present(value, xml_content_tokens)]
                      if xml_root is not None else [])
    if xml_root is None:
        author_status = NOT_EXECUTED
    elif not author_values:
        author_status = NOT_APPLICABLE
    else:
        author_status = RECOVERABLE if author_missing else PASSED
    checks.append(_row("author_and_affiliation_content", author_status, applicable=bool(author_values),
                       expected=len(author_values), checked=len(author_values) - len(author_missing),
                       evidence=author_missing or author_values[:30] or
                       (["No author or affiliation content was found in the source IR or PDF metadata."]
                        if xml_root is not None else ["XML was unavailable."])))

    reference_blocks = source_blocks(lambda block: block.kind == "reference_entry" or block.tag == "reference")
    reference_values = [block.text for block in reference_blocks if block.text.strip()]
    reference_missing = ([value for value in reference_values
                          if not _source_content_present(value, xml_content_tokens)]
                         if xml_root is not None else [])
    if xml_root is None:
        reference_status = NOT_EXECUTED
    elif not reference_values:
        reference_status = NOT_APPLICABLE
    else:
        reference_status = RECOVERABLE if reference_missing else PASSED
    checks.append(_row("citations_and_references", reference_status,
                       applicable=bool(reference_values), expected=len(reference_values),
                       checked=len(reference_values) - len(reference_missing),
                       evidence=reference_missing or reference_values[:30] or
                       (["No citation or reference blocks were found in the source IR."]
                        if xml_root is not None else ["XML was unavailable."])))

    page_expected = len(document.pages)
    page_nodes = xml_validation.get("pages") if isinstance(xml_validation, dict) else None
    page_count_ok = page_nodes == page_expected if page_nodes is not None else None
    page_nodes_xml = xml_root.xpath(".//page") if xml_root is not None else []
    page_markers = [node.get("num") or node.get("n") for node in page_nodes_xml]
    expected_markers = [str(page.n) for page in document.pages]
    page_order_ok = page_markers == expected_markers if xml_root is not None else None
    if page_count_ok is None or page_order_ok is None:
        page_status = NOT_EXECUTED
    elif not page_count_ok or not page_order_ok:
        page_status = CRITICAL
    else:
        # Page structure is an independent check. Other source review findings
        # must not turn a correct page count and order into a page-order failure.
        page_status = PASSED
    checks.append(_row("page_count_and_order", page_status, expected=page_expected,
                       checked=page_nodes or 0,
                       evidence=[{"source_pages": page_expected, "xml_pages": page_nodes,
                                  "xml_page_order": page_markers,
                                  "expected_page_order": expected_markers}]))

    if xml_root is None:
        metadata_status = NOT_EXECUTED
        metadata_evidence = ["Page metadata could not be checked because the XML was unavailable."]
    else:
        markers = page_markers
        dimension_issues = []
        for node, page in zip(page_nodes_xml, document.pages):
            for key, expected_value in (("width", page.diag.get("source_width", page.width)),
                                        ("height", page.diag.get("source_height", page.height))):
                if node.get(key) is None:
                    continue
                try:
                    actual_value = float(node.get(key))
                    if not math.isfinite(actual_value) or abs(actual_value - expected_value) > .5:
                        dimension_issues.append({"page": page.n, "field": key,
                                                 "expected": expected_value, "actual": actual_value})
                except (TypeError, ValueError):
                    dimension_issues.append({"page": page.n, "field": key, "actual": node.get(key)})
        metadata_ok = markers == expected_markers and not dimension_issues
        metadata_status = PASSED if metadata_ok else CRITICAL
        metadata_evidence = ([{"page_numbers": markers, "expected": expected_markers,
                               "dimension_issues": dimension_issues}]
                             if not metadata_ok else
                             [{"pages": len(page_nodes_xml), "document_language": xml_root.get("lang"),
                               "page_languages": [node.get("lang") for node in page_nodes_xml]}])
    checks.append(_row("page_metadata", metadata_status, expected=page_expected,
                       checked=page_nodes or 0, evidence=metadata_evidence))

    if xml_root is None:
        bbox_status = NOT_EXECUTED
        bbox_expected = bbox_checked = 0
        bbox_evidence = ["Bounding box validation could not run because XML was unavailable."]
    else:
        bbox_nodes = [node for node in xml_root.iter() if any(node.get(key) is not None
                      for key in ("x0", "y0", "x1", "y1", "data-bbox"))]
        bbox_expected = len(bbox_nodes)
        invalid_boxes = []
        dimensions = {page.n: (page.diag.get("source_width", page.width),
                               page.diag.get("source_height", page.height)) for page in document.pages}
        for node in bbox_nodes:
            values = [node.get(key) for key in ("x0", "y0", "x1", "y1")]
            if values[0] is None and node.get("data-bbox"):
                values = node.get("data-bbox").split(",")
            try:
                x0, y0, x1, y1 = map(float, values)
                page_value = node.get("page") or node.xpath("string(ancestor::page[1]/@num | ancestor::page[1]/@n)")
                width, height = dimensions.get(int(page_value), (None, None)) if page_value else (None, None)
                valid = (all(math.isfinite(value) for value in (x0, y0, x1, y1)) and
                         0 <= x0 <= x1 and 0 <= y0 <= y1 and
                         (width is None or x1 <= width + .5) and (height is None or y1 <= height + .5))
            except (TypeError, ValueError):
                valid = False
            if not valid:
                invalid_boxes.append({"node": xml_root.getroottree().getpath(node), "values": values})
        bbox_checked = bbox_expected - len(invalid_boxes)
        if not bbox_nodes:
            bbox_status = NOT_APPLICABLE
            bbox_evidence = ["This XML profile does not emit source bounding boxes."]
        else:
            bbox_status = RECOVERABLE if invalid_boxes else PASSED
            bbox_evidence = invalid_boxes or [{"valid_bounding_boxes": bbox_checked}]
    checks.append(_row("bounding_boxes", bbox_status, applicable=bbox_expected > 0,
                       expected=bbox_expected, checked=bbox_checked, evidence=bbox_evidence))

    if not pptx_applicable:
        checks.append(_row("powerpoint_package", NOT_APPLICABLE, applicable=False,
                           evidence=["No source PowerPoint was submitted for this document."]))
    elif presentation is None:
        checks.append(_row("powerpoint_package", NOT_EXECUTED,
                           evidence=["PowerPoint correction was blocked before it ran." if source_checks else
                                     "PowerPoint validation did not produce a result."]))
    else:
        report = presentation.get("presentation_validation", {})
        report = report if isinstance(report, dict) else {}
        structure = report.get("structure", {})
        if structure.get("preserved") is True:
            status = PASSED
        elif structure.get("preserved") is False:
            status = CRITICAL
        else:
            status = PASSED if presentation.get("status") in {"updated", "unchanged"} else NOT_EXECUTED
        checks.append(_row("powerpoint_package", status, expected=presentation.get("slides", 0),
                           checked=presentation.get("slides", 0),
                           evidence=[structure] if structure else [{"deck_status": presentation.get("status")}]))
        records = presentation.get("records", [])
        correction_reviews = presentation.get("review", [])
        applied_corrections = presentation.get("applied", [])
        if not isinstance(correction_reviews, list):
            correction_reviews = [item for item in records if item.get("action") == "review"] if isinstance(records, list) else []
        if not isinstance(applied_corrections, list) and isinstance(records, list):
            applied_corrections = [item for item in records if item.get("action") == "applied"]
        applied_count = applied_corrections if isinstance(applied_corrections, int) else len(applied_corrections)
        if correction_reviews:
            checks.append(_row("powerpoint_source_corrections", WARNING, expected=applied_count + len(correction_reviews),
                               checked=applied_count, evidence=correction_reviews[:50]))
        elif applied_count:
            checks.append(_row("powerpoint_source_corrections", PASSED, expected=applied_count,
                               checked=applied_count, evidence=["All proposed source-backed corrections were applied."]))
        else:
            checks.append(_row("powerpoint_source_corrections", NOT_APPLICABLE, applicable=False,
                               evidence=["No presentation text changes were needed."]))
        visual_states = {"unconfirmed", "visual_check_pending", "no_visual_change_in_renderer",
                         "requires_visual_equation_check"}
        visual_review = [item for item in applied_corrections if isinstance(item, dict) and
                         item.get("render_verification") in visual_states] if isinstance(applied_corrections, list) else []
        if applied_count and not isinstance(applied_corrections, list):
            checks.append(_row("powerpoint_visual_verification", NOT_EXECUTED, expected=applied_count,
                               checked=0, evidence=["Correction-level visual verification records are unavailable."]))
        elif visual_review:
            checks.append(_row("powerpoint_visual_verification", WARNING, expected=applied_count,
                               checked=max(0, applied_count - len(visual_review)), evidence=visual_review[:50]))
        elif applied_count:
            checks.append(_row("powerpoint_visual_verification", PASSED, expected=applied_count,
                               checked=applied_count, evidence=["Saved PowerPoint changes passed the available visual verification."]))
        else:
            checks.append(_row("powerpoint_visual_verification", NOT_APPLICABLE, applicable=False,
                               evidence=["No saved PowerPoint changes require visual verification."]))

    status_counts = _summary(checks)
    if status_counts["critical_errors"] or status_counts["recoverable_errors"] or status_counts["not_executed"]:
        overall = "needs_source_review"
    elif status_counts["warnings"]:
        overall = "completed_with_warnings"
    else:
        overall = "passed"
    fallback_pages = []
    targeted_retry_pages = []
    for page in document.pages:
        if page.diag.get("source_recovery", {}).get("targeted"):
            targeted_retry_pages.append(page.n)
        ocr = page.diag.get("ocr", {})
        attempts = ocr.get("attempts", [])
        if (len(attempts) > 1 and ocr.get("status") == "accepted" and
                any(attempt.get("fallback_reason") for attempt in attempts)):
            fallback_pages.append({"page": page.n, "selected_engine": ocr.get("engine"),
                                   "attempts": [{"engine": attempt.get("engine"), "status": attempt.get("status")}
                                                for attempt in attempts]})
    verified_formulas = sum(item.get("verification") in {"two_pass_agreement", "full_page_ocr_and_region_crop",
                                                          "native_text", "source_reviewed"}
                            for item in mathematics)
    applied = presentation.get("applied", []) if isinstance(presentation, dict) else []
    applied_corrections = applied if isinstance(applied, int) else len(applied)
    failure_count = status_counts["critical_errors"] + status_counts["recoverable_errors"] + status_counts["not_executed"]
    return {"status": overall, "checks": checks, "summary": status_counts,
            "automatic_recovery": {"targeted_retry_pages": targeted_retry_pages,
                                   "native_reading_order_pages": (quality.get("source_order_recovery") or {}).get(
                                       "pages_reordered", []),
                                   "ocr_fallback_pages": fallback_pages,
                                   "verified_equations": verified_formulas,
                                   "powerpoint_corrections_applied": applied_corrections,
                                   "remaining_unresolved_checks": failure_count,
                                   "bounded_attempts": {"ocr_engines_per_page": 4,
                                                        "glm_retries_per_engine": "configured, capped at 2"}},
            "accuracy_claim": "Not measured; native PDF text is cross-checked when available, and XML is compared "
                             "with extracted PDF evidence. Scanned-page accuracy and visual fidelity still require "
                             "independent labelled or human verification."}
