import json

from ocr import paddle_vl, paddle_vl_worker
from ocr.recognition import RecognitionError


def test_worker_captures_wrapped_missing_module_context(monkeypatch):
    monkeypatch.setenv("DOCUSYNC_TEST_SECRET", "test-secret-value")
    try:
        try:
            raise ModuleNotFoundError("No module named 'paddle.inference'; 'paddle' is not a package",
                                      name="paddle.inference")
        except ModuleNotFoundError as cause:
            raise RecognitionError("pipeline initialization failed") from cause
    except RecognitionError as error:
        details = paddle_vl_worker._worker_diagnostics(error)
    encoded = json.dumps(details, ensure_ascii=False)
    assert len(encoded) <= paddle_vl_worker.MAX_DIAGNOSTIC_CHARS
    assert details["missing_module"] == "paddle.inference"
    assert [row["type"] for row in details["exception_chain"]] == ["RecognitionError", "ModuleNotFoundError"]
    assert details["python_executable"]
    assert details["working_directory"]
    assert details["pythonpath"] is not None
    assert "Traceback" in details["traceback"]
    assert "test-secret-value" not in encoded


def test_parent_keeps_full_diagnostics_out_of_user_errors(tmp_path, monkeypatch):
    from pathlib import Path

    monkeypatch.setattr(paddle_vl, "WORKER_DIAGNOSTIC_DIRECTORY", tmp_path)
    private_text = "PRIVATE_DOCUMENT_SENTINEL"
    private_secret = "ENV_CREDENTIAL_SENTINEL"
    payload = {"error": f"ModuleNotFoundError: {private_text} {private_secret}",
               "diagnostics": {"exception_type": "ModuleNotFoundError",
                               "exception_message": private_text,
                               "missing_module": "paddle.inference",
                               "traceback": "Traceback: " + private_text + "x" * 20000,
                               "pythonpath": "isolated-project",
                               "sys_path": ["isolated-project"]}}
    context = {"python_executable": "python.exe", "working_directory": "isolated-project",
               "worker_entrypoint": "python -m ocr.paddle_vl_worker",
               "pythonpath": "isolated-project"}
    user_error = paddle_vl._worker_failure_detail(payload, context)
    assert len(user_error) < 128
    assert "Diagnostic ID:" in user_error
    assert private_text not in user_error
    assert private_secret not in user_error
    assert "Traceback" not in user_error
    record_path = Path(tmp_path) / "latest.json"
    record_text = record_path.read_text(encoding="utf-8")
    assert len(record_text) <= paddle_vl.WORKER_DIAGNOSTIC_LIMIT
    record = json.loads(record_text)
    assert record["worker_diagnostics"]["missing_module"] == "paddle.inference"
    assert "Traceback" in record["worker_diagnostics"]["traceback"]
    assert private_text not in user_error
    assert set(record["parent_context"]) == {
        "python_executable", "working_directory", "worker_entrypoint", "pythonpath"}
    assert private_secret not in user_error

def test_parent_subprocess_deadline_kills_a_slow_child(tmp_path, monkeypatch):
    import subprocess
    import sys
    import time

    import pymupdf
    import pytest
    from config.settings import Settings
    from ocr.recognition import RecognitionError

    actual_run = subprocess.run

    def slow_child(_command, **kwargs):
        return actual_run([sys.executable, "-c", "import time; time.sleep(10)"], **kwargs)

    monkeypatch.setattr(paddle_vl.subprocess, "run", slow_child)
    started = time.monotonic()
    with pymupdf.open() as document:
        with pytest.raises(RecognitionError) as failure:
            paddle_vl.recognise(document.new_page(), 120, Settings(paddle_vl_timeout_s=1))
    assert failure.value.status == "timeout"
    assert time.monotonic() - started < 5