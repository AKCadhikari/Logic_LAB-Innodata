"""Verify a produced XML (and corrected PPTX) without any ground truth.

Usage:
    python project/verify_document.py --xml out/doc.xml [--pptx out/doc.pptx]
        [--ir work/ir/doc.json] [--pdf input/doc.pdf] [--changes work/changes/doc.json]
        [--report report.json] [--metadata metadata.json]

Each check either passes, fails (something is provably wrong or was dropped) or
adds entries to ``needs_review`` (the tool cannot decide; a person can in
seconds). Nothing here edits the outputs.

Checks: provenance of XML text, zone accounting, header/footer leakage,
metadata extraction and consistency, citation-to-reference agreement, numeric
agreement between slides and source, equation well-formedness, and slide text
coverage by the source.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from collections import Counter
from pathlib import Path

from lxml import etree

sys.path.insert(0, str(Path(__file__).resolve().parent))

from compare_accuracy import normalise, slide_content  # noqa: E402

TEXT_TAGS = {"p", "h1", "h2", "h3", "h4", "li", "reference", "figcaption", "page_header", "page_footer",
             "td", "th"}
BODY_TAGS = {"p", "li", "td", "th", "figcaption"}
WORD = re.compile(r"https?://\S+|[^\W_]+(?:[.,]\d+)*", re.UNICODE)
NUMBER = re.compile(r"(?<![\w.])\d+(?:[.,]\d+)*(?![\w])")
URL = re.compile(r"https?://[^\s)\]>]+")
YEAR = re.compile(r"(?<![\w])(?:18|19|20)\d{2}(?=[a-z]?(?![\w]))")
CITATION = re.compile(r"\(([^()]*?(?<![\w])(?:18|19|20)\d{2}[a-z]?)\)")
CONTINUED = re.compile(r"\s*\((?:cont\.?|continued)\)\s*$", re.I)
ISSN = re.compile(r"\b(?:e-?)?ISSN[:\s]*([0-9]{4})-?([0-9]{3}[0-9Xx])\b", re.I)
DOI = re.compile(r"\b10\.\d{4,9}/[^\s\"<>]+", re.I)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
ACCEPTED_FORMULA = {"two_pass_agreement", "page_crop_agreement", "native_text", "source_reviewed"}


def fold(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    return "".join(char for char in unicodedata.normalize("NFD", text) if not unicodedata.combining(char))


def words(text: str) -> list[str]:
    return [fold(match[0]).rstrip(".,") for match in WORD.finditer(normalise(text))]


def element_text(node) -> str:
    return " ".join("".join(node.itertext()).split())


class Report:
    def __init__(self):
        self.checks, self.review = [], []

    def add(self, name: str, passed: bool, detail: str, **data):
        self.checks.append({"check": name, "status": "PASS" if passed else "FAIL", "detail": detail, **data})

    def flag(self, kind: str, where: str, text: str, **data):
        self.review.append({"kind": kind, "where": where, "text": text[:300], **data})


def load_xml(path: Path):
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, dtd_validation=False)
    root = etree.parse(str(path), parser=parser).getroot()
    rows = [node for node in root.iter() if isinstance(node.tag, str) and node.tag in TEXT_TAGS]
    return root, rows


def source_tokens(ir: dict | None, pdf: Path | None) -> Counter:
    """Every token the source offers: extraction blocks and the PDF text layer."""
    found = Counter()

    def walk(block):
        for key in ("text", "caption", "original_text"):
            if block.get(key):
                found.update(words(block[key]))
        for child in block.get("children") or []:
            walk(child)
        for cell in block.get("cells") or []:
            found.update(words(cell.get("text") or ""))

    for page in (ir or {}).get("pages", []):
        for block in page.get("blocks", []):
            walk(block)
    if pdf and pdf.exists():
        import pymupdf

        with pymupdf.open(pdf) as document:
            for page in document:
                found.update(words(page.get_text()))
    return found


def check_provenance(report, rows, source: Counter):
    if not source:
        report.add("provenance", True, "skipped: no extraction (--ir) or PDF (--pdf) supplied", skipped=True)
        return
    missing = []
    for node in rows:
        for token in words(element_text(node)):
            if token and token not in source and not all(part in source for part in re.split(r"[.,]", token)):
                missing.append({"token": token, "id": node.get("id"), "page": node.get("page")})
    report.add("provenance", not missing,
               f"{len(missing)} XML token(s) have no source token" if missing else "every XML token traces to the source",
               untraced=missing[:50])


def check_zones(report, root, rows, ir: dict | None):
    pages = [int(node.get("num")) for node in root.iter("page") if node.get("num", "").isdigit()]
    problems = []
    if pages != list(range(1, len(pages) + 1)):
        problems.append(f"page milestones are not 1..N in order: {pages[:12]}")
    ids = Counter(node.get("id") for node in root.iter() if isinstance(node.tag, str) and node.get("id"))
    problems += [f"duplicate id {key}" for key, count in ids.items() if count > 1][:10]
    per_page = Counter(int(node.get("page")) for node in rows if (node.get("page") or "").isdigit())
    problems += [f"page {number} has no content element" for number in pages if not per_page[number]]
    sizes = {int(node.get("num")): (float(node.get("width", 0) or 0), float(node.get("height", 0) or 0))
             for node in root.iter("page") if node.get("num", "").isdigit()}
    for node in rows:
        try:
            box = [float(node.get(name)) for name in ("x0", "y0", "x1", "y1")]
            width, height = sizes[int(node.get("page"))]
        except (TypeError, ValueError, KeyError):
            continue
        if width and height and (box[0] < -2 or box[1] < -2 or box[2] > width + 2 or box[3] > height + 2
                                 or box[0] > box[2] or box[1] > box[3]):
            problems.append(f"{node.get('id')} lies outside page {node.get('page')}")
    if ir:
        emitted = Counter(words(" ".join(element_text(node) for node in rows)))
        for page in ir.get("pages", []):
            for block in page.get("blocks", []):
                if block.get("kind") == "equation":
                    continue                  # carried as an image with its LaTeX, checked separately
                items = block.get("children") or [block]
                for item in items:
                    tokens = words(item.get("text") or "")
                    if len(tokens) >= 4 and sum(token in emitted for token in tokens) / len(tokens) < .7:
                        problems.append(f"page {page.get('n')}: extracted zone not in XML: "
                                        f"{(item.get('text') or '')[:60]!r}")
    report.add("zone_accounting", not problems,
               "; ".join(problems[:6]) if problems else
               f"{len(pages)} pages, {sum(per_page.values())} positioned elements, ids unique", problems=problems[:50])


def check_leakage(report, rows):
    furniture = Counter()
    for node in rows:
        if node.tag in {"page_header", "page_footer"}:
            key = " ".join(words(element_text(node)))
            if len(key) >= 12 and not key.replace(" ", "").isdigit():
                furniture[key] += 1
    leaks = []
    for node in rows:
        if node.tag not in BODY_TAGS or node.get("kind") in {"publication_metadata", "rights"}:
            continue
        text = " ".join(words(element_text(node)))
        for key in furniture:
            if key in text and text != key:
                leaks.append({"id": node.get("id"), "page": node.get("page"), "furniture": key[:80]})
        if node.get("kind") == "body" and ISSN.search(element_text(node)):
            leaks.append({"id": node.get("id"), "page": node.get("page"), "furniture": "ISSN inside body text"})
    report.add("header_footer_leakage", not leaks,
               f"{len(leaks)} body element(s) contain header/footer text" if leaks else
               "no header or footer text inside body elements", leaks=leaks[:30])


def issn_valid(first: str, second: str) -> bool:
    digits = first + second
    total = sum((8 - index) * int(char) for index, char in enumerate(digits[:7]))
    check = (11 - total % 11) % 11
    return digits[7].upper() == ("X" if check == 10 else str(check))


def check_metadata(report, root, rows) -> dict:
    def entry(node, value=None):
        return {"value": value if value is not None else element_text(node), "id": node.get("id"),
                "page": int(node.get("page")) if (node.get("page") or "").isdigit() else None,
                "kind": node.get("kind"), "source": "xml"}

    by_kind = {}
    for node in rows:
        by_kind.setdefault(node.get("kind") or "", []).append(node)
    meta = {"title": [entry(node) for node in by_kind.get("title", [])[:1]],
            "authors": [], "affiliations": [], "emails": [], "issn": [], "doi": [], "rights": [],
            "publication": [entry(node) for node in by_kind.get("publication_metadata", [])
                            if node.tag not in {"page_header", "page_footer"}],
            "abstract": [entry(node) for node in by_kind.get("abstract", []) if node.tag == "p"],
            "keywords": [entry(node) for node in by_kind.get("keywords", [])],
            "acknowledgment": [entry(node) for node in by_kind.get("acknowledgment", []) if node.tag == "p"]}
    problems = []
    for node in by_kind.get("byline", []):
        marker = None
        buffer = ""
        for piece in [node.text or ""] + [part for child in node for part in (("\x00" + (child.text or "") + "\x00")
                                                                              if child.tag == "sup" else
                                                                              "".join(child.itertext()),
                                                                              child.tail or "")]:
            if piece.startswith("\x00"):
                marker = piece.strip("\x00")
                name = re.sub(r"^[\s,;]*(?:and\s+)?", "", buffer).strip(" ,;-")
                if name:
                    meta["authors"].append({**entry(node, name), "affiliation_marker": marker})
                buffer = ""
            else:
                buffer += piece
        tail = re.sub(r"^[\s,;]*(?:and\s+)?", "", buffer).strip(" ,;")
        if tail and marker is None:
            for name in re.split(r"\s*(?:,|;|\band\b)\s*", tail):
                if name.strip():
                    meta["authors"].append({**entry(node, name.strip()), "affiliation_marker": None})
    for node in by_kind.get("affiliation", []):
        text = element_text(node)
        first = node[0] if len(node) and node[0].tag == "sup" and not (node.text or "").strip() else None
        meta["affiliations"].append({**entry(node), "marker": (first.text or "").strip() if first is not None else None})
        meta["emails"] += [entry(node, value) for value in EMAIL.findall(text)]
    for node in rows:
        text = element_text(node)
        if node.get("kind") in {"publication_metadata", "rights"} or node.tag in {"page_header", "page_footer"}:
            for match in ISSN.finditer(text):
                value = f"{match[1]}-{match[2]}"
                if value not in {row["value"] for row in meta["issn"]}:
                    meta["issn"].append({**entry(node, value), "checksum_valid": issn_valid(match[1], match[2])})
            for value in DOI.findall(text):
                meta["doi"].append(entry(node, value.rstrip(".,;")))
        if node.get("kind") == "rights":
            meta["rights"].append(entry(node))
    title_node = root.find("./header/title")
    if title_node is not None and meta["title"] and fold(element_text(title_node)) != fold(meta["title"][0]["value"]):
        problems.append("document <title> differs from the title zone")
    if not meta["title"]:
        problems.append("no title zone found")
    for row in meta["issn"]:
        if not row["checksum_valid"]:
            report.flag("metadata", f"page {row['page']}", f"ISSN {row['value']} fails its checksum")
    markers = {row["marker"] for row in meta["affiliations"] if row["marker"]}
    for author in meta["authors"]:
        if author["affiliation_marker"] and markers and author["affiliation_marker"] not in markers:
            report.flag("metadata", f"page {author['page']}",
                        f"author {author['value']!r} points to affiliation {author['affiliation_marker']!r}, "
                        "which no affiliation carries")
    if meta["authors"] and meta["emails"] and len(meta["emails"]) != len(meta["authors"]):
        report.flag("metadata", "front matter",
                    f"{len(meta['authors'])} authors but {len(meta['emails'])} e-mail addresses")
    rights_years = {year for row in meta["rights"] for year in YEAR.findall(row["value"])}
    issue_years = {year for row in meta["publication"] for year in YEAR.findall(row["value"])
                   if re.search(r"vol|issue", row["value"], re.I)}
    if rights_years and issue_years and not rights_years & issue_years:
        report.flag("metadata", "front matter",
                    f"copyright year {sorted(rights_years)} differs from volume/issue year {sorted(issue_years)}")
    report.add("metadata", not problems, "; ".join(problems) if problems else
               f"title, {len(meta['authors'])} author(s), {len(meta['affiliations'])} affiliation line(s), "
               f"{len(meta['emails'])} e-mail(s), {len(meta['issn'])} ISSN, {len(meta['publication'])} publication line(s)")
    return meta


def citation_parts(text: str):
    for match in CITATION.finditer(text):
        for part in match[1].split(";"):
            years = YEAR.findall(part)
            names = [fold(name) for name in re.findall(r"[^\W\d_]{2,}", part)
                     if fold(name) not in {"and", "et", "al", "see", "eg", "ie", "in"}]
            if years and names:
                yield part.strip(), names[0], years[-1]


def check_citations(report, rows, slides):
    references = [element_text(node) for node in rows if node.tag == "reference"
                  or node.get("kind") == "reference_entry" and node.tag in {"p", "li"}]
    if not references:
        report.add("citations", True, "skipped: the document has no reference list", skipped=True)
        return
    index = {(fold(re.findall(r"[^\W\d_]{2,}", text)[0]), year)
             for text in references if re.findall(r"[^\W\d_]{2,}", text) for year in YEAR.findall(text)}
    unmatched = []
    for node in rows:
        if node.tag == "reference" or node.get("kind") == "reference_entry":
            continue
        for printed, name, year in citation_parts(element_text(node)):
            if (name, year) not in index:
                unmatched.append(("xml", f"{node.get('id')} page {node.get('page')}", printed))
    for slide in slides:
        for row in slide["paragraphs"]:
            for printed, name, year in citation_parts(row["text"]):
                if (name, year) not in index:
                    unmatched.append(("pptx", f"slide {slide['slide']}", printed))
    for origin, where, printed in unmatched:
        report.flag("citation", f"{origin} {where}", f"({printed}) has no reference entry with that first author and year")
    report.add("citations", not any(origin == "pptx" for origin, _, _ in unmatched),
               f"{len(unmatched)} citation(s) without a matching reference entry" if unmatched else
               f"every citation matches one of {len(references)} reference entries")


def check_equations(report, root, slides):
    problems, count = [], 0
    for node in root.iter("img"):
        if node.get("type") != "formula" and node.get("kind") != "equation":
            continue
        count += 1
        latex = node.get("alt") or ""
        if node.get("formula_encoding") == "latex" and latex:
            depth = 0
            for char in re.sub(r"\\[{}]", "", latex):
                depth += (char == "{") - (char == "}")
                if depth < 0:
                    break
            if depth != 0:
                problems.append(f"{node.get('id')}: unbalanced braces")
            if len(re.findall(r"\\left\b", latex)) != len(re.findall(r"\\right\b", latex)):
                problems.append(f"{node.get('id')}: \\left and \\right do not pair")
            if len(re.findall(r"\\begin\b", latex)) != len(re.findall(r"\\end\b", latex)):
                problems.append(f"{node.get('id')}: \\begin and \\end do not pair")
        status = node.get("formula_status")
        if status and status not in ACCEPTED_FORMULA:
            report.flag("equation", f"{node.get('id')} page {node.get('page')}",
                        f"formula status is {status!r}; the two reads did not agree", latex=latex[:200])
    slide_math = sum(1 for slide in slides for row in slide["paragraphs"] if row["math"])
    report.add("equations", not problems, "; ".join(problems[:6]) if problems else
               f"{count} display equation(s) in the XML are well formed"
               + (f"; {slide_math} slide paragraph(s) hold Office math" if slides else ""),
               xml_equations=count, pptx_math_paragraphs=slide_math)


def check_slides(report, rows, slides, changes):
    if not slides:
        report.add("pptx_against_source", True, "skipped: no PPTX supplied", skipped=True)
        return
    source_text = " ".join(element_text(node) for node in rows)
    vocabulary = set(words(source_text))
    numbers = {match[0].rstrip(".,") for match in NUMBER.finditer(normalise(source_text))}
    urls = {fold(value).rstrip(".,;") for value in URL.findall(normalise(source_text))}
    wrong = []
    for slide in slides:
        for row in slide["paragraphs"]:
            text = row["text"]
            if row["math"]:
                continue
            for value in URL.findall(text):
                if fold(value).rstrip(".,;") not in urls:
                    wrong.append((slide["slide"], "url", value))
            plain = CONTINUED.sub("", URL.sub(" ", text))
            for match in NUMBER.finditer(plain):
                value = match[0].rstrip(".,")
                if value not in numbers and not re.fullmatch(r"\d{1,2}", value):
                    wrong.append((slide["slide"], "number", value))
            tokens = [token for token in words(plain) if len(token) > 2 and not token[0].isdigit()]
            unknown = [token for token in tokens if token not in vocabulary]
            if tokens and len(unknown) / len(tokens) > .34 and len(tokens) >= 3:
                report.flag("slide_text", f"slide {slide['slide']}",
                            text, unknown_words=unknown[:12])
            elif unknown and len(tokens) <= 4:
                report.flag("slide_text", f"slide {slide['slide']}", text, unknown_words=unknown[:12])
    for number, kind, value in wrong:
        report.flag("slide_" + kind, f"slide {number}", f"{kind} {value!r} does not occur in the source document")
    for row in changes or []:
        if row.get("action") == "review" and row.get("proposed_content"):
            report.flag("unapplied_correction", f"slide {row.get('slide')}", str(row.get("old") or ""),
                        proposed=row.get("proposed_content"), reason=row.get("reason"),
                        source_page=(row.get("source") or {}).get("page"),
                        confidence=row.get("confidence"))
    report.add("pptx_against_source", not wrong,
               f"{len(wrong)} number/URL value(s) on slides do not occur in the source" if wrong else
               "every number and URL on the slides occurs in the source document",
               values=[{"slide": number, "kind": kind, "value": value} for number, kind, value in wrong][:50])


def verify(xml: Path, pptx: Path | None = None, ir: Path | None = None, pdf: Path | None = None,
           changes: Path | None = None) -> dict:
    report = Report()
    root, rows = load_xml(xml)
    extraction = json.loads(ir.read_text(encoding="utf-8")) if ir and ir.exists() else None
    slides = slide_content(pptx) if pptx and pptx.exists() else []
    records = json.loads(changes.read_text(encoding="utf-8")) if changes and changes.exists() else []
    check_provenance(report, rows, source_tokens(extraction, pdf))
    check_zones(report, root, rows, extraction)
    check_leakage(report, rows)
    metadata = check_metadata(report, root, rows)
    check_citations(report, rows, slides)
    check_equations(report, root, slides)
    check_slides(report, rows, slides, records)
    failed = [row["check"] for row in report.checks if row["status"] == "FAIL"]
    return {"document": xml.stem, "result": "FAIL" if failed else "PASS", "failed_checks": failed,
            "checks": report.checks, "needs_review": report.review, "metadata": metadata}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--xml", type=Path, required=True)
    parser.add_argument("--pptx", type=Path)
    parser.add_argument("--ir", type=Path, help="extraction JSON written to <work>/ir/<doc>.json")
    parser.add_argument("--pdf", type=Path)
    parser.add_argument("--changes", type=Path, help="correction records written to <work>/changes/<deck>.json")
    parser.add_argument("--report", type=Path)
    parser.add_argument("--metadata", type=Path, help="write the metadata block as a JSON sidecar")
    args = parser.parse_args(argv)
    result = verify(args.xml, args.pptx, args.ir, args.pdf, args.changes)
    if args.report:
        args.report.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.metadata:
        args.metadata.write_text(json.dumps(result["metadata"], ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"{result['document']}: {result['result']}")
    for row in result["checks"]:
        print(f"  [{row['status']}] {row['check']}: {row['detail']}")
    print(f"  needs_review: {len(result['needs_review'])} item(s)")
    for row in result["needs_review"][:40]:
        shown = row["text"] or f"missing: {row.get('proposed')}"
        print(f"    - {row['kind']} @ {row['where']}: {shown[:110]}")
    return 0 if result["result"] == "PASS" else 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
