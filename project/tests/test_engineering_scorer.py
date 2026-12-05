from quality.engineering_scorer import compare


def test_identical_source_xml_scores_full_estimated_mark():
    xml = b'''<document><body><section kind="body"><p page="1" kind="body" x0="10" y0="10" x1="90" y1="30">A <strong>bold</strong> line.</p></section></body></document>'''
    result = compare(xml, xml)
    assert result["estimated_mark_out_of_30"] == 30.0
    assert result["axis_scores"] == {
        "text_fidelity": 1.0,
        "classification": 1.0,
        "inline_markup": 1.0,
        "structure": 1.0,
        "tag": 1.0,
        "coverage": 1.0,
    }


def test_published_bbox_iou_gate_controls_alignment():
    gold = b'<document><p page="1" x0="0" y0="0" x1="10" y1="10">same</p></document>'
    predicted = b'<document><p page="1" x0="20" y0="20" x1="30" y1="30">same</p></document>'
    result = compare(predicted, gold)
    assert result["aligned_elements"] == 0
    assert result["axis_scores"]["coverage"] == 0.0


def test_text_gate_and_simplified_gold_reweights_axes():
    gold = b'<document><p page="1" x0="0" y0="0" x1="10" y1="10">original sentence</p></document>'
    wrong = b'<document><p page="1" x0="0" y0="0" x1="10" y1="10">unrelated content</p></document>'
    result = compare(wrong, gold)
    assert result["aligned_elements"] == 0
    assert "classification" not in result["weights"]
    assert sum(result["weights"].values()) == 1.0


def test_empty_alt_text_image_aligns_on_geometry():
    gold = b'''<document><img page="1" kind="figure" x0="0" y0="0" x1="10" y1="10"/>
            </document>'''
    predicted = b'''<document><img page="1" kind="figure" x0="0" y0="0" x1="10" y1="10" alt="diagram"/>
                 </document>'''
    result = compare(predicted, gold)
    assert result["aligned_elements"] == 1
    assert result["axis_scores"]["coverage"] == 1.0
