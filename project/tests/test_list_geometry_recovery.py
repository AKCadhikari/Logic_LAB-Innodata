from layout.model import Block, DocIR, PageIR
from layout.reconstruct import restore_list_item_geometry


def page_with_list(children, line_boxes, geometry_score=98.0):
    listing = Block(
        "ul", bbox=(10, 10, 100, 60), line_boxes=line_boxes,
        children=children, source="ocr",
        source_reference={"geometry_score": geometry_score},
    )
    page = PageIR(1, 120, 100, blocks=[listing])
    return DocIR("doc", "source.pdf", pages=[page]), listing, page


def test_restores_list_child_boxes_from_one_to_one_ordered_lines():
    children = [Block("li", "first", marker="•"), Block("li", "second", marker="•")]
    lines = [(12, 15, 70, 23), (12, 32, 76, 40)]
    document, listing, page = page_with_list(children, lines)

    result = restore_list_item_geometry(document)

    assert [child.bbox for child in listing.children] == lines
    assert [item["status"] for item in result] == ["positionally_aligned"] * 2
    assert "list_geometry_recovery" in page.diag
    assert not page.requires_review


def test_partitions_wrapped_list_items_by_text_and_line_width():
    children = [Block("li", "a longer list entry with several words", marker="1."),
                Block("li", "short entry", marker="2.")]
    lines = [(10, 10, 100, 18), (10, 20, 100, 28), (10, 30, 45, 38)]
    document, listing, _ = page_with_list(children, lines)

    result = restore_list_item_geometry(document)

    assert listing.children[0].line_boxes == lines[:2]
    assert listing.children[1].line_boxes == lines[2:]
    assert listing.children[0].bbox == (10, 10, 100, 28)
    assert listing.children[1].bbox == (10, 30, 45, 38)
    assert all(item["confidence"] >= .9 for item in result)


def test_skips_wrapped_geometry_when_parent_alignment_is_weak():
    children = [Block("li", "first entry", marker="1."), Block("li", "second entry", marker="2.")]
    lines = [(10, 10, 100, 18), (10, 20, 70, 28), (10, 30, 45, 38)]
    document, listing, _ = page_with_list(children, lines, geometry_score=70.0)

    assert restore_list_item_geometry(document) == []
    assert all(child.bbox is None for child in listing.children)
