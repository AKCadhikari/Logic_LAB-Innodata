from __future__ import annotations

from pathlib import Path

import pymupdf
import socket
import yaml
from lxml import etree
from pptx import Presentation
from pptx.oxml.ns import qn

from config.settings import Settings
from layout.model import Block, DocIR, Line, PageIR
from ocr import paddle
from ocr.paddle import ARABIC_DETECTOR, ARABIC_MARKS, ARABIC_RECOGNIZER
from powerpoint.language import plain_text, shape_paragraph
from xml_engine.serializer import to_xml


def _model(folder: Path, *, characters=()):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "inference.yml").write_text(
        yaml.safe_dump({"PostProcess": {"character_dict": list(characters)}}, allow_unicode=True),
        encoding="utf-8")
    (folder / "inference.json").write_text("{}", encoding="utf-8")
    (folder / "inference.pdiparams").write_bytes(b"weights")


def _arabic_dictionary_characters():
    return (
        [chr(code) for code in (*range(65, 91), *range(97, 123))]
        + list("0123456789")
        + [chr(code) for code in range(0x0660, 0x066a)]
        + [chr(code) for code in range(0x06f0, 0x06fa)]
        + [chr(code) for code in range(0x0600, 0x0700)]
    )


def test_arabic_route_explicitly_pairs_the_installed_mobile_models(tmp_path, monkeypatch):
    monkeypatch.setattr(paddle.sys, "prefix", str(tmp_path))
    detector, recogniser = paddle.models(Settings(), "ar")

    assert detector == tmp_path / "ocr-models" / ARABIC_DETECTOR
    assert recogniser == tmp_path / "ocr-models" / ARABIC_RECOGNIZER


def test_readiness_requires_complete_local_assets_and_arabic_dictionary(tmp_path, monkeypatch):
    monkeypatch.setattr(paddle.sys, "prefix", str(tmp_path))
    monkeypatch.setattr(paddle.importlib.util, "find_spec", lambda _: object())
    monkeypatch.setattr(paddle, "version", lambda package: {
        "paddleocr": "3.7.0", "paddlepaddle": "3.3.1", "paddlex": "3.7.2"}[package])
    detector, recogniser = paddle.models(Settings(), "ar")
    _model(detector)
    _model(recogniser, characters=_arabic_dictionary_characters())

    status = paddle.readiness(Settings(), "ar")
    assert status["ready"] and status["model_available"]
    assert status["detector"] == ARABIC_DETECTOR
    assert status["recogniser"] == ARABIC_RECOGNIZER
    assert status["dictionary"]["latin_letter_count"] == 52
    assert status["dictionary"]["arabic_indic_digit_count"] == 10
    assert status["dictionary"]["eastern_arabic_digit_count"] == 10
    assert status["dictionary"]["arabic_mark_count"] > 0

    (recogniser / "inference.pdiparams").unlink()
    incomplete = paddle.readiness(Settings(), "ar")
    assert not incomplete["ready"] and not incomplete["model_available"]
    assert "inference.pdiparams" in incomplete["reason"]


def test_arabic_dictionary_rejects_missing_mark_or_digit_system(tmp_path):
    model = tmp_path / ARABIC_RECOGNIZER
    chars = set(_arabic_dictionary_characters()) - {ARABIC_MARKS[0], chr(0x06f5)}
    _model(model, characters=chars)

    status = paddle.arabic_dictionary(model)
    assert not status["available"]
    assert status["required_arabic_marks_missing"] == [f"U+{ord(ARABIC_MARKS[0]):04X}"]
    assert status["eastern_arabic_digit_count"] == 9


def test_arabic_and_mixed_text_parse_preserves_unicode_order_and_pdf_points():
    arabic = "\u0645\u0644\u0641 \u0642\u0627\u0646\u0648\u0646\u064a API 42 \u0661\u0662\u0663 123\u060c \u0645\u064f\u0631\u0627\u062c\u064e\u0639\u0629"
    parsed = paddle.parse(1, [[arabic], [0.97], [[[20, 24], [420, 24], [420, 64], [20, 64]]]],
                          144, ARABIC_RECOGNIZER)

    assert parsed.text() == arabic
    assert parsed.lines[0].rtl
    assert parsed.lines[0].bbox == (10.0, 12.0, 210.0, 32.0)
    assert parsed.raw["regions"][0]["text"] == arabic


def test_arabic_unicode_and_rtl_survive_xml_and_powerpoint_paragraphs(tmp_path):
    text = "\u0642\u0631\u0627\u0631 42 API \u0661\u0662\u0663 \u0645\u0631\u0627\u062c\u0639\u0629"
    document = DocIR("fixture", "fixture.pdf", pages=[PageIR(1, 600, 800, [
        Block("p", text, bbox=(40, 60, 520, 90), language={"base_direction": "rtl", "script": "arab"})
    ])])
    xml = etree.fromstring(to_xml(document, Settings(schema_profile="brief")))
    paragraph = xml.find(".//p")
    assert paragraph is not None and paragraph.get("dir") == "rtl"
    assert "".join(paragraph.itertext()) == text

    presentation = Presentation()
    paragraph = presentation.slides.add_slide(presentation.slide_layouts[6]).shapes.add_textbox(
        0, 0, 3000000, 400000).text_frame.paragraphs[0]
    run = paragraph.add_run()
    run.text = text
    shape_paragraph(paragraph._p)
    saved = tmp_path / "arabic-rtl.pptx"
    presentation.save(saved)
    check = Presentation(saved)
    actual = check.slides[0].shapes[0].text_frame.paragraphs[0]
    assert plain_text(actual._p) == text
    props = actual._p.find(qn("a:pPr"))
    assert props is not None and props.get("rtl") == "1"


def test_offline_network_policy_blocks_external_hosts_but_model_files_stay_local():
    import multiprocessing
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    process = context.Process(target=_offline_probe, args=(child,))
    process.start()
    child.close()
    assert parent.poll(15)
    result = parent.recv()
    process.join(5)
    assert process.exitcode == 0
    assert result == {"external_blocked": True, "local_resolution": True}


def _offline_probe(connection):
    try:
        paddle._deny_external_network()
        blocked = False
        try:
            socket.getaddrinfo("model-download.example", 443)
        except OSError:
            blocked = True
        local = bool(socket.getaddrinfo("localhost", 8765))
        connection.send({"external_blocked": blocked, "local_resolution": local})
    finally:
        connection.close()
