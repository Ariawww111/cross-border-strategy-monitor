"""Cross-platform CLI entrypoint: `python -m strategy_monitor <run|probe|inspect-inventory>`."""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
import sys

from strategy_monitor.config import load_app_config
from strategy_monitor.context import build_context_provider_from_app_config
from strategy_monitor.core.network import wait_for_network_ready
from strategy_monitor.core.pipeline import run_monitor_pipeline
from strategy_monitor.models import RunStatus


def _ensure_utf8_console() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m strategy_monitor",
        description="Cross-border E-commerce Platform Strategy Monitor Agent (MVP v0.1)",
    )
    parser.add_argument(
        "--config-dir",
        type=Path,
        default=Path("config"),
        help="Path to YAML configuration directory (default: config).",
    )
    parser.add_argument(
        "--no-dotenv",
        action="store_true",
        help="Do not load local .env file (rely solely on process environment variables).",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    # 1. run
    run_parser = subparsers.add_parser(
        "run",
        help="Execute the end-to-end strategy monitoring pipeline.",
    )
    run_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run collection, diff, analysis, and archiving without advancing SQLite baseline or emailing.",
    )
    run_parser.add_argument(
        "--no-email",
        action="store_true",
        help="Skip sending SMTP emails (still writes local Markdown & JSON archives).",
    )
    run_parser.add_argument(
        "--send-email",
        action="store_true",
        help="Allow sending email even when --dry-run is enabled (useful for acceptance checks).",
    )
    run_parser.add_argument(
        "--force-brief",
        action="store_true",
        help="Generate and send a full strategy brief even on the very first run while still committing baseline.",
    )
    run_parser.add_argument(
        "--skip-network-probe",
        action="store_true",
        help="Skip wake-from-sleep network readiness probe before collection.",
    )
    run_parser.add_argument(
        "--disable-inventory",
        action="store_true",
        help="Force NullContextProvider even if inventory.enabled is true in YAML.",
    )

    # 2. probe
    probe_parser = subparsers.add_parser(
        "probe",
        help="Check wake-up network readiness and display enabled source summary.",
    )
    probe_parser.add_argument(
        "--skip-network",
        action="store_true",
        help="Only validate and list configured enabled sources without network probe.",
    )

    # 3. inspect-inventory
    subparsers.add_parser(
        "inspect-inventory",
        help="Scan local whitelist inventory and write data/inventory_map_preview.json.",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8_console()
    parser = build_parser()
    args = parser.parse_args(argv)

    app_config = load_app_config(
        args.config_dir,
        load_dotenv_file=not args.no_dotenv,
    )

    if args.command == "inspect-inventory":
        provider = build_context_provider_from_app_config(app_config)
        entries = provider.inspect_inventory()
        preview_path = app_config.settings.storage.inventory_preview_path
        print(
            f"Inventory inspection complete: enabled={app_config.inventory.enabled} | "
            f"total_entries={len(entries)} | preview={preview_path}"
        )
        for entry in entries[:15]:
            outline = f" ({len(entry.headings)} headings)" if entry.headings else ""
            print(f"  - [{entry.category}] {entry.filename} [{entry.file_type}]{outline}")
        return 0

    if args.command == "probe":
        enabled = app_config.sources.enabled_sources
        print(f"Configured enabled sources: {len(enabled)}")
        if not args.skip_network:
            res = asyncio.run(
                wait_for_network_ready(app_config.settings.network, raise_on_failure=False)
            )
            print(
                f"Network readiness probe: ready={res.ready} | attempts={res.attempts} | "
                f"endpoint={res.endpoint_succeeded or '-'} | last_error={res.last_error or '-'}"
            )
            return 0 if res.ready else 1
        return 0

    if args.command == "run":
        if args.disable_inventory:
            app_config = app_config.model_copy(
                update={
                    "inventory": app_config.inventory.model_copy(update={"enabled": False})
                }
            )
        result = asyncio.run(
            run_monitor_pipeline(
                app_config,
                dry_run=args.dry_run,
                no_email=args.no_email,
                send_email_in_dry_run=args.send_email,
                force_brief=args.force_brief,
                skip_network_probe=args.skip_network_probe,
            )
        )
        if result.status == RunStatus.COMPLETED:
            archive_str = str(result.archive_paths.markdown_path) if result.archive_paths else "-"
            print(
                f"Run completed: run_id={result.run_id} | mode={result.mode.value} | "
                f"severity={result.highest_severity.value} | email_sent={result.email_sent} | "
                f"archive={archive_str}"
            )
            return 0

        print(
            f"Run FAILED: run_id={result.run_id} | alert_sent={result.alert_sent} | "
            f"error={result.error_summary}",
            file=sys.stderr,
        )
        return 1

    return 2
