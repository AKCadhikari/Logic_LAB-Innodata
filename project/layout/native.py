"""Extraction from the native PDF layer (PyMuPDF): styled lines, tables, figures, strike-through, links."""
from __future__ import annotations
import bisect
from layout.model import Line, Span, Cell, Block
from utils.textutil import xml_safe, is_rtl, norm_cmp


def _is_bold(font: str, flags: int, char_flags: int = 0) -> bool:
    f = font.lower()
    # PyMuPDF's span flags describe the font; char_flags also catches bold
    # glyphs synthesized by the PDF text renderer when the embedded font name
    # does not advertise a bold face.
    return bool(flags & 16 or char_flags & 8) or any(
        k in f for k in ("bold", "black", "heavy", "semibold", "demi"))


def _is_italic(font: str, flags: int) -> bool:
    f = font.lower()
    return bool(flags & 2) or "italic" in f or "oblique" in f


def _cell_spans(page, bbox, expected_text: str) -> list[Span]:
    """Keep native run styling when the PDF's logical cell text aligns exactly."""
    try:
        data = page.get_text("dict", clip=bbox)
    except (RuntimeError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    styled_chars = []
    for block in data.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line_index, line in enumerate(block.get("lines", [])):
            if line_index and styled_chars and not styled_chars[-1][0].isspace():
                styled_chars.append((" ", {}))
            for item in line.get("spans", []):
                text = item.get("text", "")
                font = str(item.get("font", ""))
                flags = int(item.get("flags", 0))
                style = {"size": float(item.get("size", 0) or 0),
                         "bold": _is_bold(font, flags, int(item.get("char_flags", 0) or 0)),
                         "italic": _is_italic(font, flags), "font": font,
                         "serif": bool(flags & 4)}
                styled_chars.extend((char, style) for char in text)
    normalized = []
    for char, style in styled_chars:
        if char.isspace():
            if normalized and normalized[-1][0] != " ":
                normalized.append((" ", normalized[-1][1]))
        else:
            normalized.append((char, style))
    if normalized and normalized[-1][0] == " ":
        normalized.pop()
    if "".join(char for char, _ in normalized) != expected_text:
        return []
    spans = []
    for char, style in normalized:
        if spans and all(getattr(spans[-1], key) == value for key, value in style.items()):
            spans[-1].text += char
        else:
            spans.append(Span(text=char, **style))
    return spans


def _hsegments(page, limit=4000):
    """Thin horizontal strokes (candidate strike-through / rules): list of (x0, x1, y)."""
    segs = []
    try:
        for d in page.get_drawings()[:limit]:
            for it in d.get("items", []):
                if it[0] == "l":
                    p1, p2 = it[1], it[2]
                    if abs(p1.y - p2.y) < 0.8 and abs(p1.x - p2.x) > 2:
                        segs.append((min(p1.x, p2.x), max(p1.x, p2.x), p1.y))
                elif it[0] == "re":
                    r = it[1]
                    if r.height < 1.2 and r.width > 2:
                        segs.append((r.x0, r.x1, (r.y0 + r.y1) / 2))
    except Exception:
        pass
    return segs


def extract_lines(page) -> list[Line]:
    import pymupdf
    # Match page diagnostics: unknown character maps must become replacement
    # characters instead of private CID glyphs or control codes.
    flags = pymupdf.TEXTFLAGS_TEXT & ~pymupdf.TEXT_USE_CID_FOR_UNKNOWN_UNICODE
    d = page.get_text("dict", flags=flags)
    links = []
    try:
        links = [(pymupdf.Rect(l["from"]), l["uri"]) for l in page.get_links() if l.get("uri") and l.get("from")]
    except Exception:
        pass
    segs = _hsegments(page)
    out: list[Line] = []
    for block_index, b in enumerate(d.get("blocks", [])):
        if b.get("type") != 0:
            continue
        for ln in b.get("lines", []):
            spans, texts = [], []
            sizes, bold_chars, ital_chars, tot = [], 0, 0, 0
            lh = ln["bbox"][3] - ln["bbox"][1]
            base_y = ln.get("bbox")[3]
            main = max(ln["spans"], key=lambda s: (s["size"], len(s["text"].strip())), default=None)
            maxsize = main["size"] if main else 10
            baseline = main["origin"][1] if main else ln["bbox"][3]
            for s in ln["spans"]:
                t = xml_safe(s["text"])
                if not t:
                    continue
                n = len(t.strip()) or 0
                char_flags = s.get("char_flags", 0)
                bold, ital = _is_bold(s["font"], s["flags"], char_flags), _is_italic(s["font"], s["flags"])
                small = s["size"] < 0.85 * maxsize and len(t.strip()) <= 6 and len(ln["spans"]) > 1
                sup = bool(s["flags"] & 1) or (small and s["origin"][1] < baseline - 0.2 * maxsize)
                sub = small and (not sup) and s["origin"][1] > baseline + 0.1 * maxsize
                sb = pymupdf.Rect(s["bbox"])
                strike = False
                underline = bool(char_flags & 2)
                if sb.width > 2:
                    mid_lo, mid_hi = sb.y0 + 0.38 * sb.height, sb.y0 + 0.68 * sb.height
                    underline_tolerance = max(1.5, 0.12 * s["size"])
                    span_baseline = s["origin"][1]
                    for x0, x1, y in segs:
                        if mid_lo <= y <= mid_hi and min(x1, sb.x1) - max(x0, sb.x0) >= 0.7 * sb.width:
                            strike = True
                        if (0.02 * s["size"] <= y - span_baseline <= 0.24 * s["size"]
                                and abs(x0 - sb.x0) <= underline_tolerance
                                and abs(x1 - sb.x1) <= underline_tolerance):
                            underline = True
                        if strike and underline:
                            break
                href = ""
                for r, uri in links:
                    if r.intersects(sb):
                        href = uri; break
                font_name = s["font"].lower().replace("-", "").replace(" ", "")
                sans = any(name in font_name for name in ("sans", "verdana", "arial", "helvetica", "calibri"))
                spans.append(Span(text=t, size=s["size"], bold=bold, italic=ital, sup=sup, sub=sub,
                                  strike=strike, link=href, font=s["font"], serif=bool(s["flags"] & 4) and not sans,
                                  small_caps="smallcap" in font_name, underline=underline,
                                  color=f"#{s['color']:06x}" if isinstance(s.get("color"), int) else None))
                texts.append(t)
                tot += n; sizes.append((s["size"], n))
                bold_chars += n if bold else 0; ital_chars += n if ital else 0
            text = "".join(texts)
            if not text.strip():
                continue
            wsz = sum(a * b for a, b in sizes) / max(sum(b for _, b in sizes), 1)
            out.append(Line(text=text.rstrip(), bbox=tuple(ln["bbox"]), size=wsz, bold=tot > 0 and bold_chars / tot > 0.6,
                            italic=tot > 0 and ital_chars / tot > 0.6, spans=spans, source="native", rtl=is_rtl(text),
                            grp=block_index,
                            original_text="".join(span["text"] for span in ln["spans"]),
                            writing_mode="vertical" if ln.get("wmode") == 1 else "horizontal"))
    distinct = {}
    for line in out:
        key = (line.text, tuple(round(value * 2) for value in line.bbox))
        distinct.setdefault(key, line)
    return list(distinct.values())


def recover_running_text(page, recognized: list[Line], band: float) -> list[Line]:
    """Replace corroborated OCR in the margins with the original decoded lines."""
    from rapidfuzz import fuzz
    from utils.textutil import norm_cmp

    opaque_fonts = {entry[3] for entry in page.get_fonts() if entry[2] == "Type3"}
    height = page.rect.height
    threshold = height * band
    native = [line for line in extract_lines(page)
              if (line.bbox[1] < threshold or line.bbox[3] > height - threshold)
              and line.spans and all(span.font not in opaque_fonts for span in line.spans)]
    if not native:
        return recognized
    used = set()
    merged = []
    for line in recognized:
        x0, y0, x1, y1 = line.bbox
        near = [(i, other) for i, other in enumerate(native) if i not in used
                and min(y1, other.bbox[3]) > max(y0, other.bbox[1])
                and min(x1, other.bbox[2]) > max(x0, other.bbox[0])]
        if line.rtl:
            merged.append(line)
            continue
        combined = " ".join(other.text for _, other in sorted(near, key=lambda pair: pair[1].bbox[0]))
        if combined and fuzz.ratio(norm_cmp(combined), norm_cmp(line.text)) >= 88:
            merged.extend(other for _, other in near)
            used.update(i for i, _ in near)
        else:
            merged.append(line)
    return merged


def _fully_struck_cell(cell_bbox, text: str, lines: list[Line]) -> bool:
    """Mark a cell deleted only when one fully contained, exactly matching line is struck."""
    import pymupdf

    expected = norm_cmp(text)
    if not expected:
        return False
    cell = pymupdf.Rect(cell_bbox)
    matching = []
    for line in lines:
        styled = [span for span in line.spans if span.text.strip()]
        if not styled or not all(span.strike for span in styled) or norm_cmp(line.text) != expected:
            continue
        box = pymupdf.Rect(line.bbox)
        intersection = cell & box
        if not intersection.is_empty and intersection.get_area() >= .9 * max(box.get_area(), 1e-6):
            matching.append(line)
    return len(matching) == 1


def extract_tables(page, settings, regions=(), lines=None) -> list[Block]:
    """Real tables with row/col spans derived from the cell grid. Conservative to avoid false positives."""
    from layout.region_association import coverage

    found_tables = []
    if len(page.get_drawings()) >= 4:
        try:
            try:
                found = page.find_tables(use_layout=False)
                if not found.tables:
                    found = page.find_tables()
            except TypeError:
                found = page.find_tables()
            found_tables.extend((table, False) for table in found.tables)
        except (RuntimeError, ValueError):
            pass
    for region in regions:
        if (region["class_name"] != "table" or region["confidence"] < .65 or page.rotation
                or any(coverage(table.bbox, region["bbox"]) > .7 for table, _ in found_tables)):
            continue
        try:
            found = page.find_tables(clip=region["bbox"], strategy="text")
            found_tables.extend((table, True) for table in found.tables)
        except (RuntimeError, TypeError, ValueError):
            continue
    W, H = page.rect.width, page.rect.height
    res = []
    for t, inferred in found_tables:
        cells = [c for c in (t.cells or []) if c]
        if len(cells) < 4:
            continue
        x0, y0, x1, y1 = t.bbox
        if (x1 - x0) * (y1 - y0) > 0.9 * W * H:
            continue
        xs = sorted({round(c[0], 0) for c in cells} | {round(c[2], 0) for c in cells})
        ys = sorted({round(c[1], 0) for c in cells} | {round(c[3], 0) for c in cells})
        def merge(vals):
            out = []
            for v in vals:
                if not out or v - out[-1] > 2:
                    out.append(v)
            return out
        xs, ys = merge(xs), merge(ys)
        if len(xs) < 3 or len(ys) < 3:
            continue
        def idx(edges, v):
            i = bisect.bisect_left(edges, v - 2.5)
            return min(max(i, 0), len(edges) - 1)
        grid_cells = []
        for c in cells:
            c0, c1 = idx(xs, c[0]), idx(xs, c[2])
            r0, r1 = idx(ys, c[1]), idx(ys, c[3])
            raw = page.get_text("text", clip=(c[0], c[1], c[2], c[3]))
            txt = " ".join(raw.split())
            strike = _fully_struck_cell(c, txt, lines or [])
            normalized = xml_safe(txt)
            grid_cells.append(Cell(text=normalized, row=r0, col=c0, rowspan=max(1, r1 - r0),
                                   colspan=max(1, c1 - c0), original_text=raw, bbox=tuple(c), strike=strike))
            grid_cells[-1].spans = _cell_spans(page, c, normalized)
        if inferred:
            grid_cells = _remove_table_spacers(grid_cells)
        if not grid_cells:
            continue
        nonempty = sum(1 for c in grid_cells if c.text) / len(grid_cells)
        nrows = max(c.row + c.rowspan for c in grid_cells)
        if nonempty < 0.3 or nrows < 2:
            continue
        for c in grid_cells:
            if c.row == 0 and nrows >= 2:
                c.header = True
        grid_cells.sort(key=lambda c: (c.row, c.col))
        res.append(_application_grid(tuple(t.bbox), grid_cells, inferred)
                   or Block(tag="table", bbox=tuple(t.bbox), cells=grid_cells, kind="table"))
    return res


def _application_grid(bbox, cells, inferred):
    """Rebuild the table grid with the application's own geometry reconstruction.

    PyMuPDF only proposes the region and candidate cell rectangles. Boundaries,
    spans, empty positions and occupancy are derived and checked here. The
    candidate grid is kept unchanged when the reconstruction cannot account for
    every source cell, so no text is dropped.
    """
    from collections import Counter
    from layout.table_reconstruction import reconstruct_grid

    rows = max(cell.row + cell.rowspan for cell in cells)
    columns = max(cell.col + cell.colspan for cell in cells)
    evidence = [{"row": cell.row, "col": cell.col, "rowspan": cell.rowspan, "colspan": cell.colspan,
                 "bbox": cell.bbox, "text": cell.text, "original_text": cell.original_text,
                 "header": cell.header, "strike": cell.strike, "spans": cell.spans} for cell in cells]
    try:
        grid = reconstruct_grid(bbox, rows, columns, evidence,
                                evidence_source="text-inferred cell geometry" if inferred
                                else "ruled cell geometry")
    except (TypeError, ValueError):
        return None
    blocking = [finding for finding in grid.findings
                if "verlap" in finding or "exceed" in finding or "unoccupied" in finding]
    if blocking or Counter(cell.text for cell in grid.cells if cell.text) != Counter(
            cell.text for cell in cells if cell.text):
        return None
    return grid.as_block(source="native")


def _remove_table_spacers(cells):
    """Whitespace-only rows from the text finder have no physical row border."""
    occupied = sorted({row for cell in cells if cell.text for row in range(cell.row, cell.row + cell.rowspan)})
    indices = {row: index for index, row in enumerate(occupied)}
    kept = []
    for cell in cells:
        rows = [indices[row] for row in range(cell.row, cell.row + cell.rowspan) if row in indices]
        if rows:
            cell.row, cell.rowspan = rows[0], len(rows)
            kept.append(cell)
    return kept


def extract_figures(page, settings, table_boxes, lines=None, *, issues=None) -> list[Block]:
    from hashlib import sha256
    import pymupdf
    from layout.reconstruct import CAPTION_RE, TABLE_WORDS
    W, H = page.rect.width, page.rect.height
    figs: list[Block] = []
    mn = settings.figure_min_pt
    def inside_table(r):
        return any(pymupdf.Rect(tb).contains(r) or pymupdf.Rect(tb).intersect(r).get_area() > 0.6 * r.get_area() for tb in table_boxes)
    def record_issue(stage, error):
        if issues is not None:
            issues.append({"stage": stage, "error_type": type(error).__name__,
                           "message": str(error)[:500] or "No error detail was provided."})

    try:
        infos = page.get_image_info(xrefs=True)
    except Exception as error:
        record_issue("raster_images", error)
        infos = []
    page_rect = page.rect
    # Image placement boxes are reported in the unrotated PDF coordinate space.
    # Clip there, and use the rotated display box only for page-coverage checks.
    source_rect = page.rect * page.derotation_matrix
    captions = [line for line in lines or [] if CAPTION_RE.match(line.text) and not TABLE_WORDS.match(line.text)]

    def compact_figure(rect):
        return min(rect.width, rect.height) >= 16 and any(
            rect.x0 < line.bbox[2] and rect.x1 > line.bbox[0]
            and (0 <= line.bbox[1] - rect.y1 <= max(24, 2 * line.size)
                 or 0 <= rect.y0 - line.bbox[3] <= max(24, 2 * line.size))
            for line in captions)

    def text_overlap(r):
        if not lines:
            return 0.0, 0
        tot, n = 0.0, 0
        for l in lines:
            ir = pymupdf.Rect(l.bbox).intersect(r)
            if not ir.is_empty:
                tot += ir.get_area(); n += 1
        return tot / max(r.get_area(), 1.0), n
    for index, image in enumerate(infos):
        try:
            raw_box = pymupdf.Rect(image["bbox"])
            display_box = (raw_box * page.rotation_matrix).intersect(page_rect)
            if display_box.get_area() > 0.92 * max(page_rect.get_area(), 1.0):
                # Scanned/rotated page backdrops are not figure objects. Treating
                # them as figures duplicates the OCR text and creates an invalid
                # crop because the scan lies in the unrotated page coordinate space.
                continue
            r = raw_box.intersect(source_rect)                       # clip in source coordinates
            if r.is_empty:
                continue
            ov, nl = text_overlap(r)
            if nl >= 3 and ov > 0.10:                                # image under real text = scanned text strip, not a figure
                continue
            if ((min(r.width, r.height) < mn and not compact_figure(r)) or r.get_area() > 0.92 * W * H
                    or inside_table(r)):
                continue
            figs.append(Block(tag="figure", bbox=tuple(r), kind="figure", cls="raster",
                              fingerprint=image.get("digest", b"").hex(),
                              source_reference={"image": {"xref": image.get("xref"), "width": image.get("width"),
                                                          "height": image.get("height")}}))
        except Exception as error:
            record_issue(f"raster_image_{index + 1}", error)
    try:
        for r in page.cluster_drawings():
            r = pymupdf.Rect(r).intersect(page_rect)
            if (r.is_empty or (min(r.width, r.height) < mn * 1.5 and not compact_figure(r)) or r.get_area() > 0.85 * W * H
                    or inside_table(r)):
                continue
            if any(pymupdf.Rect(f.bbox).intersect(r).get_area() > 0.5 * r.get_area() for f in figs):
                continue
            ov, nl = text_overlap(r)
            if nl >= 6 and ov > 0.25:                            # frame/box around running text
                continue
            preview = page.get_pixmap(matrix=pymupdf.Matrix(0.5, 0.5), clip=r,
                                      colorspace=pymupdf.csGRAY) if r.get_area() < 4_000_000 else None
            figs.append(Block(tag="figure", bbox=tuple(r), kind="figure", cls="vector",
                              fingerprint=sha256(preview.samples).hexdigest() if preview else ""))
    except Exception as error:
        record_issue("vector_drawings", error)
    return figs


def suppress_page_background_images(ir):
    """Remove already-cached full-page scan backdrops misclassified as figures."""
    import pymupdf

    suppressed = []
    try:
        with pymupdf.open(ir.path) as pdf:
            for page_ir in ir.pages:
                if not 1 <= page_ir.n <= len(pdf):
                    continue
                page = pdf[page_ir.n - 1]
                rect = page.rect
                dominant = set()
                try:
                    for image in page.get_image_info(xrefs=True):
                        xref = image.get("xref")
                        if not xref:
                            continue
                        display = (pymupdf.Rect(image["bbox"]) * page.rotation_matrix).intersect(rect)
                        if display.get_area() > 0.92 * max(rect.get_area(), 1.0):
                            dominant.add(int(xref))
                except (RuntimeError, ValueError, KeyError, TypeError):
                    continue
                retained = []
                for block in page_ir.blocks:
                    image = block.source_reference.get("image", {})
                    xref = image.get("xref")
                    if block.tag == "figure" and xref and int(xref) in dominant:
                        suppressed.append({"page": page_ir.n, "xref": int(xref),
                                           "reason": "The source image covers the rotated page and is a scan backdrop, not a figure."})
                    else:
                        retained.append(block)
                page_ir.blocks[:] = retained
    except (OSError, RuntimeError, ValueError):
        return []
    return suppressed
