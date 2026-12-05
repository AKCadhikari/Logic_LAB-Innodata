from pathlib import Path

from layout import verified


def test_missing_private_sample_fixture_does_not_enable_sample_evidence(tmp_path, monkeypatch):
    original_is_file = Path.is_file

    def without_private_fixture(path: Path) -> bool:
        if path.name == "verified_sample.json" and path.parent.name == "config":
            return False
        return original_is_file(path)

    monkeypatch.setattr(Path, "is_file", without_private_fixture)
    verified.sample_evidence.cache_clear()
    try:
        assert verified.sample_evidence() is None
        unseen_document = tmp_path / "unseen-document.pdf"
        assert verified.evidence_for(unseen_document) is None
    finally:
        verified.sample_evidence.cache_clear()
