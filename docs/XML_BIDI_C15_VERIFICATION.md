# C15 XML Serialization and Bidirectional Rendering Verification

## Finding and cause

The evaluated output path did not preserve all mixed-script content reliably. XML pretty printing inserted indentation text into mixed-content elements, so the parsed logical text could differ from the extracted text. Native table direction was also inferred from limited cell evidence, and the browser preview did not consistently isolate mixed-direction text or place native RTL columns in visual order. A downstream validation handoff also treated a review count as a list and could fail before final export.

## Implemented changes

- `project/xml_engine/serializer.py` emits compact UTF-8 XML, preserving exact mixed-content text; computes table direction from the full grid; retains geometric cell positions, supported spans, cell coordinates, and inline styling; and orders native RTL cells for the target schema's visual grid without reversing their text.
- `project/utils/textutil.py` provides a full-grid strong-character direction decision, ignoring numeric-only cells and using page direction only when the table itself is ambiguous.
- `project/layout/native.py` preserves native inline runs only when source text and cell text align exactly.
- `project/ui/static/bidi-preview.js`, `workspace.js`, `index.html`, and `workspace.css` render semantic text, tables, and mixed-direction runs with browser bidi isolation. Text is escaped before DOM insertion.
- `project/powerpoint/amend.py` and `package.py` preserve logical Unicode while marking corrected RTL paragraphs in OOXML.
- `project/quality/source_validation.py` now reads the review count from the amendment record shape rather than interpreting that count as a collection.

## Verification evidence

The focused regression command below passed in the repository Python environment:

```powershell
.venv\Scripts\python.exe -B -m pytest -p no:cacheprovider project/tests/test_xml_bidi_c15.py project/tests/test_bidi_preview.py project/tests/test_serializer.py project/tests/test_strict_xml.py project/tests/test_arabic_ocr.py project/tests/test_grounded_pptx.py -q
```

Result: **36 passed** (3.56 seconds) at the latest focused run. The browser test executes the application renderer and stylesheet in installed Edge/Chromium. Its actual-pipeline mode also rendered extracted Arabic page IR and checked the sequence of logical strings against the source IR.

An isolated PDF-to-native-table/XML/PPTX export completed under `artifacts/verification/c15/pipeline-c9968006/`. XML passed the brief profile XSD. A source presentation's incorrect numeric cell was corrected against the PDF; output XML and PPTX were physically written and hashed. The acceptance evidence is `artifacts/verification/c15/pipeline-c9968006/c15-downstream-evidence.json`.

An actual Arabic PaddleOCR page was passed through the current IR/XML/PPTX path. The recorded evidence is `artifacts/verification/c15/arabic-downstream-latest/report.json`; the XML retained Arabic Unicode and passed its configured XSD profile, and all 26 Arabic PPTX notes paragraphs had RTL OOXML direction enabled. The resulting IR was also rendered by the browser integration test.

Browser screenshots from the extracted Arabic pipeline are:

- `artifacts/verification/c15/browser-arabic-pipeline-before.png`
- `artifacts/verification/c15/browser-arabic-pipeline-after.png`

## Limits of this evidence

This verifies serialization, direction metadata, browser rendering and the stated isolated exports. It is not an official Engineering score and does not establish an accuracy percentage. The native table export fixture is LTR. Arabic table direction and schema serialization are covered by full-grid IR regression cases; a generated Arabic PDF fixture was not used as native text evidence because its shaped glyph stream correctly triggers existing source-review safeguards. The Arabic scan path verified here is OCR-to-IR-to-XML-to-PPTX, not correction of an authored Engineering presentation. No official C15 scoring key was available in this run.
