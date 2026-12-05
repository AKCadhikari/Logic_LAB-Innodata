"""Safe Phase 2 destination publishing and local-folder intake."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import tempfile
from time import monotonic, sleep
from typing import Callable
from uuid import uuid4

from reporting.exports import output_stem
from xml_engine.assets import inspect_assets, relative_path

LOCAL_PHASE2_OWNER = "__docusync_phase2_folder__"
MAX_PUBLICATION_RETRIES = 6
_SAFE_DOCUMENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}\Z")
_IGNORED_INPUT_NAMES = {".ds_store", "desktop.ini", "thumbs.db", "ehthumbs.db"}
_IGNORED_INPUT_SUFFIXES = (".tmp", ".temp", ".part", ".partial", ".crdownload", ".download", ".swp")
_WINDOWS_HIDDEN_SYSTEM_TEMP = 0x2 | 0x4 | 0x100


def safe_document_id(value: str) -> bool:
    return bool(_SAFE_DOCUMENT_ID.fullmatch(value) and not PureWindowsPath(value).is_reserved())


def phase2_pair_key(pdf_sha256: str, pptx_sha256: str) -> str:
    """Stable, phase-scoped identity for an unchanged PDF/PPTX pair."""
    return sha256(f"phase2\n{pdf_sha256}\n{pptx_sha256}".encode()).hexdigest()


def phase2_pdf_key(pdf_sha256: str) -> str:
    """Stable identity for a Phase 2 PDF-only upload."""
    return sha256(f"phase2-pdf\n{pdf_sha256}".encode()).hexdigest()


def safe_file_name(value: str) -> bool:
    return bool(value and PureWindowsPath(value).name == value and relative_path(value))


def ignored_input_file(path: Path) -> bool:
    """Exclude filesystem metadata and files that are still being staged."""
    name = path.name.casefold()
    if (name.startswith(("._", "~$", ".")) or name in _IGNORED_INPUT_NAMES
            or name.endswith(_IGNORED_INPUT_SUFFIXES)):
        return True
    try:
        attributes = getattr(path.stat(follow_symlinks=False), "st_file_attributes", 0)
    except OSError:
        return False
    return bool(attributes & _WINDOWS_HIDDEN_SYSTEM_TEMP)


def input_file_problem(path: Path, kind: str) -> str | None:
    """Check a Phase 2 candidate's real file header before parsing its contents."""
    label = "PDF" if kind == "pdf" else "PowerPoint"
    try:
        if not path.is_file() or path.is_symlink():
            return f"{label} '{path.name}' is missing or is not a regular file."
        if path.stat().st_size == 0:
            return f"{label} '{path.name}' is empty."
        with path.open("rb") as source:
            signature = source.read(8)
    except OSError as error:
        return f"{label} '{path.name}' cannot be read: {error}"
    if kind == "pdf" and not signature.startswith(b"%PDF-"):
        return f"PDF '{path.name}' does not have a valid %PDF- file signature."
    if kind == "pptx" and not (signature.startswith(b"PK\x03\x04")
                                or signature.startswith(b"PK\x05\x06")
                                or signature.startswith(b"PK\x07\x08")):
        return f"PowerPoint '{path.name}' does not have a valid ZIP/PPTX file signature."
    return None


def visible_input_files(folder: Path) -> list[Path]:
    """Return direct, non-system files that may be part of a submitted pair."""
    return [item for item in folder.iterdir()
            if item.is_file() and not item.is_symlink() and not ignored_input_file(item)]


@dataclass(frozen=True)
class DestinationConfig:
    output_path: Path | None
    images_path: Path | None
    sha256: str
    error: str = ""

    def snapshot(self) -> dict:
        return {
            "phase2_output_path": str(self.output_path) if self.output_path else "",
            "phase2_images_path": str(self.images_path) if self.images_path else "",
            "phase2_config_sha256": self.sha256,
            "phase2_config_error": self.error,
        }


def config_path(phase2_root: Path) -> Path:
    return phase2_root.resolve() / "config.json"


def phase2_directory_paths(phase2_root: Path) -> dict[str, Path]:
    root = Path(phase2_root).resolve()
    return {
        "input": root / "phase-2" / "input",
        "output": root / "phase-2" / "output",
        "images": root / "phase-2" / "Assets" / "phase-2-images",
    }


def ensure_phase2_directories(phase2_root: Path) -> dict[str, Path]:
    paths = phase2_directory_paths(phase2_root)
    for path in paths.values():
        path.mkdir(parents=True, exist_ok=True)
    return paths


def _beneath(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _validate_paths(output: Path, images: Path, root: Path) -> None:
    input_dir = (root / "phase-2" / "input").resolve()
    review_dir = (root / "accuracy-review").resolve()
    protected = [
        root / "phase-1",
        root / "project",
        root / "storage",
        root / "logs",
        root / "models",
        root / "third_party",
        root / ".git",
        root / ".venv",
        root / ".venv-doclayout",
        root / ".venv-docling",
        root / ".legacy-archive",
        root / ".legacy-partial",
        root / "artifacts" / "recovery-backups",
    ]
    for path in (output, images):
        lowered_parts = {part.casefold() for part in path.parts}
        if path == root.resolve():
            raise ValueError("Publishing is blocked at the application repository root.")
        if "pac-desk" in lowered_parts or "phase-1" in lowered_parts:
            raise ValueError(f"Publishing is blocked for protected destination: {path}")
        if _beneath(path, review_dir):
            raise ValueError("Internal accuracy-review storage cannot be used as a submission destination.")
        if _beneath(path, input_dir):
            raise ValueError("A Phase 2 output destination cannot be inside phase-2/input.")
        if any(_beneath(path, item.resolve()) for item in protected):
            raise ValueError(f"Publishing is blocked for protected application data: {path}")
    if (_beneath(output, images) or _beneath(images, output)):
        raise ValueError("The output and image destinations must be separate folders.")


def _probe_writable(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".docusync-write-check-", dir=path)
    os.close(fd)
    Path(name).unlink()


def load_config(phase2_root: Path, *, check_writable: bool = True) -> DestinationConfig:
    """Read and validate root config.json without changing existing outputs."""
    root = phase2_root.resolve()
    path = config_path(root)
    digest = ""
    try:
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            defaults = phase2_directory_paths(root)
            output, images = defaults["output"], defaults["images"]
            _validate_paths(output, images, root)
            if check_writable:
                _probe_writable(output)
                _probe_writable(images)
            return DestinationConfig(output, images, digest)
        digest = sha256(raw).hexdigest()
        data = json.loads(raw.decode("utf-8-sig"))
        if not isinstance(data, dict) or set(data) != {"output_path", "images_path"}:
            raise ValueError("config.json must contain only output_path and images_path.")
        values = []
        for key in ("output_path", "images_path"):
            value = data[key]
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"config.json needs a non-empty {key} path.")
            candidate = Path(value.strip()).expanduser()
            if not candidate.is_absolute():
                raise ValueError(f"The {key} path must be absolute.")
            values.append(candidate.resolve(strict=False))
        output, images = values
        _validate_paths(output, images, root)
        if check_writable:
            _probe_writable(output)
            _probe_writable(images)
        return DestinationConfig(output, images, digest)
    except (OSError, RuntimeError, TypeError, ValueError, json.JSONDecodeError) as error:
        return DestinationConfig(None, None, digest, str(error) or "Phase 2 destinations are unavailable.")


def _digest(path: Path) -> str:
    digest = sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _safe_target(root: Path, relative: str) -> Path:
    if not relative_path(relative):
        raise ValueError(f"Unsafe relative output path: {relative}")
    target = root.joinpath(*relative.split("/"))
    if not target.resolve(strict=False).is_relative_to(root.resolve()):
        raise ValueError(f"Output path escapes its destination: {relative}")
    return target


def _copy_new(source: Path, target: Path, digest: str) -> bool:
    """Create a target exclusively; existing identical files are left in place."""
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if target.is_file() and _digest(target) == digest:
            return False
        raise FileExistsError(f"A different file already exists at {target}")
    try:
        with source.open("rb") as src, target.open("xb") as dst:
            shutil.copyfileobj(src, dst, 1024 * 1024)
            dst.flush()
            os.fsync(dst.fileno())
        if _digest(target) != digest:
            raise OSError(f"A copied output failed its SHA-256 check: {target}")
        return True
    except Exception:
        target.unlink(missing_ok=True)
        raise


def _write_new(data: bytes, target: Path, digest: str) -> bool:
    """Create a byte payload exclusively and verify it before exposing the file."""
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if target.is_file() and _digest(target) == digest:
            return False
        raise FileExistsError(f"A different file already exists at {target}")
    try:
        with target.open("xb") as destination:
            destination.write(data)
            destination.flush()
            os.fsync(destination.fileno())
        if _digest(target) != digest:
            raise OSError(f"A copied output failed its SHA-256 check: {target}")
        return True
    except Exception:
        target.unlink(missing_ok=True)
        raise


def _replace_existing(source: Path | bytes, target: Path, digest: str) -> None:
    """Atomically replace a previously owned destination after its old bytes are archived."""
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.docusync-{uuid4().hex}.tmp")
    try:
        if isinstance(source, bytes):
            with temporary.open("xb") as destination:
                destination.write(source)
                destination.flush()
                os.fsync(destination.fileno())
        else:
            with source.open("rb") as src, temporary.open("xb") as destination:
                shutil.copyfileobj(src, destination, 1024 * 1024)
                destination.flush()
                os.fsync(destination.fileno())
        if _digest(temporary) != digest:
            raise OSError(f"A staged replacement failed its SHA-256 check: {target}")
        os.replace(temporary, target)
        if _digest(target) != digest:
            raise OSError(f"A replaced output failed its SHA-256 check: {target}")
    finally:
        temporary.unlink(missing_ok=True)


def _restore_backup(backup: Path, target: Path, digest: str) -> None:
    """Restore the pre-publication bytes atomically after a later bundle step fails."""
    _replace_existing(backup, target, digest)


def _archive_prior_delivery(phase2_root: Path, recovery_dir: Path, target: Path,
                            kind: str, digest: str) -> Path:
    """Preserve an old delivered file and a small provenance sidecar outside submissions."""
    review_root = accuracy_review_root(phase2_root)
    requested = Path(recovery_dir)
    requested = Path(os.path.abspath(requested))
    if not requested.is_relative_to(review_root):
        raise ValueError("Prior deliveries can only be archived under internal accuracy-review storage.")
    cursor = review_root
    for part in requested.relative_to(review_root).parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise ValueError("Prior-delivery recovery paths cannot contain symbolic links.")
    recovery_dir = requested.resolve(strict=False)
    if not recovery_dir.is_relative_to(review_root):
        raise ValueError("Prior-delivery recovery paths cannot escape internal accuracy-review storage.")
    recovery_dir.mkdir(parents=True, exist_ok=True)
    token = sha256(str(target.resolve()).casefold().encode("utf-8")).hexdigest()[:10]
    backup = recovery_dir / f"{kind}-{target.name}.{token}.{digest[:12]}.previous"
    _copy_new(target, backup, digest)
    sidecar = backup.with_name(backup.name + ".json")
    metadata = json.dumps({"original_path": str(target), "sha256": digest,
                           "preserved_before_recovery_publish": True},
                          indent=2, ensure_ascii=False) + "\n"
    if sidecar.exists():
        try:
            saved = json.loads(sidecar.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ValueError(f"Prior-delivery evidence sidecar is unreadable: {sidecar}") from error
        if saved != json.loads(metadata):
            raise FileExistsError(f"Prior-delivery evidence conflicts at {sidecar}")
    else:
        _write_new(metadata.encode("utf-8"), sidecar, sha256(metadata.encode("utf-8")).hexdigest())
    if _digest(backup) != digest:
        raise OSError(f"Prior-delivery recovery copy failed verification: {backup}")
    return backup


_BLOCKING_VALIDATION = {"recoverable_error", "critical_error", "validation_not_executed"}
_ALLOWED_VALIDATION = {"passed", "non_critical_warning", "not_applicable"}


def publication_blockers(report: dict) -> list[str]:
    """Return genuine publication blockers; explicitly classified warnings are not blocks."""
    outputs = report.get("outputs") or {}
    xml_item, deck_item = outputs.get("xml") or {}, outputs.get("pptx") or {}
    source = report.get("source_validation")
    if not isinstance(source, dict):
        blockers = []
        if report.get("eligible") is False:
            blockers.append("The saved export has no current source-validation evidence.")
        if report.get("review") or xml_item.get("draft"):
            blockers.append("The saved export is marked for review without severity-classified validation evidence.")
        return blockers

    blockers = []
    if report.get("status") not in {"completed", "completed_with_warnings"}:
        blockers.append(f"The saved export status is {report.get('status') or 'unknown'}.")
    if source.get("status") not in {"passed", "completed", "completed_with_warnings"}:
        blockers.append("Source validation has unresolved accuracy findings.")
    checks = source.get("checks")
    if not isinstance(checks, list) or not checks:
        blockers.append("The saved source-validation checks are unavailable.")
        checks = []
    for check in checks:
        status = check.get("status")
        if status in _BLOCKING_VALIDATION:
            blockers.append(f"Source validation has a {status.replace('_', ' ')} finding in {check.get('category') or 'an unknown category'}.")
        elif status not in _ALLOWED_VALIDATION:
            blockers.append("Source validation contains an unrecognized check status.")
    summary = source.get("summary") or {}
    for key in ("recoverable_errors", "critical_errors", "not_executed"):
        try:
            count = int(summary.get(key, 0))
        except (TypeError, ValueError):
            count = 1
        if count:
            blockers.append(f"Source validation reports {count} {key.replace('_', ' ')}.")

    review = report.get("review") or []
    if review:
        correction_warning = any(check.get("category") == "powerpoint_source_corrections"
                                 and check.get("status") == "non_critical_warning" for check in checks)
        presentation = report.get("presentation_validation") or {}
        structure = presentation.get("structure") or {}
        render = presentation.get("render") or {}
        presentation_verified = (structure.get("preserved") is True
                                 and not structure.get("unexpected_changes")
                                 and render.get("status") == "completed"
                                 and not render.get("visible_mismatches")
                                 and presentation.get("visible_write_back_failures") == 0)
        review_rows_classified = all(item.get("action") == "review"
                                     and item.get("validation_status") == "unresolved" for item in review)
        if not (correction_warning and presentation_verified and review_rows_classified):
            blockers.append("Unresolved PowerPoint corrections lack an explicit non-critical classification and clean visual/package validation.")

    if not xml_item.get("valid") or not deck_item.get("valid"):
        blockers.append("A validated XML and corrected PowerPoint pair is required.")
    if report.get("status") in {"partial", "manual_review_required", "failed"}:
        blockers.append("The saved export is incomplete or requires source review.")
    return list(dict.fromkeys(blockers))


def accuracy_review_required(report: dict) -> bool:
    """Whether accuracy findings must remain visible after structurally safe delivery."""
    if publication_blockers(report):
        return True
    if report.get("review"):
        return True
    source = report.get("source_validation") or {}
    if source.get("status") in {"needs_source_review", "manual_review_required"}:
        return True
    summary = source.get("summary") or {}
    for key in ("recoverable_errors", "critical_errors", "not_executed"):
        try:
            if int(summary.get(key, 0)) > 0:
                return True
        except (TypeError, ValueError):
            return True
    return False


def _validate_saved_pair(source_folder: Path, report: dict, xml_path: Path, deck_path: Path) -> dict:
    """Recheck stored bytes, schema, image links and PPTX package without rerunning AI."""
    outputs = report.get("outputs") or {}
    xml_item, deck_item = outputs.get("xml") or {}, outputs.get("pptx") or {}
    if xml_item.get("size_bytes") is not None and xml_path.stat().st_size != xml_item["size_bytes"]:
        raise ValueError("The saved XML changed after its recorded validation.")
    if deck_item.get("size_bytes") is not None and deck_path.stat().st_size != deck_item["size_bytes"]:
        raise ValueError("The saved PowerPoint changed after its recorded validation.")
    from lxml import etree

    xml_bytes = xml_path.read_bytes()
    try:
        etree.fromstring(xml_bytes, parser=etree.XMLParser(resolve_entities=False, no_network=True))
    except (etree.XMLSyntaxError, ValueError) as error:
        raise ValueError("The saved XML is malformed and cannot be delivered.") from error
    assets = inspect_assets(xml_bytes, source_folder)
    if not assets.get("valid"):
        raise ValueError("The saved XML contains unresolved or invalid image references.")
    for name in assets.get("files", []):
        if not _safe_target(source_folder, name).is_file():
            raise ValueError(f"A referenced image is missing: {name}")

    source_validation = report.get("source_validation")
    xml_evidence = (report.get("validation") or {}).get("xml") or {}
    expected_pages = xml_evidence.get("pages")
    has_schema_evidence = (isinstance(source_validation, dict)
                           or (isinstance(expected_pages, int) and expected_pages > 0
                               and bool(report.get("xml_profile"))))
    if has_schema_evidence:
        from config.settings import Settings
        from powerpoint.package import validate_deck
        from xml_engine.validate import validate_xml

        profile = report.get("xml_profile") or "brief"
        if not isinstance(expected_pages, int) or expected_pages < 1:
            raise ValueError("The saved XML page-count evidence is unavailable.")
        xml_result = validate_xml(xml_bytes, expected_pages, Settings(schema_profile=profile))
        if (not xml_result.get("well_formed") or xml_result.get("issues")
                or not (xml_result.get("xsd") or {}).get("valid")):
            raise ValueError("The saved XML failed its current local schema and structural validation.")
        expected_slides = report.get("slides") or ((report.get("validation") or {}).get("pptx") or {}).get("slides")
        if not isinstance(expected_slides, int) or expected_slides < 1:
            raise ValueError("The saved PowerPoint slide-count evidence is unavailable.")
        deck_slides = validate_deck(deck_path, expected_slides)
    else:
        from powerpoint.package import open_deck, validate_deck
        deck = open_deck(deck_path)
        expected_slides = len(deck.slides)
        deck_slides = validate_deck(deck_path, expected_slides)
        xml_result = None
    if not isinstance(deck_slides, int) or deck_slides < 1:
        raise ValueError("The saved PowerPoint package is unreadable or contains no slides.")
    return {"xml": xml_result, "pptx_slides": deck_slides, "assets": assets}


def _rewrite_asset_references(data: bytes, references: dict[str, str]) -> bytes:
    """Rewrite XML image links to their published Assets paths while preserving the document tree."""
    from lxml import etree

    parser = etree.XMLParser(resolve_entities=False, no_network=True, remove_blank_text=False)
    root = etree.fromstring(data, parser)
    changed = False
    for node in root.xpath("//*[local-name()='img' or local-name()='image']"):
        attribute = "src" if node.get("src") is not None else "{http://www.w3.org/1999/xlink}href"
        value = node.get(attribute)
        if value is None:
            continue
        if value not in references:
            raise ValueError("An XML image reference was not included in the publication set.")
        node.set(attribute, references[value])
        changed = True
    return (etree.tostring(root, encoding="UTF-8", xml_declaration=True)
            if changed else data)


def accuracy_review_root(phase2_root: Path) -> Path:
    """Return internal review storage, guaranteed to remain outside Phase 2 submissions."""
    root = Path(phase2_root).resolve()
    submission_root = (root / "phase-2").resolve()
    review_root = (root / "accuracy-review" / "phase-2").resolve(strict=False)
    if _beneath(review_root, submission_root) or _beneath(submission_root, review_root):
        raise ValueError("Internal accuracy review storage must remain separate from Phase 2 submissions.")
    if ((root / "accuracy-review").is_symlink()
            or (root / "accuracy-review" / "phase-2").is_symlink()):
        raise ValueError("The internal accuracy review root cannot be a symbolic link.")
    return review_root


def review_artifact_bundle(phase2_root: Path, document_id: str, job_id: int) -> dict | None:
    """Find the preserved draft and its validation report for one saved Phase 2 job."""
    if not safe_document_id(document_id):
        return None
    try:
        review_root = accuracy_review_root(phase2_root)
        document_root = _safe_target(review_root, document_id)
        if not document_root.is_dir() or document_root.is_symlink():
            return None
        for case_path in sorted(document_root.glob(f"job-{int(job_id)}-*")):
            manifest_path = case_path / "case.json"
            if (case_path.is_symlink() or not case_path.is_dir() or manifest_path.is_symlink()
                    or not manifest_path.is_file() or not case_path.resolve().is_relative_to(review_root)):
                continue
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if (manifest.get("document_id") != document_id or str(manifest.get("phase")) != "2"
                    or int(manifest.get("job_id", -1)) != int(job_id) or not manifest.get("internal_only")):
                continue
            drafts = case_path / "drafts"
            report = case_path / "validation" / "processing_report.json"
            if (drafts.is_dir() and not drafts.is_symlink() and report.is_file() and not report.is_symlink()
                    and drafts.resolve().is_relative_to(case_path.resolve())):
                return {"case": case_path.resolve(), "drafts": drafts.resolve(), "report": report.resolve()}
    except (OSError, RuntimeError, TypeError, ValueError, json.JSONDecodeError):
        return None
    return None


def _copy_review_file(source: Path, case_root: Path, relative: str) -> bool:
    """Copy one reviewed artifact without replacing a prior internal evidence file."""
    source = Path(source)
    if source.is_symlink() or not source.is_file() or not relative_path(relative):
        return False
    target = _safe_target(case_root, relative)
    return _copy_new(source, target, _digest(source))


def archive_review_case(phase2_root: Path, document_id: str, source_folder: Path,
                        report: dict) -> dict:
    """Preserve unresolved Phase 2 evidence outside the clean submission tree."""
    if not safe_document_id(document_id):
        return {"status": "blocked", "error": "The document identifier is not a safe review-folder name."}
    root = Path(phase2_root).resolve()
    try:
        review_root = accuracy_review_root(root)
        source_folder = Path(source_folder).resolve()
        outputs = report.get("outputs") or {}
        xml_item, deck_item = outputs.get("xml") or {}, outputs.get("pptx") or {}
        candidates = []
        for item in (xml_item, deck_item):
            name = item.get("filename")
            if isinstance(name, str) and safe_file_name(name):
                candidate = source_folder / name
                source = candidate.resolve()
                if (not candidate.is_symlink() and source.is_relative_to(source_folder)
                        and source.is_file()):
                    candidates.append((source, name))
        if not candidates:
            return {"status": "unavailable", "error": "No generated draft files are available to archive."}

        digests = [_digest(path) for path, _ in candidates]
        report_path = source_folder / "processing_report.json"
        report_digest = _digest(report_path) if report_path.is_file() and not report_path.is_symlink() else ""
        job_token = re.sub(r"[^A-Za-z0-9._-]+", "-", str(report.get("job_id") or report.get("id") or "unlinked"))
        job_token = job_token[:48] or "unlinked"
        attempt_token = sha256(("\n".join(digests) + "\n" + report_digest).encode()).hexdigest()[:16]
        case_root = review_root / document_id / f"job-{job_token}-{attempt_token}"
        if case_root.parent.is_symlink() or case_root.is_symlink():
            return {"status": "blocked", "error": "The internal review case path cannot be a symbolic link."}
        case_root.mkdir(parents=True, exist_ok=True)

        copied: set[str] = set()
        for source, name in candidates:
            relative = f"drafts/{name}"
            _copy_review_file(source, case_root, relative)
            copied.add(relative)

        # Keep the XML's relative image paths working inside the draft folder.
        xml_source = next((path for path, name in candidates if name == xml_item.get("filename")), None)
        try:
            asset_report = inspect_assets(xml_source.read_bytes(), source_folder) if xml_source else {"files": []}
        except (OSError, RuntimeError, TypeError, ValueError):
            asset_report = {"files": []}
        for asset in asset_report.get("files", []):
            if not isinstance(asset, str) or not relative_path(asset):
                continue
            source = _safe_target(source_folder, asset)
            relative = f"drafts/{asset}"
            if _copy_review_file(source, case_root, relative):
                copied.add(relative)

        # Original input evidence is copied from the canonical input folder when present,
        # otherwise from the app's retained workspace source files.
        input_folder = root / "phase-2" / "input" / document_id
        source_folder_candidates = [input_folder, root / "storage" / document_id]
        for candidate_root in source_folder_candidates:
            if not candidate_root.is_dir() or candidate_root.is_symlink():
                continue
            for candidate in candidate_root.iterdir():
                if (candidate.is_file() and not candidate.is_symlink()
                        and candidate.suffix.casefold() in {".pdf", ".pptx"}):
                    relative = f"source-evidence/{candidate.name}"
                    if _copy_review_file(candidate, case_root, relative):
                        copied.add(relative)
            if any(item.startswith("source-evidence/") for item in copied):
                break

        validation_names = {
            "processing_report.json", "validation_report.json", "source_validation_report.json",
            "xml_validation_report.json", "multilingual_validation_report.json", "ocr_report.json",
            "correction_report.json", "model_usage_report.json", "ai_execution_report.json",
            "document_profile.json", "manifest.json",
        }
        for name in validation_names:
            source = source_folder / name
            if source.is_file() and not source.is_symlink():
                relative = f"validation/{name}"
                if _copy_review_file(source, case_root, relative):
                    copied.add(relative)
        for directory in (source_folder / "reports", source_folder / f"{Path(xml_item.get('filename') or 'draft.xml').stem}_repaired_reports"):
            if not directory.is_dir() or directory.is_symlink():
                continue
            for source in directory.rglob("*.json"):
                if source.is_symlink() or not source.is_file():
                    continue
                relative = f"validation/{directory.name}/{source.relative_to(directory).as_posix()}"
                if _copy_review_file(source, case_root, relative):
                    copied.add(relative)

        job_root = root / "storage" / document_id / str(report.get("job_id") or "")
        recovery_sources = [
            (source_folder / "processing_trace.json", "recovery/processing_trace.json"),
            (source_folder / "ai_execution_report.json", "recovery/ai_execution_report.json"),
            (source_folder / "document_profile.json", "recovery/document_profile.json"),
            (job_root / "audit.jsonl", "recovery/audit.jsonl"),
            (job_root / "checkpoints" / "page-ir.json", "recovery/checkpoints/page-ir.json"),
        ]
        for source, relative in recovery_sources:
            if _copy_review_file(source, case_root, relative):
                copied.add(relative)
        for subdir in (job_root / "profiles" / "source", job_root / "execution-audit" / "source"):
            if not subdir.is_dir() or subdir.is_symlink():
                continue
            target_group = "validation/profiles" if "profiles" in subdir.parts else "recovery/execution-audit"
            for source in subdir.glob("*.json"):
                if source.is_symlink() or not source.is_file():
                    continue
                relative = f"{target_group}/{source.name}"
                if _copy_review_file(source, case_root, relative):
                    copied.add(relative)

        file_rows = []
        for path in sorted(case_root.rglob("*")):
            if path.is_file() and path.name != "case.json" and not path.is_symlink():
                file_rows.append({"path": path.relative_to(case_root).as_posix(),
                                  "bytes": path.stat().st_size, "sha256": _digest(path)})
        case_manifest = {
            "document_id": document_id,
            "phase": "2",
            "job_id": report.get("job_id"),
            "status": "accuracy_review_required",
            "internal_only": True,
            "submission_publication": "blocked_pending_review",
            "submission_paths": {"output": str(root / "phase-2" / "output"),
                                 "assets": str(root / "phase-2" / "Assets")},
            "source_folder": str(source_folder),
            "files": file_rows,
        }
        manifest_path = case_root / "case.json"
        if manifest_path.exists():
            old = json.loads(manifest_path.read_text(encoding="utf-8"))
            old_files = {item.get("path"): item.get("sha256") for item in old.get("files", [])}
            new_files = {item["path"]: item["sha256"] for item in file_rows}
            if any(path not in new_files or new_files[path] != digest for path, digest in old_files.items()):
                raise FileExistsError("A different internal review manifest already exists for this attempt.")
            if old != case_manifest:
                manifest_path.write_text(json.dumps(case_manifest, indent=2, ensure_ascii=False) + "\n",
                                         encoding="utf-8")
        else:
            manifest_path.write_text(json.dumps(case_manifest, indent=2, ensure_ascii=False) + "\n",
                                     encoding="utf-8")
        return {"status": "archived", "path": str(case_root), "file_count": len(file_rows)}
    except (OSError, RuntimeError, TypeError, ValueError, json.JSONDecodeError) as error:
        return {"status": "failed", "error": str(error) or "The internal review case could not be archived."}


def publish_outputs(phase2_root: Path, config: DestinationConfig, document_id: str,
                    source_folder: Path, report: dict, *,
                    replace_existing: dict[str, str] | None = None,
                    recovery_dir: Path | None = None) -> dict:
    """Deliver a structurally valid Phase 2 pair while keeping accuracy review separate."""
    if not safe_document_id(document_id):
        return {"status": "blocked", "error": "The document identifier is not a safe folder name."}
    review_required = accuracy_review_required(report)
    review_findings = publication_blockers(report)
    if review_required:
        review_case = archive_review_case(phase2_root, document_id, source_folder, report)
    else:
        review_case = None
    if config.error or not config.output_path or not config.images_path:
        return {"status": "unavailable", "error": config.error or "Phase 2 destinations are unavailable.",
                "accuracy_review_required": review_required, "review_case": review_case}
    try:
        _validate_paths(config.output_path, config.images_path, phase2_root.resolve())
        _probe_writable(config.output_path)
        _probe_writable(config.images_path)
    except (OSError, RuntimeError, ValueError) as error:
        return {"status": "unavailable", "error": str(error),
                "accuracy_review_required": review_required, "review_case": review_case}
    outputs = report.get("outputs") or {}
    xml_item, deck_item = outputs.get("xml"), outputs.get("pptx")
    if not xml_item or not deck_item:
        return {"status": "not_ready", "error": "A generated XML and corrected PPTX pair is required.",
                "accuracy_review_required": review_required, "review_case": review_case}
    source_folder = source_folder.resolve()
    for item in (xml_item, deck_item):
        name = item.get("filename")
        if not isinstance(name, str) or not relative_path(name):
            return {"status": "invalid", "error": "The validated output filename is unsafe.",
                    "accuracy_review_required": review_required, "review_case": review_case}
        candidate = source_folder / name
        path = candidate.resolve()
        if candidate.is_symlink() or not path.is_relative_to(source_folder) or not path.is_file():
            return {"status": "missing", "error": f"A validated internal output is missing: {name}",
                    "accuracy_review_required": review_required, "review_case": review_case}
    xml_path = (source_folder / xml_item["filename"]).resolve()
    deck_path = (source_folder / deck_item["filename"]).resolve()
    try:
        validation = _validate_saved_pair(source_folder, report, xml_path, deck_path)
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        return {"status": "invalid", "error": str(error) or "The saved artifacts failed revalidation.",
                "accuracy_review_required": review_required, "review_case": review_case}
    assets = validation["assets"]
    output_folder = config.output_path.resolve()
    image_folder = (config.images_path / document_id).resolve()

    original_pdf = report.get("filename") or report.get("source_pdf_filename")
    source_name = PureWindowsPath(str(original_pdf)).name if original_pdf else ""
    stem = output_stem(source_name if source_name.casefold().endswith(".pdf") and safe_file_name(source_name)
                       else xml_item["filename"])
    xml_target = _safe_target(output_folder, f"{stem}.xml")
    deck_target = _safe_target(output_folder, f"{stem}.pptx")

    reference_map: dict[str, str] = {}
    asset_rows: list[tuple[Path, Path, str]] = []
    target_names = {str(xml_target).casefold(), str(deck_target).casefold()}
    for asset in assets.get("files", []):
        source = _safe_target(source_folder, asset)
        if source.is_symlink() or not source.is_file():
            return {"status": "missing", "error": f"A referenced image is missing: {asset}",
                    "accuracy_review_required": review_required, "review_case": review_case}
        parts = PurePosixPath(asset).parts
        if len(parts) >= 3 and parts[0] == "output_images" and parts[1].casefold() == document_id.casefold():
            parts = parts[2:]
        relative = PurePosixPath(*parts).as_posix()
        if not relative_path(relative):
            return {"status": "invalid", "error": f"A referenced image path is unsafe: {asset}"}
        target = _safe_target(image_folder, relative)
        if str(target).casefold() in target_names:
            return {"status": "conflict", "error": "The output bundle contains colliding destination filenames.",
                    "accuracy_review_required": review_required, "review_case": review_case}
        target_names.add(str(target).casefold())
        try:
            reference = Path(os.path.relpath(target, output_folder)).as_posix()
        except ValueError:
            return {"status": "unavailable",
                    "error": "The configured image and output destinations cannot be linked by a portable relative XML path.",
                    "accuracy_review_required": review_required, "review_case": review_case}
        if not reference or PureWindowsPath(reference).drive or reference.startswith("/"):
            return {"status": "invalid", "error": "The configured image destination produced an invalid XML reference.",
                    "accuracy_review_required": review_required, "review_case": review_case}
        reference_map[asset] = reference
        asset_rows.append((source.resolve(), target, _digest(source)))

    try:
        delivered_xml = _rewrite_asset_references(xml_path.read_bytes(), reference_map)
    except (ValueError, RuntimeError) as error:
        return {"status": "invalid", "error": str(error) or "XML image references could not be mapped to Phase 2 Assets.",
                "accuracy_review_required": review_required, "review_case": review_case}
    output_rows: list[tuple[str, Path, Path | bytes, str]] = [
        ("pptx", deck_target, deck_path, _digest(deck_path)),
        *[("asset", target, source, digest) for source, target, digest in asset_rows],
        ("xml", xml_target, delivered_xml, sha256(delivered_xml).hexdigest()),
    ]
    created: list[Path] = []
    replaced: list[tuple[Path, Path, str]] = []
    try:
        allowed_replacements = {
            str(Path(path).resolve(strict=False)).casefold(): digest.casefold()
            for path, digest in (replace_existing or {}).items()
            if isinstance(path, str) and isinstance(digest, str) and re.fullmatch(r"[0-9a-fA-F]{64}", digest)
        }
        for _, target, _, digest in output_rows:
            if target.exists() and (not target.is_file() or _digest(target) != digest):
                prior_digest = allowed_replacements.get(str(target.resolve()).casefold())
                if (not prior_digest or _digest(target) != prior_digest or recovery_dir is None):
                    raise FileExistsError(f"A different file already exists at {target}")
        # Publish the XML last so it never points at images that are not yet present.
        for kind, target, source, digest in output_rows:
            if target.exists() and _digest(target) != digest:
                prior_digest = allowed_replacements[str(target.resolve()).casefold()]
                backup = _archive_prior_delivery(phase2_root, recovery_dir, target, kind, prior_digest)
                replaced.append((target, backup, prior_digest))
                _replace_existing(source, target, digest)
                created.append(target)
            elif kind == "xml":
                copied = _write_new(source, target, digest)  # type: ignore[arg-type]
            else:
                copied = _copy_new(source, target, digest)  # type: ignore[arg-type]
            if copied:
                created.append(target)
        delivered_assets = inspect_assets(delivered_xml, output_folder, allowed_roots=(config.images_path,))
        if not delivered_assets.get("valid") or delivered_assets.get("resolved_references") != len(
                delivered_assets.get("references", [])):
            raise ValueError("The published XML does not resolve every image in the configured Assets destination.")
        if report.get("source_validation"):
            from config.settings import Settings
            from xml_engine.validate import validate_xml

            expected_pages = (report.get("validation") or {}).get("xml", {}).get("pages")
            profile = report.get("xml_profile") or "brief"
            delivered_check = validate_xml(delivered_xml, expected_pages, Settings(schema_profile=profile))
            if (not delivered_check.get("well_formed") or delivered_check.get("issues")
                    or not (delivered_check.get("xsd") or {}).get("valid")):
                raise ValueError("The delivered XML failed schema validation after image paths were rewritten.")
    except (OSError, ValueError) as error:
        replaced_paths = {target for target, _, _ in replaced}
        for target, backup, old_digest in reversed(replaced):
            try:
                _restore_backup(backup, target, old_digest)
            except (OSError, ValueError):
                # Keep the verified internal copy if the live destination cannot be rolled back.
                pass
        for target in reversed(created):
            if target not in replaced_paths:
                target.unlink(missing_ok=True)
        status = "conflict" if isinstance(error, FileExistsError) else "failed"
        return {"status": status, "error": str(error),
                "accuracy_review_required": review_required, "review_case": review_case}
    status = "published" if created else "unchanged"
    delivery_status = "delivered_review_required" if review_required else "delivered_validation_passed"
    if review_case and review_case.get("status") == "archived":
        manifest = Path(review_case["path"]) / "case.json"
        try:
            saved = json.loads(manifest.read_text(encoding="utf-8"))
            saved["submission_publication"] = status
            saved["delivery_status"] = delivery_status
            manifest.write_text(json.dumps(saved, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        except (OSError, ValueError):
            pass
    return {"status": status, "delivery_status": delivery_status,
            "accuracy_review_required": review_required,
            "accuracy_findings": review_findings,
            "review_case": review_case,
            "output_folder": str(output_folder),
            "images_folder": str(image_folder) if assets.get("files") else None,
            "files": [str(target) for _, target, _, _ in output_rows],
            "replaced_files": [str(target) for target, _, _ in replaced],
            "xml_sha256": _digest(xml_target), "config_sha256": config.sha256,
            "assets": assets.get("files", []),
            "warnings": int((report.get("source_validation", {}).get("summary") or {}).get("warnings", 0))}


def stable_file(path: Path, expected_size: int | None = None) -> bool:
    try:
        if expected_size is not None and path.stat().st_size != expected_size:
            return False
        kind = {".pdf": "pdf", ".pptx": "pptx"}.get(path.suffix.casefold())
        if kind:
            return input_file_problem(path, kind) is None
    except OSError:
        return False
    return False


def stable_pair(folder: Path, input_root: Path) -> tuple[Path, Path] | None:
    """Find one safe PDF and one safe PowerPoint, independent of their filenames."""
    if folder.is_symlink() or not safe_document_id(folder.name):
        return None
    files = visible_input_files(folder)
    pdfs = [item for item in files if item.suffix.casefold() == ".pdf"]
    decks = [item for item in files if item.suffix.casefold() == ".pptx"]
    if len(pdfs) != 1 or len(decks) != 1:
        return None
    root = input_root.resolve()
    paths = [item.resolve() for item in (pdfs[0], decks[0])]
    if any(not path.is_relative_to(root) for path in paths):
        return None
    return tuple(paths)  # type: ignore[return-value]


class Phase2FolderWatcher:
    """Small polling watcher; it submits stable local pairs through Workspace's existing queue."""

    def __init__(self, workspace, *, interval: float = 2.0, stable_scans: int = 2,
                 on_event: Callable[[dict], None] | None = None):
        self.workspace = workspace
        self.input_root = workspace.phase2_root / "phase-2" / "input"
        self.interval = interval
        self.stable_scans = stable_scans
        self.on_event = on_event or (lambda _event: None)
        self._seen: dict[str, tuple[tuple[int, int], int]] = {}
        self._reported: set[tuple[str, tuple]] = set()
        self.events: list[dict] = []
        self._config_sha = load_config(workspace.phase2_root, check_writable=False).sha256
        self._thread = None
        self._stop = False
        self._publication_retry_at = 0.0

    def start(self):
        from threading import Thread
        if self._thread and self._thread.is_alive():
            return
        self.input_root.mkdir(parents=True, exist_ok=True)
        self._stop = False
        self._thread = Thread(target=self._run, name="docusync-phase2-folder-watcher", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop = True
        if self._thread:
            self._thread.join(timeout=max(1.0, self.interval + .5))

    def _run(self):
        while not self._stop:
            try:
                self.scan_once()
            except (OSError, RuntimeError, ValueError):
                pass
            sleep(self.interval)

    def scan_once(self):
        self.input_root.mkdir(parents=True, exist_ok=True)
        config = load_config(self.workspace.phase2_root, check_writable=False)
        if config.sha256 != self._config_sha:
            self._config_sha = config.sha256
            for event in self.workspace.reconcile_existing_phase2():
                self.events.append(event)
                self.on_event(event)
            self.events[:] = self.events[-100:]
        if monotonic() >= self._publication_retry_at:
            retry_publications = getattr(self.workspace, "retry_transient_phase2_publications", None)
            if callable(retry_publications):
                for event in retry_publications():
                    self.events.append(event)
                    self.on_event(event)
            self.events[:] = self.events[-100:]
            self._publication_retry_at = monotonic() + 15.0
        for folder in sorted(self.input_root.iterdir(), key=lambda item: item.name.casefold()):
            if not folder.is_dir() or folder.is_symlink():
                continue
            key = str(folder.resolve())
            files = visible_input_files(folder)
            file_state = tuple(sorted((item.name, item.stat().st_size, item.stat().st_mtime_ns)
                                      for item in files))
            previous, count = self._seen.get(key, (None, 0))
            count = count + 1 if file_state == previous else 1
            self._seen[key] = (file_state, count)
            pdfs = [item for item in files if item.suffix.casefold() == ".pdf"]
            decks = [item for item in files if item.suffix.casefold() == ".pptx"]
            signature = (key, file_state)
            if len(pdfs) != 1 or len(decks) != 1:
                if count < self.stable_scans + 3 or signature in self._reported:
                    continue
                if len(pdfs) > 1 or len(decks) > 1:
                    pdf_names = ", ".join(path.name for path in pdfs[:4])
                    deck_names = ", ".join(path.name for path in decks[:4])
                    error = (f"Found {len(pdfs)} PDFs ({pdf_names or 'none'}) and {len(decks)} PowerPoint files "
                             f"({deck_names or 'none'}); keep exactly one of each in this folder.")
                    event = {"status": "ambiguous", "folder": folder.name, "error": error}
                else:
                    ignored_count = sum(1 for item in folder.iterdir()
                                        if item.is_file() and not item.is_symlink() and ignored_input_file(item))
                    if not pdfs and not decks:
                        reason = "No genuine PDF or PowerPoint files were found."
                        if ignored_count:
                            reason += (f" Ignored {ignored_count} AppleDouble, hidden, system, or temporary file(s)."
                                       " Add the original PDF and PowerPoint files.")
                        else:
                            reason += " Add one original PDF and one PowerPoint file."
                    elif not pdfs:
                        reason = "Found a PowerPoint file but no PDF; add one original PDF."
                    else:
                        reason = "Found a PDF but no PowerPoint file; add one PowerPoint file."
                    event = {"status": "missing_pair", "folder": folder.name, "error": reason}
                self.events.append(event)
                self.events[:] = self.events[-100:]
                self._reported.add(signature)
                self.on_event(event)
                continue
            pair = stable_pair(folder, self.input_root)
            if pair is None:
                continue
            stats = tuple((path.stat().st_size, path.stat().st_mtime_ns) for path in pair)
            pair_signature = (key, stats)
            if pair_signature in self._reported:
                continue
            if count < self.stable_scans:
                continue
            event = self.workspace.import_phase2_folder(folder, pair[0], pair[1])
            if event:
                self.events.append(event)
                self.events[:] = self.events[-100:]
                self._reported.add(pair_signature)
                self.on_event(event)
            self._seen.pop(key, None)
