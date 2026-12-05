import pymupdf

from layout.model import Block, Cell, DocIR, PageIR
from quality.source_validation import (NOT_APPLICABLE, NOT_EXECUTED, PASSED,
                                       RECOVERABLE, reconcile_native_reading_order,
                                       source_review_checks, validation_report)


def native_source_check():
    return {"status": PASSED, "text_pages": [1], "scanned_pages": [],
            "pages_reordered": [], "unresolved_pages": [],
            "pages": [{"page": 1, "status": PASSED}]}


def test_quality_gate_page_is_counted_as_a_source_check_even_without_issue_rows():
    document = DocIR("case", "source.pdf", pages=[
        PageIR(1, 595, 842, source="native", diag={"health": "healthy",
                                                   "review_reasons": ["Native reading order is unconfirmed."]})
    ])

    checks = source_review_checks(document, {}, {"items": [], "issues": []}, [1])

    assert len(checks) == 1
    assert checks[0]["category"] == "page_quality_gate"
    assert checks[0]["page"] == 1
    assert checks[0]["status"] == RECOVERABLE
    assert "Native reading order" in checks[0]["reason"]


def test_missing_validation_results_are_not_reported_as_passed():
    document = DocIR("case", "source.pdf", pages=[PageIR(1, 595, 842)])
    report = validation_report(document, None, {}, None, {"status": "unavailable"}, {},
                               {"checks": []}, presentation=None)
    statuses = {check["category"]: check["status"] for check in report["checks"]}

    assert report["status"] == "needs_source_review"
    assert statuses["xml_structure"] == NOT_EXECUTED
    assert statuses["xml_assets"] == NOT_EXECUTED
    assert statuses["xml_vs_extracted_content"] == NOT_EXECUTED
    assert statuses["pdf_source_evidence"] == NOT_EXECUTED
    assert statuses["powerpoint_package"] == NOT_EXECUTED
    assert report["accuracy_claim"].startswith("Not measured")


def test_zero_expected_content_with_unmatched_xml_is_a_failure_not_not_applicable():
    document = DocIR("case", "source.pdf", pages=[PageIR(1, 595, 842)])
    xml = b'<document lang="en"><page n="1"><p>Unexpected content</p></page></document>'
    report = validation_report(
        document, xml, {"well_formed": True, "issues": [], "pages": 1, "formulas": 0},
        {"valid": True, "total_references": 0, "resolved_references": 0},
        {"status": "review_required", "totals": {}, "issues": [
            {"kind": "unmatched_xml_content", "page": 1, "node": "/document/page/p"}],
         "source_review": [], "mathematics": []}, {}, {"checks": []}, pptx_applicable=False,
    )
    content = next(check for check in report["checks"] if check["category"] == "xml_vs_extracted_content")
    prose = next(check for check in report["checks"] if check["category"] == "headings_and_paragraphs")

    assert content["status"] == RECOVERABLE
    assert prose["status"] == RECOVERABLE
    assert report["status"] == "needs_source_review"


def test_absent_math_and_assets_are_not_applicable_and_clean_checks_pass():
    document = DocIR("case", "source.pdf", lang="en", pages=[
        PageIR(1, 595, 842, [Block("p", "The source text is preserved.")])
    ])
    xml = b'<document lang="en"><page n="1"><p>The source text is preserved.</p></page></document>'
    report = validation_report(
        document, xml, {"well_formed": True, "issues": [], "pages": 1, "formulas": 0},
        {"valid": True, "total_references": 0, "resolved_references": 0},
        {"status": "matched_extraction", "totals": {"paragraph_expected": 1,
                                                         "paragraph_represented": 1},
         "issues": [], "source_review": [], "mathematics": []},
        {}, {"checks": []}, presentation={"presentation_validation": {"structure": {"preserved": True}},
                                          "slides": 1}, source_order_recovery=native_source_check(),
    )
    checks = {check["category"]: check for check in report["checks"]}

    assert checks["xml_structure"]["status"] == PASSED
    assert checks["xml_assets"]["status"] == NOT_APPLICABLE
    assert checks["mathematical_equations"]["status"] == NOT_APPLICABLE
    assert checks["author_and_affiliation_content"]["status"] == NOT_APPLICABLE
    assert checks["citations_and_references"]["status"] == NOT_APPLICABLE
    assert checks["powerpoint_package"]["status"] == PASSED
    assert report["status"] == "passed"


def test_source_review_does_not_fail_a_correct_page_count_and_order():
    document = DocIR("case", "source.pdf", lang="en", pages=[
        PageIR(1, 595, 842, [Block("p", "Source paragraph")]),
    ])
    xml = b'<document lang="en"><page n="1"><p>Source paragraph</p></page></document>'
    review = {"checks": [{"category": "page_quality_gate", "status": RECOVERABLE,
                          "page": 1, "reason": "A separate source-text check needs review."}]}

    report = validation_report(
        document, xml, {"well_formed": True, "issues": [], "pages": 1, "formulas": 0},
        {"valid": True, "total_references": 0, "resolved_references": 0},
        {"status": "matched_extraction", "totals": {"paragraph_expected": 1,
                                                       "paragraph_represented": 1},
         "issues": [], "mathematics": []},
        {}, review, presentation={"presentation_validation": {"structure": {"preserved": True}},
                                 "slides": 1}, source_order_recovery=native_source_check(),
    )
    checks = {check["category"]: check for check in report["checks"]}

    assert checks["page_count_and_order"]["status"] == PASSED
    assert checks["pdf_source_evidence"]["status"] == RECOVERABLE
    assert report["status"] == "needs_source_review"


def test_authors_and_references_match_across_pdf_wraps_and_superscript_spacing():
    document = DocIR("case", "source.pdf", lang="en", pages=[PageIR(1, 595, 842, [
        Block("p", "Akbarov Davlatalia, Nuritdinov Jalolxona,∗", kind="byline"),
        Block("p", "aDepartment of Mathematics, Kokand University.", kind="affiliation"),
        Block("p", "A study of singular integral equations and their sta\u00ad\nbility.",
              kind="reference_entry"),
    ])])
    xml = (b'<document lang="en"><page n="1"><byline>Akbarov Davlatali a, '
           b'Nuritdinov Jalolxon a, *</byline><affiliation>a Department of Mathematics, '
           b'Kokand University.</affiliation><reference>A study of singular integral '
           b'equations and their stability.</reference></page></document>')
    report = validation_report(
        document, xml, {"well_formed": True, "issues": [], "pages": 1, "formulas": 0},
        {"valid": True, "total_references": 0, "resolved_references": 0},
        {"status": "matched_extraction", "totals": {"paragraph_expected": 3,
                                                       "paragraph_represented": 3},
         "issues": [], "mathematics": []}, {}, {"checks": []},
        presentation={"presentation_validation": {"structure": {"preserved": True}},
                      "slides": 1}, source_order_recovery=native_source_check(),
    )
    checks = {check["category"]: check for check in report["checks"]}

    assert checks["author_and_affiliation_content"]["status"] == PASSED
    assert checks["citations_and_references"]["status"] == PASSED


def test_source_name_match_requires_complete_xml_words():
    document = DocIR("case", "source.pdf", lang="en", pages=[PageIR(1, 595, 842, [
        Block("p", "Ann", kind="byline"),
    ])])
    report = validation_report(
        document, b'<document lang="en"><page n="1"><p>Annual report</p></page></document>',
        {"well_formed": True, "issues": [], "pages": 1, "formulas": 0},
        {"valid": True, "total_references": 0, "resolved_references": 0},
        {"status": "matched_extraction", "totals": {"paragraph_expected": 1,
                                                       "paragraph_represented": 1},
         "issues": [], "mathematics": []}, {}, {"checks": []},
        presentation={"presentation_validation": {"structure": {"preserved": True}}, "slides": 1},
        source_order_recovery=native_source_check(),
    )
    checks = {check["category"]: check for check in report["checks"]}

    assert checks["author_and_affiliation_content"]["status"] == RECOVERABLE


def test_formula_warning_is_noncritical_when_source_crop_is_available():
    document = DocIR("case", "source.pdf", pages=[
        PageIR(1, 595, 842, [Block("p", "x + y", kind="equation")])
    ])
    warning = {"kind": "unverified_formula_transcription", "page": 1}
    report = validation_report(
        document, b'<document lang="en"><page n="1"><p kind="equation">x + y</p></page></document>',
        {"well_formed": True, "issues": [], "pages": 1, "formulas": 1},
        {"valid": True, "total_references": 0, "resolved_references": 0},
        {"status": "review_required", "totals": {"formula_expected": 1}, "issues": [],
         "source_review": [], "mathematics": [{"page": 1, "verification": "review_required"}]},
        {}, {"checks": []}, [warning],
        presentation={"presentation_validation": {"structure": {"preserved": True}}, "slides": 1},
        source_order_recovery=native_source_check(),
    )
    equations = next(check for check in report["checks"] if check["category"] == "mathematical_equations")

    assert equations["status"] == "non_critical_warning"
    assert report["status"] == "completed_with_warnings"
    assert report["automatic_recovery"]["bounded_attempts"]["ocr_engines_per_page"] == 4


def test_native_pdf_text_order_recovers_layout_reordering(tmp_path):
    path = tmp_path / "source.pdf"
    with pymupdf.open() as source:
        page = source.new_page(width=400, height=400)
        page.insert_text((40, 50), "Left paragraph")
        page.insert_text((220, 50), "Right paragraph")
        page.insert_text((40, 110), "Station 18 kPa")
        source.save(path)
    document = DocIR("case", str(path), pages=[PageIR(1, 400, 400, [
        Block("p", "Left paragraph"),
        Block("table", cells=[Cell("Station", 0, 0), Cell("18 kPa", 0, 1)]),
        Block("p", "Right paragraph"),
    ])])

    report = reconcile_native_reading_order(document)

    assert [block.text or " ".join(cell.text for cell in block.cells) for block in document.pages[0].blocks] == [
        "Left paragraph", "Right paragraph", "Station 18 kPa"]
    assert report["status"] == PASSED
    assert report["pages_reordered"] == [1]


def test_native_pdf_validation_refreshes_stale_numeric_inventory(tmp_path):
    path = tmp_path / "numeric-source.pdf"
    with pymupdf.open() as source:
        page = source.new_page(width=400, height=400)
        page.insert_text((40, 50), "COVID-19 | 15")
        page.insert_text((40, 75), "starved")
        source.save(path)
    document = DocIR("numeric", str(path), "en", [PageIR(1, 400, 400, [
        Block("p", "COVID-19 | 15 starved", source="native"),
    ], source="native", diag={"native_numeric_inventory": {"-19": 1, "15s": 1}})])

    result = reconcile_native_reading_order(document)

    assert result["status"] == PASSED
    assert document.pages[0].diag["native_numeric_inventory"] == {"19": 1, "15": 1}


def test_native_pdf_text_missing_from_ir_is_recoverable(tmp_path):
    path = tmp_path / "source.pdf"
    with pymupdf.open() as source:
        page = source.new_page(width=400, height=400)
        page.insert_text((40, 50), "Source paragraph contains value 72")
        source.save(path)
    document = DocIR("case", str(path), pages=[PageIR(1, 400, 400, [
        Block("p", "Source paragraph contains value")
    ])])

    report = reconcile_native_reading_order(document)

    assert report["status"] == RECOVERABLE
    assert report["unresolved_pages"] == [1]
    assert "72" in report["pages"][0]["missing_source_tokens"]
def test_native_reflow_tolerates_japanese_line_wraps_without_relaxing_korean_words():
    from quality.source_validation import _reflow_tokens

    assert _reflow_tokens("デジタル\nツイン技術") == _reflow_tokens("デジタルツイン技術")
    assert _reflow_tokens("한국어 문장") != _reflow_tokens("한국어문장")
