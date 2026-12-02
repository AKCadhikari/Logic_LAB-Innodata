"""Persistent single-document jobs for the local review workspace."""
from __future__ import annotations

import json
import logging
import sqlite3
from collections import deque
from dataclasses import replace
from concurrent.futures import Future, ProcessPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from threading import Lock, Thread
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


class JobInterrupted(Exception):
    def __init__(self, status: str):
        super().__init__(status)
        self.status = status


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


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
    def __init__(self, root: Path, settings: Settings, output: Path | None = None):
        self.root = root
        self.output = output if output is not None else root / "output"
        self.root.mkdir(parents=True, exist_ok=True)
        self.settings = settings
        self._layout_lock = Lock()
        self.preview_lock = Lock()
        self._layout_health = None
        self.export_progress = {}
        self.export_lock = Lock()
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
            if "bulk_path" not in columns:
                db.execute("ALTER TABLE documents ADD COLUMN bulk_path TEXT")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS documents_upload_key ON documents(owner, upload_key)")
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
        from ui.bulk import BulkQueue

        self.bulk = BulkQueue(self)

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

    def _submission_root(self) -> Path:
        if self.output.parent.name in {"phase-1", "phase-2"}:
            return self.output.parent.parent
        return self.output.parent

    def phase_input_dir(self, phase: str | int) -> Path:
        return self._submission_root() / f"phase-{phase}" / "input"

    def phase_output_dir(self, phase: str | int) -> Path:
        return self.phase_output_path(self.output, phase)

    def save_phase_input(self, filename: str, stream: BinaryIO, phase: str | int) -> Path:
        if str(phase) not in {"1", "2"}:
            raise ValueError("Choose Phase 1 or Phase 2.")
        input_dir = self.phase_input_dir(phase)
        input_dir.mkdir(parents=True, exist_ok=True)
        filename = PureWindowsPath(filename).name
        target = input_dir / filename
        if target.exists():
            target = input_dir / f"{Path(filename).stem}_{uuid4().hex[:8]}{Path(filename).suffix}"
        try:
            position = stream.tell()
        except (AttributeError, OSError):
            position = None
        try:
            with target.open("xb") as saved:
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
        input_path = self.save_phase_input(filename, stream, phase)
        job_id = uuid4().hex
        output_folder = self.phase_output_dir(phase) / "PowerPoint" / input_path.stem / job_id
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
            if path.is_relative_to(self.phase_input_dir(row["phase"]).resolve()) and path.is_file():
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
        phase_output = self.phase_output_dir(row["phase"]).resolve()
        return output if folder.is_relative_to(phase_output) and output.is_relative_to(folder) and output.is_file() else None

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

    def upload(self, filename: str, stream: BinaryIO, previous_id: str | None, owner: str,
               *, phase: str = "1", engine: str | None = None, language: str | None = None,
               defer: bool = False, presentation=None, upload_key: str | None = None) -> str:
        if phase not in {"1", "2"}:
            raise ValueError("Choose Phase 1 or Phase 2.")
        document_id = uuid4().hex
        source = self.source(document_id)
        filename = Path(filename).name
        input_dir = self.phase_input_dir(phase)
        input_path = input_dir / filename
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if upload_key and (existing := db.execute("SELECT id FROM documents WHERE owner=? AND upload_key=?",
                                                      (owner, upload_key)).fetchone()):
                return existing["id"]
            if input_path.exists():
                input_path = input_dir / f"{Path(filename).stem}_{document_id[:8]}{Path(filename).suffix}"
            db.execute("INSERT INTO documents(id, filename, created, previous_id, owner, phase, source_pptx, upload_key) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (document_id, filename, now(), previous_id, owner, phase,
                        presentation[0] if presentation else None, upload_key))
            source.parent.mkdir()
            input_dir.mkdir(parents=True, exist_ok=True)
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
                    self.save_phase_input(pptx_name, pptx_stream, phase)
            except OSError:
                source.unlink(missing_ok=True)
                self.paired_source(document_id).unlink(missing_ok=True)
                source.parent.rmdir()
                input_path.unlink(missing_ok=True)
                raise
            job = self._create_job(db, document_id, engine, language, status="uploaded" if defer else "queued")
        if not defer:
            self._submit(document_id, job, phase=phase)
        return document_id

    def owns(self, document_id: str, owner: str | None) -> bool:
        with self.db() as db:
            return db.execute("SELECT 1 FROM documents WHERE id=? AND owner=?", (document_id, owner)).fetchone() is not None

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
                       j.id AS job_id, j.status, j.control, j.done, j.total
                FROM documents d JOIN jobs j ON j.id =
                    (SELECT MAX(id) FROM jobs WHERE document_id=d.id)
                WHERE d.owner=? AND d.bulk_path IS NULL ORDER BY d.created DESC
            """, (owner,))]

    def get(self, document_id: str) -> dict | None:
        with self.db() as db:
            row = db.execute("SELECT * FROM documents WHERE id=?", (document_id,)).fetchone()
            if row is None:
                return None
            jobs = db.execute("""
                SELECT id, status, control, created, started, finished, done, total, error, settings,
                       json_extract(result, '$.final_export') AS final_json,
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
                if final_data:
                    state["final_export"] = json.loads(final_data)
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
                    language: str | None = None, *, status: str = "queued") -> int | None:
        document_language = language if language in {"auto", "en", "ar", "ar-en"} else None
        if document_language in {"ar", "ar-en"}:
            engine = "automatic"
        paddle_language = self.settings.paddle_ocr_lang
        if language is not None and language != "auto":
            paddle_language = "" if document_language else language
        settings = replace(self.settings, ocr_backend=engine or self.settings.ocr_backend,
                           ocr_language=document_language or self.settings.ocr_language,
                           paddle_ocr_lang=paddle_language)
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

    def _submit(self, document_id: str, job: int, layout_from: int | None = None, *, phase: str = "1",
                resume: bool = False, on_done=None) -> bool:
        run_token = uuid4().hex
        with self.db() as db:
            claimed = db.execute("UPDATE jobs SET run_token=? WHERE id=? AND status='queued' AND control='run'",
                                 (run_token, job))
        if not claimed.rowcount:
            return False

        def finished(task):
            try:
                self._check_worker(task, job, run_token)
            finally:
                if on_done:
                    on_done()

        try:
            future = self.worker.submit(self._process, self.root, self.output, document_id, job, layout_from,
                                        phase, resume, run_token)
        except RuntimeError:
            self._worker_failed(job)
            return False
        else:
            future.add_done_callback(finished)
            return True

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
                 phase: str = "1", resume: bool = False, run_token: str | None = None) -> None:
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
                        if (candidate_ir.meta.get("extraction_settings_sha256") == expected
                                and candidate_ir.meta.get("source_sha256") == file_key(source_path)):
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

                export = publish_document(
                    Workspace.document_export_path(output, phase, filename, info["bulk_path"]) / export_id.hex,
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
                if info["bulk_path"]:
                    result["submission_export"]["xml_assets"] = export["xml_assets"]
                if paired:
                    source_review = export.get("source_review") or {}
                    needs_review = bool(source_review.get("blocking_pages") or source_review.get("issues") or
                                        source_review.get("items") or
                                        export["status"] == "manual_review_required")
                    result["final_export"] = {
                        "id": export["id"], "status": export["status"], "error": export.get("error"),
                        "source_review": export.get("source_review"), "archive_ready": bool(export.get("archive")),
                        "draft_output": bool((export["outputs"].get("xml") or {}).get("draft") or export.get("review")),
                        "correction_review_required": bool(export.get("review")),
                        "source_validation": export.get("source_validation"),
                        "deck_ready": bool(export["outputs"]["pptx"]), "xml_ready": bool(export["outputs"]["xml"]),
                        "applied": export["applied"], "review": export["review"], "slides": export.get("slides"),
                        "slide_analysis": export.get("slide_analysis"),
                        "source_warnings": export.get("source_warnings", []),
                        "warnings": (export.get("source_validation") or {}).get("summary", {}).get("warnings", 0),
                    }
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
        with connect(root) as db:
            db.execute("UPDATE jobs SET status=?, finished=?, error=?, result=? WHERE id=? AND run_token=?",
                       ("failed" if error else "review" if needs_review else "completed", now(), error,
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
