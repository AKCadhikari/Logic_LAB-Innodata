import shutil
import sys
from time import sleep
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pytest

_SHORT_BASETEMP = None
_SHORT_BASETEMP_SUFFIXES = "tuvwxyzabcdefghijklmnopqrs0123456789"


def pytest_configure(config):
    """Keep Windows fixture paths below MAX_PATH without touching user Temp data."""
    global _SHORT_BASETEMP
    if sys.platform == "win32" and config.option.basetemp is None:
        repo_root = Path(__file__).resolve().parents[2]
        for suffix in _SHORT_BASETEMP_SUFFIXES:
            candidate = repo_root / f".{suffix}"
            try:
                candidate.mkdir()
            except FileExistsError:
                continue
            _SHORT_BASETEMP = candidate
            config.option.basetemp = str(candidate)
            break
        else:
            raise RuntimeError("No unused short pytest temp directory is available in the repository root.")


def pytest_sessionfinish(session, exitstatus):
    """Remove only this pytest session's unique short temp root."""
    if _SHORT_BASETEMP is None or not _SHORT_BASETEMP.exists():
        return
    repo_root = Path(__file__).resolve().parents[2].resolve()
    if _SHORT_BASETEMP.is_symlink():
        raise RuntimeError(f"Refusing to remove a pytest temp symlink: {_SHORT_BASETEMP}")
    target = _SHORT_BASETEMP.resolve()
    if target.parent != repo_root or target.name not in {f".{item}" for item in _SHORT_BASETEMP_SUFFIXES}:
        raise RuntimeError(f"Refusing to remove unexpected pytest temp path: {target}")
    for attempt in range(25):
        try:
            shutil.rmtree(target)
            return
        except PermissionError:
            if attempt == 24:
                raise
            sleep(0.2)


@pytest.fixture
def settings():
    from config.settings import Settings
    s = Settings(ocr_automatic_secondary="paddleocr", ocr_automatic_tertiary="")
    s.use_cache = False; s.workers = 1
    return s


@pytest.fixture
def audit(tmp_path):
    from utils.logs import AuditLog
    return AuditLog(tmp_path / "audit.jsonl")


