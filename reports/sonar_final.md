# Code quality status after this pass

Branch `fix/phase1-evaluation-feedback`. The official SonarQube Quality Gate and ratings remain unverified because no server, scanner, or engineering quality profile was available.

| Measure | Baseline | Current |
| --- | ---: | ---: |
| Ruff production findings | 6,718 | 6,721 |
| Ruff F findings | 27 | 23 |
| Ruff C901 functions | 162 | 162 |
| Production Python line coverage | unmeasured at baseline | 71.24% |
| Combined line and branch coverage | unmeasured at baseline | 69% |
| Full test suite | 418 passed, 4 failed, 2 skipped | 421 passed, 2 failed, 2 skipped |
| Duplication | unmeasured | unmeasured |
| Sonar bugs, vulnerabilities, code smells by severity | unavailable | unavailable |
| Sonar hotspot review | unavailable | unavailable |
| Sonar reliability, security, maintainability ratings | unavailable | unavailable |

The total Ruff count rose because the XML parser arguments added long lines. The definite OCR use-before-assignment finding F823 was fixed. XML reads in evaluation, comparison, verification, and execution reporting now use parsers that disable entity resolution and network access. A new regression test checks that external entities cannot read a local file. Two geometry tests now assert the existing `detached_footers` diagnostic. The final full suite ran from the repository root using `pytest.ini`.

The remaining failures are `test_glm_page_flows_through_ir_and_xml` and `test_paired_job_reuses_inputs_after_review_and_exports_one_valid_zip`. Both failed before this pass. The first expects accepted GLM output to bypass Paddle fallback. The second expects a downloadable review archive to carry `draft_output=True`. Resolving either may change current behavior, so this pass leaves their production paths unchanged.

The 80% coverage goal is roughly 11 percentage points above the measured combined coverage. The CI and pre-commit checks currently expose existing failures and are expected to fail until the baseline test, coverage, and static analysis issues are resolved. No severity or A rating is inferred from Ruff or Radon.

## Engineering team confirmations

- Official SonarQube server or SonarCloud project and credentials.
- Actual project key, quality profile, custom rules, and overall versus new-code gate conditions.
- Approved analysis exclusions for generated static assets and any other generated files.
- The required duplication measure and security hotspot review workflow.
