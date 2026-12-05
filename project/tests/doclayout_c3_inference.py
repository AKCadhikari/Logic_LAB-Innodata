"""Run isolated DocLayout-YOLO inference on selected PDF pages and save overlays.

This is an evidence utility, not a document-processing or publishing command. It
reads the source PDF, writes only beneath --output, and uses the configured local
DocLayout worker/checkpoint without downloading models.
"""
from __future__ import annotations

import argparse
from collections import Counter
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import sys

import pymupdf
from PIL import Image, ImageDraw

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

from config.settings import Settings  # noqa: E402
from layout.doclayout import Detector, render  # noqa: E402


def sha256_file(path: Path) -> str:
    digest = sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pdf", required=True, type=Path, help="Read-only source PDF")
    parser.add_argument("--pages", required=True, nargs="+", type=int, help="1-based pages to infer")
    parser.add_argument("--output", required=True, type=Path, help="New or empty evidence directory")
    parser.add_argument("--image-size", type=int, help="Override configured long-edge render size")
    args = parser.parse_args()

    pdf = args.pdf.resolve(strict=True)
    output = args.output.resolve()
    if output.exists() and any(output.iterdir()):
        parser.error(f"Evidence destination is not empty: {output}")
    output.mkdir(parents=True, exist_ok=True)
    settings = Settings.load(path="config.json" if (Path.cwd() / "config.json").is_file() else None)
    if not settings.doclayout_enabled:
        parser.error("DocLayout-YOLO is disabled in the active configuration.")
    image_size = args.image_size or settings.doclayout_image_size
    if len(set(args.pages)) != len(args.pages) or any(page < 1 for page in args.pages):
        parser.error("Page numbers must be unique positive integers.")

    runs = []
    scratch = output / "worker"
    scratch.mkdir()
    with pymupdf.open(pdf) as source, Detector(settings, scratch) as detector:
        if any(number > len(source) for number in args.pages):
            parser.error(f"Requested page exceeds the {len(source)}-page source PDF.")
        runtime = detector.start()
        for number in args.pages:
            page = source[number - 1]
            rendered = render(page, scratch, image_size)
            regions = detector.detect(rendered)
            base_name = f"page-{number:04d}"
            rendered_path = output / f"{base_name}-render.png"
            overlay_path = output / f"{base_name}-overlay.png"
            raster = Image.open(rendered["path"]).convert("RGB")
            raster.save(rendered_path)
            draw = ImageDraw.Draw(raster)
            ox, oy = rendered["pixel_origin"]
            scale = rendered["scale"]
            for region in regions:
                x0, y0, x1, y1 = region["display_bbox"]
                box = (round(x0 * scale - ox), round(y0 * scale - oy),
                       round(x1 * scale - ox), round(y1 * scale - oy))
                draw.rectangle(box, outline=(0, 165, 95), width=max(2, raster.width // 700))
                draw.text((box[0] + 2, max(0, box[1] - 14)),
                          f"{region['class_name']} {region['confidence']:.2f}",
                          fill=(0, 80, 50), stroke_width=1, stroke_fill="white")
            raster.save(overlay_path)
            runs.append({
                "page": number,
                "rotation": page.rotation,
                "mediabox": list(page.mediabox),
                "cropbox": list(page.cropbox),
                "display_rect": list(page.rect),
                "rendered_shape": rendered["shape"],
                "inference": detector.last_inference,
                "region_count": len(regions),
                "classes": dict(Counter(region["class_name"] for region in regions)),
                "regions": regions,
                "render_png": rendered_path.name,
                "overlay_png": overlay_path.name,
            })
            rendered["path"].unlink(missing_ok=True)

    checkpoint = detector.checkpoint
    report = {
        "pdf_name": pdf.name,
        "pdf_sha256": sha256_file(pdf),
        "runtime": runtime,
        "python": str(detector.python),
        "checkpoint": checkpoint.name,
        "checkpoint_bytes": checkpoint.stat().st_size,
        "checkpoint_sha256": sha256_file(checkpoint),
        "render_long_edge": image_size,
        "runs": runs,
    }
    (output / "inference.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps({
        "pdf_name": report["pdf_name"], "pdf_sha256": report["pdf_sha256"],
        "python": report["python"], "device": runtime.get("device"),
        "torch_version": runtime.get("torch_version"),
        "torch_path": runtime.get("torch_path"),
        "ultralytics_version": runtime.get("ultralytics_version"),
        "ultralytics_path": runtime.get("ultralytics_path"),
        "checkpoint_sha256": report["checkpoint_sha256"],
        "runs": [{key: run[key] for key in ("page", "rotation", "rendered_shape", "inference", "region_count", "classes", "overlay_png")}
                 for run in runs],
        "evidence_json": str(output / "inference.json"),
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
