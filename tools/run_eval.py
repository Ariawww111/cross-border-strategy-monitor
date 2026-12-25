"""Offline evaluation harness for v2 backtest (50-sample Golden Dataset) & 4-model benchmark.

Strictly read-only with respect to SQLite state and never sends emails.
"""

from __future__ import annotations

import asyncio
import csv
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

from dotenv import dotenv_values
from openai import AsyncOpenAI, BadRequestError

from strategy_monitor.config import load_app_config
from strategy_monitor.core.analyzer import (
    AnalyzerValidationError,
    _apply_rule_guards_detailed,
    _build_main_analysis_prompts,
    build_signal_pool,
    extract_json_object,
)
from strategy_monitor.core.prefilter import LocalPreFilter
from strategy_monitor.models import (
    ConfidenceTier,
    DiffBundle,
    InventoryContext,
    PreFilterMode,
    RawItem,
    RunMode,
    SeverityLevel,
    SourceLayer,
)

GOLDEN_CSV = PROJECT_ROOT / "docs" / "eval" / "golden_dataset_v1.csv"

C1 = "【人工标注1】系统判定是否正确(对/错)"
C2 = "【人工标注2】你认为应属级别(P0/P1/常规/纯噪音)"
C3 = "【人工标注3】策略三问可用度(1-5分,仅A组填)"


@dataclass(frozen=True)
class GoldenSample:
    sample_id: str
    eval_group: str
    report_date: str
    title: str
    summary: str
    url: str
    source_name: str
    layer: SourceLayer
    confidence_tier: ConfidenceTier
    v1_decision: str
    gold_label: str  # P0 / P1 / P1待核实 / 常规 / 未入选


@dataclass
class EvalMetrics:
    total: int
    consistent: int
    p0_pred: int
    p0_tp: int
    p0_fp: int
    p1_pred: int
    p1_tp: int
    p1_fp: int
    hard_imp_total: int
    hard_imp_recalled: int
    strict_imp_total: int
    strict_imp_recalled: int
    json_calls: int = 0
    json_first_pass: int = 0
    scope_out_dropped: int = 0
    l3_downgraded: int = 0
    total_latency_s: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0

    @property
    def consistency_rate(self) -> float:
        return self.consistent / self.total if self.total else 0.0

    @property
    def p0_precision(self) -> float:
        return self.p0_tp / self.p0_pred if self.p0_pred else 1.0

    @property
    def hard_recall(self) -> float:
        return self.hard_imp_recalled / self.hard_imp_total if self.hard_imp_total else 0.0

    @property
    def strict_recall(self) -> float:
        return self.strict_imp_recalled / self.strict_imp_total if self.strict_imp_total else 0.0

    @property
    def json_pass_rate(self) -> float:
        return self.json_first_pass / self.json_calls if self.json_calls else 0.0


def _extract_summary_for_replay(row: dict[str, str]) -> str:
    raw = (row.get("summary_or_three_questions") or "").strip()
    m = re.search(r"【摘要】([^\n]+)", raw)
    if m:
        return m.group(1).strip()
    return raw[:300]


def _parse_sys_level(sd: str) -> str:
    if "P0" in sd:
        return "P0"
    if "P1" in sd:
        return "P1"
    if "常规" in sd:
        return "常规"
    return "未入选"


def load_golden_samples(csv_path: Path = GOLDEN_CSV) -> list[GoldenSample]:
    samples: list[GoldenSample] = []
    with csv_path.open("r", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            v1_lvl = _parse_sys_level(row["system_decision"])
            c2_val = row[C2].strip()
            if c2_val:
                gold = c2_val
            elif row[C1].strip() == "对":
                gold = v1_lvl
            else:
                gold = "常规"

            raw_url = (row["url"] or "").split(" ; ")[0].strip()
            if not raw_url.startswith("http"):
                raw_url = f"https://example.com/eval/{row['sample_id']}"

            tier_str = (row["confidence_tier"] or "").strip()
            if tier_str.startswith("L1"):
                tier = ConfidenceTier.L1_OFFICIAL
            elif tier_str.startswith("L3"):
                tier = ConfidenceTier.L3_RUMOR
            else:
                tier = ConfidenceTier.L2_AUTHORITATIVE

            dim_or_src = row.get("dimensions_or_source", "")
            layer = SourceLayer.L1
            if dim_or_src.startswith("L2"):
                layer = SourceLayer.L2
            elif dim_or_src.startswith("L1+"):
                layer = SourceLayer.L1_PLUS

            samples.append(
                GoldenSample(
                    sample_id=row["sample_id"],
                    eval_group=row["eval_group"],
                    report_date=row["report_date"],
                    title=row["title"].strip(),
                    summary=_extract_summary_for_replay(row),
                    url=raw_url,
                    source_name=dim_or_src or "eval_archive",
                    layer=layer,
                    confidence_tier=tier,
                    v1_decision=v1_lvl,
                    gold_label=gold,
                )
            )
    return samples


def score_predictions(
    samples: list[GoldenSample],
    predictions: dict[str, str],
) -> EvalMetrics:
    """Compute exact rubric metrics comparing predicted level vs frozen gold_label.

    Predicted level is one of: 'P0', 'P1', '常规', '未入选'.
    Consistency rule:
    - Gold 'P0' matches pred 'P0'
    - Gold 'P1' or 'P1待核实' matches pred 'P1'
    - Gold '常规' or '未入选' matches pred in ('常规', '未入选') (neither triggers P0/P1 alert)
    """
    m = EvalMetrics(
        total=len(samples),
        consistent=0,
        p0_pred=0,
        p0_tp=0,
        p0_fp=0,
        p1_pred=0,
        p1_tp=0,
        p1_fp=0,
        hard_imp_total=0,
        hard_imp_recalled=0,
        strict_imp_total=0,
        strict_imp_recalled=0,
    )

    for s in samples:
        pred = predictions.get(s.sample_id, "未入选")
        gold = s.gold_label

        if pred == "P0":
            m.p0_pred += 1
            if gold == "P0":
                m.p0_tp += 1
            else:
                m.p0_fp += 1
        elif pred == "P1":
            m.p1_pred += 1
            if gold in ("P1", "P1待核实", "P0"):
                m.p1_tp += 1
            else:
                m.p1_fp += 1

        # Consistency
        if gold == "P0" and pred == "P0":
            m.consistent += 1
        elif gold in ("P1", "P1待核实") and pred == "P1":
            m.consistent += 1
        elif gold in ("常规", "未入选", "纯噪音") and pred in ("常规", "未入选"):
            m.consistent += 1

        # Recall
        if gold in ("P0", "P1"):
            m.hard_imp_total += 1
            if pred in ("P0", "P1"):
                m.hard_imp_recalled += 1
        if gold in ("P0", "P1", "P1待核实"):
            m.strict_imp_total += 1
            if pred in ("P0", "P1"):
                m.strict_imp_recalled += 1

    return m


async def run_model_on_samples(
    *,
    model_name: str,
    api_key: str,
    base_url: str,
    samples: list[GoldenSample],
    batch_size: int = 5,
    max_tokens: int = 4096,
    concurrency: int = 2,
) -> tuple[EvalMetrics, dict[str, dict[str, Any]]]:
    cfg = load_app_config(PROJECT_ROOT / "config")
    prefilter = LocalPreFilter(cfg.taxonomy)
    client = AsyncOpenAI(api_key=api_key, base_url=base_url, timeout=180.0, max_retries=5)
    sem = asyncio.Semaphore(concurrency)

    batches = [samples[i : i + batch_size] for i in range(0, len(samples), batch_size)]

    async def _run_batch(batch_idx: int, batch: list[GoldenSample]) -> dict[str, Any]:
        raw_items: list[RawItem] = []
        l3_down = 0
        for s in batch:
            item = RawItem(
                source_id=f"eval_{s.sample_id}",
                source_name=s.source_name,
                layer=s.layer,
                confidence_tier=s.confidence_tier,
                title=s.title,
                url=s.url,
                summary=s.summary,
                fetched_at=datetime(2026, 12, 23, 0, 0, tzinfo=timezone.utc),
            )
            kept, _ = prefilter.filter_items([item], PreFilterMode.NONE)
            enriched = kept[0]
            if enriched.confidence_tier != item.confidence_tier:
                l3_down += 1
            raw_items.append(enriched)

        report_date = batch[-1].report_date
        bundle = DiffBundle(run_mode=RunMode.INCREMENTAL, new_articles=raw_items)
        pool = build_signal_pool(raw_items, [], summary_max_chars=260)
        sys_p, usr_p = _build_main_analysis_prompts(
            pool, bundle, InventoryContext(enabled=False), report_date
        )

        extra_kwargs: dict[str, Any] = {}
        is_qwen3 = "dashscope" in base_url.lower() and "qwen3" in model_name.lower()
        if is_qwen3:
            extra_kwargs["extra_body"] = {"enable_thinking": False}

        async with sem:
            t0 = time.perf_counter()
            try:
                resp = await client.chat.completions.create(
                    model=model_name,
                    messages=[
                        {"role": "system", "content": sys_p},
                        {"role": "user", "content": usr_p},
                    ],
                    temperature=0.1,
                    max_tokens=max_tokens,
                    response_format={"type": "json_object"},
                    **extra_kwargs,
                )
            except BadRequestError:
                resp = await client.chat.completions.create(
                    model=model_name,
                    messages=[
                        {"role": "system", "content": sys_p},
                        {"role": "user", "content": usr_p},
                    ],
                    temperature=0.1,
                    max_tokens=max_tokens,
                )
            dt = time.perf_counter() - t0

        p_tok = (resp.usage.prompt_tokens or 0) if resp.usage else 0
        c_tok = (resp.usage.completion_tokens or 0) if resp.usage else 0
        raw_content = (resp.choices[0].message.content or "").strip() if resp.choices else ""

        preds: dict[str, str] = {s.sample_id: "未入选" for s in batch}
        cards: dict[str, dict[str, Any]] = {}
        scope_out = 0
        json_ok = 0

        try:
            payload = extract_json_object(raw_content)
            json_ok = 1
        except AnalyzerValidationError:
            return {
                "preds": preds, "cards": cards, "json_ok": 0,
                "scope_out": 0, "l3_down": l3_down, "dt": dt, "p_tok": p_tok, "c_tok": c_tok,
            }

        guarded = _apply_rule_guards_detailed(
            payload,
            pool=pool,
            taxonomy=cfg.taxonomy,
            bundle=bundle,
            inventory_ctx=InventoryContext(enabled=False),
            report_date=report_date,
            run_id=f"eval_{model_name}_{batch_idx}",
        )
        for fail in guarded.dropped_cards:
            if "Scope out" in fail.reason:
                scope_out += 1

        url_to_sid = {s.url: s.sample_id for s in batch}
        sev_rank = {"未入选": 0, "常规": 1, "P1": 2, "P0": 3}
        for card in guarded.report.key_events:
            c_sev = card.severity.value
            for ref in card.references:
                sid = url_to_sid.get(ref.url)
                if sid is not None and sev_rank[c_sev] > sev_rank[preds[sid]]:
                    preds[sid] = c_sev
                    cards[sid] = {
                        "event_title": card.event_title,
                        "severity": c_sev,
                        "confidence_tier": card.confidence_tier.value,
                        "needs_verification": card.needs_verification,
                        "platform_intent": card.platform_intent,
                        "ecosystem_impact": card.ecosystem_impact,
                        "strategy_implications": card.strategy_implications,
                    }

        return {
            "preds": preds, "cards": cards, "json_ok": json_ok,
            "scope_out": scope_out, "l3_down": l3_down, "dt": dt, "p_tok": p_tok, "c_tok": c_tok,
        }

    batch_results = await asyncio.gather(
        *[_run_batch(i, b) for i, b in enumerate(batches)]
    )

    predictions: dict[str, str] = {}
    card_outputs: dict[str, dict[str, Any]] = {}
    for br in batch_results:
        predictions.update(br["preds"])
        card_outputs.update(br["cards"])

    metrics = score_predictions(samples, predictions)
    metrics.json_calls = len(batches)
    metrics.json_first_pass = sum(br["json_ok"] for br in batch_results)
    metrics.scope_out_dropped = sum(br["scope_out"] for br in batch_results)
    metrics.l3_downgraded = sum(br["l3_down"] for br in batch_results)
    metrics.total_latency_s = sum(br["dt"] for br in batch_results)
    metrics.prompt_tokens = sum(br["p_tok"] for br in batch_results)
    metrics.completion_tokens = sum(br["c_tok"] for br in batch_results)
    return metrics, {"predictions": predictions, "cards": card_outputs}


# Representative 20-sample stratified benchmark set for 4-model comparison
BENCHMARK_20_IDS = [
    # All 10 v1 P0 samples (1 true P0 + 9 false P0s)
    "A03", "A07", "A08", "A11", "A12", "A14", "A19", "A20", "A22", "A24",
    # Key true P1 & false P1 samples
    "A04", "A09", "A15", "A16", "A17", "A18", "A23", "A25",
    # Key Group B samples (B03 missed P1 + B06 noise)
    "B03", "B06",
]


async def main() -> None:
    env = {k: (v or "") for k, v in dotenv_values(PROJECT_ROOT / ".env").items()}
    dash_key = env["LLM_API_KEY"]
    dash_url = env["LLM_BASE_URL"]
    ds_key = env["EVAL_DEEPSEEK_API_KEY"]
    ds_url = env["EVAL_DEEPSEEK_BASE_URL"]

    all_50 = load_golden_samples()
    bench_20 = [s for s in all_50 if s.sample_id in set(BENCHMARK_20_IDS)]

    print("=== 1) Running v2 Full 50-Sample Backtest (qwen3.8-flash) ===")
    v2_50_metrics, v2_50_detail = await run_model_on_samples(
        model_name="qwen3.8-flash",
        api_key=dash_key,
        base_url=dash_url,
        samples=all_50,
        batch_size=5,
    )
    print(
        f"v2 (50 samples): consistency={v2_50_metrics.consistent}/50 ({v2_50_metrics.consistency_rate*100:.1f}%) | "
        f"P0={v2_50_metrics.p0_tp}/{v2_50_metrics.p0_pred} ({v2_50_metrics.p0_precision*100:.1f}%, FP={v2_50_metrics.p0_fp}) | "
        f"P1_FP={v2_50_metrics.p1_fp} | hard_recall={v2_50_metrics.hard_imp_recalled}/{v2_50_metrics.hard_imp_total} ({v2_50_metrics.hard_recall*100:.1f}%) | "
        f"strict_recall={v2_50_metrics.strict_imp_recalled}/{v2_50_metrics.strict_imp_total} ({v2_50_metrics.strict_recall*100:.1f}%) | "
        f"L3_down={v2_50_metrics.l3_downgraded} | scope_out={v2_50_metrics.scope_out_dropped} | "
        f"latency={v2_50_metrics.total_latency_s:.1f}s | tokens={v2_50_metrics.prompt_tokens}+{v2_50_metrics.completion_tokens}"
    )

    print("\n=== 2) Running 4-Model Benchmark (20 Stratified Samples) ===")
    models_cfg = [
        ("qwen3.8-flash", dash_key, dash_url, 4096),
        ("qwen3.7-plus", dash_key, dash_url, 4096),
        ("qwen4-max", dash_key, dash_url, 16384),
        ("deepseek-v4-flash", ds_key, ds_url, 16384),
    ]
    bench_results: dict[str, Any] = {}
    for m_name, m_key, m_url, m_max_tok in models_cfg:
        bm, bdetail = await run_model_on_samples(
            model_name=m_name,
            api_key=m_key,
            base_url=m_url,
            samples=bench_20,
            batch_size=5,
            max_tokens=m_max_tok,
        )
        print(
            f"  {m_name:18s} | JSON={bm.json_first_pass}/{bm.json_calls} | "
            f"consistency={bm.consistent}/20 ({bm.consistency_rate*100:.1f}%) | "
            f"P0={bm.p0_tp}/{bm.p0_pred} (FP={bm.p0_fp}) | P1_FP={bm.p1_fp} | "
            f"recall={bm.hard_imp_recalled}/{bm.hard_imp_total} ({bm.hard_recall*100:.1f}%) | "
            f"lat={bm.total_latency_s:.1f}s (avg {bm.total_latency_s/max(bm.json_calls,1):.1f}s/batch) | "
            f"tok={bm.prompt_tokens}+{bm.completion_tokens}"
        )
        bench_results[m_name] = {
            "metrics": bm.__dict__ | {
                "consistency_rate": bm.consistency_rate,
                "p0_precision": bm.p0_precision,
                "hard_recall": bm.hard_recall,
                "strict_recall": bm.strict_recall,
                "json_pass_rate": bm.json_pass_rate,
            },
            "detail": bdetail,
        }

    out_json = PROJECT_ROOT / "data" / "eval_v2_results.json"
    out_json.write_text(
        json.dumps(
            {
                "v2_50_metrics": v2_50_metrics.__dict__ | {
                    "consistency_rate": v2_50_metrics.consistency_rate,
                    "p0_precision": v2_50_metrics.p0_precision,
                    "hard_recall": v2_50_metrics.hard_recall,
                    "strict_recall": v2_50_metrics.strict_recall,
                    "json_pass_rate": v2_50_metrics.json_pass_rate,
                },
                "v2_50_detail": v2_50_detail,
                "benchmark_20": bench_results,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"\nSaved full raw results to {out_json}")


if __name__ == "__main__":
    asyncio.run(main())
