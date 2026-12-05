# Arabic PaddleOCR C7 verification

## Evaluation finding and root cause

The evaluation's C7 wording requires `arabic_PP-OCRv5_mobile_rec` to be explicitly paired with an installed mobile detector for offline CPU inference, and requires the Arabic dictionary to contain Latin letters, Arabic marks, and both Arabic numeral sets.

The route was partly present: `project/ocr/paddle.py` selected the Arabic v5 recognizer and passed explicit detector and recognizer model directories to PaddleOCR. The incomplete part was that readiness checked only `inference.yml`, so absent weights/configuration could still be reported as available and trigger library model resolution. The worker also did not return the actual detector, recognizer, device, versions, or offline policy. Source inspection alone therefore could not prove that this route executed.

## Implemented verification safeguards

- `models()` now names and enforces the Arabic pair `PP-OCRv5_mobile_det` + `arabic_PP-OCRv5_mobile_rec`.
- Readiness requires nonempty `inference.yml`, `inference.json`, and `inference.pdiparams` for each selected model. Arabic readiness also reads the configured recognizer's `PostProcess.character_dict` and checks required Arabic marks, all ASCII Latin letters, Arabic-Indic digits, and Extended Arabic-Indic digits.
- The isolated worker blocks non-loopback name resolution and socket connections before importing PaddleOCR, explicitly selects CPU, and only receives complete local model directories. Missing assets fail closed before worker startup; no OCR engine is silently substituted by this adapter.
- Worker startup returns the actual detector and recognizer names/paths, active device, CUDA build flag, package versions, and network policy. The recognition result and execution record retain this provenance.

## Installed runtime and dictionary

Verified in the application `.venv` on 2026-12-05:

| Component | Verified value |
|---|---|
| PaddleOCR / PaddlePaddle / PaddleX | 3.7.0 / 3.3.1 / 3.7.2 |
| Device | `cpu`; CUDA build flag false |
| Detector | `.venv/ocr-models/PP-OCRv5_mobile_det` |
| Recognizer | `.venv/ocr-models/arabic_PP-OCRv5_mobile_rec` |
| Model assets | All three nonempty inference files present in both folders |
| Arabic dictionary | 716 unique characters; 138 Arabic letters, 45 Arabic marks, 52 Latin letters, 10 Arabic-Indic digits, 10 Extended Arabic-Indic digits |

The model artifacts were inspected in place; no packages or weights were installed or replaced for this work.

## Actual CPU/offline inference

`project/arabic_paddle_c7_check.py` is the reproducible one-page verifier. It accepts a read-only source PDF and selected one-based pages, runs the real application adapter in its worker, records text, boxes, elapsed load/inference time and execution provenance, and writes overlays/evidence only to the chosen output directory. It can re-score an existing run without repeating inference. `--pipeline PAGE` additionally makes a raster copy of one page under the evidence directory and exercises extraction, XML and page-faithful PPTX generation without writing beside the source.

Actual runs used selected pages only; the source PDFs were not modified:

| Source page | Content | Model execution | Source-grounded result |
|---|---|---|---|
| `20190016080822.pdf`, p. 3 | Mixed Arabic and English, technical references, numbers | Arabic recognizer + mobile detector, CPU; 3.39 s worker load, 19.80 s inference; observed worker RSS 508 MB | 87/93 text lines matched at bbox IoU ≥ 0.25; mean matched IoU 0.836; line-aligned CER 17.71%, WER 25.52%; RTL geometry-order concordance 78.43% |
| `20190016080822.pdf`, p. 4 | Arabic-dominant text with Latin terms | Same pair, CPU; reused worker, 18.94 s inference; observed worker RSS 515 MB | 84/84 source lines matched; mean matched IoU 0.886; line-aligned CER 17.71%, WER 31.60%; RTL geometry-order concordance 74.27% |
| `PL202611161.pdf`, p. 1 | Arabic legal gazette, Arabic-Indic numerals, complex two-column layout | Same pair, CPU; 3.27 s worker load, 26.42 s inference; observed worker RSS 581 MB | 103/104 text lines matched; mean matched IoU 0.842. The PDF's embedded text mapping is damaged, so CER/WER were omitted rather than scored against corrupt reference text. |

Text CER/WER use NFC-normalized strings, one-to-one greedy geometry matching at bbox IoU ≥ 0.25, and count unmatched lines as deletions/insertions. The reference is the source PDF's embedded text only when its Unicode health check passes; this is not a human-annotated gold set or an official competition score. The geometry-order statistic compares matched line positions after the application's RTL `xy_cut`; it is not a semantic accuracy score.

A targeted DPI check on page 4 at 400 DPI changed CER from 17.7083% to 17.6575% (0.05 percentage points better), changed WER from 31.5961% to 32.2476% (worse), and increased inference from 18.94 s to 36.42 s. This is not a useful aggregate improvement; the existing 300 DPI default remains.

## Downstream smoke evidence

The verifier rasterized only page 3 to an isolated evidence fixture and ran the application extraction path with PaddleOCR selected. The resulting XML was well formed and valid against the local Engineering `brief.xsd`, contained Arabic Unicode, and marked the page `dir="rtl"`. A one-slide PPTX was generated from that extraction; its notes retained Arabic text, and all 26 Arabic note paragraphs had DrawingML RTL set. This demonstrates serialization and presentation-note direction preservation for the OCR result, not repair accuracy against a supplied original PPTX.

Evidence (ignored local artifacts, not source/package inputs):

- `artifacts/verification/c7/c7-actual-verified/report.json` — source-matched scores and execution records confirming PaddleOCR ran.
- `artifacts/verification/c7/c7-final-evidence/report.json` — actual XML/PPTX pipeline result and source-matched scores.
- `artifacts/verification/c7/source-pages-20190016080822/overlays/` — visual overlays for mixed and Arabic-dominant pages.
- `artifacts/verification/c7/legal-page-PL202611161/overlays/page-0001.png` — legal-page layout overlay.
- `artifacts/verification/c7/c7-final-evidence/downstream-pipeline/output/` — actual isolated XML and PPTX artifacts.

## Regression checks and limitations

The focused Arabic/model configuration, dictionary coverage, missing-file rejection, Unicode/RTL parsing, XML round-trip, PPTX notes direction, offline guard, and Arabic routing tests passed: 29 tests. A broader selected cross-language run passed 54 tests and had one failure: `test_glm_page_flows_through_ir_and_xml` expected its mocked GLM result to finish without fallback, but the running router reached its Paddle fallback. That route expectation needs separate isolation/root-cause review; it was not caused by a C7 code path change. Accuracy on these source pages remains below high-stakes acceptance levels, especially WER and reading-order concordance. Legal-page CER/WER could not be scored because the native text layer is damaged. Additional manually transcribed gold samples and review of OCR/layout ordering are still needed before claiming a broad Arabic accuracy gain. The live service was not restarted or changed, and no document was submitted for production processing.
