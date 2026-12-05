"""Persistent, failure-isolated completion notifications for Classic Outlook."""
from __future__ import annotations

from datetime import datetime
from hashlib import sha256
from html import escape
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import textwrap
import time
from threading import Lock, Thread
from uuid import uuid4

from PIL import Image, ImageDraw, ImageFont

from ui.phase2_sync import MAX_PUBLICATION_RETRIES, LOCAL_PHASE2_OWNER
from ui.workspace import now


DEFAULT_CONFIG = {
    "enabled": True,
    "method": "outlook_classic",
    "from": "",
    "to": [],
    "cc": [],
    "subject_format": "DocuSync - {name} - {date}",
    "date_format": "dd-MMM-yyyy",
    "send_on_single_completion": True,
    "send_on_bulk_completion": True,
    "send_on_folder_batch_completion": True,
    "attach_status_image": True,
    "attach_document_outputs": False,
}
ADDRESS = re.compile(r"^[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+$")
RETRYABLE = {"config_error", "outlook_unavailable", "outlook_offline", "account_mismatch",
             "outlook_com_error", "attachment_missing"}
TERMINAL_JOB = {"completed", "review", "failed", "canceled"}


class EmailConfigError(ValueError):
    pass


def load_email_config(root: Path) -> tuple[dict, str, str | None]:
    path = root.resolve() / "email_config.json"
    if not path.is_file():
        missing = {**DEFAULT_CONFIG, "enabled": False}
        return missing, sha256(b"missing-email-config").hexdigest(), None
    try:
        raw = path.read_bytes()
        config = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, ValueError) as error:
        return {**DEFAULT_CONFIG, "enabled": False}, "", f"Email configuration could not be read: {error}"
    if not isinstance(config, dict):
        return {**DEFAULT_CONFIG, "enabled": False}, sha256(raw).hexdigest(), "Email configuration must be a JSON object."
    values = {**DEFAULT_CONFIG, **config}
    error = validate_email_config(values)
    return values, sha256(raw).hexdigest(), error


def validate_email_config(config: dict) -> str | None:
    if not isinstance(config.get("enabled"), bool):
        return "Email configuration field 'enabled' must be true or false."
    if config.get("method") != "outlook_classic":
        return "Email method must be outlook_classic."
    sender = config.get("from")
    if not isinstance(sender, str) or not ADDRESS.fullmatch(sender.strip()):
        return "Configure a valid From email address."
    for key in ("to", "cc"):
        addresses = config.get(key)
        if (not isinstance(addresses, list) or any(not isinstance(item, str) or not ADDRESS.fullmatch(item.strip())
                                                   for item in addresses)):
            return f"Email configuration field '{key}' must contain valid email addresses."
    if not config["to"]:
        return "At least one To recipient is required."
    if not isinstance(config.get("subject_format"), str) or "{name}" not in config["subject_format"]:
        return "Subject format must include {name}."
    if not isinstance(config.get("date_format"), str):
        return "Date format must be text."
    for key in ("send_on_single_completion", "send_on_bulk_completion",
                "send_on_folder_batch_completion", "attach_status_image", "attach_document_outputs"):
        if not isinstance(config.get(key), bool):
            return f"Email configuration field '{key}' must be true or false."
    if config["attach_document_outputs"]:
        return "Document outputs are never attached; only the generated PNG summary may be attached."
    return None


def _email_date(value: datetime, pattern: str) -> str:
    months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
    substitutions = {"dd": f"{value.day:02d}", "MMM": months[value.month - 1], "yyyy": f"{value.year:04d}",
                     "MM": f"{value.month:02d}", "d": str(value.day), "M": str(value.month)}
    return re.sub(r"yyyy|MMM|dd|MM|d|M", lambda match: substitutions[match.group()], pattern)


def email_subject(config: dict, name: str, sent_at: datetime | None = None) -> str:
    sent_at = sent_at or datetime.now().astimezone()
    date = _email_date(sent_at, config.get("date_format", "dd-MMM-yyyy"))
    try:
        return config["subject_format"].format(name=name, date=date)
    except (KeyError, ValueError) as error:
        raise EmailConfigError(f"Subject format is invalid: {error}") from error


def _parse_time(value: str | None):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def _duration(rows: list[dict]) -> float | None:
    starts = [_parse_time(row.get("started")) for row in rows]
    finishes = [_parse_time(row.get("finished")) for row in rows]
    starts = [value for value in starts if value]
    finishes = [value for value in finishes if value]
    if not starts or not finishes:
        return None
    return max(0.0, (max(finishes) - min(starts)).total_seconds())


def _duration_text(duration: float | None) -> str:
    return "Not recorded" if duration is None else f"{duration / 60:.1f} minutes"


def _failure_category(status: str, error: str = "", *, files: list[dict] | None = None,
                      missing_pdf: bool = False, missing_pptx: bool = False,
                      publication_error: str = "") -> tuple[str, str]:
    errors = [str(item.get("error") or "") for item in (files or [])]
    text = " ".join([error, publication_error, *errors]).casefold()
    if missing_pdf or missing_pptx:
        missing = "PDF" if missing_pdf and not missing_pptx else "PowerPoint" if missing_pptx and not missing_pdf else "PDF and PowerPoint"
        return "missing_input_pair", f"Missing {missing} input."
    if "password" in text or "encrypted" in text or "needs_pass" in text:
        return "password_protected", error or "The source PDF is password-protected."
    if "output publishing" in text or "publication" in text or "publish" in text:
        return "output_publishing_failure", error or publication_error or "Output publishing failed."
    if "timeout" in text or "timed out" in text or "deadline exceeded" in text:
        return "model_timeout", error or "A processing model timed out."
    if any(part in text for part in ("not a valid pdf", "not a valid powerpoint", "invalid format", "unsupported file format")):
        return "invalid_format", error or "The input file format is invalid."
    if any(part in text for part in ("not readable", "cannot be opened", "cannot open", "corrupt", "malformed pdf", "damaged zip")):
        return "corrupted_input", error or "The input file is corrupted or unreadable."
    if status in {"canceled", "cancelled"}:
        return "canceled", error or "Processing was canceled."
    if status in {"failed", "partial", "stopped"}:
        return "application_error", error or "Processing failed; see the persisted execution report."
    return "other", error or "The output was not fully validated or published."


def _job_assessment(status: str, error: str, result: dict, *, files=None,
                    missing_pdf: bool = False, missing_pptx: bool = False) -> dict:
    submission = result.get("submission_export") or {}
    final = result.get("final_export") or {}
    publication = submission.get("publication") or final.get("publication") or {}
    publication_error = str(publication.get("error") or "")
    outputs = submission.get("outputs") or {}
    output_valid = all(isinstance(outputs.get(kind), dict) and outputs[kind].get("valid") is True
                       for kind in ("xml", "pptx"))
    validation = result.get("validation") or {}
    issues = validation.get("issues") if isinstance(validation, dict) else []
    review = (status == "review" or final.get("accuracy_review_required")
              or final.get("correction_review_required") or final.get("source_review_required")
              or publication.get("accuracy_review_required") or publication.get("status") == "review_required")
    published = (output_valid and publication.get("status") in {"published", "unchanged"})
    if publication.get("status") in {"failed", "conflict", "error", "missing"}:
        category = "output_publishing_failure"
        reason = ("The configured output location is unavailable."
                  if publication.get("status") == "missing"
                  else "Output delivery did not complete; check the configured destination and job details.")
        return {"state": "unsuccessful", "label": "Output not delivered", "category": category,
                "reason": reason, "review_required": bool(review), "validation_passed": False,
                "published": False}
    if status in {"completed", "review"}:
        if published:
            if review:
                return {"state": "processed", "label": "Delivered — Review Required",
                        "category": "review_required",
                        "reason": "Outputs were delivered; accuracy findings remain under review.",
                        "review_required": True, "validation_passed": False, "published": True}
            return {"state": "processed", "label": "Delivered — Validation Passed", "category": "",
                    "reason": "", "review_required": False, "validation_passed": True, "published": True}
        if review:
            return {"state": "unsuccessful", "label": "Output not delivered",
                    "category": "review_required",
                    "reason": "Held for accuracy review; see the job's source and correction findings.",
                    "review_required": True,
                    "validation_passed": False, "published": False}
        validated = output_valid and not issues
        if not output_valid:
            reason = "The generated XML or PowerPoint did not pass validation."
        elif publication.get("status") == "unavailable":
            reason = "The configured output location is unavailable."
        elif publication_error:
            reason = "Output delivery did not complete; check the configured destination and job details."
        else:
            reason = "Output delivery was not confirmed in the configured folders."
        return {"state": "unsuccessful", "label": "Output not delivered",
                "category": "output_publishing_failure", "reason": reason,
                "review_required": False, "validation_passed": validated, "published": False}
    category, reason = _failure_category(status, error, files=files, missing_pdf=missing_pdf,
                                         missing_pptx=missing_pptx, publication_error=publication_error)
    reasons = {
        "missing_input_pair": "The original PDF and PowerPoint pair is incomplete.",
        "password_protected": "The source PDF is password-protected.",
        "output_publishing_failure": "Output delivery did not complete; check the configured destination.",
        "model_timeout": "A processing model timed out; see job details before retrying.",
        "invalid_format": "The PDF or PowerPoint file format is invalid.",
        "corrupted_input": "One of the source files could not be opened.",
        "canceled": "Processing was canceled.",
        "application_error": "An application error stopped processing; see job details.",
        "other": "Processing did not finish successfully; see job details.",
    }
    return {"state": "unsuccessful", "label": "Unsuccessful", "category": category,
            "reason": reasons.get(category, reason), "review_required": False,
            "validation_passed": False, "published": False}


def _published_pair_still_delivered(result: dict) -> bool:
    """Check a prior Phase 2 delivery before using it in a completion email."""
    submission = result.get("submission_export") or {}
    publication = submission.get("publication") or {}
    outputs = submission.get("outputs") or {}
    if (publication.get("status") not in {"published", "unchanged"}
            or not all((outputs.get(kind) or {}).get("valid") is True for kind in ("xml", "pptx"))):
        return False
    folder = Path(publication.get("output_folder") or "").resolve(strict=False)
    files = publication.get("files") or []
    if not isinstance(files, list) or not files:
        return False
    delivered = [Path(path).resolve(strict=False) for path in files if isinstance(path, str)]
    xml = [path for path in delivered if path.parent == folder and path.suffix.casefold() == ".xml"]
    deck = [path for path in delivered if path.parent == folder and path.suffix.casefold() == ".pptx"]
    if len(xml) != 1 or len(deck) != 1 or any(not path.is_file() for path in delivered):
        return False
    original_deck = Path((outputs.get("pptx") or {}).get("path") or "")
    if not original_deck.is_file():
        return False
    def digest(path: Path) -> str:
        with path.open("rb") as stream:
            checksum = sha256()
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                checksum.update(chunk)
            return checksum.hexdigest()
    try:
        return (digest(xml[0]) == publication.get("xml_sha256")
                and digest(deck[0]) == digest(original_deck))
    except OSError:
        return False


def _html_body(payload: dict) -> str:
    # The actual summary, including any concise failure reasons, is rendered
    # into this single accessible inline image. Keep the message body free of
    # duplicate visible text and ordinary attachments.
    return ("<!doctype html><html><body style='margin:0;padding:16px;text-align:center'>"
            "<img src='cid:docusync-processing-summary' "
            "alt='DocuSync AI processing summary with submitted, successfully completed, "
            "and unsuccessful totals, completion percentage, duration and any applicable reasons' "
            "style='display:block;width:100%;max-width:800px;height:auto;margin:0 auto'>"
            "</body></html>")


def _font(size: int, *, bold=False):
    windows = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    candidates = ([windows / "seguisb.ttf", windows / "segoeuib.ttf"] if bold else
                  [windows / "segoeui.ttf", windows / "arial.ttf"])
    for candidate in candidates:
        try:
            return ImageFont.truetype(str(candidate), size)
        except OSError:
            continue
    return ImageFont.load_default()


def render_summary_png(payload: dict, logo_path: Path, target: Path) -> Path:
    attention = [item for item in payload.get("documents", []) if item.get("state") == "unsuccessful"]
    detail_rows = []
    for item in attention:
        reason = ("Output not delivered." if item.get("review_required")
                  else item.get("reason") or item.get("label", "Output not delivered"))
        status = f"{item.get('name', 'Document')}: {reason}"
        status_lines = textwrap.wrap(status, width=165)
        detail_rows.append(status_lines)
    detail_height = 60 + sum(24 * len(status) + 8 for status in detail_rows)
    width, height = 1600, max(1060, 895 + detail_height + 56)
    forest, forest_light, gold = (8, 53, 41), (17, 77, 57), (225, 190, 94)
    cream, pale, red = (247, 244, 231), (214, 229, 216), (238, 158, 143)
    image = Image.new("RGB", (width, height), forest)
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((64, 56, width - 64, height - 56), radius=34, fill=forest_light,
                           outline=(56, 113, 84), width=2)
    if logo_path.is_file():
        try:
            with Image.open(logo_path) as opened:
                logo = opened.convert("RGBA")
                logo.thumbnail((350, 118), Image.Resampling.LANCZOS)
                image.paste(logo, (104, 80), logo)
        except OSError:
            pass
    draw.text((490, 88), "DocuSync AI", font=_font(50, bold=True), fill=gold)
    draw.text((493, 148), "LOGIC_LAB  -  AI CATALYST 2026", font=_font(25), fill=cream)
    draw.line((104, 220, width - 104, 220), fill=(87, 131, 98), width=2)
    draw.text((104, 255), "Processing Summary", font=_font(37, bold=True), fill=gold)
    draw.text((104, 316), payload["name"], font=_font(31, bold=True), fill=cream)
    draw.text((104, 360), payload["date"], font=_font(22), fill=pale)

    summary = payload["summary"]
    card_y, card_h, gap = 424, 142, 18
    successful = summary.get("successfully_completed", summary.get("published", 0))
    unsuccessful = summary.get("unsuccessful", max(0, summary["submitted"] - successful))
    cards = [("Submitted", summary["submitted"]), ("Successfully Completed", successful),
             ("Unsuccessful", unsuccessful)]
    card_w = (width - 2 * 104 - (len(cards) - 1) * gap) // len(cards)
    for index, (label, value) in enumerate(cards):
        x = 104 + index * (card_w + gap)
        draw.rounded_rectangle((x, card_y, x + card_w, card_y + card_h), radius=20,
                               fill=(21, 88, 65), outline=(93, 139, 101), width=2)
        color = red if label == "Unsuccessful" and value else gold
        draw.text((x + 22, card_y + 22), label, font=_font(20, bold=True), fill=cream)
        draw.text((x + 22, card_y + 62), str(value), font=_font(48, bold=True), fill=color)

    progress_y = 607
    percent = max(0, min(100, int(summary["completion_percent"])))
    draw.text((104, progress_y), f"Completion  {percent}%", font=_font(23, bold=True), fill=cream)
    bar = (104, progress_y + 43, width - 104, progress_y + 73)
    draw.rounded_rectangle(bar, radius=15, fill=(5, 40, 31))
    fill_end = bar[0] + int((bar[2] - bar[0]) * percent / 100)
    if fill_end > bar[0]:
        draw.rounded_rectangle((bar[0], bar[1], fill_end, bar[3]), radius=15, fill=gold)
    duration = summary.get("duration_seconds")
    duration_text = "Not recorded" if duration is None else f"{duration / 60:.1f} minutes"
    draw.text((104, 790), f"Total processing duration  {duration_text}", font=_font(20), fill=pale)
    delivery_complete = bool(summary.get("submitted") and summary.get("published") == summary.get("submitted"))
    draw.text((104, 822), "SUCCESS — output delivered" if delivery_complete else "Output delivery incomplete",
              font=_font(18, bold=True), fill=gold)
    draw.line((104, 864, width - 104, 864), fill=(87, 131, 98), width=2)
    y = 886
    if attention:
        draw.text((104, y), "Unsuccessful document reasons", font=_font(22, bold=True), fill=gold)
        y += 35
        for status_lines in detail_rows[:len(attention)]:
            for line in status_lines:
                draw.text((104, y), line, font=_font(16), fill=cream)
                y += 24
            y += 8
    if not attention:
        draw.text((104, y), "All submitted outputs are available in the configured folders.",
                  font=_font(18), fill=cream)
        y += 30
    target.parent.mkdir(parents=True, exist_ok=True)
    image.save(target, format="PNG", optimize=True)
    return target


class EmailNotifier:
    def __init__(self, workspace, *, dispatcher=None, dispatch_background: bool = True):
        self.workspace = workspace
        self.dispatcher = dispatcher or self._outlook_dispatch
        self.dispatch_background = dispatch_background
        self._threads: set[Thread] = set()
        self._lock = Lock()
        self.internal = workspace.root / "notifications"
        self.images = self.internal / "images"
        self.previews = self.internal / "previews"
        self.logs = self.internal / "delivery.jsonl"
        self.internal.mkdir(parents=True, exist_ok=True)
        with workspace.db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS email_notifications (
                id TEXT PRIMARY KEY, event_key TEXT NOT NULL UNIQUE, event_type TEXT NOT NULL,
                event_ref TEXT NOT NULL, owner TEXT, name TEXT NOT NULL, subject TEXT NOT NULL,
                status TEXT NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL,
                attempt_count INTEGER NOT NULL DEFAULT 0, config_sha256 TEXT, summary_json TEXT NOT NULL,
                png_path TEXT, preview_path TEXT, outlook_entry_id TEXT, error TEXT, submitted_at TEXT
            )""")
            # A process crash while Outlook was in Send() is ambiguous; never resend automatically.
            db.execute("UPDATE email_notifications SET status='delivery_uncertain',updated=?,"
                       "error='The app restarted while Outlook submission was active. Verify Sent Items and Outbox before retrying.' "
                       "WHERE status='sending'", (now(),))

    def _artifact_dirs(self):
        self.images.mkdir(parents=True, exist_ok=True)
        self.previews.mkdir(parents=True, exist_ok=True)

    def _logo(self) -> Path:
        return Path(__file__).resolve().parent / "static" / "docu-sync-logo.webp"

    def _date(self, value: datetime | None = None, pattern: str = "dd-MMM-yyyy") -> str:
        return _email_date(value or datetime.now().astimezone(), pattern)

    def _single_payload(self, document_id: str, job_id: int) -> dict | None:
        with self.workspace.db() as db:
            row = db.execute("""SELECT d.id,d.filename,d.phase,d.owner,j.id job_id,j.status,j.error,
                                      j.started,j.finished,j.result
                               FROM documents d JOIN jobs j ON j.document_id=d.id
                               WHERE d.id=? AND j.id=?""", (document_id, job_id)).fetchone()
        if not row or row["status"] not in TERMINAL_JOB or not row["finished"]:
            return None
        try:
            result = json.loads(row["result"] or "{}")
        except (TypeError, ValueError):
            result = {}
        name = Path(row["filename"]).stem
        assessed = _job_assessment(row["status"], row["error"] or "", result)
        record = {"name": row["filename"], **assessed, "started": row["started"], "finished": row["finished"]}
        return self._summary_payload("single", document_id, row["owner"], name, [record])

    def _bulk_payload(self, batch_id: str) -> dict | None:
        with self.workspace.db() as db:
            batch = db.execute("SELECT id,owner,phase,created,started FROM bulk_batches WHERE id=?", (batch_id,)).fetchone()
            if not batch or not batch["started"]:
                return None
            rows = list(db.execute("""SELECT k.id,k.folder,k.pending,k.active,k.canceled,k.error,k.duplicate_of,
                                           d.filename,j.status,j.error job_error,j.started,j.finished,j.result
                                    FROM bulk_jobs k LEFT JOIN documents d ON d.id=k.id
                                    LEFT JOIN jobs j ON j.id=(SELECT MAX(id) FROM jobs WHERE document_id=k.id)
                                    WHERE k.batch_id=? ORDER BY k.rowid""", (batch_id,)))
            file_map = {row["id"]: [] for row in rows}
            for file in db.execute("""SELECT f.job_id,f.name,f.kind,f.status,f.error FROM bulk_files f
                                     JOIN bulk_jobs k ON k.id=f.job_id WHERE k.batch_id=? ORDER BY f.rowid""",
                                   (batch_id,)):
                file_map[file["job_id"]].append(dict(file))
        if not rows:
            return None
        documents = []
        for row in rows:
            if row["duplicate_of"]:
                continue
            files = file_map[row["id"]]
            pdf_ok = any(file["kind"] == "pdf" and file["status"] == "valid" for file in files)
            pptx_ok = any(file["kind"] == "pptx" and file["status"] == "valid" for file in files)
            status = row["status"]
            if row["pending"] is not None or row["active"] or status in {"queued", "running", "paused", "stopped"}:
                return None
            try:
                result = json.loads(row["result"] or "{}") if row["result"] else {}
            except (TypeError, ValueError):
                result = {}
            assessed = _job_assessment(status or ("failed" if row["error"] else "needs_review"),
                                       row["job_error"] or row["error"] or "", result,
                                       files=files, missing_pdf=not pdf_ok, missing_pptx=not pptx_ok)
            name = row["filename"] or row["folder"]
            documents.append({"name": name, **assessed, "started": row["started"],
                               "finished": row["finished"]})
        if not documents:
            return None
        phase = batch["phase"]
        with self.workspace.db() as db:
            number = db.execute("SELECT count(*) FROM bulk_batches WHERE phase=? AND (created<? OR (created=? AND id<=?))",
                                (phase, batch["created"], batch["created"], batch_id)).fetchone()[0]
        name = documents[0]["name"] if len(documents) == 1 else f"Phase {phase} Batch {number:02d}"
        return self._summary_payload("bulk", batch_id, batch["owner"], name, documents)

    def _folder_payload(self, batch_id: str) -> dict | None:
        with self.workspace.db() as db:
            rows = db.execute("""SELECT f.batch_id,f.document_id,f.folder_name,d.filename,d.owner,
                                      j.id job_id,j.status,j.error,j.started,j.finished,j.result,j.settings
                               FROM phase2_folder_batches f JOIN documents d ON d.id=f.document_id
                               JOIN jobs j ON j.document_id=d.id
                               WHERE f.batch_id=? ORDER BY j.id DESC""", (batch_id,)).fetchall()
        row = rows[0] if rows else None
        if not row or row["status"] not in TERMINAL_JOB or not row["finished"]:
            return None
        try:
            result = json.loads(row["result"] or "{}")
        except (TypeError, ValueError):
            result = {}
        assessed = _job_assessment(row["status"], row["error"] or "", result)
        started = row["started"]
        if not assessed["published"]:
            try:
                retry_pages = json.loads(row["settings"] or "{}").get("ocr_retry_pages")
            except (TypeError, ValueError):
                retry_pages = None
            if retry_pages:
                for prior in rows[1:]:
                    try:
                        prior_result = json.loads(prior["result"] or "{}")
                    except (TypeError, ValueError):
                        continue
                    if not _published_pair_still_delivered(prior_result):
                        continue
                    prior_assessment = _job_assessment(prior["status"], prior["error"] or "", prior_result)
                    if prior_assessment["published"]:
                        assessed, started = prior_assessment, prior["started"]
                        break
        document = {"name": row["filename"], **assessed, "started": started, "finished": row["finished"]}
        return self._summary_payload("folder_batch", batch_id, row["owner"], row["folder_name"], [document])

    def _summary_payload(self, event_type: str, event_ref: str, owner: str | None,
                         name: str, documents: list[dict]) -> dict:
        submitted = len(documents)
        processed = sum(item["state"] == "processed" for item in documents)
        review_required = sum(bool(item["review_required"]) for item in documents)
        validation_passed = sum(bool(item["validation_passed"]) for item in documents)
        published = sum(bool(item.get("published")) for item in documents)
        unsuccessful = submitted - published
        publication_pending = sum(item["state"] == "processed" and not item.get("published") for item in documents)
        breakdown = {}
        for item in documents:
            if item["state"] == "unsuccessful":
                breakdown[item["category"]] = breakdown.get(item["category"], 0) + 1
        duration = _duration(documents)
        config, config_sha, config_error = load_email_config(self.workspace.phase2_root)
        completed_at = max((value for value in (_parse_time(item.get("finished")) for item in documents)
                            if value is not None), default=None)
        if completed_at is not None:
            completed_at = completed_at.astimezone()
        date = self._date(completed_at, config.get("date_format", "dd-MMM-yyyy"))
        subject = email_subject(config, name, sent_at=completed_at)
        summary = {"submitted": submitted, "processed": processed, "published": published,
                   "successfully_completed": published,
                   "publication_pending": publication_pending, "unsuccessful": unsuccessful,
                   "completion_percent": round(published * 100 / submitted) if submitted else 0,
                   "validation_passed": validation_passed, "review_required": review_required,
                   "failure_breakdown": breakdown, "duration_seconds": duration}
        payload = {"event_type": event_type, "event_ref": event_ref, "owner": owner,
                   "name": name, "date": date, "subject": subject, "summary": summary,
                   "documents": documents, "config_sha256": config_sha,
                   "config_error": config_error, "to": config.get("to", []), "cc": config.get("cc", []),
                   "from": config.get("from", "")}
        payload["html_body"] = _html_body(payload)
        payload["body_text"] = ""
        return payload

    def _event_payload(self, event_type: str, event_ref: str):
        if event_type == "single":
            with self.workspace.db() as db:
                row = db.execute("SELECT document_id FROM jobs WHERE id=?", (int(event_ref.split(":")[-1]),)).fetchone()
            return self._single_payload(row["document_id"], int(event_ref.split(":")[-1])) if row else None
        if event_type == "bulk":
            return self._bulk_payload(event_ref)
        if event_type == "folder_batch":
            return self._folder_payload(event_ref)
        return None

    def _write_artifacts(self, notification_id: str, payload: dict, *, preview_owner: str | None = None) -> tuple[Path, Path]:
        self._artifact_dirs()
        name = re.sub(r"[^A-Za-z0-9._-]+", "_", payload.get("name", "Processing_Summary")).strip("._-")
        date = re.sub(r"[^A-Za-z0-9-]+", "-", payload.get("date", "Date")).strip("-")
        base = f"DocuSync_{name or 'Processing_Summary'}_{date or 'Date'}"
        png = self.images / f"{base}.png"
        suffix = 2
        while png.exists():
            png = self.images / f"{base}_{suffix:02d}.png"
            suffix += 1
        png = render_summary_png(payload, self._logo(), png)
        preview = self.previews / f"{notification_id}.html"
        image_url = (f"/api/email/preview/{notification_id}/image" if notification_id.startswith("preview-")
                     else f"/api/notifications/{notification_id}/image")
        (self.previews / f"{notification_id}.json").write_text(
            json.dumps({"png": png.name, "owner": preview_owner}, ensure_ascii=False), encoding="utf-8")
        config, _digest, _error = load_email_config(self.workspace.phase2_root)
        preview.write_text(
            "<!doctype html><meta charset='utf-8'><title>Email preview</title>"
            "<style>body{font:15px Segoe UI,Arial;background:#e8eee8;color:#153d2e;margin:40px}"
            "main{max-width:1100px;margin:auto;background:white;padding:30px;border-radius:14px}"
            "dt{font-weight:bold;margin-top:14px}.email-body{margin-top:24px;padding:18px;background:#f5f7f4;"
            "text-align:center;border:1px solid #d8ded9;border-radius:8px}.email-body img{display:block;"
            "width:100%;max-width:800px;height:auto;margin:0 auto}</style><main>"
            f"<h1>DocuSync email preview (not sent)</h1><dl><dt>From</dt><dd>{escape(config['from'])}</dd>"
            f"<dt>To</dt><dd>{escape('; '.join(config['to']))}</dd><dt>CC</dt><dd>{escape('; '.join(config['cc']))}</dd>"
            f"<dt>Subject</dt><dd>{escape(payload['subject'])}</dd><dt>Inline image</dt><dd>{escape(png.name)}</dd></dl>"
            f"<section class='email-body' aria-label='Email body'><img alt='DocuSync AI processing summary' "
            f"src='{escape(image_url)}'></section></main>", encoding="utf-8")
        return png, preview

    def preview(self, event_type: str, event_ref: str, *, owner: str | None = None) -> dict:
        payload = self._event_payload(event_type, event_ref)
        if not payload:
            raise ValueError("A persisted terminal processing result is required for an email preview.")
        preview_id = "preview-" + sha256(f"{event_type}:{event_ref}:{now()}:{uuid4()}".encode()).hexdigest()[:24]
        png, html = self._write_artifacts(preview_id, payload, preview_owner=owner)
        return {"status": "local_preview_ready", "outlook_account_verified": False,
                "subject": payload["subject"], "png_path": str(png), "html_path": str(html),
                "summary": payload["summary"], "recipients": {"to": payload["to"], "cc": payload["cc"]}}

    def latest_preview_source(self, owner: str | None = None) -> tuple[str, str] | None:
        owners = (owner, LOCAL_PHASE2_OWNER)
        candidates = []
        with self.workspace.db() as db:
            row = db.execute("""SELECT j.id,j.finished,d.id AS document_id FROM jobs j JOIN documents d ON d.id=j.document_id
                                WHERE j.finished IS NOT NULL AND j.status IN ('completed','review','failed','canceled')
                                  AND d.bulk_path IS NULL
                                  AND NOT EXISTS (SELECT 1 FROM phase2_folder_batches f WHERE f.document_id=d.id)
                                  AND d.owner IN (?,?)
                                ORDER BY j.finished DESC,j.id DESC LIMIT 1""", owners).fetchone()
        if row:
            candidates.append((row["finished"], "single", f"{row['document_id']}:{row['id']}"))
        with self.workspace.db() as db:
            rows = list(db.execute("""SELECT id FROM bulk_batches WHERE started IS NOT NULL AND owner IN (?,?)
                                      ORDER BY created DESC LIMIT 20""", owners))
            folders = list(db.execute("""SELECT f.batch_id,MAX(j.finished) AS finished
                                        FROM phase2_folder_batches f JOIN documents d ON d.id=f.document_id
                                        JOIN jobs j ON j.document_id=d.id
                                        WHERE d.owner IN (?,?) AND j.finished IS NOT NULL
                                          AND j.status IN ('completed','review','failed','canceled')
                                        GROUP BY f.batch_id""", owners))
        for batch in rows:
            payload = self._bulk_payload(batch["id"])
            if payload:
                finished = max((item.get("finished") or "" for item in payload["documents"]), default="")
                candidates.append((finished, "bulk", batch["id"]))
        candidates.extend((row["finished"] or "", "folder_batch", row["batch_id"]) for row in folders)
        candidates = [candidate for candidate in candidates if candidate[0]]
        if not candidates:
            return None
        _finished, event_type, event_ref = max(candidates, key=lambda candidate: candidate[0])
        return event_type, event_ref

    def completed_job(self, document_id: str, job_id: int) -> str | None:
        with self.workspace.db() as db:
            row = db.execute("""SELECT d.owner,d.phase,j.status,j.finished,j.result,
                                       EXISTS(SELECT 1 FROM bulk_jobs k WHERE k.id=d.id) AS in_bulk,
                                       (SELECT batch_id FROM phase2_folder_batches f WHERE f.document_id=d.id) AS folder_batch
                                FROM documents d JOIN jobs j ON j.document_id=d.id
                                WHERE d.id=? AND j.id=?""", (document_id, job_id)).fetchone()
        if not row or row["in_bulk"] or not row["finished"] or row["status"] not in TERMINAL_JOB:
            return None
        if row["phase"] == "2":
            try:
                saved = json.loads(row["result"] or "{}")
            except (TypeError, ValueError):
                saved = {}
            publication = (saved.get("submission_export") or {}).get("publication") or {}
            retry = saved.get("publication_retry") or {}
            if (publication.get("status") in {"unavailable", "failed", "review_required"}
                    and int(retry.get("attempts", 0)) < MAX_PUBLICATION_RETRIES
                    and not retry.get("exhausted")):
                return None
        if row["folder_batch"]:
            return self._register("folder_batch", row["folder_batch"])
        return self._register("single", f"{document_id}:{job_id}", owner=row["owner"])

    def publication_completed_job(self, document_id: str, job_id: int) -> str | None:
        """Send one idempotent delivery update when an earlier completion email predated publishing."""
        with self.workspace.db() as db:
            row = db.execute("""SELECT d.owner,d.phase,d.bulk_path,
                                       (SELECT batch_id FROM phase2_folder_batches f WHERE f.document_id=d.id) AS folder_batch,
                                       j.result
                                FROM documents d JOIN jobs j ON j.document_id=d.id
                                WHERE d.id=? AND j.id=?""", (document_id, job_id)).fetchone()
        if not row or row["phase"] != "2":
            return None
        try:
            result = json.loads(row["result"] or "{}")
        except (TypeError, ValueError):
            return None
        publication = (result.get("submission_export") or {}).get("publication") or {}
        if publication.get("status") not in {"published", "unchanged"}:
            return None

        if row["bulk_path"]:
            with self.workspace.db() as db:
                batch = db.execute("SELECT batch_id FROM bulk_jobs WHERE id=?", (document_id,)).fetchone()
            if not batch:
                return None
            event_type, event_ref = "bulk", batch["batch_id"]
        elif row["folder_batch"]:
            event_type, event_ref = "folder_batch", row["folder_batch"]
        else:
            event_type, event_ref = "single", f"{document_id}:{job_id}"

        payload = self._event_payload(event_type, event_ref)
        if not payload or int((payload.get("summary") or {}).get("published", 0)) < 1:
            return None
        base_key = f"{event_type}:{event_ref}"
        with self.workspace.db() as db:
            previous = db.execute("SELECT id,status,summary_json FROM email_notifications WHERE event_key=?",
                                  (base_key,)).fetchone()
            corrected_delivery = False
            if previous:
                try:
                    previous_summary = json.loads(previous["summary_json"] or "{}").get("summary") or {}
                except (TypeError, ValueError):
                    previous_summary = {}
                try:
                    current_summary = payload["summary"]
                    fields = ("published", "unsuccessful", "review_required", "validation_passed")
                    previous_state = tuple(int(previous_summary.get(key) or 0) for key in fields)
                    current_state = tuple(int(current_summary.get(key) or 0) for key in fields)
                except (TypeError, ValueError):
                    previous_state = ()
                    current_state = ()
                if previous_state == current_state:
                    return previous["id"]
                corrected_delivery = (
                    previous["status"] == "sent_confirmed"
                    and len(previous_state) == len(current_state) == 4
                    and previous_state[0] < current_state[0]
                    and previous_state[1] > current_state[1]
                )
        published_token = str(publication.get("xml_sha256") or "")
        if not published_token:
            published_token = sha256("\\n".join(publication.get("files") or []).encode()).hexdigest()
        state_token = ":".join(str(int(payload["summary"].get(key) or 0))
                                for key in ("published", "unsuccessful", "review_required", "validation_passed"))
        delivery_token = sha256(f"{published_token}:{state_token}".encode()).hexdigest()
        return self._register(event_type, event_ref, owner=row["owner"],
                              key_suffix=f":delivery-{delivery_token[:16]}",
                              subject_prefix="CORRECTED DELIVERY" if corrected_delivery else None)

    def bulk_completed(self, batch_id: str) -> str | None:
        payload = self._bulk_payload(batch_id)
        if not payload or self._batch_has_pending_phase2_publication(batch_id):
            return None
        return self._register("bulk", batch_id, owner=payload["owner"])

    def _batch_has_pending_phase2_publication(self, batch_id: str) -> bool:
        with self.workspace.db() as db:
            rows = db.execute("""SELECT j.result FROM bulk_jobs k JOIN documents d ON d.id=k.id
                                JOIN jobs j ON j.id=(SELECT MAX(id) FROM jobs WHERE document_id=d.id)
                                WHERE k.batch_id=? AND d.phase='2'""", (batch_id,)).fetchall()
        for row in rows:
            try:
                saved = json.loads(row["result"] or "{}")
            except (TypeError, ValueError):
                continue
            publication = (saved.get("submission_export") or {}).get("publication") or {}
            retry = saved.get("publication_retry") or {}
            if (publication.get("status") in {"unavailable", "failed", "review_required"}
                    and int(retry.get("attempts", 0)) < MAX_PUBLICATION_RETRIES
                    and not retry.get("exhausted")):
                return True
        return False

    def _register(self, event_type: str, event_ref: str, *, owner=None, key_suffix: str = "",
                  subject_prefix: str | None = None) -> str | None:
        payload = self._event_payload(event_type, event_ref)
        if not payload:
            return None
        if subject_prefix:
            payload["subject"] = f"{subject_prefix} — {payload['subject']}"
        config, digest, config_error = load_email_config(self.workspace.phase2_root)
        send_key = {"single": "send_on_single_completion", "bulk": "send_on_bulk_completion",
                    "folder_batch": "send_on_folder_batch_completion"}[event_type]
        if config_error:
            status, error = "config_error", config_error
        elif not config.get("enabled") or not config.get(send_key):
            status, error = "disabled", None
        else:
            status, error = "queued", None
        event_key = f"{event_type}:{event_ref}{key_suffix}"
        notification_id = sha256(event_key.encode()).hexdigest()[:32]
        # Avoid regenerating notification PNG/HTML artifacts when an idempotent
        # completion or delivery update is requested more than once.
        with self.workspace.db() as db:
            existing = db.execute("SELECT status,error FROM email_notifications WHERE id=?",
                                  (notification_id,)).fetchone()
        if existing:
            self._log(notification_id, existing["status"], existing["error"])
            return notification_id
        png = preview = None
        if status in {"queued", "config_error"}:
            png, preview = self._write_artifacts(notification_id, payload)
        with self.workspace.db() as db:
            cursor = db.execute("""INSERT OR IGNORE INTO email_notifications
                (id,event_key,event_type,event_ref,owner,name,subject,status,created,updated,attempt_count,
                 config_sha256,summary_json,png_path,preview_path,error)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (notification_id,event_key,event_type,event_ref,owner or payload["owner"],payload["name"],
                        payload["subject"],status,now(),now(),0,digest,json.dumps(payload,ensure_ascii=False),
                        str(png) if png else None,str(preview) if preview else None,error))
            row = db.execute("SELECT status FROM email_notifications WHERE id=?", (notification_id,)).fetchone()
        if cursor.rowcount and row and row["status"] == "queued" and self.dispatch_background:
            self._start_thread(notification_id)
        if row:
            self._log(notification_id, row["status"], error)
        return notification_id

    def _start_thread(self, notification_id: str) -> None:
        thread = Thread(target=self.deliver, args=(notification_id,), name=f"docusync-email-{notification_id[:8]}",
                        daemon=True)
        with self._lock:
            self._threads.add(thread)
        thread.start()

    def _outlook_dispatch(self, config: dict, message: dict, action="send") -> dict:
        command = [sys.executable, "-B", str(Path(__file__).with_name("outlook_classic.py"))]
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            result = subprocess.run(command, input=json.dumps({"action": action, "config": config,
                                                               "message": message}),
                                    text=True, capture_output=True, timeout=35,
                                    cwd=str(Path(__file__).resolve().parents[2]), creationflags=creationflags)
        except subprocess.TimeoutExpired as error:
            if action == "send":
                return {"status": "delivery_uncertain",
                        "error": "Outlook did not return before timeout. Check Sent Items before retrying."}
            return {"status": "outlook_unavailable", "error": "Outlook account verification timed out; no email was sent."}
        try:
            response = json.loads(result.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return {"status": "outlook_unavailable", "error": (result.stderr or result.stdout or
                                                                   "Classic Outlook returned no status.").strip()[:1000]}
        return response

    def verify_outlook_account(self) -> dict:
        config, _digest, error = load_email_config(self.workspace.phase2_root)
        if error:
            return {"status": "config_error", "connection": "not_checked", "error": error}
        return self._outlook_dispatch(config, {}, action="verify")

    def deliver(self, notification_id: str) -> dict | None:
        with self.workspace.db() as db:
            row = db.execute("SELECT * FROM email_notifications WHERE id=?", (notification_id,)).fetchone()
            if not row or row["status"] not in {"queued", *RETRYABLE}:
                return dict(row) if row else None
            config, digest, error = load_email_config(self.workspace.phase2_root)
            try:
                payload = json.loads(row["summary_json"])
            except (TypeError, ValueError):
                payload = {}
            send_key = {"single": "send_on_single_completion", "bulk": "send_on_bulk_completion",
                        "folder_batch": "send_on_folder_batch_completion"}.get(row["event_type"])
            if error:
                db.execute("UPDATE email_notifications SET status='config_error',error=?,updated=?,config_sha256=? WHERE id=?",
                           (error,now(),digest,notification_id))
                self._log(notification_id,"config_error",error)
                return self.get(notification_id)
            if not config.get("enabled") or not send_key or not config.get(send_key):
                db.execute("UPDATE email_notifications SET status='disabled',error=NULL,updated=?,config_sha256=? WHERE id=?",
                           (now(),digest,notification_id))
                self._log(notification_id,"disabled",None)
                return self.get(notification_id)
            if not config.get("attach_document_outputs", False):
                pass
            else:
                reason = "Document outputs are disabled for notification attachments."
                db.execute("UPDATE email_notifications SET status='config_error',error=?,updated=?,config_sha256=? WHERE id=?",
                           (reason,now(),digest,notification_id))
                self._log(notification_id,"config_error",reason)
                return self.get(notification_id)
            if config.get("attach_status_image") and not Path(row["png_path"] or "").is_file():
                reason = "The generated PNG summary is missing."
                db.execute("UPDATE email_notifications SET status='attachment_missing',error=?,updated=? WHERE id=?",
                           (reason,now(),notification_id))
                self._log(notification_id,"attachment_missing",reason)
                return self.get(notification_id)
        message = {"subject": email_subject(config, row["name"]), "html_body": payload.get("html_body", ""),
                   "png_path": row["png_path"] or "", "notification_id": notification_id}
        status, error, entry_id = "outlook_com_error", None, None
        for attempt in range(3):
            with self.workspace.db() as db:
                db.execute("UPDATE email_notifications SET status='sending',updated=?,attempt_count=attempt_count+1,"
                           "config_sha256=?,error=NULL WHERE id=?", (now(),digest,notification_id))
            try:
                response = self.dispatcher(config, message, action="send")
                status = response.get("status", "outlook_com_error")
                error = response.get("error")
                entry_id = response.get("entry_id")
                safe_to_retry = response.get("safe_to_retry") is True
            except Exception as failure:
                status, error, entry_id, safe_to_retry = "outlook_com_error", str(failure), None, False
            if (safe_to_retry and status in {"outlook_unavailable", "outlook_offline", "outlook_com_error"}
                    and attempt < 2):
                time.sleep(1 + attempt * 2)
                continue
            break
        if status not in {"sent_confirmed", "outbox_pending", "outlook_unavailable", "outlook_offline",
                          "account_mismatch", "outlook_com_error", "attachment_missing", "delivery_uncertain"}:
            status, error = "outlook_com_error", error or f"Unexpected Outlook status: {status}"
        with self.workspace.db() as db:
            db.execute("""UPDATE email_notifications SET status=?,updated=?,error=?,outlook_entry_id=?,
                          submitted_at=CASE WHEN ?='sent_confirmed' THEN ? ELSE submitted_at END
                          WHERE id=?""", (status,now(),error,entry_id,status,now(),notification_id))
        self._log(notification_id,status,error,config.get("from"))
        return self.get(notification_id)

    def verify_delivery(self, notification_id: str, owner: str | None) -> dict | None:
        """Read Outlook Sent Items/Outbox for an existing notification without resending it."""
        with self.workspace.db() as db:
            row = db.execute("SELECT * FROM email_notifications WHERE id=?", (notification_id,)).fetchone()
        if not row or row["owner"] not in {owner, LOCAL_PHASE2_OWNER}:
            return None
        if row["status"] == "sent_confirmed":
            return dict(row)
        config, _digest, error = load_email_config(self.workspace.phase2_root)
        if error:
            return {**dict(row), "verification_error": error}
        try:
            response = self.dispatcher(config, {"notification_id": notification_id}, action="verify_delivery")
        except Exception as failure:
            return {**dict(row), "verification_error": str(failure)}
        status = response.get("status")
        if status not in {"sent_confirmed", "outbox_pending", "delivery_uncertain"}:
            return {**dict(row), "verification_error": response.get("error") or "Outlook verification did not complete."}
        with self.workspace.db() as db:
            db.execute("UPDATE email_notifications SET status=?,updated=?,error=?,outlook_entry_id=?,"
                       "submitted_at=CASE WHEN ?='sent_confirmed' THEN COALESCE(submitted_at,?) ELSE submitted_at END "
                       "WHERE id=?", (status, now(), response.get("error"), response.get("entry_id"),
                                       status, now(), notification_id))
        self._log(notification_id, status, response.get("error"), config.get("from"))
        return self.get(notification_id)

    def _log(self, notification_id: str, status: str, error: str | None, sender: str | None = None):
        self.internal.mkdir(parents=True, exist_ok=True)
        entry = {"id": notification_id, "status": status, "error": error,
                 "sender": sender, "at": now()}
        with self.logs.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def get(self, notification_id: str):
        with self.workspace.db() as db:
            row = db.execute("SELECT * FROM email_notifications WHERE id=?", (notification_id,)).fetchone()
        return dict(row) if row else None

    def list_for_owner(self, owner: str | None, limit: int = 30) -> list[dict]:
        with self.workspace.db() as db:
            rows = db.execute("""SELECT id,event_type,name,subject,status,created,updated,attempt_count,
                                       config_sha256,png_path,preview_path,error,submitted_at
                                FROM email_notifications WHERE owner=? OR owner=?
                                ORDER BY created DESC LIMIT ?""", (owner, LOCAL_PHASE2_OWNER, limit)).fetchall()
        return [dict(row) for row in rows]

    def retry(self, notification_id: str, owner: str | None) -> dict | None:
        with self.workspace.db() as db:
            row = db.execute("SELECT owner,status,event_type,event_ref,submitted_at,outlook_entry_id "
                             "FROM email_notifications WHERE id=?", (notification_id,)).fetchone()
            if not row or (row["owner"] not in {owner, LOCAL_PHASE2_OWNER}):
                return None
            if row["status"] not in RETRYABLE or row["submitted_at"] or row["outlook_entry_id"]:
                return {"status": row["status"], "retryable": False,
                        "error": "This notification is not safe to retry. Check Outlook Sent Items for uncertain submissions."}
        payload = self._event_payload(row["event_type"], row["event_ref"])
        refreshed = None
        if payload and not payload.get("config_error"):
            png, preview = self._write_artifacts(notification_id, payload)
            refreshed = (payload["subject"], json.dumps(payload, ensure_ascii=False), str(png), str(preview))
        with self.workspace.db() as db:
            if refreshed:
                updated = db.execute("""UPDATE email_notifications SET status='queued',updated=?,error=NULL,
                                      subject=?,summary_json=?,png_path=?,preview_path=?
                                      WHERE id=? AND status=?""",
                                     (now(), *refreshed, notification_id, row["status"]))
            else:
                updated = db.execute("UPDATE email_notifications SET status='queued',updated=?,error=NULL "
                                     "WHERE id=? AND status=?", (now(), notification_id, row["status"]))
            if not updated.rowcount:
                return {"status": "changed", "retryable": False,
                        "error": "This notification changed before it could be retried."}
        if self.dispatch_background:
            self._start_thread(notification_id)
        return {"status": "queued", "retryable": True}

    def _visible(self, owner: str | None) -> bool:
        return owner == LOCAL_PHASE2_OWNER
