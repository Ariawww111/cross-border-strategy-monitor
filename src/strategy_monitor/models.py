"""Global OS-agnostic domain models and enums for Platform Strategy Monitor."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


def utc_now() -> datetime:
    """Return timezone-aware current UTC datetime."""
    return datetime.now(timezone.utc)


class PlatformName(str, Enum):
    """Five monitored cross-border e-commerce platforms."""

    TIKTOK_SHOP = "TikTok Shop"
    LAZADA = "Lazada"
    TEMU = "Temu"
    SHEIN = "SHEIN"
    SHOPEE = "Shopee"


class StrategyDimension(str, Enum):
    """Eight platform strategy dimensions defined in PRD Section 3.1."""

    SUBSIDY_PRICING = "补贴与价格政策"
    MERCHANT_COMMISSION = "商家佣金与扶持政策"
    TRAFFIC_CREATOR = "流量与达人佣金规则"
    MANAGED_MODEL = "托管模式"
    CATEGORY_EXPANSION = "类目扩张"
    LOGISTICS_FULFILLMENT = "物流时效"
    PROMOTION_CAMPAIGN = "大促玩法"
    US_SEA_COMPLIANCE = "美国与东南亚合规"


class SourceLayer(str, Enum):
    """Four external data source layers."""

    L1 = "L1"
    L1_PLUS = "L1+"
    L2 = "L2"
    L3 = "L3"


class ParserType(str, Enum):
    """Supported collector parser implementations."""

    RSS = "rss"
    ITUNES_JSON = "itunes_json"
    HTML_SHEIN_NEWSROOM = "html_shein_newsroom"
    HTML_LETSCHUHAI = "html_letschuhai"


class PreFilterMode(str, Enum):
    """Local keyword pre-filter strictness level bound to each source."""

    NONE = "none"
    PLATFORM_OR_CROSSBORDER = "platform_or_crossborder"
    PLATFORM_STRICT = "platform_strict"
    ENTERTAINMENT_BLACKLIST = "entertainment_blacklist"
    NOT_APPLICABLE = "not_applicable"


class ConfidenceTier(str, Enum):
    """Source confidence tier (L1 Official > L2 Authoritative Media > L3 Rumor)."""

    L1_OFFICIAL = "L1_官方实锤"
    L2_AUTHORITATIVE = "L2_权威媒体"
    L3_RUMOR = "L3_自媒体传闻"

    @property
    def rank(self) -> int:
        return {
            ConfidenceTier.L1_OFFICIAL: 3,
            ConfidenceTier.L2_AUTHORITATIVE: 2,
            ConfidenceTier.L3_RUMOR: 1,
        }[self]

    @property
    def display_label(self) -> str:
        return {
            ConfidenceTier.L1_OFFICIAL: "L1 官方实锤",
            ConfidenceTier.L2_AUTHORITATIVE: "L2 权威媒体",
            ConfidenceTier.L3_RUMOR: "L3 自媒体/传闻",
        }[self]

    @classmethod
    def highest(cls, tiers: Iterable[ConfidenceTier]) -> ConfidenceTier:
        items = list(tiers)
        if not items:
            return cls.L3_RUMOR
        return max(items, key=lambda item: item.rank)


class SeverityLevel(str, Enum):
    """Strategic importance severity level (P0 > P1 > 常规)."""

    P0 = "P0"
    P1 = "P1"
    ROUTINE = "常规"

    @property
    def rank(self) -> int:
        return {
            SeverityLevel.P0: 3,
            SeverityLevel.P1: 2,
            SeverityLevel.ROUTINE: 1,
        }[self]

    @property
    def display_label(self) -> str:
        return {
            SeverityLevel.P0: "P0 重大异动",
            SeverityLevel.P1: "P1 重要关注",
            SeverityLevel.ROUTINE: "常规",
        }[self]

    @classmethod
    def highest(cls, levels: Iterable[SeverityLevel]) -> SeverityLevel:
        items = list(levels)
        if not items:
            return cls.ROUTINE
        return max(items, key=lambda item: item.rank)


def cap_severity_by_confidence(
    severity: SeverityLevel,
    confidence: ConfidenceTier,
    max_severity_by_confidence: dict[ConfidenceTier, SeverityLevel] | None = None,
) -> tuple[SeverityLevel, bool]:
    """Enforce confidence ceiling on severity (e.g., L3 rumor capped at P1).

    Returns ``(effective_severity, was_downgraded)``.
    """
    cap_map = max_severity_by_confidence or {
        ConfidenceTier.L1_OFFICIAL: SeverityLevel.P0,
        ConfidenceTier.L2_AUTHORITATIVE: SeverityLevel.P0,
        ConfidenceTier.L3_RUMOR: SeverityLevel.P1,
    }
    max_allowed = cap_map.get(confidence, SeverityLevel.P1)
    if severity.rank > max_allowed.rank:
        return (max_allowed, True)
    return (severity, False)


class RunMode(str, Enum):
    """Pipeline execution mode."""

    BASELINE = "baseline"
    INCREMENTAL = "incremental"
    DRY_RUN = "dry_run"


class RunStatus(str, Enum):
    """Lifecycle status of a monitor run."""

    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class AppChangeKind(str, Enum):
    """Classification of L3 App Store snapshot diff results."""

    SUBSTANTIVE = "substantive"
    ROUTINE_BUGFIX = "routine_bugfix"
    UNCHANGED = "unchanged"
    BASELINE = "baseline"


class SourceFetchStatus(str, Enum):
    """Per-source fetch health state."""

    OK = "ok"
    DEGRADED = "degraded"
    FAILED = "failed"
    SKIPPED = "skipped"


class RawItem(BaseModel):
    """Normalized news or official announcement item collected from L1/L1+/L2."""

    model_config = ConfigDict(str_strip_whitespace=True)

    article_uid: str = ""
    source_id: str
    source_name: str
    layer: SourceLayer
    confidence_tier: ConfidenceTier
    title: str = Field(min_length=1)
    url: str = Field(min_length=1)
    canonical_url: str = ""
    title_hash: str = ""
    published_at: datetime | None = None
    fetched_at: datetime = Field(default_factory=utc_now)
    summary: str = ""
    matched_platforms: list[PlatformName] = Field(default_factory=list)
    extra: dict[str, Any] = Field(default_factory=dict)


class AppState(BaseModel):
    """Structured App Store snapshot collected from L3 iTunes Lookup API."""

    model_config = ConfigDict(str_strip_whitespace=True)

    source_id: str
    source_name: str
    track_id: int
    bundle_id: str = ""
    platform: PlatformName
    track_name: str = Field(min_length=1)
    version: str = Field(min_length=1)
    release_date: datetime | None = None
    release_notes: str = ""
    is_boilerplate: bool = False
    track_view_url: str = ""
    captured_at: datetime = Field(default_factory=utc_now)


class AppDiffItem(BaseModel):
    """Diff outcome between previous and current L3 App Store snapshots."""

    source_id: str
    source_name: str
    platform: PlatformName
    change_kind: AppChangeKind
    previous: AppState | None = None
    current: AppState
    changed_fields: list[str] = Field(default_factory=list)
    confidence_tier: ConfidenceTier = ConfidenceTier.L1_OFFICIAL


class SourceHealthRecord(BaseModel):
    """Telemetry record for a single source fetch attempt."""

    source_id: str
    source_name: str
    layer: SourceLayer
    status: SourceFetchStatus
    http_status: int | None = None
    latency_ms: int | None = None
    raw_count: int = 0
    kept_count: int = 0
    used_proxy: bool = False
    error_message: str = ""


class DiffBundle(BaseModel):
    """Incremental signal bundle produced by the dual-track diff engine."""

    run_mode: RunMode
    new_articles: list[RawItem] = Field(default_factory=list)
    app_diffs: list[AppDiffItem] = Field(default_factory=list)
    source_health: list[SourceHealthRecord] = Field(default_factory=list)
    filtered_out_count: int = 0
    duplicate_count: int = 0
    generated_at: datetime = Field(default_factory=utc_now)

    @property
    def substantive_app_diffs(self) -> list[AppDiffItem]:
        return [d for d in self.app_diffs if d.change_kind == AppChangeKind.SUBSTANTIVE]

    @property
    def routine_app_diffs(self) -> list[AppDiffItem]:
        return [d for d in self.app_diffs if d.change_kind == AppChangeKind.ROUTINE_BUGFIX]


class InventoryEntry(BaseModel):
    """Privacy-safe metadata record for a local reference file (no body text)."""

    root_id: str
    category: str
    filename: str
    file_type: str
    relative_parent: str = ""
    headings: list[str] = Field(default_factory=list)


class InventoryContext(BaseModel):
    """Pluggable lightweight local context payload injected into analysis."""

    enabled: bool = False
    total_scanned_files: int = 0
    matched_entries: list[InventoryEntry] = Field(default_factory=list)
    summary_notes: list[str] = Field(default_factory=list)


class SourceReference(BaseModel):
    """Traceable source reference attached to an analyzed strategy event."""

    model_config = ConfigDict(str_strip_whitespace=True)

    title: str = Field(min_length=1)
    url: str = Field(min_length=1)
    source_name: str = Field(min_length=1)
    confidence_tier: ConfidenceTier


class RadarRow(BaseModel):
    """Summary row in Section 2 (异动雷达总览表) of the strategy brief."""

    platform: PlatformName
    dimension: StrategyDimension
    event_title: str = Field(min_length=1)
    severity: SeverityLevel
    confidence_tier: ConfidenceTier
    needs_verification: bool = False


class StrategyEventCard(BaseModel):
    """Deep-dive strategy event card enforcing '平台策略运营三问'."""

    model_config = ConfigDict(str_strip_whitespace=True)

    event_title: str = Field(min_length=1)
    platforms: list[PlatformName] = Field(min_length=1)
    dimensions: list[StrategyDimension] = Field(min_length=1)
    severity: SeverityLevel
    confidence_tier: ConfidenceTier
    needs_verification: bool = False
    summary: str = Field(min_length=1)
    platform_intent: str = Field(min_length=1)
    ecosystem_impact: str = Field(min_length=1)
    strategy_implications: str = Field(min_length=1)
    references: list[SourceReference] = Field(default_factory=list)

    @field_validator(
        "event_title",
        "summary",
        "platform_intent",
        "ecosystem_impact",
        "strategy_implications",
    )
    @classmethod
    def _reject_blank_text(cls, value: str) -> str:
        if not value or not value.strip():
            raise ValueError("Field must not be empty or whitespace-only.")
        return value.strip()


class BriefReport(BaseModel):
    """Five-section platform strategy brief defined in PRD Section 3.5."""

    report_date: str
    run_id: str
    run_mode: RunMode
    highest_severity: SeverityLevel = SeverityLevel.ROUTINE
    tldr: list[str] = Field(default_factory=list, max_length=5)
    radar_table: list[RadarRow] = Field(default_factory=list)
    key_events: list[StrategyEventCard] = Field(default_factory=list)
    app_updates_summary: str = ""
    app_diffs: list[AppDiffItem] = Field(default_factory=list)
    inventory_insights: list[str] = Field(default_factory=list)
    source_health_summary: str = ""
    source_health: list[SourceHealthRecord] = Field(default_factory=list)
    generated_at: datetime = Field(default_factory=utc_now)


class RunRecord(BaseModel):
    """Run lifecycle record persisted in the SQLite `runs` table."""

    run_id: str
    started_at: datetime
    finished_at: datetime | None = None
    mode: RunMode
    status: RunStatus
    sources_ok: int = 0
    sources_degraded: int = 0
    new_article_count: int = 0
    app_change_count: int = 0
    highest_severity: SeverityLevel = SeverityLevel.ROUTINE
    email_sent: bool = False
    archive_dir: str = ""
    error_summary: str = ""
