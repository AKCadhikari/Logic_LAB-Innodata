from __future__ import annotations

import json

import pymupdf
import pytest

from agents import orchestrator
from config.settings import Settings
from utils.cache import file_key
from utils.logs import AuditLog


class SimulatedStop(Exception):
    pass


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
