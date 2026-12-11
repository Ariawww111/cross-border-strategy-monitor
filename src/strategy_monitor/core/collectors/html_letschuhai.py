"""L1 collector for 36Kr Chuhai (/recent) static SSR HTML list."""

from __future__ import annotations

from datetime import datetime
import re
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from strategy_monitor.config import SourceConfig
from strategy_monitor.core.collectors.common import (
    CollectorParseError,
    detect_waf_signature,
)
from strategy_monitor.models import RawItem, utc_now

_LETSCHUHAI_SLUG_RE = re.compile(r"^/[0-9a-f]{8}$")


def parse_letschuhai_recent(
    source: SourceConfig,
    raw_text: str,
    *,
    base_url: str = "https://www.letschuhai.com",
    fetched_at: datetime | None = None,
) -> list[RawItem]:
    """Parse 36Kr Chuhai /recent static HTML list into ``RawItem`` records.

    List page items carry no explicit publication timestamp; ``published_at`` is kept
    as ``None`` so M3 builds baseline/incremental deduplication from ``first_seen_at``.
    """
    waf_label = detect_waf_signature(raw_text)
    if waf_label:
        raise CollectorParseError(
            "waf_or_invalid_format",
            f"Detected WAF challenge ({waf_label}) on 36Kr Chuhai",
        )

    soup = BeautifulSoup(raw_text, "html.parser")
    seen_urls: set[str] = set()
    items: list[RawItem] = []
    now = fetched_at or utc_now()

    for anchor in soup.find_all("a", href=True):
        href = anchor["href"].strip()
        if not _LETSCHUHAI_SLUG_RE.match(href):
            continue
        title = anchor.get_text(" ", strip=True)
        if len(title) < 10:
            continue
        full_url = urljoin(base_url, href)
        if full_url in seen_urls:
            continue
        seen_urls.add(full_url)
        items.append(
            RawItem(
                source_id=source.id,
                source_name=source.name,
                layer=source.layer,
                confidence_tier=source.confidence_tier,
                title=title,
                url=full_url,
                published_at=None,
                fetched_at=now,
                summary=title,
            )
        )

    if not items:
        raise CollectorParseError(
            "waf_or_invalid_format",
            "No /[0-9a-f]{8} article slugs matched in 36Kr Chuhai HTML",
        )
    return items
