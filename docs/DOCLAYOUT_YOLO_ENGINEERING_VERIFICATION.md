# DocLayout-YOLO integration verification — Engineering C3

## Finding and corrections

The evaluation note does not identify which rubric subpart caused its partial score. Code inspection found three material evidence and correctness gaps in the implementation:

1. The worker returned detections and the rendered image shape, but it did not name its coordinate space. The caller therefore could not reject boxes left in resized or letterbox-network coordinates.
2. The conversion inferred the pixel scale from the rounded raster width and height and did not retain the pixmap origin or source CropBox bounds. The existing derotation worked for ordinary pages, but the actual render transform and offset-page behavior were implicit and untested.
3. The initial extraction and saved-layout refresh paths labeled a page `DocLayout-YOLO` based on YOLO status alone. A zero-box completion could therefore be labeled as YOLO-supplied layout, including when Docling had supplied the usable saved layout.

The worker now reports its Python executable, imported Torch and Ultralytics locations and versions, original rendered-image shape, explicit `rendered_image_pixels` coordinate space, model inference time, and total `predict()` time. The caller validates the page, shape, and coordinate space before mapping any box. Ultralytics' vendored detection predictor applies `ops.scale_boxes(..., orig_img.shape)` before constructing the result, so `result.boxes.xyxy` is in the original rendered-image pixel space after its internal resize/letterbox preprocessing.

`render()` now retains the exact render scale, pixmap origin, displayed page dimensions, and unrotated CropBox dimensions. Conversion divides by that scale, accounts for the pixel origin, clips the raster's rounded edge to the displayed page, and applies PyMuPDF's derotation matrix. `bbox` is in unrotated, top-left, CropBox-local PDF points—the same coordinate space used by this pipeline's PyMuPDF text, image, and table geometry. `display_bbox` remains in the rotated displayed-page point space for the viewer. MediaBox offsets are already normalized by PyMuPDF's page coordinate transform; applying its PDF-space transformation again would shift boxes away from native extraction geometry.

The page provenance now distinguishes the effective layout provider from YOLO execution in both extraction and saved-layout refresh. When zero YOLO regions are followed by a successful Docling enrichment, `engine` is `Docling`, `inference_engine` remains `DocLayout-YOLO`, and `inference_regions` is `0`. Failed YOLO inference remains visible as `inference_status: failed`, even if Docling can recover layout. An empty successful inference without a usable fallback is labeled `reconstruction`, not a detected YOLO layout. Refresh preserves an existing Docling-derived IR and does not claim that a later zero-box YOLO pass produced it.

## Runtime and dependency evidence

The actual worker started and inferred with:

| Item | Verified value |
| --- | --- |
| Python | `.venv-doclayout\Scripts\python.exe`, Python 3.11.9 |
| Device | CPU |
| PyTorch | 2.6.0+cpu from `.venv-doclayout\Lib\site-packages\torch` |
| Ultralytics | 8.3.63 imported from `third_party\DocLayout-YOLO-release-v2\ultralytics` |
| Checkpoint | `models\layout\universal\DocLayout-YOLO-universal.pt`, 119,638,270 bytes |
| Checkpoint SHA-256 | `5fc093f0b75c9dff30d78d87530dccaae21e64ad91f6b1091da2b9551062cf37` |
| Dependency check | `.venv-doclayout\Scripts\python.exe -m pip check` — no broken requirements |

Ultralytics is imported from the configured, vendored DocLayout-YOLO repository added to the worker's `sys.path`; it is not installed as a separate wheel in this environment. The model, CPU device and local checkpoint were verified by actual subprocess inference. No model or dependency was reinstalled. The worker retains its offline/no-autoinstall settings and uses the existing single CPU detector lifecycle.

## Actual inference and independent geometry checks

The reproducible evidence utility ran the actual worker on selected pages from three existing PDFs, read-only. It rendered and inferred only those pages; it did not submit them to the live application or alter Phase 1/2 data.

| Source page | Rotation | Render shape | Returned regions | Class counts | Model inference / total predict |
| --- | ---: | ---: | ---: | --- | ---: |
| `20190016080822.pdf`, p. 2 | 0° | 1024 × 793 | 3 | image 1, text 2 | 831.08 ms / 3013.85 ms |
| `PL202611164.pdf`, p. 1 | 270° | 1024 × 725 | 19 | text 16, title 2, list 1 | 868.39 ms / 3038.68 ms |
| `PL202611162.pdf`, p. 2 | 0° | 1024 × 802 | 11 | title 1, text 6, image 1, footer 2, list 1 | 809.33 ms / 2955.34 ms |

The measured inference time is Ultralytics' model-stage time. `predict()` time includes preprocessing, inference, and postprocessing; model initialization is additional. On the 270° page, the mapped YOLO text/title/list boxes were independently compared with PyMuPDF's native text-block boxes: 16 of 19 had a best-match IoU of at least 0.25. This is a geometry sanity check, not an official detection score; text blocks and detector regions do not always have one-to-one boundaries.

For the page-2 embedded figure, the YOLO image box had IoU **0.9795** against the independently extracted source-image rectangle from `Page.get_image_info()`. The comparison overlay is at `artifacts/verification/doclayout-c3/reproducible-run/figure-page/alignment-overlay.png`; the three inference JSON files and page overlays are under the sibling `figure-page`, `rotated-page`, and `scanned-page` folders. The JSON records the input PDF hash, runtime paths, checkpoint hash, dimensions, timings, classes, and mapped boxes.

## Coordinate tests and application consumption

`project/tests/test_doclayout_coordinates.py` covers all four rotations, portrait and landscape dimensions, non-zero MediaBox and CropBox offsets, and three render sizes (320, 1024, and 1555 pixels). The expected source boxes round-trip through render pixels and display rotation to CropBox-local points with an absolute tolerance of **0.02 points**. The tests also reject wrong worker shape/coordinate-space responses, verify effective-engine attribution for YOLO/Docling/reconstruction, and pass mapped boxes through text association, table clipping, and equation crop geometry.

The application pipeline was exercised in an isolated one-page workspace using a copy of source page 2. It ran the real worker, associated layout regions downstream, and emitted XML. Execution audit evidence recorded one DocLayout request, one response, zero failures, `executed: true`, `USED_DOWNSTREAM`, and four matched downstream regions. The resulting figure `data-bbox` (`86.3,91.5,543.7,421.9`) came from the mapped YOLO region. XML was well formed and passed the configured local XSD with zero issues. Table clipping, equation crop, and text-association consumers are also covered using mapped output from the same coordinate conversion. The isolated result and audit files are under `artifacts/verification/doclayout-c3/application_consumption/`.

Focused verification command, run from `project/`:

```powershell
..\.venv\Scripts\python.exe -m pytest -q tests/test_doclayout_coordinates.py tests/test_layout_fidelity.py tests/test_equations.py tests/test_strict_xml.py tests/test_numeric_conflicts.py tests/test_workspace.py::test_upload_review_export_compare_and_sync
```

Result: **75 passed in 25.40 seconds**. This includes saved-layout refresh provenance cases. The workspace integration test also verified the model execution audit was marked `USED_DOWNSTREAM` by the application. No production service restart or historical document processing was performed.

For a fresh isolated inference and overlay, run from the repository root with a new/empty output directory:

```powershell
.venv\Scripts\python.exe project\tests\doclayout_c3_inference.py `
  --pdf phase-1\input\20190016080822\20190016080822.pdf `
  --pages 2 `
  --output artifacts\verification\doclayout-c3\my-run
```

## Scope and remaining limits

The evidence proves that the configured local worker performs real CPU inference, maps its detections across the tested rotations and page offsets, and feeds mapped regions into the application pipeline. It does not establish official competition accuracy or exhaustive detection precision/recall across all languages and document types. The overlays and JSON evidence are local verification artifacts under the Git-ignored `artifacts/` directory; the source changes and reproducible utility are tracked separately. The live service was not restarted, so these source fixes require the normal authorized application restart to become active in that process.
