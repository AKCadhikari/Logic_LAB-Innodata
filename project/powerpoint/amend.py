"""Repair existing presentation text using attributable PDF evidence."""
from __future__ import annotations

import json
import re
import time
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from pathlib import Path
from subprocess import TimeoutExpired
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from lxml import etree
from pptx.enum.shapes import MSO_SHAPE_TYPE, PP_PLACEHOLDER
from pptx.oxml.ns import qn
from rapidfuzz import fuzz, process
from rapidfuzz.distance import Levenshtein

from comparison.differ import rephrased, TOK, STOPWORDS, Alignment, align_correct, has_nonlatin, ws_lower
from config.settings import Settings
from layout.model import DocIR, ir_from_dict
from powerpoint.package import (RunEdit, find_patch, open_deck, parse, patch_value, set_patch_value,
                                temporary_parent_for, write_deck)
from powerpoint.evidence import EvidenceIndex
from powerpoint import bullets, compatibility, equation_images, formulas, structured
from powerpoint import missing_content
from utils.logs import AuditLog
from utils import execution_audit as model_audit
from utils.textutil import match_normalize, xml_script_digits, direction_of
from xml_engine.completeness import NUMBER, normalize_numeric_token
from xml_engine.serializer import to_xml

FURNITURE = {"slide-number", "footer", "rule", "date"}


@dataclass(frozen=True)
class Unit:
    text: str
    norm: str
    page: int
    node: str
    confidence: float
    source: str
    reliable: bool
    engine: str = ""
    block_id: str | None = None
    execution_ids: tuple = ()
    kind: str = ""
    bbox: tuple | None = None
    language: str = ""
    section: tuple = ()
    parts: tuple = ()      # the two page-bound units of a paragraph that continues across a page break

    def reference(self) -> dict:
        return {"page": self.page, "xml_node": self.node, "text": self.text,
                "extraction": self.source, "ocr_engine": self.engine or None,
                "block_id": self.block_id, "execution_ids": list(self.execution_ids),
                "kind": self.kind, "bbox": self.bbox, "section": list(self.section),
                "extraction_confidence": None if self.engine in {"glm-ocr", "paddleocr-vl"} else self.confidence}


@dataclass(frozen=True)
class Match:
    unit: Unit
    alignment: Alignment
    score: float

    @property
    def confidence(self) -> float:
        return min(0.99, (self.alignment.match_frac + self.score / 100) / 2)


def load_ir(pdf: Path, work: Path, settings: Settings, audit: AuditLog) -> DocIR:
    from utils.cache import file_key

    path = work / "ir" / f"{pdf.stem}.json"
    if path.exists():
        ir = ir_from_dict(json.loads(path.read_text(encoding="utf-8")))
        if (Path(ir.path).resolve() == pdf.resolve() and ir.meta.get("ocr_metadata_version") == 2
                and ir.meta.get("source_sha256") == file_key(pdf)):
            return ir
    from agents.orchestrator import process_pdf

    with TemporaryDirectory() as temp:
        result = process_pdf(pdf, settings, Path(temp), work, audit)
    if not result["ok"]:
        raise ValueError("A successfully extracted source PDF is required for PowerPoint repair.")
    return ir_from_dict(json.loads(path.read_text(encoding="utf-8")))


def _reliable_native_region(page, block) -> bool:
    diagnostics = page.diag
    return (block.source == "native" and block.validation_status != "manual_review_required"
            and block.conf >= 80 and diagnostics.get("health") == "healthy"
            and not diagnostics.get("error") and not diagnostics.get("native_decoding_risk")
            and not diagnostics.get("native_unmapped_compare"))


def build_evidence(ir: DocIR, settings: Settings) -> list[Unit]:
    locations = {}
    to_xml(ir, settings, locations)
    evidence = []
    headings = {}
    flow = {}
    for page in ir.pages:
        if page.diag.get("error"):
            continue
        for block in page.blocks:
            if block.tag in ("header", "footer") or block.kind == "equation":
                continue
            if re.fullmatch(r"h[1-6]", block.tag) and block.text.strip():
                level = int(block.tag[1])
                headings = {depth: text for depth, text in headings.items() if depth < level}
                headings[level] = block.text
            entries = [(id(block), block.text, block)]
            if block.tag in ("ul", "ol"):
                entries = [(id(item), item.text, item) for item in block.children]
            elif block.tag in ("table", "figure"):
                entries = [((id(block), "caption"), block.caption, block)]
            for key, content, item in entries:
                text = " ".join(content.split())
                if block.kind == "byline":
                    text = xml_script_digits(text)
                if len(text) < 6 or key not in locations:
                    continue
                reliable = _reliable_native_region(page, item)
                evidence.append(Unit(text, ws_lower(text), page.n, locations[key], item.conf,
                                     item.source, reliable, item.ocr_engine or block.ocr_engine,
                                     item.source_reference.get("block_id") or block.source_reference.get("block_id"),
                                     tuple(item.source_reference.get("execution_ids", block.source_reference.get("execution_ids", []))),
                                     item.kind, (block.source_reference.get("caption_bbox") or item.bbox or block.bbox),
                                     item.lang or block.lang, tuple(headings.values())))
                if block.tag == "p" and block.kind in ("", "body", "abstract"):
                    flow.setdefault(page.n, []).append(evidence[-1])
    # A paragraph cut by a page break is two blocks in the source. Slide text
    # taken from the whole sentence needs both halves as one passage.
    for number in sorted(flow):
        if number + 1 not in flow:
            continue
        first, second = flow[number][-1], flow[number + 1][0]
        if re.search(r"[.!?:][\"'\u201d\u2019)\]]*$", first.text) or not second.text[:1].islower():
            continue
        hyphenated = bool(re.search(r"[^\W\d_]-$", first.text))
        text = (first.text[:-1] + second.text) if hyphenated else f"{first.text} {second.text}"
        evidence.append(Unit(text, ws_lower(text), first.page, first.node, min(first.confidence, second.confidence),
                             first.source if first.source == second.source else "ocr",
                             first.reliable and second.reliable, first.engine, first.block_id,
                             first.execution_ids + second.execution_ids, first.kind, first.bbox,
                             first.language, first.section, (first, second)))
    return evidence


def _is_group(sh):
    return sh.shape_type == MSO_SHAPE_TYPE.GROUP


def iter_shapes(shapes):
    for sh in shapes:
        if _is_group(sh):
            yield from iter_shapes(sh.shapes)
        else:
            yield sh


def _ph_type(sh):
    try:
        return sh.placeholder_format.type if sh.is_placeholder else None
    except Exception:
        return None


def is_furniture(sh) -> bool:
    t = _ph_type(sh)
    return sh.name.lower() in FURNITURE or t in (PP_PLACEHOLDER.SLIDE_NUMBER, PP_PLACEHOLDER.FOOTER, PP_PLACEHOLDER.DATE)


def para_text(p) -> str:
    return "".join(r.text for r in p.runs)


def text_paragraphs(sh):
    """Yield (kind, paragraph) for a shape: text-frame paragraphs and table cell paragraphs."""
    if getattr(sh, "has_table", False) and sh.has_table:
        for r in sh.table.rows:
            for c in r.cells:
                for p in c.text_frame.paragraphs:
                    yield "cell", p
    elif sh.has_text_frame:
        for p in sh.text_frame.paragraphs:
            yield "text", p


def apply_text_edit(para, new: str):
    """Rewrite paragraph text by editing only the runs that contain changed characters (formatting preserved)."""
    runs = list(para.runs)
    old = "".join(r.text for r in runs)
    if old == new:
        return
    if not runs:
        para.add_run().text = new; return
    ops = SequenceMatcher(None, old, new, autojunk=False).get_opcodes()
    for tag, i1, i2, j1, j2 in reversed(ops):
        if tag == "equal":
            continue
        seg = new[j1:j2]
        bounds, pos = [], 0
        for r in runs:
            bounds.append((pos, pos + len(r.text))); pos += len(r.text)
        def run_at(ch, prefer_left=False):
            for ri, (s, e) in enumerate(bounds):
                if s <= ch < e or (prefer_left and s < ch <= e):
                    return ri
            return len(runs) - 1
        first = run_at(i1, prefer_left=(i1 == i2 and i1 > 0)) if i1 < i2 or i1 == i2 else 0
        remaining = i2 - i1
        s0, _ = bounds[first]
        r0 = runs[first]
        local = i1 - s0
        take = min(remaining, len(r0.text) - local) if remaining else 0
        r0.text = r0.text[:local] + seg + r0.text[local + take:]
        remaining -= take
        ri = first + 1
        while remaining > 0 and ri < len(runs):
            t = runs[ri].text
            cut = min(remaining, len(t))
            runs[ri].text = t[cut:]; remaining -= cut; ri += 1


def editable_paragraph(paragraph) -> bool:
    protected = {qn("a:fld"), qn("a:br")}
    return bool(paragraph.runs) and not any(child.tag in protected for child in paragraph._p)


def record_text_edit(slide, paragraph, new: str, edits: dict[str, list[RunEdit]]) -> None:
    if not editable_paragraph(paragraph):
        raise ValueError("The paragraph contains a field or special break.")
    base_direction = direction_of(new)[0]
    if base_direction == "rtl":
        before = etree.tostring(paragraph._p, method="c14n", exclusive=True).decode("utf-8")
        apply_text_edit(paragraph, new)
        if para_text(paragraph) != new:
            raise ValueError("The edited runs do not reproduce the approved paragraph.")
        properties = paragraph._p.find(qn("a:pPr"))
        if properties is None:
            properties = etree.Element(qn("a:pPr"))
            paragraph._p.insert(0, properties)
        properties.set("rtl", "1")
        if "algn" not in properties.attrib:
            properties.set("algn", "r")
        after = etree.tostring(paragraph._p, method="c14n", exclusive=True).decode("utf-8")
        if before != after:
            part = str(slide.part.partname).lstrip("/")
            edits[part].append(RunEdit(slide._element.getroottree().getelementpath(paragraph._p),
                                       before, after, qn("a:p")))
        return
    nodes = [run._r.find(qn("a:t")) for run in paragraph.runs]
    originals = [node.text or "" for node in nodes]
    apply_text_edit(paragraph, new)
    if para_text(paragraph) != new:
        raise ValueError("The edited runs do not reproduce the approved paragraph.")
    root = slide._element.getroottree()
    part = str(slide.part.partname).lstrip("/")
    for node, old in zip(nodes, originals):
        if (node.text or "") == old:
            continue
        path = root.getelementpath(node)
        # A second correction in the same run replaces the first patch so the
        # saved edit still starts from the text in the original presentation.
        prior = next((edit for edit in edits[part] if edit.path == path and edit.tag == qn("a:t")
                      and edit.attribute is None and not edit.position), None)
        if prior is not None:
            edits[part].remove(prior)
            old = prior.old
        if old != (node.text or ""):
            edits[part].append(RunEdit(path, old, node.text or ""))


def candidate_matches(text: str, evidence: list[Unit], normalized: list[str],
                      vocab: Counter, settings: Settings) -> list[Match]:
    scored = []
    cutoff = settings.amend_review_match
    if 2 <= len(word_tokens(text)) <= 8:
        # Short bullet lines are often fragments of a longer source paragraph.
        # Their alignment must still pass the independent OCR confirmation below.
        cutoff = min(cutoff, 65)
    for _, score, index in process.extract(ws_lower(text), normalized, scorer=fuzz.partial_ratio,
                                           limit=None, score_cutoff=cutoff):
        unit = evidence[index]
        alignment = labeled_number(text, unit.text)
        if alignment is None:
            alignment = exact_numeric_alignment(text, unit.text)
        if alignment is None and unit.kind == "byline":
            alignment = author_alignment(text, unit.text)
        if alignment is None and unit.kind == "keywords":
            alignment = metadata_alignment(text, unit.text)
        if alignment is None:
            alignment = reference_alignment(text, unit.text)
        if alignment is None:
            alignment = align_correct(text, unit.text, vocab,
                                      strict=unit.confidence < 80 and unit.engine not in {"glm-ocr", "paddleocr-vl"},
                                      ocr=unit.source == "ocr" and unit.engine not in {"glm-ocr", "paddleocr-vl"},
                                  nonlatin_auto=settings.amend_nonlatin_auto,
                                  trusted_native=unit.source == "native" and unit.reliable)
        # Short bullets often occur inside a long OCR paragraph. Align them to the
        # closest source phrase so a single missed/merged OCR word is still fixable.
        # The later OCR confirmation remains required before applying the change.
        local = short_source_alignment(text, unit.text)
        if (local is not None and local[0].edits
                and (alignment.mode != "high" or not any(edit.get("applied") for edit in alignment.edits))):
            alignment = local[0]
            score = max(score, local[1])
        if alignment.mode != "high" or not any(edit.get("applied") for edit in alignment.edits):
            windowed = window_source_alignment(text, unit.text)
            if windowed is not None:
                alignment = windowed[0]
                score = max(score, windowed[1])
        if alignment.match_frac >= 0.5:
            alignment = preserve_rtl_numeric_value(text, alignment, unit.text)
            scored.append(Match(unit, alignment, score))
    return sorted(scored, key=lambda match: (match.confidence, match.alignment.match_frac), reverse=True)


_REFERENCE_TOKEN = re.compile(
    r"\d+(?:[.,]\d+)*(?:[eE][+-]?\d+)?(?:st|nd|rd|th)?|[^\W\d_]+(?:['’\-][^\W\d_]+)*",
    re.UNICODE,
)
_REFERENCE_YEAR = re.compile(r"(?<!\d)(?:18|19|20|21)\d{2}(?!\d)")
_REFERENCE_LABEL = re.compile(r"^\s*(?:\[\s*)?(\d{1,4})(?:\s*[\].):])\s*")


def _reference_number(token: str) -> str | None:
    """Normalize one bibliographic number while retaining its semantic value."""
    value = xml_script_digits(token).strip()
    ordinal = re.fullmatch(r"(\d+)(?:st|nd|rd|th)", value, re.I)
    if ordinal:
        return str(int(ordinal.group(1)))
    if not re.fullmatch(NUMBER.pattern, value, re.UNICODE):
        return None
    try:
        return normalize_numeric_token(value)
    except (ValueError, TypeError):
        return None


def reference_alignment(slide_text: str, source_text: str) -> Alignment | None:
    """Align a bibliography entry conservatively, including omitted initials.

    The source and slide must share a publication year, bibliographic punctuation,
    and a long, near-exact token sequence. Only source insertions into an author
    list and single-token numeric replacements are eligible. Deletions and name
    substitutions remain review-only through the ordinary alignment path.
    """
    slide_years = set(_REFERENCE_YEAR.findall(xml_script_digits(slide_text)))
    source_years = set(_REFERENCE_YEAR.findall(xml_script_digits(source_text)))
    if not slide_years or not (slide_years & source_years):
        return None
    if not re.search(r"[,;:.()]", slide_text) or not re.search(r"[,;:.()]", source_text):
        return None
    old_label = _REFERENCE_LABEL.match(slide_text)
    new_label = _REFERENCE_LABEL.match(source_text)
    if old_label and new_label and old_label.group(1) != new_label.group(1):
        return None
    old_matches = [match for match in _REFERENCE_TOKEN.finditer(slide_text)
                   if not old_label or match.start() >= old_label.end()]
    new_matches = [match for match in _REFERENCE_TOKEN.finditer(source_text)
                   if not new_label or match.start() >= new_label.end()]
    old = [match_normalize(xml_script_digits(match.group())) for match in old_matches]
    new = [match_normalize(xml_script_digits(match.group())) for match in new_matches]
    if min(len(old), len(new)) < 12:
        return None
    matcher = SequenceMatcher(None, old, new, autojunk=False)
    ratio = matcher.ratio()
    if ratio < .86 or sum(op[4] - op[3] for op in matcher.get_opcodes() if op[0] == "equal") < 10:
        return None
    ops = matcher.get_opcodes()
    changes = []
    patches = []
    for op_index, (tag, i1, i2, j1, j2) in enumerate(ops):
        if tag == "equal":
            continue
        # No source-supported deletion can remove content from the slide.
        if tag == "insert" and j2 > j1:
            inserted = new_matches[j1:j2]
            if not 1 <= len(inserted) <= 2 or any(not item.group().isalpha() for item in inserted):
                return None
            if i1 <= 0 or i1 >= len(old_matches):
                return None
            # Require source punctuation to show the inserted name is part of a
            # delimited author list, rather than a title or publisher phrase.
            left_source_end = new_matches[j1 - 1].end() if j1 else 0
            right_source_start = new_matches[j2].start() if j2 < len(new_matches) else len(source_text)
            left_separator = source_text[left_source_end:inserted[0].start()]
            right_separator = source_text[inserted[-1].end():right_source_start]
            if not re.search(r"[,;]\s*$", left_separator) or not re.match(r"\s*[,;]", right_separator):
                return None
            inserted_text = source_text[inserted[0].start():right_source_start].strip()
            left_token = old_matches[i1 - 1].group()
            right_token = old_matches[i1].group()
            if not left_token.isalpha() or not right_token.isalpha():
                return None
            insertion = source_text[inserted[0].start():right_source_start]
            at = old_matches[i1].start()
            patches.append((at, at, insertion))
            changes.append({"type": "missing_words", "old": "", "new": inserted_text,
                            "oov": True, "applied": True})
            continue
        if tag == "replace" and i2 - i1 == 1 and j2 - j1 == 1:
            before_num = _reference_number(old_matches[i1].group())
            source_num = _reference_number(new_matches[j1].group())
            if before_num is None or source_num is None or before_num == source_num:
                return None
            if i1 == 0 or i2 >= len(old_matches) or j1 == 0 or j2 >= len(new_matches):
                return None
            # Both adjacent tokens must anchor the same local numeric field.
            if old[i1 - 1] != new[j1 - 1] or old[i2] != new[j2]:
                return None
            replacement = source_text[new_matches[j1].start():new_matches[j1].end()]
            patches.append((old_matches[i1].start(), old_matches[i1].end(), replacement))
            changes.append({"type": "number_error", "old": old_matches[i1].group(),
                            "new": replacement, "oov": False, "applied": True})
            continue
        return None
    if not changes or len(changes) > 3:
        return None
    corrected = slide_text
    for start, end, replacement in sorted(patches, reverse=True):
        corrected = corrected[:start] + replacement + corrected[end:]
    matched = sum(op[2] - op[1] for op in ops if op[0] == "equal")
    fraction = matched / max(len(old), 1)
    if corrected == slide_text or fraction < .88:
        return None
    return Alignment(corrected, fraction, changes, "high")


def short_source_alignment(slide_text: str, source_text: str):
    """Return a high-precision local phrase alignment for short slide lines."""
    source_words = list(re.finditer(r"[+-]?\d+(?:[.,]\d+)*%?|[^\W\d_]+", source_text, re.U))
    slide_words = word_tokens(slide_text)
    count = len(slide_words)
    if count < 2 or count > 8 or not source_words:
        return None
    candidates = {}
    for size in range(max(1, count - 1), min(len(source_words), count + 1) + 1):
        for start in range(len(source_words) - size + 1):
            candidate_end = source_words[start + size - 1].end()
            while candidate_end < len(source_text) and source_text[candidate_end] in ")]},.;:!?\"'":
                candidate_end += 1
            candidate = source_text[source_words[start].start():candidate_end]
            score = fuzz.ratio(ws_lower(slide_text), ws_lower(candidate))
            if score < 75:
                continue
            key = ws_lower(candidate)
            if key not in candidates or score > candidates[key][0]:
                candidates[key] = (score, candidate)
    if not candidates:
        return None
    ranked = sorted(candidates.values(), key=lambda item: item[0], reverse=True)
    score, candidate = ranked[0]
    if len(ranked) > 1 and score - ranked[1][0] < 4:
        return None
    closing = re.search(r"[,.;:!?]*$", slide_text.rstrip())[0]
    candidate = re.sub(r"[,.;:!?]+$", "", candidate) + closing
    old_words, new_words = word_tokens(slide_text), word_tokens(candidate)
    if slide_text[:1].isupper() and candidate[:1].islower():
        candidate = candidate[:1].upper() + candidate[1:]
    matcher = SequenceMatcher(None, [word.casefold() for word in old_words],
                              [word.casefold() for word in new_words], autojunk=False)
    edits = []
    for tag, i, j, x, y in matcher.get_opcodes():
        if tag == "equal":
            continue
        old = " ".join(old_words[i:j])
        new = " ".join(new_words[x:y])
        if tag == "replace" and rephrased(old_words[i:j], new_words[x:y]):
            return None
        if tag == "insert" and 1 <= y - x <= 2:
            edits.append({"type": "missing_words", "old": "", "new": new,
                          "oov": True, "applied": True})
        elif tag == "replace" and 1 <= j - i <= 2 and 1 <= y - x <= 2:
            edits.append({"type": "word_error", "old": old, "new": new,
                          "oov": True, "applied": True})
        else:
            return None
    if not edits:
        return None
    return Alignment(candidate, 1.0, edits, "high"), score


def window_source_alignment(slide_text: str, source_text: str):
    """Align a short, positioned source passage inside a longer slide paragraph."""
    slide_spans = list(re.finditer(r"[+-]?\d+(?:[.,]\d+)*%?|[^\W\d_]+", slide_text, re.U))
    source_spans = list(re.finditer(r"[+-]?\d+(?:[.,]\d+)*%?|[^\W\d_]+", source_text, re.U))
    source_count = len(source_spans)
    if len(slide_spans) <= 8 or not 5 <= source_count <= min(30, len(slide_spans) + 1):
        return None
    candidates = {}
    for size in range(max(2, source_count - 1), min(len(slide_spans), source_count + 1) + 1):
        for start in range(len(slide_spans) - size + 1):
            left, right = slide_spans[start].start(), slide_spans[start + size - 1].end()
            window = slide_text[left:right]
            score = fuzz.ratio(ws_lower(window), ws_lower(source_text))
            if score < 82:
                continue
            window_spans = slide_spans[start:start + size]
            window_words = [span.group(0).casefold() for span in window_spans]
            source_words = [span.group(0).casefold() for span in source_spans]
            ops = SequenceMatcher(None, window_words, source_words, autojunk=False).get_opcodes()
            matched_run = max((i2 - i1 for tag, i1, i2, _, _ in ops if tag == "equal"), default=0)
            if matched_run < 4 or matched_run / max(len(window_words), len(source_words)) < 0.75:
                continue
            replacements = []
            valid = True
            for tag, i1, i2, j1, j2 in ops:
                if tag == "equal":
                    continue
                if tag != "replace" or not 1 <= i2 - i1 <= 2 or not 1 <= j2 - j1 <= 2:
                    valid = False
                    break
                old = window[window_spans[i1].start() - left:window_spans[i2 - 1].end() - left]
                new = source_text[source_spans[j1].start():source_spans[j2 - 1].end()]
                if not old.strip() or not new.strip() or rephrased(word_tokens(old), word_tokens(new)):
                    valid = False
                    break
                if old.isupper():
                    new = new.upper()
                elif old.istitle():
                    new = new[:1].upper() + new[1:].lower()
                elif old.islower():
                    new = new.lower()
                replacements.append((window_spans[i1].start() - left,
                                     window_spans[i2 - 1].end() - left,
                                     {"type": "word_error", "old": old, "new": new,
                                      "oov": True, "applied": True}))
            if not valid or not replacements:
                continue
            revised = window
            corrected_edits = []
            for edit_start, edit_end, edit in reversed(replacements):
                revised = revised[:edit_start] + edit["new"] + revised[edit_end:]
                corrected_edits.insert(0, edit)
            if any(distant_edit_to_function_word(edit) for edit in corrected_edits):
                continue
            if any(requires_positioned_ocr(edit) and not distant_edit_has_context(window, revised, edit)
                   for edit in corrected_edits):
                continue
            updated = slide_text[:left] + revised + slide_text[right:]
            alignment = Alignment(updated, 1.0, corrected_edits, "high")
            key = ws_lower(updated)
            if key not in candidates or score > candidates[key][0]:
                candidates[key] = (score, alignment)
    ranked = sorted(candidates.values(), key=lambda item: item[0], reverse=True)
    if not ranked or (len(ranked) > 1 and ranked[0][0] - ranked[1][0] < 4):
        return None
    return ranked[0][1], ranked[0][0]


def visual_text_units(ir: DocIR, pages: set[int]) -> list[Unit]:
    """Recover short source passages by spatially joining adjacent PDF text lines."""
    if not pages or not ir.path:
        return []
    import pymupdf

    units, seen = [], set()
    with pymupdf.open(ir.path) as pdf:
        for page_number in sorted(page for page in pages if 1 <= page <= len(pdf)):
            page = pdf[page_number - 1]
            page_ir = ir.pages[page_number - 1]
            if page_ir.diag.get("error"):
                continue
            grouped = defaultdict(list)
            for word in page.get_text("words"):
                if len(word) < 8:
                    continue
                grouped[(word[5], word[6])].append(word)
            lines = []
            for key, words in grouped.items():
                words.sort(key=lambda word: word[7])
                text = " ".join(str(word[4]) for word in words).strip()
                if len(word_tokens(text)) < 2:
                    continue
                box = (min(word[0] for word in words), min(word[1] for word in words),
                       max(word[2] for word in words), max(word[3] for word in words))
                display = pymupdf.Rect(box) * page.rotation_matrix
                lines.append({"text": text, "box": box, "display": display, "key": key})
            lines.sort(key=lambda line: (line["display"].y0, line["display"].x0))

            for start in range(len(lines)):
                chosen = [lines[start]]
                for end in range(start + 1, min(len(lines), start + 5)):
                    previous, current = chosen[-1]["display"], lines[end]["display"]
                    vertical_gap = current.y0 - previous.y1
                    overlap = max(0.0, min(previous.x1, current.x1) - max(previous.x0, current.x0))
                    overlap_ratio = overlap / max(1.0, min(previous.width, current.width))
                    if vertical_gap > max(4.0, max(previous.height, current.height) * 1.1) or overlap_ratio < 0.25:
                        break
                    chosen.append(lines[end])
                    text = " ".join(line["text"] for line in chosen)
                    if not 4 <= len(word_tokens(text)) <= 40:
                        continue
                    box = (min(line["box"][0] for line in chosen), min(line["box"][1] for line in chosen),
                           max(line["box"][2] for line in chosen), max(line["box"][3] for line in chosen))
                    key = (page_number, ws_lower(text), tuple(round(value, 1) for value in box))
                    if key in seen:
                        continue
                    seen.add(key)
                    reliable = (page_ir.diag.get("health") == "healthy" and not page_ir.requires_review)
                    units.append(Unit(text, ws_lower(text), page_number,
                                      f"/pdf/page/{page_number}/visual-lines/{start + 1}-{end + 1}",
                                      100.0, "native", reliable, "pymupdf-positioned-text",
                                      f"page/{page_number}/visual-lines/{start + 1}-{end + 1}", (),
                                      "body", box, ir.lang))
    return units


def author_alignment(old, source):
    """Align author lists with the same separators and at least one identity anchor per author."""
    separate = re.compile(r"(,\s*|\s+and\s+|;\s*)", re.I)
    before, after = separate.split(old), separate.split(source)
    if len(before) < 3 or len(before) != len(after):
        return None
    changes = []
    for index in range(0, len(before), 2):
        first, second = word_tokens(xml_script_digits(before[index])), word_tokens(xml_script_digits(after[index]))
        if first == second:
            continue
        meaningful = set(first) & set(second)
        if not any(len(word) > 2 and word.isalpha() for word in meaningful):
            return None
        matcher = SequenceMatcher(None, first, second, autojunk=False)
        for tag, i, j, x, y in matcher.get_opcodes():
            if tag == "equal":
                continue
            if tag not in {"insert", "replace"} or not 1 <= y - x <= 2 or any(not word.isalpha() for word in second[x:y]):
                return None
            changes.append({"type": "author_name", "old": " ".join(first[i:j]),
                            "new": " ".join(second[x:y]), "oov": True, "applied": True})
    if not changes:
        return None
    candidate = "".join(after[index] if index % 2 == 0 else before[index] for index in range(len(before)))
    return Alignment(candidate, .94, changes, "high")


def metadata_alignment(old, source):
    before, separator, old_items = old.partition(":")
    label, colon, source_items = source.partition(":")
    if not separator or not colon or ws_lower(before) != ws_lower(label):
        return None
    original = {ws_lower(value.strip().rstrip(".")): value.strip() for value in old_items.split(",") if value.strip()}
    expected = {ws_lower(value.strip().rstrip(".")): value.strip() for value in source_items.split(",") if value.strip()}
    if min(len(original), len(expected)) < 2 or len(original.keys() & expected.keys()) < 2:
        return None
    if original.keys() == expected.keys() or len(original.keys() ^ expected.keys()) > 2:
        return None
    changes = [{"type": "metadata_list", "old": original.get(key, ""), "new": expected.get(key, ""),
                "oov": True, "applied": True} for key in sorted(original.keys() ^ expected.keys())]
    return Alignment(before + ":" + source_items, .96, changes, "high")


NUMBER_LABEL = re.compile(rf"^([^:\r\n]{{5,80}}:\s*)({NUMBER.pattern})(\s*[%\w°./-]*)$", re.UNICODE)
NUMBER_TOKEN = re.compile(rf"(?<![\w.]){NUMBER.pattern}(?![\w.])", re.UNICODE)


_BIDI_FORMAT = re.compile("[\\u200e\\u200f\\u202a-\\u202e\\u2066-\\u2069]")


def _decimal_digits(value: str) -> str:
    """Return a decimal digit token as ASCII, ignoring directional controls."""
    digits = []
    for char in _BIDI_FORMAT.sub("", value):
        try:
            digits.append(str(unicodedata.decimal(char)))
        except (TypeError, ValueError):
            return ""
    return "".join(digits)


def rtl_digit_order_equivalent(original: str, candidate: str, context: str) -> bool:
    """Recognize Arabic OCR digit runs returned in visual rather than logical order."""
    old_digits, new_digits = _decimal_digits(original), _decimal_digits(candidate)
    if not old_digits or not new_digits:
        return False
    if old_digits == new_digits:
        return True
    rtl = any(unicodedata.bidirectional(char) in {"R", "AL", "AN"} for char in context)
    arabic_indic = any(unicodedata.bidirectional(char) == "AN" for char in candidate)
    return rtl and arabic_indic and old_digits == new_digits[::-1]


def preserve_rtl_numeric_value(original: str, alignment: Alignment, source: str) -> Alignment:
    """Avoid changing a correct number when RTL OCR reverses its codepoint run."""
    if len(alignment.edits) != 1:
        return alignment
    edit = alignment.edits[0]
    if not rtl_digit_order_equivalent(edit.get("old", ""), edit.get("new", ""), original + " " + source):
        return alignment
    new_token, old_token = edit["new"], edit["old"]
    pattern = re.compile(rf"(?<!\w){re.escape(new_token)}(?:{_BIDI_FORMAT.pattern})*(?!\w)")
    revised, count = pattern.subn(old_token, alignment.new_text, count=1)
    if count != 1:
        return alignment
    return Alignment(revised, alignment.match_frac, [], alignment.mode)


def numeric_context_signature(text: str) -> tuple[str, tuple[str, ...]]:
    """Paragraph identity with number runs abstracted, used to detect source reuse."""
    tokens = word_tokens(_BIDI_FORMAT.sub("", text))
    numbers = tuple(normalize_numeric_token(token) for token in tokens if NUMBER.fullmatch(token))
    context = " ".join("#" if NUMBER.fullmatch(token) else match_normalize(token) for token in tokens)
    return context, numbers


def claim_numeric_source(claims: dict, match: Match, original: str, revised: str) -> bool:
    """Do not reuse one source passage for conflicting numeric slide values."""
    before_context, before_numbers = numeric_context_signature(original)
    after_context, after_numbers = numeric_context_signature(revised)
    if not before_numbers or not after_numbers or before_context != after_context:
        return False
    unit = match.unit
    key = (unit.page, unit.block_id or unit.node)
    conflict = any(
        old_context == before_context and
        (old_numbers != before_numbers or new_numbers != after_numbers)
        for old_context, old_numbers, new_numbers in claims.get(key, ())
    )
    claims.setdefault(key, []).append((before_context, before_numbers, after_numbers))
    return conflict


def exact_numeric_alignment(old: str, source: str) -> Alignment | None:
    """Correct a different value only when its surrounding sentence matches exactly."""
    before, after = list(NUMBER_TOKEN.finditer(old)), list(NUMBER_TOKEN.finditer(source))
    if len(before) != 1 or len(after) != 1:
        return None
    first, second = before[0], after[0]
    if sum(token.isalpha() for token in word_tokens(old)) < 6:
        return None
    if (ws_lower(old[:first.start()]) != ws_lower(source[:second.start()]) or
            ws_lower(old[first.end():]) != ws_lower(source[second.end():])):
        return None
    if first[0] == second[0]:
        return Alignment(old, 1, mode="high")
    new = old[:first.start()] + second[0] + old[first.end():]
    return Alignment(new, 1, [{"type": "number_error", "old": first[0], "new": second[0],
                               "oov": False, "applied": True}], "high")


def labeled_number(old: str, source: str) -> Alignment | None:
    before, after = NUMBER_LABEL.fullmatch(old.strip()), NUMBER_LABEL.fullmatch(source.strip())
    if not before or not after:
        return None
    if ws_lower(before[1]) != ws_lower(after[1]) or ws_lower(before[3]) != ws_lower(after[3]):
        return None
    if before[2] == after[2]:
        return Alignment(old, 1, mode="high")
    start = len(old) - len(old.lstrip()) + before.start(2)
    new = old[:start] + after[2] + old[start + len(before[2]):]
    return Alignment(new, 1, [{"type": "number_error", "old": before[2], "new": after[2],
                               "oov": False, "applied": True}], "high")


def positioned_context_phrases(revised: str, edit: dict) -> list[tuple[str, bool]]:
    """Extract short corrected-text windows that anchor a replacement in context."""
    words = word_tokens(revised)
    replacement = word_tokens(edit.get("new", ""))
    if not replacement:
        return []
    phrases = []
    for index in range(len(words) - len(replacement) + 1):
        if words[index:index + len(replacement)] != replacement:
            continue
        left, right = index, index + len(replacement)
        has_left, has_right = left > 0, right < len(words)
        variable_length = len(word_tokens(edit.get("old", ""))) != len(replacement)
        if has_left and has_right and variable_length:
            # When both sides exist in the target, the source crop must support
            # both too. A one-sided prefix match can otherwise splice a phrase
            # into the middle of an unrelated sentence (common in RTL captions
            # and references split across PDF blocks).
            windows = [(min(4, left), min(3, len(words) - right)),
                       (min(2, left), min(2, len(words) - right)),
                       (1, min(3, len(words) - right))]
        elif has_left and has_right:
            # Same-length entity substitutions (for example a city name) can
            # be verified in a tightly positioned crop when the crop ends at
            # the new name; the preceding organization/location label supplies
            # the discriminating context.
            windows = [(min(4, left), min(3, len(words) - right)),
                       (min(3, left), 0), (0, min(3, len(words) - right)),
                       (min(2, left), min(2, len(words) - right))]
        elif has_left:
            windows = [(min(4, left), 0), (min(2, left), 0)]
        elif has_right:
            windows = [(0, min(4, len(words) - right)), (0, min(2, len(words) - right))]
        else:
            windows = []
        for before, after in windows:
            if before + after < (2 if has_left and has_right else 3):
                continue
            phrase = " ".join(words[left - before:right + after])
            item = (phrase, right == len(words))
            if item not in phrases:
                phrases.append(item)
    return phrases


def confirm_ocr(ir: DocIR, match: Match, replacements: list[dict], settings: Settings,
                cache: dict[int, str], *, positioned_only: bool = False) -> bool:
    """Require an alternate OCR pass to read each replacement with adjacent context."""
    import pymupdf
    from ocr.engine import available_langs, ocr_page

    unit = match.unit
    if (unit.confidence < 86 and unit.engine not in {"glm-ocr", "paddleocr-vl"}) or not settings.ocr_enabled:
        return False
    if unit.parts:
        return bool(replacements) and all(
            any(verify_positioned_text(ir, unit, phrase, settings, cache, excerpt=True)
                for phrase, _ in positioned_context_phrases(match.alignment.new_text, edit))
            for edit in replacements)
    if positioned_only:
        # A source line that is exactly the corrected slide line ("Population
        # size: 150") is its own context: both reads must contain all of it.
        if (unit.bbox and replacements and word_tokens(unit.text) == word_tokens(match.alignment.new_text)
                and verify_positioned_text(ir, unit, match.alignment.new_text, settings, cache, excerpt=True)):
            return True
        # Prefer a crop for short, positioned passages. OCR paragraphs can span
        # most of the page, however, making their crop too wide to read safely.
        # In that case the independent page OCR below must confirm the replacement
        # together with its neighboring words before it can be applied.
        if not unit.bbox or not replacements:
            return False
        positioned = all(
            any(verify_positioned_text(ir, unit, phrase, settings, cache, excerpt=True, terminal=terminal)
                for phrase, terminal in positioned_context_phrases(match.alignment.new_text, edit))
            for edit in replacements)
        if positioned:
            return True
        width = abs(unit.bbox[2] - unit.bbox[0])
        height = abs(unit.bbox[3] - unit.bbox[1])
        # At 480 DPI, 120 PDF points spans about 800 pixels; wider regions
        # are full prose lines and need the page-level contextual fallback.
        if max(width, height) <= 120:
            return False
    if unit.kind in {"byline", "keywords"} and unit.bbox:
        return verify_positioned_text(ir, unit, match.alignment.new_text, settings, cache)
    if unit.bbox and all(edit["type"] != "extra_text" for edit in replacements):
        if verify_positioned_text(ir, unit, match.alignment.new_text, settings, cache, excerpt=True):
            return True
    if unit.page not in cache:
        cache[unit.page] = ""
        try:
            with pymupdf.open(ir.path) as pdf:
                check_settings = replace(settings, ocr_psm=11)
                with model_audit.details(purpose="verify_pptx_source_text"):
                    lines, _ = ocr_page(pdf[unit.page - 1], ir.lang, min(275, max(240, settings.ocr_dpi + 40)),
                                    check_settings, available_langs(check_settings), orient=False, deskew=False)
                cache[unit.page] = " ".join(word_tokens(" ".join(line.text for line in lines if line.conf >= 75)))
        except (OSError, RuntimeError, ValueError, TimeoutExpired):
            return False
    revised = word_tokens(match.alignment.new_text)
    source_words = word_tokens(unit.text)
    for edit in replacements:
        replacement = word_tokens(edit["new"])
        if edit["type"] == "extra_text":
            if not contains_words(cache[unit.page], revised) or word_tokens(unit.text) != revised:
                return False
            continue
        slide_context = bool(replacement) and any(
            revised[i:i + len(replacement)] == replacement and
            contains_words(cache[unit.page], revised[max(0, i - 2):i + len(replacement) + 2])
            for i in range(len(revised))
        )
        source_context = False
        if replacement:
            for index in range(len(source_words) - len(replacement) + 1):
                if source_words[index:index + len(replacement)] != replacement:
                    continue
                start, end = max(0, index - 2), min(len(source_words), index + len(replacement) + 2)
                context = source_words[start:end]
                if (len(context) >= len(replacement) + 2
                        and contains_words(cache[unit.page], context)):
                    source_context = True
                    break
        if not slide_context and not source_context:
            return False
    return bool(replacements)


def verify_positioned_text(ir, unit, revised, settings, cache, *, excerpt=False, terminal=False,
                           interval=None, forbidden=None):
    """Reread the positioned text at two resolutions with a second OCR engine."""
    import numpy as np
    import pymupdf
    from ocr.engine import available_langs, ocr_image
    from utils.textutil import ISO_TO_TESS

    if unit.parts:
        return any(part.bbox and verify_positioned_text(ir, part, revised, settings, cache, excerpt=excerpt,
                                                         terminal=terminal, interval=interval, forbidden=forbidden)
                   for part in unit.parts)
    pack = ISO_TO_TESS.get(unit.language) or ISO_TO_TESS.get(ir.lang)
    key = (unit.page, tuple(unit.bbox), pack)
    if key not in cache:
        cache[key] = []
        try:
            if pack not in available_langs(settings):
                return False
            with pymupdf.open(ir.path) as pdf:
                page = pdf[unit.page - 1]
                box = ((pymupdf.Rect(unit.bbox) + (-3, -3, 3, 3)) * page.rotation_matrix) & page.rect
                if box.is_empty or max(box.width, box.height) > 850:
                    return False
                for dpi in (320, 480):
                    image = page.get_pixmap(dpi=dpi, clip=box, colorspace=pymupdf.csGRAY, alpha=False)
                    raster = np.frombuffer(image.samples, dtype=np.uint8).reshape(image.height, image.width)
                    with model_audit.details(page=unit.page, purpose="verify_pptx_source_crop"):
                        lines = ocr_image(raster, pack, dpi, settings, psm=7 if box.height < 16 else 6)
                        if box.height < 16 and not any(confidence >= 60 for confidence in
                                                       (line.conf for line in lines)):
                            # Two short lines also fit under 30 points; reread as a block.
                            lines = ocr_image(raster, pack, dpi, settings, psm=6)
                    cache[key].append([(line.text, line.conf) for line in lines])
        except (OSError, RuntimeError, ValueError, TimeoutExpired):
            return False
    def meaningful(words):
        return [word for word in words if unit.kind != "byline" or word.isalpha()]

    if interval is not None:
        # Tesseract can render a printed mathematical minus as an en or em dash.
        # Require exact brackets and both bounds in each read, with a stronger second read.
        if len(cache[key]) != 2:
            return False
        wanted = word_tokens(revised)
        minus = str.maketrans("\N{MINUS SIGN}\N{EN DASH}\N{EM DASH}", "---")
        for lines, threshold in zip(cache[key], (35, 65)):
            matched = False
            for index, (line, confidence) in enumerate(lines):
                if confidence < threshold:
                    continue
                for value in compatibility.INTERVAL.finditer(line.translate(minus)):
                    anchor = line[:value.start()]
                    if index and lines[index - 1][1] >= 78:
                        anchor = lines[index - 1][0] + " " + anchor
                    if formulas.normalized(value[0]) == interval and word_tokens(anchor)[-len(wanted):] == wanted:
                        matched = True
            if not matched:
                return False
        return True
    wanted = meaningful(word_tokens(revised))
    if len(cache[key]) != 2:
        return False
    # Engine confidence is low for URLs and names that are not dictionary words.
    # A phrase of four or more words found verbatim in both reads is agreement
    # between independent reads, which is the evidence this check exists for.
    floor = 78 if len(wanted) < 4 or terminal else 25
    excluded = word_tokens(forbidden) if forbidden else []
    for lines in cache[key]:
        if not lines or (not excerpt and min(confidence for _, confidence in lines) < 78):
            return False
        joined = ""
        line_words = []
        line_ends = []
        for line, confidence in lines:
            if excerpt and confidence < floor:
                if terminal:
                    return False
                continue
            line = line.strip()
            words = meaningful(word_tokens(line))
            if words:
                line_words.extend(words)
                line_ends.append(len(line_words))
            if joined and re.search(r"[A-Za-z][\-\u00ad]$", joined) and line[:1].islower():
                joined = joined[:-1] + line
            else:
                joined = f"{joined} {line}".strip()
        text_words = word_tokens(joined)
        words = text_words
        agrees = contains_words(" ".join(words), wanted) if excerpt else meaningful(words) == wanted
        if terminal and excerpt:
            agrees = any(line_words[start:start + len(wanted)] == wanted
                         and start + len(wanted) in line_ends
                         for start in range(len(line_words) - len(wanted) + 1))
        if not agrees or (excluded and contains_words(" ".join(text_words), excluded)):
            return False
    return True


def word_tokens(text: str) -> list[str]:
    return [normalize_numeric_token(match.group()) if NUMBER.fullmatch(match.group())
            else match_normalize(match.group())
            for match in re.finditer(rf"{NUMBER.pattern}|[^\W\d_]+", text, re.UNICODE)]


def contains_words(text: str, phrase: list[str]) -> bool:
    return bool(phrase and (" " + " ".join(phrase) + " ") in (" " + text + " "))


def local_edit(edit: dict, revised: str, source: str) -> bool:
    if edit["type"] == "author_name":
        return 1 <= len(word_tokens(edit["new"])) <= 2
    if edit["type"] == "metadata_list":
        return word_tokens(revised) == word_tokens(source)
    if edit["type"] in {"number_error", "character_error", "word_error"}:
        return bool(edit["old"].strip() and edit["new"].strip() and len(word_tokens(edit["new"])) <= 2)
    if edit["type"] == "missing_words":
        return not edit["old"].strip() and 1 <= len(word_tokens(edit["new"])) <= 2
    return (edit["type"] == "extra_text" and not edit["new"].strip()
            and 1 <= len(word_tokens(edit["old"])) <= 2 and word_tokens(source) == word_tokens(revised))


def requires_positioned_ocr(edit: dict) -> bool:
    """Require local visual evidence for a distant one- or two-word replacement."""
    if edit.get("type") != "word_error":
        return False
    old, new = word_tokens(edit.get("old", "")), word_tokens(edit.get("new", ""))
    if not 1 <= len(old) <= 2 or not 1 <= len(new) <= 2:
        return False
    old_text, new_text = " ".join(old), " ".join(new)
    size = max(len(old_text), len(new_text))
    max_character_edit = 1 if size <= 6 else 2 if size <= 12 else 3
    return Levenshtein.distance(old_text, new_text) > max_character_edit


def requires_local_ocr(edit: dict, unit: Unit | None = None) -> bool:
    """Require visual corroboration for uncertain words and non-Latin numbers."""
    kind = edit.get("type")
    if kind == "missing_words":
        return 1 <= len(word_tokens(edit.get("new", ""))) <= 2
    if kind in {"word_error", "character_error"}:
        return True
    if kind == "number_error":
        # A healthy, reliable native PDF text layer is direct source evidence,
        # including when the surrounding paragraph is RTL. OCR-backed or
        # uncertain native values still require local visual corroboration.
        return unit is None or unit.source != "native" or not unit.reliable
    return False


def positioned_corrections_verified(edits: list[dict], verified_ocr: bool) -> bool:
    """A successful two-resolution crop can validate a mixed local edit set."""
    return (bool(edits) and verified_ocr
            and all(edit.get("type") in {"missing_words", "number_error"} for edit in edits))


def has_local_bbox(unit: Unit) -> bool:
    """Reject page-sized text blocks as visual proof for a single correction."""
    if not unit.bbox:
        return False
    width, height = abs(unit.bbox[2] - unit.bbox[0]), abs(unit.bbox[3] - unit.bbox[1])
    return max(width, height) <= 850 and min(width, height) <= 120


def distant_edit_has_context(slide_text: str, revised_text: str, edit: dict, minimum: int = 3) -> bool:
    """Check that a replacement keeps several exact neighbouring slide words."""
    old = word_tokens(edit.get("old", ""))
    new = word_tokens(edit.get("new", ""))
    before, after = word_tokens(slide_text), word_tokens(revised_text)
    opcodes = SequenceMatcher(None, before, after, autojunk=False).get_opcodes()
    unchanged = [False] * len(before)
    for tag, i1, i2, _, _ in opcodes:
        if tag == "equal":
            unchanged[i1:i2] = [True] * (i2 - i1)

    def within(words, phrase):
        return not phrase or any(words[start:start + len(phrase)] == phrase
                                 for start in range(len(words) - len(phrase) + 1))

    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "equal" or not within(before[i1:i2], old) or not within(after[j1:j2], new):
            continue
        # Neighbouring corrections in the same phrase (a mistyped author list)
        # do not weaken the unchanged words around them.
        return sum(unchanged[max(0, i1 - 6):i1]) + sum(unchanged[i2:i2 + 6]) >= minimum
    if old and sorted(old) == sorted(new):
        # Reordered words: the same position holds the same words in another order.
        for start in range(len(before) - len(old) + 1):
            if before[start:start + len(old)] == old and after[start:start + len(new)] == new:
                return (sum(unchanged[max(0, start - 6):start])
                        + sum(unchanged[start + len(old):start + len(old) + 6])) >= minimum
    return False


def distant_edit_to_function_word(edit: dict) -> bool:
    """Avoid replacing an entity or content word with a distant function word."""
    if not requires_positioned_ocr(edit):
        return False
    old, new = word_tokens(edit.get("old", "")), word_tokens(edit.get("new", ""))
    return any(word in STOPWORDS for word in new) and any(word not in STOPWORDS for word in old)


def remove_unsupported_bullet(slide, shape, number, evidence, ir, settings, checked_pages, records, edits):
    """Remove one unsupported bullet only when the remaining list is present in one PDF passage."""
    paragraphs = list(shape.text_frame.paragraphs)
    if len(paragraphs) < 3:
        return []

    def marker(paragraph):
        props = paragraph._p.find(qn("a:pPr"))
        bullet = props.find(qn("a:buChar")) if props is not None else None
        return (bullet.get("char"), props.get("lvl", "0")) if bullet is not None else None

    def locate(unit, text):
        source_words = word_tokens(unit.text)
        phrase = word_tokens(text)
        if not phrase:
            return None
        for start in range(len(source_words) - len(phrase) + 1):
            if source_words[start:start + len(phrase)] == phrase:
                return (start, start + len(phrase))
        return None

    groups, current = [], []
    current_marker = None
    for index, paragraph in enumerate(paragraphs):
        value = marker(paragraph)
        if value is None or (current and value != current_marker):
            if len(current) >= 3:
                groups.append(current)
            current = []
        if value is not None:
            if not current:
                current_marker = value
            current.append((index, paragraph))
    if len(current) >= 3:
        groups.append(current)
    if not groups:
        return []

    removals = []
    body = shape.text_frame._txBody
    body_path = slide._element.getroottree().getelementpath(body)
    if any(edit.path == body_path or edit.path.startswith(body_path + "/")
           and edit.tag == qn("p:txBody") for edit in edits):
        return []
    for group in groups:
        for offset, (_, paragraph) in enumerate(group):
            text = para_text(paragraph).strip()
            if len(word_tokens(text)) < 3 or offset == 0 or offset == len(group) - 1:
                continue
            # A bullet that occurs elsewhere in the document is not extra, even if
            # this page's extraction omitted it.
            if any(locate(unit, text) for unit in evidence):
                continue
            before = para_text(group[offset - 1][1]).strip()
            after = para_text(group[offset + 1][1]).strip()
            candidates = []
            for unit in evidence:
                first, last = locate(unit, before), locate(unit, after)
                if first and last and first[1] <= last[0]:
                    candidates.append(unit)
            unique = {(unit.page, unit.block_id): unit for unit in candidates}
            if len(unique) != 1:
                continue
            removed = text
            unit = next(iter(unique.values()))
            if not unit.bbox:
                continue
            if unit.source != "native":
                confirmed = (settings.ocr_enabled and
                             verify_positioned_text(ir, unit, before, settings, checked_pages,
                                                    excerpt=True, forbidden=removed) and
                             verify_positioned_text(ir, unit, after, settings, checked_pages,
                                                    excerpt=True, forbidden=removed))
                if not confirmed:
                    continue
            original_index, paragraph = group[offset]
            body.remove(paragraph._p)
            proof = unit.reference()
            proof.update(alignment=.96, text=unit.text, verified_absence=True)
            reason = "Adjacent bullets occur in the source passage, and two positioned OCR reads confirm this item is extra."
            corrected = change_record(ir, number, shape, original_index + 1, removed, "", .96,
                                      "applied", reason, unit, change_type="extra_text")
            corrected["proposals"] = [{"type": "extra_text", "old": removed, "new": "",
                                       "oov": True, "applied": True}]
            prior = next((record for record in reversed(records)
                          if record.get("slide") == number and record.get("shape_id") == shape.shape_id
                          and record.get("paragraph") == original_index + 1
                          and record.get("old_content") == removed), None)
            if prior is not None:
                prior.update(corrected)
            else:
                records.append(corrected)
            removals.append((body_path, body, shape.shape_id))
            break
    return removals


def align_enumerations(slide, shape, number, evidence, pages, ir, settings, checked_pages, records):
    """Correct a bullet list against the single source enumeration its siblings identify.

    Every replacement or restored item is copied from the source passage, and an
    OCR-backed passage must be reread independently before anything is applied.
    Returns the changed text body, or ``None`` when the slide was left untouched.
    """
    from copy import deepcopy
    from powerpoint.enumerations import align_bullets, ordinal_gap

    paragraphs = list(shape.text_frame.paragraphs)

    def marker(paragraph):
        props = paragraph._p.find(qn("a:pPr"))
        bullet = props.find(qn("a:buChar")) if props is not None else None
        return (bullet.get("char"), props.get("lvl", "0"), props.get("marL")) if bullet is not None else None

    groups, current = [], []
    for index, paragraph in enumerate(paragraphs):
        value = marker(paragraph)
        if current and value != marker(current[-1][1]):
            groups.append(current)
            current = []
        if value is not None and editable_paragraph(paragraph) and para_text(paragraph).strip():
            current.append((index, paragraph))
        elif current:
            groups.append(current)
            current = []
    if current:
        groups.append(current)
    body = shape.text_frame._txBody
    changed = False
    removals, additions = [], []
    for group in groups:
        if len(group) < 2 or group[0][0] == 0:
            continue
        texts = [para_text(paragraph).strip() for _, paragraph in group]
        intro = para_text(paragraphs[group[0][0] - 1])
        for unit in evidence:
            if pages and unit.page not in pages:
                continue
            for position, clause in ordinal_gap(texts, unit.text):
                record = change_record(
                    ir, number, shape, group[min(position, len(group) - 1)][0] + 1, "", "", .6, "review",
                    "The source continues this numbered sequence with an item the slide does not show. The "
                    "slide rewords its source, so the item is reported with its source clause, not inserted.",
                    unit, change_type="missing_bullet")
                record["proposed_content"] = clause
                record["original_bullets"] = list(texts)
                record["proposals"] = [{"type": "missing_bullet", "old": "", "new": clause,
                                        "applied": False, "oov": True}]
                records.append(record)
        found = []
        for unit in evidence:
            if pages and unit.page not in pages:
                continue
            proposal = align_bullets(texts, unit.text, intro)
            if proposal:
                found.append((proposal, unit))
        if not found:
            continue
        found.sort(key=lambda row: (row[0].anchors, row[0].exact), reverse=True)
        proposal, unit = found[0]
        signature = [(op.kind, op.index, ws_lower(op.new)) for op in proposal.operations]
        if any((other.anchors, other.exact) == (proposal.anchors, proposal.exact)
               and [(op.kind, op.index, ws_lower(op.new)) for op in other.operations] != signature
               for other, _ in found[1:]):
            continue
        # A bullet the enumeration confirms word for word needs no further review.
        edited = {operation.index for operation in proposal.operations if operation.kind != "insert"}
        confirmed = {index + 1 for offset, (index, _) in enumerate(group) if offset not in edited}
        records[:] = [row for row in records
                      if not (row.get("slide") == number and row.get("shape_id") == shape.shape_id
                              and row.get("paragraph") in confirmed and row.get("action") == "review"
                              and row.get("change_type") != "missing_bullet")]
        for operation in proposal.operations:
            index, paragraph = group[min(operation.index, len(group) - 1)]
            if operation.kind == "remove" and any(
                    contains_words(" ".join(word_tokens(other.text)), word_tokens(operation.old))
                    for other in evidence):
                continue
            verified = unit.reliable or bool(
                settings.ocr_enabled and unit.bbox and verify_positioned_text(
                    ir, unit, operation.evidence, settings, checked_pages, excerpt=True,
                    forbidden=operation.old if operation.kind == "remove" else None))
            reason = ("Sibling bullets and the introducing line identify one source enumeration; "
                      + ("the native PDF text supplies this item." if unit.reliable else
                         "two independent OCR reads confirm this item in sequence.")
                      if verified else
                      "The source enumeration suggests this change, but an independent read did not confirm it.")
            kind = {"replace": "word_error", "remove": "extra_text", "insert": "missing_bullet"}[operation.kind]
            position = index + 1 if operation.kind != "insert" else group[operation.index][0] + 1
            record = change_record(ir, number, shape, position, operation.old,
                                   operation.new if verified else "", .97 if verified else .6,
                                   "applied" if verified else "review", reason, unit, change_type=kind)
            record["proposals"] = [{"type": kind, "old": operation.old, "new": operation.new,
                                    "applied": verified, "oov": True}]
            record["source"].update(source_enumeration=proposal.sentence, verified_text=operation.evidence,
                                    anchors=proposal.anchors)
            if operation.kind == "insert":
                record["original_bullets"] = list(texts)
            if not verified:
                record["proposed_content"] = operation.new or None
            prior = next((row for row in reversed(records)
                          if row.get("slide") == number and row.get("shape_id") == shape.shape_id
                          and row.get("paragraph") == position and row.get("action") == "review"
                          and row.get("old_content") == operation.old and operation.kind != "insert"), None)
            if prior is not None:
                prior.clear()
                prior.update(record)
            else:
                records.append(record)
            if not verified:
                continue
            changed = True
            if operation.kind == "replace":
                apply_text_edit(paragraph, operation.new)
            elif operation.kind == "remove":
                removals.append(paragraph._p)
            else:
                template = group[operation.index - 1][1]
                clone = deepcopy(template._p)
                runs = clone.findall(qn("a:r"))
                for extra in runs[1:]:
                    clone.remove(extra)
                runs[0].find(qn("a:t")).text = operation.new
                additions.append((group[operation.index][1]._p, clone))
    for target, clone in additions:
        target.addprevious(clone)
    for node in removals:
        body.remove(node)
    if not changed:
        return None
    return slide._element.getroottree().getelementpath(body), body, shape.shape_id


CITATION = re.compile(r"\(([^()]*?(?<!\d)(?:1[89]|20)\d{2}[a-z]?)\)")


def citation_keys(text: str) -> list[tuple[tuple[str, ...], str]]:
    """(normalised words, printed text) for every author-year citation in the text."""
    return [(tuple(word_tokens(part)), part.strip())
            for match in CITATION.finditer(text) for part in match[1].split(";") if part.strip()]


def citation_repairs(text: str, units: list[Unit], known: set) -> list[tuple[str, str | None, Unit | None]]:
    """Slide citations the document does not contain, with the unique close source citation.

    The replacement is copied from the matched source passage. ``None`` means no
    single source citation is clearly the intended one; that goes to review.
    """
    repairs = []
    for key, printed in citation_keys(text):
        if len(key) < 2 or key in known:
            continue
        replacement = None
        for unit in units:
            ranked = sorted({(fuzz.ratio(" ".join(key), " ".join(other)), value)
                             for other, value in citation_keys(unit.text)}, reverse=True)
            if ranked and ranked[0][0] >= 72 and (len(ranked) == 1 or ranked[0][0] - ranked[1][0] >= 6):
                def authors(words):
                    return tuple(word for word in words if len(word) > 1 and not word[:1].isdigit())
                best = tuple(word_tokens(ranked[0][1]))
                same_authors = {other for other, _ in citation_keys(unit.text) if authors(other) == authors(best)}
                if authors(key) == authors(best) and len(same_authors) > 1:
                    break       # only the year differs and these authors have several works: do not guess
                replacement = (ranked[0][1], unit)
                break
        repairs.append((printed, *(replacement or (None, None))))
    return repairs


def source_pages(slide, total: int) -> set[int]:
    if not slide.has_notes_slide or slide.notes_slide.notes_text_frame is None:
        return set()
    notes = slide.notes_slide.notes_text_frame.text
    match = re.search(r"^Source:\s*pages?\s+(\d+(?:(?:\s*[,–-]\s*|\s+and\s+)\d+)*)", notes, re.I | re.M)
    if not match:
        return set()
    raw = match[1]
    pages = {int(page) for page in re.findall(r"\d+", raw)}
    for start, end in re.findall(r"(\d+)\s*[-–]\s*(\d+)", raw):
        pages.update(range(max(1, int(start)), min(total, int(end)) + 1))
    return {page for page in pages if 1 <= page <= total}


def repair_presentation(ir: DocIR, source: Path, target: Path, settings: Settings, *, progress=None,
                        analysis_only: bool = False) -> dict:
    from powerpoint.repair_qa import write_qa

    started = time.monotonic()
    with model_audit.scope(ir.doc_id, ir.meta.get("source_sha256"),
                           trace_id=ir.meta.get("execution_trace_id")) as trace:
        report = _repair_presentation(ir, source, target, settings, progress, analysis_only=analysis_only)
        report["verification_executions"] = trace["executions"]
    report["repair_seconds"] = round(time.monotonic() - started, 2)
    if not analysis_only:
        report["qa_artifacts"] = write_qa(ir, target, report)
    return report


def _repair_presentation(ir, source, target, settings, progress=None, *, analysis_only: bool = False):
    from powerpoint.numbering import numbering
    from powerpoint.validation import verify_presentation
    from quality.slide_preview import renderer

    if source.resolve() == target.resolve() or (target.exists() and target.samefile(source)):
        raise ValueError("Choose an output path different from the original presentation.")
    evidence = build_evidence(ir, settings)
    retrieval = EvidenceIndex(evidence, settings)
    vocab = Counter(token.lower() for unit in evidence for token in TOK.findall(unit.text) if token.isalnum())
    known_citations = {key for unit in evidence for key, _ in citation_keys(unit.text)}
    deck = open_deck(source)
    records = []
    edits = defaultdict(list)
    removed_text_bodies = {}
    compatibility_bullets = defaultdict(list)
    checked_pages = {}
    visual_evidence_cache: dict[int, list[Unit]] = {}
    equation_sources = list(formulas.equation_evidence(ir))
    tables = list(structured.source_tables(ir))
    links = structured.source_links(ir)
    lists = list(bullets.source_lists(ir))
    media = {}
    native_pictures = bool(settings.amend_render_validation and renderer())
    if any(label for label, _, _ in equation_sources) and settings.ocr_enabled:
        with ZipFile(source) as original:
            used_media = equation_images.media_usage(original)
    else:
        used_media = None
    inventory = Counter()
    slide_shapes = [list(iter_shapes(slide.shapes)) for slide in deck.slides]
    compatibility_text = [missing_content.compatibility_body_text(slide) for slide in deck.slides]
    direct_pages = [retrieval.corroborated_pages("\n".join(
                  [shape.text for shape in shapes if shape.has_text_frame and not is_furniture(shape)]
                  + compatibility_text[index]), set()) for index, shapes in enumerate(slide_shapes)]
    alignment_summary = []
    for number, (slide, shapes) in enumerate(zip(deck.slides, slide_shapes), 1):
        part = str(slide.part.partname).lstrip("/")
        numeric_source_claims = {}
        if progress:
            progress("pptx_analysis", number, len(deck.slides))
        hints = source_pages(slide, len(ir.pages)) if settings.amend_use_notes else set()
        if settings.amend_use_notes and slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
            hints = retrieval.corroborated_pages(slide.notes_slide.notes_text_frame.text, hints)
            inventory["notes"] += 1
        context = slide.shapes.title.text if slide.shapes.title is not None else ""
        anchors = direct_pages[number - 1]
        neighbors = set().union(*direct_pages[max(0, number - 2):number + 1]) - anchors
        alignment_summary.append({"slide": number, "title": context, "visible_anchor_pages": sorted(anchors),
                                  "speaker_note_pages": sorted(hints), "neighbor_pages": sorted(neighbors)})
        alignment_summary[-1]["has_visual_content"] = any(
            shape.shape_type == MSO_SHAPE_TYPE.PICTURE or shape.has_chart or shape.has_table for shape in shapes
        ) or bool(compatibility_text[number - 1])
        hints |= anchors or neighbors
        for shape in shapes:
            inventory["shapes_inspected"] += 1
            inventory[str(shape.shape_type)] += 1
            if shape.has_table:
                inventory["table_cells"] += len(shape.table.rows) * len(shape.table.columns)
                inspect_table(ir, slide, number, shape, tables, records, edits)
                continue
            if not shape.has_text_frame:
                image = equation_images.inspect(slide, shape, equation_sources, ir.path, used_media, settings) if used_media else None
                if image:
                    locator, old, new, proof, replacement, reason = image
                    if replacement:
                        key, value = replacement
                        media[key] = value
                        locator["media_part"] = key
                        locator["picture_frame"] = tuple(getattr(shape, name) for name in ("left", "top", "width", "height"))
                        if native_pictures and (native := equation_images.editable_picture(slide, shape, proof)):
                            patch, tokens = native
                            edits[part].append(patch)
                            locator.update(editable_picture_position=patch.position,
                                           editable_picture_part=part, native_equation_generated=True)
                            proof["expected_tokens"] = tokens
                    records.append(object_record(ir, number, locator, old, new, "equation_image", proof, bool(replacement), reason))
                if shape.has_chart:
                    try:
                        findings = structured.chart_discrepancies(shape.chart, tables)
                    except (IndexError, KeyError, TypeError, ValueError, AttributeError):
                        findings = None
                    if findings is None:
                        records.append(change_record(ir, number, shape, 0, "", "", 0, "review",
                                                     "Chart data did not identify a unique source table.",
                                                     change_type="chart_review"))
                    else:
                        for series, category, old, new, proof in findings:
                            locator = {"shape_id": shape.shape_id, "shape": shape.name,
                                       "series": series, "category": category}
                            records.append(object_record(ir, number, locator, old, new, "chart_value", proof, False,
                                                         "The chart differs from its source cell. Review the cached series and workbook together."))
                continue
            if is_furniture(shape) or shape.name.lower().startswith("breadcrumb"):
                continue
            for index, paragraph in enumerate(shape.text_frame.paragraphs, 1):
                inventory["text_paragraphs"] += 1
                if not editable_paragraph(paragraph):
                    continue
                text = para_text(paragraph)
                if len(text.strip()) < 6 or sum(char.isalpha() for char in text) < 4:
                    continue
                shortlisted = retrieval.shortlist(text, context, hints)
                matches = candidate_matches(text, shortlisted, [unit.norm for unit in shortlisted], vocab, settings)
                has_supported_alignment = any(
                    match.alignment.mode == "high"
                    and any(edit.get("applied") for edit in match.alignment.edits)
                    and (has_local_bbox(match.unit)
                         or not any(requires_local_ocr(edit, match.unit)
                                    for edit in match.alignment.edits if edit.get("applied")))
                    for match in matches)
                if len(word_tokens(text)) > 8 and not has_supported_alignment:
                    page_order = []
                    for page_number in ([match.unit.page for match in matches[:8]]
                                        + [unit.page for unit in shortlisted[:8]]
                                        + sorted(hints)):
                        if page_number not in page_order:
                            page_order.append(page_number)
                    page_order = page_order[:4]
                    visual_units = []
                    for page_number in page_order:
                        if page_number not in visual_evidence_cache:
                            visual_evidence_cache[page_number] = visual_text_units(ir, {page_number})
                        visual_units.extend(visual_evidence_cache[page_number])
                    visual_matches = candidate_matches(
                        text, visual_units, [unit.norm for unit in visual_units], vocab, settings)
                    visual_corrections = [match for match in visual_matches
                                          if match.alignment.mode == "high"
                                          and any(edit.get("applied") for edit in match.alignment.edits)]
                    if visual_corrections:
                        matches = visual_corrections
                for printed, replacement, unit in (citation_repairs(
                        text, [match.unit for match in matches[:3]], known_citations) if matches else ()):
                    confirmed = bool(replacement) and (unit.reliable or bool(
                        settings.ocr_enabled and unit.bbox
                        and verify_positioned_text(ir, unit, replacement, settings, checked_pages, excerpt=True)))
                    revised = text.replace(printed, replacement, 1) if confirmed else text
                    record = change_record(
                        ir, number, shape, index, text, revised if confirmed else "", .95 if confirmed else .5,
                        "applied" if confirmed else "review",
                        "The citation differs from the single matching citation in the source passage, which "
                        "an independent read confirms." if confirmed else
                        "This citation does not occur in the source and no single source citation is clearly meant.",
                        unit or matches[0].unit, change_type="citation")
                    record["proposals"] = [{"type": "citation", "old": printed, "new": replacement or "",
                                            "applied": confirmed, "oov": True}]
                    records.append(record)
                    if confirmed:
                        record_text_edit(slide, paragraph, revised, edits)
                        text = revised
                        matches = candidate_matches(text, shortlisted, [item.norm for item in shortlisted],
                                                    vocab, settings)
                if not matches:
                    if sum(char.isalpha() for char in text) >= 25:
                        records.append(change_record(ir, number, shape, index, text, "", 0, "review",
                                                     "No matching passage found in the source PDF."))
                    continue

                best = matches[0]
                alignment = best.alignment
                title_variant = re.sub(r"\s*\((?:cont\.?|continued)\)\s*$", "", text, flags=re.I)
                if ws_lower(title_variant) == best.unit.norm:
                    continue
                numeric_source_conflict = (
                    alignment.mode == "high" and best.score >= settings.amend_review_match
                    and claim_numeric_source(numeric_source_claims, best, text, alignment.new_text)
                )
                proposals = [edit for edit in alignment.edits
                             if edit["old"].strip() != edit["new"].strip() and
                             (edit["applied"] or edit["oov"] or re.search(r"\d", edit["old"] + edit["new"]))]
                if not proposals:
                    continue
                short_fragment = 2 <= len(word_tokens(text)) <= 8
                conflicting = [match.unit.reference() for match in matches[1:]
                               if best.confidence - match.confidence <= 0.05
                               and (not short_fragment or match.unit.page == best.unit.page)
                               and any(edit.get("applied") for edit in match.alignment.edits)
                               and match.alignment.new_text != alignment.new_text]
                applied_edits = [edit for edit in proposals if edit["applied"]]
                safe_edits = all(local_edit(edit, alignment.new_text, best.unit.text) for edit in applied_edits)
                local_verification_edits = [edit for edit in applied_edits
                                            if requires_local_ocr(edit, best.unit)]
                score_threshold = settings.amend_min_match
                if local_verification_edits:
                    # A short source phrase can score slightly below the paragraph
                    # threshold even when its exact replacement and neighboring
                    # words are confirmed by independent visual OCR below.
                    score_threshold = max(settings.amend_review_match, score_threshold - 5)
                anchored_only = alignment.mode == "mid" and all(edit.get("anchored") for edit in applied_edits)
                supported = (not conflicting and not numeric_source_conflict and bool(applied_edits) and safe_edits
                             and (alignment.mode == "high" or anchored_only) and best.score >= score_threshold)
                nonlatin_native = (best.unit.source == "native" and not settings.amend_nonlatin_auto and
                                   any(has_nonlatin(edit["old"] + edit["new"]) for edit in applied_edits))
                distant_context_supported = all(
                    not distant_edit_to_function_word(edit)
                    and distant_edit_has_context(text, alignment.new_text, edit)
                    for edit in local_verification_edits)
                requires_ocr = best.unit.source == "ocr" or nonlatin_native or bool(local_verification_edits)
                verified_ocr = (supported and requires_ocr and settings.ocr_enabled
                                and confirm_ocr(ir, best, applied_edits, settings, checked_pages,
                                                positioned_only=bool(local_verification_edits)))
                verified_local_edits = positioned_corrections_verified(local_verification_edits, verified_ocr)
                distant_context_supported = distant_context_supported or verified_local_edits
                apply = (supported and distant_context_supported
                         and ((best.unit.reliable and not requires_ocr) or verified_ocr))
                if apply:
                    reason = ("The replacement and adjacent source text agree across independent OCR reads." if verified_ocr
                              else "An unambiguous replacement is supported by the native PDF passage.")
                elif conflicting:
                    reason = "Multiple source passages support different text."
                elif numeric_source_conflict:
                    reason = "A different numeric value in this same slide paragraph already matched the same PDF source passage."
                elif not best.unit.reliable:
                    reason = "Source extraction requires verification before this edit can be applied."
                else:
                    reason = "The alignment does not support a high-confidence replacement in the existing text."
                if apply:
                    record_text_edit(slide, paragraph, alignment.new_text, edits)
                record = change_record(ir, number, shape, index, text, alignment.new_text if apply else "",
                                       best.confidence, "applied" if apply else "review", reason, best.unit)
                record["proposals"] = applied_edits if apply else proposals
                record["gate"] = {
                    "match_score": round(float(best.score), 1), "score_threshold": score_threshold,
                    "alignment_mode": alignment.mode, "has_applied_edit": bool(applied_edits),
                    "local_edits": safe_edits, "conflicting_sources": len(conflicting),
                    "numeric_source_conflict": bool(numeric_source_conflict),
                    "context_supported": bool(distant_context_supported),
                    "second_read_required": bool(requires_ocr), "second_read_agrees": bool(verified_ocr)}
                if not apply:
                    record["proposed_content"] = alignment.new_text if alignment.new_text != text else None
                if len(record["proposals"]) == 1:
                    record["change_type"] = record["proposals"][0]["type"]
                if conflicting:
                    record["alternatives"] = conflicting
                if verified_ocr:
                    ids = [row["execution_id"] for row in model_audit.since(0)
                           if row.get("page") == best.unit.page and row["validation"] == "passed"]
                    record["source"]["execution_ids"].extend(ids)
                records.append(record)
            enumerated = align_enumerations(slide, shape, number, evidence, hints, ir, settings,
                                            checked_pages, records)
            if enumerated:
                removed_text_bodies[(part, enumerated[0])] = enumerated[1:]
            restored = None if enumerated else bullets.missing_bullet(slide, shape, lists, edits.get(part, ()))
            if restored:
                index, proof, patch = restored
                source_unit = next((unit for unit in evidence if unit.page == proof["page"]
                                    and unit.block_id == proof.get("block_id")), None)
                verified = bool(source_unit and source_unit.reliable)
                if source_unit and not verified and settings.ocr_enabled:
                    source_match = Match(source_unit, Alignment(source_unit.text, 1.0, [], "high"), 100)
                    verified = confirm_ocr(
                        ir, source_match,
                        [{"type": "missing_words", "old": "", "new": proof["text"]}],
                        settings, checked_pages, positioned_only=True)
                    page_text = checked_pages.get(source_unit.page, "")
                    if not page_text:
                        crop_reads = [reads for key, reads in checked_pages.items()
                                      if isinstance(key, tuple) and key[0] == source_unit.page]
                        page_text = " ".join(line for reads in crop_reads for read in reads
                                             for line, confidence in read if confidence >= 78)
                    page_text = " ".join(word_tokens(page_text))
                    intro_context = word_tokens(proof.get("list_intro", ""))[-5:]
                    tail_context = word_tokens(proof.get("list_tail", ""))[:6]
                    verified = (verified and contains_words(page_text, intro_context)
                                and contains_words(page_text, tail_context))
                if verified:
                    edits[part].append(patch)
                proof["verified_source_list"] = verified
                locator = {"shape_id": shape.shape_id, "shape": shape.name, "paragraph": index,
                           "original_bullets": [paragraph.text for paragraph in shape.text_frame.paragraphs]}
                reason = ("The source enumeration and its surrounding text agree across independent OCR reads."
                          if verified else "The source suggests a missing list item, but its full context could not be independently confirmed.")
                records.append(object_record(ir, number, locator, "", proof["text"], "missing_bullet", proof,
                                             verified, reason))
            removed = remove_unsupported_bullet(slide, shape, number, evidence, ir, settings,
                                                checked_pages, records, edits[part])
            for body_path, body, shape_id in removed:
                removed_text_bodies[(part, body_path)] = (body, shape_id)
        with ZipFile(source) as original:
            root = parse(original.read(part))
            inventory["office_math_nodes"] += sum(1 for _ in root.iter(qn("m:oMath")))
            inventory["compatibility_objects"] += len(root.xpath("//*[local-name()='AlternateContent']"))
            for candidate in compatibility.missing_bullet_candidates(root, ir):
                block_id = candidate["block"].source_reference.get("block_id")
                unit = next((item for item in evidence if item.page == candidate["page"]
                             and item.block_id == block_id), None)
                if unit is None:
                    continue
                verified = unit.reliable
                if not verified and settings.ocr_enabled and unit.bbox:
                    verified = all(verify_positioned_text(ir, unit, text, settings, checked_pages, excerpt=True)
                                   for text in (candidate["items"][0], candidate["text"],
                                                candidate["items"][-1]))
                proof = {**unit.reference(), "alignment": .97, "text": unit.text,
                         "missing_list_item": candidate["text"],
                         "verified_source_list": verified}
                locator = {"shape_id": candidate["shape_id"], "shape": candidate["shape"],
                           "paragraph": candidate["index"] + 1,
                           "picture_frame": candidate["frame"],
                           "original_bullets": candidate["existing"],
                           "compatibility_choice": True}
                reason = ("The PDF lists this item between the two visible bullets; two positioned OCR reads confirm the sequence."
                          if verified else "The PDF suggests a missing list item, but its source crop needs review.")
                records.append(object_record(ir, number, locator, "", candidate["text"],
                                             "missing_bullet", proof, verified, reason))
                if verified:
                    compatibility_bullets[(part, candidate["body_path"])].append(candidate)
            for locator, old, new, proof, changes, reason in formulas.inspect_formulas(root, equation_sources, hints):
                if changes:
                    edits[part].extend(changes)
                records.append(object_record(ir, number, locator, old, new, "equation", proof, bool(changes), reason))
            for locator, old, new, unit, excerpt, changes in compatibility.inline_intervals(root, evidence):
                confirmed = bool(changes) and (unit.reliable or (
                    settings.ocr_enabled and unit.bbox and
                    verify_positioned_text(ir, unit, excerpt, settings, checked_pages, interval=new)))
                if confirmed:
                    edits[part].extend(changes)
                proof = {**unit.reference(), "expected_tokens": list(new)}
                records.append(object_record(ir, number, locator, old, new, "equation", proof, confirmed,
                                             "Matching variable and prose identify the source interval." if confirmed else
                                             "The source interval or its Office structure needs independent review."))
            for locator, old, new, page, block, line, source_text, patch in compatibility.algorithm_references(root, ir):
                proof = {"page": page.n, "bbox": block.line_boxes[line], "text": source_text, "extraction": block.source,
                         "block_id": block.source_reference.get("block_id")}
                field = Unit(source_text, ws_lower(source_text), page.n, "", block.conf, block.source,
                             False, block.ocr_engine, bbox=block.line_boxes[line], kind="algorithm_line", language=block.lang)
                reliable = _reliable_native_region(page, block)
                apply = reliable or (settings.ocr_enabled and verify_positioned_text(ir, field, new, settings, checked_pages))
                if apply:
                    edits[part].append(patch)
                records.append(object_record(ir, number, locator, old, new, "algorithm_reference", proof, apply,
                                             "Adjacent algorithm lines identify the numbered source reference." if apply else
                                             "The matching algorithm line could not be independently confirmed."))
            for rel_part, patch, proof, pointer, text_edits in structured.hyperlink_edits(original, part, root, links):
                shape = next(pointer.iterancestors(qn("p:sp")), None)
                node = shape.find(".//" + qn("p:cNvPr")) if shape is not None else None
                locator = {"shape_id": int(node.get("id")) if node is not None else None,
                           "shape": node.get("name") if node is not None else "Hyperlink",
                           "relationship_part": rel_part, "visible_url_edited": bool(text_edits)}
                occupied = {edit.path for edit in edits.get(part, ())}
                can_apply = not any(edit.path in occupied for edit in text_edits)
                if can_apply:
                    edits[rel_part].append(patch)
                    if text_edits:
                        edits[part].extend(text_edits)
                records.append(object_record(ir, number, locator, patch.old, patch.new, "hyperlink", proof, can_apply,
                                             "The displayed address and the PDF identify a unique complete URL." if can_apply
                                             else "A separate edit overlaps the linked text and requires review."))
    if compatibility_bullets:
        with ZipFile(source) as original:
            for (part, body_path), additions in compatibility_bullets.items():
                baseline_root = parse(original.read(part))
                baseline_body = baseline_root.find(body_path)
                if baseline_body is None:
                    raise ValueError("The compatibility text body for a verified list item is missing.")
                old_value = formulas.canonical(baseline_body)
                descendants = [edit for edit in edits[part]
                               if edit.path.startswith(body_path + "/") and not edit.position]
                if any(edit.path == body_path and edit.tag == qn("p:txBody") for edit in edits[part]):
                    raise ValueError("A restored list item overlaps another whole-text edit.")
                for edit in descendants:
                    node = find_patch(baseline_root, edit)
                    if node is None or node.tag != edit.tag or patch_value(node, edit) != edit.old:
                        raise ValueError("A source-backed list correction no longer matches its original text.")
                    set_patch_value(node, edit, edit.new)
                updated_body = baseline_root.find(body_path)
                for candidate in sorted(additions, key=lambda item: item["index"], reverse=True):
                    paragraphs = updated_body.findall(qn("a:p"))
                    index = candidate["index"]
                    if index > len(paragraphs):
                        raise ValueError("The target bullet position is outside its source text body.")
                    target_node = paragraphs[index] if index < len(paragraphs) else None
                    clone = candidate["paragraph"]
                    if target_node is None:
                        updated_body.append(clone)
                    else:
                        updated_body.insert(updated_body.index(target_node), clone)
                new_value = formulas.canonical(updated_body)
                edits[part] = [edit for edit in edits[part]
                               if not edit.path.startswith(body_path + "/")]
                edits[part].insert(0, RunEdit(body_path, old_value, new_value, qn("p:txBody")))

    if removed_text_bodies:
        with ZipFile(source) as original:
            for (part, body_path), (body, _) in removed_text_bodies.items():
                baseline_root = parse(original.read(part))
                baseline = baseline_root.find(body_path)
                if baseline is None:
                    raise ValueError("The source bullet text body could not be verified.")
                old_value, new_value = formulas.canonical(baseline), formulas.canonical(body)
                if old_value == new_value:
                    continue
                descendants = [edit for edit in edits[part] if edit.path.startswith(body_path + "/")]
                if any(edit.tag == qn("p:txBody") for edit in descendants):
                    raise ValueError("A bullet removal overlaps another whole-text edit.")
                edits[part] = [edit for edit in edits[part]
                               if not edit.path.startswith(body_path + "/")]
                edits[part].insert(0, RunEdit(body_path, old_value, new_value, qn("p:txBody")))

    recovered_records, recovered_slides = missing_content.recover_missing_content(ir, deck, alignment_summary)
    if recovered_slides:
        with ZipFile(source) as original:
            for part, slide in recovered_slides.items():
                patch = missing_content.tree_patch(parse(original.read(part)), slide)
                if patch:
                    edits[part].insert(0, patch)
        records.extend(recovered_records)

    for item in numbering(deck, edits):
        if item.get("old") != item.get("new"):
            location = {"slide": item["slide"], "shape_id": item["shape_id"], "shape": item["shape"]}
            records.append({**item, "action": "applied", "change_type": "slide_number", "confidence": 1,
                            "document": ir.doc_id, "original_location": location, "new_location": location,
                            "old_content": item["old"], "new_content": item["new"],
                            "reason": "Updated the cached number in the existing slide-number field or shape.",
                            "source": {"part": item["part"], "expected_number": item["expected"]}})
    if analysis_only:
        return {"slides": len(deck.slides), "applied": [], "review": [], "records": [],
                "status": "analysis_only", "candidate_corrections": sum(
                    record.get("action") == "applied" for record in records),
                "object_inventory": dict(inventory), "slide_source_alignment": alignment_summary}
    for index, record in enumerate(records, 1):
        record["error_id"] = f"E{index:04d}"
    from powerpoint.advisory import review
    advisory = review(records, settings)
    if progress:
        progress("pptx_correction", len(deck.slides), len(deck.slides))
    target.parent.mkdir(parents=True, exist_ok=True)
    prefix = "p-"
    temp_parent = temporary_parent_for(target.parent, target.name, prefix=prefix)
    with TemporaryDirectory(prefix=prefix, dir=temp_parent) as temp:
        staged = Path(temp) / target.name
        write_deck(source, staged, edits, len(deck.slides), media=media)
        validation = verify_presentation(source, staged, edits, records, settings.amend_render_validation, media=media)
        iterations = 1
        render_first = validation["render"]
        fallback = [row for row in records if row.get("native_equation_generated") and
                    row.get("render_verification") != "confirmed"]
        if fallback:
            for row in fallback:
                part = row["editable_picture_part"]
                position = row["editable_picture_position"]
                edits[part] = [patch for patch in edits[part] if patch.position != position]
                row["native_equation_generated"] = False
                row["editable_picture_validation"] = "native_layout_unconfirmed"
            write_deck(source, staged, edits, len(deck.slides), media=media)
            validation = verify_presentation(source, staged, edits, records, settings.amend_render_validation, media=media)
            iterations += 1
        failed = {record["slide"] for record in records if record["validation_status"] == "visible_write_back_failure"}
        if failed:
            rejected = {str(deck.slides[number - 1].part.partname).lstrip("/") for number in failed}
            rejected.update(record["relationship_part"] for record in records if record["slide"] in failed
                            and record["action"] == "applied" and record["change_type"] == "hyperlink")
            for record in records:
                if record["slide"] in failed and record.get("media_part"):
                    media.pop(record["media_part"], None)
            edits = {part: ops for part, ops in edits.items() if part not in rejected}
            for record in records:
                if record["slide"] in failed and record["action"] == "applied":
                    record.update(action="review", render_verification="reverted",
                                  proposed_content=record["new"], recommended_action="human review",
                                  reason="The rendered slide failed its visible-content check. The slide edits were reverted.")
            write_deck(source, staged, edits, len(deck.slides), media=media)
            validation = verify_presentation(source, staged, edits, records, settings.amend_render_validation, media=media)
            iterations += 1
        if iterations > 1:
            validation["first_render"] = render_first
        validation["iterations"] = iterations
        staged.replace(target)
    return {"slides": len(deck.slides), "applied": [r for r in records if r["action"] == "applied"],
            "review": [r for r in records if r["action"] == "review"], "records": records,
            "slide_numbering": numbering(open_deck(target)), "status": "updated" if edits or media else "unchanged",
            "object_inventory": dict(inventory), "presentation_validation": validation, "advisory": advisory,
            "slide_source_alignment": alignment_summary}


def inspect_table(ir, slide, number, shape, sources, records, edits):
    table = shape.table
    candidates = structured.table_matches(table, sources)
    if not candidates:
        records.append(change_record(ir, number, shape, 0, "", "", 0, "review",
                                     "The table headers and row labels do not identify a source grid.",
                                     change_type="table_alignment"))
        return
    page, block, grid = candidates[0]
    for (row, col), source in grid.items():
        target = table.cell(row, col)
        if source is None or target.is_spanned or target.is_merge_origin:
            continue
        old, new = target.text, source.text
        if ws_lower(old) == ws_lower(new):
            continue
        consistent = all(other.get((row, col)) is not None and ws_lower(other[row, col].text) == ws_lower(new)
                         for _, _, other in candidates[1:])
        paragraphs = target.text_frame.paragraphs
        reliable = _reliable_native_region(page, block)
        can_apply = (consistent and reliable and len(paragraphs) == 1 and editable_paragraph(paragraphs[0])
                     and bool(new.strip()) and source.rowspan == source.colspan == 1)
        if can_apply:
            record_text_edit(slide, paragraphs[0], new, edits)
        locator = {"shape_id": shape.shape_id, "shape": shape.name, "row": row + 1, "column": col + 1}
        proof = {"page": page.n, "bbox": source.bbox or block.bbox, "text": new, "extraction": block.source,
                 "table_row": source.row + 1, "table_column": source.col + 1}
        records.append(object_record(ir, number, locator, old, new, "table_cell", proof, can_apply,
                                     "Row and column labels identify this source cell." if can_apply else
                                     "Matched source cell is ambiguous or cannot be edited safely."))


def object_record(ir, slide, locator, old, new, category, proof, applied, reason):
    location = {"slide": slide, **locator}
    return {**location, "document": ir.doc_id, "original_location": location, "new_location": dict(location),
            "change_type": category, "old": old, "new": new, "old_content": old, "new_content": new,
            "confidence": round(proof.get("alignment", .98), 3) if proof else 0,
            "source": proof, "action": "applied" if applied else "review",
            "recommended_action": "none" if applied else "human review", "reason": reason}


def change_record(ir: DocIR, slide: int, shape, paragraph: int, old: str, new: str, confidence: float,
                  action: str, reason: str, unit: Unit | None = None, *, change_type="text_correction") -> dict:
    location = {"slide": slide, "shape_id": shape.shape_id, "shape": shape.name, "paragraph": paragraph}
    return {"document": ir.doc_id, "original_location": location, "new_location": dict(location),
            "change_type": change_type, "old_content": old, "new_content": new,
            "old": old, "new": new, **location, "confidence": round(confidence, 3), "action": action,
            "recommended_action": "none" if action == "applied" else "human review", "reason": reason,
            "source": unit.reference() if unit else None}


def amend_deck(pdf: Path, pptx: Path, target: Path, work: Path, settings: Settings, audit: AuditLog, *,
               ir: DocIR | None = None) -> dict:
    from utils.cache import file_key

    started = time.monotonic()
    ir = ir if ir is not None else load_ir(pdf, work, settings, audit)
    if ir.meta.get("source_sha256") and file_key(pdf) != ir.meta["source_sha256"]:
        raise ValueError("Source PDF evidence does not match the selected PDF.")
    report = repair_presentation(ir, pptx, target, settings)
    changes_dir = work / "changes"
    changes_dir.mkdir(parents=True, exist_ok=True)
    (changes_dir / f"{pptx.stem}.json").write_text(json.dumps(report["records"], ensure_ascii=False, indent=2),
                                                encoding="utf-8")
    result = {"pptx": pptx.name, "pdf": pdf.name, "output": target.name, "slides": report["slides"],
              "applied": len(report["applied"]), "review": len(report["review"]), "status": report["status"],
              "types": dict(Counter(r["change_type"] for r in report["applied"])),
              "valid": True, "seconds": round(time.monotonic() - started, 2)}
    audit.event("powerpoint", "deck_done", **result)
    return {**result, "records": report["records"], "slide_numbering": report["slide_numbering"],
            "verification_executions": report["verification_executions"],
            "object_inventory": report["object_inventory"], "presentation_validation": report["presentation_validation"],
            "qa_artifacts": report["qa_artifacts"], "advisory": report["advisory"],
            "slide_source_alignment": report["slide_source_alignment"]}
