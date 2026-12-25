"""Integrity tests for frozen Golden Dataset v1.0 and v1 baseline metrics."""

from __future__ import annotations

import csv
from pathlib import Path

GOLDEN_CSV = Path(__file__).resolve().parent.parent / "docs" / "eval" / "golden_dataset_v1.csv"
RUBRIC_MD = Path(__file__).resolve().parent.parent / "docs" / "eval_rubric.md"

C1 = "【人工标注1】系统判定是否正确(对/错)"
C2 = "【人工标注2】你认为应属级别(P0/P1/常规/纯噪音)"
C3 = "【人工标注3】策略三问可用度(1-5分,仅A组填)"


def _load_golden() -> list[dict[str, str]]:
    with GOLDEN_CSV.open("r", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def test_eval_artifacts_exist() -> None:
    assert GOLDEN_CSV.exists(), "Frozen golden dataset must exist in docs/eval/"
    assert RUBRIC_MD.exists(), "Eval rubric must exist in docs/eval_rubric.md"


def test_golden_dataset_completeness() -> None:
    rows = _load_golden()
    assert len(rows) == 50
    a_rows = [r for r in rows if r["sample_id"].startswith("A")]
    b_rows = [r for r in rows if r["sample_id"].startswith("B")]
    assert len(a_rows) == 25
    assert len(b_rows) == 25

    for r in rows:
        assert r[C1].strip() in {"对", "错"}, f"Missing/invalid c1 on {r['sample_id']}"
    for r in a_rows:
        score = float(r[C3].strip())
        assert 1.0 <= score <= 5.0, f"Invalid 3Q score on {r['sample_id']}: {score}"


def test_v1_baseline_metrics_reproducible() -> None:
    rows = _load_golden()
    a_rows = [r for r in rows if r["sample_id"].startswith("A")]
    b_rows = [r for r in rows if r["sample_id"].startswith("B")]

    p0_rows = [r for r in a_rows if "P0" in r["system_decision"]]
    p0_tp = sum(1 for r in p0_rows if r[C1].strip() == "对")
    assert len(p0_rows) == 10
    assert p0_tp == 1

    a_correct = sum(1 for r in a_rows if r[C1].strip() == "对")
    b_correct = sum(1 for r in b_rows if r[C1].strip() == "对")
    assert a_correct == 12
    assert b_correct == 23
    assert a_correct + b_correct == 35

    avg_score = sum(float(r[C3].strip()) for r in a_rows) / len(a_rows)
    assert round(avg_score, 2) == 3.12
