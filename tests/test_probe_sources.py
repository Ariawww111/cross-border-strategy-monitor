"""Unit tests for the OS-agnostic data source probe module."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path

import httpx
import pytest

from tools.probe_sources import (
    CandidateSource,
    ProbeConfig,
    ProbeSettings,
    estimate_update_cadence,
    is_boilerplate_release_note,
    load_probe_config,
    parse_itunes_json,
    parse_letschuhai_html,
    parse_rss_or_atom,
    parse_shein_newsroom_html,
    render_markdown_summary,
    run_probe_suite,
)

FIXED_NOW = datetime(2026, 12, 11, 6, 0, 0, tzinfo=timezone.utc)

SAMPLE_RSS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>跨境测试源</title>
    <item>
      <title>TikTok Shop 美区调整跨境半托管佣金与物流补贴政策</title>
      <link>https://example.com/post-1</link>
      <pubDate>Fri, 11 Dec 2026 04:00:00 GMT</pubDate>
      <description><![CDATA[<p>平台策略重大更新</p>]]></description>
    </item>
    <item>
      <title>Shopee 与 Lazada 东南亚大促免运门槛对比</title>
      <link>https://example.com/post-2</link>
      <pubDate>Thu, 10 Dec 2026 16:00:00 GMT</pubDate>
      <description>双边生态补贴博弈</description>
    </item>
  </channel>
</rss>
"""

SAMPLE_ATOM_XML = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Marketplace Pulse</title>
  <entry>
    <title>Temu and SHEIN Pivot to Semi-Managed Fulfillment in US</title>
    <link href="https://www.marketplacepulse.com/articles/test"/>
    <updated>2026-12-10T18:00:00Z</updated>
    <summary>Tariff and de minimis compliance shift.</summary>
  </entry>
</feed>
"""

SAMPLE_WAF_HTML = """<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8" /><title>Verification</title></head>
<body><script>var acw_sc__v2 = 'challenge';</script></body>
</html>
"""

SAMPLE_SHEIN_HTML = """<!DOCTYPE html>
<html><body>
  <div class="news-card">
    <span>Press Release — December 04, 2026</span>
    <a href="/newsroom/shein-seller-compliance-eu">
      SHEIN Strengthens Marketplace Seller Compliance Education in EU
    </a>
    <a href="/newsroom/shein-seller-compliance-eu">Read More</a>
  </div>
  <div class="news-card">
    <span>Corporate News — November 20, 2026</span>
    <a href="/newsroom/shein-logistics-upgrade">
      SHEIN Announces Global Fulfillment and Logistics Upgrade
    </a>
  </div>
</body></html>
"""

SAMPLE_LETSCHUHAI_HTML = """<!DOCTYPE html>
<html><body>
  <a href="/a9cd8242">36氪出海·关注｜“申诉优赔”单日补偿商家超千万元，拼多多如何当好平台裁判员？</a>
  <a href="/fec140f1">中国公司全球化周报｜速卖通与跨境平台最新动态汇总</a>
  <a href="/about">关于我们</a>
</body></html>
"""


def test_load_real_probe_candidates_yaml() -> None:
    cfg_path = Path("config/probe_candidates.yaml")
    assert cfg_path.exists()
    cfg = load_probe_config(cfg_path)
    layers = {c.layer for c in cfg.candidates}
    assert layers == {"L1", "L1+", "L2", "L3"}
    assert len(cfg.candidates) >= 15


def test_locked_mvp_source_decisions_and_prefilter_rules() -> None:
    cfg = load_probe_config(Path("config/probe_candidates.yaml"))
    by_id = {c.id: c for c in cfg.candidates}
    recommended = [c for c in cfg.candidates if c.candidate_role == "recommended"]

    # 20 default-enabled sources: 6 L1 + 5 L1+ + 2 L2 + 7 L3
    assert len(recommended) == 20
    assert sum(1 for c in recommended if c.layer == "L1") == 6
    assert sum(1 for c in recommended if c.layer == "L1+") == 5
    assert sum(1 for c in recommended if c.layer == "L2") == 2
    assert sum(1 for c in recommended if c.layer == "L3") == 7

    # Decision 1: L3 covers all 5 platforms with consumer + official seller center apps (7 total)
    l3_platforms = {c.platform for c in recommended if c.layer == "L3"}
    assert l3_platforms == {"TikTok Shop", "Lazada", "Temu", "SHEIN", "Shopee"}

    # Decision 2: Vertical L1 sources keep full pool; general commercial media require keyword pre-filter
    assert by_id["l1_baijing_rss"].pre_filter_mode == "none"
    assert by_id["l1_egainnews_rss"].pre_filter_mode == "none"
    for gid in ("l1_huxiu_rss", "l1_tmtpost_rss", "l1_leiphone_rss"):
        assert by_id[gid].pre_filter_mode == "platform_or_crossborder"

    # Decision 3: 36Kr Chuhai enabled by default AND uses strict platform pre-filter to exclude domestic e-commerce
    assert by_id["l1_letschuhai_html"].candidate_role == "recommended"
    assert by_id["l1_letschuhai_html"].pre_filter_mode == "platform_strict"


def test_technical_design_doc_completeness() -> None:
    tdd_path = Path("docs/technical_design.md")
    assert tdd_path.exists()
    content = tdd_path.read_text(encoding="utf-8")
    for required_term in (
        "ContextProvider",
        "platform_strict",
        "state.sqlite3",
        "trackName",
        "qwen-plus",
        "smtp.163.com",
    ):
        assert required_term in content


def test_parse_rss_and_atom_formats() -> None:
    status_rss, fmt_rss, entries_rss, err_rss = parse_rss_or_atom(
        SAMPLE_RSS_XML, "application/rss+xml"
    )
    assert status_rss == "ok"
    assert fmt_rss == "RSS 2.0"
    assert err_rss == ""
    assert len(entries_rss) == 2
    assert "TikTok Shop" in entries_rss[0].title
    assert entries_rss[0].published_at == datetime(2026, 12, 11, 4, 0, tzinfo=timezone.utc)

    status_atom, fmt_atom, entries_atom, _ = parse_rss_or_atom(
        SAMPLE_ATOM_XML, "application/atom+xml"
    )
    assert status_atom == "ok"
    assert fmt_atom == "Atom 1.0"
    assert len(entries_atom) == 1
    assert "Temu and SHEIN" in entries_atom[0].title


def test_detect_http200_waf_html_disguise() -> None:
    status, fmt, entries, err = parse_rss_or_atom(SAMPLE_WAF_HTML, "text/html; charset=utf-8")
    assert status == "waf_or_invalid_format"
    assert "HTML" in fmt
    assert entries == []
    assert "HTML" in err


def test_parse_itunes_json_and_boilerplate_filter() -> None:
    boilerplate_payload = json.dumps(
        {
            "resultCount": 1,
            "results": [
                {
                    "trackId": 1315605408,
                    "bundleId": "com.LazadaSEA.LazadaSeller",
                    "trackName": "Lazada Seller Center",
                    "sellerName": "Lazada Group GmbH",
                    "version": "3.58.1",
                    "currentVersionReleaseDate": "2026-12-04T08:18:51Z",
                    "releaseNotes": "Bug fixes, performance optimization, and improved user experience",
                    "trackViewUrl": "https://apps.apple.com/sg/app/id1315605408",
                }
            ],
        }
    )
    status, fmt, entries, meta, _ = parse_itunes_json(boilerplate_payload)
    assert status == "ok"
    assert fmt == "iTunes JSON"
    assert len(entries) == 1
    assert meta is not None
    assert meta["isBoilerplateBugfix"] is True

    substantive_notes = (
        "Don't miss out — Lazada 12.12 Sale! Exclusive discounts on LazFlash & free shipping vouchers."
    )
    assert is_boilerplate_release_note(substantive_notes) is False
    assert is_boilerplate_release_note("1. Bug fixes\n2. Added seller commission calculator") is False


def test_parse_shein_newsroom_and_letschuhai_html() -> None:
    status, fmt, entries, _ = parse_shein_newsroom_html(SAMPLE_SHEIN_HTML)
    assert status == "ok"
    assert "SHEIN" in fmt
    assert len(entries) == 2
    assert entries[0].published_at == datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)
    assert "Compliance" in entries[0].title

    status_lc, _, entries_lc, _ = parse_letschuhai_html(SAMPLE_LETSCHUHAI_HTML)
    assert status_lc == "ok"
    assert len(entries_lc) == 2
    assert entries_lc[0].url == "https://www.letschuhai.com/a9cd8242"


def test_estimate_update_cadence() -> None:
    _, _, entries, _ = parse_rss_or_atom(SAMPLE_RSS_XML)
    latest_iso, age_hours, cadence = estimate_update_cadence(entries, "rss", now_utc=FIXED_NOW)
    assert latest_iso == "2026-12-11 04:00 UTC"
    assert age_hours == 2.0
    assert "日更" in cadence


def test_run_probe_suite_isolation_and_report_rendering() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "good-rss" in url:
            return httpx.Response(
                200,
                headers={"content-type": "application/rss+xml"},
                text=SAMPLE_RSS_XML,
            )
        if "waf-feed" in url:
            return httpx.Response(
                200,
                headers={"content-type": "text/html"},
                text=SAMPLE_WAF_HTML,
            )
        if "forbidden" in url:
            return httpx.Response(403, text="Forbidden")
        raise httpx.ConnectTimeout("simulated timeout")

    mock_transport = httpx.MockTransport(handler)
    cfg = ProbeConfig(
        probe_settings=ProbeSettings(
            timeout_seconds=5.0,
            default_proxy_url="http://127.0.0.1:7897",
            platform_keywords=["tiktok", "shopee", "lazada"],
        ),
        candidates=[
            CandidateSource(
                id="good",
                name="正常跨境源",
                layer="L1",
                confidence_tier="L2_权威媒体",
                parser_type="rss",
                url="https://mock.local/good-rss",
                native_cn_direct=True,
                candidate_role="recommended",
            ),
            CandidateSource(
                id="waf",
                name="WAF拦截源",
                layer="L1",
                confidence_tier="L2_权威媒体",
                parser_type="rss",
                url="https://mock.local/waf-feed",
                native_cn_direct=True,
                candidate_role="rejected_control",
            ),
            CandidateSource(
                id="http403",
                name="403源",
                layer="L2",
                confidence_tier="L1_官方实锤",
                parser_type="rss",
                url="https://mock.local/forbidden",
                native_cn_direct=False,
                candidate_role="rejected_control",
            ),
            CandidateSource(
                id="timeout",
                name="超时故障源",
                layer="L1+",
                confidence_tier="L2_权威媒体",
                parser_type="rss",
                url="https://mock.local/timeout",
                native_cn_direct=False,
                candidate_role="recommended",
            ),
        ],
    )

    import asyncio

    report = asyncio.run(
        run_probe_suite(cfg, transport=mock_transport, now_utc=FIXED_NOW)
    )
    assert report.total_candidates == 4
    assert report.reachable_count == 1

    by_id = {r.candidate.id: r for r in report.results}
    assert by_id["good"].direct.status == "ok"
    assert by_id["good"].direct.keyword_hit_count == 2
    assert "推荐纳入 MVP" in by_id["good"].recommended_decision

    assert by_id["waf"].direct.status == "waf_or_invalid_format"
    assert by_id["waf"].recommended_decision == "淘汰"

    assert by_id["http403"].direct.status == "http_error"
    assert by_id["http403"].direct.http_status == 403

    assert by_id["timeout"].direct.status == "network_error"
    assert "ConnectTimeout" in by_id["timeout"].direct.error_message

    md = render_markdown_summary(report)
    assert "正常跨境源" in md
    assert "WAF拦截源" in md
