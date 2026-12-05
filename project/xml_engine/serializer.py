"""XML serializer (lxml). Configurable schema profiles; always escapes/filters illegal characters."""
from __future__ import annotations
import re
from collections import Counter
import regex
from dataclasses import replace
from pathlib import Path
from lxml import etree
from layout.model import DocIR, PageIR, Block, Span
from utils.textutil import xml_safe, lang_attr, xml_script_digits, direction_of, table_base_direction

BLOCK_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6", "p", "ul", "ol", "li", "table", "caption", "thead", "tbody", "tr", "th", "td",
              "figure", "img", "figcaption", "blockquote", "pre", "hr", "header", "footer", "aside"}
INLINE_TAGS = {"strong", "em", "u", "del", "ins", "sup", "sub", "br", "code", "a", "span"}
STRUCT_TAGS = {"document", "page"}
ALLOWED = BLOCK_TAGS | INLINE_TAGS | STRUCT_TAGS

PROFILES = {
    "brief": {"page_attr": "n", "page_dims": False},
    "example": {"page_attr": "num", "page_dims": True},
}


def _style_key(s: Span):
    return (s.bold, s.italic, s.sup, s.sub, s.strike, s.link, s.formula, s.small_caps, s.underline)


def _runs(spans: list[Span]) -> list[Span]:
    out: list[Span] = []
    for s in spans:
        if out and _style_key(out[-1]) == _style_key(s):
            out[-1] = replace(s, text=out[-1].text + s.text)
        else:
            out.append(Span(**{**s.__dict__}))
    return out


# Upper-case runs use Unicode letter properties so accented capitals (for example
# "URBANISTICKÝ OBVOD" or "ČÍSLO") are recognized like ASCII ones. The reference
# XML marks every upper-case token, including one-letter words and initials, and
# keeps neighbouring capital words in one run.
_UP = r"\p{Lu}"
_UPN = r"[\p{Lu}0-9]"
CAPS_TOKEN = regex.compile(
    rf"(?<![\w.'’-])(?:"
    rf"(?P<word>{_UP}{_UPN}*(?:-{_UPN}+)+|{_UP}{_UPN}+|{_UP}*\d{_UPN}*{_UP}{_UPN}*)(?![\w])"
    rf"|(?P<initial>{_UP}\.)(?![\w])"
    rf"|(?P<single>{_UP})(?![\w'’-]))")
_CAPS_GAP = regex.compile(r"[ 	]+")


def caps_runs(text: str) -> list[tuple[int, int]]:
    """Return the character ranges of upper-case runs in reading order."""
    runs: list[list] = []
    for match in CAPS_TOKEN.finditer(text):
        kind = match.lastgroup
        if runs:
            start, end, previous = runs[-1]
            joins = (previous == "word" or (previous == "single" and kind in {"word", "single"})
                     or (previous == "initial" and kind in {"word", "initial"}))
            if joins and _CAPS_GAP.fullmatch(text, end, match.start()):
                runs[-1][1:] = [match.end(), kind]
                continue
        runs.append([match.start(), match.end(), kind])
    return [(start, end) for start, end, _ in runs]


# Inline element names used by the organizer's reference XML (sample profile).
SAMPLE_INLINE_NAMES = {"strong": "bold", "em": "italic", "u": "underline"}
SUPERSCRIPTS = re.compile(r"[\u00b9\u00b2\u00b3\u2070\u2074-\u2079]+")
SUBSCRIPTS = re.compile(r"[\u2080-\u2089]+")


def _styled_segments(runs, sample):
    for run in runs:
        if not sample:
            yield run, ""
            continue
        for segment in re.split(f"({SUPERSCRIPTS.pattern}|{SUBSCRIPTS.pattern})", run.text):
            if SUPERSCRIPTS.fullmatch(segment):
                yield replace(run, text=xml_script_digits(segment), sup=True, sub=False), ""
                continue
            if SUBSCRIPTS.fullmatch(segment):
                yield replace(run, text=xml_script_digits(segment), sup=False, sub=True), ""
                continue
            if run.small_caps:
                yield replace(run, text=segment), "small-caps"
                continue
            offset = 0
            for start, end in caps_runs(segment):
                if start > offset:
                    yield replace(run, text=segment[offset:start]), ""
                yield replace(run, text=segment[start:end]), "all-caps"
                offset = end
            if offset < len(segment):
                yield replace(run, text=segment[offset:]), ""


def _append_text(node: etree._Element, text: str) -> None:
    if len(node):
        node[-1].tail = (node[-1].tail or "") + text
    else:
        node.text = (node.text or "") + text


def _inline(el: etree._Element, text: str, spans: list[Span], *, sample: bool = False):
    text = xml_safe(text)
    if not spans or "".join(s.text for s in spans) != text:
        if not sample:
            el.text = text
            return
        spans = [Span(text=text)]
    if sample:
        el.text = ""
    if sample:
        # The reference marks emphasis that differs from its surroundings. A style
        # carried by the whole block is block typography, not inline markup.
        visible = [span for span in spans if span.text.strip()]
        uniform = {name: bool(visible) and all(getattr(span, name) for span in visible)
                   for name in ("bold", "italic", "underline")}
        if any(uniform.values()):
            spans = [replace(span, **{name: False for name, flag in uniform.items() if flag}) for span in spans]
    runs = _runs(spans)
    # In the sample profile one style wrapper covers its whole run and upper-case
    # segments nest inside it, so a styled phrase is reported once with its full text.
    open_key, open_node = None, None
    for run in runs:
        styled = bool(run.text.strip())
        for r, caps in _styled_segments([run], sample):
            t = xml_safe(r.text)
            if not t:
                continue
            visible = styled if sample else bool(t.strip())
            wrappers = []
            if r.formula: wrappers.append(("span", {"kind": "equation"}))
            if r.link: wrappers.append(("a", {"href": xml_safe(r.link)}))
            if r.bold and visible: wrappers.append(("strong", {}))
            if r.italic and visible: wrappers.append(("em", {}))
            if r.underline and visible: wrappers.append(("u", {}))
            if r.sup: wrappers.append(("sup", {}))
            if r.sub: wrappers.append(("sub", {}))
            if r.strike: wrappers.append(("del", {}))
            if sample:
                wrappers = [(SAMPLE_INLINE_NAMES.get(tag, tag), attrs) for tag, attrs in wrappers]
            elif caps:
                wrappers.append((caps, {}))
                caps = ""
            if not wrappers and not caps:
                _append_text(el, t)
                open_key = None
                continue
            key = tuple((tag, tuple(sorted(attrs.items()))) for tag, attrs in wrappers)
            if sample and wrappers and key == open_key:
                container = open_node
            else:
                container = el
                for tag, attrs in wrappers:
                    container = etree.SubElement(container, tag, **attrs)
                open_key, open_node = (key, container) if wrappers else (None, None)
            if caps:
                etree.SubElement(container, caps).text = t
            else:
                _append_text(container, t)


def _attrs(b: Block, cfg, doc_lang: str, settings) -> dict:
    a = {}
    if b.lang and b.lang != doc_lang:
        a["lang"] = lang_attr(b.lang, settings.lang_format)
    a.update(direction_attributes(b.language))
    if b.cls and not b.cls.startswith("__") and b.cls != "caption":
        a["class"] = b.cls
    if settings.emit_kind and b.kind and b.kind not in ("table", "figure", "list", "ul", "ol"):
        a["kind"] = b.kind
    if settings.emit_bbox and b.bbox:
        a["data-bbox"] = ",".join(f"{v:.1f}" for v in b.bbox)
    if b.kind == "equation":
        a.update(formula_attributes(b))
    return a


def formula_attributes(block):
    evidence = block.source_reference.get("formula", {})
    status = evidence.get("status", "review_required")
    # This internal verification path has two independent inputs (the accepted
    # full-page OCR and the localized formula crop). Keep the public XML value
    # within the established schema vocabulary.
    attributes = {"formula_status": "two_pass_agreement" if status == "page_crop_agreement" else status}
    if evidence.get("encoding"):
        attributes["formula_encoding"] = evidence["encoding"]
    if block.marker:
        attributes["equation_number"] = block.marker
    return attributes


def direction_attributes(language: dict) -> dict:
    base = language.get("base_direction")
    return {"dir": base} if base in {"rtl", "ltr"} else {}


def _emit(parent, b: Block, cfg, doc_lang, settings, nodes, image_source=None, page_direction="und"):
    t = b.tag
    if t in ("ul", "ol"):
        el = etree.SubElement(parent, t, **_attrs(b, cfg, doc_lang, settings))
        for li in b.children:
            e = etree.SubElement(el, "li", **_attrs(li, cfg, doc_lang, settings))
            _inline(e, li.text, li.spans, sample=bool(cfg.get("sample")))
            if nodes is not None:
                nodes[id(li)] = e
    elif t == "table":
        table_direction = table_base_direction(b.cells, page_direction)
        table_attributes = _attrs(b, cfg, doc_lang, settings)
        if table_direction in {"ltr", "rtl"}:
            table_attributes["dir"] = table_direction
        el = etree.SubElement(parent, "table", **table_attributes)
        if b.caption:
            caption = etree.SubElement(el, "caption")
            caption.text = xml_safe(b.caption)
            if nodes is not None:
                nodes[(id(b), "caption")] = caption
        rows: dict[int, list] = {}
        for c in b.cells:
            rows.setdefault(c.row, []).append(c)
        head_rows = sorted(r for r, cs in rows.items() if all(c.header for c in cs))
        thead = etree.SubElement(el, "thead") if head_rows else None
        tbody = etree.SubElement(el, "tbody")
        for r in sorted(rows):
            tr = etree.SubElement(thead if (thead is not None and r in head_rows) else tbody, "tr")
            rtl_grid = b.source == "native" and table_direction == "rtl"
            for c in sorted(rows[r], key=lambda c: c.col, reverse=rtl_grid):
                at = direction_attributes(c.language)
                if "dir" not in at:
                    cell_direction = direction_of(c.text)[0]
                    at.update(direction_attributes({"base_direction": cell_direction}))
                if c.language.get("language") not in {None, "und", doc_lang}:
                    at["lang"] = lang_attr(c.language["language"], settings.lang_format)
                if c.rowspan > 1: at["rowspan"] = str(c.rowspan)
                if c.colspan > 1: at["colspan"] = str(c.colspan)
                if c.bbox:
                    at.update({key: f"{value:.1f}" for key, value in
                               zip(("x0", "y0", "x1", "y1"), c.bbox)})
                cell = etree.SubElement(tr, "th" if c.header else "td", **at)
                cell_spans = c.spans
                if c.strike:
                    cell_spans = ([replace(span, strike=True) for span in cell_spans]
                                  if cell_spans and "".join(span.text for span in cell_spans) == xml_safe(c.text)
                                  else [Span(text=c.text, strike=True)])
                _inline(cell, c.text, cell_spans, sample=bool(cfg.get("sample")))
                if nodes is not None:
                    nodes[id(c)] = cell
    elif t == "figure":
        el = etree.SubElement(parent, "figure", **_attrs(b, cfg, doc_lang, settings))
        image = etree.SubElement(el, "img", alt=xml_safe(b.alt or "Figure"))
        if image_source:
            image.set("src", image_source)
        if b.caption:
            fc = etree.SubElement(el, "figcaption")
            if settings.emit_kind: fc.set("kind", "figure_caption")
            fc.text = xml_safe(b.caption)
            if nodes is not None:
                nodes[(id(b), "caption")] = fc
    elif t in ("header", "footer"):
        el = etree.SubElement(parent, t, **_attrs(b, cfg, doc_lang, settings)); _inline(el, b.text, b.spans)
    else:
        tag = t if t in BLOCK_TAGS else "p"
        el = etree.SubElement(parent, tag, **_attrs(b, cfg, doc_lang, settings))
        if b.kind == "pseudocode":
            el.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
            el.text = xml_safe(b.text)
        else:
            _inline(el, b.text, b.spans)
    if nodes is not None:
        nodes[id(b)] = el


def to_xml(doc: DocIR, settings, locations: dict | None = None, assets: dict | None = None) -> bytes:
    if settings.schema_profile == "sample":
        from xml_engine.sample import sample_xml
        return sample_xml(doc, settings, locations, assets)
    cfg = PROFILES.get(settings.schema_profile, PROFILES["brief"])
    root = etree.Element("document", lang=lang_attr(doc.lang, settings.lang_format), **direction_attributes(doc.language))
    nodes = {} if locations is not None else None
    name = doc.meta.get("asset_stem") or Path(doc.path).stem or doc.doc_id
    for p in doc.pages:
        at = {cfg["page_attr"]: str(p.n), **direction_attributes(p.language)}
        if p.language.get("language") not in {None, "und", doc.lang}:
            at["lang"] = lang_attr(p.language["language"], settings.lang_format)
        if cfg["page_dims"]:
            at.update(height=f"{p.height:.2f}", width=f"{p.width:.2f}")
        pe = etree.SubElement(root, "page", **at)
        image_number = 0
        identifiers = Counter()
        for b in p.blocks:
            image_source = None
            if b.tag == "figure" and b.bbox:
                image_number += 1
                image_source = f"output_images/{name}/{name}_P{p.n}_IMG{image_number}.png"
                if assets is not None:
                    assets[image_source] = (p.n, b.bbox)
            before = len(pe)
            _emit(pe, b, cfg, doc.lang, settings, nodes, image_source,
                  page_direction=p.language.get("base_direction", "und"))
            if len(pe) > before:
                element = pe[-1]
                identifiers[element.tag] += 1
                element.set("id", f"P{p.n}_{element.tag}_{identifiers[element.tag]}")
                if image_source:
                    element.find("img").set("id", f"P{p.n}_IMG{image_number}")
    if locations is not None:
        tree = root.getroottree()
        locations.update((key, tree.getpath(node)) for key, node in nodes.items())
    # Pretty printing inserts indentation inside mixed-content nodes and changes
    # their parsed text value. Keep a compact XML serialization so inline text
    # round-trips byte-for-character after XML parsing.
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", pretty_print=False)
