# Code quality checks

Run checks from the repository root using Python 3.11 and the project's `.venv`.

```powershell
.\.venv\Scripts\python.exe -m pytest -q project/tests --cov=project --cov-report=xml:coverage.xml --cov-fail-under=80 --junitxml=sonar-pytest.xml
.\.venv\Scripts\ruff.exe check project --exclude project/tests --select E,F,B,C90,SIM,S,PL
.\.venv\Scripts\python.exe -m pylint project
.\.venv\Scripts\python.exe -m bandit -r project -x project/tests
.\.venv\Scripts\python.exe -m mypy project
sonar-scanner
```

The target is a passing engineering Quality Gate and A ratings for reliability, security, and maintainability on overall and new code. The requested thresholds are at least 80% coverage, at most 3% duplication, and at most 5% technical debt. SonarQube determines ratings and hotspot status, so local Ruff results are only an approximation. Run pytest against `project/tests` to avoid collecting generated runtime artifacts.

The current measured baseline and outstanding blockers are in `reports/sonar_baseline.md` and `SONAR_PROGRESS.md`. Confirm the server URL, project key, quality profile, custom rules, and accepted generated asset exclusions with the engineering team before treating a local result as the official gate.
