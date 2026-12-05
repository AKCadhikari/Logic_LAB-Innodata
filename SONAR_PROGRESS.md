# SonarQube progress

Branch `fix/phase1-evaluation-feedback`. Do not merge into `main`.

## Completed

- Measured the baseline with the existing test suite and Ruff. See `reports/sonar_baseline.md`.
- Hardened XML parsing in evaluation, verification, comparison, and execution reporting. Added an external entity regression test.
- Added initial SonarQube project configuration.
- Added local quality instructions, CI and pre-commit checks, and pytest discovery settings.
- Measured production coverage at 71% after the XML change. The four baseline test failures remained.
- Fixed an OCR router use-before-assignment error detected by Ruff.
- Updated two OCR geometry assertions for the existing footer diagnostic. Final suite result is 421 passed, 2 failed, 2 skipped. Combined line and branch coverage is 69%.

## Next

- Obtain a SonarQube server, scanner, and the engineering quality profile. Run the actual scan and record findings by severity and rating.
- Continue security review of archive handling, upload paths, subprocesses, and secrets.
- Investigate the two remaining existing test failures without silently changing OCR or export behavior. Refactor complex functions with before/after output checks.
- Raise combined coverage from 69% to at least 80% with focused tests. Measure duplication.
- Make the new CI and pre-commit checks green after resolving the baseline findings and agreeing on the gate.
