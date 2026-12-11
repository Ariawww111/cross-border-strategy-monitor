"""Pluggable personalization context package and provider factory."""

from __future__ import annotations

from pathlib import Path

from strategy_monitor.config import AppConfig, InventoryConfig, TaxonomyConfig
from strategy_monitor.context.base import ContextProvider, NullContextProvider
from strategy_monitor.context.local_inventory import (
    LocalInventoryProvider,
    extract_markdown_headings,
    extract_txt_outline_headings,
)


def build_context_provider(
    inventory_cfg: InventoryConfig,
    *,
    taxonomy_cfg: TaxonomyConfig | None = None,
    preview_output_path: Path | None = None,
) -> ContextProvider:
    """Mount ``LocalInventoryProvider`` when enabled, otherwise ``NullContextProvider``."""
    if not inventory_cfg.enabled:
        return NullContextProvider()
    return LocalInventoryProvider(
        inventory_cfg,
        taxonomy_cfg=taxonomy_cfg,
        preview_output_path=preview_output_path,
    )


def build_context_provider_from_app_config(app_config: AppConfig) -> ContextProvider:
    """Convenience factory wiring ``AppConfig`` inventory, taxonomy, and preview path."""
    return build_context_provider(
        app_config.inventory,
        taxonomy_cfg=app_config.taxonomy,
        preview_output_path=app_config.settings.storage.inventory_preview_path,
    )


__all__ = [
    "ContextProvider",
    "LocalInventoryProvider",
    "NullContextProvider",
    "build_context_provider",
    "build_context_provider_from_app_config",
    "extract_markdown_headings",
    "extract_txt_outline_headings",
]
