from __future__ import annotations

import io
import json
from pathlib import Path
from zipfile import ZipFile

import pymupdf
from PIL import Image
from pptx import Presentation
import pytest

from config.settings import Settings
from ui.phase2_sync import (DestinationConfig, Phase2FolderWatcher, load_config,
                            ensure_phase2_directories, publish_outputs, publication_blockers)
from ui.workspace import Workspace
from xml_engine.assets import inspect_assets


def write_config(root: Path, output: Path, images: Path):
    root.mkdir(parents=True, exist_ok=True)
    (root / "config.json").write_text(json.dumps({"output_path": str(output), "images_path": str(images)}),
                                       encoding="utf-8")


def pair(folder: Path, stem: str, value: int):
    folder.mkdir(parents=True, exist_ok=True)
    with pymupdf.open() as document:
        page = document.new_page()
        page.insert_text((70, 80), f"Audited result {value} units.")
        document.save(folder / f"{stem}.pdf")
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    slide.shapes.add_textbox(100000, 100000, 5000000, 400000).text = f"Audited result {value} units."
    deck.save(folder / f"{stem}.pptx")
    return folder / f"{stem}.pdf", folder / f"{stem}.pptx"


def test_root_config_reloads_and_rejects_protected_destinations(tmp_path):
    root = tmp_path / "repo"
    first_output, first_images = root / "phase-2" / "output", root / "phase-2" / "Assets" / "images"
    write_config(root, first_output, first_images)
    first = load_config(root, check_writable=False)
    assert first.error == "" and first.output_path == first_output.resolve()

    second_output, second_images = tmp_path / "external-output", tmp_path / "external-images"
    write_config(root, second_output, second_images)
    second = load_config(root, check_writable=False)
    assert second.error == "" and second.output_path == second_output.resolve()
    assert second.sha256 != first.sha256

    write_config(root, root / "phase-1" / "output", second_images)
    assert "protected" in load_config(root, check_writable=False).error.casefold()
    write_config(root, root / "phase-2" / "output", root / "phase-2" / "input" / "images")
    assert "input" in load_config(root, check_writable=False).error.casefold()
    write_config(root, root / "pac-desk" / "output", second_images)
    assert "protected" in load_config(root, check_writable=False).error.casefold()
    write_config(root, root, second_images)
    assert "repository root" in load_config(root, check_writable=False).error.casefold()
    write_config(root, root / ".legacy-archive", second_images)
    assert "protected" in load_config(root, check_writable=False).error.casefold()
    write_config(root, root / "accuracy-review" / "phase-2", second_images)
    assert "internal accuracy-review" in load_config(root, check_writable=False).error.casefold()


def test_missing_config_uses_portable_defaults_and_startup_creates_directories(tmp_path):
    root = tmp_path / "repo"

    paths = ensure_phase2_directories(root)
    assert paths == {
        "input": (root / "phase-2" / "input").resolve(),
        "output": (root / "phase-2" / "output").resolve(),
        "images": (root / "phase-2" / "Assets" / "phase-2-images").resolve(),
    }
    assert all(path.is_dir() for path in paths.values())

    config = load_config(root)
    assert config.error == ""
    assert config.output_path == paths["output"]
    assert config.images_path == paths["images"]
    assert (root / "config.json").is_file() is False

    custom_output, custom_images = tmp_path / "custom-output", tmp_path / "custom-images"
    write_config(root, custom_output, custom_images)
    custom = load_config(root, check_writable=False)
    assert custom.output_path == custom_output.resolve()
    assert custom.images_path == custom_images.resolve()


def test_phase2_publisher_preserves_relative_assets_and_never_overwrites(tmp_path):
    root = tmp_path / "repo"
    output, images_root = tmp_path / "published", tmp_path / "images"
    write_config(root, output, images_root)
    config = load_config(root, check_writable=False)
    source = tmp_path / "internal" / "attempt-1"
    source.mkdir(parents=True)
    xml_name, deck_name = "report.xml", "report_repaired.pptx"
    image_name = "output_images/doc-001/chart.png"
    image_path = source / image_name
    image_path.parent.mkdir(parents=True)
    Image.new("RGB", (20, 12), "navy").save(image_path)
    (source / xml_name).write_text(
        '<document><figure><img src="output_images/doc-001/chart.png" type="figure"/></figure></document>',
        encoding="utf-8")
    deck = Presentation()
    deck.slides.add_slide(deck.slide_layouts[6])
    deck.save(source / deck_name)
    report = {"eligible": True, "review": [], "outputs": {
        "xml": {"filename": xml_name, "valid": True, "draft": False,
                "size_bytes": (source / xml_name).stat().st_size},
        "pptx": {"filename": deck_name, "valid": True,
                 "size_bytes": (source / deck_name).stat().st_size},
    }}

    first = publish_outputs(root, config, "doc-001", source, report)
    assert first["status"] == "published"
    assert {path.name for path in output.iterdir()} == {"report.xml", "report.pptx"}
    assert (images_root / "doc-001" / "chart.png").read_bytes() == image_path.read_bytes()
    delivered_xml = (output / "report.xml").read_bytes()
    assert b'../images/doc-001/chart.png' in delivered_xml
    assert inspect_assets(delivered_xml, output, allowed_roots=(images_root,))["valid"]
    again = publish_outputs(root, config, "doc-001", source, report)
    assert again["status"] == "unchanged"
    xml_target = output / "report.xml"
    xml_target.write_text("protected prior output", encoding="utf-8")
    conflict = publish_outputs(root, config, "doc-001", source, report)
    assert conflict["status"] == "conflict"
    assert xml_target.read_text(encoding="utf-8") == "protected prior output"


def test_publisher_replaces_only_verified_prior_delivery_and_archives_old_bytes(tmp_path):
    root = tmp_path / "repo"
    output, images_root = tmp_path / "published", tmp_path / "images"
    write_config(root, output, images_root)
    config = load_config(root, check_writable=False)
    first = tmp_path / "internal" / "attempt-1"
    second = tmp_path / "internal" / "attempt-2"
    first.mkdir(parents=True)
    second.mkdir(parents=True)
    xml_name, deck_name = "report.xml", "report_repaired.pptx"
    (first / xml_name).write_text("<document><p>first supported reading</p></document>", encoding="utf-8")
    (second / xml_name).write_text("<document><p>recovered supported reading</p></document>", encoding="utf-8")
    deck = Presentation()
    deck.slides.add_slide(deck.slide_layouts[6])
    deck.save(first / deck_name)
    (second / deck_name).write_bytes((first / deck_name).read_bytes())

    def report(source):
        return {"filename": "report.pdf", "eligible": True, "outputs": {
            "xml": {"filename": xml_name, "valid": True,
                    "size_bytes": (source / xml_name).stat().st_size},
            "pptx": {"filename": deck_name, "valid": True,
                     "size_bytes": (source / deck_name).stat().st_size},
        }}

    initial = publish_outputs(root, config, "doc-owned", first, report(first))
    assert initial["status"] == "published"
    old_xml = (output / "report.xml").read_bytes()
    old_hash = initial["xml_sha256"]
    replacement = publish_outputs(
        root, config, "doc-owned", second, report(second),
        replace_existing={str(output / "report.xml").casefold(): old_hash},
        recovery_dir=root / "accuracy-review" / "phase-2" / "doc-owned" / "recovery" / "prior-delivery",
    )
    assert replacement["status"] == "published"
    assert replacement["replaced_files"] == [str(output / "report.xml")]
    assert (output / "report.xml").read_bytes() != old_xml
    preserved = list((root / "accuracy-review" / "phase-2" / "doc-owned" / "recovery"
                      / "prior-delivery").glob("xml-*.previous"))
    assert len(preserved) == 1 and preserved[0].read_bytes() == old_xml
    assert preserved[0].with_name(preserved[0].name + ".json").is_file()

    third = tmp_path / "internal" / "attempt-3"
    third.mkdir(parents=True)
    (third / xml_name).write_text("<document><p>third reading</p></document>", encoding="utf-8")
    (third / deck_name).write_bytes((first / deck_name).read_bytes())
    protected_bytes = (output / "report.xml").read_bytes()
    refused = publish_outputs(
        root, config, "doc-owned", third, report(third),
        replace_existing={str(output / "report.xml").casefold(): "0" * 64},
        recovery_dir=root / "accuracy-review" / "phase-2" / "doc-owned" / "recovery" / "prior-delivery",
    )
    assert refused["status"] == "conflict"
    assert (output / "report.xml").read_bytes() == protected_bytes


def test_warning_only_review_is_revalidated_and_published_with_external_assets(tmp_path):
    root = tmp_path / "repo"
    output, images_root = tmp_path / "phase-2" / "output", tmp_path / "phase-2" / "Assets" / "phase-2-images"
    write_config(root, output, images_root)
    config = load_config(root, check_writable=False)
    source = tmp_path / "accuracy-review" / "phase-2" / "doc-001" / "job-7-case" / "drafts"
    image = source / "output_images" / "doc-001" / "chart.png"
    image.parent.mkdir(parents=True)
    Image.new("RGB", (20, 12), "darkgreen").save(image)
    xml_name, deck_name = "doc-001.xml", "doc-001_repaired.pptx"
    xml = source / xml_name
    xml.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<document lang="en"><page n="1"><p kind="body">Verified source text.</p>'
        '<figure><img src="output_images/doc-001/chart.png" type="figure" width="20" height="12"/>'
        '<figcaption>Chart</figcaption></figure></page></document>', encoding="utf-8")
    deck = Presentation()
    deck.slides.add_slide(deck.slide_layouts[6])
    deck.save(source / deck_name)
    report = {
        "filename": "Original Report.pdf", "status": "completed_with_warnings", "eligible": False,
        "xml_profile": "brief", "slides": 1,
        "validation": {"xml": {"pages": 1}, "pptx": {"slides": 1}},
        "source_validation": {
            "status": "completed_with_warnings",
            "summary": {"warnings": 1, "recoverable_errors": 0, "critical_errors": 0, "not_executed": 0},
            "checks": [
                {"category": "xml_structure", "status": "passed"},
                {"category": "powerpoint_source_corrections", "status": "non_critical_warning"},
            ],
        },
        "presentation_validation": {
            "structure": {"preserved": True, "unexpected_changes": []},
            "render": {"status": "completed", "visible_mismatches": []},
            "visible_write_back_failures": 0,
        },
        "review": [{"action": "review", "validation_status": "unresolved"}],
        "outputs": {
            "xml": {"filename": xml_name, "valid": True, "draft": True, "size_bytes": xml.stat().st_size},
            "pptx": {"filename": deck_name, "valid": True,
                     "size_bytes": (source / deck_name).stat().st_size},
        },
    }
    assert publication_blockers(report) == []
    result = publish_outputs(root, config, "doc-001", source, report)
    assert result["status"] == "published", result
    assert result["delivery_status"] == "delivered_review_required"
    assert result["accuracy_review_required"] is True
    assert (output / "Original Report.xml").is_file()
    assert (output / "Original Report.pptx").read_bytes() == (source / deck_name).read_bytes()
    assert (images_root / "doc-001" / "chart.png").read_bytes() == image.read_bytes()
    final_xml = (output / "Original Report.xml").read_bytes()
    assert b'../Assets/phase-2-images/doc-001/chart.png' in final_xml
    resolved = inspect_assets(final_xml, output, allowed_roots=(images_root,))
    assert resolved["valid"] and resolved["resolved_references"] == 1


def test_recoverable_source_findings_remain_review_findings(tmp_path):
    report = {
        "status": "completed_with_warnings",
        "source_validation": {
            "status": "needs_source_review",
            "summary": {"recoverable_errors": 1, "critical_errors": 0, "not_executed": 0},
            "checks": [{"category": "pdf_native_text_content", "status": "recoverable_error"}],
        },
        "outputs": {"xml": {"valid": True}, "pptx": {"valid": True}},
    }
    assert publication_blockers(report)


def test_recoverable_accuracy_findings_do_not_block_structurally_valid_delivery(tmp_path):
    root = tmp_path / "repo"
    output, images_root = tmp_path / "phase-2" / "output", tmp_path / "phase-2" / "Assets" / "phase-2-images"
    write_config(root, output, images_root)
    config = load_config(root, check_writable=False)
    source = tmp_path / "accuracy-review" / "phase-2" / "doc-review" / "job-12" / "drafts"
    image = source / "output_images" / "doc-review" / "chart.png"
    image.parent.mkdir(parents=True)
    Image.new("RGB", (20, 12), "forestgreen").save(image)
    xml_name, deck_name = "doc-review.xml", "doc-review_repaired.pptx"
    (source / xml_name).write_text(
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<document lang="en"><page n="1"><p kind="body">Supported text.</p>'
        '<figure><img src="output_images/doc-review/chart.png" type="figure" width="20" height="12"/>'
        '<figcaption>Chart</figcaption></figure></page></document>',
        encoding="utf-8")
    deck = Presentation()
    deck.slides.add_slide(deck.slide_layouts[6])
    deck.save(source / deck_name)
    report = {
        "filename": "doc-review.pdf", "status": "completed_with_warnings", "eligible": False,
        "xml_profile": "brief", "slides": 1, "validation": {"xml": {"pages": 1}, "pptx": {"slides": 1}},
        "source_validation": {
            "status": "needs_source_review",
            "summary": {"recoverable_errors": 1, "critical_errors": 0, "not_executed": 0},
            "checks": [{"category": "pdf_native_text_content", "status": "recoverable_error"}],
        },
        "review": [{"action": "review", "validation_status": "unresolved", "page": 1}],
        "outputs": {
            "xml": {"filename": xml_name, "valid": True, "draft": True,
                    "size_bytes": (source / xml_name).stat().st_size},
            "pptx": {"filename": deck_name, "valid": True,
                     "size_bytes": (source / deck_name).stat().st_size},
        },
    }
    result = publish_outputs(root, config, "doc-review", source, report)
    assert result["status"] == "published", result
    assert result["delivery_status"] == "delivered_review_required"
    assert (output / "doc-review.xml").is_file()
    assert (output / "doc-review.pptx").is_file()
    assert result["review_case"]["status"] == "archived"


def test_malformed_xml_is_not_published_even_when_marked_valid(tmp_path):
    root = tmp_path / "repo"
    output, images_root = tmp_path / "phase-2" / "output", tmp_path / "phase-2" / "Assets" / "phase-2-images"
    write_config(root, output, images_root)
    config = load_config(root, check_writable=False)
    source = tmp_path / "drafts"
    source.mkdir()
    xml_name, deck_name = "broken.xml", "broken.pptx"
    (source / xml_name).write_text("<document><page>", encoding="utf-8")
    deck = Presentation()
    deck.slides.add_slide(deck.slide_layouts[6])
    deck.save(source / deck_name)
    report = {"filename": "broken.pdf", "status": "completed", "xml_profile": "brief", "slides": 1,
              "validation": {"xml": {"pages": 1}},
              "outputs": {"xml": {"filename": xml_name, "valid": True},
                          "pptx": {"filename": deck_name, "valid": True}}}
    result = publish_outputs(root, config, "broken", source, report)
    assert result["status"] == "invalid"
    assert not (output / "broken.xml").exists()


def test_startup_reconciliation_delivers_warning_only_saved_case_without_ai_rerun(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    output = root / "phase-2" / "output"
    images = root / "phase-2" / "Assets" / "phase-2-images"
    write_config(root, output, images)
    pdf, original_deck = pair(tmp_path / "inputs", "source", 608)
    workspace = Workspace(tmp_path / "storage", Settings(ocr_enabled=False, doclayout_enabled=False,
                                                          docling_enabled=False, ollama_enabled=False),
                          root / "phase-1" / "output", phase2_root=root)
    try:
        with pdf.open("rb") as pdf_stream, original_deck.open("rb") as deck_stream:
            document_id = workspace.upload(
                pdf.name, pdf_stream, None, "browser-owner", phase="2", defer=True,
                presentation=(original_deck.name, deck_stream))
        with workspace.db() as db:
            job = db.execute("SELECT id FROM jobs WHERE document_id=?", (document_id,)).fetchone()
        job_id = job["id"]

        case = root / "accuracy-review" / "phase-2" / document_id / f"job-{job_id}-saved"
        drafts, validation = case / "drafts", case / "validation"
        image = drafts / "output_images" / document_id / "chart.png"
        image.parent.mkdir(parents=True)
        validation.mkdir(parents=True)
        Image.new("RGB", (20, 12), "forestgreen").save(image)
        xml_name, deck_name = f"{document_id}.xml", f"{document_id}_repaired.pptx"
        xml = drafts / xml_name
        xml.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>'
            f'<document lang="en"><page n="1"><p kind="body">Verified source {document_id}.</p>'
            f'<figure><img src="output_images/{document_id}/chart.png" type="figure" width="20" height="12"/>'
            '<figcaption>Chart</figcaption></figure></page></document>', encoding="utf-8")
        repaired = Presentation()
        repaired.slides.add_slide(repaired.slide_layouts[6])
        repaired.save(drafts / deck_name)
        report = {
            "job_id": job_id, "document_id": document_id, "phase": "2", "filename": pdf.name,
            "status": "completed_with_warnings", "eligible": False, "xml_profile": "brief", "slides": 1,
            "validation": {"xml": {"pages": 1}, "pptx": {"slides": 1}},
            "source_validation": {
                "status": "completed_with_warnings",
                "summary": {"warnings": 1, "recoverable_errors": 0, "critical_errors": 0, "not_executed": 0},
                "checks": [{"category": "powerpoint_source_corrections", "status": "non_critical_warning"}],
            },
            "presentation_validation": {
                "structure": {"preserved": True, "unexpected_changes": []},
                "render": {"status": "completed", "visible_mismatches": []},
                "visible_write_back_failures": 0,
            },
            "review": [{"action": "review", "validation_status": "unresolved"}],
            "outputs": {
                "xml": {"filename": xml_name, "valid": True, "draft": True, "size_bytes": xml.stat().st_size},
                "pptx": {"filename": deck_name, "valid": True,
                         "size_bytes": (drafts / deck_name).stat().st_size},
            },
        }
        (validation / "processing_report.json").write_text(json.dumps(report), encoding="utf-8")
        case_manifest = {"document_id": document_id, "phase": "2", "job_id": job_id, "internal_only": True}
        (case / "case.json").write_text(json.dumps(case_manifest), encoding="utf-8")
        initial = {
            "ok": True,
            "submission_export": {"output_folder": str(tmp_path / "missing-saved-output"),
                                  "publication": {"status": "review_required"}},
            "final_export": {"status": "completed_with_warnings", "draft_output": True,
                             "correction_review_required": True},
        }
        with workspace.db() as db:
            db.execute("UPDATE jobs SET status='review',finished='2026-12-04T00:00:00+00:00',result=? WHERE id=?",
                       (json.dumps(initial), job_id))

        events = workspace.reconcile_existing_phase2(notify=False)
        delivered = next(item for item in events if item.get("document_id") == document_id)
        assert delivered["status"] == "published"
        assert (output / "source.xml").is_file() and (output / "source.pptx").is_file()
        assert (images / document_id / "chart.png").read_bytes() == image.read_bytes()
        final_assets = inspect_assets((output / "source.xml").read_bytes(), output, allowed_roots=(images,))
        assert final_assets["valid"] and final_assets["resolved_references"] == 1
        with workspace.db() as db:
            saved = db.execute("SELECT status,result FROM jobs WHERE id=?", (job_id,)).fetchone()
        result = json.loads(saved["result"])
        assert saved["status"] == "review"
        assert result["submission_export"]["publication"]["status"] == "published"
        assert result["final_export"]["draft_output"] is False
        assert result["final_export"]["source_review_required"] is True
        assert result["final_export"]["correction_review_required"] is True
    finally:
        workspace.worker.shutdown(wait=True)


def test_final_publication_selects_best_of_three_attempts(tmp_path, monkeypatch):
    from ui import workspace as workspace_module

    root = tmp_path / "repo"
    write_config(root, root / "phase-2" / "output", root / "phase-2" / "Assets" / "phase-2-images")
    ws = Workspace(tmp_path / "storage", Settings(ocr_enabled=False, doclayout_enabled=False,
                                                    docling_enabled=False, ollama_enabled=False),
                   root / "phase-1" / "output", phase2_root=root)
    try:
        document_id = "three-rounds"
        with ws.db() as db:
            db.execute("INSERT INTO documents(id,filename,created,owner,phase,source_pptx) VALUES (?,?,?,?,?,?)",
                       (document_id, "three-rounds.pdf", "2026-12-05", "browser-owner", "2", "three-rounds.pptx"))
            jobs = []
            for round_number, findings in enumerate((2, 0, 1), 1):
                folder = tmp_path / f"attempt-{round_number}"
                folder.mkdir()
                report = {"status": "completed", "outputs": {"xml": {"valid": True}, "pptx": {"valid": True}},
                          "source_validation": {"summary": {"critical_errors": 0,
                                                           "recoverable_errors": findings, "not_executed": 0}}}
                (folder / "processing_report.json").write_text(json.dumps(report), encoding="utf-8")
                result = {"phase2_provisional_status": "review", "submission_export": {
                    "output_folder": str(folder), "outputs": report["outputs"]}, "final_export": {}}
                cursor = db.execute("INSERT INTO jobs(document_id,status,created,settings,result) VALUES (?,?,?,?,?)",
                                    (document_id, "finalizing" if round_number == 3 else "review",
                                     "2026-12-05", "{}", json.dumps(result)))
                jobs.append(cursor.lastrowid)
        published = []

        def publish(_root, _config, _id, folder, _report, **_options):
            published.append(folder)
            return {"status": "published", "accuracy_review_required": True}

        monkeypatch.setattr(workspace_module, "publish_phase2_outputs", publish)
        result = ws.finalize_phase2_document(document_id)
        assert result["status"] == "published"
        assert published == [tmp_path / "attempt-2"]
        with ws.db() as db:
            saved = db.execute("SELECT status,result FROM jobs WHERE id=?", (jobs[-1],)).fetchone()
        final = json.loads(saved["result"])
        assert saved["status"] == "review"
        assert final["submission_export"]["selected_job_id"] == jobs[1]
        assert final["final_export"]["archive_ready"]

        with ws.db() as db:
            db.execute("INSERT INTO phase2_cleared_documents(document_id,cleared_at) VALUES (?,?)",
                       (document_id, "2026-12-05"))
        assert ws.reconcile_existing_phase2(notify=False) == []
        assert ws.finalize_phase2_document(document_id)["status"] == "not_ready"
        assert len(published) == 1
    finally:
        ws.worker.shutdown(wait=True)


def test_watcher_retries_transient_phase2_publication_automatically(tmp_path):
    root = tmp_path / "repo"
    phase2_output = root / "phase-2" / "output"
    phase2_images = root / "phase-2" / "Assets" / "phase-2-images"
    write_config(root, phase2_output, phase2_images)
    config = load_config(root, check_writable=False)
    pdf, deck = pair(tmp_path / "source", "transient", 412)
    workspace = Workspace(tmp_path / "storage", Settings(ocr_enabled=False, doclayout_enabled=False,
                                                          docling_enabled=False, ollama_enabled=False),
                          root / "phase-1" / "output", phase2_root=root)
    try:
        with pdf.open("rb") as pdf_stream, deck.open("rb") as deck_stream:
            document_id = workspace.upload(pdf.name, pdf_stream, None, "browser-owner", phase="2",
                                           defer=True, presentation=(deck.name, deck_stream))
        source = workspace.root / document_id / "1" / "output"
        source.mkdir(parents=True)
        xml_name, deck_name = f"{document_id}.xml", f"{document_id}_repaired.pptx"
        xml = source / xml_name
        xml.write_text("<document><body><p>Verified</p></body></document>", encoding="utf-8")
        output_deck = Presentation()
        output_deck.slides.add_slide(output_deck.slide_layouts[6])
        output_deck.save(source / deck_name)
        report = {"eligible": True, "review": [], "outputs": {
            "xml": {"filename": xml_name, "valid": True, "draft": False, "size_bytes": xml.stat().st_size},
            "pptx": {"filename": deck_name, "valid": True, "draft": False,
                     "size_bytes": (source / deck_name).stat().st_size},
        }}
        (source / "processing_report.json").write_text(json.dumps(report), encoding="utf-8")
        unavailable = DestinationConfig(None, None, config.sha256, "temporary destination failure")
        failed = publish_outputs(root, unavailable, document_id, source, report)
        assert failed["status"] == "unavailable"
        with workspace.db() as db:
            db.execute("UPDATE jobs SET status='completed',result=? WHERE document_id=?",
                       (json.dumps({"submission_export": {"output_folder": str(source),
                                                            "publication": failed},
                                    "final_export": {"draft_output": False,
                                                     "correction_review_required": False}}), document_id))

        watcher = Phase2FolderWatcher(workspace)
        watcher.scan_once()
        published_xml = phase2_output / xml_name
        published_deck = phase2_output / f"{document_id}.pptx"
        assert published_xml.read_bytes() == xml.read_bytes()
        assert published_deck.read_bytes() == (source / deck_name).read_bytes()
        with workspace.db() as db:
            saved = json.loads(db.execute("SELECT result FROM jobs WHERE document_id=?", (document_id,)).fetchone()[0])
        assert saved["submission_export"]["publication"]["status"] == "published"
        assert "publication_retry" not in saved
        hashes = (published_xml.read_bytes(), published_deck.read_bytes())
        watcher.scan_once()
        assert (published_xml.read_bytes(), published_deck.read_bytes()) == hashes
    finally:
        workspace.worker.shutdown()


def test_review_required_phase2_outputs_are_archived_outside_submission_tree(tmp_path):
    root = tmp_path / "repo"
    output = root / "phase-2" / "output"
    images_root = root / "phase-2" / "Assets" / "phase-2-images"
    input_folder = root / "phase-2" / "input" / "doc-review-1"
    input_folder.mkdir(parents=True)
    output.mkdir(parents=True)
    images_root.mkdir(parents=True)
    write_config(root, output, images_root)
    config = DestinationConfig(None, None, "", "unavailable configuration")

    pdf, original_deck = pair(input_folder, "source", 314)
    source = root / "storage" / "doc-review-1" / "259" / "output"
    image_rel = "output_images/doc-review-1/figure.png"
    image_path = source / image_rel
    image_path.parent.mkdir(parents=True)
    Image.new("RGB", (20, 12), "navy").save(image_path)
    xml_name, deck_name = "doc-review-1.xml", "doc-review-1_repaired.pptx"
    (source / xml_name).write_text(
        '<document><figure><img src="output_images/doc-review-1/figure.png" type="figure"/></figure></document>',
        encoding="utf-8")
    deck = Presentation()
    deck.slides.add_slide(deck.slide_layouts[6])
    deck.save(source / deck_name)
    report = {"id": "attempt-259", "job_id": 259, "eligible": False,
              "review": [{"reason": "Source comparison requires review."}],
              "outputs": {
                  "xml": {"filename": xml_name, "valid": True, "draft": True,
                          "size_bytes": (source / xml_name).stat().st_size},
                  "pptx": {"filename": deck_name, "valid": True,
                           "size_bytes": (source / deck_name).stat().st_size},
              }}
    (source / "processing_report.json").write_text(json.dumps(report), encoding="utf-8")
    reports = source / "reports"
    reports.mkdir()
    (reports / "source_validation_report.json").write_text('{"status":"needs_source_review"}', encoding="utf-8")

    result = publish_outputs(root, config, "doc-review-1", source, report)
    assert result["status"] == "unavailable"
    assert result["review_case"]["status"] == "archived", result["review_case"]
    case = Path(result["review_case"]["path"])
    assert case.is_relative_to(root / "accuracy-review" / "phase-2")
    assert (case / "drafts" / xml_name).is_file()
    assert (case / "drafts" / deck_name).is_file()
    assert (case / "drafts" / image_rel).read_bytes() == image_path.read_bytes()
    assert (case / "source-evidence" / pdf.name).read_bytes() == pdf.read_bytes()
    assert (case / "source-evidence" / original_deck.name).read_bytes() == original_deck.read_bytes()
    assert (case / "validation" / "reports" / "source_validation_report.json").is_file()
    assert json.loads((case / "case.json").read_text(encoding="utf-8"))["internal_only"] is True
    assert not (root / "phase-2" / "review").exists()
    assert list(output.iterdir()) == []
    assert list(images_root.iterdir()) == []

    repeated = publish_outputs(root, config, "doc-review-1", source, report)
    assert repeated["review_case"]["path"] == result["review_case"]["path"]
    assert original_deck.is_file()


def test_local_folder_import_uses_existing_queue_and_deduplicates_without_processing(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    phase2_input = root / "phase-2" / "input"
    output, images = root / "phase-2" / "output", root / "phase-2" / "Assets" / "phase-2-images"
    write_config(root, output, images)
    phase2_input.mkdir(parents=True)
    workspace = Workspace(tmp_path / "storage", Settings(ocr_enabled=False, doclayout_enabled=False,
                                                          docling_enabled=False, ollama_enabled=False),
                          tmp_path / "app" / "phase-1" / "output", phase2_root=root)
    queued = []
    monkeypatch.setattr(workspace, "_submit", lambda document_id, job, **kwargs: queued.append(document_id) or True)
    try:
        folder_a = phase2_input / "doc-local-a"
        pdf_a, deck_a = pair(folder_a, "source-a", 260)
        event_a = workspace.import_phase2_folder(folder_a, pdf_a, deck_a)
        assert event_a["status"] == "queued" and queued == ["doc-local-a"]
        with workspace.db() as db:
            saved = json.loads(db.execute("SELECT settings FROM jobs").fetchone()[0])
        first_hash = saved["phase2_config_sha256"]
        assert saved["phase2_output_path"] == str(output.resolve())

        custom_output, custom_images = tmp_path / "custom-output", tmp_path / "custom-images"
        write_config(root, custom_output, custom_images)
        folder_b = phase2_input / "doc-local-b"
        pdf_b, deck_b = pair(folder_b, "source-b", 280)
        event_b = workspace.import_phase2_folder(folder_b, pdf_b, deck_b)
        assert event_b["status"] == "queued" and queued == ["doc-local-a", "doc-local-b"]
        with workspace.db() as db:
            saved = json.loads(db.execute("SELECT settings FROM jobs ORDER BY id DESC LIMIT 1").fetchone()[0])
        assert saved["phase2_output_path"] == str(custom_output.resolve())
        assert saved["phase2_config_sha256"] != first_hash
        duplicate = workspace.import_phase2_folder(folder_b, pdf_b, deck_b)
        assert duplicate["status"] == "already_registered"
        assert queued == ["doc-local-a", "doc-local-b"]
        saved_pdf, saved_deck = workspace.source("doc-local-b").read_bytes(), workspace.paired_source("doc-local-b").read_bytes()

        duplicate_folder = phase2_input / "doc-local-c"
        duplicate_folder.mkdir()
        duplicate_pdf, duplicate_deck = duplicate_folder / "renamed.pdf", duplicate_folder / "renamed.pptx"
        duplicate_pdf.write_bytes(pdf_b.read_bytes())
        duplicate_deck.write_bytes(deck_b.read_bytes())
        duplicate_pair = workspace.import_phase2_folder(duplicate_folder, duplicate_pdf, duplicate_deck)
        assert duplicate_pair["status"] == "duplicate_pair"
        assert queued == ["doc-local-a", "doc-local-b"]

        changed_pdf, changed_deck = pair(folder_b, "revised", 281)
        changed = workspace.import_phase2_folder(folder_b, changed_pdf, changed_deck)
        assert changed["status"] == "conflict"
        assert workspace.source("doc-local-b").read_bytes() == saved_pdf
        assert workspace.paired_source("doc-local-b").read_bytes() == saved_deck
        assert queued == ["doc-local-a", "doc-local-b"]
        rows = workspace.documents("any-local-browser")
        assert {item["id"] for item in rows} == {"doc-local-a", "doc-local-b"}
        assert {item["phase"] for item in rows} == {"2"}
    finally:
        workspace.worker.shutdown()


def test_phase2_content_dedup_is_phase_scoped_and_owner_safe(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    workspace = Workspace(tmp_path / "storage", Settings(ocr_enabled=False, doclayout_enabled=False,
                                                          docling_enabled=False, ollama_enabled=False),
                          tmp_path / "app" / "phase-1" / "output", phase2_root=root)
    source_folder = tmp_path / "pair"
    pdf, deck = pair(source_folder, "original", 260)
    pdf_bytes, deck_bytes = pdf.read_bytes(), deck.read_bytes()
    try:
        phase1_id = workspace.upload("original.pdf", io.BytesIO(pdf_bytes), None, "owner-a", phase="1",
                                      defer=True, presentation=("original.pptx", io.BytesIO(deck_bytes)))
        phase2_id = workspace.upload("renamed.pdf", io.BytesIO(pdf_bytes), None, "owner-a", phase="2",
                                      defer=True, presentation=("renamed.pptx", io.BytesIO(deck_bytes)))
        assert phase1_id != phase2_id
        assert workspace.upload("renamed.pdf", io.BytesIO(pdf_bytes), None, "owner-a", phase="2",
                                defer=True, presentation=("renamed.pptx", io.BytesIO(deck_bytes))) == phase2_id
        from ui.workspace import Phase2DuplicateSubmission
        with pytest.raises(Phase2DuplicateSubmission):
            workspace.upload("renamed.pdf", io.BytesIO(pdf_bytes), None, "owner-b", phase="2",
                              defer=True, presentation=("renamed.pptx", io.BytesIO(deck_bytes)))
        with workspace.db() as db:
            assert db.execute("SELECT COUNT(*) FROM documents WHERE phase='2'").fetchone()[0] == 1
            assert db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 2
    finally:
        workspace.worker.shutdown()


def test_folder_watcher_waits_for_stability_and_reports_ambiguous_pairs(tmp_path):
    root = tmp_path / "repo"
    input_root = root / "phase-2" / "input"

    class FakeWorkspace:
        phase2_root = root

        def __init__(self):
            self.calls = []

        def import_phase2_folder(self, folder, pdf, deck):
            self.calls.append((folder.name, pdf.name, deck.name))
            return {"status": "queued", "document_id": folder.name}

    fake = FakeWorkspace()
    watcher = Phase2FolderWatcher(fake, interval=0.01, stable_scans=2)
    folder = input_root / "stable-pair"
    folder.mkdir(parents=True)
    (folder / "original scan.pdf").write_bytes(b"%PDF-stable")
    (folder / "corrected slides.pptx").write_bytes(b"PK-stable")
    (folder / "._original scan.pdf").write_bytes(b"AppleDouble metadata")
    (folder / "~$corrected slides.pptx").write_bytes(b"temporary Office lock")
    (folder / "copy.pdf.tmp").write_bytes(b"temporary copy")
    watcher.scan_once()
    assert fake.calls == []
    watcher.scan_once()
    assert fake.calls == [("stable-pair", "original scan.pdf", "corrected slides.pptx")]
    watcher.scan_once()
    assert len(fake.calls) == 1

    ambiguous = input_root / "ambiguous-pair"
    ambiguous.mkdir()
    (ambiguous / "one.pdf").write_bytes(b"%PDF-one")
    (ambiguous / "two.pdf").write_bytes(b"%PDF-two")
    (ambiguous / "one.pptx").write_bytes(b"PK-one")
    for _ in range(5):
        watcher.scan_once()
    assert any(event.get("folder") == "ambiguous-pair" and event["status"] == "ambiguous"
               for event in watcher.events), watcher.events


def test_folder_watcher_reports_metadata_only_folder_without_queueing(tmp_path):
    root = tmp_path / "repo"
    input_root = root / "phase-2" / "input"

    class FakeWorkspace:
        phase2_root = root

        def __init__(self):
            self.calls = []

        def import_phase2_folder(self, folder, pdf, deck):
            self.calls.append((folder.name, pdf.name, deck.name))
            return {"status": "queued", "document_id": folder.name}

    fake = FakeWorkspace()
    watcher = Phase2FolderWatcher(fake, interval=0.01, stable_scans=2)
    folder = input_root / "PL202611161"
    folder.mkdir(parents=True)
    (folder / "._PL202611161.pdf").write_bytes(b"AppleDouble metadata")
    (folder / "._PL202611161.pptx").write_bytes(b"AppleDouble metadata")
    (folder / "partial.pptx.tmp").write_bytes(b"temporary copy")
    for _ in range(5):
        watcher.scan_once()
    event = next(event for event in watcher.events if event.get("folder") == folder.name)
    assert event["status"] == "missing_pair"
    assert "No genuine PDF or PowerPoint" in event["error"]
    assert "Ignored 3" in event["error"]
    assert fake.calls == []


def test_phase2_import_reports_invalid_file_signature_without_queueing(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    workspace = Workspace(tmp_path / "storage", Settings(ocr_enabled=False, doclayout_enabled=False,
                                                          docling_enabled=False, ollama_enabled=False),
                          tmp_path / "app" / "phase-1" / "output", phase2_root=root)
    try:
        folder = root / "phase-2" / "input" / "broken-pair"
        folder.mkdir(parents=True)
        pdf = folder / "Report.pdf"
        pdf.write_bytes(b"not a PDF")
        deck_path = folder / "Slides.pptx"
        deck = Presentation()
        deck.slides.add_slide(deck.slide_layouts[6])
        deck.save(deck_path)
        queued = []
        monkeypatch.setattr(workspace, "_submit", lambda *args, **kwargs: queued.append(args) or True)
        event = workspace.import_phase2_folder(folder, pdf, deck_path)
        assert event["status"] == "invalid"
        assert "Report.pdf" in event["error"] and "%PDF-" in event["error"]
        assert queued == []
        with workspace.db() as db:
            assert db.execute("SELECT count(*) FROM documents").fetchone()[0] == 0
    finally:
        workspace.worker.shutdown()


def test_phase2_web_pair_runs_through_queue_and_publishes_clean_outputs(tmp_path):
    root = tmp_path / "repo"
    output, images = root / "phase-2" / "output", root / "phase-2" / "Assets" / "phase-2-images"
    write_config(root, output, images)
    settings = Settings(workers=1, workspace_workers=1)
    workspace = Workspace(tmp_path / "storage", settings, tmp_path / "app" / "phase-1" / "output",
                          phase2_root=root)
    text = "The verified Phase 2 inventory contains exactly 260 units."
    with pymupdf.open() as document:
        page = document.new_page()
        page.insert_text((65, 90), text)
        pdf_bytes = document.tobytes()
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    slide.shapes.add_textbox(100000, 100000, 6500000, 600000).text = text
    deck_stream = io.BytesIO()
    deck.save(deck_stream)
    deck_bytes = deck_stream.getvalue()
    try:
        document_id = workspace.upload("pilot.pdf", io.BytesIO(pdf_bytes), None, "pilot-owner",
                                       phase="2", defer=True,
                                       presentation=("pilot.pptx", io.BytesIO(deck_bytes)),
                                       upload_key="isolated-phase2-pilot")
        with workspace.db() as db:
            job = db.execute("SELECT id FROM jobs WHERE document_id=?", (document_id,)).fetchone()["id"]
            db.execute("UPDATE documents SET approved=1 WHERE id=?", (document_id,))
            db.execute("UPDATE jobs SET status='queued' WHERE id=?", (job,))
        assert workspace._submit(document_id, job, phase="2")
        import time

        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            with workspace.db() as db:
                row = db.execute("SELECT status,error,result FROM jobs WHERE id=?", (job,)).fetchone()
            if row["status"] in {"completed", "review", "failed"}:
                break
            time.sleep(.1)
        assert row["status"] == "completed", row["error"]
        result = json.loads(row["result"])
        publication = result["submission_export"]["publication"]
        assert publication["status"] in {"published", "unchanged"}, publication
        assert {item.name for item in output.iterdir()} == {"pilot.xml", "pilot.pptx"}
        assert (output / "pilot.xml").is_file()
        assert (output / "pilot.pptx").is_file()
        assert (root / "phase-2" / "input" / document_id / "pilot.pdf").read_bytes() == pdf_bytes
        assert (root / "phase-2" / "input" / document_id / "pilot.pptx").read_bytes() == deck_bytes
        assert workspace.documents("pilot-owner")[0]["id"] == document_id
        internal_folder = Path(result["submission_export"]["output_folder"])
        internal_report = json.loads((internal_folder / "processing_report.json").read_text(encoding="utf-8"))
        with ZipFile(internal_folder / internal_report["archive"]["filename"]) as archive:
            assert set(archive.namelist()) == {"pilot.xml", "pilot.pptx"}
    finally:
        workspace.worker.shutdown()
