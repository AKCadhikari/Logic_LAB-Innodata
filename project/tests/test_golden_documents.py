"""Regression tests driven by QA'd documents in ``tests/golden/<doc_id>/``.

See ``tests/golden/README.md``. A folder without the needed files is skipped,
so the suite passes on a checkout that holds no confidential documents.
"""
import json
import os
from pathlib import Path

import pytest

from compare_accuracy import compare_slides, compare_xml, slide_content

GOLDEN = Path(__file__).parent / "golden"
CASES = sorted(path for path in GOLDEN.iterdir() if path.is_dir()) if GOLDEN.exists() else []


def expected(folder: Path) -> dict:
    target = folder / "expected.json"
    return json.loads(target.read_text(encoding="utf-8")) if target.exists() else {}


def reference(folder: Path, suffix: str):
    return next(iter(sorted(folder.glob(f"*{suffix}"))), None)


@pytest.mark.parametrize("folder", CASES, ids=lambda path: path.name)
def test_repaired_deck_matches_the_qa_deck(folder, tmp_path):
    qa = reference(folder, ".pptx")
    deck = next(iter(sorted((folder / "input").glob("*.pptx"))), None) if (folder / "input").exists() else None
    pdf = next(iter(sorted((folder / "input").glob("*.pdf"))), None) if (folder / "input").exists() else None
    extraction = folder / "ir.json"
    if not (qa and deck and pdf and extraction.exists()):
        pytest.skip("needs a QA'd deck, input/*.pptx, input/*.pdf and ir.json")
    from config.settings import Settings
    from layout.model import ir_from_dict
    from powerpoint.amend import repair_presentation

    ir = ir_from_dict(json.loads(extraction.read_text(encoding="utf-8")))
    ir.path = str(pdf.resolve())
    target = tmp_path / "repaired.pptx"
    repair_presentation(ir, deck, target, Settings.load(None, default_schema_profile="sample"))
    report = compare_slides(slide_content(target), slide_content(qa))
    allowed = expected(folder).get("slides_with_differences", 0)
    assert report["slides_produced"] == report["slides_reference"]
    assert report["slides_with_differences"] <= allowed, json.dumps(report["slides"], ensure_ascii=False)[:3000]
    assert report["equations_matching"] == report["equations_reference"]


@pytest.mark.parametrize("folder", CASES, ids=lambda path: path.name)
def test_produced_outputs_match_the_qa_files(folder):
    produced = os.environ.get("DOCUSYNC_GOLDEN_OUTPUT")
    if not produced:
        pytest.skip("set DOCUSYNC_GOLDEN_OUTPUT to a folder of produced <doc_id>.pptx / <doc_id>.xml")
    produced = Path(produced)
    limits = expected(folder)
    checked = False
    deck, qa_deck = produced / f"{folder.name}.pptx", reference(folder, ".pptx")
    if deck.exists() and qa_deck:
        report = compare_slides(slide_content(deck), slide_content(qa_deck))
        assert report["slides_with_differences"] <= limits.get("slides_with_differences", 0)
        checked = True
    xml, qa_xml = produced / f"{folder.name}.xml", reference(folder, ".xml")
    if xml.exists() and qa_xml:
        assert compare_xml(xml, qa_xml)["word_match"] >= limits.get("xml_word_match", 0.95)
        checked = True
    if not checked:
        pytest.skip("no produced output for this document")
