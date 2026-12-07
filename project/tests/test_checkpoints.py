from __future__ import annotations

import json

import pymupdf
import pytest

from agents import orchestrator
from config.settings import Settings
from layout.model import DocIR, ir_from_dict
from utils.cache import file_key
from utils.logs import AuditLog


class SimulatedStop(Exception):
    pass


def test_page_ir_reuse_accepts_legacy_fingerprint_only_when_workspace_verified():
    legacy = DocIR(doc_id="legacy", path="source.pdf", meta={"extraction_settings_sha256": "old"})
    assert not orchestrator.page_ir_fingerprint_compatible(legacy, "current")
    legacy.meta["targeted_reuse_verified_by_workspace"] = True
    assert orchestrator.page_ir_fingerprint_compatible(legacy, "current")
    assert orchestrator.page_ir_fingerprint_compatible(legacy, "old")


def make_pdf(path):
    with pymupdf.open() as document:
        for number in (1, 2):
            page = document.new_page()
            page.insert_text((72, 72), f"Checkpoint test page {number}", fontsize=18)
            page.insert_text((72, 130),
                f"The validated native paragraph on page {number} remains available for recovery.")
        path.write_bytes(document.tobytes())


def test_page_checkpoint_recovers_validated_pages_and_checks_fingerprints(tmp_path, monkeypatch):
    source = tmp_path / "two-pages.pdf"
    make_pdf(source)
    work = tmp_path / "run"
    output = tmp_path / "output"
    settings = Settings(ocr_enabled=False, ocr_backend="tesseract", doclayout_enabled=False,
                        docling_enabled=False, use_cache=False)
    analyzed = []
    real_analyze = orchestrator.analyze_page

    def track(page, configured, language):
        analyzed.append(page.number + 1)
        return real_analyze(page, configured, language)

    monkeypatch.setattr(orchestrator, "analyze_page", track)

    def stop_after_first_page(page, point):
        if page == 1 and point == "page_complete":
            raise SimulatedStop()

    with pytest.raises(SimulatedStop):
        orchestrator.process_pdf(source, settings, output, work, AuditLog(work / "audit.jsonl"),
                                 checkpoint_hook=stop_after_first_page)

    checkpoint_path = work / "checkpoints" / "page-ir.json"
    payload = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    fingerprint = orchestrator.extraction_settings_fingerprint(settings)
    assert payload["source_sha256"] == file_key(source)
    assert payload["extraction_settings_sha256"] == fingerprint
    assert set(payload["pages"]) == {"1"}
    assert orchestrator.load_page_checkpoint(checkpoint_path, "wrong-source", fingerprint, 2) == {}
    assert orchestrator.load_page_checkpoint(checkpoint_path, file_key(source), "wrong-settings", 2) == {}

    result = orchestrator.process_pdf(source, settings, output, work, AuditLog(work / "audit.jsonl"))
    assert result["ok"] and result["pages"] == 2
    assert analyzed == [1, 2, 2]
    assert any(page.get("reused") for page in result["page_log"])
    assert result["validation"]["well_formed"] and not result["validation"]["issues"]


def test_targeted_retry_reuses_legacy_fingerprint_ir_only_outside_retry_pages(tmp_path, monkeypatch):
    source = tmp_path / "legacy-two-pages.pdf"
    make_pdf(source)
    settings = Settings(ocr_enabled=False, ocr_backend="tesseract", doclayout_enabled=False,
                        docling_enabled=False, use_cache=False)
    first_work = tmp_path / "legacy-first"
    orchestrator.process_pdf(source, settings, tmp_path / "legacy-first-output", first_work,
                             AuditLog(first_work / "audit.jsonl"))
    prior = ir_from_dict(json.loads((first_work / "ir" / f"{source.stem}.json").read_text(encoding="utf-8")))
    prior.meta["extraction_settings_sha256"] = "fingerprint-from-earlier-code"
    prior.meta["targeted_reuse_verified_by_workspace"] = True

    retry = Settings(**settings.to_dict())
    retry.ocr_retry_pages = (2,)
    analyzed = []
    original_analyze = orchestrator.analyze_page
    monkeypatch.setattr(orchestrator, "analyze_page",
                        lambda page, *args: (analyzed.append(page.number + 1) or original_analyze(page, *args)))
    work = tmp_path / "legacy-retry"
    result = orchestrator.process_pdf(source, retry, tmp_path / "legacy-retry-output", work,
                                      AuditLog(work / "audit.jsonl"), previous_ir=prior)
    assert result["ok"]
    assert analyzed == [2]
    audit_text = (work / "audit.jsonl").read_text(encoding="utf-8")
    assert '"action": "legacy_page_ir_reused"' in audit_text


def test_targeted_retry_stops_when_an_unflagged_page_has_no_saved_result(tmp_path, monkeypatch):
    source = tmp_path / "two-pages.pdf"
    make_pdf(source)
    settings = Settings(ocr_enabled=False, ocr_backend="tesseract", ocr_retry_pages=(2,),
                        doclayout_enabled=False, docling_enabled=False)
    work = tmp_path / "retry"
    monkeypatch.setattr(orchestrator, "analyze_page", lambda *_: pytest.fail("A page was processed without saved results."))

    with pytest.raises(ValueError, match="Flagged-page retry requires valid page targets and saved results"):
        orchestrator.process_pdf(source, settings, tmp_path / "out", work, AuditLog(work / "audit.jsonl"))

    events = [json.loads(line) for line in (work / "audit.jsonl").read_text(encoding="utf-8").splitlines()]
    blocked = next(event for event in events if event["action"] == "targeted_retry_blocked")
    assert blocked["retry_pages"] == [2]
    assert blocked["missing_saved_pages"] == [1]
