import pytest
import pymupdf
from types import SimpleNamespace

from layout.doclayout import (LayoutError, convert_regions, layout_provenance, render,
                              reconcile_layout_provenance, validated_worker_regions)
from layout.model import Block, PageIR


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
@pytest.mark.parametrize("dimensions", [(612, 792), (950, 550)])
@pytest.mark.parametrize("image_size", [320, 1024, 1555])
def test_doclayout_pixels_map_to_crop_local_points_for_rotated_offset_pages(
        tmp_path, rotation, dimensions, image_size):
    width, height = dimensions
    document = pymupdf.open()
    try:
        page = document.new_page(width=width, height=height)
        # Keep a non-zero, offset MediaBox and a smaller non-zero CropBox.
        page.set_mediabox(pymupdf.Rect(-20, -30, width - 20, height - 30))
        page.set_cropbox(pymupdf.Rect(25, 40, width - 25, height - 40))
        page.set_rotation(rotation)
        source = pymupdf.Rect(page.cropbox.width * .13, page.cropbox.height * .17,
                              page.cropbox.width * .61, page.cropbox.height * .72)
        rendered = render(page, tmp_path, image_size)
        display = source * page.rotation_matrix
        # Simulate a detector box expressed in the original rendered-image
        # coordinate system, after the model's internal resize/letterbox undo.
        pixel_x, pixel_y = rendered["pixel_origin"]
        pixels = [display.x0 * rendered["scale"] - pixel_x,
                  display.y0 * rendered["scale"] - pixel_y,
                  display.x1 * rendered["scale"] - pixel_x,
                  display.y1 * rendered["scale"] - pixel_y]
        [region] = convert_regions([{"class_id": 1, "class_name": "text", "confidence": .91,
                                     "pixels": pixels}], rendered, {"1": "text"})

        assert page.mediabox.x0 != 0 and page.mediabox.y0 != 0
        assert page.cropbox.x0 != 0 and page.cropbox.y0 != 0
        assert tuple(region["display_bbox"]) == pytest.approx(tuple(display), abs=.02)
        assert tuple(region["bbox"]) == pytest.approx(tuple(source), abs=.02)
        assert 0 <= region["bbox"][0] < region["bbox"][2] <= page.cropbox.width
        assert 0 <= region["bbox"][1] < region["bbox"][3] <= page.cropbox.height
    finally:
        document.close()


def test_layout_provenance_does_not_attribute_docling_fallback_to_yolo():
    zero_yolo_regions = {"status": "completed", "detections": []}
    fallback = layout_provenance(zero_yolo_regions, "applied", docling_regions=4)
    assert fallback["engine"] == "Docling"
    assert fallback["status"] == "completed"
    assert fallback["inference_engine"] == "DocLayout-YOLO"
    assert fallback["inference_status"] == "completed"
    assert fallback["inference_regions"] == 0
    assert fallback["docling_regions"] == 4

    yolo = layout_provenance({"status": "completed", "detections": [{"id": "yolo-region"}]},
                             "skipped (DocLayout regions available)")
    assert yolo["engine"] == "DocLayout-YOLO"
    assert yolo["inference_regions"] == 1


def test_failed_yolo_execution_remains_visible_when_docling_recovers_layout():
    result = layout_provenance({"status": "failed", "error": "worker stopped", "detections": []},
                               "applied", docling_regions=2)
    assert result["engine"] == "Docling"
    assert result["inference_engine"] == "DocLayout-YOLO"
    assert result["inference_status"] == "failed"
    assert result["docling_status"] == "applied"


def test_layout_refresh_reconciles_saved_provider_and_fresh_inference_status():
    saved = {"engine": "DocLayout-YOLO", "status": "completed", "inference_status": "completed",
             "detections": [], "docling_status": "applied", "docling_regions": 3}
    refreshed = reconcile_layout_provenance(saved, {"status": "completed", "detections": [],
                                                    "inference": {"regions": 0}})
    assert refreshed["engine"] == "Docling"
    assert refreshed["inference_status"] == "completed"
    assert refreshed["docling_regions"] == 3

    failed = reconcile_layout_provenance(saved, {"status": "failed", "error": "worker stopped",
                                                 "detections": []})
    assert failed["engine"] == "Docling"
    assert failed["inference_status"] == "failed"

    yolo = reconcile_layout_provenance(saved, {"status": "completed", "detections": [{"id": "fresh"}]})
    assert yolo["engine"] == "DocLayout-YOLO"
    assert yolo["docling_status"] == "skipped (DocLayout regions available)"


def test_empty_successful_inference_is_not_reported_as_a_layout_detection():
    result = layout_provenance({"status": "completed", "detections": []}, "no safe matches")
    assert result["engine"] == "reconstruction"
    assert result["inference_status"] == "completed"
    assert result["inference_regions"] == 0


def test_worker_boxes_must_be_in_original_rendered_image_space():
    rendered = {"page": 3, "shape": [512, 384]}
    response = {"page": 3, "shape": [512, 384], "coordinate_space": "letterbox_network_pixels", "regions": []}
    with pytest.raises(LayoutError, match="rendered-image pixel coordinates"):
        validated_worker_regions(response, rendered, {})

    response["coordinate_space"] = "rendered_image_pixels"
    response["shape"] = [640, 640]
    with pytest.raises(LayoutError, match="does not match the rendered page"):
        validated_worker_regions(response, rendered, {})


def test_mapped_boxes_feed_text_association_table_clipping_and_formula_crops(tmp_path):
    from layout.equations import formula_crop
    from layout.native import extract_tables
    from layout.region_association import associate

    document = pymupdf.open()
    try:
        page = document.new_page(width=612, height=792)
        page.set_mediabox(pymupdf.Rect(-20, -30, 592, 762))
        page.set_cropbox(pymupdf.Rect(25, 40, 560, 740))
        source_box = pymupdf.Rect(90, 110, 290, 210)
        rendered = render(page, tmp_path, 1024)
        display = source_box * page.rotation_matrix
        ox, oy = rendered["pixel_origin"]
        pixel_box = [display.x0 * rendered["scale"] - ox,
                     display.y0 * rendered["scale"] - oy,
                     display.x1 * rendered["scale"] - ox,
                     display.y1 * rendered["scale"] - oy]

        def mapped(label, class_id=1):
            return convert_regions([{"class_id": class_id, "class_name": label, "confidence": .95,
                                     "pixels": pixel_box}], rendered, {str(class_id): label})[0]

        text_region = mapped("title")
        block = Block("p", "Mapped title", bbox=tuple(text_region["bbox"]))
        ir_page = PageIR(1, page.cropbox.width, page.cropbox.height, [block])
        assert associate(ir_page, [text_region], classify=True) == 1
        assert block.tag == "h1"
        assert block.source_reference["layout_detection"] == "DocLayout-YOLO"

        table_region = mapped("table")
        cells = [(90, 110, 190, 160), (190, 110, 290, 160),
                 (90, 160, 190, 210), (190, 160, 290, 210)]
        table = SimpleNamespace(bbox=tuple(source_box), cells=cells)

        class TablePage:
            rotation = 0
            rect = page.rect

            def __init__(self):
                self.clip = None

            def get_drawings(self):
                return []

            def find_tables(self, **kwargs):
                self.clip = kwargs.get("clip")
                return SimpleNamespace(tables=[table])

            def get_text(self, kind, clip):
                return "cell"

        table_page = TablePage()
        extracted = extract_tables(table_page, SimpleNamespace(), [table_region], [])
        assert tuple(table_page.clip) == pytest.approx(tuple(table_region["bbox"]), abs=.02)
        assert extracted and tuple(extracted[0].bbox) == tuple(source_box)

        equation_region = mapped("equation")
        clipped, read_box = formula_crop(page, equation_region["bbox"], numbered=False)
        assert clipped.contains(source_box) and read_box.contains(source_box)
        assert tuple(equation_region["bbox"]) == pytest.approx(tuple(source_box), abs=.02)
    finally:
        document.close()
