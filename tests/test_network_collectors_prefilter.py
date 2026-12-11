"""M2 unit tests: wake-up network probe, dual-channel HTTP, four collectors, WAF, and prefilter."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
from pathlib import Path

import httpx
import pytest

from strategy_monitor.config import (
    AppConfig,
    NetworkConfig,
    SourceConfig,
    SourcesConfig,
    load_app_config,
)
from strategy_monitor.core.collectors import (
    CollectorParseError,
    all_cn_fallback_failed,
    collect_all_sources,
    is_boilerplate_release_note,
    parse_itunes_lookup,
    parse_letschuhai_recent,
    parse_rss_feed,
    parse_shein_newsroom,
)
from strategy_monitor.core.network import (
    DualChannelHttpClient,
    NetworkNotReadyError,
    wait_for_network_ready,
)
from strategy_monitor.core.prefilter import LocalPreFilter
from strategy_monitor.models import (
    ConfidenceTier,
    ParserType,
    PlatformName,
    PreFilterMode,
    RawItem,
    SourceFetchStatus,
    SourceLayer,
)

FIXED_NOW = datetime(2026, 12, 11, 8, 30, 0, tzinfo=timezone.utc)

SAMPLE_RSS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>跨境行业源</title>
    <item>
      <title>TikTok Shop 美区调整跨境佣金与全托管履约补贴</title>
      <link>https://example.com/news/1</link>
      <pubDate>Fri, 11 Dec 2026 06:00:00 GMT</pubDate>
      <description><![CDATA[<p>平台针对美区商家调整佣金与履约激励。</p>]]></description>
    </item>
    <item>
      <title>蜜雪冰城开始卖现磨咖啡，瑞幸推出新品</title>
      <link>https://example.com/news/2</link>
      <pubDate>Fri, 11 Dec 2026 05:00:00 GMT</pubDate>
      <description>国内茶饮行业动态</description>
    </item>
  </channel>
</rss>
"""

SAMPLE_ATOM_XML = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Marketplace Pulse</title>
  <entry>
    <title>Temu and SHEIN Expand Semi-Managed Warehouses in US</title>
    <link href="https://www.marketplacepulse.com/articles/semi-managed"/>
    <updated>2026-12-11T04:00:00Z</updated>
    <summary>De minimis tariff policy drives local fulfillment.</summary>
  </entry>
</feed>
"""

SAMPLE_ALIYUN_WAF_HTML = """<!DOCTYPE html>
<html><head><title>Verification</title></head>
<body><script>var acw_sc__v2 = 'challenge_token';</script></body></html>
"""

SAMPLE_CF_WAF_HTML = """<!DOCTYPE html>
<html><head><title>Just a moment...</title></head>
<body><div id="cf-browser-verification">Checking your browser</div></body></html>
"""

SAMPLE_SHEIN_HTML = """<!DOCTYPE html>
<html><body>
  <div class="news-card">
    <span>Press Release — December 04, 2026</span>
    <a href="/newsroom/shein-seller-compliance-eu">
      SHEIN Strengthens Marketplace Seller Compliance Training in Europe
    </a>
    <a href="/newsroom/shein-seller-compliance-eu">Read More</a>
  </div>
  <div class="news-card">
    <span>Corporate News — November 28, 2026</span>
    <a href="/newsroom/shein-fulfillment-hub">
      SHEIN Opens New Regional Logistics and Fulfillment Hub
    </a>
  </div>
</body></html>
"""

SAMPLE_LETSCHUHAI_HTML = """<!DOCTYPE html>
<html><body>
  <a href="/a9cd8242">36氪出海·关注｜“申诉优赔”单日补偿商家超千万元，拼多多如何当好平台守门员和裁判员？</a>
  <a href="/b8ef1023">36氪出海｜Temu 美区半托管再降物流门槛，跨境卖家加速备货海外仓</a>
  <a href="/c7aa9001">36氪出海｜新能源车企出海东南亚建厂，光伏与储能同步提速</a>
  <a href="/about">关于我们</a>
</body></html>
"""

SAMPLE_ITUNES_SUBSTANTIVE = json.dumps(
    {
        "resultCount": 1,
        "results": [
            {
                "trackId": 785385147,
                "bundleId": "com.lazada.Lazada",
                "trackName": "Lazada | All Shipping On Us",
                "version": "8.13.0",
                "currentVersionReleaseDate": "2026-12-10T09:00:00Z",
                "releaseNotes": "Lazada 12.12 Sale! Extra free shipping vouchers and LazFlash discounts.",
                "trackViewUrl": "https://apps.apple.com/sg/app/id785385147",
            }
        ],
    }
)

SAMPLE_ITUNES_BOILERPLATE = json.dumps(
    {
        "resultCount": 1,
        "results": [
            {
                "trackId": 1315605408,
                "bundleId": "com.LazadaSEA.LazadaSeller",
                "trackName": "Lazada Seller Center",
                "version": "3.58.1",
                "currentVersionReleaseDate": "2026-12-04T08:18:51Z",
                "releaseNotes": "Bug fixes, performance optimization, and improved user experience",
                "trackViewUrl": "https://apps.apple.com/sg/app/id1315605408",
            }
        ],
    }
)


@pytest.fixture(scope="module")
def real_app_config() -> AppConfig:
    return load_app_config(Path("config"), env={}, load_dotenv_file=False)


# ---------------------------------------------------------------------------
# 1. Wake-from-sleep network readiness probe & backoff tests
# ---------------------------------------------------------------------------


def test_wait_for_network_ready_succeeds_after_stepped_backoff() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        # Fail first 2 full rounds (2 endpoints * 2 rounds = 4 calls), succeed on 3rd round
        if calls <= 4:
            raise httpx.ConnectError("NIC still waking up")
        return httpx.Response(200, text="ok")

    net_cfg = NetworkConfig(
        probe_endpoints=["https://probe-1.local/health", "https://probe-2.local/health"],
        network_retry_delays_seconds=[2, 4, 8, 10, 10, 10],
        probe_timeout_seconds=2.0,
    )
    recorded_sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        recorded_sleeps.append(seconds)

    res = asyncio.run(
        wait_for_network_ready(
            net_cfg,
            transport=httpx.MockTransport(handler),
            sleep_fn=fake_sleep,
        )
    )
    assert res.ready is True
    assert res.attempts == 3
    assert res.endpoint_succeeded == "https://probe-1.local/health"
    assert recorded_sleeps == [2, 4]
    assert res.delays_waited == (2, 4)


def test_wait_for_network_ready_exhausts_all_retries_and_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="Service Unavailable")

    net_cfg = NetworkConfig(
        probe_endpoints=["https://probe-1.local/health"],
        network_retry_delays_seconds=[2, 4, 8, 10, 10, 10],
        probe_timeout_seconds=1.0,
    )
    recorded_sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        recorded_sleeps.append(seconds)

    with pytest.raises(NetworkNotReadyError, match="after 7 attempts"):
        asyncio.run(
            wait_for_network_ready(
                net_cfg,
                transport=httpx.MockTransport(handler),
                sleep_fn=fake_sleep,
                raise_on_failure=True,
            )
        )
    assert recorded_sleeps == [2, 4, 8, 10, 10, 10]

    # Non-raising mode returns ready=False with diagnostics
    recorded_sleeps.clear()
    res = asyncio.run(
        wait_for_network_ready(
            net_cfg,
            transport=httpx.MockTransport(handler),
            sleep_fn=fake_sleep,
            raise_on_failure=False,
        )
    )
    assert res.ready is False
    assert res.attempts == 7
    assert "HTTP 503" in res.last_error


# ---------------------------------------------------------------------------
# 2. Dual-channel HTTP client routing & proxy fallback tests
# ---------------------------------------------------------------------------


def test_dual_channel_http_client_routing_and_proxy_fallback() -> None:
    direct_hits: list[str] = []
    proxy_hits: list[str] = []

    def direct_handler(request: httpx.Request) -> httpx.Response:
        direct_hits.append(str(request.url))
        return httpx.Response(200, text="from-direct")

    def proxy_handler(request: httpx.Request) -> httpx.Response:
        proxy_hits.append(str(request.url))
        if "proxy-down" in str(request.url):
            raise httpx.ConnectError("local proxy port refused")
        return httpx.Response(200, text="from-proxy")

    async def _run() -> None:
        async with DualChannelHttpClient(
            timeout_seconds=5.0,
            proxy_url="http://127.0.0.1:7897",
            use_proxy_for_overseas=True,
            direct_transport=httpx.MockTransport(direct_handler),
            proxy_transport=httpx.MockTransport(proxy_handler),
        ) as client:
            r_cn = await client.fetch("https://cn.local/feed", native_cn_direct=True)
            assert r_cn.used_proxy is False
            assert r_cn.text == "from-direct"

            r_overseas = await client.fetch("https://global.local/feed", native_cn_direct=False)
            assert r_overseas.used_proxy is True
            assert r_overseas.text == "from-proxy"

            # Proxy fails -> seamlessly falls back to direct channel once
            r_fallback = await client.fetch(
                "https://proxy-down.local/feed", native_cn_direct=False
            )
            assert r_fallback.used_proxy is False
            assert r_fallback.text == "from-direct"

    asyncio.run(_run())
    assert len(direct_hits) == 2
    assert len(proxy_hits) == 3


def test_dual_channel_http_client_retries_transient_connect_error_once() -> None:
    attempts = 0
    sleeps: list[float] = []

    def flaky_direct_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if "flaky-once" in str(request.url) and attempts == 1:
            raise httpx.ConnectError("transient iTunes TCP handshake jitter")
        if "always-down" in str(request.url):
            raise httpx.ConnectError("persistent connect failure")
        return httpx.Response(200, text="recovered")

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    async def _run() -> None:
        async with DualChannelHttpClient(
            timeout_seconds=5.0,
            transient_connect_retries=1,
            transient_retry_delay_seconds=0.6,
            sleep_fn=fake_sleep,
            direct_transport=httpx.MockTransport(flaky_direct_handler),
        ) as client:
            resp = await client.fetch("https://itunes.local/flaky-once", native_cn_direct=True)
            assert resp.status_code == 200
            assert resp.text == "recovered"
            assert attempts == 2
            assert sleeps == [0.6]

            # Persistent failure raises after exactly 1 retry (2 attempts for this URL)
            with pytest.raises(httpx.ConnectError):
                await client.fetch("https://itunes.local/always-down", native_cn_direct=True)

    asyncio.run(_run())
    assert sleeps == [0.6, 0.6]


# ---------------------------------------------------------------------------
# 3. Four collectors & WAF recognition tests
# ---------------------------------------------------------------------------


def test_rss_parser_handles_rss_atom_and_waf_disguises() -> None:
    rss_src = SourceConfig(
        id="l1_test_rss",
        name="Test RSS",
        layer=SourceLayer.L1,
        confidence_tier=ConfidenceTier.L2_AUTHORITATIVE,
        parser_type=ParserType.RSS,
        url="https://mock.local/rss",
        native_cn_direct=True,
        pre_filter_mode=PreFilterMode.NONE,
    )
    items = parse_rss_feed(rss_src, SAMPLE_RSS_XML, content_type="application/rss+xml", fetched_at=FIXED_NOW)
    assert len(items) == 2
    assert items[0].published_at == datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc)
    assert "佣金" in items[0].summary

    atom_items = parse_rss_feed(rss_src, SAMPLE_ATOM_XML, content_type="application/atom+xml", fetched_at=FIXED_NOW)
    assert len(atom_items) == 1
    assert "Temu and SHEIN" in atom_items[0].title

    # Alibaba Cloud JS WAF disguised as HTTP 200
    with pytest.raises(CollectorParseError) as exc_aliyun:
        parse_rss_feed(rss_src, SAMPLE_ALIYUN_WAF_HTML, content_type="text/html")
    assert exc_aliyun.value.code == "waf_or_invalid_format"
    assert "acw_sc__v2" in exc_aliyun.value.message

    # Cloudflare JS challenge disguised as HTTP 200
    with pytest.raises(CollectorParseError) as exc_cf:
        parse_rss_feed(rss_src, SAMPLE_CF_WAF_HTML, content_type="text/html")
    assert exc_cf.value.code == "waf_or_invalid_format"
    assert "Cloudflare" in exc_cf.value.message

    # Valid RSS header with 0 entries
    empty_xml = '<?xml version="1.0"?><rss version="2.0"><channel><title>Empty</title></channel></rss>'
    with pytest.raises(CollectorParseError) as exc_empty:
        parse_rss_feed(rss_src, empty_xml, content_type="application/xml")
    assert exc_empty.value.code == "empty_items"


def test_shein_and_letschuhai_html_parsers_and_waf_detection() -> None:
    shein_src = SourceConfig(
        id="l2_shein_newsroom",
        name="SHEIN Group Newsroom",
        layer=SourceLayer.L2,
        confidence_tier=ConfidenceTier.L1_OFFICIAL,
        parser_type=ParserType.HTML_SHEIN_NEWSROOM,
        url="https://www.sheingroup.com/newsroom/",
        native_cn_direct=False,
        pre_filter_mode=PreFilterMode.NONE,
    )
    shein_items = parse_shein_newsroom(shein_src, SAMPLE_SHEIN_HTML, fetched_at=FIXED_NOW)
    assert len(shein_items) == 2
    assert shein_items[0].confidence_tier == ConfidenceTier.L1_OFFICIAL
    assert shein_items[0].published_at == datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)
    assert shein_items[0].url == "https://www.sheingroup.com/newsroom/shein-seller-compliance-eu"

    with pytest.raises(CollectorParseError) as exc_shein_waf:
        parse_shein_newsroom(shein_src, SAMPLE_CF_WAF_HTML)
    assert exc_shein_waf.value.code == "waf_or_invalid_format"

    lc_src = SourceConfig(
        id="l1_letschuhai_html",
        name="36氪出海",
        layer=SourceLayer.L1,
        confidence_tier=ConfidenceTier.L2_AUTHORITATIVE,
        parser_type=ParserType.HTML_LETSCHUHAI,
        url="https://www.letschuhai.com/recent",
        native_cn_direct=True,
        pre_filter_mode=PreFilterMode.PLATFORM_STRICT,
    )
    lc_items = parse_letschuhai_recent(lc_src, SAMPLE_LETSCHUHAI_HTML, fetched_at=FIXED_NOW)
    assert len(lc_items) == 3
    assert all(item.published_at is None for item in lc_items)
    assert all(item.fetched_at == FIXED_NOW for item in lc_items)
    assert lc_items[0].url == "https://www.letschuhai.com/a9cd8242"

    with pytest.raises(CollectorParseError) as exc_lc_waf:
        parse_letschuhai_recent(lc_src, SAMPLE_ALIYUN_WAF_HTML)
    assert exc_lc_waf.value.code == "waf_or_invalid_format"


def test_itunes_parser_and_boilerplate_detection(real_app_config: AppConfig) -> None:
    patterns = real_app_config.taxonomy.boilerplate_release_note_patterns
    lazada_src = SourceConfig(
        id="l3_itunes_lazada_sg",
        name="Lazada 消费者主端 (iOS SG)",
        layer=SourceLayer.L3,
        confidence_tier=ConfidenceTier.L1_OFFICIAL,
        parser_type=ParserType.ITUNES_JSON,
        url="https://itunes.apple.com/lookup?id=785385147&country=sg",
        platform=PlatformName.LAZADA,
        native_cn_direct=True,
        pre_filter_mode=PreFilterMode.NOT_APPLICABLE,
    )
    state_sub = parse_itunes_lookup(
        lazada_src,
        SAMPLE_ITUNES_SUBSTANTIVE,
        boilerplate_patterns=patterns,
        captured_at=FIXED_NOW,
    )
    assert state_sub.track_name == "Lazada | All Shipping On Us"
    assert state_sub.version == "8.13.0"
    assert state_sub.is_boilerplate is False

    state_bugfix = parse_itunes_lookup(
        lazada_src,
        SAMPLE_ITUNES_BOILERPLATE,
        boilerplate_patterns=patterns,
        captured_at=FIXED_NOW,
    )
    assert state_bugfix.is_boilerplate is True
    assert is_boilerplate_release_note("1. Bug fixes\n2. Added seller commission tool", patterns) is False

    with pytest.raises(CollectorParseError) as exc_bad:
        parse_itunes_lookup(lazada_src, SAMPLE_ALIYUN_WAF_HTML, boilerplate_patterns=patterns)
    assert exc_bad.value.code == "waf_or_invalid_format"

    with pytest.raises(CollectorParseError) as exc_empty:
        parse_itunes_lookup(
            lazada_src, json.dumps({"resultCount": 0, "results": []}), boilerplate_patterns=patterns
        )
    assert exc_empty.value.code == "empty_items"


# ---------------------------------------------------------------------------
# 4. Two-stage local prefilter tests (36Kr Chuhai & general commercial media)
# ---------------------------------------------------------------------------


def test_prefilter_platform_strict_blocks_domestic_and_non_ecommerce_noise(
    real_app_config: AppConfig,
) -> None:
    pf = LocalPreFilter(real_app_config.taxonomy)

    # Exact real-world trap from 36Kr Chuhai: media prefix contains "出海", body has standalone "拼多多" + "商家"
    d_pdd_domestic = pf.evaluate_text(
        "36氪出海·关注｜“申诉优赔”单日补偿商家超千万元，拼多多如何当好平台守门员和裁判员？",
        "国内电商平台售后服务与商家治理复盘",
        PreFilterMode.PLATFORM_STRICT,
    )
    assert d_pdd_domestic.kept is False

    # Domestic e-commerce platforms must be blocked
    for title in (
        "36氪出海｜微信小店双12推商家补贴与流量扶持",
        "淘宝天猫与京东升级双11满减大促玩法",
        "抖店与快手电商争夺国内直播带货商家",
        "多多买菜与美团闪购激战即时零售",
    ):
        dec = pf.evaluate_text(title, "", PreFilterMode.PLATFORM_STRICT)
        assert dec.kept is False, f"Expected domestic headline to be rejected: {title}"

    # Non-ecommerce overseas ("出海") noise must be blocked even with "东南亚" / "商家"
    for title in (
        "36氪出海｜比亚迪等新能源车企出海东南亚建厂提速",
        "36氪出海｜光伏与储能企业海外订单翻倍",
        "36氪出海｜微短剧出海东南亚爆火，商家广告投放成本上升",
        "36氪出海｜国产游戏出海欧美登顶畅销榜",
        "36氪出海｜智能硬件出海与机器人出海趋势观察",
    ):
        dec = pf.evaluate_text(title, "", PreFilterMode.PLATFORM_STRICT)
        assert dec.kept is False, f"Expected non-ecommerce headline to be rejected: {title}"

    # ASCII word boundary precision: "systemupdate" != Temu, "GT860" != T86
    d_boundary = pf.evaluate_text(
        "GT860 systemupdate firmware notes for domestic smart watch",
        "",
        PreFilterMode.PLATFORM_STRICT,
    )
    assert d_boundary.kept is False


def test_prefilter_platform_strict_passes_five_platforms_and_crossborder_strategy(
    real_app_config: AppConfig,
) -> None:
    pf = LocalPreFilter(real_app_config.taxonomy)

    cases = [
        ("36氪出海｜TikTok Shop 美区调整商家佣金与达人分成规则", [PlatformName.TIKTOK_SHOP]),
        ("36氪出海｜拼多多跨境（Temu）半托管模式放宽海外仓准入", [PlatformName.TEMU]),
        ("36氪出海｜拼多多加速出海布局美区关税应对与海外仓履约", [PlatformName.TEMU]),
        ("36氪出海｜希音 SHEIN 开放欧洲多类目 POP 招商", [PlatformName.SHEIN]),
        ("36氪出海｜虾皮 Shopee 与来赞达 Lazada 东南亚免运补贴博弈", [PlatformName.LAZADA, PlatformName.SHOPEE]),
        ("淘宝出海对标 Temu 与 SHEIN：全托管补贴模式深度拆解", [PlatformName.TEMU, PlatformName.SHEIN]),
    ]
    for title, expected_platforms in cases:
        dec = pf.evaluate_text(title, "", PreFilterMode.PLATFORM_STRICT)
        assert dec.kept is True, f"Expected headline to pass: {title}"
        assert set(dec.matched_platforms) == set(expected_platforms)

    # Strong cross-border policy terms without naming a single platform still pass
    for title in (
        "美国取消 800 美元小额豁免 T86 政策对跨境电商直邮冲击评估",
        "全托管与半托管模式之争进入下半场，跨境卖家利润重新分配",
    ):
        dec = pf.evaluate_text(title, "", PreFilterMode.PLATFORM_STRICT)
        assert dec.kept is True, f"Expected strong cross-border headline to pass: {title}"


def test_prefilter_general_media_and_vertical_none_modes(
    real_app_config: AppConfig,
) -> None:
    pf = LocalPreFilter(real_app_config.taxonomy)

    # General media (Huxiu / TMTPost / Leiphone / Tech in Asia): drops unrelated noise
    for noise in (
        "蜜雪冰城开始卖现磨咖啡，瑞幸开始卖珍珠奶茶",
        "Indonesian fintech startup raises $20M Series B round",
        "淘宝与京东双11价格战复盘",
    ):
        dec = pf.evaluate_text(noise, "", PreFilterMode.PLATFORM_OR_CROSSBORDER)
        assert dec.kept is False, f"Expected general media noise rejected: {noise}"

    # General media: keeps 出海四小龙 / Amazon Haul / target platforms
    for signal in (
        "Amazon Haul 正式狙击出海四小龙，北美低价商城战火升级",
        "Shopee, Tokopedia enter healthtech's turf in Southeast Asia",
    ):
        dec = pf.evaluate_text(signal, "", PreFilterMode.PLATFORM_OR_CROSSBORDER)
        assert dec.kept is True, f"Expected general media signal kept: {signal}"

    # Vertical source (mode=none): keeps all items and still tags platforms
    raw_items = [
        RawItem(
            source_id="l1_baijing_rss",
            source_name="白鲸出海 RSS",
            layer=SourceLayer.L1,
            confidence_tier=ConfidenceTier.L2_AUTHORITATIVE,
            title="白鲸出海周报：东南亚消费趋势观察",
            url="https://www.baijing.cn/1",
        ),
        RawItem(
            source_id="l1_baijing_rss",
            source_name="白鲸出海 RSS",
            layer=SourceLayer.L1,
            confidence_tier=ConfidenceTier.L2_AUTHORITATIVE,
            title="TK小店美区黑五大促佣金政策解读",
            url="https://www.baijing.cn/2",
        ),
    ]
    kept, dropped = pf.filter_items(raw_items, PreFilterMode.NONE)
    assert len(kept) == 2
    assert dropped == 0
    assert kept[0].matched_platforms == []
    assert kept[1].matched_platforms == [PlatformName.TIKTOK_SHOP]


def test_prefilter_entertainment_blacklist_mode_and_audit_logging(
    real_app_config: AppConfig,
    caplog: pytest.LogCaptureFixture,
) -> None:
    pf = LocalPreFilter(real_app_config.taxonomy)

    items = [
        RawItem(
            source_id="l2_tiktok_newsroom_rss_proxy",
            source_name="TikTok 官方 Newsroom",
            layer=SourceLayer.L2,
            confidence_tier=ConfidenceTier.L1_OFFICIAL,
            title="Don Toliver and TikTok celebrate the release of new album NITROUS with exclusive in-app fan experience - Newsroom | TikTok",
            url="https://newsroom.tiktok.com/en-us/don-toliver-nitrous",
        ),
        RawItem(
            source_id="l2_tiktok_newsroom_rss_proxy",
            source_name="TikTok 官方 Newsroom",
            layer=SourceLayer.L2,
            confidence_tier=ConfidenceTier.L1_OFFICIAL,
            title="某顶流明星空降综艺直播夜，新专辑演唱会首唱破百万观看",
            url="https://newsroom.tiktok.com/zh/concert-show",
        ),
        RawItem(
            source_id="l2_tiktok_newsroom_rss_proxy",
            source_name="TikTok 官方 Newsroom",
            layer=SourceLayer.L2,
            confidence_tier=ConfidenceTier.L1_OFFICIAL,
            title="How TikTok recommends videos #ForYou - Newsroom | TikTok",
            url="https://newsroom.tiktok.com/en-us/how-tiktok-recommends",
        ),
        RawItem(
            source_id="l2_tiktok_newsroom_rss_proxy",
            source_name="TikTok 官方 Newsroom",
            layer=SourceLayer.L2,
            confidence_tier=ConfidenceTier.L1_OFFICIAL,
            title="TikTok Shop partners with celebrity artists to launch official album merch store for sellers",
            url="https://newsroom.tiktok.com/en-us/tiktok-shop-merch",
        ),
    ]

    with caplog.at_level(logging.INFO, logger="strategy_monitor.core.prefilter"):
        kept, dropped = pf.filter_items(
            items,
            PreFilterMode.ENTERTAINMENT_BLACKLIST,
            source_id="l2_tiktok_newsroom_rss_proxy",
            source_name="TikTok 官方 Newsroom",
        )

    # 2 pure entertainment items dropped; general ForYou post + TikTok Shop merch post kept!
    assert dropped == 2
    assert len(kept) == 2
    kept_urls = {k.url for k in kept}
    assert "https://newsroom.tiktok.com/en-us/how-tiktok-recommends" in kept_urls
    assert "https://newsroom.tiktok.com/en-us/tiktok-shop-merch" in kept_urls

    # Verify audit logs record every dropped title, URL, and matched blacklist keyword
    audit_logs = [rec.getMessage() for rec in caplog.records if "[PREFILTER-BLACKLIST]" in rec.getMessage()]
    assert len(audit_logs) == 2
    assert any("Don Toliver" in msg and "new album" in msg for msg in audit_logs)
    assert any("演唱会" in msg and "concert-show" in msg for msg in audit_logs)


# ---------------------------------------------------------------------------
# 5. Concurrent batch collector orchestration & single-source degradation
# ---------------------------------------------------------------------------


def test_collect_all_sources_concurrent_with_degradation_and_prefilter(
    real_app_config: AppConfig,
) -> None:
    mini_sources = SourcesConfig(
        sources=[
            SourceConfig(
                id="l1_huxiu_rss",
                name="虎嗅网 RSS",
                layer=SourceLayer.L1,
                confidence_tier=ConfidenceTier.L2_AUTHORITATIVE,
                parser_type=ParserType.RSS,
                url="https://mock.local/huxiu-rss",
                native_cn_direct=True,
                enabled=True,
                pre_filter_mode=PreFilterMode.PLATFORM_OR_CROSSBORDER,
            ),
            SourceConfig(
                id="l1_letschuhai_html",
                name="36氪出海",
                layer=SourceLayer.L1,
                confidence_tier=ConfidenceTier.L2_AUTHORITATIVE,
                parser_type=ParserType.HTML_LETSCHUHAI,
                url="https://mock.local/letschuhai",
                native_cn_direct=True,
                enabled=True,
                pre_filter_mode=PreFilterMode.PLATFORM_STRICT,
            ),
            SourceConfig(
                id="l1_waf_broken",
                name="WAF故障源",
                layer=SourceLayer.L1,
                confidence_tier=ConfidenceTier.L2_AUTHORITATIVE,
                parser_type=ParserType.RSS,
                url="https://mock.local/waf-feed",
                native_cn_direct=True,
                enabled=True,
                pre_filter_mode=PreFilterMode.NONE,
            ),
            SourceConfig(
                id="l1p_gnews_timeout",
                name="Google News 超时增强源",
                layer=SourceLayer.L1_PLUS,
                confidence_tier=ConfidenceTier.L2_AUTHORITATIVE,
                parser_type=ParserType.RSS,
                url="https://mock.local/gnews-timeout",
                native_cn_direct=False,
                enabled=True,
                pre_filter_mode=PreFilterMode.NONE,
            ),
            SourceConfig(
                id="l2_shein_newsroom",
                name="SHEIN Group Newsroom",
                layer=SourceLayer.L2,
                confidence_tier=ConfidenceTier.L1_OFFICIAL,
                parser_type=ParserType.HTML_SHEIN_NEWSROOM,
                url="https://mock.local/shein-newsroom",
                native_cn_direct=False,
                enabled=True,
                pre_filter_mode=PreFilterMode.NONE,
            ),
            SourceConfig(
                id="l3_itunes_lazada_sg",
                name="Lazada 消费者主端 (iOS SG)",
                layer=SourceLayer.L3,
                confidence_tier=ConfidenceTier.L1_OFFICIAL,
                parser_type=ParserType.ITUNES_JSON,
                url="https://mock.local/itunes-lazada",
                platform=PlatformName.LAZADA,
                native_cn_direct=True,
                enabled=True,
                pre_filter_mode=PreFilterMode.NOT_APPLICABLE,
            ),
        ]
    )
    mini_cfg = real_app_config.model_copy(update={"sources": mini_sources})

    def mock_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "huxiu-rss" in url:
            return httpx.Response(200, headers={"content-type": "application/rss+xml"}, text=SAMPLE_RSS_XML)
        if "letschuhai" in url:
            return httpx.Response(200, headers={"content-type": "text/html"}, text=SAMPLE_LETSCHUHAI_HTML)
        if "waf-feed" in url:
            return httpx.Response(200, headers={"content-type": "text/html"}, text=SAMPLE_ALIYUN_WAF_HTML)
        if "gnews-timeout" in url:
            raise httpx.ReadTimeout("simulated overseas timeout")
        if "shein-newsroom" in url:
            return httpx.Response(200, headers={"content-type": "text/html"}, text=SAMPLE_SHEIN_HTML)
        if "itunes-lazada" in url:
            return httpx.Response(200, headers={"content-type": "application/json"}, text=SAMPLE_ITUNES_SUBSTANTIVE)
        return httpx.Response(404, text="Not Found")

    transport = httpx.MockTransport(mock_handler)

    async def _run():
        async with DualChannelHttpClient(
            timeout_seconds=5.0,
            proxy_url="http://127.0.0.1:7897",
            direct_transport=transport,
            proxy_transport=transport,
        ) as client:
            return await collect_all_sources(mini_cfg, http_client=client, now_utc=FIXED_NOW)

    batch = asyncio.run(_run())
    health_by_id = {h.source_id: h for h in batch.source_health}

    # Huxiu RSS: 2 raw items -> 1 TikTok Shop kept, 1 milk tea dropped
    assert health_by_id["l1_huxiu_rss"].status == SourceFetchStatus.OK
    assert health_by_id["l1_huxiu_rss"].raw_count == 2
    assert health_by_id["l1_huxiu_rss"].kept_count == 1

    # 36Kr Chuhai: 3 raw items -> 1 Temu kept, 1 domestic PDD + 1 EV car overseas dropped!
    assert health_by_id["l1_letschuhai_html"].status == SourceFetchStatus.OK
    assert health_by_id["l1_letschuhai_html"].raw_count == 3
    assert health_by_id["l1_letschuhai_html"].kept_count == 1

    # WAF source isolated without crashing batch
    assert health_by_id["l1_waf_broken"].status == SourceFetchStatus.FAILED
    assert "waf_or_invalid_format" in health_by_id["l1_waf_broken"].error_message

    # Overseas L1+ timeout gracefully degraded without blocking domestic sources
    assert health_by_id["l1p_gnews_timeout"].status == SourceFetchStatus.DEGRADED
    assert "ReadTimeout" in health_by_id["l1p_gnews_timeout"].error_message

    # L2 SHEIN official newsroom succeeded via proxy channel
    assert health_by_id["l2_shein_newsroom"].status == SourceFetchStatus.OK
    assert health_by_id["l2_shein_newsroom"].used_proxy is True
    assert health_by_id["l2_shein_newsroom"].kept_count == 2

    # L3 iTunes App collected into batch.app_states
    assert len(batch.app_states) == 1
    assert batch.app_states[0].platform == PlatformName.LAZADA
    assert batch.app_states[0].version == "8.13.0"

    # Total articles kept: 1 (Huxiu) + 1 (36Kr Chuhai) + 2 (SHEIN) = 4; dropped: 1 + 2 = 3
    assert len(batch.articles) == 4
    assert batch.raw_article_count == 7
    assert batch.filtered_out_count == 3

    # Domestic fallback health check
    assert all_cn_fallback_failed(batch.source_health, mini_sources) is False

    # If all L1 CN direct sources fail, all_cn_fallback_failed returns True
    all_failed_health = [
        h.model_copy(update={"status": SourceFetchStatus.FAILED})
        if h.layer == SourceLayer.L1
        else h
        for h in batch.source_health
    ]
    assert all_cn_fallback_failed(all_failed_health, mini_sources) is True
