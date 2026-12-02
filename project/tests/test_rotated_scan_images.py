from io import BytesIO

from PIL import Image
import pymupdf

from config.settings import Settings
from layout.model import Block, DocIR, PageIR
from layout.native import extract_figures, suppress_page_background_images


def _png():
    buffer = BytesIO()
    Image.new("RGB", (400, 300), "white").save(buffer, format="PNG")
    return buffer.getvalue()


def test_rotated_full_page_scan_is_not_added_as_a_figure(tmp_path):
    path = tmp_path / "rotated-scan.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=842, height=596)
        xref = page.insert_image(page.rect, stream=_png())
        page.set_rotation(270)
        document.save(path)

    with pymupdf.open(path) as document:
        page = document[0]
        assert page.rect.width == 596 and page.rect.height == 842
        assert extract_figures(page, Settings(), [], lines=[]) == []

        block = Block("figure", bbox=(0, 0, 596, 597),
                      source_reference={"image": {"xref": xref}})
        ir = DocIR("rotated-scan", str(path), "en", [PageIR(1, 596, 842, [block])])

        excluded = suppress_page_background_images(ir)

    assert excluded == [{"page": 1, "xref": xref,
                         "reason": "The source image covers the rotated page and is a scan backdrop, not a figure."}]
    assert ir.pages[0].blocks == []
