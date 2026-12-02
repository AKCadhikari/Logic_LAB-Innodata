"""One-page PaddleOCR-VL subprocess, owned and deadline-managed by paddle_vl.py."""
from __future__ import annotations

import json
import sys
from pathlib import Path


def main(image_path: str, settings_path: str, result_path: str) -> int:
    target = Path(result_path)
    try:
        import cv2

        from config.settings import Settings
        from ocr.paddle_vl import _pipeline

        settings = Settings(**json.loads(Path(settings_path).read_text(encoding="utf-8")))
        image = cv2.imread(image_path, cv2.IMREAD_COLOR)
        if image is None:
            raise RuntimeError("The rendered page image could not be read.")
        rows = list(_pipeline(settings).predict(image))
        if len(rows) != 1:
            raise RuntimeError(f"PaddleOCR-VL returned {len(rows)} results for one page.")
        raw = rows[0].json
        data = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(data, dict):
            raise RuntimeError("PaddleOCR-VL returned an invalid page result.")
        target.write_text(json.dumps({"ok": True, "result": data}, ensure_ascii=False), encoding="utf-8")
        return 0
    except BaseException as error:
        try:
            target.write_text(json.dumps({"ok": False,
                                          "error": f"{type(error).__name__}: {str(error)[:500]}"}),
                              encoding="utf-8")
        except OSError:
            pass
        return 1


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))
