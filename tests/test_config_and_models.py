"""M1 unit tests: config center, Pydantic v2 validation, domain models, and .env.example."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import shutil

from dotenv import dotenv_values
from pydantic import ValidationError
import pytest
import yaml

from strategy_monitor.config import (
    ConfigLoadError,
    ConfigValidationError,
    EnvSecretsConfig,
    InventoryConfig,
    SettingsConfig,
    SourcesConfig,
    TaxonomyConfig,
    is_forbidden_secret_path,
    load_app_config,
)
from strategy_monitor.models import (
    AppChangeKind,
    AppDiffItem,
    AppState,
    BriefReport,
    ConfidenceTier,
    DiffBundle,
    PlatformName,
    PreFilterMode,
    RawItem,
    RunMode,
    SeverityLevel,
    SourceLayer,
    StrategyDimension,
    StrategyEventCard,
    cap_severity_by_confidence,
)


def _copy_real_config_dir(tmp_path: Path) -> Path:
    dest = tmp_path / "config"
    shutil.copytree(Path("config"), dest)
    return dest


# ---------------------------------------------------------------------------
# 1. Real project configuration & .env.example completeness tests
# ---------------------------------------------------------------------------


def test_load_real_app_config_without_reading_dotenv() -> None:
    cfg = load_app_config(Path("config"), env={}, load_dotenv_file=False)

    # Settings sanity checks
    assert cfg.settings.network.request_timeout_seconds > 0
    assert cfg.settings.network.network_retry_delays_seconds == [2, 4, 8, 10, 10, 10]
    assert cfg.settings.schedule.default_daily_time == "00:00"
    assert cfg.settings.llm.max_tokens == 8192
    assert cfg.settings.notification.subject_prefix_map["P0"] == "[P0异动]"
    assert cfg.effective_proxy_url == "http://127.0.0.1:7897"

    # Sources locked count: 20 enabled (6 L1 + 5 L1+ + 2 L2 + 7 L3) + 3 optional disabled
    assert len(cfg.sources.enabled_sources) == 20
    assert len(cfg.sources.sources_by_layer(SourceLayer.L1)) == 6
    assert len(cfg.sources.sources_by_layer(SourceLayer.L1_PLUS)) == 5
    assert len(cfg.sources.sources_by_layer(SourceLayer.L2)) == 2
    assert len(cfg.sources.sources_by_layer(SourceLayer.L3)) == 7
    assert len(cfg.sources.sources) == 23

    # Verify L3 covers all 5 monitored platforms
    l3_platforms = {s.platform for s in cfg.sources.sources_by_layer(SourceLayer.L3)}
    assert l3_platforms == set(PlatformName)

    # Verify prefilter assignment matches TDD Section 3.2
    by_id = {s.id: s for s in cfg.sources.sources}
    assert by_id["l1_baijing_rss"].pre_filter_mode == PreFilterMode.NONE
    assert by_id["l1_egainnews_rss"].pre_filter_mode == PreFilterMode.NONE
    assert by_id["l1_letschuhai_html"].pre_filter_mode == PreFilterMode.PLATFORM_STRICT
    assert (
        by_id["l2_tiktok_newsroom_rss_proxy"].pre_filter_mode
        == PreFilterMode.ENTERTAINMENT_BLACKLIST
    )
    for general_id in ("l1_huxiu_rss", "l1_tmtpost_rss", "l1_leiphone_rss", "l1p_techinasia_rss"):
        assert by_id[general_id].pre_filter_mode == PreFilterMode.PLATFORM_OR_CROSSBORDER

    # Inventory defaults
    assert cfg.inventory.enabled is True
    assert len(cfg.inventory.whitelist_roots) == 3
    assert "简历" in cfg.inventory.exclude_keywords
    assert "论文" in cfg.inventory.exclude_keywords


def test_platform_and_dimension_enum_completeness() -> None:
    assert len(PlatformName) == 5
    assert {p.value for p in PlatformName} == {
        "TikTok Shop",
        "Lazada",
        "Temu",
        "SHEIN",
        "Shopee",
    }

    assert len(StrategyDimension) == 8
    assert {d.value for d in StrategyDimension} == {
        "补贴与价格政策",
        "商家佣金与扶持政策",
        "流量与达人佣金规则",
        "托管模式",
        "类目扩张",
        "物流时效",
        "大促玩法",
        "美国与东南亚合规",
    }

    cfg = load_app_config(Path("config"), env={}, load_dotenv_file=False)
    assert {p.name for p in cfg.taxonomy.platforms} == set(PlatformName)
    assert {d.name for d in cfg.taxonomy.dimensions} == set(StrategyDimension)
    assert (
        cfg.taxonomy.confidence_rules.max_severity_by_confidence[ConfidenceTier.L3_RUMOR]
        == SeverityLevel.P1
    )


def test_env_example_template_is_valid_and_desensitized() -> None:
    template_path = Path(".env.example")
    assert template_path.exists()

    values = dotenv_values(template_path, encoding="utf-8")
    for required_key in (
        "LLM_BASE_URL",
        "LLM_MODEL",
        "LLM_LIGHT_MODEL",
        "LLM_API_KEY",
        "SMTP_HOST",
        "SMTP_PORT",
        "SMTP_USER",
        "SMTP_AUTH_CODE",
        "MAIL_TO",
    ):
        assert required_key in values, f".env.example missing key: {required_key}"

    env_cfg = EnvSecretsConfig.from_mapping(values)
    assert env_cfg.llm_base_url == "https://dashscope.aliyuncs.com/compatible-mode/v1"
    assert env_cfg.llm_model == "qwen3.8-flash"
    assert env_cfg.llm_light_model == "qwen3.8-flash"
    assert env_cfg.smtp_host == "smtp.163.com"
    assert env_cfg.smtp_port == 465
    # Placeholders must NOT be treated as active production credentials
    assert env_cfg.has_llm_credentials() is False
    assert env_cfg.has_smtp_credentials() is False


# ---------------------------------------------------------------------------
# 2. Environment variables & secret masking validation tests
# ---------------------------------------------------------------------------


def test_env_secrets_parsing_masking_and_requirements() -> None:
    env_cfg = EnvSecretsConfig.from_mapping(
        {
            "LLM_BASE_URL": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "LLM_MODEL": "qwen3.8-flash",
            "LLM_API_KEY": "sk-real-test-token-123456",
            "SMTP_HOST": "smtp.163.com",
            "SMTP_PORT": "465",
            "SMTP_USER": "monitor@163.com",
            "SMTP_AUTH_CODE": "REALAUTHCODE999",
            "MAIL_TO": "lead@company.com, ops@company.com",
            "STRATEGY_MONITOR_PROXY_URL": "http://127.0.0.1:8888",
        }
    )

    assert env_cfg.has_llm_credentials() is True
    assert env_cfg.has_smtp_credentials() is True
    env_cfg.require_llm_credentials()
    env_cfg.require_smtp_credentials()
    assert env_cfg.mail_to == ["lead@company.com", "ops@company.com"]

    # Secrets must be masked in repr() and str()
    rendered = repr(env_cfg)
    assert "sk-real-test-token-123456" not in rendered
    assert "REALAUTHCODE999" not in rendered

    # Proxy override takes precedence in AppConfig
    app_cfg = load_app_config(
        Path("config"),
        env={"STRATEGY_MONITOR_PROXY_URL": "http://127.0.0.1:8888"},
        load_dotenv_file=False,
    )
    assert app_cfg.effective_proxy_url == "http://127.0.0.1:8888"


def test_env_validation_rejects_invalid_values() -> None:
    with pytest.raises(ValidationError):
        EnvSecretsConfig.from_mapping({"LLM_BASE_URL": "not-a-url"})

    with pytest.raises(ValidationError):
        EnvSecretsConfig.from_mapping({"SMTP_PORT": "99999"})

    with pytest.raises(ValidationError):
        EnvSecretsConfig.from_mapping({"SMTP_USER": "not-an-email"})

    with pytest.raises(ValidationError):
        EnvSecretsConfig.from_mapping({"MAIL_TO": "valid@163.com, broken_email"})

    with pytest.raises(ValidationError):
        EnvSecretsConfig.from_mapping({"STRATEGY_MONITOR_PROXY_URL": "ftp://127.0.0.1:7897"})

    empty_env = EnvSecretsConfig.from_mapping({})
    with pytest.raises(ConfigValidationError):
        empty_env.require_llm_credentials()
    with pytest.raises(ConfigValidationError):
        empty_env.require_smtp_credentials()


# ---------------------------------------------------------------------------
# 3. Invalid YAML / business rule rejection tests
# ---------------------------------------------------------------------------


def test_load_app_config_raises_on_missing_file_or_broken_yaml(tmp_path: Path) -> None:
    cfg_dir = _copy_real_config_dir(tmp_path)
    (cfg_dir / "settings.yaml").unlink()
    with pytest.raises(ConfigLoadError):
        load_app_config(cfg_dir, env={}, load_dotenv_file=False)

    cfg_dir2 = _copy_real_config_dir(tmp_path / "case2")
    (cfg_dir2 / "settings.yaml").write_text("network: [unclosed", encoding="utf-8")
    with pytest.raises(ConfigLoadError):
        load_app_config(cfg_dir2, env={}, load_dotenv_file=False)


def test_invalid_settings_rejected(tmp_path: Path) -> None:
    cfg_dir = _copy_real_config_dir(tmp_path)
    raw = yaml.safe_load((cfg_dir / "settings.yaml").read_text(encoding="utf-8"))

    # Unknown extra key forbidden
    bad_extra = dict(raw)
    bad_extra["unexpected_field"] = 123
    with pytest.raises(ValidationError):
        SettingsConfig.model_validate(bad_extra)

    # Invalid schedule HH:MM
    bad_schedule = yaml.safe_load((cfg_dir / "settings.yaml").read_text(encoding="utf-8"))
    bad_schedule["schedule"]["default_daily_time"] = "25:99"
    with pytest.raises(ValidationError):
        SettingsConfig.model_validate(bad_schedule)

    # Missing required subject prefix key
    bad_notif = yaml.safe_load((cfg_dir / "settings.yaml").read_text(encoding="utf-8"))
    del bad_notif["notification"]["subject_prefix_map"]["alert"]
    with pytest.raises(ValidationError):
        SettingsConfig.model_validate(bad_notif)

    # Negative retry delay
    bad_net = yaml.safe_load((cfg_dir / "settings.yaml").read_text(encoding="utf-8"))
    bad_net["network"]["network_retry_delays_seconds"] = [2, -1]
    with pytest.raises(ValidationError):
        SettingsConfig.model_validate(bad_net)


def test_invalid_taxonomy_rejected(tmp_path: Path) -> None:
    cfg_dir = _copy_real_config_dir(tmp_path)
    base_raw = yaml.safe_load((cfg_dir / "taxonomy.yaml").read_text(encoding="utf-8"))

    # Missing a required platform
    missing_platform = yaml.safe_load(yaml.safe_dump(base_raw))
    missing_platform["platforms"] = missing_platform["platforms"][:-1]
    with pytest.raises(ValidationError, match="missing required platforms"):
        TaxonomyConfig.model_validate(missing_platform)

    # Missing a required dimension
    missing_dim = yaml.safe_load(yaml.safe_dump(base_raw))
    missing_dim["dimensions"] = missing_dim["dimensions"][:-1]
    with pytest.raises(ValidationError, match="missing required dimensions"):
        TaxonomyConfig.model_validate(missing_dim)

    # L3 rumor attempting to allow P0 must be rejected
    bad_l3 = yaml.safe_load(yaml.safe_dump(base_raw))
    bad_l3["confidence_rules"]["max_severity_by_confidence"]["L3_自媒体传闻"] = "P0"
    with pytest.raises(ValidationError, match="L3_自媒体传闻"):
        TaxonomyConfig.model_validate(bad_l3)

    # Invalid regex in boilerplate patterns
    bad_regex = yaml.safe_load(yaml.safe_dump(base_raw))
    bad_regex["boilerplate_release_note_patterns"].append("[unclosed_regex(")
    with pytest.raises(ValidationError, match="Invalid boilerplate regex"):
        TaxonomyConfig.model_validate(bad_regex)


def test_invalid_sources_rejected(tmp_path: Path) -> None:
    cfg_dir = _copy_real_config_dir(tmp_path)
    base_raw = yaml.safe_load((cfg_dir / "sources.yaml").read_text(encoding="utf-8"))

    # Duplicate source ID
    dup_raw = yaml.safe_load(yaml.safe_dump(base_raw))
    dup_raw["sources"].append(dict(dup_raw["sources"][0]))
    with pytest.raises(ValidationError, match="Duplicate source id"):
        SourcesConfig.model_validate(dup_raw)

    # L3 source missing platform
    bad_l3 = yaml.safe_load(yaml.safe_dump(base_raw))
    for item in bad_l3["sources"]:
        if item["layer"] == "L3":
            item["platform"] = None
            break
    with pytest.raises(ValidationError, match="must specify a valid target platform"):
        SourcesConfig.model_validate(bad_l3)

    # No enabled L1 CN direct fallback source
    no_fallback = yaml.safe_load(yaml.safe_dump(base_raw))
    for item in no_fallback["sources"]:
        if item["layer"] == "L1":
            item["enabled"] = False
    with pytest.raises(ValidationError, match="native_cn_direct=true"):
        SourcesConfig.model_validate(no_fallback)

    # Invalid URL scheme
    bad_url = yaml.safe_load(yaml.safe_dump(base_raw))
    bad_url["sources"][0]["url"] = "file:///etc/passwd"
    with pytest.raises(ValidationError, match="valid http"):
        SourcesConfig.model_validate(bad_url)


def test_inventory_security_guard_rejects_secret_paths() -> None:
    assert is_forbidden_secret_path(".env") is True
    assert is_forbidden_secret_path("D:/project/.env.local") is True
    assert is_forbidden_secret_path("C:/Users/demo/my_secret_keys.txt") is True
    assert is_forbidden_secret_path("/etc/ssl/private.pem") is True
    assert is_forbidden_secret_path("D:/antigravity/个人资料/AI学习清单.md") is False

    with pytest.raises(ValidationError, match="hard security denylist"):
        InventoryConfig(
            enabled=True,
            whitelist_roots=[
                {"id": "bad", "label": "Forbidden", "path": "D:/antigravity/.env", "max_depth": 2}
            ],
        )

    # Enabled=true with empty whitelist roots rejected; enabled=false allowed
    with pytest.raises(ValidationError, match="whitelist_roots is empty"):
        InventoryConfig(enabled=True, whitelist_roots=[])
    disabled_cfg = InventoryConfig(enabled=False, whitelist_roots=[])
    assert disabled_cfg.enabled is False


# ---------------------------------------------------------------------------
# 4. Domain model behavior & OS-agnostic architecture checks
# ---------------------------------------------------------------------------


def test_domain_models_ranking_and_severity_cap() -> None:
    assert ConfidenceTier.highest([ConfidenceTier.L3_RUMOR, ConfidenceTier.L1_OFFICIAL]) == (
        ConfidenceTier.L1_OFFICIAL
    )
    assert SeverityLevel.highest([SeverityLevel.ROUTINE, SeverityLevel.P1]) == SeverityLevel.P1

    eff, downgraded = cap_severity_by_confidence(SeverityLevel.P0, ConfidenceTier.L3_RUMOR)
    assert eff == SeverityLevel.P1
    assert downgraded is True

    eff_l1, downgraded_l1 = cap_severity_by_confidence(SeverityLevel.P0, ConfidenceTier.L1_OFFICIAL)
    assert eff_l1 == SeverityLevel.P0
    assert downgraded_l1 is False


def test_strategy_event_card_enforces_three_platform_questions() -> None:
    card = StrategyEventCard(
        event_title="TikTok Shop 美区调整佣金费率",
        platforms=[PlatformName.TIKTOK_SHOP],
        dimensions=[StrategyDimension.MERCHANT_COMMISSION],
        severity=SeverityLevel.P0,
        confidence_tier=ConfidenceTier.L1_OFFICIAL,
        summary="美区全类目佣金由 6% 上调至 8%。",
        platform_intent="提升商业化 Take Rate，收窄补贴期亏损。",
        ecosystem_impact="商家毛利承压，可能推动客单价上移，达人佣金预算被挤压。",
        strategy_implications="复核同类目抽佣差距，评估定向新商返佣窗口。",
    )
    assert card.platforms == [PlatformName.TIKTOK_SHOP]

    # Blank platform_intent must be rejected
    with pytest.raises(ValidationError):
        StrategyEventCard(
            event_title="空意图卡片",
            platforms=[PlatformName.TEMU],
            dimensions=[StrategyDimension.MANAGED_MODEL],
            severity=SeverityLevel.P1,
            confidence_tier=ConfidenceTier.L2_AUTHORITATIVE,
            summary="摘要",
            platform_intent="   ",
            ecosystem_impact="影响",
            strategy_implications="启示",
        )


def test_diff_bundle_and_brief_report_serialization() -> None:
    now = datetime(2026, 12, 11, 8, 0, tzinfo=timezone.utc)
    item = RawItem(
        source_id="l1_baijing_rss",
        source_name="白鲸出海 RSS",
        layer=SourceLayer.L1,
        confidence_tier=ConfidenceTier.L2_AUTHORITATIVE,
        title="Shopee 调整东南亚站点免运补贴政策",
        url="https://www.baijing.cn/article/1",
        published_at=now,
    )
    app_curr = AppState(
        source_id="l3_itunes_lazada_sg",
        source_name="Lazada 消费者主端 (iOS SG)",
        track_id=785385147,
        platform=PlatformName.LAZADA,
        track_name="Lazada | All Shipping On Us",
        version="8.13.0",
        release_notes="New 12.12 mega vouchers.",
        is_boilerplate=False,
    )
    app_diff = AppDiffItem(
        source_id="l3_itunes_lazada_sg",
        source_name="Lazada 消费者主端 (iOS SG)",
        platform=PlatformName.LAZADA,
        change_kind=AppChangeKind.SUBSTANTIVE,
        current=app_curr,
        changed_fields=["version", "release_notes"],
    )
    bundle = DiffBundle(
        run_mode=RunMode.INCREMENTAL,
        new_articles=[item],
        app_diffs=[app_diff],
    )
    assert len(bundle.substantive_app_diffs) == 1
    assert len(bundle.routine_app_diffs) == 0

    report = BriefReport(
        report_date="2026-12-11",
        run_id="run-001",
        run_mode=RunMode.INCREMENTAL,
        highest_severity=SeverityLevel.P1,
        tldr=["Lazada 新加坡端发布 12.12 大促版本。"],
        app_diffs=[app_diff],
    )
    dumped = report.model_dump(mode="json")
    assert dumped["highest_severity"] == "P1"
    assert dumped["app_diffs"][0]["platform"] == "Lazada"


def test_core_package_has_no_windows_specific_dependencies() -> None:
    src_root = Path("src/strategy_monitor")
    py_files = list(src_root.rglob("*.py"))
    assert py_files
    forbidden_tokens = ("pywin32", "winreg", "win32com", "schtasks")
    for py_file in py_files:
        text = py_file.read_text(encoding="utf-8")
        for token in forbidden_tokens:
            assert token not in text, f"Windows-specific token {token!r} found in {py_file}"
