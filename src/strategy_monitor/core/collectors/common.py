"""Shared parsing helpers, datetime normalization, and WAF/challenge detection."""

from __future__ import annotations

import calendar
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import re
from typing import Any, Literal

from bs4 import BeautifulSoup

ParseErrorCode = Literal["waf_or_invalid_format", "empty_items", "http_error"]

WAF_SIGNATURE_MARKERS: tuple[tuple[str, str], ...] = (
    ("acw_sc__v2", "Alibaba Cloud JS WAF (acw_sc__v2)"),
    ("cf-browser-verification", "Cloudflare JS challenge"),
    ("challenge-platform", "Cloudflare challenge platform"),
    ("just a moment...", "Cloudflare waiting page"),
    ("px-captcha", "PerimeterX bot challenge"),
    ("access denied", "WAF access denied page"),
)


class CollectorParseError(Exception):
    """Raised when a collector receives WAF HTML, malformed payload, or empty data."""

    def __init__(self, code: ParseErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def detect_waf_signature(raw_text: str) -> str | None:
    """Detect known JS WAF / bot verification pages in HTTP 200 HTML responses."""
    sample = raw_text[:4000].lower()
    for marker, label in WAF_SIGNATURE_MARKERS:
        if marker in sample:
            return label
    return None


def looks_like_html(raw_text: str, content_type: str = "") -> bool:
    """Return True if the response payload appears to be an HTML document."""
    head = raw_text[:1500].lower()
    return (
        "<html" in head
        or "<!doctype html" in head
        or "text/html" in content_type.lower()
    )


def clean_html_summary(raw_html: str | None, max_chars: int = 300) -> str:
    """Strip HTML tags and collapse whitespace into a concise plain-text summary."""
    if not raw_html:
        return ""
    text = BeautifulSoup(raw_html, "html.parser").get_text(" ", strip=True)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_chars]


def parse_datetime_safe(raw_value: Any, struct_time_val: Any = None) -> datetime | None:
    """Parse RFC 2822, ISO-8601, struct_time, or English date strings into UTC datetime."""
    if struct_time_val is not None:
        try:
            ts = calendar.timegm(struct_time_val)
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except Exception:  # noqa: BLE001
            pass

    if not raw_value or not isinstance(raw_value, str):
        return None
    text = raw_value.strip()
    if not text:
        return None

    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:  # noqa: BLE001
        pass

    for iso_candidate in (text.replace("Z", "+00:00"), text):
        try:
            dt = datetime.fromisoformat(iso_candidate)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except Exception:  # noqa: BLE001
            pass

    for fmt in ("%B %d, %Y", "%b %d, %Y", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
        except Exception:  # noqa: BLE001
            pass
    return None
