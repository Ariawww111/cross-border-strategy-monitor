"""L2 official collector for SHEIN Group Newsroom SSR HTML."""

from __future__ import annotations

from datetime import datetime
import re
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from strategy_monitor.config import SourceConfig
from strategy_monitor.core.collectors.common import (
    CollectorParseError,
    detect_waf_signature,
    parse_datetime_safe,
)
from strategy_monitor.models import RawItem, utc_now

_SHEIN_DATE_RE = re.compile(
    r"(January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2},\s+\d{4}"
)


def parse_shein_newsroom(
    source: SourceConfig,
    raw_text: str,
    *,
    base_url: str = "https://www.sheingroup.com",
    fetched_at: datetime | None = None,
) -> list[RawItem]:
    """Parse SHEIN Group official Newsroom SSR HTML into ``RawItem`` records."""
    waf_label = detect_waf_signature(raw_text)
    if waf_label:
        raise CollectorParseError(
            "waf_or_invalid_format",
            f"Detected WAF challenge ({waf_label}) on SHEIN Newsroom",
        )

    soup = BeautifulSoup(raw_text, "html.parser")
    seen_urls: set[str] = set()
    items: list[RawItem] = []
    now = fetched_at or utc_now()

    for anchor in soup.find_all("a", href=True):
        href = anchor["href"].strip()
        if not href.startswith("/newsroom/") or href.rstrip("/") == "/newsroom":
            continue
        full_url = urljoin(base_url, href)
        if full_url in seen_urls:
            continue

        card = anchor.find_parent(["article", "div", "li"])
        card_text = card.get_text(" | ", strip=True) if card else anchor.get_text(" ", strip=True)
        anchor_text = anchor.get_text(" ", strip=True)

        parts = [p.strip() for p in card_text.split("|") if p.strip()]
        title = anchor_text if len(anchor_text) > 20 else ""
        if not title:
            candidates = [
                p
                for p in parts
                if len(p) > 20 and "—" not in p and p.lower() not in {"read more", "learn more"}
            ]
            title = candidates[0] if candidates else ""
        if not title:
            continue

        seen_urls.add(full_url)
        date_match = _SHEIN_DATE_RE.search(card_text)
        published_at = parse_datetime_safe(date_match.group(0)) if date_match else None
        items.append(
            RawItem(
                source_id=source.id,
                source_name=source.name,
                layer=source.layer,
                confidence_tier=source.confidence_tier,
                title=title,
                url=full_url,
                published_at=published_at,
                fetched_at=now,
                summary=card_text[:240],
            )
        )

    if not items:
        raise CollectorParseError(
            "waf_or_invalid_format",
            "No /newsroom/<slug> cards matched in SHEIN Newsroom HTML",
        )
    return items
