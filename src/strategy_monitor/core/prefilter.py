"""Config-driven two-stage local keyword prefilter for news/official items."""

from __future__ import annotations

from dataclasses import dataclass
import logging
import re

from strategy_monitor.config import TaxonomyConfig
from strategy_monitor.models import ConfidenceTier, PlatformName, PreFilterMode, RawItem

logger = logging.getLogger(__name__)


def _compile_term_pattern(term: str) -> re.Pattern[str]:
    """Compile boundary-aware case-insensitive pattern for mixed ASCII/CJK terms."""
    cleaned = term.strip()
    starts_ascii = cleaned[0].isascii() and cleaned[0].isalnum()
    ends_ascii = cleaned[-1].isascii() and cleaned[-1].isalnum()
    prefix = r"(?<![a-z0-9])" if starts_ascii else ""
    suffix = r"(?![a-z0-9])" if ends_ascii else ""
    return re.compile(f"{prefix}{re.escape(cleaned)}{suffix}", re.IGNORECASE)


@dataclass(frozen=True)
class PreFilterDecision:
    """Outcome of applying local prefilter rules to a single item."""

    kept: bool
    reason: str
    matched_platforms: tuple[PlatformName, ...] = ()
    matched_terms: tuple[str, ...] = ()


class LocalPreFilter:
    """Local keyword prefilter supporting three modes defined in TDD Section 3.2:

    - ``none``: vertical cross-border & official sources (keep all, still tag platforms).
    - ``platform_strict``: strict cross-border anchor mode (for 36Kr Chuhai) that blocks
      domestic e-commerce (including standalone 拼多多) and non-ecommerce overseas news.
    - ``platform_or_crossborder``: general business/tech media mode (Huxiu, TMTPost,
      Leiphone, Tech in Asia) that additionally passes cross-border competitive topics
      such as 出海四小龙 / Amazon Haul while dropping irrelevant noise.
    """

    def __init__(self, taxonomy: TaxonomyConfig) -> None:
        self._taxonomy = taxonomy
        rules = taxonomy.prefilter_rules

        self._ignored_prefix_patterns = [
            re.compile(re.escape(prefix), re.IGNORECASE)
            for prefix in rules.ignored_source_prefixes
            if prefix.strip()
        ]
        self._platform_patterns: list[tuple[PlatformName, list[tuple[str, re.Pattern[str]]]]] = [
            (
                platform_cfg.name,
                [(alias, _compile_term_pattern(alias)) for alias in platform_cfg.aliases],
            )
            for platform_cfg in taxonomy.platforms
        ]
        self._ambiguous_rules = [
            (
                rule.term,
                _compile_term_pattern(rule.term),
                rule.mapped_platform,
                [(ctx, _compile_term_pattern(ctx)) for ctx in rule.required_context_terms],
            )
            for rule in rules.ambiguous_brand_rules
        ]
        self._direct_pass_patterns = [
            (term, _compile_term_pattern(term)) for term in rules.direct_pass_crossborder_terms
        ]
        self._anchor_patterns = [
            (term, _compile_term_pattern(term)) for term in rules.crossborder_anchors
        ]
        self._strategy_patterns = [
            (term, _compile_term_pattern(term)) for term in rules.ecommerce_strategy_terms
        ]
        self._general_extra_patterns = [
            (term, _compile_term_pattern(term)) for term in rules.general_media_extra_terms
        ]
        self._domestic_exclusion_patterns = [
            (term, _compile_term_pattern(term)) for term in rules.domestic_ecommerce_exclusions
        ]
        self._non_ecom_exclusion_patterns = [
            (term, _compile_term_pattern(term)) for term in rules.non_ecommerce_chuhai_exclusions
        ]
        self._entertainment_blacklist_patterns = [
            (term, _compile_term_pattern(term)) for term in rules.entertainment_blacklist_terms
        ]
        self._l3_url_patterns = [
            (pat.strip(), re.compile(re.escape(pat.strip()), re.IGNORECASE))
            for pat in rules.l3_downgrade_url_patterns
            if pat.strip()
        ]
        self._l3_text_cue_patterns = [
            (term, _compile_term_pattern(term)) for term in rules.l3_downgrade_text_cues if term.strip()
        ]

    def classify_confidence_tier(self, item: RawItem) -> tuple[ConfidenceTier, str | None]:
        """Downgrade UGC/forum URLs or unverified rumor text cues to ``L3_自媒体传闻``."""
        url_str = (item.url or "").strip()
        for pat_str, pat in self._l3_url_patterns:
            if pat.search(url_str):
                return (ConfidenceTier.L3_RUMOR, f"url:{pat_str}")

        if item.confidence_tier != ConfidenceTier.L1_OFFICIAL:
            combined = f"{item.title} {item.summary}".strip()
            for cue, cue_pat in self._l3_text_cue_patterns:
                if cue_pat.search(combined):
                    return (ConfidenceTier.L3_RUMOR, f"text:{cue}")

        return (item.confidence_tier, None)

    def _clean_text(self, title: str, summary: str) -> str:
        text = f"{title} {summary}".strip()
        for pat in self._ignored_prefix_patterns:
            text = pat.sub(" ", text)
        return re.sub(r"\s+", " ", text).strip()

    @staticmethod
    def _find_matches(
        text: str, patterns: list[tuple[str, re.Pattern[str]]]
    ) -> list[str]:
        return [term for term, pat in patterns if pat.search(text)]

    def detect_platforms(self, text: str) -> tuple[list[PlatformName], list[str], bool]:
        """Detect explicit target platforms and contextual ambiguous brands.

        Returns ``(matched_platforms, matched_terms, has_uncontextualized_ambiguous_brand)``.
        """
        matched_platforms: list[PlatformName] = []
        matched_terms: list[str] = []

        for platform_name, alias_patterns in self._platform_patterns:
            hits = self._find_matches(text, alias_patterns)
            if hits:
                matched_platforms.append(platform_name)
                matched_terms.extend(hits)

        uncontextualized_ambiguous = False
        for term, term_pat, mapped_platform, ctx_patterns in self._ambiguous_rules:
            if not term_pat.search(text):
                continue
            ctx_hits = self._find_matches(text, ctx_patterns)
            if ctx_hits:
                matched_terms.append(f"{term}+{ctx_hits[0]}")
                if mapped_platform is not None and mapped_platform not in matched_platforms:
                    matched_platforms.append(mapped_platform)
            else:
                uncontextualized_ambiguous = True

        return (matched_platforms, matched_terms, uncontextualized_ambiguous)

    def evaluate_text(
        self, title: str, summary: str, mode: PreFilterMode
    ) -> PreFilterDecision:
        """Evaluate whether an item with given title/summary passes the specified mode."""
        cleaned = self._clean_text(title, summary)
        platforms, platform_terms, has_bare_ambiguous = self.detect_platforms(cleaned)

        if mode in (PreFilterMode.NONE, PreFilterMode.NOT_APPLICABLE):
            return PreFilterDecision(
                kept=True,
                reason="mode_none_pass",
                matched_platforms=tuple(platforms),
                matched_terms=tuple(platform_terms),
            )

        if mode == PreFilterMode.ENTERTAINMENT_BLACKLIST:
            # Never false-kill items that carry explicit target platform or e-commerce signals
            direct_hits = self._find_matches(cleaned, self._direct_pass_patterns)
            strategy_hits = self._find_matches(cleaned, self._strategy_patterns)
            if platforms or platform_terms or direct_hits or strategy_hits:
                return PreFilterDecision(
                    kept=True,
                    reason="blacklist_mode_kept_commerce_signal",
                    matched_platforms=tuple(platforms),
                    matched_terms=tuple(platform_terms or direct_hits or strategy_hits),
                )
            ent_hits = self._find_matches(cleaned, self._entertainment_blacklist_patterns)
            if ent_hits:
                return PreFilterDecision(
                    kept=False,
                    reason="rejected_entertainment_blacklist",
                    matched_terms=tuple(ent_hits),
                )
            return PreFilterDecision(
                kept=True,
                reason="blacklist_mode_pass",
                matched_platforms=tuple(platforms),
            )

        # 1. Explicit 5-platform hit (or ambiguous brand with confirmed cross-border context)
        if platforms or platform_terms:
            return PreFilterDecision(
                kept=True,
                reason="matched_target_platform",
                matched_platforms=tuple(platforms),
                matched_terms=tuple(platform_terms),
            )

        # 2. Strong unambiguous cross-border e-commerce strategy terms
        direct_hits = self._find_matches(cleaned, self._direct_pass_patterns)
        if direct_hits:
            return PreFilterDecision(
                kept=True,
                reason="matched_direct_crossborder_term",
                matched_platforms=(),
                matched_terms=tuple(direct_hits),
            )

        # 3. General commercial media extra cross-border competition topics
        if mode == PreFilterMode.PLATFORM_OR_CROSSBORDER:
            extra_hits = self._find_matches(cleaned, self._general_extra_patterns)
            if extra_hits:
                return PreFilterDecision(
                    kept=True,
                    reason="matched_general_media_extra",
                    matched_platforms=(),
                    matched_terms=tuple(extra_hits),
                )

        # 4. Block non-ecommerce overseas noise & domestic e-commerce noise before weak anchor pairing
        non_ecom_hits = self._find_matches(cleaned, self._non_ecom_exclusion_patterns)
        if non_ecom_hits:
            return PreFilterDecision(
                kept=False,
                reason="rejected_non_ecommerce_chuhai",
                matched_terms=tuple(non_ecom_hits),
            )

        domestic_hits = self._find_matches(cleaned, self._domestic_exclusion_patterns)
        if domestic_hits:
            return PreFilterDecision(
                kept=False,
                reason="rejected_domestic_ecommerce",
                matched_terms=tuple(domestic_hits),
            )

        # 5. Reject bare ambiguous domestic brands (e.g., standalone 拼多多 without cross-border cue)
        if has_bare_ambiguous:
            return PreFilterDecision(
                kept=False,
                reason="rejected_ambiguous_brand_without_context",
            )

        # 6. Cross-border anchor + e-commerce strategy co-occurrence
        anchor_hits = self._find_matches(cleaned, self._anchor_patterns)
        strategy_hits = self._find_matches(cleaned, self._strategy_patterns)
        if anchor_hits and strategy_hits:
            return PreFilterDecision(
                kept=True,
                reason="matched_anchor_and_strategy",
                matched_terms=tuple([anchor_hits[0], strategy_hits[0]]),
            )

        return PreFilterDecision(
            kept=False,
            reason="rejected_no_crossborder_signal",
        )

    def filter_items(
        self,
        items: list[RawItem],
        mode: PreFilterMode,
        *,
        source_id: str = "",
        source_name: str = "",
    ) -> tuple[list[RawItem], int]:
        """Filter items according to ``mode`` and populate ``matched_platforms`` on kept items.

        Items dropped by ``entertainment_blacklist`` are logged at INFO level for false-positive
        spot checks. Returns ``(kept_items, filtered_out_count)``.
        """
        kept: list[RawItem] = []
        filtered_out = 0
        for item in items:
            decision = self.evaluate_text(item.title, item.summary, mode)
            if decision.kept:
                new_tier, downgrade_reason = self.classify_confidence_tier(item)
                updates: dict[str, object] = {
                    "matched_platforms": list(decision.matched_platforms),
                }
                if new_tier != item.confidence_tier:
                    updates["confidence_tier"] = new_tier
                    logger.info(
                        "[PREFILTER-L3-DOWNGRADE] %s -> %s (%s) | title=%s | url=%s",
                        item.confidence_tier.value,
                        new_tier.value,
                        downgrade_reason,
                        item.title,
                        item.url,
                    )
                enriched = item.model_copy(update=updates)
                kept.append(enriched)
            else:
                filtered_out += 1
                if mode == PreFilterMode.ENTERTAINMENT_BLACKLIST:
                    src_id = source_id or item.source_id
                    src_name = source_name or item.source_name
                    logger.info(
                        "[PREFILTER-BLACKLIST] Intercepted entertainment item | "
                        "source=%s (%s) | matched=%s | title=%s | url=%s",
                        src_id,
                        src_name,
                        ",".join(decision.matched_terms),
                        item.title,
                        item.url,
                    )
        return (kept, filtered_out)
