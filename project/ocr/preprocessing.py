"""Prepare an OCR raster while retaining the original and its coordinate transform."""
from __future__ import annotations

from dataclasses import dataclass
import math

import cv2
import numpy as np
import pymupdf

from diagnostics.page_diagnostics import analyze_page
from ocr.engine import detect_orientation, estimate_skew


@dataclass
class PreparedImage:
    original: np.ndarray
    pixels: np.ndarray
    inverse: np.ndarray
    origin: tuple[int, int]
    scale: float
    details: dict

    def png(self) -> bytes:
        ok, buffer = cv2.imencode(".png", self.pixels)
        if not ok:
            raise ValueError("Could not encode the OCR raster.")
        return buffer.tobytes()

    def display_point(self, x: float, y: float) -> tuple[float, float]:
        px, py, _ = self.inverse @ (x, y, 1)
        return (float((px + self.origin[0]) / self.scale),
                float((py + self.origin[1]) / self.scale))


def profile_for(page, settings, language: str, kind: str) -> str:
    if settings.ocr_preprocessing != "auto":
        return settings.ocr_preprocessing
    if kind in {"table", "formula"}:
        return "table"
    diagnostic = analyze_page(page, settings)
    if diagnostic["decision"] == "native":
        return "digital"
    if language in {"ar", "ar-en"} or diagnostic.get("native_language", {}).get("script") == "arab":
        return "arabic"
    return "scan"


def rotate(image: np.ndarray, degrees: float, max_pixels: int) -> tuple[np.ndarray, np.ndarray]:
    """Expand the output canvas to preserve all four original corners."""
    height, width = image.shape
    transform = cv2.getRotationMatrix2D((width / 2, height / 2), degrees, 1)
    corners = cv2.transform(np.float64([[[0, 0], [width, 0], [0, height], [width, height]]]), transform)[0]
    lower, upper = np.floor(corners.min(axis=0) + 1e-8), np.ceil(corners.max(axis=0) - 1e-8)
    out_width, out_height = map(int, upper - lower)
    if out_width * out_height > max_pixels:
        return image, np.eye(3)
    transform[:, 2] -= lower
    right_angle = {90: cv2.ROTATE_90_COUNTERCLOCKWISE, 180: cv2.ROTATE_180,
                   270: cv2.ROTATE_90_CLOCKWISE}.get(degrees % 360)
    if right_angle is not None:
        # Keep every edge pixel. The affine transform still maps pixel boundaries.
        rotated = cv2.rotate(image, right_angle)
    else:
        rotated = cv2.warpAffine(image, transform, (out_width, out_height), flags=cv2.INTER_LINEAR,
                                 borderMode=cv2.BORDER_CONSTANT, borderValue=int(np.median(image[0])))
    return rotated, np.vstack((transform, [0, 0, 1]))


def protected_detail(original: np.ndarray, candidate: np.ndarray) -> tuple[float, float]:
    """Screen out pixel transforms that remove edges or add excessive foreground."""
    before = cv2.Canny(original, 8, 20)
    after = cv2.Canny(candidate, 8, 20)
    if not np.count_nonzero(before):
        return (0.0, 0.0) if np.count_nonzero(after) else (1.0, 1.0)
    around = cv2.dilate(after, np.ones((3, 3), np.uint8))
    kept = np.count_nonzero(before & around) / np.count_nonzero(before)
    growth = np.count_nonzero(after) / np.count_nonzero(before)
    return float(kept), float(growth)


def prepare(page, dpi: int, settings, *, language: str = "und", region=None, kind: str = "text",
            max_edge: int | None = None, max_pixels: int = 24_000_000) -> PreparedImage:
    profile = profile_for(page, settings, language, kind)
    clip = pymupdf.Rect(region) * page.rotation_matrix if region is not None else page.rect
    clip &= page.rect
    if clip.is_empty or clip.is_infinite or not all(map(math.isfinite, clip)):
        raise ValueError("OCR crop is outside the rendered page.")
    if max_edge is not None and max_edge < 32:
        raise ValueError("OCR image edge limit must be at least 32 pixels.")
    target = max(dpi, 300) if profile == "small-text" else dpi
    # Reserve a pixel of rounding space on each edge of a pixmap crop.
    side = max(clip.width, clip.height)
    scale = min(max(1, target) / 72, math.sqrt(max_pixels * .98 / clip.get_area()))
    if max_edge is not None:
        scale = min(scale, (max_edge - 1) / side)
    pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=clip, colorspace=pymupdf.csGRAY, alpha=False)
    original = np.frombuffer(pixmap.samples, dtype=np.uint8).reshape(pixmap.height, pixmap.width)
    pixels = original
    transform = np.eye(3)
    details = {"profile": profile, "effective_dpi": round(scale * 72, 2), "operations": [],
               "original_shape": list(original.shape), "region": list(region) if region is not None else None}
    if min(original.shape) < 16:
        details["resolution_warning"] = "OCR raster has a side smaller than 16 pixels."
    if min(original.shape) >= 16 and profile in {"scan", "arabic", "small-text"}:
        # Photometric operations run on the original raster and never mutate it.
        candidates = []
        sampled = original[::max(1, original.shape[0] // 700), ::max(1, original.shape[1] // 700)]
        low, high = np.percentile(sampled, (1, 95))
        if high - low < 120:
            candidates.append(("clahe", cv2.createCLAHE(clipLimit=1.7, tileGridSize=(8, 8)).apply(pixels)))
        if profile == "scan":
            median = cv2.medianBlur(original, 3)
            noise = np.mean(cv2.absdiff(original, median) > 22)
            if noise > .025:
                candidates.append(("median_denoise", median))
            if settings.ocr_preprocess_threshold:
                candidates.append(("adaptive_threshold", cv2.adaptiveThreshold(
                    original, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 31, 11)))
        details["photometric_checks"] = []
        for name, image in candidates:
            retained, growth = protected_detail(original, image)
            accepted = retained >= .98 and .85 <= growth <= 2 and not np.array_equal(image, original)
            details["photometric_checks"].append({"operation": name, "edge_retained": round(retained, 4),
                                                  "edge_ratio": round(growth, 4), "accepted": accepted})
            if accepted:
                pixels = image
                details["operations"] = [name]
        if region is None and settings.ocr_preprocess_orientation:
            degrees, script, confidence = detect_orientation(original, settings)
            if degrees in (90, 180, 270) and confidence >= 8:
                corrected, forward = rotate(pixels, -degrees, max_pixels)
                if corrected is not pixels:
                    pixels, transform = corrected, forward
                    details["operations"].append("orientation")
            details["osd"] = {"rotation": degrees, "script": script, "confidence": confidence}
        if region is None and profile != "small-text":
            angle = estimate_skew(pixels)
            if .5 <= abs(angle) <= 8:
                corrected, forward = rotate(pixels, angle, max_pixels)
                if corrected is not pixels:
                    pixels, transform = corrected, forward @ transform
                    details["operations"].append("deskew")
                    details["deskew_deg"] = round(angle, 3)
    if max_edge is not None and max(pixels.shape) > max_edge:
        height, width = pixels.shape
        ratio = max_edge / max(pixels.shape)
        new_width, new_height = max(1, round(width * ratio)), max(1, round(height * ratio))
        pixels = cv2.resize(pixels, (new_width, new_height), interpolation=cv2.INTER_AREA)
        transform = np.diag([new_width / width, new_height / height, 1]) @ transform
        details["operations"].append("bound_output_resolution")
    details["shape"] = list(pixels.shape)
    return PreparedImage(original, pixels, np.linalg.inv(transform), (pixmap.x, pixmap.y), scale, details)
