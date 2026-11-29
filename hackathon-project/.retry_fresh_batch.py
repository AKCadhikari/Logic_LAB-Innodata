from __future__ import annotations
import json
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "project"))
from config.settings import Settings
from ui.workspace import Workspace

BATCH_ID = "3f81b1a1c0964e7c91b30fd2dcfdafc3"
STORAGE = ROOT / "storage"
OUTPUT = ROOT.parent / "phase-1" / "output"


def main() -> int:
    uri = f"file:{STORAGE / 'workspace.sqlite3'}?mode=ro"
    with sqlite3.connect(uri, uri=True) as check:
        busy_jobs = check.execute("SELECT id,status FROM jobs WHERE status IN ('queued','running')").fetchall()
        busy_pptx = check.execute("SELECT id,status FROM presentation_jobs WHERE status IN ('queued','running')").fetchall()
        busy_queue = check.execute("SELECT id,pending,active FROM bulk_jobs WHERE active=1 OR pending IS NOT NULL").fetchall()
        batch_rows = check.execute("""
            SELECT b.id,j.status,j.result FROM bulk_jobs b
            LEFT JOIN jobs j ON j.id=(SELECT MAX(id) FROM jobs WHERE document_id=b.id)
            WHERE b.batch_id=? ORDER BY b.rowid
        """, (BATCH_ID,)).fetchall()
    if busy_jobs or busy_pptx or busy_queue:
        print("REFUSED: workspace is not idle", busy_jobs, busy_pptx, busy_queue, flush=True)
        return 2
    if len(batch_rows) != 12:
        print("REFUSED: expected 12 saved jobs, found", len(batch_rows), flush=True)
        return 2

    ws = Workspace(STORAGE, Settings.load(default_schema_profile="sample"), OUTPUT)
    scheduled = []
    try:
        for job_id, status, result_text in batch_rows:
            result = json.loads(result_text or "{}")
            final = result.get("final_export") or {}
            if status not in {"review", "completed"}:
                print("SKIP", job_id, status, flush=True)
                continue
            if final.get("source_validation"):
                print("SKIP: already validated", job_id, flush=True)
                continue
            accepted = ws.bulk.retry(job_id, missing_outputs=True)
            if accepted:
                scheduled.append(job_id)
                print("SCHEDULED", job_id, status, flush=True)
            else:
                print("NOT SCHEDULED", job_id, status, flush=True)
        print("TOTAL SCHEDULED", len(scheduled), "batch", BATCH_ID, flush=True)

        last = 0.0
        while True:
            with ws.db() as db:
                rows = db.execute("""
                    SELECT b.folder,b.pending,b.active,j.status,j.done,j.total,j.result
                    FROM bulk_jobs b LEFT JOIN jobs j
                      ON j.id=(SELECT MAX(id) FROM jobs WHERE document_id=b.id)
                    WHERE b.batch_id=? ORDER BY b.rowid
                """, (BATCH_ID,)).fetchall()
            busy = [r for r in rows if r["active"] or r["pending"]]
            now = time.monotonic()
            if now - last >= 30 or not busy:
                print("BATCH STATE", flush=True)
                for row in rows:
                    result = json.loads(row["result"] or "{}")
                    process = result.get("processing") or {}
                    stage = process.get("stage") or result.get("stage")
                    if row["active"] or row["pending"] or row["status"] not in {"completed", "review"}:
                        print(f"  {row['folder']}: pending={row['pending']} active={row['active']} status={row['status']} progress={row['done']}/{row['total']} stage={stage}", flush=True)
                last = now
            if not busy:
                break
            time.sleep(5)

        print("FINAL REPORTS", flush=True)
        for row in rows:
            result = json.loads(row["result"] or "{}")
            final = result.get("final_export") or {}
            validation = final.get("source_validation") or {}
            summary = validation.get("summary") or {}
            print(f"  {row['folder']}: status={row['status']} export={final.get('status')} validation={summary} zip={bool(final.get('zip_path') or final.get('download_url'))}", flush=True)
        return 0
    finally:
        ws.worker.shutdown(wait=True)


if __name__ == "__main__":
    raise SystemExit(main())
