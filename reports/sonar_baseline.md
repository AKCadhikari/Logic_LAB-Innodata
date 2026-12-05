# SonarQube baseline

Measured on `fix/phase1-evaluation-feedback`, commit `44aea952` before quality changes.

## Existing tests

`python -m pytest -q project/tests` completed with **418 passed, 4 failed, 2 skipped** in 268 seconds. The failures are `test_glm_page_flows_through_ir_and_xml`, two tests in `test_ocr_geometry.py`, and `test_paired_job_reuses_inputs_after_review_and_exports_one_valid_zip`. Running pytest from the repository root also collected generated artifacts and encountered an inaccessible runtime directory. Test commands should target `project/tests`.

## Static analysis

Ruff 0.17.6 scanned production Python with `ruff check project --exclude project/tests --select E,F,B,C90,SIM,S,PL --output-format json`. It reported **6,718 findings**. Rule-family counts are E 5,192, PL 1,131, C90 162, S 110, B 96, and F 27. These are Ruff counts, not SonarQube issues or severity classifications. E501 line length accounts for 5,041 findings. SonarQube bug, vulnerability, code smell, hotspot, and severity counts are **unavailable** until an actual scan runs.

The files with the most Ruff findings are `powerpoint/amend.py` (494), `ui/workspace.py` (455), `agents/orchestrator.py` (333), `ocr/router.py` (316), and `ui/workspace_routes.py` (237).

Ruff C901 measures McCabe complexity rather than Sonar cognitive complexity. Its highest functions are `_extract_pdf` in `agents/orchestrator.py` (119), `recognise` in `ocr/router.py` (94), `_repair_presentation` in `powerpoint/amend.py` (91), `validation_report` in `quality/source_validation.py` (65), and `sample_xml` in `xml_engine/sample.py` (62). Sonar S3776 values remain unmeasured.

No SonarQube server, `sonar-scanner`, or project settings were present locally. Pylint, Bandit, and Mypy installation did not complete during the baseline. Radon was added later and found 1,072 functions or methods, including 53 grade F, 39 grade E, and 71 grade D. Radon measured maintainability grades A for 87 files, B for 16, and C for 21. These are not Sonar ratings.

Coverage was measured after the XML changes because `pytest-cov` was unavailable at the initial baseline. The full suite reported 419 passed, 4 failed, and 2 skipped. Production Python line coverage, excluding test files, was **71%** (15,964 of 22,405 statements). Duplication remains unmeasured. Ratings A and Quality Gate PASSED cannot be verified locally without an actual SonarQube scan and its quality profile.
