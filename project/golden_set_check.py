"""Compare named baseline and candidate XML artifacts against unchanged references."""
from __future__ import annotations

import argparse
import hashlib
import json
from collections import defaultdict
from pathlib import Path
from statistics import mean

from lxml import etree

from quality.xml_alignment import evaluate_xml


METRICS = (
    "character_error_rate", "word_error_rate", "content_recall", "content_precision",
    "duplicate_text_rate", "matched_pair_reading_order", "matched_bbox_iou_at_least_half",
    "table_cell_accuracy", "equation_label_recall", "heading_hierarchy_accuracy", "page_count_accuracy",
)


def evaluate_manifest(path: Path) -> dict:
    manifest = json.loads(path.read_text(encoding="utf-8"))
    cases = manifest["cases"]
    if not cases or len({case["id"] for case in cases}) != len(cases):
        raise ValueError("Supply at least one case with a distinct ID.")
    results = []
    groups = defaultdict(list)
    for case in cases:
        reference = (path.parent / case["reference"]).read_bytes()
        result = {"id": case["id"], "groups": case.get("groups", []),
                  "reference_sha256": hashlib.sha256(reference).hexdigest()}
        for side in ("baseline", "candidate"):
            source = path.parent / case[side]
            if not source.is_file():
                result[side] = {"status": "missing_xml", "file": str(source)}
                continue
            data = source.read_bytes()
            labels = (json.loads((path.parent / case["equation_labels"]).read_text(encoding="utf-8"))
                      if "equation_labels" in case else None)
            assessment = evaluate_xml(reference, data, labels=labels)
            result[side] = {"status": "evaluated", "sha256": hashlib.sha256(data).hexdigest(), **assessment}
        results.append(result)
        for group in {"all", *result["groups"]}:
            groups[group].append(result)

    summary = {}
    for group, rows in sorted(groups.items()):
        paired = [row for row in rows if all("counts" in row[side] for side in ("baseline", "candidate"))]
        metrics = {}
        for metric in METRICS:
            values = [(row["baseline"].get(metric), row["candidate"].get(metric)) for row in paired]
            measured = [(before, after) for before, after in values if before is not None and after is not None]
            if measured:
                before, after = map(mean, zip(*measured))
                metrics[metric] = {"baseline": round(before, 4), "candidate": round(after, 4),
                                   "delta": round(after - before, 4), "documents": len(measured)}
        summary[group] = {"cases": len(rows), "paired": len(paired), "metrics": metrics}
    return {"reference_scope": manifest.get("reference_scope", "supplied references"),
            "groups": summary, "cases": results,
            "status": "local_reference_comparison"}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    try:
        report = evaluate_manifest(args.manifest)
        with args.out.open("x", encoding="utf-8") as output:
            json.dump(report, output, ensure_ascii=False, indent=2)
            output.write("\n")
    except (OSError, ValueError, KeyError, TypeError, etree.XMLSyntaxError) as error:
        parser.exit(2, f"Evaluation failed: {error}\n")
    return int(any(row["candidate"]["status"] != "evaluated"
                   or row["candidate"]["validation"]["issues"] for row in report["cases"]))


if __name__ == "__main__":
    raise SystemExit(main())
