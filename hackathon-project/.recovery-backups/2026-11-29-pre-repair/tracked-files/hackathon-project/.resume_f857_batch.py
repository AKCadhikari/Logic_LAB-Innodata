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


BATCH = "f85787a5158c4edeb5edfb20e09ebd20"
STORAGE = ROOT / "storage"
OUTPUT = ROOT.parent / "phase-1" / "output"


def main() -> int:
    uri = f"file:{STORAGE / 'workspace.sqlite3'}?mode=ro"
    with sqlite3.connect(uri, uri=True) as db:
        busy = db.execute("SELECT id,status FROM jobs WHERE status IN ('queued','running')").fetchall()
        presentations = db.execute(
            "SELECT id,status FROM presentation_jobs WHERE status IN ('queued','running')"
        ).fetchall()
        queue = db.execute(
            "SELECT id,pending,active FROM bulk_jobs WHERE pending IS NOT NULL OR active=1"
        ).fetchall()
        rows = db.execute(
            """SELECT k.id,k.folder,j.status FROM bulk_jobs k
               LEFT JOIN jobs j ON j.id=(SELECT MAX(id) FROM jobs WHERE document_id=k.id)
               WHERE k.batch_id=? ORDER BY k.rowid""",
            (BATCH,),
        ).fetchall()
        pairs = db.execute(
            """SELECT job_id,count(DISTINCT kind) FROM bulk_files
               WHERE status='valid' AND kind IN ('pdf','pptx')
                 AND job_id IN (SELECT id FROM bulk_jobs WHERE batch_id=?)
               GROUP BY job_id""",
            (BATCH,),
        ).fetchall()
    if busy or presentations or queue:
        raise RuntimeError(f"Workspace is not idle: jobs={busy}, presentations={presentations}, queue={queue}")
    if len(rows) != 12 or len(pairs) != 12 or any(pair[1] != 2 for pair in pairs):
        raise RuntimeError(f"Saved PDF/PPTX pairs incomplete: rows={len(rows)}, pairs={pairs}")

    ws = Workspace(STORAGE, Settings.load(default_schema_profile="sample"), OUTPUT)
    ws.settings.doclayout_enabled = True
    ws.settings.docling_enabled = False
    try:
        for job_id, folder, status in rows:
            if status not in {"review", "failed", "completed"}:
                raise RuntimeError(f"Unexpected status for {folder}: {status}")
            if not ws.bulk.retry(job_id, missing_outputs=status == "completed"):
                raise RuntimeError(f"Could not retry {folder} ({status})")
            print(f"SCHEDULED {folder} previous={status}", flush=True)
        print(f"RESUMED all {len(rows)} pairs for {BATCH}", flush=True)

        last = 0.0
        while True:
            with ws.db() as db:
                live = db.execute(
                    """SELECT k.folder,k.pending,k.active,j.status,j.done,j.total,j.result
                       FROM bulk_jobs k LEFT JOIN jobs j
                         ON j.id=(SELECT MAX(id) FROM jobs WHERE document_id=k.id)
                       WHERE k.batch_id=? ORDER BY k.rowid""",
                    (BATCH,),
                ).fetchall()
            busy = [row for row in live if row["active"] or row["pending"]]
            if time.monotonic() - last >= 30 or not busy:
                print("BATCH STATE", flush=True)
                for row in live:
                    result = json.loads(row["result"] or "{}")
                    process = result.get("processing") or result
                    print(
                        f"  {row['folder']}: pending={row['pending']} active={row['active']} "
                        f"status={row['status']} progress={row['done']}/{row['total']} "
                        f"stage={process.get('stage')}",
                        flush=True,
                    )
                last = time.monotonic()
            if not busy:
                break
            time.sleep(5)

        print("FINAL REPORTS", flush=True)
        for row in live:
            result = json.loads(row["result"] or "{}")
            final = result.get("final_export") or {}
            validation = final.get("source_validation") or {}
            summary = validation.get("summary") or {}
            print(
                f"  {row['folder']}: status={row['status']} export={final.get('status')} "
                f"checks={summary} zip={bool(final.get('zip_path') or final.get('download_url'))}",
                flush=True,
            )
        return 0
    finally:
        ws.worker.shutdown(wait=True)


if __name__ == "__main__":
    raise SystemExit(main())
