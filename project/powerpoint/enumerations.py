"""Align a slide bullet list with the enumeration it was taken from in the source.

A deck often turns a source sentence such as "systems include computer,
technological, brain, climate, and social networks" into one bullet per item.
Single-word bullets carry no neighbouring words, so a paragraph alignment cannot
tell which source word they correspond to. Their position in the list can: when
the sibling bullets and the introducing line pin the list to one source
enumeration, every bullet maps to exactly one source item.

This module is pure text logic. It only proposes text that is copied from the
source; the caller decides whether independent evidence allows applying it.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher

ARTICLES = {"the", "a", "an"}
PARENTHETICAL = re.compile(r"\([^()]*\)")
SEPARATOR = re.compile(r"\s*(?:[,;]\s*(?:and|or)\b|[,;]|\band\b|\bor\b)\s*", re.I)
SENTENCE_END = re.compile(r"[.!?:](?=\s|$)")
WORD = re.compile(r"[^\W_]+(?:[.,]\d+)*", re.U)
TRAILING_PARENTHETICALS = re.compile(r"(?:\s*\([^()]*\))+")


@dataclass(frozen=True)
class Operation:
    kind: str            # replace | remove | insert
    index: int           # bullet index (insert: position before which the item goes)
    old: str
    new: str
    evidence: str        # contiguous source text that must be independently confirmed


@dataclass(frozen=True)
class Proposal:
    operations: tuple[Operation, ...]
    anchors: int
    exact: int
    sentence: str


def _fold(word: str) -> str:
    return "".join(char for char in unicodedata.normalize("NFKD", word.casefold())
                   if not unicodedata.combining(char))


def _mask(text: str) -> str:
    """Blank parenthetical content without moving any character offset."""
    previous = None
    while previous != text:
        previous = text
        text = PARENTHETICAL.sub(lambda match: " " * len(match[0]), text)
    return text


def _words(text: str) -> list[tuple[str, int, int]]:
    return [(_fold(match[0]), match.start(), match.end()) for match in WORD.finditer(_mask(text))]


def _shared_head(bullets: list[list[str]]) -> list[str]:
    """Words every bullet ends with ("networks", "algorithm"), never a whole bullet."""
    if len(bullets) < 2:
        return []
    head = []
    for offset in range(1, min(len(words) for words in bullets)):
        word = bullets[0][-offset]
        if any(words[-offset] != word for words in bullets):
            break
        head.insert(0, word)
    return head


def _strip(words: list, head: list[str]) -> list:
    """Remove leading articles and the trailing shared head from (word, start, end) rows."""
    while words and words[0][0] in ARTICLES:
        words = words[1:]
    if head and len(words) > len(head) and [row[0] for row in words[-len(head):]] == head:
        words = words[:-len(head)]
    return words


def _sentences(text: str):
    masked = _mask(text)
    start = 0
    for match in SENTENCE_END.finditer(masked):
        yield start, match.start()
        start = match.end()
    if start < len(text):
        yield start, len(text)


def _items(text: str, start: int, end: int) -> list[tuple[int, int]]:
    masked = _mask(text)
    spans, position = [], start
    for match in SEPARATOR.finditer(masked, start, end):
        if masked[position:match.start()].strip():
            spans.append((position, match.start()))
        position = match.end()
    if masked[position:end].strip():
        spans.append((position, end))
    return spans


def _context(text: str, start: int, end: int, extra: int = 2) -> str:
    """The span widened by `extra` words on both sides, as contiguous source text."""
    before = list(WORD.finditer(text, 0, start))[-extra:]
    after = list(WORD.finditer(text, end))[:extra]
    return text[before[0].start() if before else start:after[-1].end() if after else end]


def _candidate(bullets, bullet_words, bullet_keys, head, intro_tail, text, start, end):
    spans = _items(text, start, end)
    if len(spans) < 2:
        return None
    items, intro_anchor = [], False
    for index, (item_start, item_end) in enumerate(spans):
        words = [(word, a + item_start, b + item_start) for word, a, b in _words(text[item_start:item_end])]
        folded = [row[0] for row in words]
        if intro_tail and not intro_anchor:
            for offset in range(len(folded) - len(intro_tail), -1, -1):
                if folded[offset:offset + len(intro_tail)] == intro_tail and offset + len(intro_tail) < len(folded):
                    items, intro_anchor = [], True
                    words = words[offset + len(intro_tail):]
                    break
        if head and index == len(spans) - 1:
            # The sentence may continue after the final item; the shared head ends it.
            folded = [row[0] for row in words]
            for offset in range(1, len(folded) - len(head) + 1):
                if folded[offset:offset + len(head)] == head:
                    words = words[:offset + len(head)]
                    break
        had_head = bool(head) and [row[0] for row in words[-len(head):]] == head
        core = _strip(words, head)
        if core:
            items.append({"core": core, "key": tuple(row[0] for row in core), "had_head": had_head,
                          "last": index == len(spans) - 1})
    if not intro_anchor and items:
        # Without an introducing line, the first item still carries the sentence
        # lead-in. An exactly matching bullet identifies where the item starts.
        first = items[0]
        for key in bullet_keys:
            if len(first["key"]) > len(key) and first["key"][-len(key):] == key:
                first["core"] = first["core"][-len(key):]
                first["key"] = key
                break
    if len(items) < 2:
        return None
    if not head:
        # Words after the final item belong to the sentence, not to the list.
        final = items[-1]
        for key in bullet_keys:
            if len(final["key"]) > len(key) and final["key"][:len(key)] == key:
                final["core"], final["key"] = final["core"][:len(key)], key
                break
    item_keys = [item["key"] for item in items]
    opcodes = SequenceMatcher(None, bullet_keys, item_keys, autojunk=False).get_opcodes()
    exact = sum(i2 - i1 for tag, i1, i2, _, _ in opcodes if tag == "equal")
    count = len(bullets)

    def item_text(item, bullet_index):
        first, last = item["core"][0][1], item["core"][-1][2]
        if bullet_index is None or "(" in bullets[bullet_index]:
            trailing = TRAILING_PARENTHETICALS.match(text, last)
            if trailing:
                last = trailing.end()
        return text[first:last], first, last

    def bullet_tail(index):
        words = bullet_words[index]
        if head and len(words) > len(head):
            return bullets[index][words[-len(head)][1]:]
        return re.search(r"[\s.;,:]*$", bullets[index])[0].rstrip()

    operations, right_anchor = [], False
    for position, (tag, i1, i2, j1, j2) in enumerate(opcodes):
        left_equal = position > 0 and opcodes[position - 1][0] == "equal"
        right_equal = position + 1 < len(opcodes) and opcodes[position + 1][0] == "equal"
        if tag == "equal":
            right_anchor = right_anchor or (i2 == count and items[j2 - 1]["had_head"])
            continue
        if tag == "replace":
            bounded_left = left_equal or (i1 == 0 and j1 == 0 and intro_anchor)
            closes = items[j2 - 1]["last"] or items[j2 - 1]["had_head"]
            bounded_right = right_equal or (i2 == count and j2 == len(items) and closes)
            if i2 - i1 != j2 - j1 or not bounded_left or not bounded_right:
                return None
            if i2 == count:
                right_anchor = right_anchor or items[j2 - 1]["had_head"] or items[j2 - 1]["last"]
            for offset in range(i2 - i1):
                item = items[j1 + offset]
                old_key = bullet_keys[i1 + offset]
                if not 1 <= len(item["key"]) <= 8 or not 1 <= len(old_key) <= 8:
                    return None
                shorter, longer = sorted((old_key, item["key"]), key=len)
                if longer[:len(shorter)] == shorter or longer[-len(shorter):] == shorter:
                    return None       # only the item boundary differs; not a content error
                value, first, last = item_text(item, i1 + offset)
                tail = bullet_tail(i1 + offset)
                new = value + ((" " + tail.lstrip()) if tail and tail[:1].isalnum() else tail)
                operations.append(Operation("replace", i1 + offset, bullets[i1 + offset], new,
                                            _context(text, first, last)))
        elif tag == "delete":
            if not (left_equal and right_equal):
                return None
            first = items[j1 - 1]["core"][0][1]
            last = items[j1]["core"][-1][2]
            for index in range(i1, i2):
                operations.append(Operation("remove", index, bullets[index], "", text[first:last]))
        elif tag == "insert":
            if i1 == count and not left_equal:
                return None
            if i1 in (0, count):
                continue          # the sentence simply continues beyond the list
            if not (left_equal and right_equal):
                return None
            for item in items[j1:j2]:
                if not 1 <= len(item["key"]) <= 12:
                    return None
                value, first, last = item_text(item, None)
                if head:
                    value += " " + bullets[0][bullet_words[0][-len(head)][1]:].rstrip(" .;,:")
                operations.append(Operation("insert", i1, "", value, _context(text, first, last)))
    anchors = exact + int(intro_anchor) + int(right_anchor)
    if not operations or anchors < 2:
        return None
    if exact == 0 and not (intro_anchor and right_anchor and count == len(items)):
        return None
    capitalise = any(
        bullets[i1 + offset][:1].isupper() and text[items[j1 + offset]["core"][0][1]].islower()
        for tag, i1, i2, j1, j2 in opcodes if tag == "equal" for offset in range(i2 - i1))
    if not exact:
        capitalise = all(bullet[:1].isupper() for bullet in bullets)
    if capitalise:
        operations = [Operation(op.kind, op.index, op.old, op.new[:1].upper() + op.new[1:], op.evidence)
                      if op.new else op for op in operations]
    operations = [op for op in operations
                  if op.kind != "replace" or [w for w, _, _ in _words(op.new)] != [w for w, _, _ in _words(op.old)]]
    if not operations:
        return None
    return Proposal(tuple(operations), anchors, exact, text[start:end].strip())


def align_bullets(bullets: list[str], source_text: str, intro: str = "") -> Proposal | None:
    """Best source-backed correction of a bullet list against one source passage.

    Returns ``None`` unless at least two independent anchors (exactly matching
    sibling bullets, the introducing line, the shared closing word) tie the list
    to a single enumeration and every proposed change is bounded by anchors.
    """
    if len(bullets) < 2 or any(not bullet.strip() for bullet in bullets):
        return None
    bullet_words = [_words(bullet) for bullet in bullets]
    if any(not words for words in bullet_words):
        return None
    head = _shared_head([[row[0] for row in words] for words in bullet_words])
    bullet_keys = [tuple(row[0] for row in _strip(words, head)) for words in bullet_words]
    if any(not key for key in bullet_keys) or len(set(bullet_keys)) != len(bullet_keys):
        return None
    intro_words = [row[0] for row in _words(intro)]
    intro_tail = intro_words[-2:] if len(intro_words) >= 2 else []
    best = None
    for start, end in _sentences(source_text):
        proposal = _candidate(bullets, bullet_words, bullet_keys, head, intro_tail, source_text, start, end)
        if proposal and (best is None or (proposal.anchors, proposal.exact) > (best.anchors, best.exact)):
            best = proposal
    return best


ORDINALS = ("first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth")


def ordinal_gap(bullets: list[str], source_text: str) -> list[tuple[int, str]]:
    """Source clauses that continue the list's numbered sequence but have no bullet.

    "The third section ...", "The fourth section ..." under a source sentence that
    begins with "the second section" is missing an item. Returns (bullet position,
    source clause); the clause is evidence for a reviewer, not replacement text.
    """
    shown = []
    for bullet in bullets:
        found = [ORDINALS.index(word) for word, _, _ in _words(bullet) if word in ORDINALS]
        if len(found) != 1:
            return []
        shown.append(found[0])
    if len(shown) < 2 or shown != list(range(shown[0], shown[0] + len(shown))):
        return []
    gaps = []
    for start, end in _sentences(source_text):
        rows = [(ORDINALS.index(word), a + start) for word, a, _ in _words(source_text[start:end]) if word in ORDINALS]
        order = [value for value, _ in rows]
        for missing, position in ((shown[0] - 1, 0), (shown[-1] + 1, len(bullets))):
            wanted = [missing, *shown] if position == 0 else [*shown, missing]
            if missing < 0 or missing >= len(ORDINALS) or order != wanted and not any(
                    order[offset:offset + len(wanted)] == wanted for offset in range(len(order))):
                continue
            offset = next(index for index in range(len(order)) if order[index:index + len(wanted)] == wanted)
            at = rows[offset + (0 if position == 0 else len(wanted) - 1)][1]
            masked = _mask(source_text)
            left = max(masked.rfind(",", start, at), masked.rfind(";", start, at))
            right = min([value for value in (masked.find(",", at, end), masked.find(";", at, end)) if value != -1]
                        or [end])
            gaps.append((position, source_text[(left + 1 if left != -1 else start):right].strip()))
    return gaps
