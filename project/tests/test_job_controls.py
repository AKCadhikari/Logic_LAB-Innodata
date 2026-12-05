from __future__ import annotations

import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest

from config.settings import Settings
from ui.server import app, configure_workspace
from ui.workspace import now


@pytest.fixture
def control_workspace(tmp_path):
    previous = app.extensions.get("workspace")
    if previous:
        previous.worker.shutdown(wait=True, cancel_futures=True)
    config = tmp_path / "settings.json"
    config.write_text(json.dumps({"ocr_enabled": False, "doclayout_enabled": False,
                                  "docling_enabled": False}), encoding="utf-8")
    configure_workspace(tmp_path / "storage", str(config), tmp_path / "output")
    ws = app.extensions["workspace"]
    ws.worker.shutdown(wait=True, cancel_futures=True)
    pool = ThreadPoolExecutor(max_workers=1)
    ws.worker = pool
    app.config["TESTING"] = True
    client = app.test_client()
    client.get("/api/documents")
    token = client.get_cookie("docusync_workspace").value
    owner = hashlib.sha256(token.encode()).hexdigest()
    yield client, ws, owner
    pool.shutdown(wait=True, cancel_futures=True)


def add_document(ws, owner, *, bulk_path=None):
    document_id = uuid4().hex
    with ws.db() as db:
        db.execute("INSERT INTO documents(id,filename,created,owner,phase,bulk_path) VALUES (?,?,?,?,?,?)",
                   (document_id, "isolated.pdf", now(), owner, "1", bulk_path))
        job_id = ws._create_job(db, document_id)
    return document_id, job_id


def wait_status(ws, job_id, expected, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with ws.db() as db:
            row = db.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row and row["status"] == expected:
            return
        time.sleep(.02)
    pytest.fail(f"Job {job_id} did not reach {expected}.")


def test_pause_resume_stop_and_resume_use_job_scoped_checkpoints(control_workspace, monkeypatch):
    client, ws, owner = control_workspace
    document_id, job_id = add_document(ws, owner)
    entered, release = Event(), Event()
    invocations = []

    def fake_process_pdf(_pdf, _settings, _out, _work, _audit, *, checkpoint_hook=None, **_kwargs):
        invocations.append(1)
        checkpoint_hook(1, "page_start")
        entered.set()
        if len(invocations) in {1, 2}:
            assert release.wait(5)
        checkpoint_hook(1, "page_complete")
        return {"ok": False, "error": "fixture ended after checkpoint", "page_log": [],
                "validation": {"issues": []}}

    monkeypatch.setattr("ui.workspace.process_pdf", fake_process_pdf)
    assert ws._submit(document_id, job_id)
    assert entered.wait(5)
    base = f"/api/documents/{document_id}/jobs/{job_id}/control"

    response = client.post(base + "/pause")
    assert response.status_code == 202 and response.json["accepted"]
    release.set()
    wait_status(ws, job_id, "paused")
    response = client.post(base + "/resume")
    assert response.status_code == 202 and response.json["accepted"]
    wait_status(ws, job_id, "failed")

    # A stopped attempt is submitted again with a fresh worker token.
    entered.clear()
    release.clear()
    with ws.db() as db:
        db.execute("UPDATE jobs SET status='queued',control='run',finished=NULL,error=NULL WHERE id=?", (job_id,))
    assert ws._submit(document_id, job_id)
    assert entered.wait(5)
    response = client.post(base + "/stop")
    assert response.status_code == 202 and response.json["accepted"]
    release.set()
    wait_status(ws, job_id, "stopped")
    entered.clear()
    response = client.post(base + "/resume")
    assert response.status_code == 202 and response.json["accepted"]
    wait_status(ws, job_id, "failed")
    assert len(invocations) == 3


def test_cancel_isolated_to_selected_job_and_next_queued_job_runs(control_workspace, monkeypatch):
    client, ws, owner = control_workspace
    first_doc, first_job = add_document(ws, owner)
    next_doc, next_job = add_document(ws, owner)
    first_entered, release_first, next_started = Event(), Event(), Event()

    def fake_process_pdf(_pdf, _settings, _out, work, _audit, *, checkpoint_hook=None, **_kwargs):
        checkpoint_hook(1, "page_start")
        if work.name == str(first_job):
            first_entered.set()
            assert release_first.wait(5)
            checkpoint_hook(1, "page_complete")
        else:
            next_started.set()
            checkpoint_hook(1, "page_complete")
        return {"ok": False, "error": "fixture ended", "page_log": [], "validation": {"issues": []}}

    monkeypatch.setattr("ui.workspace.process_pdf", fake_process_pdf)
    assert ws._submit(first_doc, first_job)
    assert ws._submit(next_doc, next_job)
    assert first_entered.wait(5)
    response = client.post(f"/api/documents/{first_doc}/jobs/{first_job}/control/cancel")
    assert response.status_code == 202 and response.json["accepted"]
    release_first.set()
    wait_status(ws, first_job, "canceled")
    assert next_started.wait(5)
    wait_status(ws, next_job, "failed")
    with ws.db() as db:
        first = db.execute("SELECT status,control FROM jobs WHERE id=?", (first_job,)).fetchone()
        following = db.execute("SELECT status,control FROM jobs WHERE id=?", (next_job,)).fetchone()
    assert tuple(first) == ("canceled", "cancel")
    assert following["control"] == "run"


def test_bulk_control_endpoint_is_scoped_to_one_folder(control_workspace):
    client, ws, owner = control_workspace
    batch_id = uuid4().hex
    active_doc, active_job = add_document(ws, owner, bulk_path=f"bulk/{batch_id}/active")
    queued_doc = uuid4().hex
    with ws.db() as db:
        db.execute("INSERT INTO bulk_batches(id,owner,phase,created) VALUES (?,?,?,?)",
                   (batch_id, owner, "1", now()))
        db.execute("INSERT INTO bulk_jobs(id,batch_id,folder,active) VALUES (?,?,?,1)",
                   (active_doc, batch_id, "active"))
        db.execute("INSERT INTO bulk_jobs(id,batch_id,folder,pending,queued_at) VALUES (?,?,?,?,?)",
                   (queued_doc, batch_id, "queued", "start", now()))
        db.execute("UPDATE jobs SET status='running' WHERE id=?", (active_job,))

    base = f"/api/bulk/batches/{batch_id}/jobs"
    pause = client.post(f"{base}/{active_doc}/control/pause")
    assert pause.status_code == 202 and pause.json["accepted"]
    canceled = client.post(f"{base}/{queued_doc}/cancel")
    assert canceled.status_code == 200 and canceled.json["canceled"] == 1
    with ws.db() as db:
        active = db.execute("SELECT control,status FROM jobs WHERE id=?", (active_job,)).fetchone()
        queued = db.execute("SELECT pending,canceled FROM bulk_jobs WHERE id=?", (queued_doc,)).fetchone()
    assert tuple(active) == ("pause", "running")
    assert queued["pending"] is None and queued["canceled"] == 1


def test_bulk_cancel_running_folder_prevents_retry_and_starts_next(control_workspace, monkeypatch):
    client, ws, owner = control_workspace
    batch_id = uuid4().hex
    active_doc, active_job = add_document(ws, owner, bulk_path=f"bulk/{batch_id}/active")
    next_doc = uuid4().hex
    entered, release, next_started = Event(), Event(), Event()
    next_finished = Event()
    with ws.db() as db:
        db.execute("INSERT INTO bulk_batches(id,owner,phase,created) VALUES (?,?,?,?)",
                   (batch_id, owner, "1", now()))
        db.execute("INSERT INTO bulk_jobs(id,batch_id,folder,active) VALUES (?,?,?,1)",
                   (active_doc, batch_id, "active"))
        db.execute("INSERT INTO documents(id,filename,created,owner,phase,bulk_path) VALUES (?,?,?,?,?,?)",
                   (next_doc, "next.pdf", now(), owner, "1", f"bulk/{batch_id}/next"))
        db.execute("INSERT INTO bulk_jobs(id,batch_id,folder,pending,queued_at) VALUES (?,?,?,?,?)",
                   (next_doc, batch_id, "next", "start", now()))

    def fake_process_pdf(_pdf, _settings, _out, work, _audit, *, checkpoint_hook=None, **_kwargs):
        checkpoint_hook(1, "page_start")
        if work.parent.name == active_doc:
            entered.set()
            assert release.wait(5)
            checkpoint_hook(1, "page_complete")
        else:
            next_started.set()
            checkpoint_hook(1, "page_complete")
        return {"ok": False, "error": "fixture ended", "page_log": [], "validation": {"issues": []}}

    monkeypatch.setattr("ui.workspace.process_pdf", fake_process_pdf)
    finish = ws.bulk._finished

    def track_finished(document_id):
        finish(document_id)
        if document_id == next_doc:
            next_finished.set()

    monkeypatch.setattr(ws.bulk, "_finished", track_finished)
    assert ws._submit(active_doc, active_job, on_done=lambda: ws.bulk._finished(active_doc))
    assert entered.wait(5)
    canceled = client.post(f"/api/bulk/batches/{batch_id}/jobs/{active_doc}/cancel")
    assert canceled.status_code == 200 and canceled.json["canceled"] == 1
    release.set()
    wait_status(ws, active_job, "canceled")
    assert next_started.wait(5)
    assert next_finished.wait(5)
    with ws.db() as db:
        active = db.execute("SELECT status,control FROM jobs WHERE id=?", (active_job,)).fetchone()
        canceled_folder = db.execute("SELECT active,canceled,auto_retries,pending FROM bulk_jobs WHERE id=?",
                                     (active_doc,)).fetchone()
        queued_folder = db.execute("SELECT active,canceled,pending FROM bulk_jobs WHERE id=?", (next_doc,)).fetchone()
        next_job = db.execute("SELECT MAX(id) FROM jobs WHERE document_id=?", (next_doc,)).fetchone()[0]
    assert tuple(active) == ("canceled", "cancel")
    assert tuple(canceled_folder) == (0, 1, 1, None)
    assert tuple(queued_folder) == (0, 0, None)
    wait_status(ws, next_job, "failed")
