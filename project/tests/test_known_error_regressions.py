"""Regression tests for the deck and XML errors found in the Phase 1 review.

Each test states one error class with generic text. Nothing here depends on the
strings of a particular document being special-cased in the pipeline.
"""
from collections import Counter
from types import SimpleNamespace

from lxml import etree
from pptx.oxml.ns import qn

from comparison.differ import align_correct, inflection_variant
from compare_accuracy import normalise
from layout import ocr_geometry
from layout.model import Block, PageIR
from powerpoint import amend, formulas
from powerpoint.enumerations import align_bullets, ordinal_gap
from verify_document import issn_valid

SOURCE = (
    "Complex networks are present in many real-world networks. In biology, complex networks can "
    "represent molecules, cells, organisms or entire species. Other systems include computer, "
    "technological, brain, climate, and social networks(Rehman, Paul and Asif, 2020). The most usual "
    "type of complex networks are scale-free and small-world networks. Usually, their distribution "
    "follows a power law."
)


def operations(bullets, source, intro=""):
    proposal = align_bullets(bullets, source, intro)
    return [] if proposal is None else [(op.kind, op.index, op.new) for op in proposal.operations]


def test_misspelt_first_bullet_is_replaced_by_its_source_item():
    assert operations(["moleculus", "cells", "organisms", "entire species"], SOURCE,
                      "In biology, complex networks can represent:") == [("replace", 0, "molecules")]


def test_bullets_between_matching_siblings_take_the_source_item_at_their_position():
    bullets = ["computer networks", "technical networks", "neural networks", "climate networks",
               "sociable networks"]
    assert operations(bullets, SOURCE, "Other systems include (Rehman, Paul and Asif, 2020):") == [
        ("replace", 1, "technological networks"), ("replace", 2, "brain networks"),
        ("replace", 4, "social networks")]


def test_list_bounded_by_its_intro_and_shared_closing_word_is_corrected_in_source_case():
    assert operations(["scalable networks", "Small-town networks"], SOURCE,
                      "The most usual types of complex networks are:") == [
        ("replace", 0, "scale-free networks"), ("replace", 1, "small-world networks")]


def test_wrong_last_bullet_and_shared_head_word():
    source = ("they solved the dispatch problem using artificial bee colony algorithm, ant lion "
              "algorithm, and dragonfly algorithm. Furthermore, the ant colony algorithm is used.")
    assert operations(["artificial bee colony algorithm", "ant lion algorithm", "Dragon fruit algorithm"],
                      source, "they solved the dispatch problem using:") == [("replace", 2, "dragonfly algorithm")]


def test_dropped_bullet_is_restored_with_its_citation():
    source = ("hybridized with other types of algorithms such as the PSA (Yuan et al., 2021), the spherical "
              "search (SS) (Shi, Yu, Lee, Todo and Gao, 2020) and Grey Wolf Optimization (GWO) (Mohamed et "
              "al., 2017). Moreover, some of these are used.")
    assert operations(["PSA (Yuan et al., 2021)", "Grey Wolf Optimization (GWO) (Mohamed et al., 2017)"],
                      source, "hybridized with other types of algorithms, such as:") == [
        ("insert", 1, "spherical search (SS) (Shi, Yu, Lee, Todo and Gao, 2020)")]


def test_invented_bullet_between_two_source_items_is_removed():
    source = ("control some parameters such as mutation rate, population size, reproduction methods, "
              "selection of the individual from the Mating pool, among others(Madrid, 2020).")
    bullets = ["Mutation rate", "Growing rate", "Population size", "Reproduction methods",
               "Selection of the individual from the Mating pool"]
    assert operations(bullets, source, "control some parameters, such as the following:") == [("remove", 1, "")]


def test_correct_lists_are_left_alone():
    assert operations(["molecules", "cells", "organisms", "entire species"], SOURCE,
                      "In biology, complex networks can represent:") == []
    functions = "better fitness results in Schaffer, Hump and Matyas functions. These functions aim low."
    assert operations(["Schaffer", "Hump", "Matyas"], functions, "better fitness results in:") == []


def test_unrelated_list_is_not_forced_onto_a_source_sentence():
    assert operations(["Mutation speed", "Random jumps", "Wide search"], SOURCE, "Features:") == []


def test_numbered_sequence_gap_is_reported_with_its_source_clause():
    source = ("In the second section we present the model, in the third section we apply our method, in "
              "the fourth section we perform the tests and in the fifth section we discuss the results.")
    bullets = ["The third section applies the method.", "The fourth section performs tests.",
               "The fifth section discusses the results."]
    assert ordinal_gap(bullets, source) == [(0, "In the second section we present the model")]
    assert ordinal_gap(["The second section presents the model.", *bullets], source) == []


VOCAB = Counter("the original woa ant colony algorithm and particle swarm psa jia li shi resulted in better "
                "performance compared to which a an of cloud computing bee".split())


def applied(slide, source):
    alignment = align_correct(slide, source, VOCAB)
    return alignment.new_text, [(edit["old"].strip(), edit["new"].strip())
                                for edit in alignment.edits if edit["applied"]]


def test_wrong_content_word_between_unchanged_neighbours_is_replaced():
    source = ("an improvement resulted in better performance compared to the original WOA, the ant colony "
              "algorithm and the particle swarm algorithm (PSA) (Jia, Li and Shi, 2021).")
    slide = ("An improvement resulted in better performance than the original WOA, the bee colony "
             "algorithm and the swarm particle algorithm (SPA) (Jia, Li and Shi, 2021).")
    text, edits = applied(slide, source)
    assert ("bee", "ant") in edits and ("SPA", "PSA") in edits
    assert ("swarm particle", "particle swarm") in edits
    assert "better performance than the original WOA, the ant colony" in text
    assert "the particle swarm algorithm (PSA)" in text


def test_tense_and_number_changes_are_wording_not_errors():
    assert inflection_variant("discusses", "discuss") and inflection_variant("types", "type")
    assert inflection_variant("applies", "apply") and not inflection_variant("moleculus", "molecules")
    slide = "Previous research on these complex networks suggests some relationships between agents."
    source = "Previous research on these complex networks suggest some relationships between agents."
    assert applied(slide, source) == (slide, [])


def test_missing_half_of_a_compound_is_restored():
    source = "an approach, which is that parent/child relationships are viewed as a network initially, and links"
    text, edits = applied("Initially, parent relationships are viewed as a network.", source)
    assert text == "Initially, parent/child relationships are viewed as a network."


def test_short_line_alignment_keeps_slide_punctuation_and_wording():
    source = "using artificial bee colony algorithm, ant lion algorithm, and dragonfly algorithm."
    alignment, _ = amend.short_source_alignment("artificial colony algorithm", source)
    assert alignment.new_text == "artificial bee colony algorithm"
    assert amend.short_source_alignment("The fifth section discusses the results.",
                                        "in the fifth section we discuss the results.") is None


def unit(text, page=1):
    return amend.Unit(text, amend.ws_lower(text), page, "/document/body/p[1]", 95.0, "native", True)


def test_citation_is_repaired_from_the_single_close_source_citation():
    source = unit("than other swarm intelligence algorithms (Teng, Luo, Zheng and Zhang, 2022). In the cloud "
                  "(Jia, Li and Shi, 2021). classifier (Singh et al., 2020).")
    known = {key for key, _ in amend.citation_keys(source.text)}
    assert amend.citation_repairs("algorithms (Tang, Lao, Zhang and Zhing, 2022).", [source], known) == [
        ("Tang, Lao, Zhang and Zhing, 2022", "Teng, Luo, Zheng and Zhang, 2022", source)]
    assert amend.citation_repairs("machine (SVM) (Singh al., 2002).", [source], known) == [
        ("Singh al., 2002", "Singh et al., 2020", source)]
    assert amend.citation_repairs("tasks (Jia, Li and Shi, 2021).", [source], known) == []


def test_ambiguous_citation_is_reported_without_a_replacement():
    source = unit("variation (Triana et al., 2020a; Triana et al., 2020b; Triana et al., 2022) were proposed")
    known = {key for key, _ in amend.citation_keys(source.text)}
    assert amend.citation_repairs("research (Triana et al., 2021)", [source], known) == [
        ("Triana et al., 2021", None, None)]


def test_paragraph_split_by_a_page_break_is_one_evidence_passage(monkeypatch):
    first = unit("have been used to tune the parameters in a classifier for support vector", 2)
    second = unit("machine(SVM)(Singh et al., 2020). The resulting hybrid algorithm showed better performance.", 3)
    pages = [SimpleNamespace(n=2, diag={}, blocks=[SimpleNamespace(text=first.text)]),
             SimpleNamespace(n=3, diag={}, blocks=[SimpleNamespace(text=second.text)])]
    ir = SimpleNamespace(pages=pages)

    def blocks(page):
        return [Block(tag="p", text=page.blocks[0].text, kind="body", source="native", conf=95.0)]

    for page in pages:
        page.blocks = blocks(page)
    monkeypatch.setattr(amend, "to_xml", lambda doc, settings, locations: locations.update(
        {id(block): f"/p[{page.n}]" for page in doc.pages for block in page.blocks}))
    evidence = amend.build_evidence(ir, SimpleNamespace())
    joined = [item for item in evidence if item.parts]
    assert len(joined) == 1
    assert "support vector machine(SVM)(Singh et al., 2020)" in joined[0].text


M = "http://schemas.openxmlformats.org/officeDocument/2006/math"


def math(xml):
    return etree.fromstring(f'<m:oMath xmlns:m="{M}">{xml}</m:oMath>')


def run(text):
    return f"<m:r><m:t>{text}</m:t></m:r>"


def vector(letter):
    return f'<m:acc><m:accPr><m:chr m:val="&#8407;"/></m:accPr><m:e>{run(letter)}</m:e></m:acc>'


def test_piecewise_source_formula_is_tokenised_row_by_row():
    latex = (r"\overrightarrow {X} (t + 1) = \left\{ \begin{array}{l l} \overrightarrow {X} ^ {*} (t) - "
             r"\overrightarrow {A} \cdot \overrightarrow {D} & \mathrm {i f} \rho < 0. 5 \\ \overrightarrow {D} "
             r"\cdot e ^ {b l} & \mathrm {i f} \rho \geq 0. 5 \end{array} \right.")
    tokens = formulas.latex_tokens(latex)
    assert tokens is not None and tokens.count("@row") == 2
    assert "".join(tokens).endswith("ifρ≥0.5")


def test_term_dropped_inside_an_equation_is_restored_at_its_source_position():
    rows = (f"<m:e>{vector('X')}{run('−')}{vector('A')}{run('&amp;if ')}{run('ρ&lt;0.5')}</m:e>"
            f"<m:e>{vector('D')}{run('&amp;if ')}{run('ρ≥0.5')}</m:e>")
    node = math(f"{vector('X')}{run('=')}<m:d><m:dPr><m:begChr m:val='{{'/><m:endChr m:val=''/></m:dPr>"
                f"<m:e><m:eqArr>{rows}</m:eqArr></m:e></m:d>")
    expected = formulas.latex_tokens(
        r"\overrightarrow{X} = \left\{ \begin{array}{l l} \overrightarrow{X} - \overrightarrow{A} \cdot "
        r"\overrightarrow{D} & \mathrm{if} \rho < 0.5 \\ \overrightarrow{D} & \mathrm{if} \rho \geq 0.5 "
        r"\end{array} \right.")
    tape = formulas.office_tokens(node)
    assert tape is not None and tape.tokens != expected
    patch = formulas.insert_verified_terms(node, tape, expected, etree.ElementTree(node))
    assert len(patch) == 1
    rebuilt = formulas.office_tokens(etree.fromstring(patch[0].new))
    assert rebuilt.tokens == expected


def test_wrong_coefficient_and_missing_final_term_are_token_edits():
    node = math(f"{vector('C')}{run('=3·')}{vector('r')}")
    tape = formulas.office_tokens(node)
    expected = formulas.latex_tokens(r"\overrightarrow {C} = 2 \cdot \overrightarrow {r}")
    edits = formulas.edits_for(tape, expected, etree.ElementTree(node))
    assert [(edit.old, edit.new) for edit in edits] == [("=3·", "=2·")]
    short = math(f"{vector('X')}{run('=')}{vector('X')}{run('−')}{vector('A')}")
    wanted = formulas.latex_tokens(r"\overrightarrow{X} = \overrightarrow{X} - \overrightarrow{A} \cdot \overrightarrow{D}")
    assert formulas.append_verified_terms(short, formulas.office_tokens(short), wanted, etree.ElementTree(short))


def line(text, x0, y0, x1, y1):
    return SimpleNamespace(text=text, bbox=(x0, y0, x1, y1), conf=95.0, size=8.0)


def test_footer_lines_absorbed_by_the_last_paragraph_are_detached():
    body = ("The optimization problems involve the searching for some objective. Hence, it is necessary to "
            "evaluate the entire space of solutions, which implies")
    footer = "ISSN 0974-0635; Int. J. Artif. Intell.\nwww.example.org/journal"
    page = PageIR(1, 504.0, 720.0, [Block(tag="p", kind="body", source="ocr", text=f"{body} {footer}",
                                           source_reference={"block_id": "b1"})])
    lines = [line("The optimization problems involve the searching for some objective. Hence, it is", 60, 617, 441, 626),
             line("necessary to evaluate the entire space of solutions, which implies", 60, 631, 441, 640),
             line("ISSN 0974-0635; Int. J. Artif. Intell.", 175, 659, 329, 667),
             line("www.example.org/journal", 175, 669, 290, 677)]
    assert ocr_geometry.split_page_furniture(page, lines, {0: (0, 4)}) == 1
    paragraph, detached = page.blocks
    assert paragraph.tag == "p" and paragraph.text == body
    assert detached.tag == "footer" and detached.text == "ISSN 0974-0635; Int. J. Artif. Intell. www.example.org/journal"
    assert detached.bbox == (175, 659, 329, 677)


def test_short_last_line_of_a_paragraph_is_not_treated_as_a_footer():
    text = "A paragraph that ends near the bottom of the page with a short final line of text here."
    page = PageIR(1, 504.0, 720.0, [Block(tag="p", kind="body", source="ocr", text=text, source_reference={})])
    lines = [line("A paragraph that ends near the bottom of the page with a short", 60, 640, 441, 649),
             line("final line of text here.", 60, 654, 180, 663)]
    assert ocr_geometry.split_page_furniture(page, lines, {0: (0, 2)}) == 0
    assert len(page.blocks) == 1


def test_comparison_ignores_cosmetic_differences_only():
    assert normalise("small - world networks , (Yuan et al. , 2021)") == normalise("small-world networks, (Yuan et al., 2021)")
    assert normalise("𝑋∗(𝑡)") == normalise("X*(t)")
    assert normalise("Population size: 200") != normalise("Population size: 150")


def test_issn_checksum():
    assert issn_valid("0974", "0635") and not issn_valid("0974", "0636")


def test_caption_number_absent_from_the_page_does_not_break_caption_matching():
    from layout.reconstruct import _sequence_visual_target

    blocks = [Block(tag="p", text="Figure 1: first", bbox=(60, 100, 300, 110)),
              Block(tag="p", text="Figure 2: second", bbox=(60, 300, 300, 310)),
              Block(tag="figure", bbox=(60, 20, 300, 90)), Block(tag="figure", bbox=(60, 220, 300, 290))]
    assert _sequence_visual_target("Figure 7: elsewhere", False, blocks, []) is None


def test_batch_reports_a_failed_extraction_instead_of_crashing(tmp_path):
    import pytest
    from main import publish_batch_document

    with pytest.raises(ValueError, match="could not be read"):
        publish_batch_document(tmp_path / "doc.pdf", {"ok": False, "error": "The PDF could not be read."},
                               [], tmp_path, tmp_path, SimpleNamespace(), None)
