"""Compare installed OCR routes on matched organizer input and existing authored fixtures."""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from time import monotonic
import unicodedata

import cv2
import numpy as np
import psutil
import pymupdf
from rapidfuzz.distance import Levenshtein

from config.settings import Settings
from ocr import glm, paddle, paddle_vl, preprocessing
from quality.conformance import tree
from quality.xml_alignment import inventory
from utils import execution_audit as audit


EXPECTED = (
    "Laboratory record 4372951. Observed pressure 260 kPa.",
    "سجل المختبر رقم ٤٣٧٢٩٥١. الضغط المسجل ٢٦٠ كيلو باسكال.",
    "رقم السجل CASE-123 وتاريخ ٢٠٢٦/١٢/٠٤ والمبلغ 260 ريال.",
)


def clean(text):
    return " ".join("".join(c for c in unicodedata.normalize("NFC", text)
                            if unicodedata.category(c) != "Cf").split())


def text_metrics(expected, actual):
    expected, actual = clean(expected), clean(actual)
    left, right = expected.split(), actual.split()
    a, b = Counter(left), Counter(right)
    unique = {word for word in a if a[word] == b[word] == 1}
    ordering = {word: index for index, word in enumerate(right) if word in unique}
    positions = [ordering[word] for word in left if word in unique]
    pairs = len(positions) * (len(positions) - 1) // 2
    correct = sum(first < second for index, first in enumerate(positions) for second in positions[index + 1:])
    return {"cer": round(Levenshtein.distance(expected, actual) / len(expected), 4),
            "wer": round(Levenshtein.distance(left, right) / len(left), 4),
            "token_recall": round(sum((a & b).values()) / len(left), 4),
            "unique_token_order": round(correct / pairs, 4) if pairs else None,
            "order_pairs": pairs}


def create_stress_fixture(bilingual: Path, target: Path):
    """Render known English text through a documented contrast/skew simulation."""
    with pymupdf.open(bilingual) as source, pymupdf.open() as result:
        pix = source[0].get_pixmap(dpi=180, colorspace=pymupdf.csGRAY, alpha=False)
        original = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width)
        pale = np.uint8(181 + original.astype(np.float32) * .25)
        matrix = cv2.getRotationMatrix2D((pix.width / 2, pix.height / 2), -4, 1)
        image = cv2.warpAffine(pale, matrix, (pix.width, pix.height), borderValue=245)
        ok, png = cv2.imencode(".png", image)
        if not ok:
            raise RuntimeError("Could not render the known stress fixture.")
        page = result.new_page(width=source[0].rect.width, height=source[0].rect.height)
        page.insert_image(page.rect, stream=png.tobytes())
        result.save(target)


def run(args):
    args.out.mkdir(parents=True, exist_ok=False)
    paired = args.fixtures / "bilingual-probe.pdf"
    mixed = args.fixtures / "mixed-arabic" / "mixed-scan.pdf"
    stress = args.out / "controlled-low-contrast.pdf"
    create_stress_fixture(paired, stress)
    cases = [
        ("english", paired, 0, "en", EXPECTED[0]),
        ("arabic", paired, 1, "ar", EXPECTED[1]),
        ("mixed", mixed, 0, "ar", EXPECTED[2]),
        ("english-stress", stress, 0, "en", EXPECTED[0]),
    ]
    if args.organizer_pdf and args.organizer_xml:
        units, _, _ = inventory(tree(args.organizer_xml.read_bytes()))
        cases.append(("organizer", args.organizer_pdf, args.organizer_page - 1, "en",
                      " ".join(unit.text for unit in units[args.organizer_page])))
    report = {"cases": [{"id": name, "language": language, "page": index + 1, "sha256": sha256(pdf.read_bytes()).hexdigest()}
                        for name, pdf, index, language, _ in cases], "runs": []}
    cfg = Settings(glm_ocr_timeout_s=75, glm_ocr_keep_alive="3m", paddle_ocr_timeout_s=65, paddle_vl_timeout_s=150)
    trials = [("paddle", "baseline", "original"), ("paddle", "adaptive", "auto"),
              ("paddle", "detector-1792", "original"), ("glm", "q8-baseline", "original"),
              ("glm", "q8-adaptive", "auto"), ("glm", "q8-crop", "auto"),
              ("glm", "f16-baseline", "original"), ("glm", "q8-instructions", "original"),
              ("vl", "v1", "original")]
    for engine_name, variant, profile in trials:
        if engine_name not in args.engines:
            continue
        model = "glm-ocr:latest" if variant == "f16-baseline" else cfg.glm_ocr_model
        recognizer = paddle.PaddleOCR(replace(cfg, ocr_preprocessing=profile,
                                            paddle_ocr_det_limit=1792 if variant == "detector-1792" else 0))
        try:
            for name, pdf, index, language, expected in cases:
                if variant == "detector-1792" and language != "ar":
                    continue
                if variant in {"q8-crop", "q8-instructions", "v1"} and name not in {"english", "arabic", "mixed"}:
                    continue
                if variant == "v1" and name == "mixed":
                    continue
                start = monotonic()
                settings = replace(cfg, ocr_preprocessing=profile, ocr_language=language, glm_ocr_model=model)
                row = {"case": name, "engine": engine_name, "variant": variant}
                with pymupdf.open(pdf) as document, audit.scope(pdf.stem, sha256(pdf.read_bytes()).hexdigest()) as trace:
                    page = document[index]
                    try:
                        if engine_name == "paddle":
                            result = recognizer.recognise(page, language, 300 if language == "ar" else 200)
                        elif engine_name == "vl":
                            result = paddle_vl.recognise(page, 220, settings)
                        elif variant in {"q8-crop", "q8-instructions"}:
                            region = (20, 20, page.rect.width - 15, min(page.rect.height - 8, 132)) if variant == "q8-crop" else None
                            image = preprocessing.prepare(page, 260 if region else 200, settings, language=language,
                                                          region=region, max_edge=1800)
                            instruction = ("Text Recognition: Transcribe only visible text. Preserve digits and punctuation."
                                           if variant == "q8-instructions" else None)
                            result = glm.recognise_image(image.png(), index + 1, settings, prompt_override=instruction)
                            result.raw["preprocessing"] = image.details
                            if region:
                                cv2.imwrite(str(args.out / f"{name}-crop-original.png"), image.original)
                                cv2.imwrite(str(args.out / f"{name}-crop-processed.png"), image.pixels)
                        else:
                            result = glm.recognise(page, 200, settings)
                        text = result.text()
                        row.update(text_metrics(expected, text), status="returned_text" if text.strip() else "empty",
                                   issues=result.issues, model=result.model, details=result.raw.get("preprocessing"),
                                   lines=len(result.lines), blocks=len(result.blocks))
                        if name != "organizer":
                            row["text"] = text
                    except (OSError, RuntimeError, ValueError) as error:
                        row.update(status="failed", error=str(error))
                    row["wall_seconds"] = round(monotonic() - start, 3)
                    row["available_system_ram_after_bytes"] = psutil.virtual_memory().available
                    row["executions"] = trace["executions"]
                report["runs"].append(row)
                (args.out / "metrics.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
                print(name, variant, row["status"], row.get("cer"), row["wall_seconds"], flush=True)
        finally:
            recognizer.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixtures", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--organizer-pdf", type=Path)
    parser.add_argument("--organizer-xml", type=Path)
    parser.add_argument("--organizer-page", type=int, default=2)
    parser.add_argument("--engines", choices=["paddle", "glm", "vl"], nargs="+", default=["paddle", "glm"])
    run(parser.parse_args())
