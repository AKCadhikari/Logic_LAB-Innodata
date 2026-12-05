"""Application-owned table grid reconstruction from geometric source evidence.

PDF/OCR libraries may propose a table region or candidate cell rectangles. This
module independently rebuilds the regular grid, associates source text by box
overlap, preserves holes, infers spans, orders cells, and checks occupancy.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from statistics import median
from typing import Iterable

from layout.model import Block, Cell, Line, Span


@dataclass
class Reconstruction:
    cells: list[Cell]
    row_count: int
    column_count: int
    bbox: tuple[float, float, float, float]
    x_boundaries: list[float]
    y_boundaries: list[float]
    findings: list[str]
    source: str

    def as_block(self, *, direction: str = "ltr", source: str = "native") -> Block:
        return Block("table", bbox=self.bbox, cells=self.cells, kind="table", source=source,
                     source_reference={
                         "table_reconstruction": {
                             "engine": "DocuSyncGeometryGrid/1",
                             "evidence_source": self.source,
                             "rows": self.row_count,
                             "columns": self.column_count,
                             "x_boundaries": [round(value, 2) for value in self.x_boundaries],
                             "y_boundaries": [round(value, 2) for value in self.y_boundaries],
                             "findings": list(self.findings),
                             "base_direction": direction,
                         }
                     })


def _box(value) -> tuple[float, float, float, float] | None:
    if value is None or len(value) != 4:
        return None
    x0, y0, x1, y1 = map(float, value)
    if x1 <= x0 or y1 <= y0:
        return None
    return x0, y0, x1, y1


def _cluster(values: Iterable[float], tolerance: float) -> list[tuple[float, int]]:
    groups: list[list[float]] = []
    for value in sorted(float(item) for item in values):
        if not groups or value - sum(groups[-1]) / len(groups[-1]) > tolerance:
            groups.append([value])
        else:
            groups[-1].append(value)
    return [(sum(group) / len(group), len(group)) for group in groups]


def _boundaries(low: float, high: float, count: int, evidence: Iterable[float], tolerance: float) -> list[float]:
    """Choose count+1 supported edges; fill unsupported intervals geometrically."""
    if count < 1 or high <= low:
        return [low, high]
    candidates = [(low, 10**6), *[(v, n) for v, n in _cluster(evidence, tolerance)
                                  if low + tolerance < v < high - tolerance], (high, 10**6)]
    candidates.sort(key=lambda pair: pair[0])
    compact = []
    for value, weight in candidates:
        if compact and value - compact[-1][0] <= tolerance:
            old_value, old_weight = compact[-1]
            compact[-1] = ((old_value * old_weight + value * weight) / (old_weight + weight),
                           old_weight + weight)
        else:
            compact.append((value, weight))
    compact[0], compact[-1] = (low, compact[0][1]), (high, compact[-1][1])
    if len(compact) > count + 1:
        # Shared cell edges receive more support than accidental glyph edges.
        interior = sorted(compact[1:-1], key=lambda pair: (-pair[1], pair[0]))[:count - 1]
        chosen = [compact[0], *sorted(interior), compact[-1]]
    else:
        chosen = list(compact)
    values = [pair[0] for pair in chosen]
    while len(values) < count + 1:
        gaps = [(values[index + 1] - values[index], index) for index in range(len(values) - 1)]
        _, index = max(gaps)
        values.insert(index + 1, (values[index] + values[index + 1]) / 2)
    if len(values) > count + 1:
        values = [low + (high - low) * index / count for index in range(count + 1)]
    return values


def _nearest_edge(edges: list[float], value: float) -> int:
    return min(range(len(edges)), key=lambda index: abs(edges[index] - value))


def _intersection_area(a, b) -> float:
    x0, y0 = max(a[0], b[0]), max(a[1], b[1])
    x1, y1 = min(a[2], b[2]), min(a[3], b[3])
    return max(0.0, x1 - x0) * max(0.0, y1 - y0)


def _join_lines(lines: list[Line], rtl: bool) -> tuple[str, list[Span]]:
    ordered = sorted(lines, key=lambda line: (round(line.bbox[1], 1), -line.bbox[2] if rtl else line.bbox[0]))
    pieces: list[str] = []
    spans: list[Span] = []
    for index, line in enumerate(ordered):
        value = line.text.strip()
        if not value:
            continue
        if pieces:
            pieces.append("\n")
            spans.append(Span("\n"))
        pieces.append(value)
        if line.spans and "".join(span.text for span in line.spans).strip() == value:
            spans.extend(line.spans)
        else:
            spans.append(Span(value))
    return "".join(pieces), spans


def validate_grid(cells: list[Cell], rows: int, columns: int) -> list[str]:
    findings = []
    occupied: dict[tuple[int, int], Cell] = {}
    for cell in cells:
        if (cell.row < 0 or cell.col < 0 or cell.row + cell.rowspan > rows
                or cell.col + cell.colspan > columns):
            findings.append(f"Cell at ({cell.row},{cell.col}) exceeds the {rows}x{columns} grid.")
            continue
        for row in range(cell.row, cell.row + cell.rowspan):
            for col in range(cell.col, cell.col + cell.colspan):
                if (row, col) in occupied:
                    findings.append(f"Cells overlap at grid position ({row},{col}).")
                occupied[(row, col)] = cell
    expected = rows * columns
    if len(occupied) < expected:
        findings.append(f"Grid has {expected - len(occupied)} unoccupied position(s).")
    return findings


def reconstruct_grid(region_bbox, row_count: int, column_count: int,
                     evidence_cells: Iterable[dict], lines: list[Line] | None = None,
                     *, horizontal_rules=(), vertical_rules=(), rtl: bool = False,
                     evidence_source: str = "native candidate geometry",
                     x_boundaries: list[float] | None = None,
                     y_boundaries: list[float] | None = None) -> Reconstruction:
    """Rebuild a regular table from candidate rectangles and positioned source lines.

    Each evidence cell may contain row/col, bbox, text, header, rowspan, colspan,
    and source spans. The rectangles are evidence only: this function derives
    boundaries, ownership, coverage and missing empty cells itself.
    """
    region = _box(region_bbox)
    if not region or row_count < 1 or column_count < 1:
        raise ValueError("Table reconstruction requires a positive region and grid dimensions.")
    entries = []
    for item in evidence_cells:
        rect = _box(item.get("bbox"))
        if rect:
            entries.append({**item, "bbox": rect})
    xs = [region[0], region[2]]
    ys = [region[1], region[3]]
    for item in entries:
        xs.extend((item["bbox"][0], item["bbox"][2]))
        ys.extend((item["bbox"][1], item["bbox"][3]))
    xs.extend(float(value) for value in vertical_rules if region[0] < float(value) < region[2])
    ys.extend(float(value) for value in horizontal_rules if region[1] < float(value) < region[3])
    heights = [line.bbox[3] - line.bbox[1] for line in (lines or []) if line.bbox[3] > line.bbox[1]]
    tolerance = max(1.0, min(3.5, (median(heights) if heights else 8.0) * .18))
    # Candidate rectangles from ruled tables share their edges with the grid. Text
    # boxes do not, so a caller that derived boundaries from gaps supplies them.
    x_edges = (list(x_boundaries) if x_boundaries and len(x_boundaries) == column_count + 1
               else _boundaries(region[0], region[2], column_count, xs, tolerance))
    y_edges = (list(y_boundaries) if y_boundaries and len(y_boundaries) == row_count + 1
               else _boundaries(region[1], region[3], row_count, ys, tolerance))

    # Collapse duplicate rectangles emitted for merged cells, retaining their
    # observed row/column slots so span inference remains geometry-grounded.
    grouped: dict[tuple[int, int, int, int], list[dict]] = defaultdict(list)
    for item in entries:
        key = tuple(round(value / tolerance) for value in item["bbox"])
        grouped[key].append(item)
    unique = []
    for group in grouped.values():
        first = dict(group[0])
        first["row"] = min(int(item.get("row", 0)) for item in group)
        first["col"] = min(int(item.get("col", 0)) for item in group)
        first["rowspan"] = max(int(item.get("rowspan", 1)) for item in group)
        first["colspan"] = max(int(item.get("colspan", 1)) for item in group)
        # Model text duplicated across slots for a merged rectangle is stored once.
        texts = [str(item.get("text", "") or "") for item in group]
        first["text"] = next((text for text in texts if text.strip()), "")
        unique.append(first)

    positioned_lines = lines or []
    line_owners: dict[int, list[int]] = defaultdict(list)
    findings = []
    for line_index, line in enumerate(positioned_lines):
        line_box = _box(line.bbox)
        if not line_box:
            continue
        scores = []
        for candidate_index, item in enumerate(unique):
            area = _intersection_area(line_box, item["bbox"])
            line_area = max((line_box[2] - line_box[0]) * (line_box[3] - line_box[1]), 1e-8)
            candidate_area = max((item["bbox"][2] - item["bbox"][0]) * (item["bbox"][3] - item["bbox"][1]), 1e-8)
            scores.append((max(area / line_area, area / candidate_area), area, candidate_index))
        if scores:
            scores.sort(reverse=True)
            score, area, owner = scores[0]
            if score >= .12 and area > 0:
                line_owners[owner].append(line_index)
                if len(scores) > 1 and scores[1][0] >= .35 * score and scores[1][1] >= .45 * area:
                    findings.append("A source text line intersects multiple candidate cells; assigned to the strongest geometric match.")

    cells: list[Cell] = []
    occupied: set[tuple[int, int]] = set()
    row_style: dict[int, list[tuple[int, int]]] = defaultdict(list)
    for candidate_index, item in enumerate(unique):
        box = item["bbox"]
        row = max(0, min(row_count - 1, int(item.get("row", _nearest_edge(y_edges, box[1])))))
        col = max(0, min(column_count - 1, int(item.get("col", _nearest_edge(x_edges, box[0])))))
        r0 = min(row, _nearest_edge(y_edges, box[1])) if abs(y_edges[row] - box[1]) <= tolerance * 2 else row
        c0 = min(col, _nearest_edge(x_edges, box[0])) if abs(x_edges[col] - box[0]) <= tolerance * 2 else col
        r1 = max(r0 + 1, _nearest_edge(y_edges, box[3]))
        c1 = max(c0 + 1, _nearest_edge(x_edges, box[2]))
        rowspan = max(int(item.get("rowspan", 1)), min(row_count - r0, r1 - r0))
        colspan = max(int(item.get("colspan", 1)), min(column_count - c0, c1 - c0))
        rowspan, colspan = min(rowspan, row_count - r0), min(colspan, column_count - c0)
        if r0 + rowspan > row_count or c0 + colspan > column_count:
            findings.append("A candidate cell span exceeded the reconstructed grid and was clipped.")
        slots = {(r, c) for r in range(r0, r0 + rowspan) for c in range(c0, c0 + colspan)}
        if occupied & slots:
            findings.append(f"Overlapping source cell geometry at ({r0},{c0}); duplicate candidate was skipped.")
            continue
        occupied.update(slots)
        associated = [positioned_lines[index] for index in line_owners.get(candidate_index, [])]
        line_text, line_spans = _join_lines(associated, rtl)
        candidate_text = str(item.get("text", "") or "")
        text = line_text if line_text else candidate_text
        spans = line_spans if line_text else list(item.get("spans", []) or [])
        if line_text and candidate_text and " ".join(line_text.split()) != " ".join(candidate_text.split()):
            findings.append(f"Native text geometry and candidate extraction disagree in cell ({r0},{c0}); positioned text was retained.")
        cell_box = (x_edges[c0], y_edges[r0], x_edges[c0 + colspan], y_edges[r0 + rowspan])
        header = bool(item.get("header", False))
        bold_count = sum(len(span.text) for span in spans if span.bold)
        text_count = sum(len(span.text) for span in spans)
        row_style[r0].append((bold_count, text_count))
        cells.append(Cell(text, r0, c0, rowspan, colspan, header=header,
                          original_text=item.get("original_text", item.get("text")), bbox=cell_box,
                          strike=bool(item.get("strike", False)), spans=spans))

    # Preserve every genuinely empty grid slot and its geometry.
    for row in range(row_count):
        for col in range(column_count):
            if (row, col) in occupied:
                continue
            cells.append(Cell("", row, col, bbox=(x_edges[col], y_edges[row], x_edges[col + 1], y_edges[row + 1])))
            occupied.add((row, col))
    # First row remains the conservative header default; bold later rows can
    # represent multi-level headers when source typography corroborates them.
    for cell in cells:
        if cell.row == 0 and any(item.text for item in cells if item.row == 0):
            cell.header = True
    # Only rows directly below the first row can extend the header: a bold total or
    # group row further down belongs to the body and must keep its position.
    for row in sorted(row_style):
        styles = row_style[row]
        total = sum(length for _, length in styles)
        bold = sum(count for count, _ in styles)
        if row == 0:
            continue
        above = [cell for cell in cells if cell.row == row - 1]
        if not (total and bold / total >= .72 and above and all(cell.header for cell in above)):
            break
        for cell in cells:
            if cell.row == row:
                cell.header = True
    cells.sort(key=lambda cell: (cell.row, cell.col))
    grid_findings = validate_grid(cells, row_count, column_count)
    findings.extend(grid_findings)
    # Empty slots are an intentional structural result, so only overlaps and
    # out-of-range geometry remain blocking findings here.
    findings = list(dict.fromkeys(findings))
    return Reconstruction(cells, row_count, column_count,
                          (x_edges[0], y_edges[0], x_edges[-1], y_edges[-1]),
                          x_edges, y_edges, findings, evidence_source)


def _row_groups(lines: list[Line]) -> list[list[Line]]:
    valid = [line for line in lines if _box(line.bbox) and line.text.strip()]
    if not valid:
        return []
    heights = [line.bbox[3] - line.bbox[1] for line in valid]
    tolerance = max(1.5, median(heights) * .42)
    rows: list[list[Line]] = []
    for line in sorted(valid, key=lambda item: ((item.bbox[1] + item.bbox[3]) / 2, item.bbox[0])):
        placed = False
        for row in rows:
            y0 = min(item.bbox[1] for item in row)
            y1 = max(item.bbox[3] for item in row)
            overlap = min(y1, line.bbox[3]) - max(y0, line.bbox[1])
            if overlap >= -tolerance:
                row.append(line)
                placed = True
                break
        if not placed:
            rows.append([line])
    return [sorted(row, key=lambda item: item.bbox[0]) for row in rows]


def reconstruct_scanned_region(region_bbox, lines: list[Line], *, rtl: bool = False,
                               minimum_rows: int = 2, minimum_columns: int = 2) -> Reconstruction | None:
    """Reconstruct an OCR-only table when positioned OCR supplies a repeatable grid."""
    region = _box(region_bbox)
    if not region:
        return None
    selected = [line for line in lines if _box(line.bbox)
                and _intersection_area(line.bbox, region) / max((line.bbox[2] - line.bbox[0]) *
                    (line.bbox[3] - line.bbox[1]), 1e-8) >= .45]
    rows = _row_groups(selected)
    if len(rows) < minimum_rows:
        return None
    counts = Counter(len(row) for row in rows if len(row) >= minimum_columns)
    if not counts:
        return None
    columns = min(counts, key=lambda count: (-counts[count], count))
    valid_rows = [row for row in rows if len(row) >= columns]
    if len(valid_rows) < minimum_rows:
        return None
    # Select the most repeated, left-to-right text groups as column anchors.
    anchor_values = []
    for row in valid_rows:
        groups = sorted(row, key=lambda line: line.bbox[0])
        if len(groups) > columns:
            # Wrapped text in a cell is grouped by a stable left edge.
            compact = []
            for line in groups:
                if compact and abs(line.bbox[0] - compact[-1][0]) <= max(2.5, (line.bbox[3] - line.bbox[1]) * .65):
                    x0, y0, x1, y1, members = compact[-1]
                    compact[-1] = (min(x0, line.bbox[0]), min(y0, line.bbox[1]),
                                   max(x1, line.bbox[2]), max(y1, line.bbox[3]), members + [line])
                else:
                    compact.append((*line.bbox, [line]))
            groups = [group[-1] for group in compact]
        if len(groups) >= columns:
            anchor_values.append(groups[:columns])
    if len(anchor_values) < minimum_rows:
        return None
    anchors = [sum(row[col].bbox[0] for row in anchor_values) / len(anchor_values) for col in range(columns)]
    if any(right - left < 2 for left, right in zip(anchors, anchors[1:])):
        return None
    row_y = [(min(line.bbox[1] for line in row), max(line.bbox[3] for line in row)) for row in rows]
    y_edges = [region[1]]
    for (_, bottom), (top, _) in zip(row_y, row_y[1:]):
        y_edges.append(max(y_edges[-1] + .1, (bottom + top) / 2))
    y_edges.append(region[3])
    # Cell centers are the column evidence; gaps between neighboring text runs
    # are preferred for boundaries, with region limits as the outer edges.
    col_boxes = []
    for col in range(columns):
        members = [row[col] for row in anchor_values]
        col_boxes.append((median(line.bbox[0] for line in members),
                          median(line.bbox[2] for line in members),
                          median((line.bbox[0] + line.bbox[2]) / 2 for line in members)))
    x_edges = [region[0]]
    for left, right in zip(col_boxes, col_boxes[1:]):
        if left[1] < right[0]:
            edge = (left[1] + right[0]) / 2
        else:
            edge = (left[2] + right[2]) / 2
        x_edges.append(edge)
    x_edges.append(region[2])
    candidate_cells = []
    for row_index, row in enumerate(rows):
        assigned: dict[int, list[Line]] = defaultdict(list)
        for line in row:
            center = (line.bbox[0] + line.bbox[2]) / 2
            col = min(range(columns), key=lambda index: abs(col_boxes[index][2] - center))
            assigned[col].append(line)
        for col, members in assigned.items():
            text, spans = _join_lines(members, rtl)
            box = (min(line.bbox[0] for line in members), min(line.bbox[1] for line in members),
                   max(line.bbox[2] for line in members), max(line.bbox[3] for line in members))
            c0 = min(col, _nearest_edge(x_edges, box[0]))
            c1 = max(col + 1, _nearest_edge(x_edges, box[2]))
            candidate_cells.append({"row": row_index, "col": col, "rowspan": 1,
                                    "colspan": max(1, min(columns - col, c1 - c0)),
                                    "bbox": box, "text": text, "spans": spans,
                                    "header": row_index == 0})
    # Boundaries come from the repeated OCR column anchors and row bands.
    result = reconstruct_grid(region, len(rows), columns, candidate_cells, selected, rtl=rtl,
                              evidence_source="OCR line geometry",
                              x_boundaries=x_edges, y_boundaries=y_edges)
    result.findings.append("Scanned table grid inferred from OCR line geometry; verify any uncertain merged-cell boundary against the page image.")
    return result


def normalize_model_block(block: Block) -> tuple[Block, list[str]]:
    """Validate a detector/model-proposed grid without treating it as custom output."""
    if block.tag != "table" or not block.cells:
        return block, ["Table candidate contains no structured cells."]
    rows = max(cell.row + cell.rowspan for cell in block.cells)
    columns = max(cell.col + cell.colspan for cell in block.cells)
    findings = validate_grid(block.cells, rows, columns)
    if findings:
        block.source_reference.setdefault("table_reconstruction", {}).update(
            {"engine": "DocuSyncGeometryGrid/1", "status": "model-grid-invalid", "findings": findings})
    else:
        block.source_reference.setdefault("table_reconstruction", {}).update(
            {"engine": "DocuSyncGeometryGrid/1", "status": "model-grid-validated",
             "rows": rows, "columns": columns})
    return block, findings
