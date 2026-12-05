"""Copy legacy Phase 1 files into the canonical repository layout without replacing data.

The migration is deliberately copy-only. The production database and the legacy tree
remain available for rollback until a separately approved deployment is completed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
from pathlib import Path
from shutil import copyfileobj, copystat


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def copy_verified(source: Path, target: Path, records: list[dict]) -> str:
    source_hash = sha256(source)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if not target.is_file() or sha256(target) != source_hash:
            raise FileExistsError(f"Refusing to replace conflicting Phase 1 data: {target}")
    else:
        with source.open("rb") as src, target.open("xb") as dst:
            copyfileobj(src, dst, 1024 * 1024)
            dst.flush()
        copystat(source, target)
        if sha256(target) != source_hash:
            target.unlink(missing_ok=True)
            raise OSError(f"Copied file failed SHA-256 verification: {target}")
    records.append({"source": str(source), "destination": str(target),
                    "size_bytes": source.stat().st_size, "sha256": source_hash})
    return source_hash


def copy_tree(source: Path, target: Path, records: list[dict], *,
              removed_runtime_copies: list[dict] | None = None,
              excluded_runtime: list[dict] | None = None) -> None:
    target.mkdir(parents=True, exist_ok=True)
    for folder, directories, filenames in os.walk(source, topdown=True, followlinks=False):
        current = Path(folder)
        for name in list(directories):
            item = current / name
            if item.is_symlink():
                raise OSError(f"Refusing to follow a symbolic link in the legacy tree: {item}")
            if name.casefold().startswith("docu-render-"):
                destination = target / item.relative_to(source)
                removed = []
                if destination.exists():
                    resolved = destination.resolve()
                    if not resolved.is_relative_to(target.resolve()) or not resolved.name.casefold().startswith("docu-render-"):
                        raise OSError(f"Refusing to prune a path outside canonical Phase 1 output: {resolved}")
                    for old_folder, _old_dirs, old_files in os.walk(destination, topdown=True, followlinks=False):
                        for old_name in old_files:
                            copied = Path(old_folder) / old_name
                            original = item / copied.relative_to(destination)
                            if copied.is_symlink() or not original.is_file() or sha256(copied) != sha256(original):
                                raise OSError(f"Refusing to prune a transient copy that differs from its legacy source: {copied}")
                            removed.append({"destination": str(copied), "sha256": sha256(copied),
                                            "size_bytes": copied.stat().st_size})
                    shutil.rmtree(destination)
                (excluded_runtime if excluded_runtime is not None else []).append(
                    {"source_directory": str(item), "removed_canonical_copies": len(removed),
                     "removed_bytes": sum(entry["size_bytes"] for entry in removed)})
                if removed_runtime_copies is not None:
                    removed_runtime_copies.extend(removed)
                directories.remove(name)
                continue
            (target / item.relative_to(source)).mkdir(parents=True, exist_ok=True)
        for name in filenames:
            item = current / name
            if item.is_symlink():
                raise OSError(f"Refusing to follow a symbolic link in the legacy tree: {item}")
            copy_verified(item, target / item.relative_to(source), records)


def input_hash_index(input_root: Path) -> tuple[dict[str, Path], dict[tuple[str, str], tuple[Path, Path]]]:
    pdfs: dict[str, Path] = {}
    pairs: dict[tuple[str, str], tuple[Path, Path]] = {}
    for pdf in sorted(input_root.rglob("*.pdf"), key=lambda path: path.as_posix().casefold()):
        if pdf.is_file() and not pdf.is_symlink():
            pdfs.setdefault(sha256(pdf), pdf)
    for pdf in sorted(input_root.rglob("*.pdf"), key=lambda path: path.as_posix().casefold()):
        decks = [path for path in pdf.parent.iterdir()
                 if path.is_file() and not path.is_symlink() and path.suffix.casefold() == ".pptx"
                 and path.stem.casefold() == pdf.stem.casefold()]
        if len(decks) == 1:
            key = (sha256(pdf), sha256(decks[0]))
            pairs.setdefault(key, (pdf, decks[0]))
    return pdfs, pairs


def migrate(repo: Path, legacy_root: Path | None = None, storage_root: Path | None = None) -> dict:
    legacy = legacy_root or repo / ".legacy-archive" / "phase-1"
    canonical = repo / "phase-1"
    storage = storage_root or repo / "storage"
    database = storage / "workspace.sqlite3"
    manifest_path = storage / "phase1-canonical-migration.json"
    if not database.is_file():
        raise FileNotFoundError(f"Production workspace database is not present: {database}")
    if not legacy.is_dir():
        raise FileNotFoundError(f"Legacy Phase 1 directory is not present: {legacy}")

    copies: list[dict] = []
    removed_runtime_copies: list[dict] = []
    excluded_runtime: list[dict] = []
    source_assets_present = (legacy / "Assets").is_dir()
    for name in ("input", "output", "Assets"):
        source, target = legacy / name, canonical / name
        if name == "Assets" and not source.exists():
            target.mkdir(parents=True, exist_ok=True)
            continue
        if not source.is_dir():
            raise FileNotFoundError(f"Legacy Phase 1 directory is missing: {source}")
        copy_tree(source, target, copies,
                  removed_runtime_copies=removed_runtime_copies if name == "output" else None,
                  excluded_runtime=excluded_runtime if name == "output" else None)

    input_root = canonical / "input"
    pdf_index, pair_index = input_hash_index(input_root)
    recovered = input_root / "_database-recovered"
    document_map = []
    pair_locations: dict[tuple[str, str], tuple[Path, Path]] = dict(pair_index)
    pdf_locations: dict[str, Path] = dict(pdf_index)
    with sqlite3.connect(f"file:{database.as_posix()}?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        rows = list(db.execute("""SELECT id,filename,source_pptx,phase FROM documents
                                  WHERE phase='1' ORDER BY created,id"""))
        for row in rows:
            document_id = row["id"]
            source_folder = storage / document_id
            source_pdf = source_folder / "source.pdf"
            if not source_pdf.is_file():
                document_map.append({"document_id": document_id, "status": "source_pdf_missing"})
                continue
            pdf_hash = sha256(source_pdf)
            deck_path = None
            deck_hash = None
            if row["source_pptx"]:
                source_deck = source_folder / "source.pptx"
                if not source_deck.is_file():
                    document_map.append({"document_id": document_id,
                                         "status": "source_pptx_missing", "pdf_sha256": pdf_hash})
                    continue
                deck_hash = sha256(source_deck)
                pair_key = (pdf_hash, deck_hash)
                if pair_key not in pair_locations:
                    folder = recovered / document_id
                    target_pdf = folder / Path(row["filename"]).name
                    target_deck = folder / Path(row["source_pptx"]).name
                    copy_verified(source_pdf, target_pdf, copies)
                    copy_verified(source_deck, target_deck, copies)
                    pair_locations[pair_key] = (target_pdf, target_deck)
                    pdf_locations.setdefault(pdf_hash, target_pdf)
                target_pdf, deck_path = pair_locations[pair_key]
            else:
                target_pdf = pdf_locations.get(pdf_hash)
                if target_pdf is None:
                    folder = recovered / document_id
                    target_pdf = folder / Path(row["filename"]).name
                    copy_verified(source_pdf, target_pdf, copies)
                    pdf_locations[pdf_hash] = target_pdf
            document_map.append({"document_id": document_id, "status": "mapped",
                                 "source_pdf": str(target_pdf.relative_to(canonical)),
                                 "source_pptx": (str(deck_path.relative_to(canonical)) if deck_path else None),
                                 "pdf_sha256": pdf_hash, "pptx_sha256": deck_hash})

    if manifest_path.is_file():
        previous = json.loads(manifest_path.read_text(encoding="utf-8"))
        known_destinations = {str(Path(item["destination"])).casefold() for item in copies}
        for item in previous.get("copied_sha256_manifest", []):
            destination = Path(item["destination"])
            if str(destination).casefold() in known_destinations:
                continue
            if any(part.casefold().startswith("docu-render-") for part in destination.parts) and not destination.exists():
                source = Path(item["source"])
                if not source.is_file() or sha256(source) != item["sha256"]:
                    raise FileExistsError(f"A pruned runtime copy has no matching preserved legacy source: {source}")
                continue
            source = Path(item["source"])
            if (not source.is_file() or not destination.is_file()
                    or sha256(source) != item["sha256"] or sha256(destination) != item["sha256"]):
                raise FileExistsError(f"A previous canonical copy no longer matches its legacy source: {destination}")
            copies.append(item)
            known_destinations.add(str(destination).casefold())

    # The copy set is independently checked after all source and database files are present.
    for record in copies:
        target = Path(record["destination"])
        if not target.is_file() or target.stat().st_size != record["size_bytes"] or sha256(target) != record["sha256"]:
            raise OSError(f"Post-copy verification failed: {target}")

    report = {
        "schema_version": 1,
        "mode": "copy_only_no_database_write_no_ai_processing",
        "legacy_root": str(legacy),
        "canonical_root": str(canonical),
        "database": str(database),
        "database_sha256_before": sha256(database),
        "database_phase1_document_records": len(document_map),
        "database_phase1_records_mapped": sum(item["status"] == "mapped" for item in document_map),
        "database_phase1_records_missing_source": [item for item in document_map if item["status"] != "mapped"],
        "legacy_assets_directory_present": source_assets_present,
        "copied_file_count": len(copies),
        "copied_bytes": sum(item["size_bytes"] for item in copies),
        "excluded_legacy_runtime_profiles": excluded_runtime,
        "copied_sha256_manifest": copies,
        "document_source_map": document_map,
        "original_1129_file_baseline_manifest_found": False,
        "note": "This verifies byte-for-byte copies from the files present at migration time. It is not a comparison to the unavailable original 1,129-file baseline.",
    }
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if manifest_path.exists():
        previous = json.loads(manifest_path.read_text(encoding="utf-8"))
        previous_records = previous.get("copied_sha256_manifest", [])
        previous_files = {(item["destination"], item["sha256"]) for item in previous_records}
        new_files = {(item["destination"], item["sha256"]) for item in copies}
        removed_files = {(item["destination"], item["sha256"]) for item in removed_runtime_copies}
        pruned_previous = set()
        for item in previous_records:
            destination = Path(item["destination"])
            if (any(part.casefold().startswith("docu-render-") for part in destination.parts)
                    and not destination.exists()):
                source = Path(item["source"])
                if not source.is_file() or sha256(source) != item["sha256"]:
                    raise FileExistsError(f"A pruned runtime copy has no matching preserved legacy source: {source}")
                pruned_previous.add((item["destination"], item["sha256"]))
        unaccounted = previous_files - (new_files | removed_files | pruned_previous)
        if (previous.get("mode") != "copy_only_no_database_write_no_ai_processing" or unaccounted):
            sample = sorted(unaccounted)[:5]
            raise FileExistsError(f"Refusing to replace a conflicting migration manifest: {manifest_path}; "
                                  f"unaccounted prior copies={len(unaccounted)} sample={sample}")
        temp = manifest_path.with_suffix(".tmp")
        temp.write_text(serialized, encoding="utf-8")
        temp.replace(manifest_path)
    else:
        temp = manifest_path.with_suffix(".tmp")
        temp.write_text(serialized, encoding="utf-8")
        temp.replace(manifest_path)
    if sha256(database) != report["database_sha256_before"]:
        raise OSError("The production database changed during the copy-only migration.")
    return {key: report[key] for key in ("legacy_root", "canonical_root", "database_phase1_document_records",
                                          "database_phase1_records_mapped", "copied_file_count", "copied_bytes",
                                          "database_sha256_before", "original_1129_file_baseline_manifest_found")}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--legacy-root", type=Path,
                        help="Optional preserved legacy Phase 1 directory; defaults to the migration archive.")
    parser.add_argument("--storage", type=Path, help="Production workspace storage directory; defaults to repo/storage.")
    args = parser.parse_args()
    print(json.dumps(migrate(args.repo.resolve(), args.legacy_root.resolve() if args.legacy_root else None,
                             args.storage.resolve() if args.storage else None), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
