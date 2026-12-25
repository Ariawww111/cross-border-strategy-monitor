"""Unit tests for v2 code guardrails: L3 URL/text downgrade, platform-text consistency, and v2 prompt."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from strategy_monitor.config import load_app_config
from strategy_monitor.core.analyzer import (
    AnalyzerValidationError,
    _build_main_analysis_prompts,
    apply_rule_guards,
    build_signal_pool,
)
from strategy_monitor.core.prefilter import LocalPreFilter
from strategy_monitor.models import (
    ConfidenceTier,
    DiffBundle,
    InventoryContext,
    PlatformName,
    PreFilterMode,
    RawItem,
    RunMode,
    SeverityLevel,
    SourceLayer,
)

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"


def _make_item(
    *,
    title: str,
    url: str,
    summary: str = "",
    tier: ConfidenceTier = ConfidenceTier.L2_AUTHORITATIVE,
    matched_platforms: list[PlatformName] | None = None,
) -> RawItem:
    return RawItem(
        source_id="l1_baijing_rss",
        source_name="白鲸出海 RSS",
        layer=SourceLayer.L1,
        confidence_tier=tier,
        title=title,
        url=url,
        summary=summary,
        fetched_at=datetime(2026, 12, 20, 0, 0, tzinfo=timezone.utc),
        matched_platforms=matched_platforms or [],
    )


def test_prefilter_downgrades_qa_url_to_l3() -> None:
    cfg = load_app_config(CONFIG_DIR)
    pf = LocalPreFilter(cfg.taxonomy)
    item = _make_item(
        title="Shopee 越南站保证金新政引发流量通胀",
        url="https://www.baijing.cn/question/639361",
        summary="卖家投放 CPA 飙升",
        tier=ConfidenceTier.L2_AUTHORITATIVE,
    )
    kept, dropped = pf.filter_items([item], PreFilterMode.NONE)
    assert dropped == 0
    assert len(kept) == 1
    assert kept[0].confidence_tier == ConfidenceTier.L3_RUMOR


def test_prefilter_downgrades_rumor_text_cue_to_l3() -> None:
    cfg = load_app_config(CONFIG_DIR)
    pf = LocalPreFilter(cfg.taxonomy)
    item = _make_item(
        title="Shopee 越南 3PF 回款异常",
        url="https://www.cifnews.com/article/123456",
        summary="圈内流传 Shopee 越南站第三方仓配回款已停滞半个月",
        tier=ConfidenceTier.L2_AUTHORITATIVE,
    )
    kept, _ = pf.filter_items([item], PreFilterMode.NONE)
    assert kept[0].confidence_tier == ConfidenceTier.L3_RUMOR


def test_prefilter_preserves_l1_official_and_normal_l2() -> None:
    cfg = load_app_config(CONFIG_DIR)
    pf = LocalPreFilter(cfg.taxonomy)
    l1_item = _make_item(
        title="TikTok Shop official update",
        url="https://newsroom.tiktok.com/en-us/seller-update",
        summary="据传无关词测试",
        tier=ConfidenceTier.L1_OFFICIAL,
    )
    l2_item = _make_item(
        title="TikTok Shop 美区保证金上调至 3000 美元",
        url="https://www.cifnews.com/article/999999",
        summary="TikTok Shop 官方公告显示 12 月 21 日生效",
        tier=ConfidenceTier.L2_AUTHORITATIVE,
    )
    kept, _ = pf.filter_items([l1_item, l2_item], PreFilterMode.NONE)
    assert kept[0].confidence_tier == ConfidenceTier.L1_OFFICIAL
    assert kept[1].confidence_tier == ConfidenceTier.L2_AUTHORITATIVE


def test_guardrail4_blocks_a18_amazon_scope_out_leakage() -> None:
    cfg = load_app_config(CONFIG_DIR)
    art = _make_item(
        title="亚马逊德国站 KYC 二审异常卡审与莱比锡物流中心转型",
        url="https://www.baijing.cn/question/777777",
        summary="部分中国卖家反映亚马逊德国站触发 KYC 二审",
        tier=ConfidenceTier.L3_RUMOR,
    )
    bundle = DiffBundle(run_mode=RunMode.INCREMENTAL, new_articles=[art])
    pool = build_signal_pool([art], [])

    payload = {
        "tldr": ["亚马逊德国站 KYC 卡审"],
        "radar_table": [],
        "key_events": [
            {
                "event_title": "亚马逊德国站 KYC 二审异常卡审与莱比锡物流中心转型",
                "platforms": ["Shopee"],
                "dimensions": ["美国与东南亚合规"],
                "severity": "P1",
                "confidence_tier": "L2_权威媒体",
                "summary": "部分中国卖家反映亚马逊德国站触发 KYC 二审卡审。",
                "platform_intent": "强化欧洲合规风控",
                "ecosystem_impact": "德国站卖家资金冻结",
                "strategy_implications": "24小时内排查德国站资料",
                "source_ids": ["A001"],
                "urls": [art.url],
            }
        ],
    }

    with pytest.raises(AnalyzerValidationError, match="Scope out"):
        apply_rule_guards(
            payload,
            pool=pool,
            taxonomy=cfg.taxonomy,
            bundle=bundle,
            inventory_ctx=InventoryContext(enabled=False),
            report_date="2026-12-20",
            run_id="run_test_a18",
            drop_invalid_cards=False,
        )

    # With drop_invalid_cards=True, the scope_out card is cleanly dropped
    report = apply_rule_guards(
        payload,
        pool=pool,
        taxonomy=cfg.taxonomy,
        bundle=bundle,
        inventory_ctx=InventoryContext(enabled=False),
        report_date="2026-12-20",
        run_id="run_test_a18",
        drop_invalid_cards=True,
    )
    assert len(report.key_events) == 0


def test_guardrail4_keeps_valid_cross_platform_comparison_card() -> None:
    cfg = load_app_config(CONFIG_DIR)
    art = _make_item(
        title="Temu 北美放宽入驻门槛以对抗亚马逊",
        url="https://www.cifnews.com/article/888888",
        summary="Temu 北美开放个人店入驻，直面亚马逊竞争",
        tier=ConfidenceTier.L2_AUTHORITATIVE,
        matched_platforms=[PlatformName.TEMU],
    )
    bundle = DiffBundle(run_mode=RunMode.INCREMENTAL, new_articles=[art])
    pool = build_signal_pool([art], [])

    payload = {
        "tldr": ["Temu 北美放宽入驻门槛"],
        "radar_table": [],
        "key_events": [
            {
                "event_title": "Temu 北美放宽入驻门槛对抗亚马逊",
                "platforms": ["Temu"],
                "dimensions": ["商家佣金与扶持政策"],
                "severity": "P1",
                "confidence_tier": "L2_权威媒体",
                "summary": "Temu 北美站点开放个人店入驻。",
                "platform_intent": "扩大北美本土长尾供给",
                "ecosystem_impact": "中小卖家入驻门槛下降，加剧低价竞争",
                "strategy_implications": "本周内招商组拉取北美个人店入驻细则对比",
                "source_ids": ["A001"],
                "urls": [art.url],
            }
        ],
    }

    report = apply_rule_guards(
        payload,
        pool=pool,
        taxonomy=cfg.taxonomy,
        bundle=bundle,
        inventory_ctx=InventoryContext(enabled=False),
        report_date="2026-12-20",
        run_id="run_test_temu",
    )
    assert len(report.key_events) == 1
    assert report.key_events[0].platforms == [PlatformName.TEMU]


def test_v2_prompt_contains_atomic_rule_and_no_floor() -> None:
    art = _make_item(
        title="TikTok Shop 美区保证金上调",
        url="https://www.cifnews.com/article/111",
    )
    bundle = DiffBundle(run_mode=RunMode.INCREMENTAL, new_articles=[art])
    pool = build_signal_pool([art], [])
    sys_prompt, _ = _build_main_analysis_prompts(
        pool, bundle, InventoryContext(enabled=False), "2026-12-25"
    )
    assert "3~8 张" not in sys_prompt
    assert "1 张卡片 = 1 个独立原子事件" in sys_prompt
    assert "R1 主体与监管二分" in sys_prompt
    assert "R7 先写应对再定级自检" in sys_prompt
