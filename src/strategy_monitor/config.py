"""Configuration models, YAML/environment loaders, and strict Pydantic v2 validation."""

from __future__ import annotations

from collections.abc import Mapping
from fnmatch import fnmatch
import os
from pathlib import Path
import re
from typing import Any

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator, model_validator
import yaml

from strategy_monitor.models import (
    ConfidenceTier,
    ParserType,
    PlatformName,
    PreFilterMode,
    SeverityLevel,
    SourceLayer,
    StrategyDimension,
)

# Code-level immutable security denylist (cannot be overridden by YAML config)
HARD_SECRET_EXACT_NAMES = frozenset({".env"})
HARD_SECRET_GLOB_PATTERNS = (
    ".env.*",
    "*.pem",
    "*.key",
    "*.pfx",
    "*.p12",
    "*secret*",
    "*credential*",
    "*token*",
    "*password*",
)

REQUIRED_SUBJECT_PREFIX_KEYS = frozenset({"P0", "P1", "常规", "baseline", "alert"})

_URL_SCHEME_RE = re.compile(r"^https?://[^\s/$.?#].[^\s]*$", re.IGNORECASE)
_PROXY_SCHEME_RE = re.compile(r"^(https?|socks5h?)://[^\s]+$", re.IGNORECASE)
_SOURCE_ID_RE = re.compile(r"^[a-z0-9_]+$")
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class ConfigError(Exception):
    """Base exception for configuration loading and validation failures."""


class ConfigLoadError(ConfigError):
    """Raised when a configuration file is missing or cannot be parsed as YAML."""


class ConfigValidationError(ConfigError):
    """Raised when configuration values fail schema or business rule validation."""


def is_forbidden_secret_path(path: str | Path) -> bool:
    """Return True if any segment or filename matches the hard security denylist."""
    normalized = str(path).replace("\\", "/")
    parts = [segment.strip().lower() for segment in normalized.split("/") if segment.strip()]
    for segment in parts:
        if segment in HARD_SECRET_EXACT_NAMES:
            return True
        if any(fnmatch(segment, pattern) for pattern in HARD_SECRET_GLOB_PATTERNS):
            return True
    return False


def _validate_http_url(value: str, field_label: str = "URL") -> str:
    cleaned = value.strip()
    if not _URL_SCHEME_RE.match(cleaned):
        raise ValueError(f"{field_label} must be a valid http(s) URL, got: {value!r}")
    return cleaned


class NetworkConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_timeout_seconds: float = Field(default=15.0, gt=0.0, le=120.0)
    max_concurrency: int = Field(default=6, ge=1, le=32)
    proxy_url: str | None = Field(default="http://127.0.0.1:7897")
    use_proxy_for_overseas: bool = True
    probe_endpoints: list[str] = Field(min_length=1)
    network_retry_delays_seconds: list[float] = Field(min_length=1)
    probe_timeout_seconds: float = Field(default=5.0, gt=0.0, le=60.0)
    transient_connect_retries: int = Field(default=1, ge=0, le=5)
    transient_retry_delay_seconds: float = Field(default=0.6, ge=0.0, le=10.0)

    @field_validator("proxy_url")
    @classmethod
    def _validate_proxy_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        if not _PROXY_SCHEME_RE.match(cleaned):
            raise ValueError(
                f"proxy_url must start with http://, https://, socks5:// or socks5h://, got: {value!r}"
            )
        return cleaned

    @field_validator("probe_endpoints")
    @classmethod
    def _validate_probe_endpoints(cls, values: list[str]) -> list[str]:
        return [_validate_http_url(v, "probe_endpoint") for v in values]

    @field_validator("network_retry_delays_seconds")
    @classmethod
    def _validate_retry_delays(cls, values: list[float]) -> list[float]:
        for delay in values:
            if delay < 0:
                raise ValueError("network_retry_delays_seconds values must be >= 0.")
        return values


class LLMSettingsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    max_tokens: int = Field(default=8192, ge=128, le=32768)
    request_timeout_seconds: float = Field(default=90.0, gt=0.0, le=300.0)
    max_retries: int = Field(default=2, ge=0, le=10)
    summary_max_chars: int = Field(default=220, ge=50, le=2000)
    batch_triage_threshold: int = Field(default=45, ge=1, le=500)


class StorageConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sqlite_path: Path = Path("data/state.sqlite3")
    archive_dir: Path = Path("data/archives")
    log_dir: Path = Path("data/logs")
    inventory_preview_path: Path = Path("data/inventory_map_preview.json")


class NotificationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email_enabled: bool = True
    send_baseline_email: bool = True
    send_alert_email_on_failure: bool = True
    subject_prefix_map: dict[str, str]

    @field_validator("subject_prefix_map")
    @classmethod
    def _validate_subject_prefix_map(cls, value: dict[str, str]) -> dict[str, str]:
        missing = REQUIRED_SUBJECT_PREFIX_KEYS - set(value.keys())
        if missing:
            raise ValueError(f"subject_prefix_map missing required keys: {sorted(missing)}")
        for key, prefix in value.items():
            if not prefix or not prefix.strip():
                raise ValueError(f"subject_prefix_map[{key!r}] must not be blank.")
        return value


class ScheduleConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default_daily_time: str = "00:00"
    timezone: str = "Asia/Shanghai"

    @field_validator("default_daily_time")
    @classmethod
    def _validate_daily_time(cls, value: str) -> str:
        cleaned = value.strip()
        if not _HHMM_RE.match(cleaned):
            raise ValueError(f"default_daily_time must match HH:MM (24h), got: {value!r}")
        return cleaned

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("timezone must not be empty.")
        return cleaned


class SettingsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    network: NetworkConfig
    llm: LLMSettingsConfig = Field(default_factory=LLMSettingsConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    notification: NotificationConfig
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)


class PlatformRuleConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    name: PlatformName
    aliases: list[str] = Field(min_length=1)

    @field_validator("aliases")
    @classmethod
    def _strip_aliases(cls, values: list[str]) -> list[str]:
        cleaned = [v.strip() for v in values if v and v.strip()]
        if not cleaned:
            raise ValueError("Platform aliases must contain at least one non-empty string.")
        return cleaned


class DimensionRuleConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    name: StrategyDimension
    description: str = Field(min_length=1)
    keywords: list[str] = Field(min_length=1)

    @field_validator("keywords")
    @classmethod
    def _strip_keywords(cls, values: list[str]) -> list[str]:
        cleaned = [v.strip() for v in values if v and v.strip()]
        if not cleaned:
            raise ValueError("Dimension keywords must contain at least one non-empty string.")
        return cleaned


class AmbiguousBrandRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    term: str = Field(min_length=1)
    required_context_terms: list[str] = Field(min_length=1)
    mapped_platform: PlatformName | None = None


class PreFilterRulesConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    direct_pass_crossborder_terms: list[str] = Field(min_length=1)
    crossborder_anchors: list[str] = Field(min_length=1)
    ecommerce_strategy_terms: list[str] = Field(min_length=1)
    general_media_extra_terms: list[str] = Field(default_factory=list)
    domestic_ecommerce_exclusions: list[str] = Field(default_factory=list)
    non_ecommerce_chuhai_exclusions: list[str] = Field(default_factory=list)
    entertainment_blacklist_terms: list[str] = Field(default_factory=list)
    ignored_source_prefixes: list[str] = Field(default_factory=list)
    ambiguous_brand_rules: list[AmbiguousBrandRule] = Field(default_factory=list)
    l3_downgrade_url_patterns: list[str] = Field(default_factory=list)
    l3_downgrade_text_cues: list[str] = Field(default_factory=list)
    out_of_scope_platform_terms: list[str] = Field(default_factory=list)


class ConfidenceRulesConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_severity_by_confidence: dict[ConfidenceTier, SeverityLevel]

    @model_validator(mode="after")
    def _validate_confidence_ceiling(self) -> ConfidenceRulesConfig:
        missing = set(ConfidenceTier) - set(self.max_severity_by_confidence.keys())
        if missing:
            raise ValueError(
                f"max_severity_by_confidence missing tiers: {[m.value for m in missing]}"
            )
        if self.max_severity_by_confidence[ConfidenceTier.L3_RUMOR] == SeverityLevel.P0:
            raise ValueError("L3_自媒体传闻 must never be allowed to reach P0 severity.")
        return self


class TaxonomyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    platforms: list[PlatformRuleConfig] = Field(min_length=1)
    dimensions: list[DimensionRuleConfig] = Field(min_length=1)
    prefilter_rules: PreFilterRulesConfig
    boilerplate_release_note_patterns: list[str] = Field(min_length=1)
    confidence_rules: ConfidenceRulesConfig

    @field_validator("boilerplate_release_note_patterns")
    @classmethod
    def _validate_regex_patterns(cls, patterns: list[str]) -> list[str]:
        for pat in patterns:
            try:
                re.compile(pat)
            except re.error as exc:
                raise ValueError(f"Invalid boilerplate regex pattern {pat!r}: {exc}") from exc
        return patterns

    @model_validator(mode="after")
    def _validate_completeness(self) -> TaxonomyConfig:
        platform_ids = [p.id for p in self.platforms]
        if len(platform_ids) != len(set(platform_ids)):
            raise ValueError("Duplicate platform id detected in taxonomy.yaml.")
        platform_names = [p.name for p in self.platforms]
        if len(platform_names) != len(set(platform_names)):
            raise ValueError("Duplicate platform name detected in taxonomy.yaml.")
        missing_platforms = set(PlatformName) - set(platform_names)
        if missing_platforms:
            raise ValueError(
                f"taxonomy.yaml missing required platforms: {[p.value for p in missing_platforms]}"
            )

        dimension_ids = [d.id for d in self.dimensions]
        if len(dimension_ids) != len(set(dimension_ids)):
            raise ValueError("Duplicate dimension id detected in taxonomy.yaml.")
        dimension_names = [d.name for d in self.dimensions]
        if len(dimension_names) != len(set(dimension_names)):
            raise ValueError("Duplicate dimension name detected in taxonomy.yaml.")
        missing_dimensions = set(StrategyDimension) - set(dimension_names)
        if missing_dimensions:
            raise ValueError(
                f"taxonomy.yaml missing required dimensions: {[d.value for d in missing_dimensions]}"
            )
        return self


class SourceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    layer: SourceLayer
    confidence_tier: ConfidenceTier
    parser_type: ParserType
    url: str
    native_cn_direct: bool = True
    enabled: bool = True
    pre_filter_mode: PreFilterMode = PreFilterMode.NONE
    platform: PlatformName | None = None
    notes: str = ""

    @field_validator("id")
    @classmethod
    def _validate_source_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not _SOURCE_ID_RE.match(cleaned):
            raise ValueError(
                f"Source id must match ^[a-z0-9_]+$, got: {value!r}"
            )
        return cleaned

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        return _validate_http_url(value, "Source url")

    @model_validator(mode="after")
    def _validate_layer_constraints(self) -> SourceConfig:
        if self.layer == SourceLayer.L3:
            if self.parser_type != ParserType.ITUNES_JSON:
                raise ValueError(f"L3 source {self.id!r} must use parser_type='itunes_json'.")
            if self.platform is None:
                raise ValueError(f"L3 source {self.id!r} must specify a valid target platform.")
            if self.pre_filter_mode != PreFilterMode.NOT_APPLICABLE:
                raise ValueError(
                    f"L3 source {self.id!r} must set pre_filter_mode='not_applicable'."
                )
        else:
            if self.parser_type == ParserType.ITUNES_JSON:
                raise ValueError(
                    f"Non-L3 source {self.id!r} cannot use parser_type='itunes_json'."
                )
            if self.pre_filter_mode == PreFilterMode.NOT_APPLICABLE:
                raise ValueError(
                    f"News/official source {self.id!r} must use an active pre_filter_mode, not 'not_applicable'."
                )
        return self


class SourcesConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sources: list[SourceConfig] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_sources_integrity(self) -> SourcesConfig:
        ids = [s.id for s in self.sources]
        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate source id detected in sources.yaml.")

        enabled = [s for s in self.sources if s.enabled]
        if not enabled:
            raise ValueError("At least one source must be enabled in sources.yaml.")

        has_cn_fallback = any(
            s.layer == SourceLayer.L1 and s.native_cn_direct for s in enabled
        )
        if not has_cn_fallback:
            raise ValueError(
                "At least one enabled L1 source with native_cn_direct=true is required as fallback."
            )
        return self

    @property
    def enabled_sources(self) -> list[SourceConfig]:
        return [s for s in self.sources if s.enabled]

    def sources_by_layer(self, layer: SourceLayer, *, enabled_only: bool = True) -> list[SourceConfig]:
        pool = self.enabled_sources if enabled_only else self.sources
        return [s for s in pool if s.layer == layer]


class WhitelistRootConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    label: str = Field(min_length=1)
    path: str = Field(min_length=1)
    max_depth: int = Field(default=4, ge=1, le=12)

    @field_validator("path")
    @classmethod
    def _reject_secret_root_path(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Whitelist root path must not be empty.")
        if is_forbidden_secret_path(cleaned):
            raise ValueError(
                f"Whitelist root path violates hard security denylist: {value!r}"
            )
        return cleaned

    def resolved_path(self) -> Path:
        return Path(self.path)


class InventoryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    whitelist_roots: list[WhitelistRootConfig] = Field(default_factory=list)
    exclude_keywords: list[str] = Field(default_factory=list)
    exclude_dir_names: list[str] = Field(default_factory=list)
    markdown_max_lines: int = Field(default=300, ge=10, le=2000)
    markdown_max_headings: int = Field(default=8, ge=1, le=50)
    txt_max_lines: int = Field(default=50, ge=5, le=500)
    txt_max_headings: int = Field(default=8, ge=1, le=50)
    txt_max_line_chars: int = Field(default=60, ge=10, le=200)
    max_context_items_for_llm: int = Field(default=15, ge=1, le=100)

    @model_validator(mode="after")
    def _validate_roots(self) -> InventoryConfig:
        ids = [r.id for r in self.whitelist_roots]
        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate whitelist root id detected in inventory.yaml.")
        if self.enabled and not self.whitelist_roots:
            raise ValueError("inventory.yaml has enabled=true but whitelist_roots is empty.")
        return self


def _clean_optional_env_str(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned if cleaned else None


def _is_placeholder_secret(value: str | None) -> bool:
    if not value:
        return True
    lowered = value.strip().lower()
    return any(
        marker in lowered
        for marker in ("replace-with-your", "your_account", "your_recipient", "changeme")
    )


class EnvSecretsConfig(BaseModel):
    """Runtime environment settings and masked credentials (never serialized plainly)."""

    model_config = ConfigDict(extra="forbid")

    llm_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    llm_model: str = "qwen3.8-flash"
    llm_light_model: str = "qwen3.8-flash"
    llm_api_key: SecretStr | None = None

    smtp_host: str = "smtp.163.com"
    smtp_port: int = Field(default=465, ge=1, le=65535)
    smtp_user: str | None = None
    smtp_auth_code: SecretStr | None = None
    mail_to: list[str] = Field(default_factory=list)

    proxy_url_override: str | None = None

    @field_validator("llm_base_url")
    @classmethod
    def _validate_llm_base_url(cls, value: str) -> str:
        return _validate_http_url(value, "LLM_BASE_URL")

    @field_validator("llm_model", "llm_light_model", "smtp_host")
    @classmethod
    def _validate_non_empty_str(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Value must not be empty.")
        return cleaned

    @field_validator("smtp_user")
    @classmethod
    def _validate_smtp_user(cls, value: str | None) -> str | None:
        cleaned = _clean_optional_env_str(value)
        if cleaned is None:
            return None
        if not _EMAIL_RE.match(cleaned):
            raise ValueError(f"SMTP_USER must be a valid email address, got: {value!r}")
        return cleaned

    @field_validator("mail_to")
    @classmethod
    def _validate_mail_to(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        for addr in values:
            item = addr.strip()
            if not item:
                continue
            if not _EMAIL_RE.match(item):
                raise ValueError(f"Invalid email address in MAIL_TO: {addr!r}")
            cleaned.append(item)
        return cleaned

    @field_validator("proxy_url_override")
    @classmethod
    def _validate_proxy_override(cls, value: str | None) -> str | None:
        cleaned = _clean_optional_env_str(value)
        if cleaned is None:
            return None
        if not _PROXY_SCHEME_RE.match(cleaned):
            raise ValueError(
                f"STRATEGY_MONITOR_PROXY_URL must be a valid proxy URL, got: {value!r}"
            )
        return cleaned

    @classmethod
    def from_mapping(cls, env_map: Mapping[str, str | None]) -> EnvSecretsConfig:
        raw_port = _clean_optional_env_str(env_map.get("SMTP_PORT"))
        smtp_port: Any = 465 if raw_port is None else raw_port

        raw_mail_to = _clean_optional_env_str(env_map.get("MAIL_TO"))
        mail_to_list = (
            [part.strip() for part in re.split(r"[,;]", raw_mail_to) if part.strip()]
            if raw_mail_to
            else []
        )

        raw_llm_key = _clean_optional_env_str(env_map.get("LLM_API_KEY"))
        raw_smtp_auth = _clean_optional_env_str(env_map.get("SMTP_AUTH_CODE"))

        return cls(
            llm_base_url=_clean_optional_env_str(env_map.get("LLM_BASE_URL"))
            or "https://dashscope.aliyuncs.com/compatible-mode/v1",
            llm_model=_clean_optional_env_str(env_map.get("LLM_MODEL")) or "qwen3.8-flash",
            llm_light_model=_clean_optional_env_str(env_map.get("LLM_LIGHT_MODEL"))
            or "qwen3.8-flash",
            llm_api_key=SecretStr(raw_llm_key) if raw_llm_key else None,
            smtp_host=_clean_optional_env_str(env_map.get("SMTP_HOST")) or "smtp.163.com",
            smtp_port=smtp_port,
            smtp_user=_clean_optional_env_str(env_map.get("SMTP_USER")),
            smtp_auth_code=SecretStr(raw_smtp_auth) if raw_smtp_auth else None,
            mail_to=mail_to_list,
            proxy_url_override=_clean_optional_env_str(
                env_map.get("STRATEGY_MONITOR_PROXY_URL")
            ),
        )

    def has_llm_credentials(self) -> bool:
        if self.llm_api_key is None:
            return False
        return not _is_placeholder_secret(self.llm_api_key.get_secret_value())

    def has_smtp_credentials(self) -> bool:
        if not self.smtp_user or self.smtp_auth_code is None or not self.mail_to:
            return False
        if _is_placeholder_secret(self.smtp_user):
            return False
        if _is_placeholder_secret(self.smtp_auth_code.get_secret_value()):
            return False
        if any(_is_placeholder_secret(addr) for addr in self.mail_to):
            return False
        return True

    def require_llm_credentials(self) -> None:
        if not self.has_llm_credentials():
            raise ConfigValidationError(
                "Missing or placeholder LLM_API_KEY; configure a real key in local .env before calling LLM API."
            )

    def require_smtp_credentials(self) -> None:
        if not self.has_smtp_credentials():
            raise ConfigValidationError(
                "Missing or placeholder SMTP credentials (SMTP_USER / SMTP_AUTH_CODE / MAIL_TO) in local .env."
            )


class AppConfig(BaseModel):
    """Top-level aggregated application configuration."""

    settings: SettingsConfig
    taxonomy: TaxonomyConfig
    sources: SourcesConfig
    inventory: InventoryConfig
    env: EnvSecretsConfig

    @property
    def effective_proxy_url(self) -> str | None:
        return self.env.proxy_url_override or self.settings.network.proxy_url


def load_yaml_file(path: Path) -> dict[str, Any]:
    """Load a UTF-8 YAML mapping file with clear error diagnostics."""
    if not path.exists():
        raise ConfigLoadError(f"Configuration file not found: {path}")
    try:
        raw_text = path.read_text(encoding="utf-8")
        data = yaml.safe_load(raw_text)
    except OSError as exc:
        raise ConfigLoadError(f"Failed to read configuration file {path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ConfigLoadError(f"Invalid YAML syntax in {path}: {exc}") from exc

    if not isinstance(data, dict):
        raise ConfigValidationError(
            f"Configuration file {path} must define a YAML mapping at root, got {type(data).__name__}."
        )
    return data


def load_app_config(
    config_dir: Path = Path("config"),
    *,
    env: Mapping[str, str | None] | None = None,
    load_dotenv_file: bool = False,
    dotenv_path: Path | None = None,
) -> AppConfig:
    """Load and validate all YAML configs and runtime environment variables.

    By default ``load_dotenv_file=False`` so automated tests and offline tools never
    read a developer's local ``.env`` file unless explicitly requested by the CLI runtime.
    """
    merged_env: dict[str, str | None] = {}
    if load_dotenv_file:
        target_dotenv = dotenv_path or Path(".env")
        if target_dotenv.exists():
            merged_env.update(dotenv_values(target_dotenv, encoding="utf-8"))

    if env is not None:
        merged_env.update(env)
    else:
        merged_env.update(os.environ)

    settings_raw = load_yaml_file(config_dir / "settings.yaml")
    taxonomy_raw = load_yaml_file(config_dir / "taxonomy.yaml")
    sources_raw = load_yaml_file(config_dir / "sources.yaml")
    inventory_raw = load_yaml_file(config_dir / "inventory.yaml")

    try:
        settings_cfg = SettingsConfig.model_validate(settings_raw)
        taxonomy_cfg = TaxonomyConfig.model_validate(taxonomy_raw)
        sources_cfg = SourcesConfig.model_validate(sources_raw)
        inventory_cfg = InventoryConfig.model_validate(inventory_raw)
        env_cfg = EnvSecretsConfig.from_mapping(merged_env)
    except ValidationError as exc:
        raise ConfigValidationError(f"Configuration validation failed:\n{exc}") from exc

    return AppConfig(
        settings=settings_cfg,
        taxonomy=taxonomy_cfg,
        sources=sources_cfg,
        inventory=inventory_cfg,
        env=env_cfg,
    )
