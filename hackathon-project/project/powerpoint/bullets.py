"""Restore one unambiguous item in a verbatim PowerPoint bullet sequence."""
from copy import deepcopy
import re
from types import SimpleNamespace

from pptx.oxml.ns import qn

from comparison.differ import ws_lower
from powerpoint.formulas import canonical
from powerpoint.package import RunEdit


def source_lists(ir):
    for page in ir.pages:
        if page.diag.get("error"):
            continue
        healthy = page.diag.get("health") == "healthy" and not page.requires_review
        accepted_ocr = (page.diag.get("ocr", {}).get("status") == "accepted"
                        and not page.diag.get("ocr", {}).get("requires_review", True))
        for block in page.blocks:
            if (block.tag == "ul" and block.source == "native" and healthy
                    and not any(item.source != "native" or item.validation_status == "manual_review_required"
                                for item in block.children)):
                yield page.n, block.children
                continue
            if (block.tag != "p" or block.source != "ocr" or not accepted_ocr
                    or not block.text or not block.bbox):
                continue
            # OCR paragraphs can preserve short, colon-introduced lists without
            # reliable list tags. These candidates remain untrusted until the
            # correction engine independently verifies the list against the PDF.
            pattern = re.compile(
                r"(?P<intro>[^.!?:]{6,110}):\s*(?P<items>[^.!?]{8,180})[.!?]",
                re.UNICODE,
            )
            for match in pattern.finditer(block.text):
                parts = re.split(r"\s*(?:,|\band\b|\bor\b)\s*", match.group("items"), flags=re.I)
                parts = [part.strip(" \t,.;:") for part in parts]
                if not 3 <= len(parts) <= 8 or any(
                        not 1 <= len(re.findall(r"[^\W\d_]+", part, re.U)) <= 5
                        or not re.fullmatch(r"[\w -]+", part, re.U) for part in parts):
                    continue
                tail = block.text[match.end():].strip()
                if not tail:
                    continue
                items = [SimpleNamespace(text=part, bbox=block.bbox, source=block.source,
                                         source_reference=block.source_reference,
                                         validation_status=block.validation_status,
                                         list_intro=match.group("intro").strip(), list_tail=tail)
                         for part in parts]
                yield page.n, items


def missing_bullet(slide, shape, candidates, prior_edits):
    paragraphs = shape.text_frame.paragraphs
    if len(paragraphs) < 3 or shape.width is None or shape.height is None:
        return None
    body = shape.text_frame._txBody
    path = slide._element.getroottree().getelementpath(body)
    if any(edit.path == path and edit.tag == qn("p:txBody") for edit in prior_edits):
        return None
    bullets = [paragraph._p.find("./" + qn("a:pPr") + "/" + qn("a:buChar")) for paragraph in paragraphs]
    if any(bullet is None for bullet in bullets) or len({p.level for p in paragraphs}) != 1:
        return None
    if any(len(paragraph.runs) != 1 or paragraph.runs[0].hyperlink.address or any(
                child.tag not in {qn("a:pPr"), qn("a:r"), qn("a:endParaRPr")} for child in paragraph._p)
            for paragraph in paragraphs):
        return None
    shown = [ws_lower(paragraph.text) for paragraph in paragraphs]
    if len(set(shown)) != len(shown) or any(not item for item in shown):
        return None
    matches = []
    for page, items in candidates:
        if len(items) != len(shown) + 1:
            continue
        expected = [ws_lower(item.text) for item in items]
        for offset in range(1, len(expected) - 1):
            if expected[:offset] + expected[offset+1:] == shown and expected[offset] not in shown:
                matches.append((page, offset, items[offset]))
    if len(matches) != 1 or len({bullet.get("char") for bullet in bullets}) != 1:
        pass
    else:
        page, index, source = matches[0]
        if not source.bbox or "\n" in source.text:
            return None
        template = paragraphs[index - 1]
        font = template.runs[0].font.size
        if not font or any(paragraph.runs[0].font.size != font for paragraph in paragraphs):
            return None
        bullets_height = int(font * (len(paragraphs) + 1) * 1.75)
        available_height = shape.height - shape.text_frame.margin_top - shape.text_frame.margin_bottom
        available_width = shape.width - shape.text_frame.margin_left - shape.text_frame.margin_right - 2 * font
        if available_height < bullets_height or any(
                len(value) * font * .85 > available_width for value in [source.text, *shown]):
            return None
        patched = deepcopy(body)
        clone = deepcopy(template._p)
        clone.find("./" + qn("a:r") + "/" + qn("a:t")).text = source.text
        target = patched.findall(qn("a:p"))[index]
        target.addprevious(clone)
        proof = {"page": page, "bbox": source.bbox, "text": source.text, "extraction": source.source,
                 "block_id": source.source_reference.get("block_id")}
        return index + 1, proof, RunEdit(path, canonical(body), canonical(patched), qn("p:txBody"))

    window_matches = []
    for page, items in candidates:
        if not items or not getattr(items[0], "list_intro", None):
            continue
        expected = [ws_lower(item.text) for item in items]
        intro = ws_lower(items[0].list_intro).split()
        tail = ws_lower(items[0].list_tail).split()[:6]
        if len(expected) < 3 or len(intro) < 3 or len(tail) < 4:
            continue
        for hole in range(1, len(expected)):
            remaining = expected[:hole] + expected[hole + 1:]
            for start in range(1, len(paragraphs) - len(remaining)):
                segment = paragraphs[start:start + len(remaining)]
                segment_bullets = [paragraph._p.find("./" + qn("a:pPr") + "/" + qn("a:buChar"))
                                   for paragraph in segment]
                if (any(bullet is None for bullet in segment_bullets)
                        or len({bullet.get("char") for bullet in segment_bullets}) != 1):
                    continue
                if [ws_lower(paragraph.text.strip()) for paragraph in segment] != remaining:
                    continue
                before = ws_lower(paragraphs[start - 1].text).split()
                following = ws_lower(paragraphs[start + len(remaining)].text).split()
                if (not set(intro[-5:]) & set(before)
                        or not set(tail[:4]) & set(following)):
                    continue
                source = items[hole]
                template = paragraphs[start + hole - 1]
                if (not source.bbox or "\n" in source.text or len(template.runs) != 1
                        or template.runs[0].hyperlink.address or any(
                            child.tag not in {qn("a:pPr"), qn("a:r"), qn("a:endParaRPr")}
                            for child in template._p)):
                    continue
                font = template.runs[0].font.size
                if not font or any(not paragraph.runs or paragraph.runs[0].font.size != font
                                   for paragraph in segment):
                    continue
                window_matches.append((page, start + hole, source, start, len(remaining)))
    if len(window_matches) != 1:
        return None
    page, index, source, start, count = window_matches[0]
    template = paragraphs[index - 1]
    available_height = shape.height - shape.text_frame.margin_top - shape.text_frame.margin_bottom
    if available_height < int(template.runs[0].font.size * (len(paragraphs) + 1) * 1.75):
        return None
    display_text = source.text
    if template.text[:1].isupper() and display_text[:1].islower():
        display_text = display_text[:1].upper() + display_text[1:]
    patched = deepcopy(body)
    clone = deepcopy(template._p)
    clone.find("./" + qn("a:r") + "/" + qn("a:t")).text = display_text
    patched.findall(qn("a:p"))[index].addprevious(clone)
    proof = {"page": page, "bbox": source.bbox, "text": display_text, "extraction": source.source,
             "block_id": source.source_reference.get("block_id"),
             "list_intro": source.list_intro, "list_tail": source.list_tail,
             "visible_items": [paragraphs[start + offset].text for offset in range(count)]}
    return index + 1, proof, RunEdit(path, canonical(body), canonical(patched), qn("p:txBody"))
