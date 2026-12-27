"""Offline tier evaluation; no login, HTTP or mutable database required.

python -m scripts.eval_reasoning --blind > /tmp/intent-blind.jsonl
python -m scripts.eval_reasoning --labels reviewed.json --predictions replay.json

The TSV is an initial, individually specified synthetic set, not human validation.
Both optional JSON files map the printed sample ID to "casual", "question", or
"operation". Predictions from end-to-end replay can also mark "failed" or "skipped".
Without real model decisions, report shortcut coverage only, never certify recall.
"""

from __future__ import annotations

import argparse
import csv
import json
from collections import Counter
from pathlib import Path

from packages.core.reasoning_turn import shortcut

DATA = Path(__file__).with_name("tiering_samples.tsv")
KINDS = {"casual", "question", "operation"}


def samples():
    with DATA.open(encoding="utf8") as fp:
        rows = csv.DictReader(fp, delimiter="\t")
        return {str(index): row for index, row in enumerate(rows, 1)}


def evaluate(rows, *, labels=None, predictions=None):
    gold = {key: row["label"] for key, row in rows.items()} if labels is None else labels
    if not isinstance(gold, dict) or set(gold) != set(rows) or not set(gold.values()) <= KINDS:
        raise ValueError("Labels must cover every sample ID once")
    if predictions is not None and (
        not isinstance(predictions, dict)
        or set(predictions) != set(rows)
        or not set(predictions.values()) <= KINDS | {"failed", "skipped"}
    ):
        raise ValueError("Missing/invalid prediction. Record failures or skips explicitly")
    shortcut_counts = Counter()
    for key, row in rows.items():
        path = shortcut(
            row["text"],
            images=row["context"] == "image",
            previous=row["context"] == "follow",
            automatic=row["scope"] == "auto",
            replying_to_bot=row["context"] == "quote",
        )
        if path:
            shortcut_counts[gold[key]] += 1
    counts = Counter(gold.values())
    result = {
        "samples": len(rows),
        "labels": dict(counts),
        "reviewed_labels": labels is not None,
        "shortcut": dict(shortcut_counts),
        "needs_model": len(rows) - sum(shortcut_counts.values()),
    }
    if predictions is not None:
        correct = sum(gold[key] == "question" and choice == "question" for key, choice in predictions.items())
        wrong = sum(gold[key] == "casual" and choice == "question" for key, choice in predictions.items())
        recall = correct / max(1, counts["question"])
        false_positive = wrong / max(1, counts["casual"])
        result.update(
            recall=recall,
            casual_false_upgrade_rate=false_positive,
            failed=list(predictions.values()).count("failed"),
            skipped=list(predictions.values()).count("skipped"),
            accepted=bool(
                labels is not None
                and len(gold) >= 200
                and counts["casual"] > 0
                and counts["question"] > 0
                and recall >= 0.95
                and false_positive < 0.10
            ),
        )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--blind", action="store_true", help="Print unlabelled cases for independent review")
    parser.add_argument("--labels", type=Path)
    parser.add_argument("--predictions", type=Path)
    args = parser.parse_args()
    rows = samples()
    if args.blind:
        for key, row in rows.items():
            print(
                json.dumps({"id": key, **{k: v for k, v in row.items() if k != "label"}}, ensure_ascii=False)
            )
    else:

        def read(path):
            return json.loads(path.read_text(encoding="utf8")) if path else None

        print(
            json.dumps(
                evaluate(rows, labels=read(args.labels), predictions=read(args.predictions)),
                ensure_ascii=False,
            )
        )


if __name__ == "__main__":
    main()
