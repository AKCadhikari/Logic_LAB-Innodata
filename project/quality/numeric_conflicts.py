"""Conservative, context-aware comparison of numeric source readings."""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from difflib import SequenceMatcher

from xml_engine.completeness import NUMBER, normalize_numeric_token
from utils.textutil import xml_script_digits


_TOKEN = re.compile(rf"{NUMBER.pattern}|[^\W_]+|[=<>±×÷√∑∫^*/+\-−]", re.UNICODE)
_PAGE_LABEL = re.compile(r"\b(?:page|pg\.?|p\.)\s*\d+(?:\s+of\s+\d+)?\b", re.IGNORECASE)
_NUMBERED_LABEL = re.compile(
    r"\b(?:equations?|eqs?\.?|figures?|figs?\.?|tables?|tabs?\.?|sections?|secs?\.?|chapters?|chs?\.?)"
    r"\s*[\[(]?\s*\d+(?:[.,]\d+)*(?:[\])])?",
    re.IGNORECASE,
)
_CONTEXT_WINDOW = 3
_MIN_CONTEXT_SIMILARITY = 0.72


def _segments(text: str) -> list[list[tuple[str, bool]]]:
    """Split on sentence/line boundaries so reordered sections cannot cross-align."""
    text = unicodedata.normalize("NFKC", xml_script_digits(text or ""))
    text = _PAGE_LABEL.sub(" page ", text)
    text = _NUMBERED_LABEL.sub(" ", text)
    segments = []
    for segment in re.split(r"(?<=[.!?;])\s+|[\r\n]+", text):
        tokens = []
        for match in _TOKEN.finditer(segment):
            token = match.group(0).casefold().strip()
            if token:
                tokens.append((token, bool(NUMBER.fullmatch(token))))
        if tokens:
            segments.append(tokens)
    return segments


def _number_context(tokens: list[tuple[str, bool]], index: int) -> tuple[str, ...]:
    start = max(0, index - _CONTEXT_WINDOW)
    end = min(len(tokens), index + _CONTEXT_WINDOW + 1)
    for position in range(index - 1, start - 1, -1):
        if tokens[position][0] == "<boundary>":
            start = position + 1
            break
    for position in range(index + 1, end):
        if tokens[position][0] == "<boundary>":
            end = position
            break
    before = ["<number>" if is_number else token for token, is_number in tokens[start:index]]
    after = ["<number>" if is_number else token for token, is_number in tokens[index + 1:end]]
    return tuple([*before, "<number>", *after])


def _context_similarity(left: tuple[str, ...], right: tuple[str, ...]) -> float:
    return SequenceMatcher(None, left, right, autojunk=False).ratio()


def _unique_best(scores: list[float]) -> int | None:
    if not scores:
        return None
    ordered = sorted(enumerate(scores), key=lambda item: item[1], reverse=True)
    best_index, best_score = ordered[0]
    runner_up = ordered[1][1] if len(ordered) > 1 else -1.0
    if best_score < _MIN_CONTEXT_SIMILARITY or best_score - runner_up < 0.06:
        return None
    return best_index


def _number_equivalent(left: str, right: str) -> bool:
    a, b = normalize_numeric_token(left), normalize_numeric_token(right)
    if a == b:
        return True
    # Compare decimal spellings only when punctuation is unambiguous. A single
    # comma/point followed by three digits is deliberately not guessed as either
    # a decimal or a thousands separator by normalize_numeric_token.
    try:
        from decimal import Decimal, InvalidOperation
        number = re.compile(r"^([+\-]?\d+(?:\.\d+)?(?:e[+\-]?\d+)?)(.*)$", re.I)
        left_match, right_match = number.fullmatch(a), number.fullmatch(b)
        if left_match and right_match and left_match[2] == right_match[2]:
            return Decimal(left_match[1]) == Decimal(right_match[1])
    except (InvalidOperation, ValueError):
        pass
    return False


def numeric_conflicts(left_text: str, right_text: str) -> list[dict[str, str]]:
    """Find different values only when their nearby textual/symbol context aligns.

    Page-wide number counters are too sensitive to reading-order changes, page labels,
    and corrupted PDF text layers. This function reports only high-confidence local
    alignments; ambiguous repeated table cells are deliberately left for review by
    higher-level validation instead of being guessed here.
    """
    left_segments = _segments(left_text)
    right_segments = _segments(right_text)
    if not left_segments or not right_segments:
        return []

    def sentence_text(segment):
        return tuple(token for token, is_number in segment if not is_number)

    segment_scores = [[_context_similarity(sentence_text(a), sentence_text(b))
                       for b in right_segments] for a in left_segments]
    left_best = [_unique_best(row) for row in segment_scores]
    right_best = [_unique_best([segment_scores[i][j] for i in range(len(left_segments))])
                  for j in range(len(right_segments))]
    conflicts = []
    for segment_index, j in enumerate(left_best):
        if j is None or right_best[j] != segment_index:
            continue
        left, right = left_segments[segment_index], right_segments[j]
        left_numbers = [(i, token, _number_context(left, i))
                        for i, (token, is_number) in enumerate(left) if is_number]
        right_numbers = [(i, token, _number_context(right, i))
                         for i, (token, is_number) in enumerate(right) if is_number]
        scores = [[_context_similarity(a[2], b[2]) for b in right_numbers] for a in left_numbers]
        left_number_best = [_unique_best(row) for row in scores]
        right_number_best = [_unique_best([scores[i][k] for i in range(len(left_numbers))])
                             for k in range(len(right_numbers))]
        matched_left, matched_right = set(), set()
        for number_index, other_index in enumerate(left_number_best):
            if other_index is None or right_number_best[other_index] != number_index:
                continue
            matched_left.add(number_index)
            matched_right.add(other_index)
            left_value, right_value = left_numbers[number_index][1], right_numbers[other_index][1]
            if not _number_equivalent(left_value, right_value):
                conflicts.append({"source_value": left_value, "recognized_value": right_value,
                                  "context": " ".join(left_numbers[number_index][2])})

        # A unique, text-aligned sentence with a number omitted on one side is a
        # source-content discrepancy. Ambiguous repeated sentences were rejected above.
        remaining_left = len(left_numbers) - len(matched_left)
        remaining_right = len(right_numbers) - len(matched_right)
        unmatched = [row[1] for index, row in enumerate(left_numbers) if index not in matched_left]
        missing = [row[1] for index, row in enumerate(right_numbers) if index not in matched_right]
        if remaining_left != remaining_right or Counter(unmatched) != Counter(missing):
            conflicts.append({"source_value": ", ".join(unmatched) or "<none>",
                              "recognized_value": ", ".join(missing) or "<none>",
                              "context": " ".join(sentence_text(left))})
    return conflicts
