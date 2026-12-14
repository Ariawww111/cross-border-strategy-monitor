"""M5 unit & integration tests: Jinja2 rendering, archiving, 163 SMTP notifier, pipeline, CLI, and deploy scripts."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from email.message import EmailMessage
import json
from pathlib import Path
import shutil
from typing import Any

import httpx
import pytest

from strategy_monitor import cli
from strategy_monitor.config import (
    AppConfig,
    ConfigValidationError,
    EnvSecretsConfig,
    SourceConfig,
    SourcesConfig,
    load_app_config,
)
from strategy_monitor.context import NullContextProvider
from strategy_monitor.core.archiver import LocalArchiver, write_critical_error_file
from strategy_monitor.core.network import DualChannelHttpClient
from strategy_monitor.core.notifier import SMTPDeliveryError, SMTPNotifier
from strategy_monitor.core.pipeline import (
    PipelineRunResult,
    configure_logging,
    run_monitor_pipeline,
)
from strategy_monitor.core.renderer import BriefRenderer
from strategy_monitor.core.storage import StateStorage
from strategy_monitor.models import (
    AppChangeKind,
    AppDiffItem,
    AppState,
    BriefReport,
    ConfidenceTier,
    DiffBundle,
    ParserType,
    PlatformName,
    PreFilterMode,
    RadarRow,
    RawItem,
    RunMode,
    RunStatus,
    SeverityLevel,
    SourceFetchStatus,
    SourceHealthRecord,
    SourceLayer,
    SourceReference,
    StrategyDimension,
    StrategyEventCard,
)

FIXED_LOCAL = datetime(2026, 12, 11, 8, 30, 0, tzinfo=timezone.utc)

MOCK_RSS_DAY1 = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>跨境源</title>
  <item>
    <title>TikTok Shop 美区常规运营回顾</title>
    <link>https://example.com/day1-post</link>
    <pubDate>Thu, 10 Dec 2026 08:00:00 GMT</pubDate>
    <description>存量动态用于建立基线</description>
  </item>
</channel></rss>
"""

MOCK_RSS_DAY2 = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>跨境源</title>
  <item>
    <title>TikTok Shop 美区常规运营回顾</title>
    <link>https://example.com/day1-post</link>
    <pubDate>Thu, 10 Dec 2026 08:00:00 GMT</pubDate>
    <description>存量动态</description>
  </item>
  <item>
    <title>重磅：TikTok Shop 美区正式上调全类目佣金并调整半托管履约补贴</title>
    <link>https://example.com/day2-breaking</link>
    <pubDate>Fri, 11 Dec 2026 07:00:00 GMT</pubDate>
    <description>平台抽佣从 6% 上调至 8%，半托管本土仓获得物流返佣。</description>
  </item>
</channel></rss>
"""

MOCK_ITUNES_DAY1 = json.dumps(
    {
        "resultCount": 1,
        "results": [
            {
                "trackId": 785385147,
                "bundleId": "com.lazada.Lazada",
                "trackName": "Lazada Online Shopping",
                "version": "8.11.0",
                "currentVersionReleaseDate": "2026-12-01T08:00:00Z",
                "releaseNotes": "Bug fixes",
                "trackViewUrl": "https://apps.apple.com/sg/app/id785385147",
            }
        ],
    }
)

MOCK_ITUNES_DAY2 = json.dumps(
    {
        "resultCount": 1,
        "results": [
            {
                "trackId": 785385147,
                "bundleId": "com.lazada.Lazada",
                "trackName": "Lazada | All Shipping On Us",
                "version": "8.12.0",
                "currentVersionReleaseDate": "2026-12-11T06:00:00Z",
                "releaseNotes": "Lazada 12.12 Sale! Platform-funded free shipping vouchers.",
                "trackViewUrl": "https://apps.apple.com/sg/app/id785385147",
            }
        ],
    }
)


class FakeSMTPServer:
    """In-memory mock replacement for ``smtplib.SMTP_SSL``."""

    def __init__(self, sent_store: list[dict[str, Any]], *, fail_on_send: bool = False) -> None:
        self._sent_store = sent_store
        self._fail_on_send = fail_on_send
        self.host = ""
        self.port = 0
        self.logged_in_user = ""

    def __call__(self, host: str, port: int, timeout: float = 30.0) -> FakeSMTPServer:
        self.host = host
        self.port = port
        return self

    def __enter__(self) -> FakeSMTPServer:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    def login(self, user: str, password: str) -> None:
        self.logged_in_user = user

    def send_message(self, msg: EmailMessage) -> None:
        if self._fail_on_send:
            raise OSError("Simulated SMTP 554 error")
        self._sent_store.append(
            {
                "host": self.host,
                "port": self.port,
                "user": self.logged_in_user,
                "subject": str(msg["Subject"]),
                "from": str(msg["From"]),
                "to": str(msg["To"]),
                "message": msg,
            }
        )


class MockLLMClient:
    def __init__(self, response_obj: dict[str, Any] | None = None, *, error: Exception | None = None) -> None:
        self._resp = response_obj or {}
        self._error = error
        self.call_count = 0

    async def complete_json(self, **kwargs: Any) -> str:
        self.call_count += 1
        if self._error is not None:
            raise self._error
        return json.dumps(self._resp, ensure_ascii=False)


def _build_isolated_app_config(tmp_path: Path) -> AppConfig:
    base = load_app_config(
        Path("config"),
        env={
            "LLM_API_KEY": "sk-unit-test-only",
            "SMTP_HOST": "smtp.163.com",
            "SMTP_PORT": "465",
            "SMTP_USER": "sender@163.com",
            "SMTP_AUTH_CODE": "UNITTESTAUTH123",
            "MAIL_TO": "receiver@163.com",
        },
        load_dotenv_file=False,
    )
    mini_sources = SourcesConfig(
        sources=[
            SourceConfig(
                id="l1_baijing_rss",
                name="白鲸出海 RSS",
                layer=SourceLayer.L1,
                confidence_tier=ConfidenceTier.L2_AUTHORITATIVE,
                parser_type=ParserType.RSS,
                url="https://mock.local/rss",
                native_cn_direct=True,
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
    new_storage = base.settings.storage.model_copy(
        update={
            "sqlite_path": tmp_path / "data" / "state.sqlite3",
            "archive_dir": tmp_path / "data" / "archives",
            "log_dir": tmp_path / "data" / "logs",
            "inventory_preview_path": tmp_path / "data" / "inventory_map_preview.json",
        }
    )
    new_settings = base.settings.model_copy(update={"storage": new_storage})
    return base.model_copy(
        update={
            "settings": new_settings,
            "sources": mini_sources,
            "inventory": base.inventory.model_copy(update={"enabled": False, "whitelist_roots": []}),
        }
    )


# ---------------------------------------------------------------------------
# 1. Jinja2 Rendering & Dynamic Email Subject Tests
# ---------------------------------------------------------------------------


def test_renderer_dynamic_subjects_html_escaping_and_sections(tmp_path: Path) -> None:
    cfg = _build_isolated_app_config(tmp_path)
    renderer = BriefRenderer(cfg.settings.notification)

    card = StrategyEventCard(
        event_title="TikTok Shop 美区上调佣金 <script>alert(1)</script>",
        platforms=[PlatformName.TIKTOK_SHOP],
        dimensions=[StrategyDimension.MERCHANT_COMMISSION],
        severity=SeverityLevel.P0,
        confidence_tier=ConfidenceTier.L1_OFFICIAL,
        summary="全类目抽佣上调 2 个百分点。",
        platform_intent="提升商业化 Take Rate。",
        ecosystem_impact="商家毛利承压，低价铺货出清。",
        strategy_implications="复核同类目抽佣差距。",
        references=[
            SourceReference(
                title="官方公告",
                url="https://newsroom.tiktok.com/commission-update",
                source_name="TikTok 官方 Newsroom",
                confidence_tier=ConfidenceTier.L1_OFFICIAL,
            )
        ],
    )
    report = BriefReport(
        report_date="2026-12-11",
        run_id="run_render_01",
        run_mode=RunMode.INCREMENTAL,
        highest_severity=SeverityLevel.P0,
        tldr=["TikTok Shop 美区正式上调佣金。"],
        radar_table=[
            RadarRow(
                platform=PlatformName.TIKTOK_SHOP,
                dimension=StrategyDimension.MERCHANT_COMMISSION,
                event_title=card.event_title,
                severity=SeverityLevel.P0,
                confidence_tier=ConfidenceTier.L1_OFFICIAL,
            )
        ],
        key_events=[card],
        app_updates_summary="今日监测 App 无实质变更。",
        inventory_insights=[],
        source_health_summary="今日成功采集 20/20 个信源，全链路健康。",
    )

    rendered = renderer.render_brief(report)
    assert rendered.subject == "[P0异动] 跨境电商平台策略简报 (2026-12-11)"
    # XSS script tag must be HTML-escaped in email_brief.html.j2
    assert "<script>alert(1)</script>" not in rendered.html_body
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered.html_body
    # Section 5 must be hidden when inventory_insights is empty
    assert "结合家底与关注框架的延伸提示" not in rendered.html_body
    assert "结合家底与关注框架的延伸提示" not in rendered.markdown_body
    assert "① 平台意图" in rendered.html_body
    assert "信源健康度披露" in rendered.markdown_body

    # With inventory_insights populated and P1 severity -> Section 5 rendered & [P1关注] prefix
    report_p1 = report.model_copy(
        update={
            "highest_severity": SeverityLevel.P1,
            "inventory_insights": ["可对照本地 Take Rate 分析框架排查美区佣金弹性。"],
        }
    )
    rendered_p1 = renderer.render_brief(report_p1)
    assert rendered_p1.subject.startswith("[P1关注]")
    assert "结合家底与关注框架的延伸提示" in rendered_p1.html_body
    assert "Take Rate 分析框架" in rendered_p1.markdown_body

    # Failure alert rendering
    alert = renderer.render_failure_alert(
        run_id="run_err_1",
        stage="analysis",
        error_summary="QuotaExceeded",
        log_file="data/logs/monitor.log",
        report_date="2026-12-11",
    )
    assert alert.subject.startswith("[运行异常告警]")
    assert "SQLite 已读基线未推进" in alert.html_body


# ---------------------------------------------------------------------------
# 2. Local Archiver & 163 SMTP Notifier Tests
# ---------------------------------------------------------------------------


def test_archiver_and_smtp_notifier_multipart_alternative(tmp_path: Path) -> None:
    cfg = _build_isolated_app_config(tmp_path)
    renderer = BriefRenderer(cfg.settings.notification)
    archiver = LocalArchiver(tmp_path / "archives")

    bundle = DiffBundle(
        run_mode=RunMode.BASELINE,
        new_articles=[
            RawItem(
                article_uid="uid1",
                source_id="l1_baijing_rss",
                source_name="白鲸出海 RSS",
                layer=SourceLayer.L1,
                confidence_tier=ConfidenceTier.L2_AUTHORITATIVE,
                title="基线文章",
                url="https://example.com/1",
                canonical_url="https://example.com/1",
                title_hash="hash1",
            )
        ],
    )
    rendered = renderer.render_baseline_confirmation(
        bundle, report_date="2026-12-11", run_id="run_base_1"
    )
    assert rendered.subject.startswith("[基线已建立]")

    paths = archiver.archive_run(
        run_id="run_base_1",
        report_date="2026-12-11",
        markdown_content=rendered.markdown_body,
        bundle=bundle,
        timestamp=FIXED_LOCAL,
    )
    assert paths.markdown_path.exists()
    assert paths.snapshot_path.exists()
    snap = json.loads(paths.snapshot_path.read_text(encoding="utf-8"))
    assert snap["run_id"] == "run_base_1"
    assert snap["run_mode"] == "baseline"

    sent_records: list[dict[str, Any]] = []
    notifier = SMTPNotifier(cfg.env, smtp_factory=FakeSMTPServer(sent_records))
    notifier.send(rendered)
    assert len(sent_records) == 1
    assert sent_records[0]["host"] == "smtp.163.com"
    assert sent_records[0]["port"] == 465
    msg: EmailMessage = sent_records[0]["message"]
    assert msg.is_multipart()
    subtypes = [part.get_content_type() for part in msg.walk()]
    assert "text/plain" in subtypes
    assert "text/html" in subtypes

    # Failing SMTP raises SMTPDeliveryError
    bad_notifier = SMTPNotifier(
        cfg.env, smtp_factory=FakeSMTPServer([], fail_on_send=True)
    )
    with pytest.raises(SMTPDeliveryError):
        bad_notifier.send(rendered)

    # NetEase 163 port 465 timeout automatically falls back to official SSL port 994
    fallback_sent: list[dict[str, Any]] = []
    attempted_ports: list[int] = []

    class Port465BlockedSMTP(FakeSMTPServer):
        def __call__(self, host: str, port: int, timeout: float = 30.0):
            attempted_ports.append(port)
            if port == 465:
                raise TimeoutError("Simulated port 465 handshake timeout")
            return super().__call__(host, port, timeout=timeout)

    fb_notifier = SMTPNotifier(cfg.env, smtp_factory=Port465BlockedSMTP(fallback_sent))
    fb_notifier.send(rendered)
    assert attempted_ports == [465, 994]
    assert len(fallback_sent) == 1
    assert fallback_sent[0]["port"] == 994

    # Missing SMTP credentials raises ConfigValidationError
    empty_notifier = SMTPNotifier(EnvSecretsConfig.from_mapping({}))
    with pytest.raises(ConfigValidationError):
        empty_notifier.send(rendered)

    # Critical alert local file fallback
    crit_path = write_critical_error_file(
        tmp_path / "logs",
        run_id="run_x",
        stage="email_delivery",
        error_summary="SMTP unreachable",
        timestamp=FIXED_LOCAL,
    )
    assert crit_path.exists()
    assert "CRITICAL MONITOR FAILURE" in crit_path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 3. End-to-End Pipeline Tests (Baseline -> Incremental -> Dry-Run -> Alert)
# ---------------------------------------------------------------------------


def test_end_to_end_pipeline_baseline_then_incremental_and_dry_run(tmp_path: Path) -> None:
    cfg = _build_isolated_app_config(tmp_path)
    sent_emails: list[dict[str, Any]] = []
    notifier = SMTPNotifier(cfg.env, smtp_factory=FakeSMTPServer(sent_emails))

    # --- Day 1: First Run (Baseline) ---
    def day1_handler(request: httpx.Request) -> httpx.Response:
        if "rss" in str(request.url):
            return httpx.Response(200, headers={"content-type": "application/rss+xml"}, text=MOCK_RSS_DAY1)
        return httpx.Response(200, headers={"content-type": "application/json"}, text=MOCK_ITUNES_DAY1)

    llm_day1 = MockLLMClient({})

    async def _run_day1() -> PipelineRunResult:
        transport = httpx.MockTransport(day1_handler)
        async with DualChannelHttpClient(
            direct_transport=transport, proxy_transport=transport
        ) as client:
            return await run_monitor_pipeline(
                cfg,
                skip_network_probe=True,
                http_client=client,
                llm_client=llm_day1,
                context_provider=NullContextProvider(),
                notifier=notifier,
                now_local=FIXED_LOCAL,
            )

    res1 = asyncio.run(_run_day1())
    assert res1.status == RunStatus.COMPLETED
    assert res1.mode == RunMode.BASELINE
    assert res1.email_sent is True
    assert llm_day1.call_count == 0  # First run must NOT call LLM!
    assert len(sent_emails) == 1
    assert sent_emails[0]["subject"].startswith("[基线已建立]")
    assert res1.archive_paths is not None and res1.archive_paths.markdown_path.exists()

    storage = StateStorage(cfg.settings.storage.sqlite_path)
    assert storage.has_completed_baseline() is True
    assert storage.count_seen_articles() == 1
    assert storage.count_app_snapshots() == 1

    # --- Day 2 Dry-Run: Does NOT send email and does NOT advance baseline ---
    def day2_handler(request: httpx.Request) -> httpx.Response:
        if "rss" in str(request.url):
            return httpx.Response(200, headers={"content-type": "application/rss+xml"}, text=MOCK_RSS_DAY2)
        return httpx.Response(200, headers={"content-type": "application/json"}, text=MOCK_ITUNES_DAY2)

    llm_day2_payload = {
        "tldr": ["TikTok Shop 美区上调佣金；Lazada 更名强化 12.12 全额包邮心智。"],
        "key_events": [
            {
                "event_title": "TikTok Shop 美区上调佣金并加码半托管履约补贴",
                "platforms": ["TikTok Shop"],
                "dimensions": ["商家佣金与扶持政策", "托管模式"],
                "severity": "P0",
                "confidence_tier": "L2_权威媒体",
                "summary": "全类目抽佣提至 8%，同步返佣补贴本土仓半托管。",
                "platform_intent": "提升 Take Rate 同时引导供给向本土仓半托管迁移。",
                "ecosystem_impact": "直邮白牌毛利承压，本土仓卖家获得费率与时效双重优势。",
                "strategy_implications": "测算美区同类目费率差与本土仓扶持政策对标空间。",
                "source_ids": ["A001"],
            }
        ],
    }

    async def _run_day2(dry_run: bool) -> PipelineRunResult:
        transport = httpx.MockTransport(day2_handler)
        async with DualChannelHttpClient(
            direct_transport=transport, proxy_transport=transport
        ) as client:
            return await run_monitor_pipeline(
                cfg,
                dry_run=dry_run,
                skip_network_probe=True,
                http_client=client,
                llm_client=MockLLMClient(llm_day2_payload),
                context_provider=NullContextProvider(),
                notifier=notifier,
                now_local=FIXED_LOCAL,
            )

    res_dry = asyncio.run(_run_day2(dry_run=True))
    assert res_dry.status == RunStatus.COMPLETED
    assert res_dry.mode == RunMode.DRY_RUN
    assert res_dry.email_sent is False
    assert len(sent_emails) == 1  # Still only Day 1 baseline email
    assert storage.count_seen_articles() == 1  # Baseline untouched by dry-run!
    assert storage.count_app_snapshots() == 1

    # --- Day 2 Real Incremental Run: Sends [P0异动] brief & commits baseline ---
    res2 = asyncio.run(_run_day2(dry_run=False))
    assert res2.status == RunStatus.COMPLETED
    assert res2.mode == RunMode.INCREMENTAL
    assert res2.highest_severity == SeverityLevel.P0
    assert res2.email_sent is True
    assert len(sent_emails) == 2
    assert sent_emails[1]["subject"].startswith("[P0异动]")
    assert storage.count_seen_articles() == 2
    assert storage.count_app_snapshots() == 2


def test_pipeline_failure_sends_alert_email_and_preserves_baseline(tmp_path: Path) -> None:
    cfg = _build_isolated_app_config(tmp_path)
    sent_emails: list[dict[str, Any]] = []
    notifier = SMTPNotifier(cfg.env, smtp_factory=FakeSMTPServer(sent_emails))

    # Establish Day 1 baseline first
    def day1_handler(request: httpx.Request) -> httpx.Response:
        if "rss" in str(request.url):
            return httpx.Response(200, headers={"content-type": "application/rss+xml"}, text=MOCK_RSS_DAY1)
        return httpx.Response(200, headers={"content-type": "application/json"}, text=MOCK_ITUNES_DAY1)

    async def _setup_base() -> None:
        transport = httpx.MockTransport(day1_handler)
        async with DualChannelHttpClient(
            direct_transport=transport, proxy_transport=transport
        ) as client:
            await run_monitor_pipeline(
                cfg,
                no_email=True,
                skip_network_probe=True,
                http_client=client,
                context_provider=NullContextProvider(),
                now_local=FIXED_LOCAL,
            )

    asyncio.run(_setup_base())
    storage = StateStorage(cfg.settings.storage.sqlite_path)
    assert storage.count_seen_articles() == 1

    # Day 2 fails at LLM stage -> must send [运行异常告警] email and NOT advance SQLite baseline!
    def day2_handler(request: httpx.Request) -> httpx.Response:
        if "rss" in str(request.url):
            return httpx.Response(200, headers={"content-type": "application/rss+xml"}, text=MOCK_RSS_DAY2)
        return httpx.Response(200, headers={"content-type": "application/json"}, text=MOCK_ITUNES_DAY2)

    async def _run_failing() -> PipelineRunResult:
        transport = httpx.MockTransport(day2_handler)
        async with DualChannelHttpClient(
            direct_transport=transport, proxy_transport=transport
        ) as client:
            return await run_monitor_pipeline(
                cfg,
                skip_network_probe=True,
                http_client=client,
                llm_client=MockLLMClient(error=RuntimeError("Simulated DashScope 429 quota error")),
                context_provider=NullContextProvider(),
                notifier=notifier,
                now_local=FIXED_LOCAL,
            )

    res_fail = asyncio.run(_run_failing())
    assert res_fail.status == RunStatus.FAILED
    assert res_fail.alert_sent is True
    assert "[analysis]" in res_fail.error_summary
    assert len(sent_emails) == 1
    assert sent_emails[0]["subject"].startswith("[运行异常告警]")
    assert storage.count_seen_articles() == 1  # Anti-miss guarantee: baseline NOT advanced!

    # If SMTP alert also fails, writes local critical_alert_*.txt file
    async def _run_double_fail() -> PipelineRunResult:
        transport = httpx.MockTransport(day2_handler)
        async with DualChannelHttpClient(
            direct_transport=transport, proxy_transport=transport
        ) as client:
            return await run_monitor_pipeline(
                cfg,
                skip_network_probe=True,
                http_client=client,
                llm_client=MockLLMClient(error=RuntimeError("LLM down")),
                context_provider=NullContextProvider(),
                notifier=SMTPNotifier(cfg.env, smtp_factory=FakeSMTPServer([], fail_on_send=True)),
                now_local=FIXED_LOCAL,
            )

    res_double = asyncio.run(_run_double_fail())
    assert res_double.status == RunStatus.FAILED
    assert res_double.alert_sent is False
    assert res_double.critical_alert_path is not None and res_double.critical_alert_path.exists()


def test_pipeline_survives_single_card_validation_failure_and_completes_brief(
    tmp_path: Path,
) -> None:
    cfg = _build_isolated_app_config(tmp_path)
    sent_emails: list[dict[str, Any]] = []
    notifier = SMTPNotifier(cfg.env, smtp_factory=FakeSMTPServer(sent_emails))

    # Establish Day 1 baseline first
    def day1_handler(request: httpx.Request) -> httpx.Response:
        if "rss" in str(request.url):
            return httpx.Response(200, headers={"content-type": "application/rss+xml"}, text=MOCK_RSS_DAY1)
        return httpx.Response(200, headers={"content-type": "application/json"}, text=MOCK_ITUNES_DAY1)

    async def _setup_base() -> None:
        transport = httpx.MockTransport(day1_handler)
        async with DualChannelHttpClient(
            direct_transport=transport, proxy_transport=transport
        ) as client:
            await run_monitor_pipeline(
                cfg,
                no_email=True,
                skip_network_probe=True,
                http_client=client,
                context_provider=NullContextProvider(),
                now_local=FIXED_LOCAL,
            )

    asyncio.run(_setup_base())

    # Day 2: key_events[1] persistently lacks strategy_implications -> retry once, drop it, deliver valid card
    def day2_handler(request: httpx.Request) -> httpx.Response:
        if "rss" in str(request.url):
            return httpx.Response(200, headers={"content-type": "application/rss+xml"}, text=MOCK_RSS_DAY2)
        return httpx.Response(200, headers={"content-type": "application/json"}, text=MOCK_ITUNES_DAY2)

    partial_invalid_payload = {
        "tldr": ["TikTok Shop 美区上调佣金并加码半托管履约补贴。"],
        "key_events": [
            {
                "event_title": "TikTok Shop 美区上调佣金并加码半托管履约补贴",
                "platforms": ["TikTok Shop"],
                "dimensions": ["商家佣金与扶持政策", "托管模式"],
                "severity": "P0",
                "confidence_tier": "L2_权威媒体",
                "summary": "全类目抽佣提至 8%，同步返佣补贴本土仓半托管。",
                "platform_intent": "提升 Take Rate 同时引导供给向本土仓半托管迁移。",
                "ecosystem_impact": "直邮白牌毛利承压，本土仓卖家获得费率与时效双重优势。",
                "strategy_implications": "测算美区同类目费率差与本土仓扶持政策对标空间。",
                "source_ids": ["A001"],
            },
            {
                "event_title": "Temu加速英国本地仓建设并受欧盟关税新政影响",
                "platforms": ["Temu"],
                "dimensions": ["物流时效"],
                "severity": "P1",
                "confidence_tier": "L2_权威媒体",
                "summary": "Temu 扩充英国本地仓并应对欧盟关税调整。",
                "platform_intent": "降低直邮清关与关税成本。",
                "ecosystem_impact": "海外仓卖家获流量加权。",
                "strategy_implications": "",
                "source_ids": ["A001"],
            },
        ],
    }
    mock_llm = MockLLMClient(partial_invalid_payload)

    async def _run_day2() -> PipelineRunResult:
        transport = httpx.MockTransport(day2_handler)
        async with DualChannelHttpClient(
            direct_transport=transport, proxy_transport=transport
        ) as client:
            return await run_monitor_pipeline(
                cfg,
                skip_network_probe=True,
                http_client=client,
                llm_client=mock_llm,
                context_provider=NullContextProvider(),
                notifier=notifier,
                now_local=FIXED_LOCAL,
            )

    res = asyncio.run(_run_day2())
    assert res.status == RunStatus.COMPLETED
    assert res.alert_sent is False
    assert res.email_sent is True
    assert mock_llm.call_count == 2  # 1 initial + 1 retry
    assert res.report is not None
    assert [c.event_title for c in res.report.key_events] == [
        "TikTok Shop 美区上调佣金并加码半托管履约补贴"
    ]
    assert len(sent_emails) == 1
    assert sent_emails[0]["subject"].startswith("[P0异动]")
    assert res.archive_paths is not None and res.archive_paths.markdown_path.exists()
    archive_md = res.archive_paths.markdown_path.read_text(encoding="utf-8")
    assert "TikTok Shop 美区上调佣金并加码半托管履约补贴" in archive_md
    assert "Temu加速英国本地仓建设并受欧盟关税新政影响" not in archive_md
    storage = StateStorage(cfg.settings.storage.sqlite_path)
    assert storage.count_seen_articles() == 2


# ---------------------------------------------------------------------------
# 4. CLI & Windows Scheduler Deployment Script Tests
# ---------------------------------------------------------------------------


def test_cli_subcommands_and_windows_deploy_scripts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_dir = tmp_path / "config"
    shutil.copytree(Path("config"), cfg_dir)
    # Disable real host paths in temp inventory config so inspect-inventory runs cleanly in sandbox
    (cfg_dir / "inventory.yaml").write_text("enabled: false\nwhitelist_roots: []\n", encoding="utf-8")

    rc_probe = cli.main(["--config-dir", str(cfg_dir), "--no-dotenv", "probe", "--skip-network"])
    assert rc_probe == 0
    assert "Configured enabled sources: 20" in capsys.readouterr().out

    rc_inv = cli.main(["--config-dir", str(cfg_dir), "--no-dotenv", "inspect-inventory"])
    assert rc_inv == 0
    assert "enabled=False" in capsys.readouterr().out

    # Stub run_monitor_pipeline to verify CLI --dry-run flag forwarding & exit codes
    async def fake_pipeline(*args: Any, **kwargs: Any) -> PipelineRunResult:
        assert kwargs["dry_run"] is True
        assert kwargs["skip_network_probe"] is True
        return PipelineRunResult(
            run_id="run_cli_dry",
            mode=RunMode.DRY_RUN,
            status=RunStatus.COMPLETED,
            highest_severity=SeverityLevel.ROUTINE,
            email_sent=False,
        )

    monkeypatch.setattr(cli, "run_monitor_pipeline", fake_pipeline)
    rc_run = cli.main(
        ["--config-dir", str(cfg_dir), "--no-dotenv", "run", "--dry-run", "--skip-network-probe"]
    )
    assert rc_run == 0
    assert "run_cli_dry" in capsys.readouterr().out

    # Verify Windows scheduler adapter scripts exist and contain WakeToRun + StartWhenAvailable + 08:30
    run_ps1 = Path("deploy/windows/run_monitor.ps1")
    reg_ps1 = Path("deploy/windows/register_task.ps1")
    assert run_ps1.exists()
    assert reg_ps1.exists()
    run_text = run_ps1.read_text(encoding="utf-8")
    reg_text = reg_ps1.read_text(encoding="utf-8")
    assert "strategy_monitor" in run_text
    # Ensure PowerShell 5.1 does not abort on native stderr logs during Python execution
    assert '$ErrorActionPreference = "Continue"' in run_text
    assert "ErrorRecord" in run_text
    assert "-WakeToRun" in reg_text
    assert "-StartWhenAvailable" in reg_text
    assert "00:00" in reg_text

    # Verify console logging streams to stdout (prevents PowerShell 5.1 NativeCommandError)
    import logging
    import sys

    pkg_logger = logging.getLogger("strategy_monitor")
    saved_handlers = list(pkg_logger.handlers)
    try:
        pkg_logger.handlers.clear()
        configure_logging(tmp_path / "log_check")
        stream_handlers = [
            h
            for h in pkg_logger.handlers
            if isinstance(h, logging.StreamHandler) and not hasattr(h, "baseFilename")
        ]
        assert len(stream_handlers) == 1
        assert stream_handlers[0].stream is sys.stdout
    finally:
        for h in list(pkg_logger.handlers):
            h.close()
        pkg_logger.handlers[:] = saved_handlers
