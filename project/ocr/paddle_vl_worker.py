"""One-page PaddleOCR-VL subprocess, owned and deadline-managed by paddle_vl.py."""
from __future__ import annotations

import json
import os
import sys
import traceback
from pathlib import Path
from time import monotonic

MAX_TRACEBACK_CHARS = 8000
MAX_DIAGNOSTIC_CHARS = 12000

# This isolated worker is beside ``ocr/paddle.py``; keep the adapter from
# shadowing PaddlePaddle's top-level ``paddle`` package during PaddleX imports.
_worker_dir = Path(__file__).resolve().parent
sys.path = [entry for entry in sys.path if not entry or Path(entry).resolve() != _worker_dir]


def _save_telemetry(path: Path | None, started: float, events: list[dict], stage: str, **fields) -> None:
    if path is None:
        return
    events.append({"stage": stage, "elapsed_seconds": round(monotonic() - started, 3), **fields})
    payload = {"last_stage": stage, "events": events}
    temporary = path.with_suffix(".tmp")
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)
    except OSError:
        temporary.unlink(missing_ok=True)


def _bounded_text(value: str, limit: int) -> str:
    value = str(value)
    if len(value) <= limit:
        return value
    marker = "\n...[diagnostic truncated]...\n"
    side = max(0, (limit - len(marker)) // 2)
    return value[:side] + marker + value[-side:]


def _worker_diagnostics(error: BaseException) -> dict:
    trace = "".join(traceback.format_exception(type(error), error, error.__traceback__, limit=48))
    chain = []
    missing_module = None
    current = error
    seen = set()
    while current is not None and id(current) not in seen and len(chain) < 12:
        seen.add(id(current))
        chain.append({"type": type(current).__name__, "message": _bounded_text(str(current), 1000)})
        if isinstance(current, ModuleNotFoundError) and missing_module is None:
            missing_module = current.name or None
        current = current.__cause__ or current.__context__
    details = {
        "exception_type": type(error).__name__,
        "exception_message": _bounded_text(str(error), 1000),
        "exception_chain": chain,
        "missing_module": missing_module,
        "python_executable": _bounded_text(sys.executable, 1024),
        "working_directory": _bounded_text(os.getcwd(), 1024),
        "worker_script": _bounded_text(str(Path(__file__).resolve()), 1024),
        "pythonpath": _bounded_text(os.environ.get("PYTHONPATH", ""), 2048),
        "sys_path": [_bounded_text(item, 512) for item in sys.path[:16]],
        "traceback": _bounded_text(trace, MAX_TRACEBACK_CHARS),
    }
    while len(json.dumps(details, ensure_ascii=False)) > MAX_DIAGNOSTIC_CHARS:
        if len(details["traceback"]) > 1024:
            details["traceback"] = _bounded_text(details["traceback"], max(1024, len(details["traceback"]) - 1024))
        elif len(details["sys_path"]) > 4:
            details["sys_path"].pop()
        elif len(details["pythonpath"]) > 256:
            details["pythonpath"] = _bounded_text(details["pythonpath"], len(details["pythonpath"]) - 256)
        else:
            break
    return details


def main(image_path: str, settings_path: str, result_path: str, telemetry_path: str | None = None) -> int:
    target = Path(result_path)
    telemetry = Path(telemetry_path) if telemetry_path else None
    started, events = monotonic(), []
    _save_telemetry(telemetry, started, events, "worker_started")
    try:
        import cv2

        from config.settings import Settings
        from ocr.paddle_vl import _pipeline
        _save_telemetry(telemetry, started, events, "runtime_imported")

        settings = Settings(**json.loads(Path(settings_path).read_text(encoding="utf-8")))
        image = cv2.imread(image_path, cv2.IMREAD_COLOR)
        if image is None:
            raise RuntimeError("The rendered page image could not be read.")
        _save_telemetry(telemetry, started, events, "image_loaded", image_shape=list(image.shape))
        _save_telemetry(telemetry, started, events, "model_initialization_started")
        pipeline = _pipeline(settings)
        _save_telemetry(telemetry, started, events, "model_initialized")
        _save_telemetry(telemetry, started, events, "inference_started")
        rows = list(pipeline.predict(image))
        _save_telemetry(telemetry, started, events, "inference_completed", result_count=len(rows))
        if len(rows) != 1:
            raise RuntimeError(f"PaddleOCR-VL returned {len(rows)} results for one page.")
        raw = rows[0].json
        data = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(data, dict):
            raise RuntimeError("PaddleOCR-VL returned an invalid page result.")
        target.write_text(json.dumps({"ok": True, "result": data}, ensure_ascii=False), encoding="utf-8")
        _save_telemetry(telemetry, started, events, "result_saved")
        return 0
    except BaseException as error:
        _save_telemetry(telemetry, started, events, "worker_failed",
                        error_type=type(error).__name__, error=str(error)[:400])
        try:
            target.write_text(json.dumps({"ok": False,
                                          "error": f"{type(error).__name__}: {str(error)[:500]}",
                                          "diagnostics": _worker_diagnostics(error)}, ensure_ascii=False),
                              encoding="utf-8")
        except OSError:
            pass
        return 1


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))
