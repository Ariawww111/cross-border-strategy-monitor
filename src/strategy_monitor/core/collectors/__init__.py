"""Concurrent multi-layer collector orchestrator with single-source degradation."""

from __future__ import annotations

import asyncio
from datetime import datetime
import logging

from pydantic import BaseModel, Field

from strategy_monitor.config import AppConfig, SourceConfig, SourcesConfig
from strategy_monitor.core.collectors.common import CollectorParseError
from strategy_monitor.core.collectors.html_letschuhai import parse_letschuhai_recent
from strategy_monitor.core.collectors.html_shein import parse_shein_newsroom
from strategy_monitor.core.collectors.itunes import (
    is_boilerplate_release_note,
    parse_itunes_lookup,
)
from strategy_monitor.core.collectors.rss import parse_rss_feed
from strategy_monitor.core.network import DualChannelHttpClient
from strategy_monitor.core.prefilter import LocalPreFilter
from strategy_monitor.models import (
    AppState,
    ParserType,
    RawItem,
    SourceFetchStatus,
    SourceHealthRecord,
    SourceLayer,
    utc_now,
)

logger = logging.getLogger(__name__)


class CollectionBatch(BaseModel):
    """Aggregated output from a concurrent multi-source collection sweep."""

    articles: list[RawItem] = Field(default_factory=list)
    app_states: list[AppState] = Field(default_factory=list)
    source_health: list[SourceHealthRecord] = Field(default_factory=list)
    raw_article_count: int = 0
    filtered_out_count: int = 0
    collected_at: datetime = Field(default_factory=utc_now)


def _failure_status_for_source(source: SourceConfig) -> SourceFetchStatus:
    """Overseas/proxy-dependent sources degrade gracefully; domestic L1/L3 record FAILED."""
    if not source.native_cn_direct:
        return SourceFetchStatus.DEGRADED
    return SourceFetchStatus.FAILED


def all_cn_fallback_failed(
    health_records: list[SourceHealthRecord],
    sources_cfg: SourcesConfig,
) -> bool:
    """Return True if every enabled L1 native CN direct fallback source failed."""
    fallback_ids = {
        s.id
        for s in sources_cfg.enabled_sources
        if s.layer == SourceLayer.L1 and s.native_cn_direct
    }
    if not fallback_ids:
        return True
    ok_ids = {
        rec.source_id
        for rec in health_records
        if rec.source_id in fallback_ids and rec.status == SourceFetchStatus.OK
    }
    return len(ok_ids) == 0


async def _collect_single_source(
    source: SourceConfig,
    http_client: DualChannelHttpClient,
    prefilter: LocalPreFilter,
    boilerplate_patterns: list[str],
    now: datetime,
) -> tuple[list[RawItem], AppState | None, SourceHealthRecord, int]:
    """Fetch, parse, and prefilter a single source with full exception isolation."""
    try:
        resp = await http_client.fetch(
            source.url,
            native_cn_direct=source.native_cn_direct,
        )
    except Exception as exc:  # noqa: BLE001
        status = _failure_status_for_source(source)
        logger.warning(
            "Source %s (%s) network error [%s]: %s",
            source.id,
            source.name,
            status.value,
            exc,
        )
        return (
            [],
            None,
            SourceHealthRecord(
                source_id=source.id,
                source_name=source.name,
                layer=source.layer,
                status=status,
                error_message=f"{type(exc).__name__}: {exc}",
            ),
            0,
        )

    if resp.status_code >= 400:
        status = _failure_status_for_source(source)
        logger.warning(
            "Source %s (%s) HTTP %s [%s]",
            source.id,
            source.name,
            resp.status_code,
            status.value,
        )
        return (
            [],
            None,
            SourceHealthRecord(
                source_id=source.id,
                source_name=source.name,
                layer=source.layer,
                status=status,
                http_status=resp.status_code,
                latency_ms=resp.latency_ms,
                used_proxy=resp.used_proxy,
                error_message=f"HTTP {resp.status_code}",
            ),
            0,
        )

    try:
        if source.parser_type == ParserType.ITUNES_JSON:
            app_state = parse_itunes_lookup(
                source,
                resp.text,
                boilerplate_patterns=boilerplate_patterns,
                captured_at=now,
            )
            return (
                [],
                app_state,
                SourceHealthRecord(
                    source_id=source.id,
                    source_name=source.name,
                    layer=source.layer,
                    status=SourceFetchStatus.OK,
                    http_status=resp.status_code,
                    latency_ms=resp.latency_ms,
                    raw_count=1,
                    kept_count=1,
                    used_proxy=resp.used_proxy,
                ),
                0,
            )

        if source.parser_type == ParserType.RSS:
            raw_items = parse_rss_feed(
                source,
                resp.text,
                content_type=resp.content_type,
                fetched_at=now,
            )
        elif source.parser_type == ParserType.HTML_SHEIN_NEWSROOM:
            raw_items = parse_shein_newsroom(source, resp.text, fetched_at=now)
        elif source.parser_type == ParserType.HTML_LETSCHUHAI:
            raw_items = parse_letschuhai_recent(source, resp.text, fetched_at=now)
        else:
            raise CollectorParseError(
                "waf_or_invalid_format",
                f"Unsupported parser_type: {source.parser_type}",
            )
    except CollectorParseError as exc:
        status = _failure_status_for_source(source)
        logger.warning(
            "Source %s (%s) parse error [%s]: %s",
            source.id,
            source.name,
            exc.code,
            exc.message,
        )
        return (
            [],
            None,
            SourceHealthRecord(
                source_id=source.id,
                source_name=source.name,
                layer=source.layer,
                status=status,
                http_status=resp.status_code,
                latency_ms=resp.latency_ms,
                used_proxy=resp.used_proxy,
                error_message=f"{exc.code}: {exc.message}",
            ),
            0,
        )

    kept_items, filtered_out = prefilter.filter_items(
        raw_items,
        source.pre_filter_mode,
        source_id=source.id,
        source_name=source.name,
    )
    health = SourceHealthRecord(
        source_id=source.id,
        source_name=source.name,
        layer=source.layer,
        status=SourceFetchStatus.OK,
        http_status=resp.status_code,
        latency_ms=resp.latency_ms,
        raw_count=len(raw_items),
        kept_count=len(kept_items),
        used_proxy=resp.used_proxy,
    )
    return (kept_items, None, health, filtered_out)


async def collect_all_sources(
    app_config: AppConfig,
    *,
    http_client: DualChannelHttpClient | None = None,
    prefilter: LocalPreFilter | None = None,
    now_utc: datetime | None = None,
) -> CollectionBatch:
    """Concurrently collect all enabled sources across L1 / L1+ / L2 / L3.

    Single-source network errors, HTTP errors, or WAF disguises are isolated into
    ``SourceHealthRecord`` entries so they never crash the batch.
    """
    now = now_utc or utc_now()
    active_prefilter = prefilter or LocalPreFilter(app_config.taxonomy)
    boilerplate_patterns = list(app_config.taxonomy.boilerplate_release_note_patterns)
    enabled_sources = app_config.sources.enabled_sources
    sem = asyncio.Semaphore(app_config.settings.network.max_concurrency)

    async def _run_with_client(client: DualChannelHttpClient) -> CollectionBatch:
        async def _guarded(source: SourceConfig):
            async with sem:
                return await _collect_single_source(
                    source,
                    client,
                    active_prefilter,
                    boilerplate_patterns,
                    now,
                )

        results = await asyncio.gather(*[_guarded(s) for s in enabled_sources])

        articles: list[RawItem] = []
        app_states: list[AppState] = []
        source_health: list[SourceHealthRecord] = []
        raw_article_count = 0
        filtered_out_count = 0

        for kept_items, app_state, health, dropped in results:
            articles.extend(kept_items)
            if app_state is not None:
                app_states.append(app_state)
            source_health.append(health)
            if health.layer != SourceLayer.L3 and health.status == SourceFetchStatus.OK:
                raw_article_count += health.raw_count
                filtered_out_count += dropped

        return CollectionBatch(
            articles=articles,
            app_states=app_states,
            source_health=source_health,
            raw_article_count=raw_article_count,
            filtered_out_count=filtered_out_count,
            collected_at=now,
        )

    if http_client is not None:
        return await _run_with_client(http_client)

    net = app_config.settings.network
    async with DualChannelHttpClient(
        timeout_seconds=net.request_timeout_seconds,
        proxy_url=app_config.effective_proxy_url,
        use_proxy_for_overseas=net.use_proxy_for_overseas,
        transient_connect_retries=net.transient_connect_retries,
        transient_retry_delay_seconds=net.transient_retry_delay_seconds,
    ) as managed_client:
        return await _run_with_client(managed_client)


__all__ = [
    "CollectionBatch",
    "CollectorParseError",
    "all_cn_fallback_failed",
    "collect_all_sources",
    "is_boilerplate_release_note",
    "parse_itunes_lookup",
    "parse_letschuhai_recent",
    "parse_rss_feed",
    "parse_shein_newsroom",
]
