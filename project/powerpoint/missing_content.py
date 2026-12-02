"""Restore clearly missing slide body text from the paired PDF extraction."""
from __future__ import annotations

from copy import deepcopy
import re

from lxml import etree
from pptx.oxml.ns import qn
from rapidfuzz import fuzz
from utils.textutil import match_normalize

BODY_NAMES = {"box1", "box2", "box3", "content", "body", "text"}
IGNORED_NAMES = {"title", "breadcrumb", "footer", "slide-number", "caption"}
EMU_PER_INCH = 914400
A14 = "http://schemas.microsoft.com/office/drawing/2010/main"
MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"


def _title(value: str) -> str:
    value = re.sub(r"\s*\((?:cont\.?|continued)\)\s*$", "", value, flags=re.I)
    return re.sub(r"[^\w]+", "", match_normalize(value))


def _plain(value: str) -> str:
    return re.sub(r"[^\w]+", "", match_normalize(value))


def _blocks(ir):
    rows = []
    for page in ir.pages:
        for index, block in enumerate(page.blocks):
            level = int(block.tag[1]) if re.fullmatch(r"h[1-6]", block.tag or "") else None
            rows.append({"page": page.n, "index": index, "block": block, "level": level,
                         "section": (), "page_height": page.height, "page_width": page.width})
    stack = []
    for row in rows:
        if row["level"] is not None:
            level = row["level"]
            stack = [(depth, value) for depth, value in stack if depth < level]
            stack.append((level, row["block"].text.strip()))
        row["section"] = tuple(value for _, value in stack)
    return rows


def _headings(rows, title):
    target = _title(title)
    if not target:
        return []
    return [index for index, row in enumerate(rows)
            if row["level"] is not None and _title(row["block"].text) == target]


def _section_rows(rows, heading_index):
    heading = rows[heading_index]
    level = heading["level"]
    selected = []
    for row in rows[heading_index + 1:]:
        if row["level"] is not None and row["level"] <= level:
            break
        selected.append(row)
    return selected


def _formula_text(text: str) -> str:
    """Turn common OCR LaTeX commands into legible, source-grounded plain text."""
    value = text.replace("\\overrightarrow", "\\vec")
    value = re.sub(r"\\(?:vec|mathrm|text)\s*\{([^{}]*)\}",
                   lambda match: match[1] + ("⃗" if match[0].startswith("\\vec") else ""), value)
    replacements = {
        r"\cdot": "·", r"\times": "×", r"\leq": "≤", r"\geq": "≥",
        r"\neq": "≠", r"\in": "∈", r"\rho": "ρ", r"\pi": "π",
        r"\lambda": "λ", r"\rightarrow": "→", r"\left": "", r"\right": "",
        r"\displaystyle": "", r"\begin{array}{l l}": "", r"\end{array}": "",
        r"\begin{array}{ll}": "", r"\\": " ; ", r"\{": "{", r"\}": "}",
    }
    for old, new in replacements.items():
        value = value.replace(old, new)
    value = re.sub(r"\\sqrt\s*\{([^{}]*)\}", r"√(\1)", value)
    value = re.sub(r"\\frac\s*\{([^{}]*)\}\s*\{([^{}]*)\}", r"(\1)/(\2)", value)
    value = re.sub(r"\\(?:begin|end)\s*\{[^{}]*\}", "", value)
    value = value.replace("\\", "")
    value = re.sub(r"[{}]", "", value)
    value = re.sub(r"(\d)\.\s*((?:\d\s*)+)", lambda match: match[1] + "." + re.sub(r"\s+", "", match[2]), value)
    value = re.sub(r"(?<=\d)\s+(?=\d)", "", value)
    value = value.replace("sqrt", "√")
    value = re.sub(r"\s+", " ", value)
    return value.strip()


def _content(row):
    block = row["block"]
    if block.tag in {"header", "footer", "page_number", "date"}:
        return ""
    text = (block.text or "").strip()
    if not text and block.caption:
        text = block.caption.strip()
    if not text:
        return ""
    if block.kind == "equation" or (block.tag == "figure" and text):
        return _formula_text(text)
    if block.kind == "pseudocode":
        return text
    if block.tag in {"p", "li", "figcaption"}:
        return " ".join(text.split())
    if block.tag in {"ul", "ol"}:
        return "\n".join("• " + " ".join(item.text.split()) for item in block.children if item.text.strip())
    return ""


def _body_shapes(slide):
    result = []
    for shape in slide.shapes:
        name = shape.name.strip().casefold()
        if name in IGNORED_NAMES or name.startswith("footer") or name.startswith("slide-number"):
            continue
        if shape.has_text_frame and shape.text.strip():
            result.append(shape)
    return result


def compatibility_body_text(slide) -> list[str]:
    """Read body content in DrawingML choices python-pptx leaves out of slide.shapes."""
    texts = []
    for alternate in slide._element.iter(f"{{{MC}}}AlternateContent"):
        choice = next((child for child in alternate if child.tag == f"{{{MC}}}Choice"), None)
        if choice is None:
            continue
        for shape in choice.iter(qn("p:sp")):
            marker = shape.find(".//" + qn("p:cNvPr"))
            name = marker.get("name", "").strip().casefold() if marker is not None else ""
            if name not in BODY_NAMES:
                continue
            value = " ".join(node.text or "" for node in shape.iter()
                              if node.tag in {qn("a:t"), qn("m:t")}).strip()
            if value and value != "\u00a0":
                texts.append(value)
    return texts


def has_compatibility_body(slide) -> bool:
    """True when a body shape exists in an AlternateContent choice, even if it's equation-only."""
    return bool(compatibility_body_text(slide))


def _missing_targets(deck):
    targets = []
    for number, slide in enumerate(deck.slides, 1):
        title = slide.shapes.title.text.strip() if slide.shapes.title else ""
        if not title:
            continue
        shapes = _body_shapes(slide)
        names = {shape.name.strip().casefold() for shape in shapes}
        gap = "box1" not in names and any(re.fullmatch(r"box[2-9]\d*", name) for name in names)
        empty = not shapes
        has_visual_content = any(shape.shape_type in {13, 3, 6} or shape.has_table or shape.has_chart
                                 for shape in slide.shapes)
        if has_compatibility_body(slide):
            # python-pptx excludes mc:AlternateContent from slide.shapes. Its Choice can
            # already contain the authoritative body (including only an Office equation),
            # so adding a regular text box here would render on top of the original.
            continue
        if empty and has_visual_content:
            continue
        if empty or gap:
            targets.append({"number": number, "slide": slide, "title": title,
                            "gap": gap, "existing": shapes})
    return targets


def _has_source_match(text, bodies):
    candidate = _plain(text)
    if len(candidate) < 28:
        return False
    for body in bodies:
        value = _plain(body)
        if len(value) < 28:
            continue
        if candidate in value or value in candidate:
            return True
        if fuzz.partial_ratio(candidate, value) >= 78:
            return True
    return False


def _frame(target, donor, footer_top):
    top = donor.top
    left, width = donor.left, donor.width
    existing = target["existing"]
    next_box = next((shape for shape in existing if shape.name.strip().casefold() == "box2"), None)
    if next_box is not None:
        height = max(EMU_PER_INCH * 0.55, next_box.top - top - int(EMU_PER_INCH * .18))
    else:
        height = max(EMU_PER_INCH * .8, footer_top - top - int(EMU_PER_INCH * .3))
        height = min(height, int(EMU_PER_INCH * 5.45))
    return left, top, width, height


def _fresh_shape(target, donor, shape_id, lines, frame, *, bullet=True, font_scale=100000,
                 formula_sources=None):
    shape = deepcopy(donor._element)
    nonvisual = shape.find("./" + qn("p:nvSpPr") + "/" + qn("p:cNvPr"))
    if nonvisual is None:
        return None
    nonvisual.set("id", str(shape_id))
    nonvisual.set("name", "box1")
    props = shape.find(qn("p:spPr"))
    transform = props.find(qn("a:xfrm")) if props is not None else None
    if transform is None:
        return None
    left, top, width, height = frame
    offset, extent = transform.find(qn("a:off")), transform.find(qn("a:ext"))
    offset.set("x", str(left)); offset.set("y", str(top))
    extent.set("cx", str(width)); extent.set("cy", str(height))
    text_body = shape.find(qn("p:txBody"))
    body_pr = text_body.find(qn("a:bodyPr"))
    if body_pr is not None:
        for fit in list(body_pr):
            if fit.tag in {qn("a:noAutofit"), qn("a:spAutoFit"), qn("a:normAutofit")}:
                body_pr.remove(fit)
        body_pr.append(etree.Element(qn("a:normAutofit"), fontScale=str(font_scale), lnSpcReduction="15000"))
    paragraphs = text_body.findall(qn("a:p"))
    if not paragraphs:
        return None
    prototype = paragraphs[0]
    end_run = prototype.find(qn("a:endParaRPr"))
    run = prototype.find(qn("a:r"))
    if run is None:
        return None
    run_props = run.find(qn("a:rPr"))
    for paragraph in paragraphs:
        text_body.remove(paragraph)
    for line in lines:
        paragraph = deepcopy(prototype)
        equation_source = (formula_sources or {}).get(line)
        equation_math = None
        if equation_source:
            try:
                from powerpoint.formulas import latex_tokens, native_equation

                tokens = latex_tokens(equation_source)
                equation_math = native_equation(equation_source, tokens) if tokens else None
                if equation_math is not None:
                    for math_run in equation_math.iter(qn("m:r")):
                        props = etree.Element(qn("a:rPr"), sz="1650")
                        etree.SubElement(props, qn("a:latin"), typeface="Cambria Math")
                        math_run.insert(0, props)
            except (ImportError, TypeError, ValueError, RecursionError):
                equation_math = None
        for child in list(paragraph):
            if child.tag != qn("a:pPr") and child.tag != qn("a:endParaRPr"):
                paragraph.remove(child)
        paragraph_props = paragraph.find(qn("a:pPr"))
        if paragraph_props is not None:
            if not bullet or equation_math is not None:
                for child in list(paragraph_props):
                    if child.tag in {qn("a:buNone"), qn("a:buChar"), qn("a:buAutoNum"), qn("a:buBlip"),
                                     qn("a:buClr"), qn("a:buFont")}:
                        paragraph_props.remove(child)
                paragraph_props.set("marL", "0")
                paragraph_props.set("indent", "0")
                etree.SubElement(paragraph_props, qn("a:buNone"))
                before = paragraph_props.find(qn("a:spcBef"))
                if before is not None:
                    paragraph_props.remove(before)
            if equation_math is not None:
                paragraph_props.set("algn", "ctr")
        new_run = etree.Element(qn("a:r"))
        if equation_math is None and run_props is not None:
            copied_props = deepcopy(run_props)
            if font_scale != 100000:
                copied_props.set("sz", str(round(int(copied_props.get("sz", "2000")) * font_scale / 100000)))
            new_run.append(copied_props)
        if equation_math is not None:
            zone = etree.Element(f"{{{A14}}}m", nsmap={"a14": A14})
            etree.SubElement(zone, qn("m:oMathPara")).append(equation_math)
            paragraph.insert(1 if paragraph.find(qn("a:pPr")) is not None else 0, zone)
        else:
            text_node = etree.SubElement(new_run, qn("a:t"))
            text_node.text = line
            if line[:1].isspace() or line[-1:].isspace():
                text_node.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
            paragraph.insert(1 if paragraph.find(qn("a:pPr")) is not None else 0, new_run)
        if end_run is not None and paragraph.find(qn("a:endParaRPr")) is None:
            paragraph.append(deepcopy(end_run))
        text_body.append(paragraph)
    return shape


def _source_record(target, rows, content, document):
    pages = sorted({row["page"] for row in rows})
    refs = []
    for row in rows:
        block = row["block"]
        refs.append({"page": row["page"], "text": block.text or block.caption,
                     "kind": block.kind, "bbox": block.bbox,
                     "extraction": block.source, "ocr_engine": block.ocr_engine or None,
                     "block_id": block.source_reference.get("block_id")})
    return {"document": document, "slide": target["number"], "shape": "box1",
            "change_type": "missing_slide_content", "old": "", "new": content,
            "old_content": "", "new_content": content, "confidence": .72,
            "action": "applied", "recommended_action": "visual review",
            "reason": "Restored the missing body text from matching PDF sections and page evidence. OCR-derived passages still need a visual check.",
            "source": {"pages": pages, "blocks": refs}}


def _split_rows(targets, rows):
    """Partition a repeated section across its continuation slides without duplicating source blocks."""
    if len(targets) == 1:
        return {targets[0]["number"]: rows}
    if not rows:
        return {}
    pages = {row["page"] for row in rows}
    if len(pages) == 1:
        page_height = rows[0]["page_height"]
        top = min((row["block"].bbox or [0, 0, 0, 0])[1] for row in rows)
        bottom = max((row["block"].bbox or [0, 0, 0, 0])[3] for row in rows)
        extent = max(1, bottom - top)
        result = {target["number"]: [] for target in targets}
        for row in rows:
            box = row["block"].bbox or [0, top, 0, top]
            center = ((box[1] + box[3]) / 2 - top) / extent
            slot = min(len(targets) - 1, int(center * len(targets)))
            result[targets[slot]["number"]].append(row)
        return result
    # When a section crosses a page, keep a final standalone equation on its continuation slide.
    result = {target["number"]: [] for target in targets}
    if len(targets) == 2 and rows[-1]["block"].kind == "equation":
        result[targets[0]["number"]] = rows[:-1]
        result[targets[1]["number"]] = rows[-1:]
        return result
    for index, row in enumerate(rows):
        slot = min(len(targets) - 1, index * len(targets) // len(rows))
        result[targets[slot]["number"]].append(row)
    return result


def _inferred_page(target, alignments):
    number = target["number"]
    own = alignments[number - 1] if number <= len(alignments) else {}
    if own.get("speaker_note_pages"):
        return min(own["speaker_note_pages"])
    if own.get("visible_anchor_pages"):
        return min(own["visible_anchor_pages"])
    previous = alignments[number - 2] if number > 1 else {}
    following = alignments[number] if number < len(alignments) else {}
    before = set(previous.get("speaker_note_pages", [])) | set(previous.get("visible_anchor_pages", []))
    after = set(following.get("speaker_note_pages", [])) | set(following.get("visible_anchor_pages", []))
    shared = before & after
    if shared:
        return max(shared)
    if before and after:
        return max(before) if previous.get("has_visual_content") else min(after)
    # A missing continuation slide between two source-page anchors belongs to the preceding page.
    if before:
        return max(before)
    if after:
        return min(after)
    return None


def recover_missing_content(ir, deck, alignments):
    """Add source-backed body boxes only where a repeated section strongly identifies the gap."""
    rows = _blocks(ir)
    targets = _missing_targets(deck)
    if not targets:
        return [], {}
    donor_candidates = []
    for slide_number, slide in enumerate(deck.slides, 1):
        shape = next((item for item in slide.shapes if item.name.strip().casefold() == "box1"
                      and item.has_text_frame and item.text.strip()), None)
        if shape is None or not shape.text_frame.paragraphs:
            continue
        paragraph = shape.text_frame.paragraphs[0]
        run = paragraph.runs[0] if paragraph.runs else None
        size = run.font.size.pt if run and run.font.size else 0
        props = paragraph._p.pPr
        has_bullet = props is not None and any(child.tag in {qn("a:buChar"), qn("a:buAutoNum")}
                                                for child in props)
        score = min(len(shape.text), 500) / 10 + (30 if has_bullet else 0) + (20 if size >= 18 else 0)
        donor_candidates.append((score, slide_number, shape))
    donor = max(donor_candidates, default=(0, 0, None), key=lambda item: item[0])[2]
    if donor is None:
        return [], {}

    all_bodies = [shape.text for slide in deck.slides for shape in slide.shapes
                  if shape.has_text_frame and shape.text.strip() and
                  shape.name.strip().casefold() not in {"title", "breadcrumb", "footer", "slide-number"}]
    all_bodies.extend(text for slide in deck.slides for text in compatibility_body_text(slide))
    target_groups = {}
    for target in targets:
        key = _title(target["title"])
        target_groups.setdefault(key, []).append(target)
    planned = {}
    handled = set()

    # Recover a split algorithm only when the next slide contains the second body box,
    # which gives a clear source and layout boundary for the two missing first boxes.
    algorithm_targets = [target for target in targets if "methodology" in _title(target["title"])]
    algorithm_row = next((row for row in rows if row["block"].kind == "pseudocode"), None)
    caption_row = next((row for row in rows if row["block"].kind == "algorithm_caption"), None)
    by_number = {target["number"]: target for target in algorithm_targets}
    for target in algorithm_targets:
        previous_target = by_number.get(target["number"] - 1)
        if (target["gap"] and previous_target and not previous_target["gap"] and
                algorithm_row and caption_row and
                _title(previous_target["title"]) == _title(target["title"])):
            lines = (algorithm_row["block"].text or "").splitlines()
            footer = next((shape.top for shape in previous_target["slide"].shapes
                           if shape.name.strip().casefold() == "footer"), int(EMU_PER_INCH * 7.1))
            first_frame = _frame(previous_target, donor, footer)
            second_frame = _frame(target, donor, footer)
            ratio = first_frame[3] / max(1, first_frame[3] + second_frame[3])
            cut = max(1, min(len(lines) - 1, round(len(lines) * ratio)))
            planned[previous_target["number"]] = ([caption_row, algorithm_row],
                                                   [caption_row["block"].text.strip(), *lines[:cut]],
                                                   [caption_row, algorithm_row])
            planned[target["number"]] = ([], lines[cut:], [algorithm_row])
            handled.update((previous_target["number"], target["number"]))
            break

    # Exact PDF headings anchor a section; continuation slides share that section and
    # receive non-overlapping pieces based on source reading order and page geometry.
    contiguous_groups = []
    for group in target_groups.values():
        ordered = sorted(group, key=lambda item: item["number"])
        run = []
        for item in ordered:
            if run and item["number"] != run[-1]["number"] + 1:
                contiguous_groups.append(run)
                run = []
            run.append(item)
        if run:
            contiguous_groups.append(run)
    for group in contiguous_groups:
        open_group = [target for target in group if target["number"] not in handled]
        if not open_group:
            continue
        heading_ids = _headings(rows, open_group[0]["title"])
        if not heading_ids:
            continue
        heading_index = heading_ids[0]
        section = _section_rows(rows, heading_index)
        section = [row for row in section if _content(row)]
        if not section:
            continue
        # A title's primary slide uses the PDF page carrying its heading. Continuation
        # slides without a matching heading use their neighboring source-page anchors.
        if len(open_group) == 1 and not re.search(r"\((?:cont\.?|continued)\)", open_group[0]["title"], re.I):
            heading_page = rows[heading_index]["page"]
            section = [row for row in section if row["page"] == heading_page]
        elif len(open_group) == 1:
            wanted_page = _inferred_page(open_group[0], alignments)
            if wanted_page:
                section = [row for row in section if row["page"] == wanted_page]
        if len(open_group) > 1:
            distributed = _split_rows(open_group, sorted(section, key=lambda row: (row["page"],
                                  (row["block"].bbox or [0, 0, 0, 0])[1])))
        else:
            distributed = {open_group[0]["number"]: section}
        for target in open_group:
            selected = distributed.get(target["number"], [])
            selected = [row for row in selected if row["block"].kind not in {"pseudocode", "algorithm_caption"}]
            # Remove passages already present elsewhere in the deck.
            selected = [row for row in selected if not _has_source_match(_content(row), all_bodies)]
            if selected:
                kept = []
                for row in selected:
                    text = _content(row)
                    if text[:1].islower() and row["index"] == 1:
                        preceding = next((prior for prior in rows if prior["page"] == row["page"] - 1 and
                                          prior["block"].tag in {"p", "li"}), None)
                        if preceding and _has_source_match(_content(preceding), all_bodies):
                            continue
                    kept.append(row)
                selected = kept
            if selected:
                planned[target["number"]] = (selected, [_content(row) for row in selected], selected)
                handled.add(target["number"])

    # Generic continuation titles (for example “3 Methodology (cont.)”) are mapped
    # through neighbor page notes and the matching higher-level PDF section.
    for target in targets:
        if target["number"] in handled:
            continue
        title = target["title"]
        base = _title(title)
        heading_ids = _headings(rows, title)
        if not heading_ids:
            # Find the nearest section heading whose normalized label appears in the slide title.
            heading_ids = [index for index, row in enumerate(rows) if row["level"] is not None and
                           _title(row["block"].text) and _title(row["block"].text) in base]
        if not heading_ids:
            continue
        page = _inferred_page(target, alignments)
        options = []
        for heading_index in heading_ids:
            section = _section_rows(rows, heading_index)
            if page:
                section = [row for row in section if row["page"] == page]
            options.extend(section)
        selected = [row for row in options if _content(row) and
                    row["block"].kind not in {"pseudocode", "algorithm_caption"} and
                    not _has_source_match(_content(row), all_bodies)]
        # Drop a lowercase fragment when the preceding page already supplied the same paragraph.
        if selected:
            kept = []
            for row in selected:
                text = _content(row)
                if text[:1].islower() and row["index"] == 1:
                    preceding = next((prior for prior in rows if prior["page"] == row["page"] - 1 and
                                      prior["block"].tag in {"p", "li"}), None)
                    if preceding and _has_source_match(_content(preceding), all_bodies):
                        continue
                kept.append(row)
            selected = kept
        if selected:
            planned[target["number"]] = (selected, [_content(row) for row in selected], selected)
            handled.add(target["number"])

    if not planned:
        return [], {}

    records, tree_patches = [], {}
    for number, (source_rows, lines, proof_rows) in sorted(planned.items()):
        target = next(item for item in targets if item["number"] == number)
        lines = [line for line in lines if line and line.strip()]
        if not lines:
            continue
        slide = target["slide"]
        footer_top = next((shape.top for shape in slide.shapes
                           if shape.name.strip().casefold() == "footer"), int(EMU_PER_INCH * 7.1))
        frame = _frame(target, donor, footer_top)
        existing_ids = [shape.shape_id for shape in slide.shapes]
        shape_id = max(existing_ids, default=1) + 1
        is_algorithm = bool(proof_rows) and all(row["block"].kind in {"pseudocode", "algorithm_caption"}
                                                for row in proof_rows)
        equation_sources = {_content(row): row["block"].text for row in proof_rows
                            if row["block"].kind == "equation" and _content(row)}
        element = _fresh_shape(target, donor, shape_id, lines, frame,
                               bullet=not is_algorithm, font_scale=75000 if is_algorithm else 100000,
                               formula_sources=equation_sources)
        if element is None:
            continue
        tree = slide._element.find("./" + qn("p:cSld") + "/" + qn("p:spTree"))
        if tree is None:
            continue
        extension = tree.find(qn("p:extLst"))
        tree.insert(tree.index(extension) if extension is not None else len(tree), element)
        content = "\n".join(lines)
        record = _source_record(target, proof_rows, content, ir.doc_id)
        pages = record["source"].get("pages", [])
        record["source"].update(page=pages[0] if pages else None, text=content)
        record.update(shape_id=shape_id, original_location={"slide": number, "shape": "box1"},
                      new_location={"slide": number, "shape": "box1"},
                      picture_frame=frame)
        records.append(record)
        tree_patches.setdefault(str(slide.part.partname).lstrip("/"), slide)

    return records, tree_patches


def tree_patch(source_root, updated_slide):
    """Return a reversible patch for the slide shape tree after body recovery."""
    tree_path = "./" + qn("p:cSld") + "/" + qn("p:spTree")
    original_tree = source_root.find(tree_path)
    updated_tree = updated_slide._element.find(tree_path)
    if original_tree is None or updated_tree is None:
        return None
    path = source_root.getroottree().getelementpath(original_tree)
    new_tree = deepcopy(original_tree)
    known = {node.get("id") for node in original_tree.iter(qn("p:cNvPr"))}
    extension = new_tree.find(qn("p:extLst"))
    for child in updated_tree:
        properties = child.find(".//" + qn("p:cNvPr"))
        if properties is None or properties.get("id") in known:
            continue
        new_tree.insert(new_tree.index(extension) if extension is not None else len(new_tree), deepcopy(child))
        known.add(properties.get("id"))
    old = etree.tostring(original_tree, method="c14n", exclusive=True,
                         inclusive_ns_prefixes=["a14"]).decode("utf-8")
    new = etree.tostring(new_tree, method="c14n", exclusive=True,
                         inclusive_ns_prefixes=["a14"]).decode("utf-8")
    from powerpoint.package import RunEdit
    return RunEdit(path, old, new, qn("p:spTree"))
