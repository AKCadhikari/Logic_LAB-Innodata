import pymupdf

from layout import native
from layout.model import Block, Cell, Line, Span
from layout.table_reconstruction import (normalize_model_block, reconstruct_grid, reconstruct_scanned_region,
                                         validate_grid)


def test_grid_infers_spans_and_preserves_empty_positions():
    evidence = [
        {"row": 0, "col": 0, "bbox": (0, 0, 200, 20), "text": "Totals", "colspan": 2},
        {"row": 1, "col": 0, "bbox": (0, 20, 100, 40), "text": "A"},
        {"row": 2, "col": 0, "bbox": (0, 40, 100, 60), "text": "B"},
        {"row": 2, "col": 1, "bbox": (100, 40, 200, 60), "text": "2"},
    ]
    grid = reconstruct_grid((0, 0, 200, 60), 3, 2, evidence)

    cells = {(cell.row, cell.col): cell for cell in grid.cells}
    assert cells[(0, 0)].colspan == 2 and cells[(0, 0)].header
    assert cells[(1, 1)].text == "" and cells[(1, 1)].bbox == (100, 20, 200, 40)
    assert [cell.text for cell in grid.cells] == ["Totals", "A", "", "B", "2"]
    assert validate_grid(grid.cells, 3, 2) == []
    assert grid.x_boundaries == [0, 100, 200] and grid.y_boundaries == [0, 20, 40, 60]


def test_bold_rows_extend_the_header_only_directly_below_it():
    def row(index, bold):
        return [{"row": index, "col": col, "bbox": (col * 50, index * 10, col * 50 + 50, index * 10 + 10),
                 "text": f"r{index}c{col}", "spans": [Span(f"r{index}c{col}", bold=bold)]} for col in range(2)]

    grid = reconstruct_grid((0, 0, 100, 40), 4, 2, row(0, True) + row(1, True) + row(2, False) + row(3, True))

    assert [sorted({cell.header for cell in grid.cells if cell.row == index}) for index in range(4)] == [
        [True], [True], [False], [False]]


def test_overlapping_candidates_are_reported_and_strike_is_kept():
    grid = reconstruct_grid((0, 0, 100, 20), 1, 2, [
        {"row": 0, "col": 0, "bbox": (0, 0, 50, 20), "text": "old", "strike": True},
        {"row": 0, "col": 0, "bbox": (2, 0, 60, 20), "text": "duplicate"},
        {"row": 0, "col": 1, "bbox": (50, 0, 100, 20), "text": "new"},
    ])

    assert [cell.text for cell in grid.cells] == ["old", "new"]
    assert grid.cells[0].strike and any("Overlapping" in finding for finding in grid.findings)


def test_scanned_region_builds_a_grid_from_ocr_line_positions():
    lines = [Line(text, (x, y, x + 40, y + 10), source="ocr")
             for y, values in ((10, ("Item", "Qty", "Price")), (30, ("Pen", "2", "1.50")), (50, ("Ink", "1", "4.00")))
             for x, text in zip((10, 110, 210), values)]

    grid = reconstruct_scanned_region((0, 0, 300, 70), lines)

    assert (grid.row_count, grid.column_count) == (3, 3)
    assert [[cell.text for cell in grid.cells if cell.row == row] for row in range(3)] == [
        ["Item", "Qty", "Price"], ["Pen", "2", "1.50"], ["Ink", "1", "4.00"]]
    assert all(cell.header for cell in grid.cells if cell.row == 0)
    assert reconstruct_scanned_region((0, 0, 300, 70), lines[:3]) is None


def test_model_grid_is_validated_before_use():
    valid, findings = normalize_model_block(Block("table", cells=[Cell("a", 0, 0), Cell("b", 0, 1)]))
    assert not findings and valid.source_reference["table_reconstruction"]["status"] == "model-grid-validated"

    _, findings = normalize_model_block(Block("table", cells=[Cell("a", 0, 0, colspan=2), Cell("b", 0, 1)]))
    assert any("overlap" in finding for finding in findings)


def test_native_table_uses_the_application_grid(tmp_path, settings):
    document = pymupdf.open()
    page = document.new_page(width=400, height=300)
    xs, ys = (50, 150, 250, 350), (50, 80, 110, 140)
    for x in xs:
        page.draw_line((x, ys[0]), (x, ys[-1]))
    for y in ys:
        page.draw_line((xs[0], y), (xs[-1], y))
    values = [["Name", "Unit", "Value"], ["Alpha", "kg", "12"], ["Beta", "", "7"]]
    for row, line in enumerate(values):
        for col, text in enumerate(line):
            if text:
                page.insert_text((xs[col] + 6, ys[row] + 20), text, fontsize=10)
    path = tmp_path / "table.pdf"
    document.save(path)
    document.close()

    with pymupdf.open(path) as source:
        tables = native.extract_tables(source[0], settings, lines=native.extract_lines(source[0]))

    assert len(tables) == 1
    table = tables[0]
    assert table.source_reference["table_reconstruction"]["engine"] == "DocuSyncGeometryGrid/1"
    assert [[cell.text for cell in table.cells if cell.row == row] for row in range(3)] == values
    assert all(cell.header for cell in table.cells if cell.row == 0)
