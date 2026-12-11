"""L3 collector for Apple iTunes Lookup API JSON (App trackName, version, releaseNotes)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
import json
import re

from strategy_monitor.config import SourceConfig
from strategy_monitor.core.collectors.common import (
    CollectorParseError,
    detect_waf_signature,
    parse_datetime_safe,
)
from strategy_monitor.models import AppState, utc_now


def is_boilerplate_release_note(
    notes: str | None,
    patterns: Sequence[str],
) -> bool:
    """Return True if App Store releaseNotes only contain generic bugfix/boilerplate copy."""
    if not notes or not notes.strip():
        return True
    cleaned = re.sub(r"\s+", " ", notes.strip()).lower()
    cleaned_no_num = re.sub(r"^recent updates:\s*\d+\.\s*", "", cleaned)
    for pat in patterns:
        if re.search(pat, cleaned_no_num, flags=re.IGNORECASE):
            # If a second numbered bullet exists, preserve it as potentially substantive.
            if "2." not in cleaned:
                return True
    return False


def parse_itunes_lookup(
    source: SourceConfig,
    raw_text: str,
    *,
    boilerplate_patterns: Sequence[str],
    captured_at: datetime | None = None,
) -> AppState:
    """Parse iTunes Lookup API JSON payload into a structured ``AppState`` snapshot."""
    if source.platform is None:
        raise ValueError(f"L3 iTunes source {source.id!r} must have platform configured.")

    waf_label = detect_waf_signature(raw_text)
    if waf_label:
        raise CollectorParseError(
            "waf_or_invalid_format",
            f"Detected WAF challenge ({waf_label}) while expecting iTunes JSON",
        )

    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise CollectorParseError(
            "waf_or_invalid_format",
            f"Invalid JSON payload from iTunes Lookup API: {exc}",
        ) from exc

    if not isinstance(payload, dict):
        raise CollectorParseError(
            "waf_or_invalid_format",
            "Expected JSON object at root of iTunes Lookup payload",
        )

    results = payload.get("results")
    if not isinstance(results, list) or not results:
        raise CollectorParseError(
            "empty_items",
            "iTunes Lookup API returned 0 results",
        )

    app = results[0]
    track_id_raw = app.get("trackId")
    track_name = str(app.get("trackName") or "").strip()
    version = str(app.get("version") or "").strip()
    if track_id_raw is None or not track_name or not version:
        raise CollectorParseError(
            "waf_or_invalid_format",
            "iTunes Lookup result missing required fields (trackId/trackName/version)",
        )

    release_notes = str(app.get("releaseNotes") or "").strip()
    release_date = parse_datetime_safe(app.get("currentVersionReleaseDate"))
    now = captured_at or utc_now()

    return AppState(
        source_id=source.id,
        source_name=source.name,
        track_id=int(track_id_raw),
        bundle_id=str(app.get("bundleId") or "").strip(),
        platform=source.platform,
        track_name=track_name,
        version=version,
        release_date=release_date,
        release_notes=release_notes,
        is_boilerplate=is_boilerplate_release_note(release_notes, boilerplate_patterns),
        track_view_url=str(app.get("trackViewUrl") or "").strip(),
        captured_at=now,
    )
