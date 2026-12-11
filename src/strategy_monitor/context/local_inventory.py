"""Strict whitelist local inventory scanner with hard secret & body-text privacy redlines."""

from __future__ import annotations

from datetime import datetime, timezone
from itertools import islice
import json
import logging
from pathlib import Path
import re

from strategy_monitor.config import (
    InventoryConfig,
    TaxonomyConfig,
    WhitelistRootConfig,
    is_forbidden_secret_path,
)
from strategy_monitor.models import DiffBundle, InventoryContext, InventoryEntry

logger = logging.getLogger(__name__)

# Immutable directory exclusions that are always skipped regardless of YAML tweaks
_IMMUTABLE_SKIP_DIRS = frozenset({".git", ".venv", "__pycache__"})

_MD_SUFFIXES = frozenset({".md", ".markdown"})
_TXT_SUFFIXES = frozenset({".txt"})

_MD_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_MD_HEADING_RE = re.compile(r"^\s*#{1,3}\s+(.+?)\s*#*\s*$")

# Outline heading markers for .txt files (TDD Section 5.2: 一、 / 1. / 【...】 / (一) / #)
_TXT_OUTLINE_RE = re.compile(
    r"^\s*(?:"
    r"[一二三四五六七八九十百]+[、.．]\s*\S+"
    r"|\d{1,2}[.、．)\]]\s*\S+"
    r"|【[^】]{1,40}】.*"
    r"|[（(][一二三四五六七八九十\d]+[)）]\s*\S+"
    r"|#{1,3}\s+\S+"
    r")"
)

_TOKEN_RE = re.compile(r"[a-zA-Z0-9]{2,}|[\u4e00-\u9fff]{2,}")

_BROAD_STRATEGY_CUES = (
    "跨境",
    "电商",
    "平台",
    "策略",
    "竞品",
    "运营",
    "商业化",
    "补贴",
    "佣金",
    "合规",
    "物流",
    "agent",
    "ai",
    "jd",
)


def extract_markdown_headings(
    file_path: Path,
    *,
    max_lines: int = 300,
    max_headings: int = 8,
    max_heading_chars: int = 80,
) -> list[str]:
    """Stream at most ``max_lines`` of a Markdown file and extract ``#``~``###`` headings.

    Ignores ``#`` comment lines inside fenced code blocks and reads zero body paragraphs.
    """
    if is_forbidden_secret_path(file_path):
        raise PermissionError(f"Hard security guardrail blocked reading secret path: {file_path}")

    headings: list[str] = []
    in_fence = False
    fence_char = ""

    try:
        with file_path.open("r", encoding="utf-8", errors="ignore") as fh:
            for raw_line in islice(fh, max_lines):
                fence_match = _MD_FENCE_RE.match(raw_line)
                if fence_match:
                    marker = fence_match.group(1)[0]
                    if not in_fence:
                        in_fence = True
                        fence_char = marker
                    elif marker == fence_char:
                        in_fence = False
                        fence_char = ""
                    continue

                if in_fence:
                    continue

                heading_match = _MD_HEADING_RE.match(raw_line)
                if heading_match:
                    clean = " ".join(heading_match.group(1).split())[:max_heading_chars]
                    if clean and clean not in headings:
                        headings.append(clean)
                        if len(headings) >= max_headings:
                            break
    except OSError as exc:
        logger.debug("Skipped unreadable markdown file %s: %s", file_path, exc)

    return headings


def extract_txt_outline_headings(
    file_path: Path,
    *,
    max_lines: int = 50,
    max_headings: int = 8,
    max_line_chars: int = 60,
) -> list[str]:
    """Stream at most ``max_lines`` of a ``.txt`` file to extract short title & outline lines.

    Extracts only:
    1) The very first non-empty line if it is a concise title (length <= ``max_line_chars``
       and not multi-sentence body prose).
    2) Outline lines matching ``一、`` / ``1.`` / ``【...】`` / ``(一)`` / ``#``, truncated
       to ``<= max_line_chars`` characters.
    Never reads or concatenates body paragraphs.
    """
    if is_forbidden_secret_path(file_path):
        raise PermissionError(f"Hard security guardrail blocked reading secret path: {file_path}")

    headings: list[str] = []
    saw_first_non_empty = False

    try:
        with file_path.open("r", encoding="utf-8", errors="ignore") as fh:
            for raw_line in islice(fh, max_lines):
                stripped = " ".join(raw_line.strip().split())
                if not stripped:
                    continue

                is_outline = bool(_TXT_OUTLINE_RE.match(stripped))
                if not saw_first_non_empty:
                    saw_first_non_empty = True
                    # Accept first line as short title only if concise (not a long body paragraph)
                    sentence_stops = stripped.count("。") + stripped.count(". ")
                    if is_outline or (len(stripped) <= max_line_chars and sentence_stops <= 1):
                        clipped = stripped[:max_line_chars]
                        headings.append(clipped)
                        if len(headings) >= max_headings:
                            break
                    continue

                if is_outline:
                    clipped = stripped[:max_line_chars]
                    if clipped not in headings:
                        headings.append(clipped)
                        if len(headings) >= max_headings:
                            break
    except OSError as exc:
        logger.debug("Skipped unreadable txt file %s: %s", file_path, exc)

    return headings


class LocalInventoryProvider:
    """Whitelist-only local inventory provider strictly enforcing privacy boundaries:

    - Never touches ``.env`` or any secret/key/token/credential file (hard code denylist).
    - Excludes resume/CV/thesis/homework paths configured in ``exclude_keywords``.
    - Reads headings ONLY from ``.md``/``.markdown`` and ``.txt``; NEVER calls ``open()``
      on ``.xlsx``, ``.docx``, ``.pdf``, ``.pptx``, ``.py``, ``.csv``, or any other format.
    - Writes transparent local audit snapshot to ``preview_output_path``.
    """

    def __init__(
        self,
        inventory_cfg: InventoryConfig,
        *,
        taxonomy_cfg: TaxonomyConfig | None = None,
        preview_output_path: Path | None = None,
    ) -> None:
        self._cfg = inventory_cfg
        self._taxonomy = taxonomy_cfg
        self._preview_path = preview_output_path
        self._exclude_dirs = {
            name.strip().lower() for name in inventory_cfg.exclude_dir_names if name.strip()
        } | _IMMUTABLE_SKIP_DIRS
        self._exclude_keywords = [
            kw.strip().lower() for kw in inventory_cfg.exclude_keywords if kw.strip()
        ]

    def _is_excluded_by_business_rule(self, name_or_rel_path: str) -> bool:
        lowered = name_or_rel_path.lower()
        return any(kw in lowered for kw in self._exclude_keywords)

    def _scan_single_root(self, root_cfg: WhitelistRootConfig) -> list[InventoryEntry]:
        root_path = root_cfg.resolved_path()
        if is_forbidden_secret_path(root_path):
            logger.warning("Hard security guardrail skipped forbidden root: %s", root_path)
            return []
        if not root_path.exists() or not root_path.is_dir():
            logger.info("Inventory whitelist root not present on host, skipping: %s", root_path)
            return []

        entries: list[InventoryEntry] = []

        def _walk_dir(current_dir: Path, depth: int) -> None:
            if depth > root_cfg.max_depth:
                return
            try:
                children = sorted(current_dir.iterdir(), key=lambda p: p.name.lower())
            except OSError as exc:
                logger.debug("Cannot list directory %s: %s", current_dir, exc)
                return

            for child in children:
                name = child.name
                # 1. Hard immutable security check BEFORE stat/open/descent
                if is_forbidden_secret_path(name) or is_forbidden_secret_path(child):
                    continue

                rel_str = child.relative_to(root_path).as_posix()

                try:
                    is_dir = child.is_dir()
                    is_file = child.is_file()
                except OSError:
                    continue

                if is_dir:
                    if name.lower() in self._exclude_dirs:
                        continue
                    if self._is_excluded_by_business_rule(rel_str):
                        continue
                    _walk_dir(child, depth + 1)
                    continue

                if not is_file:
                    continue

                # 2. Business exclusion check (resume, CV, thesis, homework, etc.)
                if self._is_excluded_by_business_rule(rel_str):
                    continue

                suffix = child.suffix.lower()
                rel_parent = child.parent.relative_to(root_path).as_posix()
                if rel_parent == ".":
                    rel_parent = ""

                # 3. Format-graded extraction: ONLY .md/.markdown and .txt are ever opened
                if suffix in _MD_SUFFIXES:
                    headings = extract_markdown_headings(
                        child,
                        max_lines=self._cfg.markdown_max_lines,
                        max_headings=self._cfg.markdown_max_headings,
                    )
                elif suffix in _TXT_SUFFIXES:
                    headings = extract_txt_outline_headings(
                        child,
                        max_lines=self._cfg.txt_max_lines,
                        max_headings=self._cfg.txt_max_headings,
                        max_line_chars=self._cfg.txt_max_line_chars,
                    )
                else:
                    # Strictly NEVER call open() on non-MD/TXT files!
                    headings = []

                entries.append(
                    InventoryEntry(
                        root_id=root_cfg.id,
                        category=root_cfg.label,
                        filename=name,
                        file_type=suffix or "file",
                        relative_parent=rel_parent,
                        headings=headings,
                    )
                )

        _walk_dir(root_path, depth=1)
        return entries

    def _write_preview_file(self, entries: list[InventoryEntry]) -> None:
        if self._preview_path is None:
            return
        try:
            self._preview_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "generated_at_utc": datetime.now(timezone.utc).isoformat(),
                "privacy_guarantee": "Metadata & heading-level outline only; zero raw document body text.",
                "total_entries": len(entries),
                "entries": [e.model_dump(mode="json") for e in entries],
            }
            self._preview_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError as exc:
            logger.warning("Failed to write inventory preview file %s: %s", self._preview_path, exc)

    def inspect_inventory(self) -> list[InventoryEntry]:
        """Scan all enabled whitelist roots and persist ``inventory_map_preview.json``."""
        if not self._cfg.enabled:
            return []

        all_entries: list[InventoryEntry] = []
        for root_cfg in self._cfg.whitelist_roots:
            all_entries.extend(self._scan_single_root(root_cfg))

        self._write_preview_file(all_entries)
        return all_entries

    def _extract_signal_keywords(self, bundle: DiffBundle) -> set[str]:
        """Extract domain & signal keywords from today's incremental articles and App updates."""
        signal_texts: list[str] = []
        keywords: set[str] = set()

        for article in bundle.new_articles:
            signal_texts.append(f"{article.title} {article.summary}")
            for plat in article.matched_platforms:
                keywords.add(plat.value.lower())

        for app_diff in bundle.substantive_app_diffs:
            signal_texts.append(
                f"{app_diff.platform.value} {app_diff.current.track_name} {app_diff.current.release_notes}"
            )
            keywords.add(app_diff.platform.value.lower())

        combined_lower = " ".join(signal_texts).lower()
        if not combined_lower.strip():
            return set()

        if self._taxonomy is not None:
            for plat_cfg in self._taxonomy.platforms:
                for alias in plat_cfg.aliases:
                    if alias.lower() in combined_lower:
                        keywords.add(alias.lower())
                        keywords.add(plat_cfg.name.value.lower())
            for dim_cfg in self._taxonomy.dimensions:
                for kw in dim_cfg.keywords:
                    if kw.lower() in combined_lower:
                        keywords.add(kw.lower())
                        keywords.add(dim_cfg.name.value.lower())

        for cue in _BROAD_STRATEGY_CUES:
            if cue in combined_lower:
                keywords.add(cue)

        for token in _TOKEN_RE.findall(combined_lower):
            if len(token) >= 2:
                keywords.add(token)

        return keywords

    @staticmethod
    def _score_entry(entry: InventoryEntry, signal_keywords: set[str]) -> int:
        if not signal_keywords:
            return 0
        haystack = " ".join(
            [entry.category, entry.relative_parent, entry.filename, *entry.headings]
        ).lower()
        score = 0
        for kw in signal_keywords:
            if kw in haystack:
                # Weight domain/strategy terms higher than generic 2-char tokens
                score += 3 if kw in _BROAD_STRATEGY_CUES or len(kw) >= 4 else 1
        return score

    @staticmethod
    def _format_entry_note(entry: InventoryEntry) -> str:
        loc = f"{entry.relative_parent}/{entry.filename}" if entry.relative_parent else entry.filename
        if entry.headings:
            outline = " | ".join(entry.headings[:5])
            return f"[{entry.category}] {loc} ({entry.file_type}) — 主题大纲: {outline}"
        return f"[{entry.category}] {loc} ({entry.file_type})"

    def build_context(self, bundle: DiffBundle) -> InventoryContext:
        """Scan whitelist roots and select lightweight metadata matching today's signals."""
        if not self._cfg.enabled:
            return InventoryContext(enabled=False)

        entries = self.inspect_inventory()
        if not entries:
            return InventoryContext(enabled=True, total_scanned_files=0)

        signal_keywords = self._extract_signal_keywords(bundle)
        if not signal_keywords:
            return InventoryContext(
                enabled=True,
                total_scanned_files=len(entries),
                matched_entries=[],
                summary_notes=[],
            )

        scored: list[tuple[int, int, InventoryEntry]] = []
        for idx, entry in enumerate(entries):
            sc = self._score_entry(entry, signal_keywords)
            if sc > 0:
                scored.append((sc, -idx, entry))

        scored.sort(reverse=True, key=lambda item: (item[0], item[1]))
        selected = [item[2] for item in scored[: self._cfg.max_context_items_for_llm]]
        notes = [self._format_entry_note(e) for e in selected]

        return InventoryContext(
            enabled=True,
            total_scanned_files=len(entries),
            matched_entries=selected,
            summary_notes=notes,
        )
