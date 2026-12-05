"""Comparison engine: (1) evidence alignment used to proof-read slides against the source text,
(2) document-version comparison (added / deleted / modified / moved paragraphs) with a machine-readable report."""
from __future__ import annotations
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from rapidfuzz import fuzz, process
from rapidfuzz.distance import Levenshtein
from layout.model import DocIR

TOK = re.compile(r"\s+|\d+(?:[.,]\d+)*|[\u3040-\u30ff\u3400-\u9fff]|[^\W\d_\u3040-\u30ff\u3400-\u9fff]+|[^\w\s]|_", re.U)
WORD = re.compile(r"\w", re.U)
from utils.textutil import _STOP, has_nonlatin, match_normalize
STOPWORDS = {w for ws in _STOP.values() for w in ws} | {"s", "t", "etc", "al", "e", "g", "i"}
BAD = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffd\ue000-\uf8ff]")


def ws_lower(s: str) -> str:
    return match_normalize(s)


def _is_word(t: str) -> bool:
    return bool(WORD.match(t))


@dataclass
class Alignment:
    new_text: str
    match_frac: float
    edits: list[dict] = field(default_factory=list)
    mode: str = "none"


def _fold(s: str) -> str:
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFD", match_normalize(s))
                   if not unicodedata.combining(c))


INFLECTIONS = {"", "s", "es", "d", "ed", "ing", "e", "y", "ies", "ied"}


def inflection_variant(first: str, second: str) -> bool:
    """True when two words differ only by a regular grammatical ending.

    A deck that summarises its source changes tense and number freely ("we
    discuss" becomes "discusses"). Such differences are wording, not errors.
    """
    first, second = _fold(first), _fold(second)
    if first == second:
        return False
    common = 0
    for left, right in zip(first, second):
        if left != right:
            break
        common += 1
    return common >= 3 and first[common:] in INFLECTIONS and second[common:] in INFLECTIONS


def rephrased(old_words, new_words) -> bool:
    return any(inflection_variant(old, new) for old in old_words for new in new_words)


def align_correct(slide_text: str, ev_text: str, vocab, strict: bool = False, ocr: bool = False,
                  nonlatin_auto: bool = False, trusted_native: bool = False) -> Alignment:
    """Align `slide_text` against the evidence unit and return a conservatively corrected text."""
    tS = TOK.findall(slide_text)
    tE = TOK.findall(ev_text)
    wS = [i for i, t in enumerate(tS) if _is_word(t)]
    wE = [i for i, t in enumerate(tE) if _is_word(t)]
    if len(wS) < 2 or not wE:
        return Alignment(slide_text, 0.0)
    wSl = [_fold(tS[i]) for i in wS]
    wEl = [_fold(tE[i]) for i in wE]
    sm = SequenceMatcher(None, wSl, wEl, autojunk=False)
    blocks = [b for b in sm.get_matching_blocks() if b.size > 0]
    matched = sum(b.size for b in blocks)
    if not blocks or matched / len(wSl) < 0.5:
        return Alignment(slide_text, matched / max(len(wSl), 1))
    start_w = max(0, blocks[0].b - blocks[0].a)
    end_w = min(len(wEl), blocks[-1].b + blocks[-1].size + (len(wSl) - (blocks[-1].a + blocks[-1].size)))
    t0 = wE[start_w]
    t1 = wE[end_w - 1]
    while t0 > 0 and tE[t0 - 1].strip() and not _is_word(tE[t0 - 1]):      # attached leading punctuation
        t0 -= 1
    while t1 + 1 < len(tE) and tE[t1 + 1].strip() and not _is_word(tE[t1 + 1]):  # attached trailing punctuation
        t1 += 1
    tW = tE[t0:t1 + 1]
    norm = lambda toks: [" " if not t.strip() else _fold(t) for t in toks]
    sm2 = SequenceMatcher(None, norm(tS), norm(tW), autojunk=False)
    nS_words = len(wS)
    m2 = sum(1 for tag, i1, i2, j1, j2 in sm2.get_opcodes() if tag == "equal" for t in tS[i1:i2] if _is_word(t))
    frac = m2 / max(nS_words, 1)
    high = frac >= 0.88 and nS_words >= 4
    mid = frac >= 0.70
    mode = "high" if high else "mid" if mid else "low"
    out, edits = [], []
    ops = sm2.get_opcodes()

    def equal_words(index: int) -> int:
        if not 0 <= index < len(ops) or ops[index][0] != "equal":
            return 0
        return sum(1 for token in tS[ops[index][1]:ops[index][2]] if _is_word(token))

    skip = 0
    for k, (tag, i1, i2, j1, j2) in enumerate(ops):
        if skip:
            skip -= 1
            continue
        a, b = tS[i1:i2], tW[j1:j2]
        if tag == "equal":
            out += a; continue
        left_anchor, right_anchor = equal_words(k - 1), equal_words(k + 1)
        if (tag in ("insert", "delete") and k + 2 < len(ops) and ops[k + 1][0] == "equal"
                and ops[k + 2][0] == ("delete" if tag == "insert" else "insert")):
            # "swarm particle" for "particle swarm": the same word sits on the
            # other side of one or two unchanged words.
            moved = [_fold(t) for t in (b if tag == "insert" else a) if _is_word(t)]
            last = ops[k + 2]
            other = [_fold(t) for t in (tS[last[1]:last[2]] if tag == "insert" else tW[last[3]:last[4]]) if _is_word(t)]
            pivot = equal_words(k + 1)
            if moved and moved == other and len(moved) <= 2 and 1 <= pivot <= 2:
                after = equal_words(k + 3)
                swap = (not strict and (high or mid) and left_anchor >= 1 and after >= 1
                        and left_anchor + after >= 3 and not has_nonlatin("".join(a) + "".join(b)))
                old_tokens, new_tokens = tS[i1:last[2]], tW[j1:last[4]]
                out += new_tokens if swap else old_tokens
                edits.append({"type": "word_error", "old": "".join(old_tokens).strip(),
                              "new": "".join(new_tokens).strip(), "applied": swap, "oov": True,
                              "anchored": swap})
                skip = 2
                continue
        a_txt, b_txt = "".join(a), "".join(b)
        if not a_txt.strip() and not b_txt.strip():      # whitespace-only difference
            out += a; continue
        import unicodedata
        if unicodedata.normalize("NFKC", a_txt) == unicodedata.normalize("NFKC", b_txt):
            out += a; continue                              # superscripts, ligatures, full-width forms: formatting, not errors
        a_words = [t for t in a if _is_word(t)]
        b_words = [t for t in b if _is_word(t)]
        a_oov = any(w.lower() not in vocab for w in a_words)
        digits = bool(re.search(r"\d", a_txt + b_txt))
        apply, ctype, anchored = False, "word_error", False
        nonlat = has_nonlatin(a_txt + b_txt)
        pure_num = bool(re.fullmatch(r"[\d\s.,]+", a_txt.strip() or "x")) and bool(re.fullmatch(r"[\d\s.,]+", b_txt.strip() or "x"))
        if nonlat and not nonlatin_auto and not trusted_native and not pure_num:
            ctype = "script_review"                       # Arabic/CJK/Hangul: evidence is less reliable -> flag, never auto-apply
        elif BAD.search(b_txt):
            apply = False
        elif not a_words and not b_words:                # punctuation-only differences are style, never errors
            apply = False
        elif tag == "replace" and rephrased(a_words, b_words):
            apply = False                                  # tense/number change: wording, not an error
        elif tag == "replace":
            al_, bl_ = a_txt.lower().strip(), b_txt.lower().strip()
            sim = Levenshtein.normalized_similarity(al_, bl_)
            ed = Levenshtein.distance(al_, bl_)
            n = max(len(al_), len(bl_))
            max_ed = 1 if n <= 6 else 2 if n <= 12 else 3
            ctype = "number_error" if digits else ("character_error" if ed <= max_ed else "word_error")
            accent_only = _fold(al_) == _fold(bl_)
            freq_ok = all(vocab.get(w.lower(), 0) >= 2 for w in b_words) if hasattr(vocab, "get") else True
            if not (a_words and b_words) or (accent_only and ocr):
                apply = False
            elif digits:
                apply = (high or mid) and sim >= 0.3 and not (ocr and strict)
            elif ed <= max_ed:
                apply = (a_oov or high) and not strict and (freq_ok or ed <= 1 or not ocr)
            elif (trusted_native and high and not strict and len(a_words) == len(b_words) == 1
                  and a_words[0].lower() not in STOPWORDS and b_words[0].lower() not in STOPWORDS):
                # A wrong entity, street, or domain term can be many characters away
                # from the correct word. Exact neighboring words in a healthy native
                # PDF passage make that single-token replacement source-grounded.
                apply = True
            elif (not strict and (high or mid) and len(a_words) == len(b_words) <= 2
                  and all(w.lower() not in STOPWORDS for w in a_words + b_words)
                  and left_anchor >= 1 and right_anchor >= 1
                  and left_anchor + right_anchor >= (3 if a_oov else 4)):
                # A different content word between unchanged neighbours on both
                # sides ("the bee colony algorithm" for "the ant colony algorithm").
                # The caller still requires an independent read of the source.
                apply = anchored = True
        elif tag == "delete":
            ctype = "extra_text"
            inner = 0 < k < len(ops) - 1
            apply = (high and inner and not strict and a_oov and 1 <= len(a_words) <= 2)       # stray garbage token
        elif tag == "insert":
            ctype = "missing_words"
            inner = 0 < k < len(ops) - 1
            content = [w for w in b_words if w.lower() not in STOPWORDS and len(w) > 2]
            apply = (high and inner and not strict and 1 <= len(b_words) <= 2 and len(content) == len(b_words))
            joined = [t for t in b if t.strip() and not _is_word(t)]
            if (not apply and inner and not strict and (high or mid) and len(b_words) == 1 == len(content)
                    and joined and all(t in "/-" for t in joined) and left_anchor >= 1 and right_anchor >= 1
                    and left_anchor + right_anchor >= 4):
                # "parent relationships" for "parent/child relationships": the
                # dropped word is the other half of a compound in the source.
                apply = anchored = True
        if apply:
            out += b
        else:
            out += a
        edits.append({"type": ctype, "old": a_txt, "new": b_txt, "applied": apply, "oov": a_oov})
        if anchored:
            edits[-1]["anchored"] = True
    return Alignment("".join(out), frac, edits, mode)


# ----------------------------------------------------------------------------------- document versions
def compare_documents(old_units: list[dict], new_units: list[dict], doc_id: str = "", thr_same: float = 97.0, thr_mod: float = 70.0) -> list[dict]:
    """Compare two versions of a document given lists of {"text","page","idx"}; returns change records."""
    changes: list[dict] = []
    o_txt = [ws_lower(u["text"]) for u in old_units]
    n_txt = [ws_lower(u["text"]) for u in new_units]
    used_new: set[int] = set()
    positions = defaultdict(list)
    for j, text in enumerate(n_txt):
        if text:
            positions[text].append(j)
    exact = {}
    for i, text in enumerate(o_txt):
        same = [j for j in positions.get(text, ()) if j not in used_new]
        if same:
            j = min(same, key=lambda j: (new_units[j].get("page") != old_units[i].get("page"), abs(j - i)))
            exact[i] = (text, 100.0, j)
            used_new.add(j)
    for i, ot in enumerate(o_txt):
        if not ot:
            continue
        match = exact.get(i)
        ambiguous = False
        if match is None:
            candidates = {j: text for j, text in enumerate(n_txt) if j not in used_new and text}
            matches = process.extract(ot, candidates, scorer=fuzz.ratio, score_cutoff=thr_mod, limit=2)
            if matches:
                match = matches[0]
                ambiguous = len(matches) == 2 and matches[0][1] - matches[1][1] < 5
        if match is None:
            changes.append(_rec(doc_id, "deleted", old_units[i], None, 0.9, "remove from dependent documents"))
            continue
        _, score, j = match
        used_new.add(j)
        if score >= thr_same:
            if old_units[i].get("page") != new_units[j].get("page"):
                changes.append(_rec(doc_id, "moved", old_units[i], new_units[j], score / 100, "relocate dependent content"))
        else:
            record = _rec(doc_id, "modified", old_units[i], new_units[j], score / 100, "update dependent content")
            if ambiguous:
                record["reason"] = "Multiple source passages have similar match scores."
            changes.append(record)
    for j, u in enumerate(new_units):
        if j not in used_new and n_txt[j]:
            changes.append(_rec(doc_id, "added", None, u, 0.9, "add to dependent documents"))
    return changes


def compare_ir(old: DocIR, new: DocIR) -> list[dict]:
    """Compare reviewed document content, preserving page and section references."""
    def groups(doc: DocIR) -> dict[str, list[dict]]:
        result = {"text": [], "table": [], "figure": [], "structure": []}
        for page in doc.pages:
            for index, block in enumerate(page.blocks):
                location = {"page": page.n, "idx": index, "verified_source":
                            block.source == "native" and not page.requires_review
                            and page.diag.get("health", "healthy") == "healthy"}
                if block.tag == "table":
                    grid = "\n".join(
                        f"{cell.row},{cell.col} ({cell.rowspan}×{cell.colspan}): {cell.text}"
                        for cell in block.cells
                    )
                    result["table"].append({**location, "text": f"{block.caption}\n{grid}"})
                elif block.tag == "figure":
                    result["figure"].append({**location, "text": block.caption or block.alt or "Figure",
                                             "fingerprint": block.fingerprint})
                else:
                    content = block.text or "\n".join(child.text for child in block.children)
                    result["text"].append({**location, "text": content})
                if block.tag != "p" or block.kind not in ("", "body"):
                    result["structure"].append({**location, "text": f"{block.tag} {block.kind}".strip()})
        return result

    before, after = groups(old), groups(new)
    frequency = Counter(ws_lower(unit["text"]) for unit in before["text"])
    trustworthy = [{(unit["page"], unit["idx"]) for unit in group["text"] if unit["verified_source"]}
                   for group in (before, after)]
    changes = []
    for kind in before:
        for change in compare_documents(before[kind], after[kind], new.doc_id, thr_same=100):
            eligible = (kind == "text" and change["change_type"] == "modified" and change["confidence"] >= 0.85
                        and not change.get("reason")
                        and frequency[ws_lower(change["old_content"])] == 1)
            if eligible and not all((change[key]["page"], change[key]["idx"]) in locations
                                    for key, locations in zip(("original_location", "new_location"), trustworthy)):
                eligible = False
                change["reason"] = "OCR-derived or unverified text changes require review before slide updates."
            changes.append({**change, "category": kind, "can_sync": eligible})
    new_figures = {(unit["page"], unit["idx"]): unit for unit in after["figure"]}
    for unit in before["figure"]:
        replacement = new_figures.get((unit["page"], unit["idx"]))
        if (replacement and unit["text"] == replacement["text"] and unit["fingerprint"]
                and replacement["fingerprint"] and unit["fingerprint"] != replacement["fingerprint"]):
            changes.append({**_rec(new.doc_id, "modified", unit, replacement, 1, "review"),
                            "category": "figure appearance"})
    for category, a, b in (("language", old.lang, new.lang), ("page count", len(old.pages), len(new.pages))):
        if a != b:
            changes.append({**_rec(new.doc_id, "modified", {"text": str(a)}, {"text": str(b)}, 1, "review"),
                            "category": category})
    return changes


def _rec(doc, typ, old, new, conf, action):
    return {"document": doc, "change_type": typ,
            "original_location": {"page": old.get("page"), "idx": old.get("idx")} if old else None,
            "new_location": {"page": new.get("page"), "idx": new.get("idx")} if new else None,
            "old_content": old["text"] if old else "", "new_content": new["text"] if new else "",
            "confidence": round(conf, 3), "recommended_action": action}
