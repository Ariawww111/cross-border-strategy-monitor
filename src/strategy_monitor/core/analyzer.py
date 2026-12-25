"""OpenAI-compatible platform strategy analyzer (default qwen3.8-flash) & hard rule guards."""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import re
from typing import Any, Protocol, runtime_checkable

from openai import AsyncOpenAI, BadRequestError
from pydantic import ValidationError

from strategy_monitor.config import AppConfig, TaxonomyConfig
from strategy_monitor.core.diff_engine import canonicalize_url
from strategy_monitor.models import (
    AppDiffItem,
    BriefReport,
    ConfidenceTier,
    DiffBundle,
    InventoryContext,
    PlatformName,
    RadarRow,
    RawItem,
    SeverityLevel,
    SourceFetchStatus,
    SourceHealthRecord,
    SourceReference,
    StrategyDimension,
    StrategyEventCard,
    cap_severity_by_confidence,
)

logger = logging.getLogger(__name__)

_CODE_FENCE_JSON_RE = re.compile(r"```(?:json)?\s*(\{.*\})\s*```", re.DOTALL | re.IGNORECASE)
_THINK_TAG_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_TOKEN_OVERLAP_RE = re.compile(r"[a-zA-Z0-9]{2,}|[\u4e00-\u9fff]{2,}")


class AnalyzerError(RuntimeError):
    """Base error raised when LLM strategy analysis fails."""


class AnalyzerValidationError(AnalyzerError):
    """Raised when LLM output violates required JSON schema or platform-3-questions rules."""


@runtime_checkable
class LLMChatClient(Protocol):
    """Protocol for async OpenAI-compatible JSON completion clients."""

    async def complete_json(
        self,
        *,
        model: str,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        max_tokens: int,
    ) -> str:
        """Execute a chat completion and return raw JSON text."""


class OpenAICompatibleChatClient:
    """Thin wrapper over official ``openai.AsyncOpenAI`` (zero vendor lock-in)."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        timeout_seconds: float = 90.0,
        max_retries: int = 2,
    ) -> None:
        self._base_url = base_url
        self._client = AsyncOpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=timeout_seconds,
            max_retries=max_retries,
        )

    async def complete_json(
        self,
        *,
        model: str,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        max_tokens: int,
    ) -> str:
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        extra_kwargs: dict[str, Any] = {}
        if "dashscope" in self._base_url.lower() and "qwen3" in model.lower():
            extra_kwargs["extra_body"] = {"enable_thinking": False}

        try:
            resp = await self._client.chat.completions.create(
                model=model,
                messages=messages,  # type: ignore[arg-type]
                temperature=temperature,
                max_tokens=max_tokens,
                response_format={"type": "json_object"},
                **extra_kwargs,
            )
        except BadRequestError:
            # Fallback if endpoint rejects response_format or extra_body parameters
            resp = await self._client.chat.completions.create(
                model=model,
                messages=messages,  # type: ignore[arg-type]
                temperature=temperature,
                max_tokens=max_tokens,
            )

        choice = resp.choices[0] if resp.choices else None
        finish_reason = getattr(choice, "finish_reason", None) if choice else None
        if finish_reason == "length":
            logger.warning(
                "Model %r completion hit max_tokens=%d (finish_reason='length'); JSON output may be truncated.",
                model,
                max_tokens,
            )

        content = choice.message.content if choice else None
        if not content or not content.strip():
            raise AnalyzerValidationError(f"Model {model!r} returned empty completion content.")
        return content.strip()


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """Parse JSON object from LLM text, tolerating <think> blocks and Markdown ```json fences."""
    cleaned = _THINK_TAG_RE.sub("", raw_text).strip()
    fence_match = _CODE_FENCE_JSON_RE.search(cleaned)
    if fence_match:
        cleaned = fence_match.group(1).strip()
    else:
        first_brace = cleaned.find("{")
        last_brace = cleaned.rfind("}")
        if first_brace != -1 and last_brace > first_brace:
            cleaned = cleaned[first_brace : last_brace + 1]

    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        try:
            parsed = json.loads(cleaned, strict=False)
        except json.JSONDecodeError:
            raise AnalyzerValidationError(f"Failed to decode LLM output as JSON: {exc}") from exc

    if not isinstance(parsed, dict):
        raise AnalyzerValidationError(
            f"Expected JSON object at root of LLM response, got {type(parsed).__name__}."
        )
    return parsed


@dataclass(frozen=True)
class SignalPoolEntry:
    """Verified input signal registered in the current run's anti-hallucination pool."""

    ref_id: str
    title: str
    url: str
    canonical_url: str
    source_name: str
    confidence_tier: ConfidenceTier
    platforms: tuple[PlatformName, ...]
    prompt_line: str

    def to_source_reference(self) -> SourceReference:
        return SourceReference(
            title=self.title,
            url=self.url,
            source_name=self.source_name,
            confidence_tier=self.confidence_tier,
        )


class SignalPool:
    """Lookup index of authentic signals fed into the LLM during a single run."""

    def __init__(self, entries: list[SignalPoolEntry]) -> None:
        self.entries = entries
        self.by_ref_id: dict[str, SignalPoolEntry] = {}
        self.by_raw_url: dict[str, SignalPoolEntry] = {}
        self.by_canonical_url: dict[str, SignalPoolEntry] = {}

        for entry in entries:
            self.by_ref_id[entry.ref_id.upper()] = entry
            self.by_raw_url[entry.url.strip()] = entry
            if entry.canonical_url:
                self.by_canonical_url.setdefault(entry.canonical_url, entry)

    @property
    def max_pool_confidence(self) -> ConfidenceTier:
        if not self.entries:
            return ConfidenceTier.L3_RUMOR
        return ConfidenceTier.highest(e.confidence_tier for e in self.entries)

    def resolve_url(self, candidate_url: str) -> SignalPoolEntry | None:
        raw = candidate_url.strip()
        if not raw:
            return None
        if raw in self.by_raw_url:
            return self.by_raw_url[raw]
        canon = canonicalize_url(raw)
        if canon and canon in self.by_canonical_url:
            return self.by_canonical_url[canon]
        return None


def build_signal_pool(
    articles: list[RawItem],
    substantive_apps: list[AppDiffItem],
    *,
    summary_max_chars: int = 220,
) -> SignalPool:
    """Build verified signal pool with truncated summaries (token budget gate)."""
    entries: list[SignalPoolEntry] = []

    for idx, art in enumerate(articles, start=1):
        ref_id = f"A{idx:03d}"
        canon = art.canonical_url or canonicalize_url(art.url)
        pub_str = (
            art.published_at.strftime("%Y-%m-%d %H:%M UTC")
            if art.published_at is not None
            else f"首次抓取 {art.fetched_at.strftime('%Y-%m-%d %H:%M UTC')}"
        )
        short_summary = " ".join(art.summary.split())[:summary_max_chars]
        plats_str = ",".join(p.value for p in art.matched_platforms) or "待识别"
        prompt_line = (
            f"[{ref_id}] 标题: {art.title} | 信源: {art.source_name} | "
            f"置信度: {art.confidence_tier.value} | 时间: {pub_str} | "
            f"预标平台: {plats_str} | 摘要: {short_summary} | URL: {art.url}"
        )
        entries.append(
            SignalPoolEntry(
                ref_id=ref_id,
                title=art.title,
                url=art.url,
                canonical_url=canon,
                source_name=art.source_name,
                confidence_tier=art.confidence_tier,
                platforms=tuple(art.matched_platforms),
                prompt_line=prompt_line,
            )
        )

    for idx, app_diff in enumerate(substantive_apps, start=1):
        ref_id = f"APP{idx:02d}"
        cur = app_diff.current
        prev = app_diff.previous
        url = cur.track_view_url or f"https://itunes.apple.com/lookup?id={cur.track_id}"
        canon = canonicalize_url(url)
        prev_desc = (
            f"{prev.track_name} v{prev.version}" if prev is not None else "首次记录"
        )
        cur_desc = f"{cur.track_name} v{cur.version}"
        short_notes = " ".join(cur.release_notes.split())[:summary_max_chars]
        title = f"{app_diff.platform.value} App 实装变更: {cur_desc}"
        prompt_line = (
            f"[{ref_id}] 平台: {app_diff.platform.value} | App信源: {app_diff.source_name} | "
            f"置信度: {ConfidenceTier.L1_OFFICIAL.value} | 变更字段: {','.join(app_diff.changed_fields)} | "
            f"对比: {prev_desc} -> {cur_desc} | 更新说明: {short_notes} | URL: {url}"
        )
        entries.append(
            SignalPoolEntry(
                ref_id=ref_id,
                title=title,
                url=url,
                canonical_url=canon,
                source_name=app_diff.source_name,
                confidence_tier=ConfidenceTier.L1_OFFICIAL,
                platforms=(app_diff.platform,),
                prompt_line=prompt_line,
            )
        )

    return SignalPool(entries)


def format_source_health_summary(source_health: list[SourceHealthRecord]) -> str:
    """Build human-readable source health disclosure footer (TDD Section 7.4)."""
    if not source_health:
        return "本次运行未记录信源采集状态。"
    total = len(source_health)
    ok_count = sum(1 for h in source_health if h.status == SourceFetchStatus.OK)
    degraded_count = sum(1 for h in source_health if h.status == SourceFetchStatus.DEGRADED)
    failed_count = sum(1 for h in source_health if h.status == SourceFetchStatus.FAILED)

    if ok_count == total:
        return f"今日成功采集 {ok_count}/{total} 个信源，全链路健康。"

    parts = [f"今日成功采集 {ok_count}/{total} 个信源"]
    if degraded_count:
        parts.append(f"{degraded_count} 个海外增强源自动降级跳过")
    if failed_count:
        parts.append(f"{failed_count} 个直连源抓取异常")
    return "，".join(parts) + "。"


def format_default_app_updates_summary(bundle: DiffBundle) -> str:
    """Build Section 4 App release summary including folded routine bugfix bumps."""
    sub_diffs = bundle.substantive_app_diffs
    routine_diffs = bundle.routine_app_diffs

    if not sub_diffs and not routine_diffs:
        total_apps = len(bundle.app_diffs)
        if total_apps:
            return f"今日监测的 {total_apps} 个核心 App 均无实质版本或商店标题变更。"
        return "今日无 App 版本变更记录。"

    segments: list[str] = []
    if sub_diffs:
        sub_labels = [
            f"{d.source_name} ({d.current.track_name} v{d.current.version}，变更: {','.join(d.changed_fields)})"
            for d in sub_diffs
        ]
        segments.append("实质策略更新：" + "；".join(sub_labels))
    if routine_diffs:
        folded = [
            f"{d.source_name} (v{d.previous.version}→v{d.current.version})"
            if d.previous is not None
            else f"{d.source_name} (v{d.current.version})"
            for d in routine_diffs
        ]
        segments.append("常规修复折叠：" + "、".join(folded))
    return "。".join(segments) + "。"


class TaxonomyNormalizer:
    """Resilient mapper normalizing LLM enum labels back to strict Pydantic enums."""

    def __init__(self, taxonomy: TaxonomyConfig) -> None:
        self._platform_map: dict[str, PlatformName] = {}
        for p in PlatformName:
            self._platform_map[p.value.lower()] = p
        for p_cfg in taxonomy.platforms:
            self._platform_map[p_cfg.id.lower()] = p_cfg.name
            for alias in p_cfg.aliases:
                self._platform_map[alias.lower()] = p_cfg.name

        self._dimension_map: dict[str, StrategyDimension] = {}
        for d in StrategyDimension:
            self._dimension_map[d.value.lower()] = d
        for d_cfg in taxonomy.dimensions:
            self._dimension_map[d_cfg.id.lower()] = d_cfg.name
            self._dimension_map[d_cfg.name.value.lower()] = d_cfg.name

    def parse_platform(self, raw: Any) -> PlatformName | None:
        if isinstance(raw, PlatformName):
            return raw
        if not isinstance(raw, str) or not raw.strip():
            return None
        key = raw.strip().lower()
        if key in self._platform_map:
            return self._platform_map[key]
        for alias_key, plat in self._platform_map.items():
            if alias_key in key:
                return plat
        return None

    def parse_dimension(self, raw: Any) -> StrategyDimension | None:
        if isinstance(raw, StrategyDimension):
            return raw
        if not isinstance(raw, str) or not raw.strip():
            return None
        key = raw.strip().lower()
        if key in self._dimension_map:
            return self._dimension_map[key]
        for dim in StrategyDimension:
            if dim.value.lower() in key:
                return dim
        return None

    @staticmethod
    def parse_severity(raw: Any) -> SeverityLevel:
        if isinstance(raw, SeverityLevel):
            return raw
        text = str(raw or "").strip().upper()
        if text.startswith("P0"):
            return SeverityLevel.P0
        if text.startswith("P1"):
            return SeverityLevel.P1
        return SeverityLevel.ROUTINE

    @staticmethod
    def parse_confidence(raw: Any) -> ConfidenceTier:
        if isinstance(raw, ConfidenceTier):
            return raw
        text = str(raw or "").strip().upper()
        if text.startswith("L1"):
            return ConfidenceTier.L1_OFFICIAL
        if text.startswith("L2"):
            return ConfidenceTier.L2_AUTHORITATIVE
        return ConfidenceTier.L3_RUMOR


def _find_fallback_pool_entries(
    event_title: str,
    platforms: list[PlatformName],
    pool: SignalPool,
) -> list[SignalPoolEntry]:
    """Bind best-matching authentic signal from input pool when LLM fabricated/omitted URLs."""
    if not pool.entries:
        return []

    title_tokens = {t.lower() for t in _TOKEN_OVERLAP_RE.findall(event_title) if len(t) >= 2}
    target_plats = set(platforms)

    best_score = -1
    best_entry: SignalPoolEntry | None = None
    for entry in pool.entries:
        score = 0
        if target_plats and (target_plats & set(entry.platforms)):
            score += 5
        entry_tokens = {
            t.lower() for t in _TOKEN_OVERLAP_RE.findall(entry.title) if len(t) >= 2
        }
        score += len(title_tokens & entry_tokens) * 2
        if score > best_score:
            best_score = score
            best_entry = entry

    return [best_entry] if best_entry is not None else [pool.entries[0]]


@dataclass(frozen=True)
class CardValidationFailure:
    """Details of a single key_events card that failed rule-guard validation."""

    index: int
    event_title: str
    reason: str


@dataclass(frozen=True)
class GuardedBriefResult:
    """Result of applying rule guards, retaining any dropped/invalid card diagnostics."""

    report: BriefReport
    dropped_cards: tuple[CardValidationFailure, ...] = ()


def _compile_word_pattern(term: str) -> re.Pattern[str]:
    cleaned = term.strip()
    starts_ascii = cleaned[0].isascii() and cleaned[0].isalnum()
    ends_ascii = cleaned[-1].isascii() and cleaned[-1].isalnum()
    prefix = r"(?<![a-z0-9])" if starts_ascii else ""
    suffix = r"(?![a-z0-9])" if ends_ascii else ""
    return re.compile(f"{prefix}{re.escape(cleaned)}{suffix}", re.IGNORECASE)


def _check_platform_text_consistency(
    event_title: str,
    summary: str,
    claimed_platforms: list[PlatformName],
    matched_entries: list[SignalPoolEntry],
    taxonomy: TaxonomyConfig,
) -> str | None:
    """Guardrail 4: Reject cards whose text targets out-of-scope platforms (e.g. Amazon)
    while none of the claimed 5 platforms actually appear in card text or bound source titles.
    """
    oos_terms = taxonomy.prefilter_rules.out_of_scope_platform_terms
    if not oos_terms:
        return None

    card_text = f"{event_title} {summary}".strip()
    source_titles = " ".join(e.title for e in matched_entries)
    full_text = f"{card_text} {source_titles}".strip()

    # Check if any claimed target platform (or its configured alias) appears in card or source title
    claimed_set = set(claimed_platforms)
    for p_cfg in taxonomy.platforms:
        if p_cfg.name not in claimed_set:
            continue
        for alias in [p_cfg.name.value, *p_cfg.aliases]:
            if _compile_word_pattern(alias).search(full_text):
                return None

    # No claimed 5-platform appears; check if an out-of-scope platform is the actual subject
    oos_hits = [t for t in oos_terms if _compile_word_pattern(t).search(card_text)]
    if oos_hits:
        return (
            f"Scope out: card text mentions out-of-scope platform(s) {oos_hits} "
            f"without mentioning claimed platform(s) {[p.value for p in claimed_platforms]}."
        )
    return None


def _guard_single_event_card(
    idx: int,
    item: Any,
    *,
    pool: SignalPool,
    normalizer: TaxonomyNormalizer,
    max_sev_map: dict[ConfidenceTier, SeverityLevel],
    taxonomy: TaxonomyConfig | None = None,
) -> StrategyEventCard:
    """Validate and rule-guard a single ``key_events`` item into a ``StrategyEventCard``."""
    if not isinstance(item, dict):
        raise AnalyzerValidationError(f"key_events[{idx}] must be an object.")

    event_title = str(item.get("event_title") or "").strip()
    if not event_title:
        raise AnalyzerValidationError(f"key_events[{idx}] missing non-empty event_title.")

    raw_plats = item.get("platforms") or []
    platforms: list[PlatformName] = []
    for rp in raw_plats if isinstance(raw_plats, list) else [raw_plats]:
        parsed_p = normalizer.parse_platform(rp)
        if parsed_p is not None and parsed_p not in platforms:
            platforms.append(parsed_p)

    raw_dims = item.get("dimensions") or []
    dimensions: list[StrategyDimension] = []
    for rd in raw_dims if isinstance(raw_dims, list) else [raw_dims]:
        parsed_d = normalizer.parse_dimension(rd)
        if parsed_d is not None and parsed_d not in dimensions:
            dimensions.append(parsed_d)
    if not dimensions:
        raise AnalyzerValidationError(
            f"key_events[{idx}] ({event_title!r}) did not map to any valid StrategyDimension."
        )

    # Resolve authentic input references (by ref_id and URL) & strip hallucinations
    matched_entries: list[SignalPoolEntry] = []
    seen_canon: set[str] = set()

    def _register_entry(entry: SignalPoolEntry) -> None:
        key = entry.canonical_url or entry.url
        if key not in seen_canon:
            seen_canon.add(key)
            matched_entries.append(entry)

    raw_source_ids = item.get("source_ids") or []
    if isinstance(raw_source_ids, list):
        for sid in raw_source_ids:
            sid_key = str(sid or "").strip().upper()
            if sid_key in pool.by_ref_id:
                _register_entry(pool.by_ref_id[sid_key])

    raw_refs = item.get("references") or []
    if isinstance(raw_refs, list):
        for r_obj in raw_refs:
            cand_url = (
                str(r_obj.get("url") or "").strip()
                if isinstance(r_obj, dict)
                else str(r_obj or "").strip()
            )
            if not cand_url:
                continue
            resolved = pool.resolve_url(cand_url)
            if resolved is not None:
                _register_entry(resolved)
            else:
                logger.warning(
                    "[RULE-GUARD] Stripped hallucinated URL not in input pool: %s (event=%r)",
                    cand_url,
                    event_title,
                )

    raw_urls = item.get("urls") or []
    if isinstance(raw_urls, list):
        for cand_url in raw_urls:
            url_str = str(cand_url or "").strip()
            if not url_str:
                continue
            resolved = pool.resolve_url(url_str)
            if resolved is not None:
                _register_entry(resolved)
            else:
                logger.warning(
                    "[RULE-GUARD] Stripped hallucinated URL not in input pool: %s (event=%r)",
                    url_str,
                    event_title,
                )

    if not matched_entries and pool.entries:
        fallback_entries = _find_fallback_pool_entries(event_title, platforms, pool)
        for fb in fallback_entries:
            _register_entry(fb)
        logger.info(
            "[RULE-GUARD] Applied fallback source binding -> %s for event=%r",
            [e.ref_id for e in matched_entries],
            event_title,
        )

    # Fill missing platform from bound input entries if LLM omitted or miswrote it
    if not platforms:
        for me in matched_entries:
            for p in me.platforms:
                if p not in platforms:
                    platforms.append(p)
    if not platforms:
        raise AnalyzerValidationError(
            f"key_events[{idx}] ({event_title!r}) did not map to any valid PlatformName."
        )

    # Guardrail 4: Text-entity <-> platform-field consistency check (blocks scope_out leakage)
    if taxonomy is not None:
        scope_err = _check_platform_text_consistency(
            event_title,
            str(item.get("summary") or ""),
            platforms,
            matched_entries,
            taxonomy,
        )
        if scope_err is not None:
            raise AnalyzerValidationError(
                f"key_events[{idx}] ({event_title!r}) failed platform consistency guard: {scope_err}"
            )

    # Guardrail 1: Code-computed max(L1 > L2 > L3) confidence from bound authentic sources
    if matched_entries:
        effective_conf = ConfidenceTier.highest(e.confidence_tier for e in matched_entries)
    else:
        effective_conf = normalizer.parse_confidence(item.get("confidence_tier"))

    # Guardrail 2: L3 rumor strictly capped at P1 (needs_verification=True)
    raw_sev = normalizer.parse_severity(item.get("severity"))
    effective_sev, was_downgraded = cap_severity_by_confidence(
        raw_sev, effective_conf, max_sev_map
    )
    if was_downgraded:
        logger.info(
            "[RULE-GUARD] Downgraded L3 rumor severity %s -> %s for event=%r",
            raw_sev.value,
            effective_sev.value,
            event_title,
        )

    needs_verif = (
        bool(item.get("needs_verification", False))
        or was_downgraded
        or (effective_conf == ConfidenceTier.L3_RUMOR and effective_sev == SeverityLevel.P1)
    )

    # Guardrail 3: Mandatory non-empty 3 platform questions validated via StrategyEventCard
    try:
        return StrategyEventCard(
            event_title=event_title,
            platforms=platforms,
            dimensions=dimensions,
            severity=effective_sev,
            confidence_tier=effective_conf,
            needs_verification=needs_verif,
            summary=str(item.get("summary") or ""),
            platform_intent=str(item.get("platform_intent") or ""),
            ecosystem_impact=str(item.get("ecosystem_impact") or ""),
            strategy_implications=str(item.get("strategy_implications") or ""),
            references=[e.to_source_reference() for e in matched_entries],
        )
    except ValidationError as exc:
        raise AnalyzerValidationError(
            f"key_events[{idx}] ({event_title!r}) failed '平台策略运营三问' validation: {exc}"
        ) from exc


def _apply_rule_guards_detailed(
    raw_payload: dict[str, Any],
    *,
    pool: SignalPool,
    taxonomy: TaxonomyConfig,
    bundle: DiffBundle,
    inventory_ctx: InventoryContext,
    report_date: str,
    run_id: str,
) -> GuardedBriefResult:
    """Apply all hard rule guards and collect any per-card validation failures without aborting."""
    normalizer = TaxonomyNormalizer(taxonomy)
    max_sev_map = taxonomy.confidence_rules.max_severity_by_confidence

    raw_events = raw_payload.get("key_events")
    if raw_events is None:
        raw_events = []
    if not isinstance(raw_events, list):
        raise AnalyzerValidationError("LLM field 'key_events' must be a JSON array.")

    guarded_events: list[StrategyEventCard] = []
    event_lookup_by_title: dict[str, StrategyEventCard] = {}
    dropped_cards: list[CardValidationFailure] = []
    dropped_titles: set[str] = set()

    for idx, item in enumerate(raw_events):
        raw_title = str(item.get("event_title") or "").strip() if isinstance(item, dict) else ""
        try:
            card = _guard_single_event_card(
                idx,
                item,
                pool=pool,
                normalizer=normalizer,
                max_sev_map=max_sev_map,
                taxonomy=taxonomy,
            )
        except AnalyzerValidationError as exc:
            dropped_cards.append(
                CardValidationFailure(
                    index=idx,
                    event_title=raw_title,
                    reason=str(exc),
                )
            )
            if raw_title:
                dropped_titles.add(raw_title.lower())
            continue

        guarded_events.append(card)
        event_lookup_by_title[card.event_title.lower()] = card

    # Normalize & cross-guard Section 2 radar_table
    raw_radar = raw_payload.get("radar_table") or []
    guarded_radar: list[RadarRow] = []
    pool_max_conf = pool.max_pool_confidence

    if isinstance(raw_radar, list):
        for r_item in raw_radar:
            if not isinstance(r_item, dict):
                continue
            plat = normalizer.parse_platform(r_item.get("platform"))
            dim = normalizer.parse_dimension(r_item.get("dimension"))
            r_title = str(r_item.get("event_title") or "").strip()
            if plat is None or dim is None or not r_title:
                continue

            r_title_key = r_title.lower()
            if r_title_key in dropped_titles and r_title_key not in event_lookup_by_title:
                continue

            matched_card = event_lookup_by_title.get(r_title_key)
            if matched_card is not None:
                r_conf = matched_card.confidence_tier
                r_sev = matched_card.severity
                r_verif = matched_card.needs_verification
            else:
                parsed_conf = normalizer.parse_confidence(r_item.get("confidence_tier"))
                # Radar row can never exceed highest confidence present in the input pool
                r_conf = (
                    pool_max_conf
                    if parsed_conf.rank > pool_max_conf.rank
                    else parsed_conf
                )
                raw_r_sev = normalizer.parse_severity(r_item.get("severity"))
                r_sev, r_downgraded = cap_severity_by_confidence(
                    raw_r_sev, r_conf, max_sev_map
                )
                r_verif = (
                    bool(r_item.get("needs_verification", False))
                    or r_downgraded
                    or (r_conf == ConfidenceTier.L3_RUMOR and r_sev == SeverityLevel.P1)
                )

            guarded_radar.append(
                RadarRow(
                    platform=plat,
                    dimension=dim,
                    event_title=r_title,
                    severity=r_sev,
                    confidence_tier=r_conf,
                    needs_verification=r_verif,
                )
            )

    # Auto-backfill radar_table from guarded_events if LLM omitted radar rows
    if not guarded_radar and guarded_events:
        for card in guarded_events:
            guarded_radar.append(
                RadarRow(
                    platform=card.platforms[0],
                    dimension=card.dimensions[0],
                    event_title=card.event_title,
                    severity=card.severity,
                    confidence_tier=card.confidence_tier,
                    needs_verification=card.needs_verification,
                )
            )

    # TL;DR normalization (capped to 3-5 concise bullets)
    raw_tldr = raw_payload.get("tldr") or []
    if isinstance(raw_tldr, str):
        tldr = [raw_tldr.strip()] if raw_tldr.strip() else []
    elif isinstance(raw_tldr, list):
        tldr = [str(line).strip() for line in raw_tldr if str(line).strip()][:5]
    else:
        tldr = []
    if not tldr and guarded_events:
        tldr = [f"{c.platforms[0].value}：{c.event_title}" for c in guarded_events[:3]]

    # Section 4 App updates summary (preserve folded routine bugfix updates!)
    default_app_summary = format_default_app_updates_summary(bundle)
    llm_app_summary = str(raw_payload.get("app_updates_summary") or "").strip()
    if not llm_app_summary:
        app_summary = default_app_summary
    elif bundle.routine_app_diffs and "常规修复折叠" not in llm_app_summary:
        folded_tail = [
            f"{d.source_name} (v{d.previous.version}→v{d.current.version})"
            if d.previous is not None
            else f"{d.source_name} (v{d.current.version})"
            for d in bundle.routine_app_diffs
        ]
        app_summary = f"{llm_app_summary.rstrip('。')}。常规修复折叠：{'、'.join(folded_tail)}。"
    else:
        app_summary = llm_app_summary

    # Section 5 Pluggable Inventory Insights (strictly empty when disabled or unassociated)
    if inventory_ctx.enabled and inventory_ctx.matched_entries:
        raw_insights = raw_payload.get("inventory_insights") or []
        if isinstance(raw_insights, list):
            inventory_insights = [
                str(x).strip() for x in raw_insights if str(x).strip()
            ][:5]
        else:
            inventory_insights = []
    else:
        inventory_insights = []

    all_severities = [c.severity for c in guarded_events] + [
        r.severity for r in guarded_radar
    ]
    highest_severity = SeverityLevel.highest(all_severities)

    report = BriefReport(
        report_date=report_date,
        run_id=run_id,
        run_mode=bundle.run_mode,
        highest_severity=highest_severity,
        tldr=tldr,
        radar_table=guarded_radar,
        key_events=guarded_events,
        app_updates_summary=app_summary,
        app_diffs=list(bundle.app_diffs),
        inventory_insights=inventory_insights,
        source_health_summary=format_source_health_summary(bundle.source_health),
        source_health=list(bundle.source_health),
    )
    return GuardedBriefResult(report=report, dropped_cards=tuple(dropped_cards))


def apply_rule_guards(
    raw_payload: dict[str, Any],
    *,
    pool: SignalPool,
    taxonomy: TaxonomyConfig,
    bundle: DiffBundle,
    inventory_ctx: InventoryContext,
    report_date: str,
    run_id: str,
    drop_invalid_cards: bool = False,
) -> BriefReport:
    """Enforce the three hard code-level guardrails defined in TDD Section 6.2:

    1. Multi-source event merging preserves all authentic input links and computes
       ``confidence_tier = max(L1 > L2 > L3)`` directly from bound input sources.
    2. ``L3_自媒体传闻`` is strictly capped at ``P1`` (``needs_verification=True``),
       never permitted to trigger ``P0`` on event cards, radar rows, or report header.
    3. Every ``StrategyEventCard`` must provide non-empty ``platform_intent``,
       ``ecosystem_impact``, and ``strategy_implications``; any hallucinated URL not
       in ``pool`` is stripped and falls back to authentic input source links.

    When ``drop_invalid_cards=True``, individual cards failing validation are logged
    and discarded so remaining valid cards still generate the brief.
    """
    result = _apply_rule_guards_detailed(
        raw_payload,
        pool=pool,
        taxonomy=taxonomy,
        bundle=bundle,
        inventory_ctx=inventory_ctx,
        report_date=report_date,
        run_id=run_id,
    )
    if result.dropped_cards:
        if not drop_invalid_cards:
            raise AnalyzerValidationError(result.dropped_cards[0].reason)
        for failure in result.dropped_cards:
            logger.warning(
                "[RULE-GUARD] Dropped invalid card | index=%d | title=%r | reason=%s",
                failure.index,
                failure.event_title,
                failure.reason,
            )
    return result.report


def _build_triage_prompts(chunk_lines: list[str], max_select: int) -> tuple[str, str]:
    system_prompt = (
        "你是跨境电商平台策略首席分析师。请从候选资讯中筛出与五大平台"
        "（TikTok Shop、Lazada、Temu、SHEIN、Shopee）的【平台策略层动态】"
        "（补贴与价格政策、商家佣金与扶持政策、流量与达人佣金规则、托管模式、"
        "类目扩张、物流时效、大促玩法、美国与东南亚合规）直接相关的条目编号。\n"
        "注意：\n"
        "1. 必须保留英文/海外信源中涉及东南亚或欧美政府直接干预电商平台费率、佣金冻结、关税或清关政策的新闻（即使标题未逐一列举平台名，只要涉及 online platforms / e-commerce platforms fees/tariffs 也应保留）；\n"
        "2. 剔除纯亚马逊/独立站/国内电商新闻、卖家个人实操问答、泛娱乐八卦或无关宏观新闻。\n"
        '只输出严格 JSON 对象，格式为：{"selected_ids": ["A001", "A003"]}。'
    )
    user_prompt = (
        f"请从以下候选池中选出最具平台策略分析价值的条目（最多选 {max_select} 条）：\n\n"
        + "\n".join(chunk_lines)
    )
    return (system_prompt, user_prompt)


def _build_main_analysis_prompts(
    pool: SignalPool,
    bundle: DiffBundle,
    inventory_ctx: InventoryContext,
    report_date: str,
) -> tuple[str, str]:
    platforms_list = "、".join(p.value for p in PlatformName)
    dimensions_list = "、".join(d.value for d in StrategyDimension)

    system_prompt = f"""你是服务于跨境电商战略与平台策略运营团队的首席竞品分析 Agent。
你的核心任务是将当日外部资讯与 App 发版信号转译为【平台策略博弈视角】简报，严禁退化为“卖家开店实操攻略”或“行业大新闻搬运”。

【监测范围（R0 硬边界）】
- 五大平台（platforms 只能从中选取）：{platforms_list}
- 八大策略维度（dimensions 只能从中选取）：{dimensions_list}
- **严禁范围越界**：若新闻主体是亚马逊（Amazon）、eBay、Walmart、独立站等非五大平台，直接忽略不输出，严禁强行套壳归入五大平台。

【分级与判级硬规则（R1–R7，必须逐条核验）】
- **R1 主体与监管二分**：观测对象是「平台策略」，判断标准是事件是否直接改变或迫使平台改变卖家侧规则：
  1. 平台对卖家的规则动作（佣金/费率、保证金、准入、罚则、结算账期、托管/履约规则）→ 按范围与时效评 P0/P1；
  2. 政府/监管**直接干预**五平台费率、关税或清关成本（如冻结佣金、包裹关税/清关新政），平台必须响应 → 评 **P1**（已生效或 ≤7 天生效且直接压成本可评 P0）；
  3. 企业自身行为（平台被罚/和解、建仓/租仓资本开支、融资、人事、单品安全召回）及**泛立法提案/对平台自身罚款**（平台暂无需改卖家策略）→ 最高 **常规**；
  4. 招商推广软文、大促战报、单个卖家投放复盘/经验帖 → 最高 **常规**（纯噪音直接不入选）。
- **R2 时效窗口**：距生效/上线 **>90 天**或无生效日的远期扩张计划 → 最高 **常规**；新站点开放/招商仅在“已公布费率”或“已开放招商且距截止 ≤30 天或距上线 ≤90 天”时可评 P1。
- **R3 去数字幻觉**：罚款金额（如 1 亿美元/19 亿欧元）、投资额、仓库面积、GMV 增长率等数字**不参与判级**；级别只看“对象、范围、生效日、信源”。
- **R4 信源与 L3 封顶**：
  - `L1_官方实锤` 或明确引用官方公告/生效日的 `L2_权威媒体` 可评 P0；
  - `L3_自媒体传闻`（含问答页、论坛、圈内流传、商家反馈）**严禁评 P0**；仅涉及资金/结算/佣金/封店高危类目时可评 P1 且必须标记 `"needs_verification": true`，其余卖家经验/吐槽最高 **常规**。
- **R5 P0 三条件全中 + P1 必召回清单 + 原子事件拆分**：
  - **P0** 必须同时满足：① 全平台或主力站点主流模式；② 直接动成本/流量/资格/处罚；③ 已生效或 ≤7 天行动窗口；④ L1 或引用官方公告的 L2。缺任一条降 P1 或常规。
  - **P1 必须召回（严禁过度保守误压成常规或忽略）**：
    1. 局部/渐进落地的平台规则或成本变动（如单站点/单类目佣金调整、放宽个人店入驻门槛、共享佣金机制、新增仓库不匹配费、新跨境物流线路如「美通墨」落地）；
    2. 政府/官方直接施压或要求电商平台冻结/调整费率（含英文短标题如 urges online platforms to freeze fees，须关联对应区域平台入选 P1）；
    3. 涉及资金/回款停滞/结算拉长/佣金上调/审核收紧的 L3 传闻或商家反馈 → 必须入选 **P1** 并标记 `"needs_verification": true`。
  - **1 张卡片 = 1 个独立原子事件**：同事件的多篇报道须合并为 1 张卡并保留全部原始 source_ids/urls；**严禁把同一平台的无关新闻（如罚款 + 租仓、推广软文 + 大促战报）强行拼成一张卡**。
  - **取消条数下限**：按真实有效策略事件输出 **0~8 张**卡片，宁缺毋滥，今日无重大策略事件时可输出 0~2 张。
- **R7 先写应对再定级自检**：决定给 P0 前先写 `strategy_implications`；若写不出“24 小时内、谁、做什么具体决定”，严禁给 P0。

【平台策略运营三问与文案规范（每张 key_events 必填）】
- `platform_intent`：只写原文明示动机；合理商业推断必须显式加前缀「【推断】」，严禁把自造动机写成既定事实。
- `ecosystem_impact`：清晰给出受影响对象（商家/达人/用户/平台）、变化方向与传导链，避免空泛常识排列。
- `strategy_implications`：**禁用“预警团队、对标参考、可排查动作、建议关注、评估”等模板套话**；每条建议必须包含「时间窗口 + 具体动作 + 负责方/对象」；若涉及 `needs_verification: true`，必须写明核实渠道与 24 小时核实期限。

【输出格式】
只输出严格合法的 JSON 对象（字符串内引用请用中文引号「」或正确转义双引号），结构如下：
{{
  "tldr": ["核心结论1（3句话内看懂今日重点）", "核心结论2"],
  "radar_table": [
    {{
      "platform": "TikTok Shop",
      "dimension": "商家佣金与扶持政策",
      "event_title": "简明事件标题",
      "severity": "P0",
      "confidence_tier": "L1_官方实锤",
      "needs_verification": false
    }}
  ],
  "key_events": [
    {{
      "event_title": "单一原子事件标题",
      "platforms": ["TikTok Shop"],
      "dimensions": ["商家佣金与扶持政策"],
      "severity": "P0",
      "confidence_tier": "L1_官方实锤",
      "needs_verification": false,
      "summary": "事实摘要（注明生效日/时间窗口）",
      "platform_intent": "回答第1问：原文明示动机（推断须标【推断】）",
      "ecosystem_impact": "回答第2问：对象+方向+传导链",
      "strategy_implications": "回答第3问：时间+具体动作+负责方（禁用模板词）",
      "source_ids": ["A001", "A002"],
      "urls": ["https://..."]
    }}
  ],
  "app_updates_summary": "App 发版与策略变化一句话综述",
  "inventory_insights": []
}}"""

    signal_block = "\n".join(e.prompt_line for e in pool.entries)
    folded_apps_line = format_default_app_updates_summary(bundle)

    user_sections = [
        f"简报日期：{report_date}",
        f"当日增量信号池（共 {len(pool.entries)} 条，每条均附唯一编号与原始 URL）：\n{signal_block}",
        f"L3 App 状态补充参考：{folded_apps_line}",
    ]

    if inventory_ctx.enabled and inventory_ctx.matched_entries:
        notes_block = "\n".join(f"- {note}" for note in inventory_ctx.summary_notes)
        user_sections.append(
            "可选个性化家底上下文（仅含本地文件名与标题大纲元数据）：\n"
            f"{notes_block}\n"
            "若当日策略动态与上述关注框架存在真实关联，请在 inventory_insights 输出 1~3 条延伸提示；若无直接关联则保持为空数组 []。"
        )
    else:
        user_sections.append("未挂载个性化家底上下文，inventory_insights 必须输出空数组 []。")

    return (system_prompt, "\n\n".join(user_sections))


def _build_json_format_retry_prompt(
    original_user_prompt: str,
    error_reason: str,
) -> str:
    """Append targeted JSON-formatting feedback when retrying main analysis after decode failure."""
    return (
        f"{original_user_prompt}\n\n"
        f"【重要重试提醒】上一次输出的 JSON 无法解析或顶层结构不合法（错误：{error_reason}）。\n"
        "请重新输出严格合法且完整的 JSON 对象：\n"
        "1. 聚焦最重要的 0~6 张高价值平台策略事件卡片（1 卡 1 原子事件、字段表述精炼，避免输出超长截断）；\n"
        "2. 字符串内严禁出现未转义的英文双引号或非法换行，引用请改用中文引号「」；\n"
        "3. 确保所有大括号、中括号和逗号严格闭合，且只输出纯 JSON 对象。"
    )


def _build_card_validation_retry_prompt(
    original_user_prompt: str,
    failures: tuple[CardValidationFailure, ...],
) -> str:
    """Append targeted validation feedback when retrying main analysis after card failures."""
    failure_lines = [
        f"- key_events[{f.index}] ({f.event_title!r}): {f.reason}"
        if f.event_title
        else f"- key_events[{f.index}]: {f.reason}"
        for f in failures
    ]
    return (
        f"{original_user_prompt}\n\n"
        "【重要重试提醒】上一次输出中存在以下 key_events 卡片未通过规则校验：\n"
        + "\n".join(failure_lines)
        + "\n请重新输出严格合法的 JSON，务必确保每张 key_events 卡片都完整填写非空的 "
        "event_title、platforms（五大平台之一）、dimensions（八大策略维度之一）、summary、"
        "platform_intent、ecosystem_impact、strategy_implications（平台策略运营三问严禁留空）。"
    )


class StrategyAnalyzer:
    """End-to-end LLM strategy analysis engine with token gating and code rule guards."""

    def __init__(
        self,
        app_config: AppConfig,
        *,
        llm_client: LLMChatClient | None = None,
    ) -> None:
        self._cfg = app_config
        self._llm_client = llm_client

    def _get_or_create_client(self) -> LLMChatClient:
        if self._llm_client is not None:
            return self._llm_client

        self._cfg.env.require_llm_credentials()
        assert self._cfg.env.llm_api_key is not None
        llm_settings = self._cfg.settings.llm
        self._llm_client = OpenAICompatibleChatClient(
            api_key=self._cfg.env.llm_api_key.get_secret_value(),
            base_url=self._cfg.env.llm_base_url,
            timeout_seconds=llm_settings.request_timeout_seconds,
            max_retries=llm_settings.max_retries,
        )
        return self._llm_client

    @staticmethod
    def _fallback_priority_slice(articles: list[RawItem], limit: int) -> list[RawItem]:
        """Deterministic fallback ranking prioritizing L1 official & matched-platform items."""
        ranked = sorted(
            enumerate(articles),
            key=lambda pair: (
                pair[1].confidence_tier.rank,
                1 if pair[1].matched_platforms else 0,
                -pair[0],
            ),
            reverse=True,
        )
        chosen_indices = sorted(idx for idx, _ in ranked[:limit])
        return [articles[i] for i in chosen_indices]

    async def _triage_large_batch(
        self,
        articles: list[RawItem],
        client: LLMChatClient,
    ) -> list[RawItem]:
        """Pre-filter oversized backlogs (>45 items) using ``llm_light_model`` (default qwen3.8-flash)."""
        llm_cfg = self._cfg.settings.llm
        threshold = llm_cfg.batch_triage_threshold
        if len(articles) <= threshold:
            return articles

        logger.info(
            "Incremental articles (%d) exceed threshold (%d); running light-model triage (%s).",
            len(articles),
            threshold,
            self._cfg.env.llm_light_model,
        )
        temp_pool = build_signal_pool(
            articles,
            [],
            summary_max_chars=min(140, llm_cfg.summary_max_chars),
        )
        article_by_ref = {
            f"A{idx:03d}": art for idx, art in enumerate(articles, start=1)
        }

        selected_ids: list[str] = []
        chunk_size = 40
        entries = temp_pool.entries
        for start in range(0, len(entries), chunk_size):
            chunk = entries[start : start + chunk_size]
            per_chunk_cap = max(
                10,
                round(threshold * len(chunk) / len(entries)),
            )
            sys_p, usr_p = _build_triage_prompts(
                [e.prompt_line for e in chunk], max_select=per_chunk_cap
            )
            try:
                raw_resp = await client.complete_json(
                    model=self._cfg.env.llm_light_model,
                    system_prompt=sys_p,
                    user_prompt=usr_p,
                    temperature=0.1,
                    max_tokens=1024,
                )
                parsed = extract_json_object(raw_resp)
                ids = parsed.get("selected_ids") or []
                if isinstance(ids, list):
                    for raw_id in ids:
                        norm_id = str(raw_id or "").strip().upper()
                        if norm_id in article_by_ref and norm_id not in selected_ids:
                            selected_ids.append(norm_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Light-model triage chunk failed, using priority fallback: %s", exc)

        if not selected_ids:
            return self._fallback_priority_slice(articles, threshold)

        triaged = [article_by_ref[rid] for rid in selected_ids]
        if len(triaged) > threshold:
            return self._fallback_priority_slice(triaged, threshold)
        return triaged

    def _build_quiet_day_report(
        self,
        bundle: DiffBundle,
        *,
        report_date: str,
        run_id: str,
    ) -> BriefReport:
        """Synthesize a clean, zero-token routine report when 0 incremental signals occurred."""
        return BriefReport(
            report_date=report_date,
            run_id=run_id,
            run_mode=bundle.run_mode,
            highest_severity=SeverityLevel.ROUTINE,
            tldr=["今日五大跨境电商平台暂无新增重大策略动态与实质 App 策略变更，整体处于常规平稳期。"],
            radar_table=[],
            key_events=[],
            app_updates_summary=format_default_app_updates_summary(bundle),
            app_diffs=list(bundle.app_diffs),
            inventory_insights=[],
            source_health_summary=format_source_health_summary(bundle.source_health),
            source_health=list(bundle.source_health),
        )

    async def analyze(
        self,
        bundle: DiffBundle,
        *,
        inventory_ctx: InventoryContext | None = None,
        report_date: str,
        run_id: str,
    ) -> BriefReport:
        """Analyze incremental ``DiffBundle`` into a validated ``BriefReport``."""
        active_ctx = inventory_ctx or InventoryContext(enabled=False)
        substantive_apps = bundle.substantive_app_diffs

        if not bundle.new_articles and not substantive_apps:
            return self._build_quiet_day_report(
                bundle, report_date=report_date, run_id=run_id
            )

        client = self._get_or_create_client()
        selected_articles = await self._triage_large_batch(bundle.new_articles, client)

        llm_cfg = self._cfg.settings.llm
        pool = build_signal_pool(
            selected_articles,
            substantive_apps,
            summary_max_chars=llm_cfg.summary_max_chars,
        )
        sys_prompt, usr_prompt = _build_main_analysis_prompts(
            pool, bundle, active_ctx, report_date
        )

        try:
            raw_completion = await client.complete_json(
                model=self._cfg.env.llm_model,
                system_prompt=sys_prompt,
                user_prompt=usr_prompt,
                temperature=llm_cfg.temperature,
                max_tokens=llm_cfg.max_tokens,
            )
            parsed_payload = extract_json_object(raw_completion)
            first_result = _apply_rule_guards_detailed(
                parsed_payload,
                pool=pool,
                taxonomy=self._cfg.taxonomy,
                bundle=bundle,
                inventory_ctx=active_ctx,
                report_date=report_date,
                run_id=run_id,
            )
        except AnalyzerValidationError as exc:
            logger.warning(
                "[RULE-GUARD] Initial analysis JSON parse/schema failed (%s); retrying analysis once.",
                exc,
            )
            retry_prompt = _build_json_format_retry_prompt(usr_prompt, str(exc))
            retry_completion = await client.complete_json(
                model=self._cfg.env.llm_model,
                system_prompt=sys_prompt,
                user_prompt=retry_prompt,
                temperature=llm_cfg.temperature,
                max_tokens=llm_cfg.max_tokens,
            )
            retry_payload = extract_json_object(retry_completion)
            retry_result = _apply_rule_guards_detailed(
                retry_payload,
                pool=pool,
                taxonomy=self._cfg.taxonomy,
                bundle=bundle,
                inventory_ctx=active_ctx,
                report_date=report_date,
                run_id=run_id,
            )
            if not retry_result.dropped_cards:
                logger.info(
                    "[RULE-GUARD] JSON-format analysis retry succeeded; all %d key_events passed validation.",
                    len(retry_result.report.key_events),
                )
                return retry_result.report

            for failure in retry_result.dropped_cards:
                logger.warning(
                    "[RULE-GUARD] Dropped invalid card after JSON retry | index=%d | title=%r | reason=%s",
                    failure.index,
                    failure.event_title,
                    failure.reason,
                )
            logger.warning(
                "[RULE-GUARD] Continuing brief generation after dropping %d invalid card(s); kept %d valid card(s).",
                len(retry_result.dropped_cards),
                len(retry_result.report.key_events),
            )
            return retry_result.report

        if not first_result.dropped_cards:
            return first_result.report

        failure_brief = "; ".join(
            f"key_events[{f.index}]({f.event_title or 'untitled'})"
            for f in first_result.dropped_cards
        )
        logger.warning(
            "[RULE-GUARD] Initial analysis had %d invalid card(s) (%s); retrying analysis once.",
            len(first_result.dropped_cards),
            failure_brief,
        )

        retry_prompt = _build_card_validation_retry_prompt(
            usr_prompt, first_result.dropped_cards
        )
        chosen_result = first_result
        try:
            retry_completion = await client.complete_json(
                model=self._cfg.env.llm_model,
                system_prompt=sys_prompt,
                user_prompt=retry_prompt,
                temperature=llm_cfg.temperature,
                max_tokens=llm_cfg.max_tokens,
            )
            retry_payload = extract_json_object(retry_completion)
            retry_result = _apply_rule_guards_detailed(
                retry_payload,
                pool=pool,
                taxonomy=self._cfg.taxonomy,
                bundle=bundle,
                inventory_ctx=active_ctx,
                report_date=report_date,
                run_id=run_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[RULE-GUARD] Analysis retry failed (%s: %s); falling back to initial valid cards (%d kept, %d dropped).",
                type(exc).__name__,
                exc,
                len(first_result.report.key_events),
                len(first_result.dropped_cards),
            )
        else:
            if not retry_result.dropped_cards:
                logger.info(
                    "[RULE-GUARD] Analysis retry succeeded; all %d key_events passed validation.",
                    len(retry_result.report.key_events),
                )
                return retry_result.report

            if len(retry_result.report.key_events) >= len(first_result.report.key_events):
                chosen_result = retry_result
            else:
                logger.warning(
                    "[RULE-GUARD] Analysis retry still had invalid cards and fewer valid cards (%d < %d); keeping initial valid cards.",
                    len(retry_result.report.key_events),
                    len(first_result.report.key_events),
                )
                chosen_result = first_result

        for failure in chosen_result.dropped_cards:
            logger.warning(
                "[RULE-GUARD] Dropped invalid card after retry | index=%d | title=%r | reason=%s",
                failure.index,
                failure.event_title,
                failure.reason,
            )
        logger.warning(
            "[RULE-GUARD] Continuing brief generation after dropping %d invalid card(s); kept %d valid card(s).",
            len(chosen_result.dropped_cards),
            len(chosen_result.report.key_events),
        )
        return chosen_result.report
