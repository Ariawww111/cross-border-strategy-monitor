"""Local dual-format archiver (Markdown brief + full JSON snapshot) & critical alert fallback."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path
from typing import Any

from strategy_monitor.models import BriefReport, DiffBundle, InventoryContext, utc_now


@dataclass(frozen=True)
class ArchivePaths:
    """Persisted archive directory and artifact file paths for a run."""

    archive_dir: Path
    markdown_path: Path
    snapshot_path: Path


class LocalArchiver:
    """Writes ``brief_HHMMSS.md`` and ``snapshot_HHMMSS.json`` under ``archive_root/YYYY-MM-DD/``."""

    def __init__(self, archive_root: Path) -> None:
        self._root = Path(archive_root)

    def archive_run(
        self,
        *,
        run_id: str,
        report_date: str,
        markdown_content: str,
        bundle: DiffBundle,
        report: BriefReport | None = None,
        inventory_ctx: InventoryContext | None = None,
        timestamp: datetime | None = None,
    ) -> ArchivePaths:
        """Persist Markdown report and structured JSON snapshot atomically with UTF-8 encoding."""
        now = timestamp or utc_now()
        time_tag = now.strftime("%H%M%S")
        day_dir = self._root / report_date
        day_dir.mkdir(parents=True, exist_ok=True)

        md_path = day_dir / f"brief_{time_tag}.md"
        snap_path = day_dir / f"snapshot_{time_tag}.json"

        snapshot_payload: dict[str, Any] = {
            "run_id": run_id,
            "report_date": report_date,
            "archived_at": now.isoformat(),
            "run_mode": bundle.run_mode.value,
            "diff_bundle": bundle.model_dump(mode="json"),
            "brief_report": report.model_dump(mode="json") if report is not None else None,
            "inventory_context": (
                inventory_ctx.model_dump(mode="json") if inventory_ctx is not None else None
            ),
        }

        md_path.write_text(markdown_content, encoding="utf-8")
        snap_path.write_text(
            json.dumps(snapshot_payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return ArchivePaths(
            archive_dir=day_dir,
            markdown_path=md_path,
            snapshot_path=snap_path,
        )


def write_critical_error_file(
    log_dir: Path,
    *,
    run_id: str,
    stage: str,
    error_summary: str,
    smtp_error: str = "",
    timestamp: datetime | None = None,
) -> Path:
    """Write a high-priority local error marker when even SMTP failure alerting cannot run."""
    now = timestamp or utc_now()
    target_dir = Path(log_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    alert_path = target_dir / f"critical_alert_{now.strftime('%Y%m%d_%H%M%S')}.txt"
    lines = [
        f"CRITICAL MONITOR FAILURE ({now.isoformat()})",
        f"Run ID: {run_id}",
        f"Stage: {stage}",
        f"Error Summary: {error_summary}",
    ]
    if smtp_error:
        lines.append(f"Alert Email Error: {smtp_error}")
    alert_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return alert_path
