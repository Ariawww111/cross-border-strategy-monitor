"""First-run baseline detection and dual-track (Article Fingerprint + L3 App 3-Field) Diff engine."""

from __future__ import annotations

import hashlib
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from strategy_monitor.core.collectors import CollectionBatch
from strategy_monitor.core.storage import StateStorage
from strategy_monitor.models import (
    AppChangeKind,
    AppDiffItem,
    AppState,
    ConfidenceTier,
    DiffBundle,
    PlatformName,
    RawItem,
    RunMode,
)

TRACKING_QUERY_KEYS: frozenset[str] = frozenset(
    {
        "spm",
        "spm_id_from",
        "from",
        "isappinstalled",
        "fbclid",
        "gclid",
        "dclid",
        "msclkid",
        "mc_cid",
        "mc_eid",
        "ref_src",
        "_hsenc",
        "_hsmi",
        "igshid",
        "mkt_tok",
    }
)


def canonicalize_url(raw_url: str) -> str:
    """Normalize URL and strip tracking query parameters (utm_*, spm, fbclid, etc.)."""
    cleaned = raw_url.strip()
    if not cleaned:
        return ""

    parts = urlsplit(cleaned)
    scheme = parts.scheme.lower()
    hostname = (parts.hostname or "").lower()
    if ":" in hostname and not hostname.startswith("["):
        netloc = f"[{hostname}]"
    else:
        netloc = hostname

    try:
        port = parts.port
    except ValueError:
        port = None

    if port is not None and not (
        (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    ):
        netloc = f"{netloc}:{port}"

    path = parts.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")

    query_pairs = parse_qsl(parts.query, keep_blank_values=True)
    kept_pairs = [
        (k, v)
        for k, v in query_pairs
        if not k.lower().startswith("utm_") and k.lower() not in TRACKING_QUERY_KEYS
    ]
    kept_pairs.sort(key=lambda pair: (pair[0], pair[1]))
    normalized_query = urlencode(kept_pairs, doseq=True)

    return urlunsplit((scheme, netloc, path, normalized_query, ""))


def normalize_title_for_hash(title: str) -> str:
    """Normalize headline text (NFKC, lowercase, strip punctuation/whitespace) for SHA-256."""
    nfkc = unicodedata.normalize("NFKC", title).strip().lower()
    alnum_only = "".join(ch for ch in nfkc if ch.isalnum())
    return alnum_only if alnum_only else nfkc


def compute_title_hash(title: str) -> str:
    """Compute SHA-256 hex digest of normalized article title."""
    normalized = normalize_title_for_hash(title)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def compute_article_uid(canonical_url: str) -> str:
    """Compute deterministic 32-char hex UID from canonical URL."""
    return hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()[:32]


def enrich_article_fingerprints(item: RawItem) -> RawItem:
    """Return a copy of ``RawItem`` with ``canonical_url``, ``title_hash``, and ``article_uid``."""
    canon = canonicalize_url(item.url)
    t_hash = compute_title_hash(item.title)
    uid = compute_article_uid(canon)
    return item.model_copy(
        update={
            "canonical_url": canon,
            "title_hash": t_hash,
            "article_uid": uid,
        }
    )


def _norm_ws(text: str) -> str:
    return " ".join(text.split())


def diff_app_state(
    previous: AppState | None,
    current: AppState,
    *,
    is_baseline_run: bool = False,
) -> AppDiffItem:
    """Compare previous and current L3 App Store snapshots across three strategy fields:

    - ``track_name`` change OR substantive (non-boilerplate) ``version`` / ``release_notes``
      change -> ``AppChangeKind.SUBSTANTIVE`` (L1 official signal, sent to LLM).
    - ``version`` change with pure bugfix/boilerplate ``release_notes`` (and unchanged
      ``track_name``) -> ``AppChangeKind.ROUTINE_BUGFIX`` (folded 1-liner, skips deep LLM).
    - No change across ``track_name``, ``version``, and effective ``release_notes`` ->
      ``AppChangeKind.UNCHANGED``.
    - First baseline run (or newly onboarded App with ``previous is None``) ->
      ``AppChangeKind.BASELINE``.
    """
    if is_baseline_run or previous is None:
        return AppDiffItem(
            source_id=current.source_id,
            source_name=current.source_name,
            platform=current.platform,
            change_kind=AppChangeKind.BASELINE,
            previous=None,
            current=current,
            changed_fields=[],
            confidence_tier=ConfidenceTier.L1_OFFICIAL,
        )

    track_name_changed = _norm_ws(current.track_name) != _norm_ws(previous.track_name)
    version_changed = _norm_ws(current.version) != _norm_ws(previous.version)
    notes_text_changed = _norm_ws(current.release_notes) != _norm_ws(previous.release_notes)
    effective_notes_changed = (not current.is_boilerplate) and notes_text_changed

    changed_fields: list[str] = []
    if track_name_changed:
        changed_fields.append("track_name")
    if version_changed:
        changed_fields.append("version")
    if effective_notes_changed or (version_changed and not current.is_boilerplate and current.release_notes.strip()):
        changed_fields.append("release_notes")

    if track_name_changed or (version_changed and not current.is_boilerplate) or effective_notes_changed:
        kind = AppChangeKind.SUBSTANTIVE
    elif version_changed and current.is_boilerplate:
        kind = AppChangeKind.ROUTINE_BUGFIX
    else:
        kind = AppChangeKind.UNCHANGED

    return AppDiffItem(
        source_id=current.source_id,
        source_name=current.source_name,
        platform=current.platform,
        change_kind=kind,
        previous=previous,
        current=current,
        changed_fields=changed_fields,
        confidence_tier=ConfidenceTier.L1_OFFICIAL,
    )


def _merge_platforms(
    first: list[PlatformName], second: list[PlatformName]
) -> list[PlatformName]:
    merged = list(first)
    for plat in second:
        if plat not in merged:
            merged.append(plat)
    return merged


class DualTrackDiffEngine:
    """Read-only diff engine comparing a ``CollectionBatch`` against committed SQLite state.

    Does NOT mutate SQLite directly; baseline and incremental advancement occur strictly
    when ``StateStorage.commit_run_state()`` is called after delivery/archiving succeeds.
    """

    def __init__(self, storage: StateStorage) -> None:
        self._storage = storage

    def determine_run_mode(self, *, dry_run: bool = False) -> tuple[RunMode, bool]:
        """Determine active ``RunMode`` and whether baseline semantics apply.

        Returns ``(run_mode, is_baseline_logic)``.
        """
        has_baseline = self._storage.has_completed_baseline()
        is_baseline_logic = not has_baseline
        if dry_run:
            return (RunMode.DRY_RUN, is_baseline_logic)
        if is_baseline_logic:
            return (RunMode.BASELINE, True)
        return (RunMode.INCREMENTAL, False)

    def compute_diff(
        self,
        batch: CollectionBatch,
        *,
        dry_run: bool = False,
    ) -> DiffBundle:
        """Compute Track A (news dual-fingerprint dedup) & Track B (L3 App 3-field diff)."""
        run_mode, is_baseline_logic = self.determine_run_mode(dry_run=dry_run)
        seen_urls, seen_title_hashes = self._storage.load_seen_fingerprints()
        prev_apps = self._storage.load_latest_app_snapshots()

        # Track A: News & official announcements
        kept_articles: list[RawItem] = []
        idx_by_url: dict[str, int] = {}
        idx_by_hash: dict[str, int] = {}
        duplicate_count = 0

        for raw_item in batch.articles:
            enriched = enrich_article_fingerprints(raw_item)
            if (
                enriched.canonical_url in seen_urls
                or enriched.title_hash in seen_title_hashes
            ):
                duplicate_count += 1
                continue

            dup_idx = idx_by_url.get(enriched.canonical_url)
            if dup_idx is None:
                dup_idx = idx_by_hash.get(enriched.title_hash)

            if dup_idx is not None:
                duplicate_count += 1
                existing = kept_articles[dup_idx]
                merged_plats = _merge_platforms(
                    existing.matched_platforms, enriched.matched_platforms
                )
                if enriched.confidence_tier.rank > existing.confidence_tier.rank:
                    upgraded = enriched.model_copy(
                        update={"matched_platforms": merged_plats}
                    )
                    kept_articles[dup_idx] = upgraded
                    idx_by_url[upgraded.canonical_url] = dup_idx
                    idx_by_hash[upgraded.title_hash] = dup_idx
                elif merged_plats != existing.matched_platforms:
                    kept_articles[dup_idx] = existing.model_copy(
                        update={"matched_platforms": merged_plats}
                    )
                continue

            new_idx = len(kept_articles)
            kept_articles.append(enriched)
            idx_by_url[enriched.canonical_url] = new_idx
            idx_by_hash[enriched.title_hash] = new_idx

        # Track B: L3 App Store 3-field diff
        app_diffs = [
            diff_app_state(
                prev_apps.get(app_state.source_id),
                app_state,
                is_baseline_run=is_baseline_logic,
            )
            for app_state in batch.app_states
        ]

        return DiffBundle(
            run_mode=run_mode,
            new_articles=kept_articles,
            app_diffs=app_diffs,
            source_health=list(batch.source_health),
            filtered_out_count=batch.filtered_out_count,
            duplicate_count=duplicate_count,
            generated_at=batch.collected_at,
        )
