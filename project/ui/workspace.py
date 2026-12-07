"""Persistent single-document jobs for the local review workspace."""
from __future__ import annotations

import json
import logging
import sqlite3
import shutil
from hashlib import sha256
from collections import deque
from dataclasses import replace
from concurrent.futures import Future, ProcessPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from threading import Lock, RLock, Thread
from time import monotonic, sleep
from typing import BinaryIO
from uuid import uuid4

from agents.orchestrator import (extraction_settings_fingerprint, page_reuse_settings_compatible,
                                 process_pdf, refresh_layout)
from config.settings import Settings
from ocr.recognition import ENGINE_MODES
from layout.model import Block, DocIR, ir_from_dict
from utils.cache import file_key
from utils.logs import AuditLog

from ui.phase2_sync import (MAX_PUBLICATION_RETRIES, LOCAL_PHASE2_OWNER, DestinationConfig, load_config as load_phase2_config,
                            publish_outputs as publish_phase2_outputs, safe_document_id, safe_file_name,
                            input_file_problem, phase2_pair_key, phase2_pdf_key, stable_file,
                            archive_review_case, accuracy_review_required, publication_blockers,
                            review_artifact_bundle)


class JobInterrupted(Exception):
    def __init__(self, status: str):
        super().__init__(status)
        self.status = status


class Phase2DuplicateSubmission(ValueError):
    """An identical Phase 2 pair already exists outside this owner's workspace."""


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def export_requires_review(export: dict) -> bool:
    """Keep History in review for severity-classified blockers, not informational warnings."""
    source_review = export.get("source_review") or {}
    if not isinstance(export.get("source_validation"), dict):
        if (source_review.get("blocking_pages") or source_review.get("issues") or source_review.get("items")
                or export.get("status") == "manual_review_required"):
            return True
    return bool(publication_blockers(export))


def apply_reviewed_metadata(ir, row):
    if row["lang"]:
        ir.lang = row["lang"]
    if row["title"] is None:
        return
    title = next((block for page in ir.pages for block in page.blocks if block.kind == "title"), None)
    if title is not None and title.text != row["title"]:
        title.source = "reviewed"
        title.text, title.spans = row["title"], []
    elif title is None and row["title"]:
        ir.pages[0].blocks.insert(0, Block(tag="h1", kind="title", text=row["title"], source="reviewed"))


@contextmanager
def connect(root: Path):
    db = sqlite3.connect(root / "workspace.sqlite3")
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    try:
        with db:
            yield db
    finally:
        db.close()


def publish_phase1_outputs(phase_root: Path, stem: str, source_folder: Path, report: dict) -> dict:
    """Mirror a saved Phase 1 export into the clean, flat submission folders."""
    from reporting.exports import output_stem
    from xml_engine.assets import inspect_assets, relative_path

    stem = output_stem(stem)
    outputs = report.get("outputs") or {}
    xml_item, deck_item = outputs.get("xml"), outputs.get("pptx")
    if not xml_item or not deck_item or not xml_item.get("valid") or not deck_item.get("valid"):
        return {"status": "not_ready", "error": "A valid XML and PPTX pair is required."}
    source_folder = source_folder.resolve()
    rows = []
    for item, extension in ((xml_item, ".xml"), (deck_item, ".pptx")):
        name = item.get("filename")
        if not isinstance(name, str) or not relative_path(name):
            return {"status": "invalid", "error": "A saved output filename is unsafe."}
        source = (source_folder / name).resolve()
        if not source.is_relative_to(source_folder) or not source.is_file():
            return {"status": "missing", "error": f"A saved output is missing: {name}"}
        if item.get("size_bytes") is not None and source.stat().st_size != item["size_bytes"]:
            return {"status": "changed", "error": f"A saved output changed after processing: {name}"}
        rows.append((source, phase_root / "output" / f"{stem}{extension}", file_key(source)))
    assets = inspect_assets(rows[0][0].read_bytes(), source_folder)
    if not assets.get("valid"):
        return {"status": "invalid_assets", "error": "The saved XML has unresolved or invalid image references.",
                "assets": assets}
    for relative in assets.get("files", []):
        if not relative_path(relative):
            return {"status": "invalid_assets", "error": "The saved XML has an unsafe image reference."}
        source = (source_folder / relative).resolve()
        if not source.is_relative_to(source_folder) or not source.is_file():
            return {"status": "missing_asset", "error": f"A referenced image is missing: {relative}"}
        asset_parts = relative.split("/")
        if len(asset_parts) >= 3 and asset_parts[:2] == ["output_images", stem]:
            asset_parts = asset_parts[2:]
        rows.append((source, phase_root / "Assets" / "phase-1-images" / stem / Path(*asset_parts),
                     file_key(source)))

    for _, target, digest in rows:
        if target.exists() and (not target.is_file() or file_key(target) != digest):
            return {"status": "conflict", "error": f"A different Phase 1 file already exists: {target}"}
    created = []
    try:
        for source, target, digest in rows:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                continue
            with source.open("rb") as src, target.open("xb") as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
                dst.flush()
            if file_key(target) != digest:
                raise OSError(f"A Phase 1 file failed SHA-256 verification: {target}")
            created.append(target)
    except Exception as error:
        for target in reversed(created):
            target.unlink(missing_ok=True)
        return {"status": "failed", "error": str(error)}
    return {"status": "published" if created else "unchanged", "output_folder": str(phase_root / "output"),
            "images_folder": str(phase_root / "Assets" / "phase-1-images" / stem) if assets.get("files") else None,
            "files": [str(target) for _, target, _ in rows],
            "sha256": {target.name: digest for _, target, digest in rows[:2]},
            "assets": assets.get("files", []), "review_required": bool(report.get("review"))}


def run_pptx_job(root: Path, input_path: Path, output_folder: Path, job_id: str, settings_json: str) -> None:
    """Run one standalone local PowerPoint proofreading job in the process pool."""
    output_path = output_folder / f"{input_path.stem}_updated.pptx"
    with connect(root) as db:
        db.execute("UPDATE presentation_jobs SET status='running', started=? WHERE id=?",
                   (now(), job_id))

    def progress(stage: dict) -> None:
        with connect(root) as db:
            db.execute("UPDATE presentation_jobs SET progress=? WHERE id=?",
                       (json.dumps(stage), job_id))

    try:
        from powerpoint.proofread import proofread_presentation

        settings = Settings(**json.loads(settings_json))
        result = proofread_presentation(input_path, output_path, settings, progress)
        report = {**result, "filename": input_path.name, "output_filename": output_path.name,
                  "size_bytes": output_path.stat().st_size,
                  "download_url": f"/api/presentations/{job_id}/download"}
        output_folder.mkdir(parents=True, exist_ok=True)
        (output_folder / "processing_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                                              encoding="utf-8")
        with connect(root) as db:
            db.execute("UPDATE presentation_jobs SET status='completed', finished=?, progress=?, result=?, error=NULL "
                       "WHERE id=?", (now(), json.dumps({"stage": "completed", "message": "Presentation ready"}),
                                      json.dumps(report, ensure_ascii=False), job_id))
    except Exception as error:
        logging.getLogger(__name__).exception("Standalone PPTX proofreading failed for job %s", job_id)
        message = (str(error).strip() if isinstance(error, (ValueError, RuntimeError, OSError))
                   else "The presentation could not be proofread. Check the local model and try again.")
        with connect(root) as db:
            db.execute("UPDATE presentation_jobs SET status='failed', finished=?, error=?, "
                       "progress=? WHERE id=?", (now(), message or "The presentation could not be proofread.",
                                                  json.dumps({"stage": "failed", "message": "Proofreading failed"}),
                                                  job_id))


class Workspace:
    def __init__(self, root: Path, settings: Settings, output: Path | None = None,
                 phase2_root: Path | None = None):
        self.root = root
        self.output = output if output is not None else root / "output"
        inferred_phase2_root = (self.output.parent.parent if self.output.parent.name in {"phase-1", "phase-2"}
                                else self.output.parent)
        self.phase2_root = (phase2_root or inferred_phase2_root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.settings = settings
        legacy_root = self._legacy_phase1_root()
        self._phase1_path_roots = (
            (str((legacy_root / "input").resolve()).rstrip("\\/").casefold(),
             self.phase_input_history_dir("1")),
            (str((legacy_root / "output").resolve()).rstrip("\\/").casefold(),
             self.phase_history_dir("1")),
        )
        self._phase1_path_backup = self._backup_before_phase1_path_migration()
        self._layout_lock = Lock()
        self.preview_lock = Lock()
        self._layout_health = None
        self.export_progress = {}
        self.export_lock = Lock()
        self.publication_lock = RLock()
        self.worker = ProcessPoolExecutor(max_workers=max(1, settings.workspace_workers))
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS documents (
                    id TEXT PRIMARY KEY, filename TEXT NOT NULL, created TEXT NOT NULL,
                    title TEXT, lang TEXT, approved INTEGER NOT NULL DEFAULT 0,
                    previous_id TEXT REFERENCES documents(id), phase TEXT NOT NULL DEFAULT '1'
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    id INTEGER PRIMARY KEY, document_id TEXT NOT NULL REFERENCES documents(id),
                    status TEXT NOT NULL, created TEXT NOT NULL, started TEXT, finished TEXT,
                    done INTEGER NOT NULL DEFAULT 0, total INTEGER NOT NULL DEFAULT 0,
                    control TEXT NOT NULL DEFAULT 'run', run_token TEXT,
                    error TEXT, result TEXT, settings TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS jobs_document ON jobs(document_id, id);
                CREATE TABLE IF NOT EXISTS local_profile (
                    id INTEGER PRIMARY KEY CHECK (id=1), name TEXT NOT NULL
                );
                INSERT OR IGNORE INTO local_profile(id, name) VALUES (1, 'Local reviewer');
                CREATE TABLE IF NOT EXISTS reviews (
                    id INTEGER PRIMARY KEY, document_id TEXT NOT NULL REFERENCES documents(id),
                    created TEXT NOT NULL, reviewer TEXT NOT NULL, approved INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS ocr_preferences (
                    owner TEXT PRIMARY KEY, engine TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS ocr_probes (
                    owner TEXT NOT NULL, engine TEXT NOT NULL, result TEXT NOT NULL,
                    PRIMARY KEY(owner, engine)
                );
                CREATE TABLE IF NOT EXISTS presentation_jobs (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, phase TEXT NOT NULL,
                    filename TEXT NOT NULL, input_path TEXT NOT NULL, output_folder TEXT NOT NULL,
                    status TEXT NOT NULL, created TEXT NOT NULL, started TEXT, finished TEXT,
                    progress TEXT, result TEXT, error TEXT, document_id TEXT REFERENCES documents(id)
                );
                CREATE TABLE IF NOT EXISTS workspace_migrations (
                    migration_key TEXT PRIMARY KEY, created TEXT NOT NULL,
                    updated_rows INTEGER NOT NULL, backup_path TEXT
                );
                CREATE TABLE IF NOT EXISTS phase2_cleared_documents (
                    document_id TEXT PRIMARY KEY REFERENCES documents(id), cleared_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS phase2_folder_batches (
                    batch_id TEXT PRIMARY KEY, document_id TEXT NOT NULL UNIQUE REFERENCES documents(id),
                    folder_name TEXT NOT NULL, source_path TEXT NOT NULL, created TEXT NOT NULL
                );
            """)
            if "owner" not in {row["name"] for row in db.execute("PRAGMA table_info(documents)")}:
                db.execute("ALTER TABLE documents ADD COLUMN owner TEXT")
            if "batch_owner" not in {row["name"] for row in db.execute("PRAGMA table_info(local_profile)")}:
                db.execute("ALTER TABLE local_profile ADD COLUMN batch_owner TEXT")
            if "phase" not in {row["name"] for row in db.execute("PRAGMA table_info(documents)")}:
                db.execute("ALTER TABLE documents ADD COLUMN phase TEXT NOT NULL DEFAULT '1'")
            if "document_id" not in {row["name"] for row in db.execute("PRAGMA table_info(presentation_jobs)")}:
                db.execute("ALTER TABLE presentation_jobs ADD COLUMN document_id TEXT REFERENCES documents(id)")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(documents)")}
            if "source_pptx" not in columns:
                db.execute("ALTER TABLE documents ADD COLUMN source_pptx TEXT")
            if "upload_key" not in columns:
                db.execute("ALTER TABLE documents ADD COLUMN upload_key TEXT")
            if "content_key" not in columns:
                db.execute("ALTER TABLE documents ADD COLUMN content_key TEXT")
            if "bulk_path" not in columns:
                db.execute("ALTER TABLE documents ADD COLUMN bulk_path TEXT")
            db.execute("DROP INDEX IF EXISTS documents_upload_key")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS documents_upload_key ON documents(owner, phase, upload_key)")
            db.execute("CREATE INDEX IF NOT EXISTS documents_phase2_content_key ON documents(phase, content_key)")
            if "control" not in {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}:
                db.execute("ALTER TABLE jobs ADD COLUMN control TEXT NOT NULL DEFAULT 'run'")
            if "run_token" not in {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}:
                db.execute("ALTER TABLE jobs ADD COLUMN run_token TEXT")
            interrupted = db.execute("SELECT id,document_id,result FROM jobs WHERE status IN ('queued','running','paused')").fetchall()
            for row in interrupted:
                stamp = now()
                checkpoint = self.root / row["document_id"] / str(row["id"])
                message = "Processing was interrupted. Resume to recover validated pages." if (
                    checkpoint / "checkpoints" / "page-ir.json").is_file() else "Processing was interrupted. Retry to start a new attempt."
                try:
                    result = json.loads(row["result"] or "{}")
                except (TypeError, ValueError):
                    result = {}
                snapshot = result.get("processing") if isinstance(result.get("processing"), dict) else {}
                phases = snapshot.get("phases") if isinstance(snapshot.get("phases"), dict) else {}
                for phase in phases.values():
                    if phase.get("status") == "running":
                        phase.update(status="failed", at=stamp)
                history = snapshot.get("history") if isinstance(snapshot.get("history"), list) else []
                recovered = "Resume to recover" in message
                state = "stopped" if recovered else "failed"
                snapshot.update(stage=state, state=state, error=message, finished=stamp,
                                history=[*history[-29:], {"stage": state, "state": state,
                                                         "error": message, "at": stamp}])
                result.update(processing=snapshot, error=message)
                db.execute("UPDATE jobs SET status=?, control=?, finished=?, error=?, result=? WHERE id=?",
                           (state, "stop" if recovered else "run", stamp, message, json.dumps(result), row["id"]))
            db.execute("UPDATE presentation_jobs SET status='failed', finished=?, "
                       "error='Proofreading was interrupted. Upload the presentation again to retry.' "
                       "WHERE status IN ('queued','running','paused')", (now(),))
        self._migrate_phase1_output_references()
        from ui.bulk import BulkQueue

        self.bulk = BulkQueue(self)
        from ui.email_notifications import EmailNotifier

        self.notifications = EmailNotifier(self)

    def _legacy_phase1_root(self) -> Path:
        return self.phase2_root / ".legacy-archive" / "phase-1"

    def _backup_before_phase1_path_migration(self) -> str | None:
        legacy, canonical = self._legacy_phase1_root(), self.phase2_root / "phase-1"
        database = self.root / "workspace.sqlite3"
        if (not database.is_file() or not (legacy / "output").is_dir()
                or not (canonical / "output").is_dir()):
            return None
        key = f"phase1-paths-v1:{self.phase2_root.resolve()}".casefold()
        try:
            with sqlite3.connect(f"file:{database.as_posix()}?mode=ro", uri=True) as source:
                has_table = source.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='workspace_migrations'").fetchone()
                if has_table and source.execute("SELECT 1 FROM workspace_migrations WHERE migration_key=?", (key,)).fetchone():
                    return None
        except sqlite3.Error:
            return None
        backup_dir = self.root / "recovery" / "database-backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
        backup = backup_dir / f"before-phase1-path-migration-{stamp}-{uuid4().hex[:8]}.sqlite3"
        with sqlite3.connect(f"file:{database.as_posix()}?mode=ro", uri=True) as source:
            with sqlite3.connect(backup) as destination:
                source.backup(destination)
        return str(backup)

    def _rebase_phase1_path(self, value: str) -> tuple[str, bool]:
        if not isinstance(value, str):
            return value, False
        folded = value.casefold()
        for old_root, allowed in self._phase1_path_roots:
            prefix = old_root
            if folded == prefix:
                relative = PureWindowsPath()
            elif folded.startswith(prefix + "\\") or folded.startswith(prefix + "/"):
                relative = PureWindowsPath(value[len(prefix):].lstrip("\\/"))
            else:
                continue
            if relative.drive or relative.root or any(part in {".", ".."} for part in relative.parts):
                return value, False
            target = allowed.joinpath(*relative.parts)
            if target.exists():
                return str(target), True
        return value, False

    def _migrate_phase1_output_references(self) -> None:
        key = f"phase1-paths-v1:{self.phase2_root.resolve()}".casefold()
        changed = 0

        def rewrite(value):
            nonlocal changed
            if isinstance(value, str):
                replacement, did_change = self._rebase_phase1_path(value)
                changed += int(did_change)
                return replacement
            if isinstance(value, list):
                return [rewrite(item) for item in value]
            if isinstance(value, dict):
                return {name: rewrite(item) for name, item in value.items()}
            return value

        with self.db() as db:
            migration = db.execute("SELECT 1 FROM workspace_migrations WHERE migration_key=?", (key,)).fetchone()
            if migration:
                return
            job_rows = list(db.execute("SELECT id,result FROM jobs WHERE result IS NOT NULL"))
            job_updates = []
            for row in job_rows:
                try:
                    result = json.loads(row["result"])
                except (TypeError, ValueError):
                    continue
                prior = changed
                result = rewrite(result)
                if changed != prior:
                    job_updates.append((json.dumps(result, ensure_ascii=False), row["id"]))
            presentation_updates = []
            for row in db.execute("SELECT id,input_path,output_folder,result FROM presentation_jobs"):
                source, source_changed = self._rebase_phase1_path(row["input_path"])
                output, output_changed = self._rebase_phase1_path(row["output_folder"])
                result = row["result"]
                if result:
                    try:
                        parsed = rewrite(json.loads(result))
                        result = json.dumps(parsed, ensure_ascii=False)
                    except (TypeError, ValueError):
                        pass
                if source_changed or output_changed or result != row["result"]:
                    changed += int(source_changed) + int(output_changed)
                    presentation_updates.append((source, output, result, row["id"]))
            if job_updates or presentation_updates:
                backup = self._phase1_path_backup
                if not backup or not Path(backup).is_file():
                    raise OSError("Phase 1 path migration was not applied because its database backup is missing.")
                db.executemany("UPDATE jobs SET result=? WHERE id=?", job_updates)
                db.executemany("UPDATE presentation_jobs SET input_path=?,output_folder=?,result=? WHERE id=?",
                               presentation_updates)
            db.execute("INSERT INTO workspace_migrations(migration_key,created,updated_rows,backup_path) "
                       "VALUES (?,?,?,?)", (key, now(), len(job_updates) + len(presentation_updates),
                                              self._phase1_path_backup))

    def db(self):
        return connect(self.root)

    def layout_health(self, retry=False):
        from layout.doclayout import Detector, LayoutError

        def check():
            state = Detector(self.settings, self.root).state
            try:
                with TemporaryDirectory(prefix="layout-check-", dir=self.root) as scratch:
                    with Detector(self.settings, Path(scratch)) as detector:
                        result = detector.start()
            except (LayoutError, OSError) as error:
                result = {**state, "status": "error", "error": str(error)}
            with self._layout_lock:
                self._layout_health = result

        with self._layout_lock:
            if self._layout_health is None or (retry and self._layout_health["status"] != "loading"):
                detector = Detector(self.settings, self.root)
                self._layout_health = {**detector.state, "status": "loading" if self.settings.doclayout_enabled else "disabled"}
                if self.settings.doclayout_enabled:
                    Thread(target=check, daemon=True).start()
            return self._layout_health.copy()

    def source(self, document_id: str) -> Path:
        return self.root / document_id / "source.pdf"

    def paired_source(self, document_id: str) -> Path:
        return self.source(document_id).with_name("source.pptx")

    def find_phase2_duplicate(self, db: sqlite3.Connection, content_key: str,
                              pdf_sha256: str, pptx_sha256: str | None) -> str | None:
        """Find identical Phase 2 content, including older records without a saved hash."""
        row = db.execute("""SELECT id FROM documents WHERE phase='2' AND content_key=?
                            AND id NOT IN (SELECT document_id FROM phase2_cleared_documents)
                            ORDER BY created,id LIMIT 1""",
                         (content_key,)).fetchone()
        if row:
            return row["id"]
        rows = db.execute("""SELECT id,source_pptx FROM documents WHERE phase='2' AND content_key IS NULL
                             AND id NOT IN (SELECT document_id FROM phase2_cleared_documents)""").fetchall()
        for row in rows:
            pdf, deck = self.source(row["id"]), self.paired_source(row["id"])
            if not pdf.is_file() or file_key(pdf) != pdf_sha256:
                continue
            if pptx_sha256 is None:
                if row["source_pptx"]:
                    continue
            elif not row["source_pptx"] or not deck.is_file() or file_key(deck) != pptx_sha256:
                continue
            db.execute("UPDATE documents SET content_key=? WHERE id=? AND phase='2' AND content_key IS NULL",
                       (content_key, row["id"]))
            return row["id"]
        return None

    def _submission_root(self) -> Path:
        if self.output.parent.name in {"phase-1", "phase-2"}:
            return self.output.parent.parent
        return self.output.parent

    def phase_input_dir(self, phase: str | int) -> Path:
        if str(phase) == "2":
            return self.phase2_root / "phase-2" / "input"
        return self._submission_root() / f"phase-{phase}" / "input"

    def phase_output_dir(self, phase: str | int) -> Path:
        return self.phase_output_path(self.output, phase)

    def phase_history_dir(self, phase: str | int) -> Path:
        return self.root / "phase-output-history" / f"phase-{phase}" / "web-history"

    def phase_input_history_dir(self, phase: str | int) -> Path:
        return self.root / "phase-input-history" / f"phase-{phase}" / "web-history"

    def history_export_dir(self, phase: str | int, filename: str, bulk_path: str | None = None) -> Path:
        from reporting.exports import output_stem

        return self.phase_history_dir(phase) / (bulk_path or output_stem(filename))

    def legacy_phase_output_dir(self, phase: str | int) -> Path | None:
        return self._legacy_phase1_root() / "output" if str(phase) == "1" else None

    def save_phase_input(self, filename: str, stream: BinaryIO, phase: str | int,
                         document_id: str | None = None, *, archive_existing: bool = False) -> Path:
        if str(phase) not in {"1", "2"}:
            raise ValueError("Choose Phase 1 or Phase 2.")
        input_dir = self.phase_input_dir(phase)
        if document_id:
            input_dir /= document_id
        input_dir.mkdir(parents=True, exist_ok=True)
        filename = PureWindowsPath(filename).name
        target = input_dir / filename
        try:
            position = stream.tell()
        except (AttributeError, OSError):
            position = None
        try:
            try:
                saved = target.open("xb")
            except FileExistsError:
                if document_id:
                    if not archive_existing:
                        raise
                    history = self.phase_input_history_dir(phase) / document_id / uuid4().hex
                    history.mkdir(parents=True, exist_ok=False)
                    target = history / filename
                else:
                    target = input_dir / f"{Path(filename).stem}_{uuid4().hex[:8]}{Path(filename).suffix}"
                saved = target.open("xb")
            try:
                with saved:
                    while chunk := stream.read(1024 * 1024):
                        saved.write(chunk)
            except OSError:
                target.unlink(missing_ok=True)
                raise
        finally:
            if position is not None:
                try:
                    stream.seek(position)
                except (AttributeError, OSError):
                    pass
        return target

    def save_phase2_input_pair(self, document_id: str, pdf: Path, deck: Path,
                               pdf_name: str, deck_name: str) -> None:
        """Copy a bulk pair into its canonical per-document folder without replacing files."""
        folder = self.phase_input_dir("2") / document_id
        folder.mkdir(parents=True, exist_ok=True)
        created = []
        try:
            for source, name in ((pdf, pdf_name), (deck, deck_name)):
                target = folder / PureWindowsPath(name).name
                source_hash = file_key(source)
                if target.exists():
                    if not target.is_file() or file_key(target) != source_hash:
                        raise FileExistsError(f"A different Phase 2 input already exists at {target}")
                    continue
                with source.open("rb") as src, target.open("xb") as dst:
                    shutil.copyfileobj(src, dst, 1024 * 1024)
                    dst.flush()
                if file_key(target) != source_hash:
                    raise OSError(f"A saved Phase 2 input failed verification: {target}")
                created.append(target)
        except Exception:
            for target in created:
                target.unlink(missing_ok=True)
            raise

    def import_phase2_folder(self, folder: Path, pdf: Path, deck: Path) -> dict | None:
        """Register a local pair once, preserving it in place and copying it to app storage."""
        folder, pdf, deck = Path(folder), Path(pdf), Path(deck)
        if folder.is_symlink() or pdf.is_symlink() or deck.is_symlink():
            return {"status": "invalid", "folder": folder.name,
                    "error": "Symbolic links are not accepted as Phase 2 input folders or files."}
        folder, pdf, deck = folder.resolve(), pdf.resolve(), deck.resolve()
        input_root = self.phase_input_dir("2").resolve()
        if (folder.parent != input_root or pdf.parent != folder or deck.parent != folder
                or not safe_document_id(folder.name)):
            return {"status": "invalid", "folder": folder.name,
                    "error": "A Phase 2 input folder must contain one direct PDF and one direct PowerPoint file."}
        if pdf.suffix.casefold() != ".pdf" or deck.suffix.casefold() != ".pptx":
            return {"status": "invalid", "folder": folder.name,
                    "error": "The Phase 2 pair must include one .pdf and one .pptx file."}
        for path, kind in ((pdf, "pdf"), (deck, "pptx")):
            if problem := input_file_problem(path, kind):
                return {"status": "invalid", "folder": folder.name, "error": problem}
        try:
            import pymupdf
            from powerpoint.package import open_deck

            with pymupdf.open(pdf) as document:
                if not document.page_count:
                    raise ValueError("The PDF has no pages.")
            presentation = open_deck(deck)
            if not presentation.slides:
                raise ValueError("The PowerPoint has no slides.")
        except Exception as error:
            return {"status": "invalid", "folder": folder.name,
                    "error": f"The local PDF/PPTX pair failed validation: {error}"}

        pdf_hash, deck_hash = file_key(pdf), file_key(deck)
        upload_key = phase2_pair_key(pdf_hash, deck_hash)
        document_id = folder.name
        with self.db() as db:
            existing = db.execute("SELECT phase,filename,source_pptx FROM documents WHERE id=?",
                                  (document_id,)).fetchone()
            if existing and db.execute("SELECT 1 FROM phase2_cleared_documents WHERE document_id=?",
                                       (document_id,)).fetchone():
                document_id = f"{folder.name[:88]}-{uuid4().hex[:8]}"
                existing = None
            if existing:
                saved_pdf, saved_deck = self.source(document_id), self.paired_source(document_id)
                same = (existing["phase"] == "2" and existing["source_pptx"] is not None
                        and saved_pdf.is_file() and saved_deck.is_file()
                        and file_key(saved_pdf) == pdf_hash and file_key(saved_deck) == deck_hash)
                return {"status": "already_registered" if same else "conflict", "document_id": document_id,
                        "folder": folder.name,
                        "error": "" if same else "This folder ID is already used by different application data."}
            duplicate_id = self.find_phase2_duplicate(db, upload_key, pdf_hash, deck_hash)
            if duplicate_id:
                return {"status": "duplicate_pair", "folder": folder.name,
                        "error": "The same input pair is already registered; no duplicate job was created."}
            source_folder = self.root / document_id
            if source_folder.exists():
                return {"status": "conflict", "folder": folder.name,
                        "error": "Application storage already contains an unregistered folder with this ID."}
            source_folder.mkdir(parents=True)
            saved_pdf, saved_deck = self.source(document_id), self.paired_source(document_id)
            copied = []
            try:
                for origin, target in ((pdf, saved_pdf), (deck, saved_deck)):
                    with origin.open("rb") as src, target.open("xb") as dst:
                        shutil.copyfileobj(src, dst, 1024 * 1024)
                        dst.flush()
                    copied.append(target)
                    if file_key(target) != file_key(origin):
                        raise OSError(f"The application copy failed verification: {target.name}")
                db.execute("INSERT INTO documents(id,filename,created,owner,phase,source_pptx,upload_key,content_key) "
                           "VALUES (?,?,?,?,?,?,?,?)", (document_id, pdf.name, now(), LOCAL_PHASE2_OWNER,
                                                       "2", deck.name, upload_key, upload_key))
                job = self._create_job(db, document_id, status="queued")
                if job:
                    batch_id = sha256(f"phase2-folder\n{folder}\n{upload_key}\n{document_id}".encode()).hexdigest()[:32]
                    db.execute("INSERT INTO phase2_folder_batches(batch_id,document_id,folder_name,source_path,created) "
                               "VALUES (?,?,?,?,?)", (batch_id, document_id, folder.name, str(folder), now()))
            except Exception:
                for target in copied:
                    target.unlink(missing_ok=True)
                source_folder.rmdir()
                raise
        if not job or not self._submit(document_id, job, phase="2"):
            return {"status": "queued_error", "document_id": document_id, "folder": folder.name,
                    "error": "The pair was registered, but the existing processing queue did not accept it."}
        return {"status": "queued", "document_id": document_id, "folder": folder.name, "error": ""}

    def retry_phase2_publication(self, document_id: str, owner: str | None) -> dict | None:
        if not self.owns(document_id, owner):
            return None
        return self._retry_phase2_publication(document_id)

    def _retry_phase2_publication(self, document_id: str) -> dict:
        with self.publication_lock:
            return self._retry_phase2_publication_locked(document_id)

    def _owned_prior_phase2_files(self, document_id: str, current_job_id: int,
                                  config: DestinationConfig) -> dict[str, str]:
        """Return hashes for files this same document previously published and has not altered."""
        if not config.output_path or not config.images_path:
            return {}
        root = self.phase2_root.resolve()
        output_root = config.output_path.resolve(strict=False)
        images_root = (config.images_path / document_id).resolve(strict=False)
        with self.db() as db:
            rows = db.execute("SELECT id,result FROM jobs WHERE document_id=? AND id<? "
                              "AND status IN ('completed','review') ORDER BY id DESC",
                              (document_id, current_job_id)).fetchall()
        owned: dict[str, str] = {}
        for row in rows:
            try:
                result = json.loads(row["result"] or "{}")
                submitted = result.get("submission_export") or {}
                publication = submitted.get("publication") or {}
                if (publication.get("status") not in {"published", "unchanged"}
                        or publication.get("config_sha256") != config.sha256):
                    continue
                files = publication.get("files") or []
                if not isinstance(files, list):
                    continue
                output_folder = Path(submitted.get("output_folder", "")).resolve(strict=False)
                if not output_folder.is_dir() or not output_folder.is_relative_to(root):
                    continue
                outputs = submitted.get("outputs") or {}
                pptx_info = outputs.get("pptx") or {}
                pptx_source = Path(pptx_info.get("path", "")).resolve(strict=False)
                candidate_hashes: dict[str, str] = {}
                for saved_path in files:
                    if not isinstance(saved_path, str):
                        continue
                    target = Path(saved_path).resolve(strict=False)
                    try:
                        relative_output = target.relative_to(output_root)
                    except ValueError:
                        relative_output = None
                    if relative_output is not None and target.suffix.casefold() == ".xml":
                        digest = publication.get("xml_sha256")
                        if isinstance(digest, str) and len(digest) == 64:
                            candidate_hashes[str(target).casefold()] = digest.casefold()
                        continue
                    if relative_output is not None and target.suffix.casefold() == ".pptx":
                        if (pptx_source.is_file() and pptx_source.is_relative_to(root)
                                and target.is_file()):
                            digest = sha256()
                            with pptx_source.open("rb") as stream:
                                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                                    digest.update(chunk)
                            candidate_hashes[str(target).casefold()] = digest.hexdigest()
                        continue
                    try:
                        relative_image = target.relative_to(images_root)
                    except ValueError:
                        continue
                    if not relative_image.parts:
                        continue
                    for asset in publication.get("assets") or []:
                        if not isinstance(asset, str):
                            continue
                        asset_parts = Path(asset.replace("/", "\\")).parts
                        if (len(asset_parts) >= 3 and asset_parts[0].casefold() == "output_images"
                                and asset_parts[1].casefold() == document_id.casefold()):
                            asset_parts = asset_parts[2:]
                        if tuple(part.casefold() for part in asset_parts) != tuple(
                                part.casefold() for part in relative_image.parts):
                            continue
                        source = (output_folder.joinpath(*asset_parts)).resolve(strict=False)
                        if source.is_file() and source.is_relative_to(output_folder):
                            digest = sha256()
                            with source.open("rb") as stream:
                                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                                    digest.update(chunk)
                            candidate_hashes[str(target).casefold()] = digest.hexdigest()
                        break
                recorded = {str(Path(item).resolve(strict=False)).casefold()
                            for item in files if isinstance(item, str)}
                for path_key, digest in candidate_hashes.items():
                    if path_key in recorded and path_key not in owned:
                        owned[path_key] = digest
            except (OSError, RuntimeError, TypeError, ValueError):
                continue
        return owned

    def _retry_phase2_publication_locked(self, document_id: str) -> dict:
        notification_job = None
        with self.db() as db:
            row = db.execute("""SELECT d.phase,j.id,j.status,j.result FROM documents d JOIN jobs j
                               ON j.id=(SELECT MAX(id) FROM jobs WHERE document_id=d.id)
                               WHERE d.id=?""", (document_id,)).fetchone()
            if not row or row["phase"] != "2" or row["status"] not in {"completed", "review"}:
                return {"status": "not_ready", "error": "The Phase 2 processing output is not ready to publish."}
            result = json.loads(row["result"] or "{}")
            submitted = result.get("submission_export") or {}
            final = result.get("final_export") or {}
            bundle = review_artifact_bundle(self.phase2_root, document_id, row["id"])
            folder = bundle["drafts"] if bundle else Path(submitted.get("output_folder", ""))
            report_path = bundle["report"] if bundle else folder / "processing_report.json"
            if not folder.is_dir() or not report_path.is_file():
                return {"status": "missing", "error": "The saved Phase 2 artifacts or validation report are unavailable."}
            report = json.loads(report_path.read_text(encoding="utf-8"))
            report["eligible"] = not publication_blockers(report)
            config = load_phase2_config(self.phase2_root)
            owned_prior = self._owned_prior_phase2_files(document_id, row["id"], config)
            recovery_dir = (self.phase2_root / "accuracy-review" / "phase-2" / document_id
                            / "recovery" / "prior-delivery")
            publication = publish_phase2_outputs(
                self.phase2_root, config, document_id, folder, report,
                replace_existing=owned_prior, recovery_dir=recovery_dir)
            submitted["publication"] = publication
            result["submission_export"] = submitted
            if result.get("final_export"):
                result["final_export"]["publication"] = publication
                if publication.get("status") in {"published", "unchanged"}:
                    final = result["final_export"]
                    review_required = publication.get("accuracy_review_required", False)
                    final.update(status=report.get("status", "completed"), error="", draft_output=False,
                                 correction_review_required=bool(final.get("correction_review_required") or report.get("review")),
                                 source_review_required=bool(final.get("source_review_required") or review_required),
                                 accuracy_review_required=review_required, archive_ready=True)
            delivered = publication.get("status") in {"published", "unchanged"}
            saved_status = ("review" if delivered and publication.get("accuracy_review_required") else
                            "completed" if delivered else row["status"])
            db.execute("UPDATE jobs SET status=?,result=? WHERE id=?",
                       (saved_status,
                        json.dumps(result, ensure_ascii=False), row["id"]))
            if delivered:
                notification_job = row["id"]
        if notification_job is not None:
            try:
                self.notifications.publication_completed_job(document_id, notification_job)
            except Exception:
                logging.getLogger(__name__).exception(
                    "Completion notification preparation failed after Phase 2 publication for %s", document_id)
        return publication

    def retry_transient_phase2_publications(self) -> list[dict]:
        """Retry only completed, eligible Phase 2 outputs whose prior publish failed transiently."""
        with self.db() as db:
            rows = db.execute("""SELECT d.id,j.id AS job_id,j.status,j.result FROM documents d
                                JOIN jobs j ON j.id=(SELECT MAX(id) FROM jobs WHERE document_id=d.id)
                                WHERE d.phase='2' AND j.status IN ('completed','review')
                                  AND d.id NOT IN (SELECT document_id FROM phase2_cleared_documents)
                                ORDER BY d.created""").fetchall()
        events = []
        for row in rows:
            try:
                result = json.loads(row["result"] or "{}")
            except (TypeError, ValueError):
                continue
            submitted = result.get("submission_export") or {}
            publication = submitted.get("publication") or {}
            if publication.get("status") not in {"unavailable", "failed", "review_required"}:
                continue
            retry = result.get("publication_retry") if isinstance(result.get("publication_retry"), dict) else {}
            attempts = int(retry.get("attempts", 0))
            if attempts >= MAX_PUBLICATION_RETRIES:
                continue
            try:
                due = datetime.fromisoformat(retry.get("next_retry_at", "")) <= datetime.now(timezone.utc)
            except (TypeError, ValueError):
                due = True
            if not due:
                continue

            with self.publication_lock:
                updated = self._retry_phase2_publication_locked(row["id"])
                with self.db() as db:
                    latest = db.execute("SELECT result FROM jobs WHERE id=?", (row["job_id"],)).fetchone()
                    if not latest:
                        continue
                    saved = json.loads(latest["result"] or "{}")
                    current = (saved.get("submission_export") or {}).get("publication") or {}
                    if current.get("status") in {"published", "unchanged"}:
                        saved.pop("publication_retry", None)
                    else:
                        attempts = int(retry.get("attempts", 0)) + 1
                        seconds = min(3600, 15 * (2 ** min(attempts - 1, 8)))
                        saved["publication_retry"] = {
                            "attempts": attempts,
                            "exhausted": attempts >= MAX_PUBLICATION_RETRIES,
                            "last_attempt_at": now(),
                            "next_retry_at": datetime.fromtimestamp(
                                datetime.now(timezone.utc).timestamp() + seconds, timezone.utc
                            ).isoformat(),
                        }
                    db.execute("UPDATE jobs SET result=? WHERE id=?",
                               (json.dumps(saved, ensure_ascii=False), row["job_id"]))
            try:
                if updated.get("status") in {"published", "unchanged"}:
                    self.notifications.publication_completed_job(row["id"], row["job_id"])
                else:
                    with self.db() as db:
                        batch = db.execute("SELECT batch_id FROM bulk_jobs WHERE id=?", (row["id"],)).fetchone()
                    if batch:
                        self.notifications.bulk_completed(batch["batch_id"])
                    else:
                        self.notifications.completed_job(row["id"], row["job_id"])
            except Exception:
                logging.getLogger(__name__).exception(
                    "Completion notification preparation failed after Phase 2 publication retry for %s", row["id"])
            events.append({"document_id": row["id"], **updated})
        return events

    def reconcile_existing_phase2(self, *, notify: bool = True) -> list[dict]:
        """Revalidate saved Phase 2 artifacts and publish eligible results without rerunning AI."""
        events = []
        with self.db() as db:
            rows = db.execute("""SELECT d.id,d.filename,d.source_pptx,d.approved,j.id AS job_id,
                                       j.status,j.result
                                FROM documents d LEFT JOIN jobs j ON j.id=(
                                    SELECT MAX(id) FROM jobs WHERE document_id=d.id)
                                WHERE d.phase='2'
                                  AND d.id NOT IN (SELECT document_id FROM phase2_cleared_documents)
                                ORDER BY d.created""").fetchall()
        config = load_phase2_config(self.phase2_root)
        for row in rows:
            document_id = row["id"]
            pdf, deck = self.source(document_id), self.paired_source(document_id)
            label = {"document_id": document_id, "folder": document_id}
            if not row["source_pptx"]:
                state = "excluded_synthetic" if "compliance-" in row["filename"].casefold() else "ambiguous"
                events.append({**label, "status": state,
                               "error": "The Phase 2 record has no paired PowerPoint source; no migration was guessed."})
                continue
            if (not safe_document_id(document_id) or not safe_file_name(row["filename"])
                    or not safe_file_name(row["source_pptx"])):
                events.append({**label, "status": "ambiguous", "error": "The saved source metadata is not a safe document pair."})
                continue
            if not stable_file(pdf) or not stable_file(deck):
                events.append({**label, "status": "missing_source",
                               "error": "The original PDF or PowerPoint is missing from application storage."})
                continue
            try:
                self.save_phase2_input_pair(document_id, pdf, deck, row["filename"], row["source_pptx"])
            except (OSError, ValueError) as error:
                events.append({**label, "status": "conflict", "error": str(error)})
                continue
            if row["status"] not in {"completed", "review"}:
                events.append({**label, "status": "outputs_pending",
                               "error": "The Phase 2 pair is synchronized; processing has not completed."})
                continue
            try:
                result = json.loads(row["result"] or "{}")
            except (TypeError, ValueError):
                events.append({**label, "status": "invalid_history",
                               "error": "The saved Phase 2 job result is not readable."})
                continue
            submitted = result.get("submission_export") or {}
            bundle = review_artifact_bundle(self.phase2_root, document_id, row["job_id"])
            output_folder = bundle["drafts"] if bundle else Path(submitted.get("output_folder", ""))
            report_path = (bundle["report"] if bundle else output_folder / "processing_report.json")
            if not output_folder.is_dir() or not report_path.is_file():
                events.append({**label, "status": "missing_output",
                               "error": "The saved artifact pair or its validation report is missing."})
                continue
            try:
                report = json.loads(report_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                events.append({**label, "status": "invalid_report",
                               "error": "The saved artifact validation report is unreadable."})
                continue
            publication = publish_phase2_outputs(self.phase2_root, config, document_id,
                                                  output_folder, report,
                                                  replace_existing=self._owned_prior_phase2_files(
                                                      document_id, row["job_id"], config),
                                                  recovery_dir=(self.phase2_root / "accuracy-review" / "phase-2"
                                                                / document_id / "recovery" / "prior-delivery"))
            submitted["publication"] = publication
            submitted["status"] = report.get("status")
            submitted["output_folder"] = str(submitted.get("output_folder") or output_folder.parent)
            result["submission_export"] = submitted
            final = result.get("final_export") or {}
            delivered = publication.get("status") in {"published", "unchanged"}
            review_required = publication.get("accuracy_review_required", accuracy_review_required(report))
            final.update({
                "publication": publication,
                "status": report.get("status", final.get("status")),
                "error": "" if delivered else publication.get("error", ""),
                "draft_output": not delivered,
                "correction_review_required": bool(final.get("correction_review_required") or report.get("review")),
                "source_review_required": bool(final.get("source_review_required") or review_required),
                "accuracy_review_required": review_required,
                "archive_ready": bool(delivered or final.get("archive_ready")),
            })
            result["final_export"] = final
            saved_status = ("review" if delivered and review_required else "completed" if delivered else row["status"])
            with self.db() as db:
                db.execute("UPDATE jobs SET status=?,result=? WHERE id=?",
                           (saved_status, json.dumps(result, ensure_ascii=False),
                            row["job_id"]))
            if delivered and notify:
                try:
                    self.notifications.publication_completed_job(document_id, row["job_id"])
                except Exception:
                    logging.getLogger(__name__).exception(
                        "Completion notification preparation failed after Phase 2 recovery for %s", document_id)
            events.append({**label, **publication})
        return events

    @staticmethod
    def phase_output_path(output: Path, phase: str | int) -> Path:
        if output.parent.name not in {"phase-1", "phase-2"} and str(phase) == "1":
            return output
        project_root = output.parent.parent if output.parent.name in {"phase-1", "phase-2"} else output.parent
        return project_root / f"phase-{phase}" / "output"

    @staticmethod
    def document_export_path(output: Path, phase: str, filename: str, bulk_path: str | None) -> Path:
        from reporting.exports import output_stem

        return Workspace.phase_output_path(output, phase) / (bulk_path or output_stem(filename))

    def ocr_preference(self, owner: str) -> str:
        with self.db() as db:
            row = db.execute("SELECT engine FROM ocr_preferences WHERE owner=?", (owner,)).fetchone()
        return row["engine"] if row else (self.settings.ocr_backend if self.settings.ocr_backend in ENGINE_MODES else "automatic")

    def set_ocr_preference(self, owner: str, engine: str) -> None:
        if engine not in ENGINE_MODES:
            raise ValueError("Choose Automatic, GLM-OCR or PaddleOCR.")
        with self.db() as db:
            db.execute("INSERT INTO ocr_preferences VALUES (?, ?) ON CONFLICT(owner) DO UPDATE SET engine=excluded.engine",
                       (owner, engine))

    def enqueue_presentation(self, filename: str, stream: BinaryIO, owner: str, phase: str,
                             *, document_id: str | None = None) -> str:
        if phase not in {"1", "2"}:
            raise ValueError("Choose Phase 1 or Phase 2.")
        input_path = self.save_phase_input(filename, stream, phase, document_id=document_id)
        job_id = uuid4().hex
        output_folder = self.phase_history_dir(phase) / "PowerPoint" / input_path.stem / job_id
        with self.db() as db:
            db.execute("INSERT INTO presentation_jobs(id, owner, phase, filename, input_path, output_folder, "
                       "status, created, document_id) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?)",
                       (job_id, owner, phase, filename, str(input_path), str(output_folder), now(), document_id))
        try:
            future = self.worker.submit(run_pptx_job, self.root, input_path, output_folder,
                                        job_id, json.dumps(self.settings.to_dict()))
        except RuntimeError:
            self._presentation_worker_failed(job_id)
        else:
            future.add_done_callback(lambda task: self._check_presentation_worker(task, job_id))
        return job_id

    def _check_presentation_worker(self, task: Future, job_id: str) -> None:
        if task.cancelled() or task.exception() is not None:
            self._presentation_worker_failed(job_id)

    def _presentation_worker_failed(self, job_id: str) -> None:
        with self.db() as db:
            db.execute("UPDATE presentation_jobs SET status='failed', finished=?, error=?, progress=? WHERE id=?",
                       (now(), "The proofreading worker stopped. Restart the workspace and upload again.",
                        json.dumps({"stage": "failed", "message": "Proofreading worker stopped"}), job_id))

    @staticmethod
    def _public_presentation(row: sqlite3.Row) -> dict:
        item = dict(row)
        item.pop("owner", None)
        item.pop("input_path", None)
        item.pop("output_folder", None)
        progress = item.pop("progress", None)
        result = item.pop("result", None)
        item["progress"] = json.loads(progress) if progress else None
        item["result"] = json.loads(result) if result else None
        return item

    def get_presentation(self, job_id: str, owner: str) -> dict | None:
        with self.db() as db:
            row = db.execute("SELECT * FROM presentation_jobs WHERE id=? AND owner=?", (job_id, owner)).fetchone()
        return self._public_presentation(row) if row else None

    def presentation_source(self, job_id: str, owner: str) -> Path | None:
        with self.db() as db:
            row = db.execute("SELECT phase, input_path FROM presentation_jobs WHERE id=? AND owner=?",
                             (job_id, owner)).fetchone()
        if row:
            path = Path(row["input_path"]).resolve()
            allowed = [self.phase_input_dir(row["phase"]).resolve()]
            if str(row["phase"]) == "1":
                allowed.append((self._legacy_phase1_root() / "input").resolve())
                allowed.append(self.phase_input_history_dir("1").resolve())
            if any(path.is_relative_to(root) for root in allowed) and path.is_file():
                return path
        return None

    def presentation_download(self, job_id: str, owner: str) -> Path | None:
        with self.db() as db:
            row = db.execute("SELECT phase, output_folder, status, result FROM presentation_jobs "
                             "WHERE id=? AND owner=?", (job_id, owner)).fetchone()
        return self._presentation_output(row, json.loads(row["result"])) if row and row["result"] else None

    def _presentation_output(self, row, result: dict) -> Path | None:
        filename = result.get("output_filename")
        if row["status"] != "completed" or not result.get("validation", {}).get("valid") or not filename:
            return None
        folder = Path(row["output_folder"]).resolve()
        output = (folder / filename).resolve()
        allowed = [self.phase_output_dir(row["phase"]).resolve(), self.phase_history_dir(row["phase"]).resolve()]
        if legacy := self.legacy_phase_output_dir(row["phase"]):
            allowed.append(legacy.resolve())
        safe_root = any(folder.is_relative_to(root) for root in allowed)
        return output if safe_root and output.is_relative_to(folder) and output.is_file() else None

    def presentations(self, owner: str) -> list[dict]:
        with self.db() as db:
            rows = db.execute("SELECT * FROM presentation_jobs WHERE owner=? ORDER BY created DESC LIMIT 100",
                              (owner,)).fetchall()
        items = []
        for row in rows:
            item = self._public_presentation(row)
            if item["result"] and self._presentation_output(row, item["result"]):
                item["pptx_download_url"] = f"/api/presentations/{item['id']}/download"
            items.append(item)
        return items

    @staticmethod
    def _stream_sha256(stream: BinaryIO) -> str:
        position = stream.tell()
        stream.seek(0)
        digest = sha256()
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
        stream.seek(position)
        return digest.hexdigest()

    def upload(self, filename: str, stream: BinaryIO, previous_id: str | None, owner: str,
               *, phase: str = "2", engine: str | None = None, language: str | None = None,
               defer: bool = False, presentation=None, upload_key: str | None = None) -> str:
        if phase not in {"1", "2"}:
            raise ValueError("Choose Phase 1 or Phase 2.")
        content_key, content_hashes = None, None
        if phase == "2":
            pdf_hash = self._stream_sha256(stream)
            pptx_hash = self._stream_sha256(presentation[1]) if presentation else None
            content_hashes = pdf_hash, pptx_hash
            content_key = phase2_pair_key(pdf_hash, pptx_hash) if pptx_hash else phase2_pdf_key(pdf_hash)
        filename = Path(filename).name
        document_id = uuid4().hex
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if content_key:
                existing_id = self.find_phase2_duplicate(db, content_key, *content_hashes)
                if existing_id:
                    existing = db.execute("SELECT owner FROM documents WHERE id=?", (existing_id,)).fetchone()
                    if existing and existing["owner"] in {owner, LOCAL_PHASE2_OWNER}:
                        return existing_id
                    raise Phase2DuplicateSubmission("This unchanged pair has already been submitted in Phase 2.")
            if upload_key and (existing := db.execute("""SELECT id FROM documents WHERE owner=? AND phase=? AND upload_key=?
                                                        AND id NOT IN (SELECT document_id FROM phase2_cleared_documents)""",
                                                      (owner, phase, upload_key)).fetchone()):
                return existing["id"]
            if phase == "2" and presentation:
                stem = Path(filename).stem
                if safe_document_id(stem):
                    document_id = stem if not db.execute("SELECT 1 FROM documents WHERE id=?", (stem,)).fetchone() else (
                        f"{stem[:88]}-{document_id[:8]}")
            source = self.source(document_id)
            input_dir = self.phase_input_dir(phase) / document_id
            input_path = input_dir / filename
            if input_path.exists():
                input_path = input_dir / f"{Path(filename).stem}_{document_id[:8]}{Path(filename).suffix}"
            db.execute("INSERT INTO documents(id, filename, created, previous_id, owner, phase, source_pptx, upload_key, content_key) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (document_id, filename, now(), previous_id, owner, phase,
                        presentation[0] if presentation else None, upload_key, content_key))
            source.parent.mkdir()
            input_dir.mkdir(parents=True, exist_ok=True)
            input_deck = input_dir / PureWindowsPath(presentation[0]).name if presentation else None
            try:
                with source.open("xb") as output, input_path.open("xb") as phase_input:
                    while chunk := stream.read(1024 * 1024):
                        output.write(chunk)
                        phase_input.write(chunk)
                if presentation:
                    pptx_name, pptx_stream = presentation
                    with self.paired_source(document_id).open("xb") as paired:
                        while chunk := pptx_stream.read(1024 * 1024):
                            paired.write(chunk)
                    pptx_stream.seek(0)
                    self.save_phase_input(pptx_name, pptx_stream, phase, document_id=document_id)
            except OSError:
                source.unlink(missing_ok=True)
                self.paired_source(document_id).unlink(missing_ok=True)
                source.parent.rmdir()
                input_path.unlink(missing_ok=True)
                if input_deck:
                    input_deck.unlink(missing_ok=True)
                raise
            job = self._create_job(db, document_id, engine, language, status="uploaded" if defer else "queued")
        if not defer:
            self._submit(document_id, job, phase=phase)
        return document_id

    def owns(self, document_id: str, owner: str | None) -> bool:
        with self.db() as db:
            return db.execute("SELECT 1 FROM documents WHERE id=? AND (owner=? OR owner=?)",
                              (document_id, owner, LOCAL_PHASE2_OWNER)).fetchone() is not None

    def owns_batch(self, owner: str | None) -> bool:
        with self.db() as db:
            return db.execute("SELECT 1 FROM local_profile WHERE id=1 AND batch_owner=?", (owner,)).fetchone() is not None

    def documents(self, owner: str) -> list[dict]:
        with self.db() as db:
            # Workspaces created before browser ownership were local to one user.
            db.execute("UPDATE local_profile SET batch_owner=? WHERE id=1 AND batch_owner IS NULL", (owner,))
            db.execute("UPDATE documents SET owner=? WHERE owner IS NULL", (owner,))
            return [dict(row) for row in db.execute("""
                SELECT d.id, d.filename, d.created, d.previous_id, d.approved, d.phase, d.source_pptx,
                       json_extract(j.result, '$.final_export.status') AS final_status,
                       json_extract(j.result, '$.submission_export.publication.status') AS publication_status,
                       json_extract(j.result, '$.submission_export.publication.delivery_status') AS publication_delivery_status,
                       j.id AS job_id, j.status, j.control, j.done, j.total
                FROM documents d JOIN jobs j ON j.id =
                    (SELECT MAX(id) FROM jobs WHERE document_id=d.id)
                WHERE (d.owner=? OR d.owner=?) AND d.bulk_path IS NULL ORDER BY d.created DESC
            """, (owner, LOCAL_PHASE2_OWNER))]

    def get(self, document_id: str) -> dict | None:
        with self.db() as db:
            row = db.execute("SELECT * FROM documents WHERE id=?", (document_id,)).fetchone()
            if row is None:
                return None
            jobs = db.execute("""
                SELECT id, status, control, created, started, finished, done, total, error, settings,
                       json_extract(result, '$.final_export') AS final_json,
                       json_extract(result, '$.submission_export.publication') AS publication_json,
                       COALESCE(json_extract(result, '$.processing'),
                           CASE WHEN json_type(result, '$.stage')='text' THEN result END) AS stage_json
                FROM jobs WHERE document_id=? ORDER BY id DESC
            """, (document_id,))
            review = db.execute("""
                SELECT created, reviewer, approved FROM reviews WHERE document_id=?
                ORDER BY id DESC LIMIT 1
            """, (document_id,)).fetchone()
            public_jobs = []
            for job in jobs:
                state = dict(job)
                stage_data = state.pop("stage_json")
                final_data = state.pop("final_json")
                publication_data = state.pop("publication_json")
                if final_data:
                    state["final_export"] = json.loads(final_data)
                if publication_data:
                    state["publication"] = json.loads(publication_data)
                config = json.loads(state.pop("settings"))
                state["ocr_selection"] = {key: config.get(key) for key in (
                    "ocr_backend", "ocr_automatic_primary", "ocr_automatic_secondary", "ocr_automatic_tertiary",
                    "glm_ocr_model", "paddle_vl_model", "ocr_language", "paddle_ocr_lang", "paddle_ocr_unknown_lang")}
                if stage_data:
                    state["processing"] = json.loads(stage_data)
                    if state["status"] == "failed":
                        for phase in state["processing"].get("phases", {}).values():
                            if phase["status"] == "running":
                                elapsed = datetime.fromisoformat(state["finished"]) - datetime.fromisoformat(phase["at"])
                                phase.update(status="failed", seconds=max(0, elapsed.total_seconds()))
                public_jobs.append(state)
            document = dict(row)
            document.pop("owner")
            document.pop("upload_key")
            document.pop("bulk_path")
            return {**document, "jobs": public_jobs, "review": dict(review) if review else None}

    def enqueue(self, document_id: str, *, layout_only: bool = False, engine: str | None = None,
                language: str | None = None) -> bool:
        if self.bulk.contains(document_id):
            if layout_only:
                return self.bulk.refresh_layout(document_id)
            return self.bulk.retry(document_id, engine=engine, language=language)
        retry_pages = []
        with self.db() as db:
            previous = None
            document = db.execute("SELECT phase,source_pptx FROM documents WHERE id=?", (document_id,)).fetchone()
            if document is None:
                return False
            if not layout_only and document["source_pptx"]:
                prior_review = db.execute("""
                    SELECT id,result FROM jobs WHERE document_id=? AND status='review'
                    ORDER BY id DESC LIMIT 1
                """, (document_id,)).fetchone()
                if prior_review is not None:
                    try:
                        prior_result = json.loads(prior_review["result"] or "{}")
                        final = prior_result.get("final_export") or {}
                        review = final.get("source_review") or {}
                        if review.get("blocking_pages") or review.get("issues") or review.get("items"):
                            source_path = self.root / document_id / str(prior_review["id"]) / "ir" / "source.json"
                            ir = ir_from_dict(json.loads(source_path.read_text(encoding="utf-8")))
                            from quality.source_validation import reconcile_native_reading_order

                            pages = set(review.get("blocking_pages", []))
                            for key in ("items", "issues", "checks"):
                                pages.update(item["page"] for item in review.get(key, [])
                                             if isinstance(item, dict) and item.get("page")
                                             and item.get("status", "recoverable_error") in {
                                                 "recoverable_error", "critical_error", "validation_not_executed"})
                            pages.update(reconcile_native_reading_order(ir).get("unresolved_pages", []))
                            retry_pages = sorted({int(page) for page in pages if str(page).isdigit()})
                    except (OSError, TypeError, ValueError, KeyError):
                        retry_pages = []
            if layout_only:
                previous = db.execute("""SELECT id, settings FROM jobs WHERE document_id=? AND status='completed'
                                         ORDER BY id DESC LIMIT 1""", (document_id,)).fetchone()
                if previous is None:
                    return False
            if not layout_only:
                pending = db.execute("UPDATE jobs SET status='queued' WHERE document_id=? AND status='uploaded' "
                                     "RETURNING id", (document_id,)).fetchone()
            else:
                pending = None
            job = pending["id"] if pending else self._create_job(db, document_id, engine, language)
            if job is None:
                return False
            if previous is not None:
                db.execute("UPDATE jobs SET settings=? WHERE id=?", (previous["settings"], job))
            elif retry_pages:
                settings_row = db.execute("SELECT settings FROM jobs WHERE id=?", (job,)).fetchone()
                settings = json.loads(settings_row["settings"])
                settings["ocr_retry_pages"] = sorted({int(page) for page in retry_pages
                                                       if str(page).isdigit() and int(page) > 0})
                db.execute("UPDATE jobs SET settings=? WHERE id=?", (json.dumps(settings), job))
            db.execute("UPDATE documents SET approved=0 WHERE id=?", (document_id,))
        self._submit(document_id, job, previous["id"] if previous is not None else None,
                     phase=document["phase"])
        return True

    def _create_job(self, db: sqlite3.Connection, document_id: str, engine: str | None = None,
                    language: str | None = None, *, status: str = "queued",
                    settings: Settings | None = None) -> int | None:
        if settings is None:
            phase_row = db.execute("SELECT phase FROM documents WHERE id=?", (document_id,)).fetchone()
            phase_snapshot = load_phase2_config(self.phase2_root, check_writable=False).snapshot() \
                if phase_row and phase_row["phase"] == "2" else {}
            document_language = language if language in {"auto", "en", "ar", "ar-en"} else None
            if document_language in {"ar", "ar-en"}:
                engine = "automatic"
            paddle_language = self.settings.paddle_ocr_lang
            if language is not None and language != "auto":
                paddle_language = "" if document_language else language
            settings = replace(self.settings, ocr_backend=engine or self.settings.ocr_backend,
                               ocr_language=document_language or self.settings.ocr_language,
                               paddle_ocr_lang=paddle_language, **phase_snapshot)
        cursor = db.execute("""
            INSERT INTO jobs(document_id, status, created, settings)
            SELECT ?, ?, ?, ? WHERE NOT EXISTS(
                SELECT 1 FROM jobs WHERE document_id=? AND status IN ('queued','running','paused'))
        """, (document_id, status, now(), json.dumps(settings.to_dict()), document_id))
        return cursor.lastrowid if cursor.rowcount else None

    def control_job(self, document_id: str, job_id: int, action: str) -> dict | None:
        """Apply a cooperative control to exactly one persisted job."""
        submit = False
        kick_bulk = False
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT j.status,j.control,d.phase,d.bulk_path FROM jobs j
                                JOIN documents d ON d.id=j.document_id
                                WHERE j.id=? AND j.document_id=?""", (job_id, document_id)).fetchone()
            if not row:
                return None
            status, control = row["status"], row["control"]
            if action == "pause" and status == "running" and control == "run":
                db.execute("UPDATE jobs SET control='pause' WHERE id=?", (job_id,))
            elif action == "resume" and status == "paused":
                db.execute("UPDATE jobs SET control='run',status='running' WHERE id=?", (job_id,))
            elif action == "resume" and status == "stopped":
                if row["bulk_path"]:
                    kick_bulk = self.bulk.schedule_checkpoint_resume(db, document_id)
                    if not kick_bulk:
                        return {"accepted": False, "status": status}
                else:
                    db.execute("UPDATE jobs SET status='queued',control='run',finished=NULL,error=NULL WHERE id=?",
                               (job_id,))
                    submit = True
            elif action == "stop" and status == "queued":
                db.execute("UPDATE jobs SET status='stopped',control='stop',finished=? WHERE id=?",
                           (now(), job_id))
            elif action == "stop" and status in {"running", "paused"} and control not in {"stop", "cancel"}:
                db.execute("UPDATE jobs SET control='stop' WHERE id=?", (job_id,))
            elif action == "cancel" and status in {"queued", "stopped"}:
                db.execute("UPDATE jobs SET status='canceled',control='cancel',finished=? WHERE id=?",
                           (now(), job_id))
            elif action == "cancel" and status in {"running", "paused"} and control != "cancel":
                db.execute("UPDATE jobs SET control='cancel' WHERE id=?", (job_id,))
            else:
                return {"accepted": False, "status": status, "control": control}
        if submit:
            self._submit(document_id, job_id, phase=row["phase"])
        if kick_bulk:
            self.bulk.kick()
        return {"accepted": True, "status": "queued" if submit or kick_bulk else status,
                "control": action}

    def _submit(self, document_id: str, job: int, layout_from: int | None = None, *, phase: str = "2",
                resume: bool = False, on_done=None) -> bool:
        run_token = uuid4().hex
        with self.db() as db:
            claimed = db.execute("UPDATE jobs SET run_token=? WHERE id=? AND status='queued' AND control='run'",
                                 (run_token, job))
        if not claimed.rowcount:
            return False

        def finished(task):
            automatically_retried = False
            try:
                self._check_worker(task, job, run_token)
            finally:
                # BulkQueue has its own bounded retry policy. Single processing
                # and the local Phase 2 watcher use this path so a recoverable
                # source finding gets one page-targeted automatic attempt too.
                if phase == "2" and on_done is None:
                    try:
                        automatically_retried = self._schedule_phase2_recovery(document_id, job)
                    except Exception:
                        logging.getLogger(__name__).exception(
                            "Automatic Phase 2 recovery could not be scheduled for %s", document_id)
                try:
                    # Notify once the bounded recovery settles instead of
                    # sending an interim review email for the first attempt.
                    if phase == "2" and not automatically_retried:
                        self.finalize_phase2_document(document_id)
                    if not automatically_retried and on_done is None:
                        with self.db() as db:
                            row = db.execute("SELECT document_id FROM jobs WHERE id=?", (job,)).fetchone()
                        if row:
                            self.notifications.completed_job(row["document_id"], job)
                except Exception:
                    logging.getLogger(__name__).exception(
                        "Completion notification preparation failed for document %s, job %s", document_id, job)
                if on_done:
                    try:
                        on_done()
                    except Exception:
                        logging.getLogger(__name__).exception(
                            "Completion callback failed for document %s, job %s", document_id, job)

        try:
            owned_prior_files = {}
            if phase == "2":
                owned_prior_files = self._owned_prior_phase2_files(
                    document_id, job, load_phase2_config(self.phase2_root))
            future = self.worker.submit(self._process, self.root, self.output, document_id, job, layout_from,
                                        phase, resume, run_token, self.phase2_root, owned_prior_files)
        except RuntimeError:
            self._worker_failed(job, run_token)
            return False
        else:
            future.add_done_callback(finished)
            return True

    def finalize_phase2_document(self, document_id: str) -> dict:
        """Publish the best complete attempt after automatic recovery has settled."""
        with self.publication_lock:
            with self.db() as db:
                rows = db.execute("""SELECT j.id,j.status,j.result FROM jobs j JOIN documents d
                                     ON d.id=j.document_id WHERE j.document_id=? AND d.phase='2'
                                     AND d.id NOT IN (SELECT document_id FROM phase2_cleared_documents)
                                     ORDER BY j.id DESC""", (document_id,)).fetchall()
            if not rows or rows[0]["status"] not in {"finalizing", "completed", "review", "failed"}:
                return {"status": "not_ready"}

            candidates = []
            for row in rows:
                try:
                    result = json.loads(row["result"] or "{}")
                    folder = Path((result.get("submission_export") or {})["output_folder"])
                    report = json.loads((folder / "processing_report.json").read_text(encoding="utf-8"))
                except (KeyError, OSError, TypeError, ValueError):
                    continue
                outputs = report.get("outputs") or {}
                if not all(isinstance(outputs.get(kind), dict) and outputs[kind].get("valid")
                           for kind in ("xml", "pptx")):
                    continue
                summary = (report.get("source_validation") or {}).get("summary") or {}
                try:
                    findings = sum(int(summary.get(kind, 0)) for kind in
                                   ("critical_errors", "recoverable_errors", "not_executed"))
                except (TypeError, ValueError):
                    findings = 10**9
                score = (report.get("status") in {"completed", "completed_with_warnings"},
                         -findings, row["id"])
                candidates.append((score, row, result, folder, report))

            publication = {"status": "not_ready", "error": "No complete validated XML and PowerPoint pair is available."}
            chosen = None
            config = load_phase2_config(self.phase2_root)
            for _, row, result, folder, report in sorted(candidates, key=lambda item: item[0], reverse=True):
                publication = publish_phase2_outputs(
                    self.phase2_root, config, document_id, folder, report,
                    replace_existing=self._owned_prior_phase2_files(document_id, rows[0]["id"], config),
                    recovery_dir=(self.phase2_root / "accuracy-review" / "phase-2" / document_id
                                  / "recovery" / "prior-delivery"))
                if publication.get("status") in {"published", "unchanged"}:
                    chosen = row, result, report
                    break
                if publication.get("status") in {"unavailable", "conflict"}:
                    break

            latest = rows[0]
            latest_result = json.loads(latest["result"] or "{}")
            provisional_status = latest_result.pop("phase2_provisional_status", latest["status"])
            submitted = latest_result.setdefault("submission_export", {})
            final = latest_result.setdefault("final_export", {})
            submitted["publication"] = publication
            final["publication"] = publication
            if chosen:
                chosen_row, chosen_result, chosen_report = chosen
                selected_export = chosen_result.get("submission_export") or {}
                submitted.update({"outputs": selected_export.get("outputs"),
                                  "output_folder": selected_export.get("output_folder"),
                                  "selected_job_id": chosen_row["id"]})
                selected_final = chosen_result.get("final_export") or {}
                final.update({key: selected_final.get(key) for key in
                              ("source_review", "source_validation", "review", "slides", "slide_analysis",
                               "warnings", "source_warnings")})
                final.update(status=chosen_report.get("status", "completed"), error="", draft_output=False,
                             archive_ready=True,
                             source_review_required=bool(publication.get("accuracy_review_required")),
                             accuracy_review_required=bool(publication.get("accuracy_review_required")))
            with self.db() as db:
                db.execute("UPDATE jobs SET status=?,result=? WHERE id=?",
                           ("review" if chosen and publication.get("accuracy_review_required") else
                            "completed" if chosen else provisional_status,
                            json.dumps(latest_result, ensure_ascii=False), latest["id"]))
            return publication

    def recover_pending_phase2_finalizations(self) -> list[dict]:
        """Finish an attempt interrupted between worker completion and final publication."""
        with self.db() as db:
            rows = db.execute("""SELECT j.id AS job_id,j.document_id FROM jobs j JOIN documents d
                                 ON d.id=j.document_id WHERE j.status='finalizing' AND d.phase='2'
                                 AND d.id NOT IN (SELECT document_id FROM phase2_cleared_documents)
                                 ORDER BY j.id""").fetchall()
        events = []
        for row in rows:
            document_id, job_id = row["document_id"], row["job_id"]
            try:
                if self.bulk.contains(document_id):
                    self.bulk._finished(document_id)
                    events.append({"document_id": document_id, "status": "bulk_resumed"})
                elif self._schedule_phase2_recovery(document_id, job_id):
                    events.append({"document_id": document_id, "status": "retry_queued"})
                else:
                    publication = self.finalize_phase2_document(document_id)
                    self.notifications.completed_job(document_id, job_id)
                    events.append({"document_id": document_id, **publication})
            except Exception:
                logging.getLogger(__name__).exception("Phase 2 finalization recovery failed for %s", document_id)
                events.append({"document_id": document_id, "status": "failed"})
        return events

    def _schedule_phase2_recovery(self, document_id: str, job_id: int) -> bool:
        """Queue one automatic, page-targeted retry for recoverable Phase 2 findings."""
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT d.phase,j.id,j.status,j.result,j.settings,j.total FROM documents d
                                JOIN jobs j ON j.document_id=d.id WHERE d.id=?
                                AND d.id NOT IN (SELECT document_id FROM phase2_cleared_documents)
                                ORDER BY j.id DESC LIMIT 1""", (document_id,)).fetchone()
            if not row or row["id"] != job_id or row["phase"] != "2" or row["status"] not in {"review", "finalizing"}:
                return False
            # BulkQueue tracks retries and ownership in bulk_jobs, so leave its
            # established policy in charge and never create a competing retry.
            if db.execute("SELECT 1 FROM bulk_jobs WHERE id=?", (document_id,)).fetchone():
                return False
            attempts = 0
            for prior in db.execute("SELECT settings FROM jobs WHERE document_id=? AND id<=?",
                                    (document_id, job_id)):
                try:
                    settings = json.loads(prior["settings"] or "{}")
                except (TypeError, ValueError):
                    continue
                attempts += bool(settings.get("ocr_retry_pages"))
            if attempts >= 1 or not self.settings.ocr_enabled:
                return False
            try:
                result = json.loads(row["result"] or "{}")
            except (TypeError, ValueError):
                return False
            if result.get("phase2_provisional_status", row["status"]) != "review":
                return False
            final = result.get("final_export") or {}
            review = final.get("source_review") or {}
            source_validation = final.get("source_validation") or {}
            if not review or (source_validation.get("summary") or {}).get("recoverable_errors", 0) <= 0:
                return False

            page_count = max(0, int(row["total"] or (result.get("processing") or {}).get("total") or 0))
            pages = {int(page) for page in review.get("blocking_pages", []) if str(page).isdigit()}

            def collect(value):
                if isinstance(value, dict):
                    if value.get("status", "recoverable_error") in {
                            "recoverable_error", "critical_error", "validation_not_executed"}:
                        evidence = value.get("evidence")
                        page = value.get("page") or (evidence.get("page") if isinstance(evidence, dict) else None)
                        if isinstance(page, int) or (isinstance(page, str) and page.isdigit()):
                            pages.add(int(page))
                    for key in ("evidence", "items", "issues", "checks", "pages"):
                        collect(value.get(key))
                elif isinstance(value, list):
                    for item in value:
                        collect(item)

            for key in ("items", "issues", "checks"):
                collect(review.get(key))
            retry_pages = tuple(sorted(page for page in pages if page > 0 and (not page_count or page <= page_count)))
            if not retry_pages:
                return False

            try:
                original_settings = Settings(**json.loads(row["settings"]))
            except (TypeError, ValueError):
                return False
            if not original_settings.ocr_enabled:
                return False
            settings = replace(original_settings, ocr_backend="automatic", ocr_retry_pages=retry_pages)
            retry_id = self._create_job(db, document_id, settings=settings)
            if retry_id is None:
                return False
            # The worker looks for a saved review or completed attempt to reuse.
            # Commit that status together with the retry's page targets before submitting it.
            db.execute("UPDATE jobs SET status='review' WHERE id=? AND status='finalizing'", (job_id,))
            db.execute("UPDATE documents SET approved=0 WHERE id=?", (document_id,))

        queued = self._submit(document_id, retry_id, phase="2")
        if queued:
            logging.getLogger(__name__).info(
                "Queued bounded Phase 2 source recovery for %s on pages %s", document_id, list(retry_pages))
        return queued

    def _check_worker(self, task: Future, job: int, run_token: str) -> None:
        if task.cancelled() or task.exception() is not None:
            self._worker_failed(job, run_token)

    def _worker_failed(self, job: int, run_token: str) -> None:
        stamp = now()
        message = "The processing worker stopped. Restart the workspace and retry."
        with self.db() as db:
            row = db.execute("SELECT status,result,run_token FROM jobs WHERE id=?", (job,)).fetchone()
            if not row:
                return
            if row["run_token"] != run_token:
                return
            if row["status"] not in {"queued", "running", "paused"}:
                return
            try:
                result = json.loads(row["result"] or "{}")
            except (TypeError, ValueError):
                result = {}
            snapshot = result.get("processing") if isinstance(result.get("processing"), dict) else {}
            phases = snapshot.get("phases") if isinstance(snapshot.get("phases"), dict) else {}
            for phase in phases.values():
                if phase.get("status") == "running":
                    phase.update(status="failed", at=stamp)
            history = snapshot.get("history") if isinstance(snapshot.get("history"), list) else []
            snapshot.update(stage="failed", state="failed", error=message, finished=stamp,
                            history=[*history[-29:], {"stage": "failed", "state": "failed",
                                                     "error": message, "at": stamp}])
            result.update(processing=snapshot, error=message)
            db.execute("UPDATE jobs SET status='failed', finished=?, error=?, result=? WHERE id=? AND run_token=?",
                       (stamp, message, json.dumps(result), job, run_token))

    @staticmethod
    def _process(root: Path, output: Path, document_id: str, job: int, layout_from: int | None = None,
                 phase: str = "2", resume: bool = False, run_token: str | None = None,
                 phase2_root: Path | None = None,
                 owned_prior_files: dict[str, str] | None = None) -> None:
        run = root / document_id / str(job)
        with connect(root) as db:
            prior = db.execute("SELECT settings,result FROM jobs WHERE id=?", (job,)).fetchone()
            info = db.execute("SELECT filename,source_pptx,title,lang,approved,bulk_path FROM documents WHERE id=?",
                              (document_id,)).fetchone()
            previous_result = (db.execute("SELECT result FROM jobs WHERE id=? AND document_id=? AND status='completed'",
                                          (layout_from, document_id)).fetchone() if layout_from is not None else None)
            started = db.execute("UPDATE jobs SET status='running', started=COALESCE(started,?) "
                                 "WHERE id=? AND status='queued' AND control='run' AND run_token=?",
                                 (now(), job, run_token))
            if not started.rowcount:
                return
        settings = Settings(**json.loads(prior["settings"]))
        previous_ir = None
        previous_execution_evidence = None
        if settings.ocr_retry_pages:
            with connect(root) as db:
                previous_attempt = db.execute(
                    "SELECT id,result,settings FROM jobs WHERE document_id=? AND id<? "
                    "AND status IN ('review','completed') ORDER BY id DESC LIMIT 1", (document_id, job)).fetchone()
            if previous_attempt:
                try:
                    old_settings = Settings(**json.loads(previous_attempt["settings"] or "{}"))
                    if page_reuse_settings_compatible(old_settings, settings):
                        previous_run = root / document_id / str(previous_attempt["id"])
                        previous_ir_path = previous_run / "ir" / "source.json"
                        candidate_ir = ir_from_dict(json.loads(previous_ir_path.read_text(encoding="utf-8")))
                        expected = extraction_settings_fingerprint(settings)
                        source_path = run.parent / "source.pdf"
                        source_hash_matches = candidate_ir.meta.get("source_sha256") == file_key(source_path)
                        if source_hash_matches:
                            # Older production IR fingerprints used a different
                            # hash recipe. The exact PDF hash and the complete
                            # extraction settings (apart from the targeted OCR
                            # override) were checked above, so the IR is safe to
                            # reuse for pages outside this retry's target set.
                            candidate_ir.meta["targeted_reuse_verified_by_workspace"] = True
                            previous_ir = candidate_ir
                            previous_result = json.loads(previous_attempt["result"] or "{}")
                            previous_execution_evidence = previous_result.get("execution_evidence")
                except (OSError, TypeError, ValueError, KeyError):
                    previous_ir = None
                    previous_execution_evidence = None
        paired = info["source_pptx"] is not None
        history = deque(maxlen=30)
        page_seconds = {}
        phases = {}
        clocks = {}
        result = json.loads(prior["result"]) if resume else {}
        snapshot = result.get("processing", {})
        page_previews = {item.get("page"): item for item in snapshot.get("page_previews", [])
                         if isinstance(item, dict) and isinstance(item.get("page"), int)}
        if resume:
            result.pop("final_export", None)
            phases.update({key: state for key, state in snapshot.get("phases", {}).items()
                           if key in {"pdf_extraction", "diagnostics", "rendering", "detection", "ocr", "association", "layout"}})

        def progress(done: int, total: int) -> None:
            with connect(root) as db:
                db.execute("UPDATE jobs SET done=?, total=? WHERE id=? AND run_token=?",
                           (done, total, job, run_token))

        def checkpoint_hook(page: int, point: str) -> None:
            while True:
                with connect(root) as db:
                    control = db.execute("SELECT status,control,run_token FROM jobs WHERE id=?", (job,)).fetchone()
                    if control is None:
                        raise JobInterrupted("canceled")
                    if control["run_token"] != run_token:
                        raise JobInterrupted("superseded")
                    if control["control"] in {"stop", "cancel"} or control["status"] in {"stopped", "canceled"}:
                        raise JobInterrupted("canceled" if control["control"] == "cancel" or control["status"] == "canceled"
                                             else "stopped")
                    if control["control"] == "pause":
                        db.execute("UPDATE jobs SET status='paused' WHERE id=? AND status='running'", (job,))
                        paused = True
                    else:
                        db.execute("UPDATE jobs SET status='running' WHERE id=? AND status='paused'", (job,))
                        paused = False
                if not paused:
                    return
                sleep(.25)

        def processing(stage: dict) -> None:
            nonlocal snapshot
            preview_text = stage.get("preview_text")
            preview_page = stage.get("page")
            if isinstance(preview_text, str) and isinstance(preview_page, int):
                page_previews[preview_page] = {"page": preview_page, "source": stage.get("preview_source", "native"),
                                               "text": preview_text[:1200]}
                while len(page_previews) > 12:
                    page_previews.pop(min(page_previews))
            if state := stage.get("state"):
                name = stage["stage"]
                phase = {"status": state, "at": now()}
                if state == "running":
                    clocks[name] = monotonic()
                else:
                    phase["seconds"] = round(monotonic() - clocks.pop(name, monotonic()), 2)
                phases[name] = phase
            if stage.get("stage") == "extracted" and stage.get("elapsed_seconds") is not None:
                page_seconds[stage["page"]] = {"seconds": stage["elapsed_seconds"],
                                               "ocr": stage.get("ocr_required", False)}
            visible_stage = {key: value for key, value in stage.items() if key != "preview_text"}
            history.append({**visible_stage, "at": now()})
            recent = list(history)
            snapshot = {**visible_stage, "history": recent, "page_seconds": list(page_seconds.values()),
                        "page_previews": [page_previews[number] for number in sorted(page_previews)],
                        "phases": phases, "last_ocr_attempt": next((item for item in reversed(recent)
                                                                   if item["stage"] == "ocr_attempt"), None)}
            with connect(root) as db:
                stored = {**result, "processing": snapshot} if paired and result.get("ok") else snapshot
                db.execute("UPDATE jobs SET result=? WHERE id=? AND run_token=?",
                           (json.dumps(stored), job, run_token))

        error = None
        interrupted = None
        needs_review = False
        try:
            if not info["bulk_path"] or layout_from is not None:
                from layout.doclayout import bulk_detector

                bulk_detector.close()
            audit = AuditLog(run / "audit.jsonl")
            if paired and not resume:
                processing({"stage": "pdf_extraction", "state": "running"})
            if resume:
                pass
            elif layout_from is not None:
                old_ir = run.parent / str(layout_from) / "ir" / "source.json"
                if previous_result is None:
                    raise ValueError("The saved OCR attempt is unavailable.")
                ir = ir_from_dict(json.loads(old_ir.read_text(encoding="utf-8")))
                audit.event("layout", "refresh_started", previous_attempt=layout_from)
                result = refresh_layout(run.parent / "source.pdf", ir, settings, run / "output", run, audit,
                                        json.loads(previous_result[0]), progress, processing)
            else:
                layout_options = {}
                if info["bulk_path"] and settings.workspace_workers == 1 and settings.doclayout_enabled:
                    layout_options["bulk_layout_runtime"] = root / "bulk-layout-runtime"
                result = process_pdf(run.parent / "source.pdf", settings, run / "output", run, audit,
                                     progress=progress, processing=processing, document_id=document_id,
                                     previous_ir=previous_ir,
                                     previous_execution_evidence=previous_execution_evidence,
                                     checkpoint_hook=checkpoint_hook,
                                     **layout_options)
            if paired and not resume:
                processing({"stage": "pdf_extraction", "state": "completed" if result.get("ok") else "failed"})
            if result.get("ok"):
                from reporting.exports import output_stem, publish_document

                ir = ir_from_dict(json.loads((run / "ir" / "source.json").read_text(encoding="utf-8")))
                ir.doc_id = document_id
                if paired and info["approved"]:
                    apply_reviewed_metadata(ir, info)
                    result["source_review_approved"] = True
                filename = info["filename"]
                export_id = uuid4()
                stem = output_stem(filename)

                def export_progress(stages):
                    if paired:
                        for name, state in stages.items():
                            if phases.get(name) != state:
                                phases[name] = state
                        current = next(reversed(stages))
                        checkpoint_hook(0, "export_checkpoint")
                        processing({"stage": current})
                    else:
                        checkpoint_hook(0, "export_checkpoint")
                        processing({"stage": "validation", "state": stages.get("validation", {}).get("status"),
                                    "export_phases": stages})

                def repair(target):
                    from powerpoint.amend import repair_presentation

                    def repair_progress(stage, slide, total):
                        checkpoint_hook(slide, "slide_checkpoint")
                        previous = "pptx_analysis"
                        if stage != previous and phases.get(previous, {}).get("status") == "running":
                            processing({"stage": previous, "state": "completed"})
                        state = {"state": "running"} if stage not in clocks else {}
                        processing({"stage": stage, "slide": slide, "total_slides": total, **state})

                    repaired = repair_presentation(ir, run.parent / "source.pptx", target, settings, progress=repair_progress)
                    processing({"stage": "pptx_correction", "state": "completed"})
                    return repaired

                def analyze(target):
                    from powerpoint.amend import repair_presentation

                    def analysis_progress(stage, slide, total):
                        if stage == "pptx_analysis":
                            checkpoint_hook(slide, "slide_checkpoint")
                            processing({"stage": stage, "slide": slide, "total_slides": total})

                    return repair_presentation(ir, run.parent / "source.pptx", target, settings,
                                               progress=analysis_progress, analysis_only=True)

                export_root = root / "phase-output-history" / f"phase-{phase}" / "web-history"
                export = publish_document(
                    (export_root / (info["bulk_path"] or stem) / export_id.hex),
                    stem, ir, settings, result,
                    {"id": str(export_id), "document_id": document_id, "filename": filename,
                     "phase": phase, "mode": "unified" if paired else "pdf_processing", "created": now(), "job_id": job},
                    repair if paired else None, analyze=analyze if paired else None,
                    xml_only=not paired, progress=export_progress, final_package=paired,
                )
                result["submission_export"] = {
                    "phase": phase, "output_folder": export["output_folder"], "outputs": export["outputs"],
                    "status": export["status"], "xml_profile": export["xml_profile"],
                    "error": export.get("error", ""),
                }
                if phase == "1" and export["outputs"].get("xml") and export["outputs"].get("pptx"):
                    result["submission_export"]["publication"] = publish_phase1_outputs(
                        (phase2_root or output.parent.parent) / "phase-1", stem,
                        Path(export["output_folder"]), export)
                if info["bulk_path"]:
                    result["submission_export"]["xml_assets"] = export["xml_assets"]
                if paired:
                    source_review = export.get("source_review") or {}
                    needs_review = export_requires_review(export)
                    result["final_export"] = {
                        "id": export["id"], "status": export["status"], "error": export.get("error"),
                        "source_review": export.get("source_review"), "archive_ready": bool(export.get("archive")),
                        "draft_output": bool(needs_review and
                                             ((export["outputs"].get("xml") or {}).get("draft") or export.get("review"))),
                        "correction_review_required": bool(needs_review and export.get("review")),
                        "source_validation": export.get("source_validation"),
                        "source_review_required": needs_review,
                        "deck_ready": bool(export["outputs"]["pptx"]), "xml_ready": bool(export["outputs"]["xml"]),
                        "applied": export["applied"], "review": export["review"], "slides": export.get("slides"),
                        "slide_analysis": export.get("slide_analysis"),
                        "source_warnings": export.get("source_warnings", []),
                        "warnings": (export.get("source_validation") or {}).get("summary", {}).get("warnings", 0),
                    }
                    if phase == "2":
                        publication = {"status": "deferred", "error": "Waiting for automatic recovery to settle."}
                        result["submission_export"]["publication"] = publication
                        result["final_export"]["publication"] = publication
                        result["final_export"]["draft_output"] = True
                        result["final_export"]["archive_ready"] = False
                    if export["status"] not in {"completed", "completed_with_warnings"} and not needs_review:
                        error = export.get("error") or "The final package could not be validated."
                if not export["outputs"].get("xml"):
                    error = "PDF extraction completed, but the XML could not be saved to the phase output folder."
            if result.get("validation", {}).get("issues"):
                error = "The extracted document failed XML validation."
            elif not result["ok"]:
                error = ("PDF is encrypted and requires a password."
                         if result.get("error", "").startswith("PDF is encrypted")
                         else "The PDF could not be processed. Check that the original opens.")
            elif any(page["health"] == "error" for page in result["page_log"]):
                error = "One or more PDF pages could not be read."
        except JobInterrupted as signal:
            interrupted = signal.status
        except (ValueError, RuntimeError) as failure:
            logging.getLogger(__name__).exception("Processing failed for document %s, job %s", document_id, job)
            error = str(failure) or "Processing failed. Check the local runtime and retry."
        except Exception:
            logging.getLogger(__name__).exception("Processing failed for document %s, job %s", document_id, job)
            error = "Processing failed. Check the local runtime and retry."
        if interrupted:
            stamp = now()
            result.pop("final_export", None)
            result.pop("submission_export", None)
            phases.update({name: {"status": "stopped" if interrupted == "stopped" else "canceled", "at": stamp}
                           for name, state in phases.items() if state.get("status") == "running"})
            snapshot.update(stage=interrupted, state=interrupted, finished=stamp,
                            history=[*list(history)[-29:], {"stage": interrupted, "state": interrupted, "at": stamp}])
            result["processing"] = snapshot
            message = "Stopped at the last saved checkpoint. Resume to continue." if interrupted == "stopped" else None
            with connect(root) as db:
                db.execute("UPDATE jobs SET status=?,control=?,finished=?,error=?,result=? WHERE id=? AND run_token=?",
                           (interrupted, "stop" if interrupted == "stopped" else "cancel", stamp,
                            message, json.dumps(result), job, run_token))
            return
        for name, started in clocks.items():
            phases[name] = {"status": "failed" if error else "completed", "at": now(),
                            "seconds": round(monotonic() - started, 2)}
        result["processing"] = snapshot
        provisional_status = "failed" if error else "review" if needs_review else "completed"
        if phase == "2":
            result["phase2_provisional_status"] = provisional_status
        with connect(root) as db:
            db.execute("UPDATE jobs SET status=?, finished=?, error=?, result=? WHERE id=? AND run_token=?",
                       ("finalizing" if phase == "2" else provisional_status, now(), error,
                        json.dumps(result), job, run_token))

    def extracted(self, document_id: str, *, reviewed: bool = True) -> tuple[DocIR, Settings, dict] | None:
        with self.db() as db:
            row = db.execute("""
                SELECT j.id, j.settings, j.result, d.title, d.lang FROM jobs j
                JOIN documents d ON d.id=j.document_id
                WHERE j.document_id=? AND (j.status='completed' OR
                    (d.source_pptx IS NOT NULL AND json_extract(j.result, '$.ok')=1))
                ORDER BY j.id DESC LIMIT 1
            """, (document_id,)).fetchone()
        if row is None:
            return None
        path = self.root / document_id / str(row["id"]) / "ir" / "source.json"
        ir = ir_from_dict(json.loads(path.read_text(encoding="utf-8")))
        ir.doc_id = document_id
        if reviewed:
            apply_reviewed_metadata(ir, row)
        return ir, Settings(**json.loads(row["settings"])), json.loads(row["result"])

    def review(self, document_id: str, title: str, lang: str, approved: bool) -> bool:
        resume = False
        bulk_resume = False
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            job = db.execute("SELECT j.id,j.status,j.result,d.phase,d.source_pptx,d.bulk_path FROM jobs j JOIN documents d "
                             "ON d.id=j.document_id WHERE d.id=? ORDER BY j.id DESC LIMIT 1", (document_id,)).fetchone()
            if not job or job["status"] != ("review" if job["source_pptx"] else "completed"):
                return False
            if job["source_pptx"] and approved:
                review = json.loads(job["result"])["final_export"].get("source_review") or {}
                if review.get("blocking_pages") or review.get("issues"):
                    raise ValueError("Reprocess the identified pages to recover missing or inconsistent content before approval.")
                if job["bulk_path"]:
                    bulk_resume = self.bulk.schedule_resume(db, document_id)
                    if not bulk_resume:
                        return False
                else:
                    db.execute("UPDATE jobs SET status='queued',finished=NULL,error=NULL WHERE id=?", (job["id"],))
                    resume = True
            updated = db.execute("""
                UPDATE documents SET title=?, lang=?, approved=? WHERE id=?
            """, (title, lang, approved, document_id))
            if not updated.rowcount:
                return False
            db.execute("""
                INSERT INTO reviews(document_id, created, reviewer, approved)
                SELECT ?, ?, name, ? FROM local_profile WHERE id=1
            """, (document_id, now(), approved))
        if resume:
            self._submit(document_id, job["id"], phase=job["phase"], resume=True)
        if bulk_resume:
            self.bulk.kick()
        return True

    def reviewer(self, name: str | None = None) -> str:
        with self.db() as db:
            if name is not None:
                db.execute("UPDATE local_profile SET name=? WHERE id=1", (name,))
            return db.execute("SELECT name FROM local_profile WHERE id=1").fetchone()[0]
