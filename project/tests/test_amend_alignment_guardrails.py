from powerpoint.amend import (
    Match,
    Unit,
    claim_numeric_source,
    distant_edit_has_context,
    distant_edit_to_function_word,
    positioned_context_phrases,
    preserve_rtl_numeric_value,
    reference_alignment,
    requires_local_ocr,
    requires_positioned_ocr,
    positioned_corrections_verified,
    short_source_alignment,
    window_source_alignment,
)
from comparison.differ import Alignment
from powerpoint.validation import _rendered_edit_visible


def test_distant_entity_replacement_needs_local_context_and_visual_check():
    edit = {"type": "word_error", "old": "Rotterdam", "new": "Amsterdam"}
    before = "advocaten de Haan en Tilanus beiden kantoorhoudende te Rotterdam"
    after = "advocaten de Haan en Tilanus beiden kantoorhoudende te Amsterdam"

    assert requires_positioned_ocr(edit)
    assert distant_edit_has_context(before, after, edit)
    assert not distant_edit_to_function_word(edit)


def test_isolated_short_phrase_does_not_supply_enough_replacement_context():
    edit = {"type": "word_error", "old": "island", "new": "and"}

    assert requires_positioned_ocr(edit)
    assert not distant_edit_has_context("Muharraq island", "Muharraq and", edit)
    assert distant_edit_to_function_word(edit)


def test_distant_entity_to_function_word_is_flagged_even_with_matching_neighbors():
    edit = {"type": "word_error", "old": "Bahrain", "new": "the"}
    before = "The south eastern parts of Bahrain island"
    after = "the north western parts of the island"

    assert distant_edit_has_context(before, after, edit)
    assert distant_edit_to_function_word(edit)


def test_positioned_source_excerpt_corrects_a_location_inside_a_long_slide_paragraph():
    slide = "2. de stichting STICHTING BEHEER SNS REAAL, gevestigd te Amsterdam, BELANGHEBBENDE"
    source = "STICHTING BEHEER SNS REAAL, gevestigd te Utrecht,"

    result = window_source_alignment(slide, source)

    assert result is not None
    alignment, _ = result
    assert alignment.mode == "high"
    assert alignment.new_text == "2. de stichting STICHTING BEHEER SNS REAAL, gevestigd te Utrecht, BELANGHEBBENDE"
    assert alignment.edits == [{"type": "word_error", "old": "Amsterdam", "new": "Utrecht",
                                "oov": True, "applied": True}]


def test_similarly_named_organization_is_not_a_source_anchor():
    slide = "2. de stichting STICHTING BEHEER SNS REAAL, gevestigd te Amsterdam, BELANGHEBBENDE"
    unrelated = "de stichting STICHTING OBLIGATIEHOUDERS SNS,"

    assert window_source_alignment(slide, unrelated) is None


def test_numeric_and_all_caps_word_edits_need_independent_crop_ocr():
    assert requires_local_ocr({"type": "number_error", "old": "2017", "new": "2016"})
    assert requires_local_ocr({"type": "word_error", "old": "BEZITTERS", "new": "BEZIFLERS"})


def test_reliable_native_rtl_numeric_evidence_does_not_need_redundant_ocr():
    from powerpoint.amend import Unit

    edit = {"type": "number_error", "old": "13.5%", "new": "12.5%"}
    reliable = Unit("\u0627\u0644\u0642\u064a\u0645\u0629 12.5%", "", 1, "/p", 98,
                    "native", True, bbox=(40, 80, 400, 120), language="ar")
    uncertain = Unit(reliable.text, "", 1, "/p", 58, "ocr", False,
                     engine="tesseract", bbox=(40, 80, 400, 120), language="ar")
    assert not requires_local_ocr(edit, reliable)
    assert requires_local_ocr(edit, uncertain)


def test_reference_alignment_recovers_missing_author_initials_and_ordinal_from_source():
    slide = ("29. Current WL. Cryptosporidiosis. In: Diseases of poultry, 10th ed. "
             "Calnek BW, Barnes HJ, McDougald LR, and Saif YM (eds). Mosby Wolfe International, "
             "2009; 883-890.")
    source = ("Current WL. Cryptosporidiosis. In: Diseases of poultry, 12th ed. "
              "Calnek BW, Barnes HJ, Beard CW, McDougald LR, and Saif YM. (eds) "
              "Mosby Wolfe International, 2009; 883-890.")

    alignment = reference_alignment(slide, source)

    assert alignment is not None
    assert alignment.mode == "high"
    assert alignment.new_text == (
        "29. Current WL. Cryptosporidiosis. In: Diseases of poultry, 12th ed. "
        "Calnek BW, Barnes HJ, Beard CW, McDougald LR, and Saif YM (eds). "
        "Mosby Wolfe International, 2009; 883-890."
    )
    assert [edit["type"] for edit in alignment.edits] == ["number_error", "missing_words"]
    assert all(requires_local_ocr(edit) for edit in alignment.edits)
    assert positioned_corrections_verified(alignment.edits, verified_ocr=True)
    assert not positioned_corrections_verified(alignment.edits, verified_ocr=False)


def test_positioned_ocr_does_not_clear_context_guard_for_unverified_name_replacement():
    assert not positioned_corrections_verified(
        [{"type": "missing_words"}, {"type": "word_error"}], verified_ocr=True)


def test_reference_alignment_rejects_different_year_or_unanchored_text():
    slide = "29. Current WL. Cryptosporidiosis. In: Diseases of poultry, 10th ed. Calnek BW, Barnes HJ, McDougald LR, and Saif YM (eds). Mosby Wolfe International, 2009; 883-890."
    wrong_year = "Current WL. Cryptosporidiosis. In: Diseases of poultry, 12th ed. Calnek BW, Barnes HJ, Beard CW, McDougald LR, and Saif YM. (eds) Mosby Wolfe International, 2010; 883-890."
    unrelated = "A different publication with a year, pages: 2010; 883-890."

    assert reference_alignment(slide, wrong_year) is None
    assert reference_alignment(slide, unrelated) is None


def test_arabic_visual_digit_order_does_not_rewrite_an_equivalent_number():
    text = "الجرعة 1000 كيس بيضة لكل فرخ"
    alignment = Alignment("الجرعة ٠٠٠١\u200f كيس بيضة لكل فرخ", 1.0,
                          [{"type": "word_error", "old": "1000", "new": "٠٠٠١",
                            "oov": True, "applied": True}], "high")

    kept = preserve_rtl_numeric_value(text, alignment, "الجرعة ٠٠٠١\u200f كيس بيضة لكل فرخ")

    assert kept.new_text == text
    assert kept.edits == []


def test_one_source_passage_cannot_correct_two_conflicting_values_in_same_slide():
    unit = Unit("الجرعة ٠٠٠١ كيس بيضة لكل فرخ", "", 3, "/p[1]", 90,
                "ocr", False, block_id="page/3/block/30")
    match = Match(unit, Alignment("", 1.0), 99)
    claims = {}

    assert not claim_numeric_source(claims, match,
                                    "الجرعة 1000 كيس بيضة لكل فرخ",
                                    "الجرعة 1000 كيس بيضة لكل فرخ")
    assert claim_numeric_source(claims, match,
                                "الجرعة 2000 كيس بيضة لكل فرخ",
                                "الجرعة 1000 كيس بيضة لكل فرخ")


def test_local_ocr_context_includes_both_sides_of_an_interior_replacement():
    revised = "Figure five cross section intestinal wall of broiler chickens seventh day degeneration"
    edit = {"old": "day", "new": "broiler chickens"}

    phrases = positioned_context_phrases(revised, edit)

    assert phrases
    assert all("seventh" in phrase.split() for phrase, terminal in phrases)
    assert all(not terminal for _, terminal in phrases)


def test_short_bullet_alignment_recovers_a_missing_source_word():
    result = short_source_alignment(
        "Bubble-net method",
        "There are three feeding mechanisms: encircling prey, bubble-net attacking method and prey search.",
    )

    assert result is not None
    alignment, score = result
    assert score >= 75
    assert alignment.new_text == "Bubble-net attacking method"
    assert alignment.edits == [{"type": "missing_words", "old": "", "new": "attacking",
                                "oov": True, "applied": True}]


def test_short_bullet_alignment_rejects_competing_source_phrases():
    result = short_source_alignment(
        "Bubble-net method",
        "Bubble-net attacking method, bubble-net capturing method.",
    )

    assert result is None


def test_short_missing_words_require_visual_ocr_confirmation():
    assert requires_local_ocr({"type": "missing_words", "old": "", "new": "attacking"})
    assert not requires_local_ocr({"type": "missing_words", "old": "", "new": "a missing phrase with many words"})


def test_rtl_visible_token_check_survives_line_break_and_punctuation_changes():
    row = {"new": "إحالته إلى الجهات المعنية.",
           "proposals": [{"type": "word_error", "old": "القضائية", "new": "المعنية",
                          "applied": True}]}
    rendered = "إحالته إلى الجهات\n.المعنية"

    assert _rendered_edit_visible(row, rendered)
