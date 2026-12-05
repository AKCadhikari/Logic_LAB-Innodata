from __future__ import annotations

import json
import sys
import types
from datetime import datetime
from hashlib import sha256
from pathlib import Path

from PIL import Image, ImageDraw
from flask import Flask

from ui.email_notifications import EmailNotifier, _email_date, _html_body, _job_assessment, render_summary_png
from ui.outlook_classic import (PR_ATTACH_CONTENT_ID, PR_ATTACH_MIME_TAG, PR_ATTACHMENT_HIDDEN,
                                SUMMARY_CONTENT_ID, submit_message)
from ui.phase2_sync import LOCAL_PHASE2_OWNER
from ui.workspace import Workspace
from ui.workspace_routes import api


def notification_workspace(tmp_path, settings):
    repo = tmp_path / "repo"
    output = repo / "phase-1" / "output"
    output.mkdir(parents=True)
    config = {
        "enabled": True,
        "method": "outlook_classic",
        "from": "sender@example.com",
        "to": ["recipient@example.com"],
        "cc": [],
        "subject_format": "DocuSync - {name} - {date}",
        "date_format": "dd-MMM-yyyy",
        "send_on_single_completion": True,
        "send_on_bulk_completion": True,
        "send_on_folder_batch_completion": True,
        "attach_status_image": True,
        "attach_document_outputs": False,
    }
    (repo / "email_config.json").write_text(json.dumps(config), encoding="utf-8")
    workspace = Workspace(tmp_path / "storage", settings, output, phase2_root=repo)
    return workspace, repo


def seed_completed_job(workspace, *, document_id="doc-1", owner="browser-owner", filename="Annual Report.pdf"):
    result = {
        "validation": {"issues": []},
        "submission_export": {
            "outputs": {"xml": {"valid": True}, "pptx": {"valid": True}},
            "publication": {"status": "published"},
        },
        "final_export": {"status": "completed"},
    }
    with workspace.db() as db:
        db.execute("INSERT INTO documents(id,filename,created,owner,phase) VALUES (?,?,?,?,?)",
                   (document_id, filename, "2026-12-03T08:00:00+00:00", owner, "1"))
        cursor = db.execute("""INSERT INTO jobs(document_id,status,created,started,finished,result,settings)
                             VALUES (?,?,?,?,?,?,?)""",
                            (document_id, "completed", "2026-12-03T08:00:00+00:00",
                             "2026-12-03T08:00:00+00:00", "2026-12-03T08:01:00+00:00",
                             json.dumps(result), "{}"))
    return cursor.lastrowid, result


def test_job_assessment_reports_persisted_validation_and_review():
    result = {"submission_export": {"outputs": {"xml": {"valid": True}, "pptx": {"valid": True}}},
              "validation": {"issues": []}}
    assessed = _job_assessment("completed", "", result)
    assert assessed["state"] == "unsuccessful"
    assert assessed["validation_passed"] is True
    review = _job_assessment("review", "", result)
    assert review["state"] == "unsuccessful"
    assert review["review_required"] is True


def test_destination_conflict_is_reported_as_delivery_failure_not_application_error():
    result = {
        "submission_export": {
            "outputs": {"xml": {"valid": True}, "pptx": {"valid": True}},
            "publication": {"status": "conflict", "error": "A different file already exists at output.xml",
                            "accuracy_review_required": True},
        },
        "final_export": {"accuracy_review_required": True},
    }
    assessed = _job_assessment("review", "", result)
    assert assessed["state"] == "unsuccessful"
    assert assessed["category"] == "output_publishing_failure"
    assert assessed["review_required"] is True
    assert assessed["published"] is False


def test_email_body_contains_only_accessible_inline_summary_image():
    result = {
        "submission_export": {
            "outputs": {"xml": {"valid": True}, "pptx": {"valid": True}},
            "publication": {"status": "review_required"},
        },
        "final_export": {"status": "completed_with_warnings", "draft_output": True,
                         "source_review_required": True,
                         "source_validation": {"checks": [
                             {"category": "reading_order", "status": "recoverable_error"},
                             {"category": "pdf_source_evidence", "status": "recoverable_error"},
                         ]},
                         "source_review": {"blocking_pages": [1, 2, 3]}},
        "validation": {"issues": ["source content requires review"]},
    }
    assessed = _job_assessment("review", "", result)
    assert assessed["label"] == "Output not delivered"
    assert assessed["reason"] == "Held for accuracy review; see the job's source and correction findings."
    assert assessed["review_required"] is True
    assert assessed["validation_passed"] is False
    assert assessed["published"] is False
    payload = {
        "name": "Phase 2 Batch", "date": "03-Dec-2026",
        "summary": {"submitted": 1, "processed": 1, "unsuccessful": 1,
                    "published": 0, "successfully_completed": 0, "publication_pending": 1, "completion_percent": 0,
                    "validation_passed": 0, "review_required": 1},
        "documents": [{"name": "source.pdf", **assessed}],
    }
    html = _html_body(payload)
    assert f"cid:{SUMMARY_CONTENT_ID}" in html
    assert "alt='DocuSync AI processing summary" in html
    assert "Submitted:" not in html and "Held for accuracy review" not in html
    assert "Published" not in html and "Publication pending" not in html and "Review required" not in html
    assert "<p>" not in html and "<ul>" not in html


def test_review_status_png_omits_internal_review_reasons(tmp_path, monkeypatch):
    payload = {
        "name": "2021000599786X", "date": "04-Dec-2026",
        "summary": {"submitted": 1, "processed": 1, "published": 0, "successfully_completed": 0, "unsuccessful": 1,
                    "publication_pending": 1, "completion_percent": 0, "review_required": 1,
                    "duration_seconds": 130, "failure_breakdown": {}},
        "documents": [{"name": "2021000599786X.pdf", "state": "unsuccessful", "published": False,
                        "review_required": True,
                        "label": "Output not delivered",
                        "reason": "Held for accuracy review; see the job's source and correction findings."}],
    }
    written = []
    original = ImageDraw.ImageDraw.text

    def capture(draw, position, text, *args, **kwargs):
        written.append(str(text))
        return original(draw, position, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", capture)
    target = render_summary_png(payload, tmp_path / "missing-logo.webp", tmp_path / "summary.png")

    assert "Unsuccessful document reasons" in written
    assert any("Output not delivered" in text for text in written)
    assert not any("accuracy review" in text.lower() or "source review" in text.lower()
                   for text in written)
    with Image.open(target) as image:
        assert image.format == "PNG"
        assert image.size[0] == 1600 and image.size[1] >= 1060


def test_delivered_review_png_reports_success_without_review_details(tmp_path, monkeypatch):
    written = []
    original = ImageDraw.ImageDraw.text

    def capture(draw, position, text, *args, **kwargs):
        written.append(str(text))
        return original(draw, position, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", capture)
    payload = {
        "name": "Phase 2 Recovery", "date": "04-Dec-2026",
        "summary": {"submitted": 1, "processed": 1, "published": 1,
                    "successfully_completed": 1, "unsuccessful": 0, "completion_percent": 100,
                    "review_required": 1, "validation_passed": 0, "duration_seconds": 120},
        "documents": [{"name": "doc-review.pdf", "state": "processed", "published": True,
                        "review_required": True, "validation_passed": False,
                        "label": "Delivered — Review Required",
                        "reason": "Outputs were delivered; accuracy findings remain under review."}],
    }
    target = render_summary_png(payload, tmp_path / "missing-logo.webp", tmp_path / "review.png")
    assert any("SUCCESS" in text and "output delivered" in text for text in written)
    assert not any("review" in text.lower() for text in written)
    with Image.open(target) as image:
        assert image.format == "PNG"


def test_review_flags_override_stale_publication_success():
    result = {
        "submission_export": {
            "outputs": {"xml": {"valid": True}, "pptx": {"valid": True}},
            "publication": {"status": "published"},
        },
        "final_export": {"status": "completed", "source_review_required": True},
        "validation": {"issues": []},
    }
    assessed = _job_assessment("completed", "", result)
    assert assessed["review_required"] is True
    assert assessed["published"] is True
    assert assessed["validation_passed"] is False
    assert assessed["label"] == "Delivered — Review Required"


def test_success_email_requires_validated_outputs_and_publication():
    result = {
        "submission_export": {
            "outputs": {"xml": {"valid": True}, "pptx": {"valid": True}},
            "publication": {"status": "published"},
        },
        "validation": {"issues": []},
    }
    assessed = _job_assessment("completed", "", result)
    assert assessed["published"] is True
    assert assessed["validation_passed"] is True
    assert assessed["label"] == "Delivered — Validation Passed"
    html = _html_body({
        "name": "Generic Batch", "summary": {"submitted": 1, "processed": 1, "published": 1,
                    "successfully_completed": 1, "publication_pending": 0, "unsuccessful": 0, "completion_percent": 100,
                    "validation_passed": 1, "review_required": 0, "duration_seconds": 60},
        "documents": [{"name": "generic.pdf", **assessed}],
    })
    assert f"cid:{SUMMARY_CONTENT_ID}" in html
    assert "Successfully Completed: 1" not in html
    assert "Total processing duration: 1.0 minutes" not in html
    assert "Review required" not in html
    assert "Validation passed" not in html
    assert "Published successfully" not in html and "Publication pending" not in html


def test_notification_date_and_subject_use_actual_processing_completion(tmp_path, settings):
    workspace, _repo = notification_workspace(tmp_path, settings)
    try:
        notifier = EmailNotifier(workspace, dispatch_background=False)
        finished = "2020-02-03T12:34:00+00:00"
        payload = notifier._summary_payload("single", "doc-1:1", "browser-owner", "Annual Report", [{
            "name": "Annual Report.pdf", "state": "processed", "started": "2020-02-03T12:00:00+00:00",
            "finished": finished, "review_required": False, "validation_passed": True,
            "published": True, "category": "", "reason": "", "label": "Successfully Completed",
        }])
        expected_date = _email_date(datetime.fromisoformat(finished).astimezone(), "dd-MMM-yyyy")
        assert payload["date"] == expected_date
        assert payload["subject"] == f"DocuSync - Annual Report - {expected_date}"
    finally:
        workspace.worker.shutdown(wait=True)


def test_preview_generates_local_png_and_html_without_dispatch(tmp_path, settings):
    workspace, _repo = notification_workspace(tmp_path, settings)
    try:
        job_id, _result = seed_completed_job(workspace)
        notifier = EmailNotifier(workspace, dispatcher=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("preview must not dispatch to Outlook")), dispatch_background=False)
        preview = notifier.preview("single", f"doc-1:{job_id}")
        assert preview["status"] == "local_preview_ready"
        assert preview["outlook_account_verified"] is False
        assert preview["recipients"]["to"] == ["recipient@example.com"]
        assert "not sent" in Path(preview["html_path"]).read_text(encoding="utf-8").casefold()
        html = Path(preview["html_path"]).read_text(encoding="utf-8")
        assert "aria-label='Email body'" in html
        assert "/api/email/preview/" in html
        assert "Successfully Completed: 1" not in html
        assert "Review required" not in html
        with Image.open(preview["png_path"]) as image:
            assert image.format == "PNG"
            assert image.size == (1600, 1060)
    finally:
        workspace.worker.shutdown(wait=True)


def test_outlook_submission_embeds_summary_as_hidden_cid_image(tmp_path, monkeypatch):
    png = tmp_path / "summary.png"
    Image.new("RGB", (32, 24), "white").save(png, format="PNG")

    class Account:
        SmtpAddress = "sender@example.com"

    class Accounts:
        Count = 1

        @staticmethod
        def Item(_index):
            return Account()

    class Accessor:
        def __init__(self):
            self.properties = {}

        def SetProperty(self, key, value):
            self.properties[key] = value

    class Attachment:
        def __init__(self):
            self.PropertyAccessor = Accessor()

    class Attachments:
        def __init__(self):
            self.args = None
            self.item = Attachment()

        def Add(self, *args):
            self.args = args
            return self.item

    class Mail:
        def __init__(self):
            self.Attachments = Attachments()
            self.sent = False
            self.UserProperties = UserProperties()
            self.EntryID = "entry-123"

        def Send(self):
            self.sent = True
            self.Session.sent_items.append(self)

    class UserProperty:
        def __init__(self):
            self.Value = ""

    class UserProperties:
        def __init__(self):
            self.values = {}

        def Add(self, name, _kind, _folder_field=False):
            value = UserProperty()
            self.values[name] = value
            return value

        def Find(self, name, _builtin=True):
            return self.values.get(name)

    class Items:
        def __init__(self):
            self.values = []

        @property
        def Count(self):
            return len(self.values)

        def Item(self, index):
            return self.values[index - 1]

    class Folder:
        def __init__(self):
            self.Items = Items()

    class Namespace:
        Offline = False
        def __init__(self):
            self.sent_items = []
            self.folders = {4: Folder(), 5: Folder()}

        def GetDefaultFolder(self, folder_id):
            folder = self.folders[folder_id]
            if folder_id == 5:
                folder.Items.values = self.sent_items
            return folder

    namespace = Namespace()
    namespace.Accounts = Accounts()

    class Outlook:
        def __init__(self):
            self.mail = Mail()
            self.Session = namespace
            self.mail.Session = namespace

        def CreateItem(self, _kind):
            return self.mail

    app = Outlook()
    pythoncom = types.ModuleType("pythoncom")
    pythoncom.COINIT_APARTMENTTHREADED = 2
    pythoncom.CoInitializeEx = lambda _mode: None
    pythoncom.CoUninitialize = lambda: None
    win32com = types.ModuleType("win32com")
    win32client = types.ModuleType("win32com.client")
    win32client.Dispatch = lambda _name: app
    monkeypatch.setitem(sys.modules, "pythoncom", pythoncom)
    monkeypatch.setitem(sys.modules, "win32com", win32com)
    monkeypatch.setitem(sys.modules, "win32com.client", win32client)

    html = _html_body({})
    outcome = submit_message({"method": "outlook_classic", "from": "sender@example.com",
                              "to": ["recipient@example.com"], "cc": [],
                              "attach_status_image": True, "attach_document_outputs": False},
                              {"subject": "Test", "html_body": html, "png_path": str(png),
                               "notification_id": "notification-123"},
                             application=app)
    assert outcome["status"] == "sent_confirmed"
    assert outcome["delivery_confirmed"] is True
    assert outcome["entry_id"] == "entry-123"
    assert app.mail.BodyFormat == 2
    assert f"cid:{SUMMARY_CONTENT_ID}" in app.mail.HTMLBody
    assert app.mail.Attachments.args[0] == str(png)
    props = app.mail.Attachments.item.PropertyAccessor.properties
    assert props == {PR_ATTACH_CONTENT_ID: SUMMARY_CONTENT_ID,
                     PR_ATTACH_MIME_TAG: "image/png", PR_ATTACHMENT_HIDDEN: True}
    assert app.mail.sent
    namespace.sent_items.clear()
    namespace.folders[4].Items.values = [app.mail]
    verification = submit_message(
        {"method": "outlook_classic", "from": "sender@example.com",
         "attach_status_image": True, "attach_document_outputs": False},
        {"notification_id": "notification-123"}, action="verify_delivery", application=app)
    assert verification["status"] == "outbox_pending"
    assert verification["delivery_confirmed"] is False


def test_completion_notification_is_deduplicated_and_delivery_failure_isolated(tmp_path, settings):
    workspace, _repo = notification_workspace(tmp_path, settings)
    try:
        job_id, original_result = seed_completed_job(workspace)
        notifier = EmailNotifier(workspace, dispatch_background=False)
        first = notifier.completed_job("doc-1", job_id)
        second = notifier.completed_job("doc-1", job_id)
        assert first == second
        with workspace.db() as db:
            assert db.execute("SELECT count(*) FROM email_notifications").fetchone()[0] == 1
            saved_before = db.execute("SELECT result FROM jobs WHERE id=?", (job_id,)).fetchone()[0]

        notifier.dispatcher = lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("COM unavailable"))
        delivery = notifier.deliver(first)
        assert delivery["status"] == "outlook_com_error"
        with workspace.db() as db:
            saved_after = json.loads(db.execute("SELECT result FROM jobs WHERE id=?", (job_id,)).fetchone()[0])
        assert json.loads(saved_before) == original_result == saved_after
    finally:
        workspace.worker.shutdown(wait=True)


def test_email_retry_repeats_only_safe_pre_send_failures(tmp_path, settings, monkeypatch):
    workspace, _repo = notification_workspace(tmp_path, settings)
    try:
        job_id, _ = seed_completed_job(workspace)
        notifier = EmailNotifier(workspace, dispatch_background=False)
        calls = []

        def dispatcher(_config, _message, *, action):
            assert action == "send"
            calls.append(1)
            if len(calls) == 1:
                return {"status": "outlook_offline", "safe_to_retry": True}
            return {"status": "sent_confirmed", "entry_id": "sent-1"}

        notifier.dispatcher = dispatcher
        monkeypatch.setattr("ui.email_notifications.time.sleep", lambda _seconds: None)
        notification_id = notifier.completed_job("doc-1", job_id)
        delivered = notifier.deliver(notification_id)
        assert len(calls) == 2
        assert delivered["attempt_count"] == 2
        assert delivered["status"] == "sent_confirmed"
        assert delivered["outlook_entry_id"] == "sent-1"

        calls.clear()
        notifier.dispatcher = lambda *_args, **_kwargs: (
            calls.append(1) or {"status": "delivery_uncertain", "error": "uncertain"})
        second_id = notifier._register("single", f"doc-1:{job_id}", key_suffix=":uncertain")
        uncertain = notifier.deliver(second_id)
        assert len(calls) == 1
        assert uncertain["status"] == "delivery_uncertain"
        assert notifier.retry(second_id, "browser-owner")["retryable"] is False
    finally:
        workspace.worker.shutdown(wait=True)


def test_retry_refreshes_saved_delivery_summary_before_sending(tmp_path, settings):
    workspace, _repo = notification_workspace(tmp_path, settings)
    try:
        job_id, result = seed_completed_job(workspace)
        result["submission_export"]["publication"] = {"status": "not_ready"}
        with workspace.db() as db:
            db.execute("UPDATE jobs SET status='review',result=? WHERE id=?", (json.dumps(result), job_id))
        notifier = EmailNotifier(workspace, dispatcher=lambda *_args, **_kwargs: (
            _ for _ in ()).throw(AssertionError("Retry preparation must not send email")),
            dispatch_background=False)
        notification_id = notifier.completed_job("doc-1", job_id)
        original = notifier.get(notification_id)
        assert json.loads(original["summary_json"])["summary"]["successfully_completed"] == 0
        result["submission_export"]["publication"] = {"status": "published",
                                                        "accuracy_review_required": True}
        with workspace.db() as db:
            db.execute("UPDATE jobs SET result=? WHERE id=?", (json.dumps(result), job_id))
            db.execute("UPDATE email_notifications SET status='outlook_unavailable' WHERE id=?",
                       (notification_id,))
        assert notifier.retry(notification_id, "browser-owner")["status"] == "queued"
        refreshed = notifier.get(notification_id)
        assert refreshed["png_path"] != original["png_path"]
        assert json.loads(refreshed["summary_json"])["summary"]["successfully_completed"] == 1
        assert json.loads(refreshed["summary_json"])["summary"]["review_required"] == 1
    finally:
        workspace.worker.shutdown(wait=True)


def test_phase2_completion_email_waits_for_transient_publication_retry(tmp_path, settings):
    workspace, _repo = notification_workspace(tmp_path, settings)
    try:
        job_id, result = seed_completed_job(workspace)
        result["submission_export"]["publication"] = {"status": "failed", "error": "temporary file lock"}
        with workspace.db() as db:
            db.execute("UPDATE documents SET phase='2' WHERE id='doc-1'")
            db.execute("UPDATE jobs SET result=? WHERE id=?", (json.dumps(result), job_id))
        notifier = EmailNotifier(workspace, dispatch_background=False)
        assert notifier.completed_job("doc-1", job_id) is None
        with workspace.db() as db:
            assert db.execute("SELECT count(*) FROM email_notifications").fetchone()[0] == 0
            result["submission_export"]["publication"] = {"status": "published"}
            db.execute("UPDATE jobs SET result=? WHERE id=?", (json.dumps(result), job_id))
        notification_id = notifier.completed_job("doc-1", job_id)
        assert notification_id
        with workspace.db() as db:
            saved = json.loads(db.execute("SELECT summary_json FROM email_notifications WHERE id=?",
                                          (notification_id,)).fetchone()[0])
        assert saved["summary"]["successfully_completed"] == 1
        assert saved["summary"]["unsuccessful"] == 0
    finally:
        workspace.worker.shutdown(wait=True)


def test_folder_email_uses_intact_delivery_when_automatic_recovery_cannot_publish(tmp_path, settings):
    workspace, repo = notification_workspace(tmp_path, settings)
    try:
        first_job, first_result = seed_completed_job(workspace, owner=LOCAL_PHASE2_OWNER)
        output = repo / "phase-2" / "output"
        output.mkdir(parents=True)
        xml = output / "doc-1.xml"
        deck = output / "doc-1.pptx"
        source_deck = tmp_path / "source.pptx"
        xml.write_text("<document/>", encoding="utf-8")
        deck.write_bytes(b"published PowerPoint")
        source_deck.write_bytes(deck.read_bytes())
        first_result["submission_export"]["outputs"]["pptx"]["path"] = str(source_deck)
        first_result["submission_export"]["publication"] = {
            "status": "published", "output_folder": str(output),
            "files": [str(xml), str(deck)], "xml_sha256": sha256(xml.read_bytes()).hexdigest(),
            "accuracy_review_required": True,
        }
        first_result["final_export"]["source_review_required"] = True
        retry_result = {"submission_export": {"outputs": {"xml": {"valid": True}, "pptx": {}},
                                               "publication": {"status": "not_ready"}},
                        "final_export": {"source_review_required": True}}
        with workspace.db() as db:
            db.execute("UPDATE documents SET phase='2' WHERE id='doc-1'")
            db.execute("UPDATE jobs SET status='review',result=? WHERE id=?",
                       (json.dumps(first_result), first_job))
            db.execute("INSERT INTO phase2_folder_batches(batch_id,document_id,folder_name,source_path,created) "
                       "VALUES (?,?,?,?,?)", ("folder-1", "doc-1", "doc-1", "input/doc-1",
                                               "2026-12-03T08:00:00+00:00"))
            db.execute("""INSERT INTO jobs(document_id,status,created,started,finished,result,settings)
                         VALUES (?,?,?,?,?,?,?)""",
                       ("doc-1", "review", "2026-12-03T08:01:00+00:00", "2026-12-03T08:01:00+00:00",
                        "2026-12-03T08:02:00+00:00", json.dumps(retry_result),
                        json.dumps({"ocr_retry_pages": [1]})))
        notifier = EmailNotifier(workspace, dispatch_background=False)
        delivered = notifier._folder_payload("folder-1")
        assert delivered["summary"]["successfully_completed"] == 1
        assert delivered["summary"]["unsuccessful"] == 0
        assert delivered["summary"]["review_required"] == 1
        xml.unlink()
        missing = notifier._folder_payload("folder-1")
        assert missing["summary"]["successfully_completed"] == 0
        assert missing["summary"]["unsuccessful"] == 1
    finally:
        workspace.worker.shutdown(wait=True)


def test_phase2_delivery_update_email_is_idempotent_after_earlier_completion(tmp_path, settings):
    workspace, _repo = notification_workspace(tmp_path, settings)
    try:
        job_id, result = seed_completed_job(workspace)
        result["submission_export"]["publication"] = {"status": "review_required"}
        with workspace.db() as db:
            db.execute("UPDATE documents SET phase='2' WHERE id='doc-1'")
            db.execute("UPDATE jobs SET result=? WHERE id=?", (json.dumps(result), job_id))
        notifier = EmailNotifier(workspace, dispatch_background=False)

        assert notifier.completed_job("doc-1", job_id) is None

        result["submission_export"]["publication"] = {
            "status": "published", "xml_sha256": "a" * 64,
            "accuracy_review_required": True, "delivery_status": "delivered_review_required",
        }
        with workspace.db() as db:
            db.execute("UPDATE jobs SET result=? WHERE id=?", (json.dumps(result), job_id))
        delivery_update = notifier.publication_completed_job("doc-1", job_id)
        assert delivery_update
        assert notifier.publication_completed_job("doc-1", job_id) == delivery_update

        with workspace.db() as db:
            rows = list(db.execute("SELECT id,event_key,summary_json FROM email_notifications ORDER BY created,id"))
            assert len(rows) == 1
            update = rows[0]
        summary = json.loads(update["summary_json"])["summary"]
        assert summary["published"] == 1
        assert summary["unsuccessful"] == 0
        assert summary["review_required"] == 1
        assert ":delivery-" in update["event_key"]
        assert len(update["event_key"].rsplit(":delivery-", 1)[1]) == 16
        png_files = list(notifier.images.glob("*.png"))
        assert len(png_files) == 1
    finally:
        workspace.worker.shutdown(wait=True)


def test_reconciled_delivery_sends_one_identified_correction_with_delivery_counts(tmp_path, settings):
    workspace, _repo = notification_workspace(tmp_path, settings)
    try:
        job_id, result = seed_completed_job(workspace, owner=LOCAL_PHASE2_OWNER)
        result["submission_export"]["publication"] = {
            "status": "conflict", "error": "An existing output differed.",
            "accuracy_review_required": True,
        }
        with workspace.db() as db:
            db.execute("UPDATE documents SET phase='2',source_pptx='source.pptx' WHERE id='doc-1'")
            db.execute("UPDATE jobs SET status='review',result=? WHERE id=?", (json.dumps(result), job_id))
            db.execute("INSERT INTO phase2_folder_batches(batch_id,document_id,folder_name,source_path,created) "
                       "VALUES (?,?,?,?,?)", ("batch-correction", "doc-1", "doc-1", "input/doc-1",
                                               "2026-12-04T08:00:00+00:00"))
        notifier = EmailNotifier(workspace, dispatch_background=False)
        original = notifier.completed_job("doc-1", job_id)
        assert original
        with workspace.db() as db:
            prior = json.loads(db.execute("SELECT summary_json FROM email_notifications WHERE id=?",
                                          (original,)).fetchone()[0])
            assert prior["summary"]["successfully_completed"] == 0
            assert prior["summary"]["unsuccessful"] == 1
            db.execute("UPDATE email_notifications SET status='sent_confirmed' WHERE id=?", (original,))
            result["submission_export"]["publication"] = {
                "status": "published", "delivery_status": "delivered_review_required",
                "xml_sha256": "a" * 64, "accuracy_review_required": True,
            }
            db.execute("UPDATE jobs SET result=? WHERE id=?", (json.dumps(result), job_id))

        correction = notifier.publication_completed_job("doc-1", job_id)
        assert correction and correction != original
        assert notifier.publication_completed_job("doc-1", job_id) == correction
        with workspace.db() as db:
            row = db.execute("SELECT subject,summary_json FROM email_notifications WHERE id=?", (correction,)).fetchone()
            assert db.execute("SELECT count(*) FROM email_notifications").fetchone()[0] == 2
        saved = json.loads(row["summary_json"])
        assert row["subject"].startswith("CORRECTED DELIVERY — ")
        assert saved["summary"]["submitted"] == 1
        assert saved["summary"]["successfully_completed"] == 1
        assert saved["summary"]["unsuccessful"] == 0
        assert saved["summary"]["completion_percent"] == 100
        assert saved["summary"]["review_required"] == 1
        assert saved["summary"]["validation_passed"] == 0
        assert not saved["summary"]["failure_breakdown"]
    finally:
        workspace.worker.shutdown(wait=True)


def test_local_preview_routes_do_not_send_and_serve_only_generated_preview(tmp_path, settings):
    workspace, _repo = notification_workspace(tmp_path, settings)
    try:
        job_id, _result = seed_completed_job(workspace, owner=LOCAL_PHASE2_OWNER)
        workspace.notifications.dispatch_background = False
        application = Flask(__name__)
        application.register_blueprint(api)
        application.extensions["workspace"] = workspace
        client = application.test_client()

        config = client.get("/api/email/config")
        assert config.status_code == 200
        assert config.json["outlook_account_verification"] == {
            "status": "not_checked", "connection": "not_checked"}
        assert client.get("/api/notifications").json["notifications"] == []

        preview = client.post("/api/email/preview", json={})
        assert preview.status_code == 200
        assert preview.json["outlook_account_verified"] is False
        page = client.get(preview.json["preview_url"])
        assert page.status_code == 200
        assert b"not sent" in page.data.lower()
        with workspace.db() as db:
            assert db.execute("SELECT count(*) FROM email_notifications").fetchone()[0] == 0
    finally:
        workspace.worker.shutdown(wait=True)


def test_phase2_watcher_notification_preview_and_retry_are_accessible(tmp_path, settings):
    workspace, _repo = notification_workspace(tmp_path, settings)
    try:
        job_id, _result = seed_completed_job(workspace, owner=LOCAL_PHASE2_OWNER)
        workspace.notifications.dispatch_background = False
        preview = workspace.notifications.preview("single", f"doc-1:{job_id}", owner=LOCAL_PHASE2_OWNER)
        notification_id = "a" * 32
        with workspace.db() as db:
            db.execute("""INSERT INTO email_notifications
                (id,event_key,event_type,event_ref,owner,name,subject,status,created,updated,attempt_count,
                 config_sha256,summary_json,png_path,preview_path,error,submitted_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (notification_id, f"single:doc-1:{job_id}", "single", f"doc-1:{job_id}",
                 LOCAL_PHASE2_OWNER, "Annual Report", "Test summary", "outlook_unavailable",
                 "2026-12-03T08:01:00+00:00", "2026-12-03T08:01:00+00:00", 1, "{}", "{}",
                 preview["png_path"], preview["html_path"], "Outlook unavailable", None))

        application = Flask(__name__)
        application.register_blueprint(api)
        application.extensions["workspace"] = workspace
        client = application.test_client()

        listed = client.get("/api/notifications")
        assert listed.status_code == 200
        assert any(item["id"] == notification_id and item["retryable"]
                   for item in listed.json["notifications"])
        assert client.get(f"/api/notifications/{notification_id}/preview").status_code == 200
        image = client.get(f"/api/notifications/{notification_id}/image")
        assert image.status_code == 200
        assert image.mimetype == "image/png"

        retry = client.post(f"/api/notifications/{notification_id}/retry")
        assert retry.status_code == 202
        assert retry.json["status"] == "queued"
    finally:
        workspace.worker.shutdown(wait=True)
