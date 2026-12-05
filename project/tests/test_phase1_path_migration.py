from __future__ import annotations

import json
import sqlite3

from ui.workspace import Workspace


def seed_legacy_workspace(database, legacy_input, legacy_output):
    connection = sqlite3.connect(database)
    connection.executescript("""
        CREATE TABLE documents (
            id TEXT PRIMARY KEY, filename TEXT NOT NULL, created TEXT NOT NULL,
            title TEXT, lang TEXT, approved INTEGER NOT NULL DEFAULT 0,
            previous_id TEXT REFERENCES documents(id), phase TEXT NOT NULL DEFAULT '1',
            owner TEXT, source_pptx TEXT, upload_key TEXT, bulk_path TEXT
        );
        CREATE TABLE jobs (
            id INTEGER PRIMARY KEY, document_id TEXT NOT NULL REFERENCES documents(id),
            status TEXT NOT NULL, created TEXT NOT NULL, started TEXT, finished TEXT,
            done INTEGER NOT NULL DEFAULT 0, total INTEGER NOT NULL DEFAULT 0,
            control TEXT NOT NULL DEFAULT 'run', run_token TEXT,
            error TEXT, result TEXT, settings TEXT NOT NULL
        );
        CREATE TABLE local_profile (id INTEGER PRIMARY KEY, name TEXT NOT NULL, batch_owner TEXT);
        CREATE TABLE presentation_jobs (
            id TEXT PRIMARY KEY, owner TEXT NOT NULL, phase TEXT NOT NULL, filename TEXT NOT NULL,
            input_path TEXT NOT NULL, output_folder TEXT NOT NULL, status TEXT NOT NULL,
            created TEXT NOT NULL, started TEXT, finished TEXT, progress TEXT, result TEXT,
            error TEXT, document_id TEXT REFERENCES documents(id)
        );
        INSERT INTO local_profile(id,name) VALUES (1,'Local reviewer');
    """)
    result = {"source_pdf": str(legacy_input / "sample.pdf"),
              "final_export": {"output_folder": str(legacy_output),
                               "xml_path": str(legacy_output / "result.xml"),
                               "missing_path": str(legacy_output / "not-copied.xml")}}
    connection.execute("INSERT INTO documents(id,filename,created,phase) VALUES ('doc-1','sample.pdf','now','1')")
    connection.execute("INSERT INTO jobs(id,document_id,status,created,finished,result,settings) "
                        "VALUES (1,'doc-1','completed','created','finished',?,'{}')",
                        (json.dumps(result),))
    presentation_result = {"output_filename": "fixed.pptx", "path": str(legacy_output / "fixed.pptx")}
    connection.execute("""INSERT INTO presentation_jobs
                        (id,owner,phase,filename,input_path,output_folder,status,created,result)
                        VALUES ('ppt-1','owner','1','source.pptx',?,?, 'completed','created',?)""",
                       (str(legacy_input / "sample.pptx"), str(legacy_output),
                        json.dumps(presentation_result)))
    connection.commit()
    connection.close()
    return result, presentation_result


def test_phase1_paths_rebase_only_to_verified_copies_and_keep_database_backup(tmp_path, settings):
    repo = tmp_path / "repo"
    legacy = repo / ".legacy-archive" / "phase-1"
    canonical = repo / "phase-1"
    legacy_input, legacy_output = legacy / "input", legacy / "output"
    canonical_input, canonical_output = canonical / "input", canonical / "output"
    for folder in (legacy_input, legacy_output, canonical_input, canonical_output):
        folder.mkdir(parents=True, exist_ok=True)
    for name in ("sample.pdf", "sample.pptx"):
        (legacy_input / name).write_bytes(name.encode())
        (canonical_input / name).write_bytes(name.encode())
    for name in ("result.xml", "fixed.pptx"):
        (legacy_output / name).write_bytes(name.encode())
        (canonical_output / name).write_bytes(name.encode())

    storage = tmp_path / "storage"
    storage.mkdir()
    history_input = storage / "phase-input-history" / "phase-1" / "web-history"
    history_output = storage / "phase-output-history" / "phase-1" / "web-history"
    history_input.mkdir(parents=True)
    history_output.mkdir(parents=True)
    for name in ("sample.pdf", "sample.pptx"):
        (history_input / name).write_bytes((legacy_input / name).read_bytes())
    for name in ("result.xml", "fixed.pptx"):
        (history_output / name).write_bytes((legacy_output / name).read_bytes())
    database = storage / "workspace.sqlite3"
    original_job, original_presentation = seed_legacy_workspace(database, legacy_input, legacy_output)

    workspace = Workspace(storage, settings, canonical_output, phase2_root=repo)
    try:
        assert workspace._phase1_path_backup
        backup = sqlite3.connect(workspace._phase1_path_backup)
        backup_job = json.loads(backup.execute("SELECT result FROM jobs WHERE id=1").fetchone()[0])
        backup.close()
        assert backup_job == original_job

        with workspace.db() as db:
            job = json.loads(db.execute("SELECT result FROM jobs WHERE id=1").fetchone()[0])
            presentation = json.loads(db.execute("SELECT result FROM presentation_jobs WHERE id='ppt-1'").fetchone()[0])
            paths = db.execute("SELECT input_path,output_folder,status FROM presentation_jobs WHERE id='ppt-1'").fetchone()
            migration = db.execute("SELECT updated_rows,backup_path FROM workspace_migrations").fetchone()
        assert job["source_pdf"] == str(history_input / "sample.pdf")
        assert job["final_export"]["xml_path"] == str(history_output / "result.xml")
        assert job["final_export"]["missing_path"] == original_job["final_export"]["missing_path"]
        assert presentation["path"] == str(history_output / "fixed.pptx")
        assert paths["input_path"] == str(history_input / "sample.pptx")
        assert paths["output_folder"] == str(history_output)
        assert paths["status"] == "completed"
        assert migration["updated_rows"] == 2
        assert migration["backup_path"] == workspace._phase1_path_backup
        assert original_presentation["path"] == str(legacy_output / "fixed.pptx")
    finally:
        workspace.worker.shutdown(wait=True)
