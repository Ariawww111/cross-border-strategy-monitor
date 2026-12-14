"""M4 unit tests: privacy redlines on LocalInventoryProvider, pluggable switch, StrategyAnalyzer & RuleGuard."""

from __future__ import annotations

import asyncio
import builtins
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

import pytest

from strategy_monitor.config import (
    AppConfig,
    ConfigValidationError,
    InventoryConfig,
    WhitelistRootConfig,
    load_app_config,
)
from strategy_monitor.context import (
    LocalInventoryProvider,
    NullContextProvider,
    build_context_provider,
)
from strategy_monitor.core.analyzer import (
    AnalyzerValidationError,
    StrategyAnalyzer,
    apply_rule_guards,
    build_signal_pool,
    extract_json_object,
)
from strategy_monitor.models import (
    AppChangeKind,
    AppDiffItem,
    AppState,
    ConfidenceTier,
    DiffBundle,
    InventoryContext,
    PlatformName,
    RawItem,
    RunMode,
    SeverityLevel,
    SourceFetchStatus,
    SourceHealthRecord,
    SourceLayer,
)

FIXED_NOW = datetime(2026, 12, 11, 9, 0, 0, tzinfo=timezone.utc)


class FakeLLMClient:
    """Deterministic mock OpenAI-compatible chat client recording every call."""

    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    async def complete_json(
        self,
        *,
        model: str,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        max_tokens: int,
    ) -> str:
        call = {
            "model": model,
            "system_prompt": system_prompt,
            "user_prompt": user_prompt,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        self.calls.append(call)
        result = self._handler(call)
        return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)


@pytest.fixture(scope="module")
def real_app_config() -> AppConfig:
    return load_app_config(Path("config"), env={}, load_dotenv_file=False)


def _make_raw_item(
    *,
    title: str,
    url: str,
    source_id: str = "l1_baijing_rss",
    source_name: str = "白鲸出海 RSS",
    layer: SourceLayer = SourceLayer.L1,
    confidence: ConfidenceTier = ConfidenceTier.L2_AUTHORITATIVE,
    summary: str = "平台策略动态摘要",
    platforms: list[PlatformName] | None = None,
) -> RawItem:
    return RawItem(
        source_id=source_id,
        source_name=source_name,
        layer=layer,
        confidence_tier=confidence,
        title=title,
        url=url,
        published_at=FIXED_NOW,
        fetched_at=FIXED_NOW,
        summary=summary,
        matched_platforms=platforms or [],
    )


# ---------------------------------------------------------------------------
# 1. Privacy Redline Spy Tests (断言禁读 .env / 排除项 / 非 MD-TXT 正文)
# ---------------------------------------------------------------------------


def test_local_inventory_privacy_redlines_never_open_secrets_exclusions_or_binary_docs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    real_app_config: AppConfig,
) -> None:
    root_dir = tmp_path / "personal_workspace"
    root_dir.mkdir(parents=True)
    preview_path = tmp_path / "output" / "inventory_map_preview.json"

    # A. Secret / credential files (including .md/.txt disguises!) -> MUST NEVER BE OPENED OR LISTED
    (root_dir / ".env").write_text("LLM_API_KEY=TOP_SECRET_1", encoding="utf-8")
    (root_dir / ".env.local").write_text("SMTP_AUTH_CODE=TOP_SECRET_2", encoding="utf-8")
    (root_dir / "private_cert.pem").write_text("-----BEGIN PRIVATE KEY-----", encoding="utf-8")
    (root_dir / "my_secret_notes.md").write_text("# Secret Heading", encoding="utf-8")
    (root_dir / "api_token_backup.txt").write_text("token_value_xyz", encoding="utf-8")

    # B. Business excluded files & folders (简历 / 论文 / 作业 / .git / data) -> MUST NEVER BE OPENED OR LISTED
    (root_dir / "王琳涵_个人简历_2026.md").write_text("# 个人简历隐私内容", encoding="utf-8")
    (root_dir / "硕士毕业论文初稿.txt").write_text("一、论文核心章节", encoding="utf-8")
    hw_dir = root_dir / "课程作业提交"
    hw_dir.mkdir()
    (hw_dir / "report.md").write_text("# 作业标题", encoding="utf-8")
    git_dir = root_dir / ".git"
    git_dir.mkdir()
    (git_dir / "hooks_note.md").write_text("# Git Internal", encoding="utf-8")

    # C. Allowed non-MD/TXT files -> METADATA ONLY, open() MUST NEVER BE CALLED!
    (root_dir / "JD总名单.xlsx").write_bytes(b"FAKE_XLSX_BINARY_BODY_DO_NOT_READ")
    (root_dir / "策略运营竞品矩阵.docx").write_bytes(b"FAKE_DOCX_BINARY_BODY_DO_NOT_READ")
    (root_dir / "东南亚合规白皮书.pdf").write_bytes(b"FAKE_PDF_BINARY_BODY_DO_NOT_READ")
    (root_dir / "佣金测算模型.csv").write_text("SENSITIVE_CSV_ROW_DATA,999", encoding="utf-8")
    (root_dir / "helper_script.py").write_text("SENSITIVE_PYTHON_CODE = 1", encoding="utf-8")

    # D. Allowed .md and .txt files -> ONLY headings/outline extracted, ZERO body paragraphs!
    allowed_md = root_dir / "AI学习清单与Agent框架.md"
    allowed_md.write_text(
        "# 跨境电商策略监测知识库\n"
        "SENSITIVE_MD_BODY_PARAGRAPH_NEVER_EXPORT_TO_LLM\n"
        "```python\n"
        "# code_comment_inside_fence_must_be_ignored\n"
        "secret_var = 42\n"
        "```\n"
        "## 双边生态与 Take Rate 分析框架\n"
        "另一段不能泄露的正文细节描述。\n"
        "### TikTok Shop 与 Shopee 东南亚补贴对比\n",
        encoding="utf-8",
    )

    allowed_txt = root_dir / "平台策略访谈提纲.txt"
    allowed_txt.write_text(
        "跨境平台商业化与托管模式研究提纲\n"
        "SENSITIVE_TXT_BODY_PARAGRAPH_NEVER_EXPORT_TO_LLM，这里是一整段很长的访谈正文记录，"
        "包含了大量具体讨论细节，绝对不能被当作标题提取或者拼接发送给外部大模型接口。\n"
        "一、全托管与半托管模式的履约成本拆解\n"
        "【合规观察】美国 T86 小额豁免调整推演\n",
        encoding="utf-8",
    )

    # Install strict spy on both Path.open and builtins.open AFTER fixture creation
    opened_read_paths: list[Path] = []
    orig_path_open = Path.open
    orig_builtin_open = builtins.open

    def spy_path_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any):
        if "r" in mode and "w" not in mode and "a" not in mode:
            opened_read_paths.append(self.resolve())
        return orig_path_open(self, mode, *args, **kwargs)

    def spy_builtin_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any):
        if isinstance(file, (str, Path)) and "r" in mode and "w" not in mode and "a" not in mode:
            opened_read_paths.append(Path(file).resolve())
        return orig_builtin_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", spy_path_open)
    monkeypatch.setattr(builtins, "open", spy_builtin_open)

    inv_cfg = InventoryConfig(
        enabled=True,
        whitelist_roots=[
            WhitelistRootConfig(
                id="test_root",
                label="个人资料",
                path=root_dir.as_posix(),
                max_depth=4,
            )
        ],
        exclude_keywords=["简历", "resume", "cv", "论文", "thesis", "作业"],
        exclude_dir_names=[".git", ".venv", "data"],
    )
    provider = LocalInventoryProvider(
        inv_cfg,
        taxonomy_cfg=real_app_config.taxonomy,
        preview_output_path=preview_path,
    )

    bundle = DiffBundle(
        run_mode=RunMode.INCREMENTAL,
        new_articles=[
            _make_raw_item(
                title="TikTok Shop 与 Shopee 在东南亚升级免运补贴与佣金策略",
                url="https://www.baijing.cn/sea-subsidy",
                platforms=[PlatformName.TIKTOK_SHOP, PlatformName.SHOPEE],
            )
        ],
    )
    ctx = provider.build_context(bundle)

    # 1) ONLY the two legitimate .md and .txt files were ever opened for reading!
    assert set(opened_read_paths) == {allowed_md.resolve(), allowed_txt.resolve()}

    # 2) Preview file exists and contains zero secrets, zero exclusions, and zero body prose
    assert preview_path.exists()
    preview_raw = orig_path_open(preview_path, "r", encoding="utf-8").read()
    for forbidden_leak in (
        ".env",
        "TOP_SECRET",
        "private_cert",
        "my_secret_notes",
        "api_token_backup",
        "个人简历",
        "毕业论文",
        "课程作业",
        "code_comment_inside_fence_must_be_ignored",
        "SENSITIVE_MD_BODY_PARAGRAPH_NEVER_EXPORT_TO_LLM",
        "SENSITIVE_TXT_BODY_PARAGRAPH_NEVER_EXPORT_TO_LLM",
        "SENSITIVE_CSV_ROW_DATA",
        "SENSITIVE_PYTHON_CODE",
    ):
        assert forbidden_leak not in preview_raw
        assert all(forbidden_leak not in note for note in ctx.summary_notes)

    # 3) Non-MD/TXT files are registered by filename+type metadata only (headings == [])
    preview_data = json.loads(preview_raw)
    by_filename = {e["filename"]: e for e in preview_data["entries"]}
    assert set(by_filename.keys()) == {
        "AI学习清单与Agent框架.md",
        "平台策略访谈提纲.txt",
        "JD总名单.xlsx",
        "策略运营竞品矩阵.docx",
        "东南亚合规白皮书.pdf",
        "佣金测算模型.csv",
        "helper_script.py",
    }
    for non_text_name in (
        "JD总名单.xlsx",
        "策略运营竞品矩阵.docx",
        "东南亚合规白皮书.pdf",
        "佣金测算模型.csv",
        "helper_script.py",
    ):
        assert by_filename[non_text_name]["headings"] == []

    assert by_filename["AI学习清单与Agent框架.md"]["headings"] == [
        "跨境电商策略监测知识库",
        "双边生态与 Take Rate 分析框架",
        "TikTok Shop 与 Shopee 东南亚补贴对比",
    ]
    assert by_filename["平台策略访谈提纲.txt"]["headings"] == [
        "跨境平台商业化与托管模式研究提纲",
        "一、全托管与半托管模式的履约成本拆解",
        "【合规观察】美国 T86 小额豁免调整推演",
    ]
    assert ctx.enabled is True
    assert len(ctx.matched_entries) >= 2


# ---------------------------------------------------------------------------
# 2. Pluggable Context Switch Tests (开启 vs 关闭 NullContextProvider)
# ---------------------------------------------------------------------------


def test_pluggable_context_switch_hides_section5_when_disabled(
    real_app_config: AppConfig,
) -> None:
    disabled_inv = InventoryConfig(enabled=False, whitelist_roots=[])
    provider = build_context_provider(disabled_inv)
    assert isinstance(provider, NullContextProvider)

    bundle = DiffBundle(
        run_mode=RunMode.INCREMENTAL,
        new_articles=[
            _make_raw_item(
                title="Temu 美区半托管下调核价门槛",
                url="https://www.baijing.cn/temu-semi",
                platforms=[PlatformName.TEMU],
            )
        ],
    )
    null_ctx = provider.build_context(bundle)
    assert null_ctx.enabled is False
    assert null_ctx.matched_entries == []

    # Even if LLM tries to output inventory_insights when disabled, RuleGuard strips it to []
    fake_llm = FakeLLMClient(
        lambda _call: {
            "tldr": ["Temu 美区调整半托管核价策略。"],
            "radar_table": [],
            "key_events": [
                {
                    "event_title": "Temu 美区半托管下调核价门槛",
                    "platforms": ["Temu"],
                    "dimensions": ["托管模式"],
                    "severity": "P1",
                    "confidence_tier": "L2_权威媒体",
                    "summary": "Temu 放宽美区半托管卖家核价空间以扩充高客单供给。",
                    "platform_intent": "吸引本土仓大件卖家入驻，扩充半托管 SKU 供给。",
                    "ecosystem_impact": "本土仓卖家毛利改善，全托管白牌卖家面临站内流量分流。",
                    "strategy_implications": "关注核价松动幅度与高客单类目招商重叠度。",
                    "source_ids": ["A001"],
                }
            ],
            "inventory_insights": ["不应出现的编造家底提示"],
        }
    )
    analyzer = StrategyAnalyzer(real_app_config, llm_client=fake_llm)
    report = asyncio.run(
        analyzer.analyze(
            bundle,
            inventory_ctx=null_ctx,
            report_date="2026-12-11",
            run_id="run_null_ctx",
        )
    )
    assert report.inventory_insights == []
    assert len(report.key_events) == 1
    assert report.highest_severity == SeverityLevel.P1


# ---------------------------------------------------------------------------
# 3. RuleGuard Hard Guardrail Tests (L3 禁升 P0、多源置信度取高、URL 防幻觉、三问校验)
# ---------------------------------------------------------------------------


def test_l3_rumor_strictly_capped_at_p1_and_marked_needs_verification(
    real_app_config: AppConfig,
) -> None:
    bundle = DiffBundle(
        run_mode=RunMode.INCREMENTAL,
        new_articles=[
            _make_raw_item(
                title="自媒体爆料：某跨境平台或将全面取消免运补贴",
                url="https://rumor-blog.example.com/post/88",
                source_id="l1_rumor_feed",
                source_name="跨境自媒体号",
                confidence=ConfidenceTier.L3_RUMOR,
                platforms=[PlatformName.SHOPEE],
            )
        ],
    )

    # Simulate an over-excited LLM attempting to mark L3 rumor as L1 + P0 in both sections
    fake_llm = FakeLLMClient(
        lambda _call: """```json
        {
          "tldr": ["网传 Shopee 或将取消免运补贴（待官方核实）。"],
          "radar_table": [
            {
              "platform": "Shopee",
              "dimension": "补贴与价格政策",
              "event_title": "传 Shopee 将大幅收缩免运补贴",
              "severity": "P0",
              "confidence_tier": "L1_官方实锤"
            }
          ],
          "key_events": [
            {
              "event_title": "传 Shopee 将大幅收缩免运补贴",
              "platforms": ["虾皮"],
              "dimensions": ["补贴与价格政策"],
              "severity": "P0",
              "confidence_tier": "L1_官方实锤",
              "summary": "自媒体传闻称下月起免运券门槛将大幅上调。",
              "platform_intent": "若属实，意在降低履约补贴率、改善单均 UE 盈利。",
              "ecosystem_impact": "低客单白牌卖家转化率可能受挫，买家凑单门槛上升。",
              "strategy_implications": "暂勿盲目跟进，密切监测 Shopee 官方卖家中心公告与前台免运门槛变化。",
              "source_ids": ["A001"]
            }
          ]
        }
        ```"""
    )

    analyzer = StrategyAnalyzer(real_app_config, llm_client=fake_llm)
    report = asyncio.run(
        analyzer.analyze(bundle, report_date="2026-12-11", run_id="run_l3_cap")
    )

    assert len(report.key_events) == 1
    card = report.key_events[0]
    assert card.platforms == [PlatformName.SHOPEE]
    assert card.confidence_tier == ConfidenceTier.L3_RUMOR
    assert card.severity == SeverityLevel.P1
    assert card.needs_verification is True

    # Radar table and top-level highest_severity must ALSO be capped at P1!
    assert report.radar_table[0].confidence_tier == ConfidenceTier.L3_RUMOR
    assert report.radar_table[0].severity == SeverityLevel.P1
    assert report.radar_table[0].needs_verification is True
    assert report.highest_severity == SeverityLevel.P1


def test_multi_source_merge_max_confidence_and_url_anti_hallucination(
    real_app_config: AppConfig,
) -> None:
    url_rumor = "https://rumor.example.com/shein-eu-leak"
    url_official = "https://www.sheingroup.com/newsroom/shein-eu-compliance"
    url_lazada = "https://www.egainnews.com/lazada-commission-update"

    bundle = DiffBundle(
        run_mode=RunMode.INCREMENTAL,
        new_articles=[
            _make_raw_item(
                title="自媒体爆料希音欧洲合规培训升级",
                url=url_rumor,
                source_name="出海自媒体",
                confidence=ConfidenceTier.L3_RUMOR,
                platforms=[PlatformName.SHEIN],
            ),
            _make_raw_item(
                title="SHEIN Official: Strengthens EU Marketplace Seller Compliance Program",
                url=url_official,
                source_name="SHEIN Group 官方 Newsroom",
                layer=SourceLayer.L2,
                confidence=ConfidenceTier.L1_OFFICIAL,
                platforms=[PlatformName.SHEIN],
            ),
            _make_raw_item(
                title="Lazada 东南亚调整 LazMall 品牌商家佣金激励政策",
                url=url_lazada,
                source_name="蓝海亿观网 RSS",
                confidence=ConfidenceTier.L2_AUTHORITATIVE,
                platforms=[PlatformName.LAZADA],
            ),
        ],
    )

    fake_llm = FakeLLMClient(
        lambda _call: {
            "tldr": ["SHEIN 官方落地欧盟第三方卖家合规培训体系；Lazada 调整品牌佣金激励。"],
            "key_events": [
                {
                    # Merged event citing A001 (L3) + A002 (L1) + 1 hallucinated URL
                    "event_title": "SHEIN 官方升级欧盟平台卖家产品安全合规体系",
                    "platforms": ["SHEIN"],
                    "dimensions": ["us_sea_compliance"],
                    "severity": "P0",
                    "confidence_tier": "L3_自媒体传闻",
                    "summary": "SHEIN 联合检测机构正式落地欧盟化学品与产品安全强制合规培训。",
                    "platform_intent": "前置化解欧盟 DSA/GPSR 监管处罚风险，巩固平台化合规声誉。",
                    "ecosystem_impact": "第三方 POP 卖家准入质检成本抬升，低质铺货卖家加速出清。",
                    "strategy_implications": "同步排查欧洲站点卖家质检证书抽检SOP与下架预警机制。",
                    "urls": [
                        url_rumor,
                        url_official,
                        "https://hallucinated-fake-domain.invalid/fabricated-link-1",
                    ],
                },
                {
                    # Card where LLM ONLY provided a hallucinated URL and no source_ids -> fallback binding!
                    "event_title": "Lazada 东南亚调整 LazMall 品牌商家佣金激励",
                    "platforms": ["Lazada"],
                    "dimensions": ["商家佣金与扶持政策"],
                    "severity": "P1",
                    "confidence_tier": "L2_权威媒体",
                    "summary": "Lazada 针对东南亚品牌商城推出阶梯返佣扶持。",
                    "platform_intent": "强化品牌供给心智，对抗 Shopee Mall 与 TikTok Shop 品牌招商。",
                    "ecosystem_impact": "头部品牌商家综合费率下降，中小白牌流量进一步向品牌倾斜。",
                    "strategy_implications": "对比东南亚核心国家 KA 品牌返佣梯度与锁定期条款。",
                    "urls": ["https://invented-url.invalid/lazada-fake-999"],
                },
            ],
        }
    )

    analyzer = StrategyAnalyzer(real_app_config, llm_client=fake_llm)
    report = asyncio.run(
        analyzer.analyze(bundle, report_date="2026-12-11", run_id="run_merge_guard")
    )

    assert report.highest_severity == SeverityLevel.P0
    assert len(report.key_events) == 2

    # Card 1: Both authentic links preserved, fake URL stripped, max(L3, L1) == L1_官方实锤 -> P0 allowed!
    c1 = report.key_events[0]
    c1_urls = [r.url for r in c1.references]
    assert c1_urls == [url_rumor, url_official]
    assert all("invalid" not in u for u in c1_urls)
    assert c1.confidence_tier == ConfidenceTier.L1_OFFICIAL
    assert c1.severity == SeverityLevel.P0

    # Card 2: Hallucinated URL stripped and fallback-bound to authentic Lazada input URL!
    c2 = report.key_events[1]
    assert [r.url for r in c2.references] == [url_lazada]


def test_apply_rule_guards_strict_vs_drop_invalid_cards(
    real_app_config: AppConfig,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bundle = DiffBundle(
        run_mode=RunMode.INCREMENTAL,
        new_articles=[
            _make_raw_item(
                title="TikTok Shop 美区黑五大促复盘",
                url="https://www.baijing.cn/tts-bfcm",
                platforms=[PlatformName.TIKTOK_SHOP],
            )
        ],
    )
    pool = build_signal_pool(bundle.new_articles, [])
    bad_payload = {
        "tldr": ["简报"],
        "key_events": [
            {
                "event_title": "缺失第三问的异常卡片",
                "platforms": ["TikTok Shop"],
                "dimensions": ["大促玩法"],
                "severity": "P1",
                "confidence_tier": "L2_权威媒体",
                "summary": "大促摘要",
                "platform_intent": "拉动直播 GMV 峰值",
                "ecosystem_impact": "达人带货占比提升",
                "strategy_implications": "   ",  # Blank -> MUST fail strict validation!
                "source_ids": ["A001"],
            }
        ],
    }

    with pytest.raises(AnalyzerValidationError, match="平台策略运营三问"):
        apply_rule_guards(
            bad_payload,
            pool=pool,
            taxonomy=real_app_config.taxonomy,
            bundle=bundle,
            inventory_ctx=InventoryContext(enabled=False),
            report_date="2026-12-11",
            run_id="run_bad_3q_strict",
        )

    with caplog.at_level("WARNING", logger="strategy_monitor.core.analyzer"):
        tolerant_report = apply_rule_guards(
            bad_payload,
            pool=pool,
            taxonomy=real_app_config.taxonomy,
            bundle=bundle,
            inventory_ctx=InventoryContext(enabled=False),
            report_date="2026-12-11",
            run_id="run_bad_3q_drop",
            drop_invalid_cards=True,
        )
    assert tolerant_report.key_events == []
    assert "Dropped invalid card" in caplog.text


def test_analyzer_retries_once_on_invalid_card_and_recovers_full_brief(
    real_app_config: AppConfig,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bundle = DiffBundle(
        run_mode=RunMode.INCREMENTAL,
        new_articles=[
            _make_raw_item(
                title="TikTok Shop 美区上调佣金",
                url="https://www.baijing.cn/tts-comm",
                platforms=[PlatformName.TIKTOK_SHOP],
            ),
            _make_raw_item(
                title="Temu 加速英国本地仓建设并受欧盟关税新政影响",
                url="https://www.baijing.cn/temu-uk-eu",
                platforms=[PlatformName.TEMU],
            ),
        ],
    )

    attempt = 0

    def _handler(_call: dict[str, Any]) -> dict[str, Any]:
        nonlocal attempt
        attempt += 1
        return {
            "tldr": ["TikTok Shop 上调佣金；Temu 加速英国本地仓建设。"],
            "key_events": [
                {
                    "event_title": "TikTok Shop 美区调整佣金费率",
                    "platforms": ["TikTok Shop"],
                    "dimensions": ["商家佣金与扶持政策"],
                    "severity": "P1",
                    "confidence_tier": "L2_权威媒体",
                    "summary": "平台对重点类目抽佣上调。",
                    "platform_intent": "提升美区商业化变现率。",
                    "ecosystem_impact": "中小商家毛利收窄。",
                    "strategy_implications": "核对美区竞品费率梯度。",
                    "source_ids": ["A001"],
                },
                {
                    "event_title": "Temu加速英国本地仓建设并受欧盟关税新政影响",
                    "platforms": ["Temu"],
                    "dimensions": ["物流时效", "美国与东南亚合规"],
                    "severity": "P1",
                    "confidence_tier": "L2_权威媒体",
                    "summary": "Temu 在英国扩充本地仓并应对欧盟小包关税调整。",
                    "platform_intent": "降低跨境直邮清关与关税敞口，提升履约时效。",
                    "ecosystem_impact": "海外仓大件卖家获流量倾斜，直邮白牌承压。",
                    "strategy_implications": "" if attempt == 1 else "评估欧洲本地仓招商门槛与关税成本传导。",
                    "source_ids": ["A002"],
                },
            ],
        }

    fake_llm = FakeLLMClient(_handler)
    analyzer = StrategyAnalyzer(real_app_config, llm_client=fake_llm)
    with caplog.at_level("INFO", logger="strategy_monitor.core.analyzer"):
        report = asyncio.run(
            analyzer.analyze(bundle, report_date="2026-12-11", run_id="run_retry_ok")
        )

    assert len(fake_llm.calls) == 2
    assert "重要重试提醒" in fake_llm.calls[1]["user_prompt"]
    assert "key_events[1]" in fake_llm.calls[1]["user_prompt"]
    assert len(report.key_events) == 2
    assert report.key_events[1].strategy_implications == "评估欧洲本地仓招商门槛与关税成本传导。"
    assert "retrying analysis once" in caplog.text
    assert "Analysis retry succeeded" in caplog.text


def test_analyzer_drops_persistently_invalid_card_after_retry_and_keeps_valid_cards(
    real_app_config: AppConfig,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bundle = DiffBundle(
        run_mode=RunMode.INCREMENTAL,
        new_articles=[
            _make_raw_item(
                title="TikTok Shop 美区黑五大促复盘",
                url="https://www.baijing.cn/tts-bfcm",
                platforms=[PlatformName.TIKTOK_SHOP],
            ),
            _make_raw_item(
                title="Temu 加速英国本地仓建设并受欧盟关税新政影响",
                url="https://www.baijing.cn/temu-uk-eu",
                platforms=[PlatformName.TEMU],
            ),
        ],
    )

    fake_llm = FakeLLMClient(
        lambda _call: {
            "tldr": ["TikTok Shop 黑五放量；Temu 布局英国本地仓。"],
            "radar_table": [
                {
                    "platform": "TikTok Shop",
                    "dimension": "大促玩法",
                    "event_title": "TikTok Shop 美区黑五大促升级达人补贴",
                    "severity": "P1",
                    "confidence_tier": "L2_权威媒体",
                },
                {
                    "platform": "Temu",
                    "dimension": "物流时效",
                    "event_title": "Temu加速英国本地仓建设并受欧盟关税新政影响",
                    "severity": "P0",
                    "confidence_tier": "L2_权威媒体",
                },
            ],
            "key_events": [
                {
                    "event_title": "TikTok Shop 美区黑五大促升级达人补贴",
                    "platforms": ["TikTok Shop"],
                    "dimensions": ["大促玩法"],
                    "severity": "P1",
                    "confidence_tier": "L2_权威媒体",
                    "summary": "大促期间加码头部与腰部达人带货补贴。",
                    "platform_intent": "拉动内容场 GMV 峰值与新客转化。",
                    "ecosystem_impact": "达人带货占比提升，纯货架商家承压。",
                    "strategy_implications": "复盘大促内容场补贴 ROI 与货架协同节奏。",
                    "source_ids": ["A001"],
                },
                {
                    "event_title": "Temu加速英国本地仓建设并受欧盟关税新政影响",
                    "platforms": ["Temu"],
                    "dimensions": ["物流时效"],
                    "severity": "P0",
                    "confidence_tier": "L2_权威媒体",
                    "summary": "Temu 加速英国本地仓布局。",
                    "platform_intent": "规避直邮关税并缩短履约时效。",
                    "ecosystem_impact": "本土备货商家优先获得流量分配。",
                    "strategy_implications": "",  # Persistently empty across both attempts
                    "source_ids": ["A002"],
                },
            ],
        }
    )

    analyzer = StrategyAnalyzer(real_app_config, llm_client=fake_llm)
    with caplog.at_level("WARNING", logger="strategy_monitor.core.analyzer"):
        report = asyncio.run(
            analyzer.analyze(bundle, report_date="2026-12-11", run_id="run_drop_card")
        )

    # Retried exactly once, dropped key_events[1], kept key_events[0] without failing run
    assert len(fake_llm.calls) == 2
    assert len(report.key_events) == 1
    assert report.key_events[0].event_title == "TikTok Shop 美区黑五大促升级达人补贴"
    # Dropped card's radar row is also removed so its P0 severity does not leak to header
    assert [row.event_title for row in report.radar_table] == [
        "TikTok Shop 美区黑五大促升级达人补贴"
    ]
    assert report.highest_severity == SeverityLevel.P1
    assert "Dropped invalid card after retry" in caplog.text
    assert "Temu加速英国本地仓建设并受欧盟关税新政影响" in caplog.text


def test_analyzer_falls_back_to_initial_valid_cards_when_retry_fails(
    real_app_config: AppConfig,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bundle = DiffBundle(
        run_mode=RunMode.INCREMENTAL,
        new_articles=[
            _make_raw_item(
                title="Shopee 调整东南亚免运门槛",
                url="https://www.baijing.cn/shopee-fs",
                platforms=[PlatformName.SHOPEE],
            ),
            _make_raw_item(
                title="Temu 欧洲仓动态",
                url="https://www.baijing.cn/temu-eu",
                platforms=[PlatformName.TEMU],
            ),
        ],
    )

    attempt = 0

    def _handler(_call: dict[str, Any]) -> dict[str, Any]:
        nonlocal attempt
        attempt += 1
        if attempt == 2:
            raise RuntimeError("Simulated retry timeout")
        return {
            "tldr": ["Shopee 调整免运门槛。"],
            "key_events": [
                {
                    "event_title": "Shopee 调整东南亚免运门槛",
                    "platforms": ["Shopee"],
                    "dimensions": ["补贴与价格政策"],
                    "severity": "P1",
                    "confidence_tier": "L2_权威媒体",
                    "summary": "部分站点上调免运券最低消费额。",
                    "platform_intent": "优化补贴效率、提升单均 UE。",
                    "ecosystem_impact": "低客单卖家转化率承压。",
                    "strategy_implications": "跟踪各国站点凑单门槛与转化弹性。",
                    "source_ids": ["A001"],
                },
                {
                    "event_title": "残缺卡片",
                    "platforms": ["Temu"],
                    "dimensions": ["物流时效"],
                    "severity": "P1",
                    "confidence_tier": "L2_权威媒体",
                    "summary": "摘要",
                    "platform_intent": "意图",
                    "ecosystem_impact": "影响",
                    "strategy_implications": "   ",
                    "source_ids": ["A002"],
                },
            ],
        }

    fake_llm = FakeLLMClient(_handler)
    analyzer = StrategyAnalyzer(real_app_config, llm_client=fake_llm)
    with caplog.at_level("WARNING", logger="strategy_monitor.core.analyzer"):
        report = asyncio.run(
            analyzer.analyze(bundle, report_date="2026-12-11", run_id="run_retry_err_fallback")
        )

    assert len(fake_llm.calls) == 2
    assert len(report.key_events) == 1
    assert report.key_events[0].event_title == "Shopee 调整东南亚免运门槛"
    assert "Analysis retry failed" in caplog.text
    assert "Dropped invalid card after retry" in caplog.text


def test_analyzer_drops_all_cards_when_only_card_stays_invalid_after_retry(
    real_app_config: AppConfig,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bundle = DiffBundle(
        run_mode=RunMode.INCREMENTAL,
        new_articles=[
            _make_raw_item(
                title="TikTok Shop 美区黑五大促复盘",
                url="https://www.baijing.cn/tts-bfcm",
                platforms=[PlatformName.TIKTOK_SHOP],
            )
        ],
    )
    fake_llm = FakeLLMClient(
        lambda _call: {
            "tldr": ["大促复盘简报"],
            "key_events": [
                {
                    "event_title": "缺失第三问的唯一卡片",
                    "platforms": ["TikTok Shop"],
                    "dimensions": ["大促玩法"],
                    "severity": "P1",
                    "confidence_tier": "L2_权威媒体",
                    "summary": "大促摘要",
                    "platform_intent": "拉动直播 GMV 峰值",
                    "ecosystem_impact": "达人带货占比提升",
                    "strategy_implications": "   ",
                    "source_ids": ["A001"],
                }
            ],
        }
    )

    analyzer = StrategyAnalyzer(real_app_config, llm_client=fake_llm)
    with caplog.at_level("WARNING", logger="strategy_monitor.core.analyzer"):
        report = asyncio.run(
            analyzer.analyze(bundle, report_date="2026-12-11", run_id="run_all_bad_3q")
        )

    assert len(fake_llm.calls) == 2
    assert report.key_events == []
    assert report.radar_table == []
    assert report.highest_severity == SeverityLevel.ROUTINE
    assert "Dropped invalid card after retry" in caplog.text


# ---------------------------------------------------------------------------
# 4. Large Batch Light-Model Triage (>45 items), Quiet Day & Missing Key Tests
# ---------------------------------------------------------------------------


def test_large_batch_triggers_light_model_triage_and_truncates_summaries(
    real_app_config: AppConfig,
) -> None:
    long_summary = "策" * 500
    articles = [
        _make_raw_item(
            title=f"候选跨境动态 #{i:02d}：Temu 与 SHEIN 物流履约对比",
            url=f"https://www.baijing.cn/batch/{i}",
            summary=long_summary,
            platforms=[PlatformName.TEMU, PlatformName.SHEIN],
        )
        for i in range(1, 51)  # 50 > default threshold 45
    ]
    bundle = DiffBundle(run_mode=RunMode.INCREMENTAL, new_articles=articles)

    def _router(call: dict[str, Any]) -> dict[str, Any]:
        if "selected_ids" in call["system_prompt"]:
            return {"selected_ids": ["A001", "A002"]}
        return {
            "tldr": ["节后补跑汇总：Temu 与 SHEIN 升级仓配时效。"],
            "key_events": [
                {
                    "event_title": "Temu 与 SHEIN 北美仓配履约升级",
                    "platforms": ["Temu", "SHEIN"],
                    "dimensions": ["物流时效"],
                    "severity": "P1",
                    "confidence_tier": "L2_权威媒体",
                    "summary": "双平台加快北美本地仓发货占比。",
                    "platform_intent": "缩短尾程履约时效并降低直邮清关不确定性。",
                    "ecosystem_impact": "具备海外仓备货能力的卖家获得流量加权。",
                    "strategy_implications": "跟踪美区本土发货订单占比与尾程补贴退坡节奏。",
                    "source_ids": ["A001", "A002"],
                }
            ],
        }

    fake_llm = FakeLLMClient(_router)
    analyzer = StrategyAnalyzer(real_app_config, llm_client=fake_llm)
    report = asyncio.run(
        analyzer.analyze(bundle, report_date="2026-12-11", run_id="run_triage")
    )

    models_called = [c["model"] for c in fake_llm.calls]
    assert models_called == ["qwen3.8-flash", "qwen3.8-flash", "qwen3.8-flash"]

    # Verify summary truncation gate (500 chars truncated to <= 220 chars in main prompt)
    main_user_prompt = fake_llm.calls[-1]["user_prompt"]
    assert ("策" * 221) not in main_user_prompt
    assert len(report.key_events[0].references) == 2


def test_quiet_day_skips_llm_call_and_preserves_routine_app_fold(
    real_app_config: AppConfig,
) -> None:
    prev_app = AppState(
        source_id="l3_itunes_lazada_seller_sg",
        source_name="Lazada Seller Center (iOS SG)",
        track_id=1315605408,
        platform=PlatformName.LAZADA,
        track_name="Lazada Seller Center",
        version="3.58.1",
        release_notes="Bug fixes",
        is_boilerplate=True,
    )
    curr_app = prev_app.model_copy(update={"version": "3.58.2"})
    bundle = DiffBundle(
        run_mode=RunMode.INCREMENTAL,
        new_articles=[],
        app_diffs=[
            AppDiffItem(
                source_id=curr_app.source_id,
                source_name=curr_app.source_name,
                platform=PlatformName.LAZADA,
                change_kind=AppChangeKind.ROUTINE_BUGFIX,
                previous=prev_app,
                current=curr_app,
                changed_fields=["version"],
            )
        ],
        source_health=[
            SourceHealthRecord(
                source_id="l1_baijing_rss",
                source_name="白鲸出海 RSS",
                layer=SourceLayer.L1,
                status=SourceFetchStatus.OK,
            )
        ],
    )

    fake_llm = FakeLLMClient(lambda _call: {})
    analyzer = StrategyAnalyzer(real_app_config, llm_client=fake_llm)
    report = asyncio.run(
        analyzer.analyze(bundle, report_date="2026-12-11", run_id="run_quiet")
    )

    assert fake_llm.calls == []
    assert report.highest_severity == SeverityLevel.ROUTINE
    assert "v3.58.1→v3.58.2" in report.app_updates_summary
    assert "1/1" in report.source_health_summary


def test_analyzer_requires_real_api_key_when_no_mock_client_injected(
    real_app_config: AppConfig,
) -> None:
    bundle = DiffBundle(
        run_mode=RunMode.INCREMENTAL,
        new_articles=[
            _make_raw_item(
                title="Shopee 调整佣金",
                url="https://www.baijing.cn/shopee-1",
                platforms=[PlatformName.SHOPEE],
            )
        ],
    )
    analyzer = StrategyAnalyzer(real_app_config)
    with pytest.raises(ConfigValidationError, match="LLM_API_KEY"):
        asyncio.run(
            analyzer.analyze(bundle, report_date="2026-12-11", run_id="run_no_key")
        )


def test_extract_json_object_strips_qwen3_think_blocks() -> None:
    raw = '<think>Let me analyze {"temp": 1} first.</think>\n```json\n{"tldr": ["ok"]}\n```'
    parsed = extract_json_object(raw)
    assert parsed == {"tldr": ["ok"]}


def test_extract_json_object_tolerates_raw_newline_inside_string() -> None:
    raw = '{"tldr": ["第一行\n第二行"]}'
    parsed = extract_json_object(raw)
    assert parsed == {"tldr": ["第一行\n第二行"]}


def test_analyzer_retries_once_on_malformed_json_and_recovers(
    real_app_config: AppConfig,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bundle = DiffBundle(
        run_mode=RunMode.INCREMENTAL,
        new_articles=[
            _make_raw_item(
                title="TikTok Shop 美区调整佣金政策",
                url="https://www.baijing.cn/tts-comm-json",
                platforms=[PlatformName.TIKTOK_SHOP],
            )
        ],
    )
    attempt = 0

    def _handler(_call: dict[str, Any]) -> Any:
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            return '{"tldr": ["截断"], "key_events": [{"event_title": "缺逗号" "platforms": ["TikTok Shop"]}]}'
        return {
            "tldr": ["TikTok Shop 美区调整佣金政策。"],
            "key_events": [
                {
                    "event_title": "TikTok Shop 美区调整佣金政策",
                    "platforms": ["TikTok Shop"],
                    "dimensions": ["商家佣金与扶持政策"],
                    "severity": "P1",
                    "confidence_tier": "L2_权威媒体",
                    "summary": "平台对核心类目抽佣比例上调。",
                    "platform_intent": "提升平台商业化变现率。",
                    "ecosystem_impact": "商家毛利承压，优胜劣汰加快。",
                    "strategy_implications": "核对美区同类目抽佣差距。",
                    "source_ids": ["A001"],
                }
            ],
        }

    fake_llm = FakeLLMClient(_handler)
    analyzer = StrategyAnalyzer(real_app_config, llm_client=fake_llm)
    with caplog.at_level("INFO", logger="strategy_monitor.core.analyzer"):
        report = asyncio.run(
            analyzer.analyze(bundle, report_date="2026-12-14", run_id="run_json_retry_ok")
        )

    assert len(fake_llm.calls) == 2
    assert fake_llm.calls[0]["max_tokens"] == 8192
    assert "无法解析" in fake_llm.calls[1]["user_prompt"]
    assert len(report.key_events) == 1
    assert report.key_events[0].event_title == "TikTok Shop 美区调整佣金政策"
    assert "JSON parse/schema failed" in caplog.text
    assert "JSON-format analysis retry succeeded" in caplog.text


def test_analyzer_json_retry_drops_invalid_card_and_raises_on_double_malformed_json(
    real_app_config: AppConfig,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bundle = DiffBundle(
        run_mode=RunMode.INCREMENTAL,
        new_articles=[
            _make_raw_item(
                title="Shopee 调整东南亚站点免运策略",
                url="https://www.baijing.cn/shopee-json-retry",
                platforms=[PlatformName.SHOPEE],
            ),
            _make_raw_item(
                title="Temu 欧洲清关动态",
                url="https://www.baijing.cn/temu-json-retry",
                platforms=[PlatformName.TEMU],
            ),
        ],
    )
    attempt = 0

    def _partial_handler(_call: dict[str, Any]) -> Any:
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            return '{"tldr": ["truncated'
        return {
            "tldr": ["Shopee 调整免运策略。"],
            "key_events": [
                {
                    "event_title": "Shopee 调整东南亚免运策略",
                    "platforms": ["Shopee"],
                    "dimensions": ["补贴与价格政策"],
                    "severity": "P1",
                    "confidence_tier": "L2_权威媒体",
                    "summary": "上调部分站点免运门槛。",
                    "platform_intent": "控补贴提单均 UE。",
                    "ecosystem_impact": "低客单卖家转化承压。",
                    "strategy_implications": "跟踪免运门槛与客单价变化。",
                    "source_ids": ["A001"],
                },
                {
                    "event_title": "残缺卡片",
                    "platforms": ["Temu"],
                    "dimensions": ["美国与东南亚合规"],
                    "severity": "P1",
                    "confidence_tier": "L2_权威媒体",
                    "summary": "摘要",
                    "platform_intent": "意图",
                    "ecosystem_impact": "影响",
                    "strategy_implications": "",
                    "source_ids": ["A002"],
                },
            ],
        }

    partial_llm = FakeLLMClient(_partial_handler)
    analyzer = StrategyAnalyzer(real_app_config, llm_client=partial_llm)
    with caplog.at_level("WARNING", logger="strategy_monitor.core.analyzer"):
        report = asyncio.run(
            analyzer.analyze(bundle, report_date="2026-12-14", run_id="run_json_retry_partial")
        )

    assert len(partial_llm.calls) == 2
    assert [c.event_title for c in report.key_events] == ["Shopee 调整东南亚免运策略"]
    assert "Dropped invalid card after JSON retry" in caplog.text

    # If both attempts return unparseable JSON, raise AnalyzerValidationError cleanly
    always_broken_llm = FakeLLMClient(lambda _call: '{"broken": [1, 2')
    broken_analyzer = StrategyAnalyzer(real_app_config, llm_client=always_broken_llm)
    with pytest.raises(AnalyzerValidationError, match="Failed to decode LLM output as JSON"):
        asyncio.run(
            broken_analyzer.analyze(bundle, report_date="2026-12-14", run_id="run_double_broken_json")
        )
    assert len(always_broken_llm.calls) == 2
