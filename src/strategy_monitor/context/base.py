"""Abstract protocol and null implementation for pluggable personalization context."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from strategy_monitor.models import DiffBundle, InventoryContext, InventoryEntry


@runtime_checkable
class ContextProvider(Protocol):
    """Pluggable interface supplying optional personal/team background metadata.

    Core pipeline modules depend strictly on this protocol so disabling local inventory
    or migrating to Linux cloud containers requires zero changes in core code.
    """

    def inspect_inventory(self) -> list[InventoryEntry]:
        """Scan configured inventory and return privacy-safe metadata entries."""

    def build_context(self, bundle: DiffBundle) -> InventoryContext:
        """Match today's incremental signals against inventory metadata."""


class NullContextProvider:
    """No-op provider mounted when local inventory is disabled or running in cloud."""

    def inspect_inventory(self) -> list[InventoryEntry]:
        return []

    def build_context(self, bundle: DiffBundle) -> InventoryContext:
        return InventoryContext(
            enabled=False,
            total_scanned_files=0,
            matched_entries=[],
            summary_notes=[],
        )
