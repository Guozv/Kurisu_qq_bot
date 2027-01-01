"""Offline tier evaluation; no login, HTTP or mutable database required.

python -m scripts.eval_reasoning --blind > /tmp/intent-blind.jsonl
python -m scripts.eval_reasoning --labels reviewed.json --predictions replay.json

Add --partial with a nonempty subset of reviewed IDs and predictions for those IDs.
Partial results never pass the full evaluation gate.

The TSV is an initial, individually specified synthetic set, not human validation.
Both optional JSON files map the printed sample ID to "casual", "question", or
"operation". Predictions from end-to-end replay can also mark "failed" or "skipped".
Without real model decisions, report shortcut coverage only, never certify recall.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
from collections import Counter
from pathlib import Path

from packages.core.reasoning_turn import shortcut

DATA = Path(__file__).with_name("tiering_samples.tsv")
KINDS = {"casual", "question", "operation"}


def samples():
    with DATA.open(encoding="utf8") as fp:
        rows = csv.DictReader(fp, delimiter="\t")
        return {str(index): row for index, row in enumerate(rows, 1)}


def _valid_choices(values, allowed):
    return isinstance(values, dict) and all(isinstance(v, str) and v in allowed for v in values.values())


def evaluate(rows, *, labels=None, predictions=None, partial=False):
    if partial:
        if not labels or not _valid_choices(labels, KINDS) or not labels.keys() <= rows.keys():
            raise ValueError("Partial evaluation requires nonempty reviewed labels with known IDs")
        if predictions is None:
            raise ValueError("Partial evaluation requires explicit predictions")
        rows = {key: rows[key] for key in labels}

    gold = {key: row["label"] for key, row in rows.items()} if labels is None else labels
    if not _valid_choices(gold, KINDS) or gold.keys() != rows.keys():
        raise ValueError("Labels must cover every sample ID once")
    if predictions is not None and (
        not _valid_choices(predictions, KINDS | {"failed", "skipped"}) or predictions.keys() != rows.keys()
    ):
        raise ValueError("Missing/invalid prediction. Record failures or skips explicitly")
    shortcut_counts = Counter()
    for key, row in rows.items():
        path = row["scope"] == "private" and shortcut(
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
        "labels": {k: counts[k] for k in sorted(KINDS)} if partial else dict(counts),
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
                not partial
                and labels is not None
                and len(gold) >= 200
                and counts["casual"] > 0
                and counts["question"] > 0
                and recall >= 0.95
                and false_positive < 0.10
            ),
        )
        if partial:
            operations = sum(gold[k] == choice == "operation" for k, choice in predictions.items())
            result.update(
                recall=recall if counts["question"] else None,
                casual_false_upgrade_rate=false_positive if counts["casual"] else None,
                operation_accuracy=operations / counts["operation"] if counts["operation"] else None,
            )
    return result


def _valid_time(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def report(rows, labels, decisions, *, model, at):
    """Project only reviewed synthetic cases, route explanations and aggregate timing."""
    if not isinstance(model, str) or not model.strip() or not _valid_time(at):
        raise ValueError("Invalid replay metadata")
    if not isinstance(decisions, dict):
        raise ValueError("Invalid replay")
    predictions = {}
    times = []
    for key, item in decisions.items():
        if (
            not isinstance(item, dict)
            or not {"predicted", "route", "reason", "ms"} <= item.keys()
            or item["route"]
            not in ("explicit", "image", "followup", "tool", "ordinary", "operation", "failed", "skipped")
            or not isinstance(item["reason"], str)
        ):
            raise ValueError("Invalid decision")
        predictions[key] = item["predicted"]
        ms = item["ms"]
        if ms is not None:
            if not _valid_time(ms):
                raise ValueError("Invalid model latency")
            times.append(ms)
    stats = evaluate(rows, labels=labels, predictions=predictions, partial=True)
    times.sort()

    def percentile(p):
        return times[math.ceil(len(times) * p) - 1] if times else None

    # Reasons are fixed explanations generated by the replay adapter. Never copy
    # a complete decision, model response, internal sample ID or provisional label.
    errors = []
    for key, expected in labels.items():
        if predictions[key] != expected:
            errors.append(
                {
                    **{k: rows[key][k] for k in ("text", "scope", "context")},
                    "expected": expected,
                    **{k: decisions[key][k] for k in ("predicted", "reason", "route")},
                }
            )
    return {
        "at": at,
        "model": model,
        **{
            k: stats[k]
            for k in (
                "samples",
                "labels",
                "recall",
                "casual_false_upgrade_rate",
                "operation_accuracy",
                "failed",
                "skipped",
            )
        },
        "model_calls": len(times),
        "model_p50_ms": percentile(0.50),
        "model_p95_ms": percentile(0.95),
        # Personal operations can be routed locally before the GPT shortcut.
        "shortcut_count": sum(d["ms"] is None and d["predicted"] in KINDS for d in decisions.values()),
        "errors": errors,
    }


def _unique_ids(pairs):
    choices = dict(pairs)
    if len(choices) != len(pairs):
        raise ValueError("Duplicate sample ID")
    return choices


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--partial", action="store_true", help="Score reviewed IDs only; no formal acceptance")
    mode.add_argument("--blind", action="store_true", help="Print unlabelled cases for independent review")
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
            return (
                json.loads(path.read_text(encoding="utf8"), object_pairs_hook=_unique_ids) if path else None
            )

        try:
            result = evaluate(
                rows, labels=read(args.labels), predictions=read(args.predictions), partial=args.partial
            )
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
        print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
