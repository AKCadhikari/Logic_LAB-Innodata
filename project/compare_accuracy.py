"""Compare a produced PPTX (and optionally XML) with a QA'd reference.

Usage:
    python project/compare_accuracy.py --pptx produced.pptx --reference-pptx qa.pptx
    python project/compare_accuracy.py --xml produced.xml --reference-xml qa.xml
    python project/compare_accuracy.py --golden project/tests/golden --produced phase-1/output

Text inside Office math and ``mc:AlternateContent`` is read (the ``mc:Fallback``
branch is skipped so an equation is counted once). Cosmetic differences that are
not content errors are normalised away: math-italic Unicode letters, ``*`` versus
``∗``, spacing before punctuation and around hyphens, quote and dash styles.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path
from zipfile import ZipFile

from lxml import etree

A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
M = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
SLIDE = re.compile(r"ppt/slides/slide(\d+)\.xml")
TRANSLATE = str.maketrans({
    "∗": "*", "⋅": "·", "−": "-", "–": "-", "—": "-", "‐": "-", "‑": "-",
    "‘": "'", "’": "'", "“": '"', "”": '"', " ": " ", " ": " ", " ": " ",
    "­": "",
})
TOKEN = re.compile(r"https?://\S+|\w+(?:[.,]\d+)*|[^\w\s]", re.UNICODE)


def normalise(text: str, *, math: bool = False) -> str:
    """Remove presentation-only differences; never changes letters or digits."""
    text = unicodedata.normalize("NFKC", text).translate(TRANSLATE)
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"\s*-\s*", "-", text)
    text = re.sub(r"\s+([,.;:!?)\]])", r"\1", text)
    text = re.sub(r"([(\[])\s+", r"\1", text)
    if math:
        text = re.sub(r"\s+", "", text)
    return text


def tokens(text: str) -> list[str]:
    return TOKEN.findall(text)


def math_linear(node) -> str:
    """Linear text of Office math, including delimiter objects that hold no text run."""
    tag = etree.QName(node).localname if isinstance(node.tag, str) else ""
    if tag == "t":
        return node.text or ""
    if tag.endswith("Pr"):
        return ""
    inner = "".join(math_linear(child) for child in node)
    if tag == "d":
        properties = node.find(f"{M}dPr")
        def mark(name, default):
            item = properties.find(f"{M}{name}") if properties is not None else None
            return item.get(f"{M}val", default) if item is not None else default
        return mark("begChr", "(") + inner + mark("endChr", ")")
    return inner


def _paragraph(node) -> dict | None:
    has_math = next(node.iter(f"{M}oMath"), None) is not None
    automatic = {id(item) for field in node.iter(f"{A}fld") for item in field.iter(f"{A}t")}
    text = "".join(item.text or "" for item in node.iter(f"{A}t", f"{M}t") if id(item) not in automatic)
    if not text.strip():
        return None
    return {"text": normalise(text, math=False), "math": has_math,
            "math_text": normalise("".join(math_linear(item) for item in node.iter(f"{M}oMath")
                                           if next(item.iterancestors(f"{M}oMath"), None) is None), math=True)}


def slide_content(path: Path) -> list[dict]:
    """Visible paragraphs per slide, in document order, including Office math."""
    slides = []
    with ZipFile(path) as package:
        names = sorted((name for name in package.namelist() if SLIDE.fullmatch(name)),
                       key=lambda name: int(SLIDE.fullmatch(name)[1]))
        for name in names:
            root = etree.fromstring(package.read(name), parser=etree.XMLParser(
                resolve_entities=False, no_network=True, load_dtd=False, dtd_validation=False))
            for fallback in list(root.iter(f"{MC}Fallback")):
                fallback.getparent().remove(fallback)
            paragraphs, pictures = [], 0
            for shape in root.iter(f"{P}sp", f"{P}graphicFrame", f"{P}pic"):
                if shape.tag == f"{P}pic":
                    pictures += 1
                    continue
                placeholder = next(shape.iter(f"{P}ph"), None)
                if placeholder is not None and placeholder.get("type") in {"sldNum", "dt"}:
                    continue
                for node in shape.iter(f"{A}p"):
                    row = _paragraph(node)
                    number = SLIDE.fullmatch(name)[1]
                    if row and row["text"].replace(" ", "") not in {number, "‹#›"}:
                        paragraphs.append(row)
            slides.append({"slide": int(SLIDE.fullmatch(name)[1]), "paragraphs": paragraphs, "pictures": pictures})
    return slides


def _word_diff(produced: str, reference: str) -> list[dict]:
    left, right = tokens(produced), tokens(reference)
    return [{"produced": " ".join(left[i1:i2]), "reference": " ".join(right[j1:j2])}
            for tag, i1, i2, j1, j2 in SequenceMatcher(None, left, right, autojunk=False).get_opcodes()
            if tag != "equal"]


def compare_slides(produced: list[dict], reference: list[dict]) -> dict:
    report = {"slides_produced": len(produced), "slides_reference": len(reference), "slides": []}
    matched = total = equations = equations_ok = 0
    for index in range(max(len(produced), len(reference))):
        ours = produced[index]["paragraphs"] if index < len(produced) else []
        theirs = reference[index]["paragraphs"] if index < len(reference) else []
        left, right = [row["text"] for row in ours], [row["text"] for row in theirs]
        differences = []
        for tag, i1, i2, j1, j2 in SequenceMatcher(None, left, right, autojunk=False).get_opcodes():
            if tag == "equal":
                continue
            # Pair replaced paragraphs in order; leftovers are extra or missing.
            for offset in range(max(i2 - i1, j2 - j1)):
                mine = left[i1 + offset] if i1 + offset < i2 else None
                expected = right[j1 + offset] if j1 + offset < j2 else None
                if mine is not None and expected is not None:
                    is_math = ours[i1 + offset]["math"] or theirs[j1 + offset]["math"]
                    if is_math and (normalise(mine, math=True) == normalise(expected, math=True)
                                    or ours[i1 + offset]["math_text"] == theirs[j1 + offset]["math_text"]):
                        continue
                    if is_math:
                        mine, expected = ours[i1 + offset]["math_text"], theirs[j1 + offset]["math_text"]
                    differences.append({"type": "equation" if is_math else "text", "produced": mine,
                                        "reference": expected, "words": _word_diff(mine, expected)})
                elif mine is not None:
                    differences.append({"type": "extra", "produced": mine, "reference": None})
                else:
                    differences.append({"type": "missing", "produced": None, "reference": expected})
        ours_words = [token for text in left for token in tokens(text)]
        their_words = [token for text in right for token in tokens(text)]
        blocks = SequenceMatcher(None, ours_words, their_words, autojunk=False).get_matching_blocks()
        matched += sum(block.size for block in blocks)
        total += max(len(ours_words), len(their_words))
        reference_math = [row["math_text"] for row in theirs if row["math"]]
        produced_math = [row["math_text"] for row in ours if row["math"]]
        equations += len(reference_math)
        equations_ok += sum(1 for value in reference_math if value in produced_math)
        pictures = ((produced[index]["pictures"] if index < len(produced) else 0),
                    (reference[index]["pictures"] if index < len(reference) else 0))
        if differences or pictures[0] != pictures[1]:
            report["slides"].append({"slide": index + 1, "differences": differences,
                                     "pictures": {"produced": pictures[0], "reference": pictures[1]}})
    report.update(word_match=round(matched / total, 5) if total else 1.0, words=total,
                  equations_reference=equations, equations_matching=equations_ok,
                  slides_with_differences=len(report["slides"]),
                  identical=not report["slides"] and len(produced) == len(reference))
    return report


def xml_blocks(path: Path) -> list[tuple[str, str, str]]:
    """(tag, kind, normalised text) for every leaf content element."""
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, dtd_validation=False)
    root = etree.parse(str(path), parser=parser).getroot()
    rows = []
    for node in root.iter():
        if not isinstance(node.tag, str):
            continue
        if node.tag in {"p", "h1", "h2", "h3", "h4", "li", "reference", "figcaption", "page_header",
                        "page_footer", "td", "th", "title"}:
            rows.append((node.tag, node.get("kind", ""), normalise("".join(node.itertext()))))
    return rows


def compare_xml(produced: Path, reference: Path) -> dict:
    ours, theirs = xml_blocks(produced), xml_blocks(reference)
    left = [token for _, _, text in ours for token in tokens(text)]
    right = [token for _, _, text in theirs for token in tokens(text)]
    blocks = SequenceMatcher(None, left, right, autojunk=False).get_matching_blocks()
    their_text = {text for _, _, text in theirs}
    our_text = {text for _, _, text in ours}
    return {"word_match": round(sum(block.size for block in blocks) / max(len(left), len(right), 1), 5),
            "blocks_produced": len(ours), "blocks_reference": len(theirs),
            "only_in_reference": [row for row in theirs if row[2] and row[2] not in our_text][:200],
            "only_in_produced": [row for row in ours if row[2] and row[2] not in their_text][:200]}


def golden_cases(root: Path):
    """tests/golden/<doc_id>/ holding a QA'd ``*.pptx`` and/or ``*.xml``."""
    for folder in sorted(path for path in root.iterdir() if path.is_dir()):
        yield folder.name, next(iter(sorted(folder.glob("*.pptx"))), None), next(iter(sorted(folder.glob("*.xml"))), None)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--pptx", type=Path)
    parser.add_argument("--reference-pptx", type=Path)
    parser.add_argument("--xml", type=Path)
    parser.add_argument("--reference-xml", type=Path)
    parser.add_argument("--golden", type=Path, help="folder of <doc_id>/ golden documents")
    parser.add_argument("--produced", type=Path, help="folder holding <doc_id>.pptx / <doc_id>.xml")
    parser.add_argument("--json", type=Path, help="write the full report here")
    args = parser.parse_args(argv)
    report = {}
    if args.golden:
        for doc_id, deck, xml in golden_cases(args.golden):
            entry = {}
            if deck and (args.produced / f"{doc_id}.pptx").exists():
                entry["pptx"] = compare_slides(slide_content(args.produced / f"{doc_id}.pptx"), slide_content(deck))
            if xml and (args.produced / f"{doc_id}.xml").exists():
                entry["xml"] = compare_xml(args.produced / f"{doc_id}.xml", xml)
            report[doc_id] = entry or {"status": "no produced output found"}
    else:
        if args.pptx and args.reference_pptx:
            report["pptx"] = compare_slides(slide_content(args.pptx), slide_content(args.reference_pptx))
        if args.xml and args.reference_xml:
            report["xml"] = compare_xml(args.xml, args.reference_xml)
    if not report:
        parser.error("nothing to compare")
    if args.json:
        args.json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    decks = [report["pptx"]] if "pptx" in report else [row["pptx"] for row in report.values()
                                                       if isinstance(row, dict) and "pptx" in row]
    for deck in decks:
        print(f"slides {deck['slides_produced']}/{deck['slides_reference']}  word match {deck['word_match']:.2%}  "
              f"equations {deck['equations_matching']}/{deck['equations_reference']}  "
              f"slides with differences {deck['slides_with_differences']}")
        for slide in deck["slides"]:
            for item in slide["differences"]:
                words = "; ".join(f"{w['produced']!r} -> {w['reference']!r}" for w in item.get("words", [])[:6])
                detail = words or (item["produced"] or item["reference"] or "")[:110]
                print(f"  slide {slide['slide']:>2} {item['type']:<8} {detail}")
    if "xml" in report:
        print(f"xml word match {report['xml']['word_match']:.2%}  blocks {report['xml']['blocks_produced']}"
              f"/{report['xml']['blocks_reference']}")
    return 0 if all(deck["identical"] for deck in decks) else 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
