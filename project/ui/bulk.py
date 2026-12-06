"""Folder intake and a durable, sequential queue for existing paired workspace jobs."""
from __future__ import annotations

from collections import Counter, defaultdict
import json
import logging
from os import link, replace
from pathlib import Path
from shutil import copyfileobj
from tempfile import NamedTemporaryFile
from uuid import uuid4

from ui.phase2_sync import phase2_pair_key
from ui.workspace import now
from utils.cache import file_key
from xml_engine.assets import relative_path

MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_FOLDERS = 500
MAX_FILES = 2000
LOGGER = logging.getLogger(__name__)


def intake_folders(folders):
    if not isinstance(folders, list) or not 1 <= len(folders) <= MAX_FOLDERS:
        raise ValueError(f"Select between 1 and {MAX_FOLDERS} folders.")
    names = Counter(folder.get("name", "").casefold() for folder in folders
                    if isinstance(folder, dict) and isinstance(folder.get("name"), str))
    count = 0
    for folder in folders:
        name = folder.get("name") if isinstance(folder, dict) else None
        files = folder.get("files") if isinstance(folder, dict) else None
        if not isinstance(name, str) or not name or len(name) > 255 or not isinstance(files, list):
            raise ValueError("Every folder needs a name and a list of files.")
        issue = None
        if "/" in name or not relative_path(name):
            issue = "This folder name cannot be used for a Windows output folder."
        elif names[name.casefold()] > 1:
            issue = "More than one selected folder has this name."
        count += len(files)
        if count > MAX_FILES:
            raise ValueError(f"Select at most {MAX_FILES} files in one batch.")
        entries = []
        for file in files:
            filename = file.get("name") if isinstance(file, dict) else None
            size = file.get("size") if isinstance(file, dict) else None
            if (not isinstance(filename, str) or not 1 <= len(filename) <= 255
                    or type(size) is not int or size < 0):
                raise ValueError("Each file needs a name and size.")
            kind = Path(filename).suffix.lower().lstrip(".")
            status, error = "pending", None
            if kind not in {"pdf", "pptx"} or file.get("nested"):
                kind, status, error = "unexpected", "invalid", "Unexpected file or nested folder."
            elif "/" in filename or not relative_path(filename):
                status, error = "invalid", "This filename cannot be used on Windows."
            elif not 0 < size < MAX_FILE_BYTES:
                status, error = "invalid", "The file must be nonempty and smaller than 64 MB."
            entries.append((filename, kind, size, status, error))
        yield name, issue, entries


def pairing(job, files):
    groups = {kind: [file for file in files if file["kind"] == kind] for kind in ("pdf", "pptx")}
    issues = [job["folder_issue"]] if job["folder_issue"] else []
    for kind, candidates in groups.items():
        if not candidates:
            issues.append(f"Missing {kind.upper()}.")
        elif len(candidates) > 1:
            issues.append(f"Multiple {kind.upper()} files. Keep one file of each type and upload the folder again.")
    if any(file["status"] == "invalid" for file in files):
        issues.append("Review invalid or unexpected files.")
    pending = any(file["status"] == "pending" for file in files)
    return groups, issues, pending


class BulkQueue:
    def __init__(self, workspace):
        self.ws = workspace
        with workspace.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS bulk_batches (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, phase TEXT NOT NULL, ocr_engine TEXT,
                    ocr_language TEXT, created TEXT NOT NULL, started TEXT
                );
                CREATE INDEX IF NOT EXISTS bulk_batches_owner ON bulk_batches(owner, created);
                CREATE TABLE IF NOT EXISTS bulk_jobs (
                    id TEXT PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES bulk_batches(id),
                    folder TEXT NOT NULL, folder_issue TEXT, pending TEXT, queued_at TEXT,
                    active INTEGER NOT NULL DEFAULT 0, canceled INTEGER NOT NULL DEFAULT 0,
                    ocr_engine TEXT, ocr_language TEXT, error TEXT, finished TEXT, duplicate_of TEXT
                );
                CREATE INDEX IF NOT EXISTS bulk_jobs_batch ON bulk_jobs(batch_id);
                CREATE UNIQUE INDEX IF NOT EXISTS bulk_jobs_one_active ON bulk_jobs(active) WHERE active=1;
                CREATE TABLE IF NOT EXISTS bulk_files (
                    id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES bulk_jobs(id),
                    name TEXT NOT NULL, kind TEXT NOT NULL, size INTEGER NOT NULL,
                    status TEXT NOT NULL, error TEXT
                );
                CREATE INDEX IF NOT EXISTS bulk_files_job ON bulk_files(job_id);
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(bulk_jobs)")}
            if "auto_retries" not in columns:
                db.execute("ALTER TABLE bulk_jobs ADD COLUMN auto_retries INTEGER NOT NULL DEFAULT 0")
            if "retry_pages" not in columns:
                db.execute("ALTER TABLE bulk_jobs ADD COLUMN retry_pages TEXT NOT NULL DEFAULT '[]'")
            if "duplicate_of" not in columns:
                db.execute("ALTER TABLE bulk_jobs ADD COLUMN duplicate_of TEXT")
            db.execute("UPDATE bulk_jobs SET active=0 WHERE active=1")

    def contains(self, document_id):
        with self.ws.db() as db:
            return db.execute("SELECT 1 FROM bulk_jobs WHERE id=?", (document_id,)).fetchone() is not None

    def owns_job(self, batch_id, document_id, owner):
        with self.ws.db() as db:
            return db.execute("""
                SELECT 1 FROM bulk_jobs j JOIN bulk_batches b ON b.id=j.batch_id
                WHERE b.id=? AND j.id=? AND b.owner=?
            """, (batch_id, document_id, owner)).fetchone() is not None

    def batches(self, owner):
        with self.ws.db() as db:
            return [dict(row) for row in db.execute("""
                SELECT b.id,b.phase,b.created,b.started,COUNT(j.id) AS folders
                FROM bulk_batches b JOIN bulk_jobs j ON j.batch_id=b.id
                WHERE b.owner=? GROUP BY b.id ORDER BY b.created DESC
            """, (owner,))]

    def create(self, batch_id, owner, phase, engine, language, folders):
        folders = list(intake_folders(folders))
        with self.ws.db() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT owner FROM bulk_batches WHERE id=?", (batch_id,)).fetchone()
            if existing:
                return existing["owner"] == owner
            db.execute("INSERT INTO bulk_batches VALUES (?,?,?,?,?,?,NULL)",
                       (batch_id, owner, phase, engine, language, now()))
            for name, issue, files in folders:
                job_id = uuid4().hex
                db.execute("INSERT INTO bulk_jobs(id,batch_id,folder,folder_issue) VALUES (?,?,?,?)",
                           (job_id, batch_id, name, issue))
                db.executemany("INSERT INTO bulk_files VALUES (?,?,?,?,?,?,?)",
                               [(uuid4().hex, job_id, *entry) for entry in files])
        return True

    def _file(self, batch_id, file_id, owner):
        with self.ws.db() as db:
            return db.execute("""
                SELECT f.* FROM bulk_files f JOIN bulk_jobs j ON j.id=f.job_id
                JOIN bulk_batches b ON b.id=j.batch_id WHERE b.id=? AND f.id=? AND b.owner=?
            """, (batch_id, file_id, owner)).fetchone()

    def file_path(self, batch_id, file_id):
        return self.ws.root / "bulk-intake" / batch_id / file_id

    def save_file(self, batch_id, file_id, owner, stream, validate):
        file = self._file(batch_id, file_id, owner)
        if not file:
            return None
        if file["status"] != "pending":
            return file["status"]
        stream.seek(0, 2)
        size = stream.tell()
        stream.seek(0)
        error = None
        stage = None
        target = self.file_path(batch_id, file_id)
        try:
            if size != file["size"]:
                error = "The upload size differs from the selected file."
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with NamedTemporaryFile(dir=target.parent, suffix="." + file["kind"], delete=False) as temp:
                    stage = Path(temp.name)
                    copyfileobj(stream, temp, 1024 * 1024)
                error = validate(stage, file["kind"])
            with self.ws.db() as db:
                db.execute("BEGIN IMMEDIATE")
                status = db.execute("SELECT status FROM bulk_files WHERE id=?", (file_id,)).fetchone()["status"]
                if status != "pending":
                    return status
                if not error:
                    replace(stage, target)
                status = "invalid" if error else "valid"
                db.execute("UPDATE bulk_files SET status=?,error=? WHERE id=?", (status, error, file_id))
            return status
        finally:
            if stage:
                stage.unlink(missing_ok=True)

    @staticmethod
    def _files(db, batch_id):
        grouped = defaultdict(list)
        for row in db.execute("""
            SELECT f.* FROM bulk_files f JOIN bulk_jobs j ON j.id=f.job_id
            WHERE j.batch_id=? ORDER BY f.rowid
        """, (batch_id,)):
            grouped[row["job_id"]].append(dict(row))
        return grouped

    def start(self, batch_id, owner):
        with self.ws.db() as db:
            db.execute("BEGIN IMMEDIATE")
            batch = db.execute("SELECT started FROM bulk_batches WHERE id=? AND owner=?",
                               (batch_id, owner)).fetchone()
            if not batch:
                return None
            if not batch["started"]:
                ready = []
                files = self._files(db, batch_id)
                for job in db.execute("SELECT * FROM bulk_jobs WHERE batch_id=?", (batch_id,)):
                    _, issues, pending = pairing(job, files[job["id"]])
                    if pending:
                        raise ValueError("Finish uploading and checking the selected files before starting.")
                    if not issues:
                        ready.append(job["id"])
                if not ready:
                    raise ValueError("This batch has no complete pairs.")
                started = now()
                db.execute("UPDATE bulk_batches SET started=? WHERE id=?", (started, batch_id))
                db.executemany("UPDATE bulk_jobs SET pending='start',queued_at=? WHERE id=?",
                               [(started, job) for job in ready])
        self.kick()
        return True

    def cancel(self, batch_id, owner, job_id=None):
        with self.ws.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM bulk_batches WHERE id=? AND owner=?", (batch_id, owner)).fetchone():
                return None
            held = db.execute("""
                UPDATE jobs SET status=CASE WHEN json_extract(result,'$.final_export.status')='manual_review_required'
                    THEN 'review' ELSE 'canceled' END,control='cancel',finished=?
                WHERE status='queued' AND document_id IN (
                    SELECT id FROM bulk_jobs WHERE batch_id=? AND (? IS NULL OR id=?) AND active=1)
                RETURNING document_id
            """, (now(), batch_id, job_id, job_id)).fetchall()
            db.executemany("UPDATE bulk_jobs SET canceled=1,finished=? WHERE id=?",
                           [(now(), row["document_id"]) for row in held])
            active = db.execute("""
                UPDATE bulk_jobs SET canceled=1,auto_retries=1,retry_pages='[]'
                WHERE batch_id=? AND (? IS NULL OR id=?) AND active=1
                RETURNING id
            """, (batch_id, job_id, job_id)).fetchall()
            pending = db.execute("""
                UPDATE bulk_jobs SET pending=NULL,canceled=1,finished=?
                WHERE batch_id=? AND (? IS NULL OR id=?) AND pending IS NOT NULL
                RETURNING id
            """, (now(), batch_id, job_id, job_id)).fetchall()
            db.execute("""
                UPDATE jobs SET control='cancel'
                WHERE document_id IN (SELECT id FROM bulk_jobs WHERE batch_id=? AND (? IS NULL OR id=?) AND active=1)
                  AND status IN ('running','paused')
            """, (batch_id, job_id, job_id))
            return len({row["document_id"] for row in held}
                       | {row["id"] for row in active}
                       | {row["id"] for row in pending})

    def retry(self, document_id, *, engine=None, language=None, retry_pages=None, missing_outputs=False):
        with self.ws.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""
                SELECT b.started AS batch_started,k.pending,k.active,k.canceled,k.error,j.status,j.result
                FROM bulk_jobs k JOIN bulk_batches b ON b.id=k.batch_id
                LEFT JOIN jobs j ON j.id=(SELECT MAX(id) FROM jobs WHERE document_id=k.id)
                WHERE k.id=?
            """, (document_id,)).fetchone()
            if (not row or not row["batch_started"] or row["pending"]
                    or row["active"] and row["status"] in {"queued", "running", "paused"}
                    or not (row["canceled"] or row["error"] or row["status"] in {"failed", "review"}
                            or missing_outputs and row["status"] == "completed")):
                return False
            if retry_pages is None and row["status"] == "review":
                try:
                    final = (json.loads(row["result"] or "{}").get("final_export") or {})
                    review = final.get("source_review") or {}
                    pages = {*review.get("blocking_pages", [])}
                    for key in ("items", "issues", "checks"):
                        pages.update(item["page"] for item in review.get(key, [])
                                     if isinstance(item, dict) and item.get("page"))
                    retry_pages = sorted(int(page) for page in pages if str(page).isdigit())
                except (TypeError, ValueError):
                    retry_pages = []
            pages_json = json.dumps(sorted({int(page) for page in (retry_pages or [])
                                            if str(page).isdigit()}))
            db.execute("""
                UPDATE bulk_jobs SET pending='retry',queued_at=?,canceled=0,error=NULL,finished=NULL,
                    auto_retries=0,ocr_engine=COALESCE(?,ocr_engine),ocr_language=COALESCE(?,ocr_language),
                    retry_pages=? WHERE id=?
            """, (now(), engine, language, pages_json, document_id))
        self.kick()
        return True

    def refresh_layout(self, document_id):
        with self.ws.db() as db:
            scheduled = db.execute("""
                UPDATE bulk_jobs SET pending='layout',queued_at=?,canceled=0,error=NULL,finished=NULL
                WHERE id=? AND pending IS NULL
                  AND EXISTS (SELECT 1 FROM jobs WHERE document_id=? AND status='completed')
                  AND NOT EXISTS (SELECT 1 FROM jobs WHERE document_id=? AND status IN ('queued','running','paused'))
            """, (now(), document_id, document_id, document_id)).rowcount
        if scheduled:
            self.kick()
        return bool(scheduled)

    @staticmethod
    def schedule_resume(db, document_id):
        return db.execute("""
            UPDATE bulk_jobs SET pending='resume',queued_at=?,canceled=0,error=NULL,finished=NULL
            WHERE id=? AND pending IS NULL
        """, (now(), document_id)).rowcount == 1

    @staticmethod
    def schedule_checkpoint_resume(db, document_id):
        return db.execute("""
            UPDATE bulk_jobs SET pending='checkpoint_resume',queued_at=?,canceled=0,error=NULL,finished=NULL
            WHERE id=? AND pending IS NULL AND active=0 AND canceled=0
              AND EXISTS (SELECT 1 FROM jobs WHERE document_id=? AND status='stopped')
        """, (now(), document_id, document_id)).rowcount == 1

    def _claim(self):
        with self.ws.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM bulk_jobs WHERE active=1").fetchone():
                return None
            entry = db.execute("""
                SELECT k.*,b.owner,b.phase,COALESCE(k.ocr_engine,b.ocr_engine) AS engine,
                    COALESCE(k.ocr_language,b.ocr_language) AS language
                FROM bulk_jobs k JOIN bulk_batches b ON b.id=k.batch_id
                WHERE k.pending IS NOT NULL ORDER BY k.queued_at,k.rowid LIMIT 1
            """).fetchone()
            if not entry:
                return None
            document_id = entry["id"]
            db.execute("SAVEPOINT prepare_bulk_job")
            try:
                job, layout_from = self._prepare_job(db, entry)
            except (OSError, ValueError):
                LOGGER.exception("Could not prepare bulk job %s", document_id)
                db.execute("ROLLBACK TO prepare_bulk_job")
                db.execute("UPDATE bulk_jobs SET pending=NULL,error=?,finished=?,retry_pages='[]' WHERE id=?",
                           ("The saved inputs could not be prepared. Retry this folder.", now(), document_id))
                return ()
            finally:
                db.execute("RELEASE prepare_bulk_job")
            if job is None:
                return ()
            db.execute("UPDATE bulk_jobs SET active=1,pending=NULL,retry_pages='[]' WHERE id=?", (document_id,))
        return document_id, job, entry["phase"], entry["pending"] == "resume", layout_from

    def _prepare_job(self, db, entry):
        document_id = entry["id"]
        if entry["pending"] == "checkpoint_resume":
            job = db.execute("""
                UPDATE jobs SET status='queued',control='run',finished=NULL,error=NULL
                WHERE id=(SELECT MAX(id) FROM jobs WHERE document_id=? AND status='stopped')
                  AND status='stopped' RETURNING id
            """, (document_id,)).fetchone()
            if not job:
                raise ValueError("The saved page checkpoint is unavailable.")
            return job["id"], None
        if entry["pending"] == "resume":
            job = db.execute("UPDATE jobs SET status='queued',finished=NULL,error=NULL WHERE id="
                             "(SELECT MAX(id) FROM jobs WHERE document_id=?) AND status='review' RETURNING id",
                             (document_id,)).fetchone()
            if not job:
                raise ValueError("The saved review is unavailable.")
            return job["id"], None
        if not db.execute("SELECT 1 FROM documents WHERE id=?", (document_id,)).fetchone():
            files = {row["kind"]: row for row in db.execute("SELECT * FROM bulk_files WHERE job_id=? AND status='valid'",
                                                          (document_id,))}
            if set(files) != {"pdf", "pptx"}:
                raise ValueError("The saved pair is unavailable.")
            content_key = None
            if entry["phase"] == "2":
                pdf_path = self.file_path(entry["batch_id"], files["pdf"]["id"])
                deck_path = self.file_path(entry["batch_id"], files["pptx"]["id"])
                pdf_hash, deck_hash = file_key(pdf_path), file_key(deck_path)
                content_key = phase2_pair_key(pdf_hash, deck_hash)
                duplicate_id = self.ws.find_phase2_duplicate(db, content_key, pdf_hash, deck_hash)
                if duplicate_id:
                    db.execute("UPDATE bulk_jobs SET duplicate_of=?,pending=NULL,finished=?,error=NULL WHERE id=?",
                               (duplicate_id, now(), document_id))
                    return None, None
            source, deck = self.ws.source(document_id), self.ws.paired_source(document_id)
            source.parent.mkdir(exist_ok=True)
            for kind, target in (("pdf", source), ("pptx", deck)):
                if not target.exists():
                    link(self.file_path(entry["batch_id"], files[kind]["id"]), target)
            if entry["phase"] == "2":
                self.ws.save_phase2_input_pair(document_id, source, deck,
                                               files["pdf"]["name"], files["pptx"]["name"])
            path = f"bulk/{entry['batch_id']}/{entry['folder']}"
            db.execute("""
                INSERT INTO documents(id,filename,created,owner,phase,source_pptx,bulk_path,content_key)
                VALUES (?,?,?,?,?,?,?,?)
            """, (document_id, files["pdf"]["name"], now(), entry["owner"], entry["phase"],
                  files["pptx"]["name"], path, content_key))
        db.execute("UPDATE documents SET approved=0 WHERE id=?", (document_id,))
        job = self.ws._create_job(db, document_id, entry["engine"], entry["language"])
        if job is None:
            raise ValueError("A processing attempt is already active.")
        if entry["pending"] == "retry" and entry["retry_pages"]:
            try:
                retry_pages = sorted({int(page) for page in json.loads(entry["retry_pages"])
                                      if str(page).isdigit() and int(page) > 0})
            except (TypeError, ValueError):
                retry_pages = []
            if retry_pages:
                settings_row = db.execute("SELECT settings FROM jobs WHERE id=?", (job,)).fetchone()
                settings = json.loads(settings_row["settings"])
                settings["ocr_retry_pages"] = retry_pages
                db.execute("UPDATE jobs SET settings=? WHERE id=?", (json.dumps(settings), job))
        if entry["pending"] == "layout":
            previous = db.execute("SELECT id,settings FROM jobs WHERE document_id=? AND status='completed' "
                                  "ORDER BY id DESC LIMIT 1", (document_id,)).fetchone()
            if not previous:
                raise ValueError("The saved layout attempt is unavailable.")
            db.execute("UPDATE jobs SET settings=? WHERE id=?", (previous["settings"], job))
            return job, previous["id"]
        return job, None

    def _release(self, document_id):
        with self.ws.db() as db:
            db.execute("UPDATE bulk_jobs SET active=0 WHERE id=?", (document_id,))

    def _finished(self, document_id):
        with self.ws.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""
                SELECT k.batch_id,b.phase,k.active,k.pending,k.canceled,k.auto_retries,COALESCE(k.ocr_engine,b.ocr_engine) AS engine,
                    j.status,j.result
                FROM bulk_jobs k JOIN bulk_batches b ON b.id=k.batch_id
                LEFT JOIN jobs j ON j.id=(SELECT MAX(id) FROM jobs WHERE document_id=k.id)
                WHERE k.id=?
            """, (document_id,)).fetchone()
            queued_recovery = False
            if (row and row["active"] and not row["pending"] and not row["canceled"]
                    and row["status"] in {"review", "finalizing"} and row["auto_retries"] < 1):
                try:
                    saved = json.loads(row["result"] or "{}")
                    if saved.get("phase2_provisional_status", row["status"]) != "review":
                        raise ValueError("No recoverable review is pending")
                    final = saved.get("final_export") or {}
                    report = final.get("source_validation") or {}
                    review = final.get("source_review") or {}
                    recoverable = (report.get("summary") or {}).get("recoverable_errors", 0)
                    pages = {*review.get("blocking_pages", [])}
                    for key in ("items", "issues", "checks"):
                        pages.update(item["page"] for item in review.get(key, [])
                                     if isinstance(item, dict) and item.get("page") and
                                     item.get("status", "recoverable_error") in {"recoverable_error", "critical_error"})
                    pages = sorted({int(page) for page in pages if str(page).isdigit()})
                except (TypeError, ValueError):
                    recoverable, pages = 0, []
                if recoverable and pages and self.ws.settings.ocr_enabled:
                    queued_recovery = db.execute("""
                        UPDATE bulk_jobs SET active=0,pending='retry',queued_at=?,auto_retries=auto_retries+1,
                            retry_pages=?,ocr_engine='automatic',canceled=0,error=NULL,finished=NULL
                        WHERE id=? AND active=1 AND pending IS NULL AND auto_retries=0
                    """, (now(), json.dumps(pages), document_id)).rowcount == 1
            if not queued_recovery:
                db.execute("UPDATE bulk_jobs SET active=0 WHERE id=?", (document_id,))
            else:
                db.execute("UPDATE jobs SET status='review' WHERE document_id=? AND status='finalizing'",
                           (document_id,))
        if row and row["phase"] == "2" and not queued_recovery:
            try:
                self.ws.finalize_phase2_document(document_id)
            except Exception:
                LOGGER.exception("Phase 2 final publication failed for %s", document_id)
        self.kick()
        if row:
            try:
                self.ws.notifications.bulk_completed(row["batch_id"])
            except Exception:
                LOGGER.exception("Bulk completion notification preparation failed for batch %s", row["batch_id"])

    def kick(self):
        while (entry := self._claim()) is not None:
            if not entry:
                continue
            document_id, job, phase, resume, layout_from = entry
            if self.ws._submit(document_id, job, layout_from, phase=phase, resume=resume,
                               on_done=lambda document_id=document_id: self._finished(document_id)):
                return
            self._release(document_id)

    def snapshot(self, batch_id, owner):
        with self.ws.db() as db:
            db.execute("BEGIN")
            batch = db.execute("SELECT id,phase,created,started FROM bulk_batches WHERE id=? AND owner=?",
                               (batch_id, owner)).fetchone()
            if not batch:
                return None
            files = self._files(db, batch_id)
            rows = list(db.execute("""
                SELECT k.*,j.status AS attempt_status,j.control AS attempt_control,j.started,j.finished AS attempt_finished,
                    j.done,j.total,j.error AS attempt_error,d.filename AS source_pdf,d.bulk_path,
                    COALESCE(json_extract(j.result,'$.processing.stage'),json_extract(j.result,'$.stage')) AS stage,
                    COALESCE(json_extract(j.result,'$.processing.slide'),json_extract(j.result,'$.slide')) AS slide,
                    COALESCE(json_extract(j.result,'$.processing.total_slides'),
                        json_extract(j.result,'$.total_slides')) AS slides,
                    json_extract(j.result,'$.final_export.warnings') AS warnings,
                    json_extract(j.result,'$.final_export.source_review') AS source_review,
                    json_extract(j.result,'$.final_export.source_validation') AS source_validation,
                    json_extract(j.result,'$.final_export.review') AS correction_reviews,
                    json_extract(j.result,'$.final_export.source_warnings') AS source_warnings,
                    json_extract(j.result,'$.final_export.applied') AS applied_corrections,
                    json_extract(j.result,'$.submission_export.status') AS submission_status,
                    json_extract(j.result,'$.submission_export.publication.status') AS publication_status,
                    json_extract(j.result,'$.submission_export.publication.delivery_status') AS publication_delivery_status,
                    json_extract(j.result,'$.submission_export.publication.error') AS publication_error,
                    json_extract(j.result,'$.final_export.error') AS export_error,
                    json_extract(j.result,'$.final_export.status') AS final_status,
                    json_extract(j.result,'$.final_export.draft_output') AS final_draft,
                    json_extract(j.result,'$.final_export.archive_ready') AS archive_ready,
                    json_extract(j.result,'$.final_export.deck_ready') AS deck_ready,
                    json_extract(j.result,'$.final_export.xml_ready') AS xml_ready
                FROM bulk_jobs k LEFT JOIN documents d ON d.id=k.id
                LEFT JOIN jobs j ON j.id=(SELECT MAX(id) FROM jobs WHERE document_id=k.id)
                WHERE k.batch_id=? ORDER BY k.rowid
            """, (batch_id,)))
            exports = defaultdict(list)
            for row in db.execute("""
                SELECT j.document_id,j.status,j.error,
                    json_extract(j.result,'$.submission_export.output_folder') AS folder,
                    json_extract(j.result,'$.submission_export.outputs') AS outputs,
                    json_extract(j.result,'$.submission_export.xml_assets') AS assets,
                    json_extract(j.result,'$.submission_export.error') AS export_error,
                    json_extract(j.result,'$.submission_export.publication.status') AS publication_status,
                    json_extract(j.result,'$.submission_export.publication.delivery_status') AS publication_delivery_status,
                    json_extract(j.result,'$.submission_export.publication.error') AS publication_error,
                    json_extract(j.result,'$.final_export.status') AS final_status,
                    json_extract(j.result,'$.final_export.archive_ready') AS archive_ready,
                    json_extract(j.result,'$.final_export.deck_ready') AS deck_ready,
                    json_extract(j.result,'$.final_export.xml_ready') AS xml_ready
                FROM jobs j JOIN bulk_jobs k ON k.id=j.document_id
                WHERE k.batch_id=? AND j.status IN ('completed','failed','review')
                  AND json_extract(j.result,'$.submission_export.status') IN ('completed','completed_with_warnings','partial')
                ORDER BY j.id DESC
            """, (batch_id,)):
                # A processing or accuracy-review status must not hide a valid
                # individual output. bulk_routes validates each file, its size,
                # XML assets, and its owning history folder before exposing it.
                exports[row["document_id"]].append(row)
        return dict(batch), rows, files, exports
