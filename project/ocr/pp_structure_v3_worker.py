"""One-page PP-StructureV3 inference; worker exits after writing its result to release RSS."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

# This worker lives beside ``ocr/paddle.py``. Remove that script directory
# before PaddleOCR imports PaddlePaddle, or the project adapter can shadow the
# third-party ``paddle`` package when Python builds sys.path[0].
_worker_dir = Path(__file__).resolve().parent
sys.path = [entry for entry in sys.path if not entry or Path(entry).resolve() != _worker_dir]


def main(image_path: str, settings_path: str, result_path: str) -> None:
    target = Path(result_path)
    pipeline = None
    try:
        from config.settings import Settings
        from paddleocr import PPStructureV3

        settings = Settings(**json.loads(Path(settings_path).read_text(encoding="utf-8")))
        cache = Path(os.environ.get("PADDLE_PDX_CACHE_HOME") or Path.home() / ".paddlex")
        root = cache / "official_models"
        pipeline = PPStructureV3(
            device="cpu", enable_mkldnn=False, cpu_threads=2,
            layout_detection_model_name="PP-DocLayoutV2",
            layout_detection_model_dir=str(root / "PP-DocLayoutV2"),
            text_detection_model_name="PP-OCRv6_medium_det",
            text_detection_model_dir=str(root / "PP-OCRv6_medium_det"),
            text_recognition_model_name="PP-OCRv6_medium_rec",
            text_recognition_model_dir=str(root / "PP-OCRv6_medium_rec"),
            use_doc_orientation_classify=False, use_doc_unwarping=False,
            use_textline_orientation=False, use_seal_recognition=False,
            use_table_recognition=False, use_formula_recognition=False,
            use_chart_recognition=False, use_region_detection=False,
        )
        start = time.perf_counter()
        rows = list(pipeline.predict(image_path, use_doc_orientation_classify=False,
                                     use_doc_unwarping=False, use_textline_orientation=False,
                                     use_seal_recognition=False, use_table_recognition=False,
                                     use_formula_recognition=False, use_chart_recognition=False,
                                     use_region_detection=False))
        elapsed = time.perf_counter() - start
        if len(rows) != 1:
            raise RuntimeError(f"PP-StructureV3 returned {len(rows)} page results for one page.")
        value = getattr(rows[0], "json", None)
        value = value() if callable(value) else value
        if isinstance(value, str):
            value = json.loads(value)
        if not isinstance(value, dict):
            raise RuntimeError("PP-StructureV3 returned an invalid page result.")
        value = value.get("res", value)
        target.write_text(json.dumps({"ok": True, "result": value,
                                      "inference_seconds": elapsed}, ensure_ascii=False), encoding="utf-8")
        try:
            pipeline.close()
        finally:
            # PaddleX may leave native worker threads alive even after close().
            # This process owns only one bounded page task, so exit after writing.
            os._exit(0)
    except BaseException as error:
        try:
            target.write_text(json.dumps({"ok": False,
                                          "error": f"{type(error).__name__}: {str(error)[:600]}"}),
                              encoding="utf-8")
        except OSError:
            pass
        if pipeline is not None:
            try:
                pipeline.close()
            except BaseException:
                pass
        os._exit(1)


if __name__ == "__main__":
    main(*sys.argv[1:])
