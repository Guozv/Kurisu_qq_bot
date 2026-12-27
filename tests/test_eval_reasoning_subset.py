"""Small-sample evaluation must never turn unreviewed labels into ground truth."""

import json
import sys

import pytest

from scripts import eval_reasoning as evaluation


def sample(text):
    return {"text": text, "scope": "private", "context": "plain", "label": "unreviewed"}


def test_partial_uses_only_reviewed_non_contiguous_ids():
    rows = {"1": sample("早安"), "5": sample("请分析性能"), "16": sample("请调研"), "74": sample("提醒我")}
    labels = {"74": "operation", "5": "question"}
    actual = evaluation.evaluate(rows, labels=labels, predictions=labels, partial=True)
    assert actual["samples"] == 2
    assert actual["labels"] == {"question": 1, "operation": 1, "casual": 0}
    assert actual["shortcut"] == {"question": 1}
    assert actual["needs_model"] == 1 and actual["reviewed_labels"]
    assert actual["recall"] == actual["operation_accuracy"] == 1
    assert actual["casual_false_upgrade_rate"] is None
    assert actual["accepted"] is False
    with pytest.raises(ValueError):
        evaluation.evaluate(rows, labels=labels, predictions=labels)


def test_failures_and_skips_keep_original_denominators():
    labels = {str(i): kind for i, kind in enumerate(["question", "casual", "operation"] * 2, 1)}
    predictions = {**labels, "4": "failed", "5": "question", "6": "skipped"}
    result = evaluation.evaluate(evaluation.samples(), labels=labels, predictions=predictions, partial=True)
    assert result["failed"] == result["skipped"] == 1
    assert result["samples"] == 6
    assert result["recall"] == result["operation_accuracy"] == result["casual_false_upgrade_rate"] == 0.5


def test_partial_mode_never_grants_full_acceptance():
    rows = evaluation.samples()
    labels = {k: row["label"] for k, row in rows.items()}
    assert evaluation.evaluate(rows, labels=labels, predictions=labels)["accepted"]
    assert not evaluation.evaluate(rows, labels=labels, predictions=labels, partial=True)["accepted"]


@pytest.mark.parametrize(
    ("labels", "predictions"),
    [
        (None, {"1": "casual"}),
        ({}, {}),
        ({"1": "casual"}, None),
        ({"1": "casual"}, {}),
        ({"9999": "casual"}, {"9999": "question"}),
        ({"1": "casual"}, {"1": "casual", "2": "casual"}),
        ({"1": "casual"}, {"2": "casual"}),
        ({"1": "skipped"}, {"1": "casual"}),
        ({"1": "failed"}, {"1": "casual"}),
        ({"1": []}, {"1": "casual"}),
        ({"1": "casual"}, {"1": "unknown"}),
        ({"1": "casual"}, {"1": {}}),
        (["casual"], ["casual"]),
    ],
)
def test_partial_rejects_implicit_truth_and_unmatched_decisions(labels, predictions):
    with pytest.raises(ValueError):
        evaluation.evaluate(evaluation.samples(), labels=labels, predictions=predictions, partial=True)


def test_report_is_anonymous_and_excludes_unreviewed_or_private_data():
    rows = {
        "12": sample("请分析代码"),
        "17": sample("未标注保留样本"),
        "31": sample("你好"),
        "34": sample("给我列个计划"),
        "98": sample("还有呢"),
    }
    labels = {"31": "casual", "12": "operation", "34": "operation", "98": "question"}
    decisions = {
        "31": dict(predicted="casual", route="ordinary", ms=0, reason="模型未申请升档"),
        "12": dict(predicted="question", route="explicit", ms=None, reason="命中分析规则"),
        "34": dict(predicted="failed", route="failed", ms=100, reason="请求超时", content="模型原文"),
        "98": dict(predicted="skipped", route="skipped", ms=None, reason="未执行"),
    }
    result = evaluation.report(rows, labels, decisions, model="demo", at=100)
    assert result["at"] == 100 and result["model"] == "demo"
    assert result["samples"] == 4
    assert result["shortcut_count"] == 1
    assert result["model_calls"] == 2 and result["model_p95_ms"] == 100
    assert result["failed"] == result["skipped"] == 1
    assert result["recall"] == result["operation_accuracy"] == result["casual_false_upgrade_rate"] == 0
    assert len(result["errors"]) == 3
    assert all(
        set(row) == {"text", "scope", "context", "expected", "predicted", "reason", "route"}
        for row in result["errors"]
    )
    assert {row["reason"] for row in result["errors"]} == {"命中分析规则", "请求超时", "未执行"}
    public = json.dumps(result, ensure_ascii=False)
    assert all(hidden not in public for hidden in ("未标注保留样本", "模型原文", "unreviewed", "你好"))


def test_report_no_model_or_missing_class():
    result = evaluation.report(
        {"1": sample("解释这个概念")},
        {"1": "question"},
        {"1": dict(predicted="question", route="explicit", ms=None, reason="")},
        model="demo",
        at=1.2,
    )
    assert result["model_calls"] == 0
    assert result["model_p50_ms"] is None and result["model_p95_ms"] is None
    assert result["operation_accuracy"] is None and result["casual_false_upgrade_rate"] is None
    assert result["errors"] == []


@pytest.mark.parametrize("ms", [True, -1, "10", float("nan"), float("inf")])
def test_report_rejects_invalid_latency(ms):
    with pytest.raises(ValueError):
        evaluation.report(
            evaluation.samples(),
            {"1": "casual"},
            {"1": dict(predicted="casual", route="ordinary", reason="常规处理", ms=ms)},
            model="demo",
            at=1,
        )


def test_cli_requires_explicit_subset_and_rejects_duplicate_ids(tmp_path, monkeypatch, capsys):
    gold = tmp_path / "labels.json"
    replay = tmp_path / "predictions.json"
    gold.write_text('{"9":"operation"}')
    replay.write_text('{"9":"operation"}')
    monkeypatch.setattr(
        sys, "argv", ["evaluate", "--partial", "--labels", str(gold), "--predictions", str(replay)]
    )
    evaluation.main()
    item = json.loads(capsys.readouterr().out)
    assert item["samples"] == 1 and item["operation_accuracy"] == 1 and not item["accepted"]
    replay.write_text('{"9":"casual","9":"operation"}')
    with pytest.raises(SystemExit) as rc:
        evaluation.main()
    assert rc.value.code == 2
    assert not capsys.readouterr().out


def test_local_operation_counts_as_rule():
    result = evaluation.report(
        {"89": sample("记住我更喜欢简短回复")},
        {"89": "operation"},
        {"89": dict(predicted="operation", route="operation", reason="本地操作", ms=None)},
        model="demo",
        at=100,
    )
    assert result["shortcut_count"] == 1 and result["model_calls"] == 0
    assert result["operation_accuracy"] == 1 and not result["errors"]
