"""Unit tests for offline evaluation metrics calculator in tools/run_eval.py."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _load_eval_module():
    spec = importlib.util.spec_from_file_location("run_eval", PROJECT_ROOT / "tools" / "run_eval.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["run_eval"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_v1_baseline_score_predictions_matches_documented_metrics() -> None:
    mod = _load_eval_module()
    samples = mod.load_golden_samples()
    assert len(samples) == 50

    v1_preds = {s.sample_id: s.v1_decision for s in samples}
    m = mod.score_predictions(samples, v1_preds)

    assert m.total == 50
    assert m.consistent == 35
    assert m.p0_pred == 10
    assert m.p0_tp == 1
    assert m.p0_fp == 9
    assert m.hard_imp_total == 9
    assert m.hard_imp_recalled == 8
    assert m.strict_imp_total == 10
    assert m.strict_imp_recalled == 8


def test_perfect_predictions_yield_100_percent() -> None:
    mod = _load_eval_module()
    samples = mod.load_golden_samples()

    perfect_preds = {}
    for s in samples:
        if s.gold_label == "P1待核实":
            perfect_preds[s.sample_id] = "P1"
        else:
            perfect_preds[s.sample_id] = s.gold_label

    m = mod.score_predictions(samples, perfect_preds)
    assert m.consistent == 50
    assert m.p0_fp == 0
    assert m.p1_fp == 0
    assert m.hard_recall == 1.0
    assert m.strict_recall == 1.0
