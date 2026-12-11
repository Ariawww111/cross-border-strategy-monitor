"""RSS 2.0 / RSS 1.0 / Atom 1.0 feed collector with HTTP 200 WAF disguise detection."""

from __future__ import annotations

from datetime import datetime

import feedparser

from strategy_monitor.config import SourceConfig
from strategy_monitor.core.collectors.common import (
    CollectorParseError,
    clean_html_summary,
    detect_waf_signature,
    looks_like_html,
    parse_datetime_safe,
)
from strategy_monitor.models import RawItem, utc_now


def parse_rss_feed(
    source: SourceConfig,
    raw_text: str,
    *,
    content_type: str = "",
    fetched_at: datetime | None = None,
) -> list[RawItem]:
    """Parse an RSS/Atom payload into normalized ``RawItem`` records."""
    parsed = feedparser.parse(raw_text)
    version = (parsed.version or "").strip()
    entries_raw = parsed.entries or []

    if not entries_raw:
        waf_label = detect_waf_signature(raw_text)
        if waf_label:
            raise CollectorParseError(
                "waf_or_invalid_format",
                f"Detected WAF challenge ({waf_label}) while expecting RSS/Atom XML",
            )
        if looks_like_html(raw_text, content_type):
            raise CollectorParseError(
                "waf_or_invalid_format",
                "Received HTML document with 0 feed entries instead of valid RSS/Atom XML",
            )
        if not version:
            raise CollectorParseError(
                "waf_or_invalid_format",
                "Unrecognized feed format (not valid RSS/Atom XML)",
            )
        raise CollectorParseError(
            "empty_items",
            f"Valid XML feed ({version}) but returned 0 entries",
        )

    now = fetched_at or utc_now()
    items: list[RawItem] = []
    for entry in entries_raw:
        title = (entry.get("title") or "").strip()
        link = (entry.get("link") or "").strip()
        if not title or not link:
            continue

        raw_summary = entry.get("summary") or entry.get("description") or ""
        summary = clean_html_summary(raw_summary, max_chars=300)
        published_at = parse_datetime_safe(
            entry.get("published") or entry.get("updated"),
            entry.get("published_parsed") or entry.get("updated_parsed"),
        )
        items.append(
            RawItem(
                source_id=source.id,
                source_name=source.name,
                layer=source.layer,
                confidence_tier=source.confidence_tier,
                title=title,
                url=link,
                published_at=published_at,
                fetched_at=now,
                summary=summary,
                extra={"feed_version": version},
            )
        )

    if not items:
        raise CollectorParseError(
            "empty_items",
            "Feed entries lacked valid title/url fields",
        )
    return items
