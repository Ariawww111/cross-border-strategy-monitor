"""End-to-end monitor pipeline orchestrator with transactional anti-miss and failure alerting."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sys
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from strategy_monitor.config import AppConfig
from strategy_monitor.context import ContextProvider, build_context_provider_from_app_config
from strategy_monitor.core.analyzer import LLMChatClient, StrategyAnalyzer
from strategy_monitor.core.archiver import ArchivePaths, LocalArchiver, write_critical_error_file
from strategy_monitor.core.collectors import all_cn_fallback_failed, collect_all_sources
from strategy_monitor.core.diff_engine import DualTrackDiffEngine
from strategy_monitor.core.network import DualChannelHttpClient, wait_for_network_ready
from strategy_monitor.core.notifier import SMTPNotifier
from strategy_monitor.core.renderer import BriefRenderer
from strategy_monitor.core.storage import StateStorage
from strategy_monitor.models import (
    BriefReport,
    DiffBundle,
    InventoryContext,
    RunMode,
    RunStatus,
    SeverityLevel,
)

logger = logging.getLogger(__name__)


def resolve_local_now(tz_name: str = "Asia/Shanghai") -> datetime:
    """Return timezone-aware local datetime with safe fallback when OS lacks tzdata."""
    try:
        return datetime.now(ZoneInfo(tz_name))
    except (ZoneInfoNotFoundError, KeyError):
        if tz_name == "Asia/Shanghai":
            return datetime.now(timezone(timedelta(hours=8)))
        return datetime.now().astimezone()


def configure_logging(log_dir: Path, *, level: int = logging.INFO) -> Path:
    """Configure UTF-8 rolling file logging under ``log_dir/monitor.log``."""
    target_dir = Path(log_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    log_path = target_dir / "monitor.log"

    pkg_logger = logging.getLogger("strategy_monitor")
    pkg_logger.setLevel(level)

    resolved_target = str(log_path.resolve())
    has_file_handler = any(
        isinstance(h, RotatingFileHandler)
        and getattr(h, "baseFilename", "") == resolved_target
        for h in pkg_logger.handlers
    )
    if not has_file_handler:
        fh = RotatingFileHandler(
            log_path,
            maxBytes=5 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        fh.setLevel(level)
        fh.setFormatter(
            logging.Formatter("%(asctime)s | %(levelname)-7s | %(name)s | %(message)s")
        )
        pkg_logger.addHandler(fh)

    has_console = any(
        isinstance(h, logging.StreamHandler) and not isinstance(h, RotatingFileHandler)
        for h in pkg_logger.handlers
    )
    if not has_console:
        ch = logging.StreamHandler(sys.stdout)
        ch.setLevel(level)
        ch.setFormatter(logging.Formatter("%(levelname)-7s | %(message)s"))
        pkg_logger.addHandler(ch)

    return log_path


@dataclass(frozen=True)
class PipelineRunResult:
    """Structured outcome returned by ``run_monitor_pipeline``."""

    run_id: str
    mode: RunMode
    status: RunStatus
    highest_severity: SeverityLevel = SeverityLevel.ROUTINE
    email_sent: bool = False
    alert_sent: bool = False
    archive_paths: ArchivePaths | None = None
    report: BriefReport | None = None
    bundle: DiffBundle | None = None
    error_summary: str = ""
    critical_alert_path: Path | None = None


async def run_monitor_pipeline(
    app_config: AppConfig,
    *,
    dry_run: bool = False,
    no_email: bool = False,
    send_email_in_dry_run: bool = False,
    force_brief: bool = False,
    skip_network_probe: bool = False,
    http_client: DualChannelHttpClient | None = None,
    llm_client: LLMChatClient | None = None,
    context_provider: ContextProvider | None = None,
    notifier: SMTPNotifier | None = None,
    now_local: datetime | None = None,
) -> PipelineRunResult:
    """Execute end-to-end monitoring pipeline with transactional safety and alert fallback."""
    storage_cfg = app_config.settings.storage
    notif_cfg = app_config.settings.notification
    log_path = configure_logging(storage_cfg.log_dir)

    local_now = now_local or resolve_local_now(app_config.settings.schedule.timezone)
    report_date = local_now.strftime("%Y-%m-%d")

    storage = StateStorage(storage_cfg.sqlite_path)
    diff_engine = DualTrackDiffEngine(storage)
    renderer = BriefRenderer(notif_cfg)
    archiver = LocalArchiver(storage_cfg.archive_dir)
    active_notifier = notifier or SMTPNotifier(app_config.env)

    stage = "storage_init"
    run_id = "uninitialized"
    run_mode = RunMode.DRY_RUN if dry_run else RunMode.BASELINE
    run_started = False

    try:
        storage.initialize()
        run_mode, _ = diff_engine.determine_run_mode(dry_run=dry_run)
        run_rec = storage.start_run(mode=run_mode, started_at=local_now)
        run_id = run_rec.run_id
        run_started = True
        logger.info("Started monitor run_id=%s mode=%s date=%s", run_id, run_mode.value, report_date)

        # 1. Wake-from-sleep network readiness probe
        if not skip_network_probe:
            stage = "network_probe"
            probe_res = await wait_for_network_ready(app_config.settings.network)
            logger.info(
                "Network ready on attempt %d (%s)",
                probe_res.attempts,
                probe_res.endpoint_succeeded,
            )

        # 2. Four-layer concurrent collection & local keyword prefilter
        stage = "collection"
        batch = await collect_all_sources(
            app_config,
            http_client=http_client,
            now_utc=local_now.astimezone(timezone.utc),
        )
        if all_cn_fallback_failed(batch.source_health, app_config.sources):
            raise RuntimeError(
                "All enabled L1 native CN direct fallback sources failed; aborting run."
            )

        # 3. Dual-track diff (read-only against SQLite; baseline NOT advanced yet)
        stage = "diff"
        bundle = diff_engine.compute_diff(batch, dry_run=dry_run)
        logger.info(
            "Diff computed: mode=%s new_articles=%d substantive_apps=%d routine_apps=%d duplicates=%d",
            bundle.run_mode.value,
            len(bundle.new_articles),
            len(bundle.substantive_app_diffs),
            len(bundle.routine_app_diffs),
            bundle.duplicate_count,
        )

        # 4. Branch: Baseline First-Run vs Strategy Brief Analysis
        if bundle.run_mode == RunMode.BASELINE and not force_brief:
            stage = "render_archive"
            rendered = renderer.render_baseline_confirmation(
                bundle,
                report_date=report_date,
                run_id=run_id,
            )
            archive_paths = archiver.archive_run(
                run_id=run_id,
                report_date=report_date,
                markdown_content=rendered.markdown_body,
                bundle=bundle,
                report=None,
                inventory_ctx=None,
                timestamp=local_now,
            )

            email_sent = False
            if notif_cfg.email_enabled and notif_cfg.send_baseline_email and not no_email:
                stage = "email_delivery"
                active_notifier.send(rendered)
                email_sent = True

            stage = "db_commit"
            storage.commit_run_state(
                run_id,
                bundle,
                highest_severity=SeverityLevel.ROUTINE,
                email_sent=email_sent,
                archive_dir=str(archive_paths.archive_dir),
                finished_at=local_now,
            )
            logger.info("Baseline run %s committed successfully (email_sent=%s).", run_id, email_sent)
            return PipelineRunResult(
                run_id=run_id,
                mode=bundle.run_mode,
                status=RunStatus.COMPLETED,
                highest_severity=SeverityLevel.ROUTINE,
                email_sent=email_sent,
                archive_paths=archive_paths,
                report=None,
                bundle=bundle,
            )

        # 4b. Incremental / Dry-Run / Force-Brief -> Pluggable Context + LLM Strategy Analysis
        stage = "context"
        active_ctx_provider = context_provider or build_context_provider_from_app_config(app_config)
        inventory_ctx: InventoryContext = active_ctx_provider.build_context(bundle)
        logger.info(
            "Context provider finished: enabled=%s scanned=%d matched=%d",
            inventory_ctx.enabled,
            inventory_ctx.total_scanned_files,
            len(inventory_ctx.matched_entries),
        )

        stage = "analysis"
        analyzer = StrategyAnalyzer(app_config, llm_client=llm_client)
        report = await analyzer.analyze(
            bundle,
            inventory_ctx=inventory_ctx,
            report_date=report_date,
            run_id=run_id,
        )

        stage = "render_archive"
        rendered = renderer.render_brief(report)
        archive_paths = archiver.archive_run(
            run_id=run_id,
            report_date=report_date,
            markdown_content=rendered.markdown_body,
            bundle=bundle,
            report=report,
            inventory_ctx=inventory_ctx,
            timestamp=local_now,
        )

        should_send_email = (
            notif_cfg.email_enabled
            and not no_email
            and (not dry_run or send_email_in_dry_run)
        )
        email_sent = False
        if should_send_email:
            stage = "email_delivery"
            active_notifier.send(rendered)
            email_sent = True

        stage = "db_commit"
        storage.commit_run_state(
            run_id,
            bundle,
            highest_severity=report.highest_severity,
            email_sent=email_sent,
            archive_dir=str(archive_paths.archive_dir),
            finished_at=local_now,
        )
        logger.info(
            "Monitor run %s completed (mode=%s severity=%s email_sent=%s).",
            run_id,
            bundle.run_mode.value,
            report.highest_severity.value,
            email_sent,
        )
        return PipelineRunResult(
            run_id=run_id,
            mode=bundle.run_mode,
            status=RunStatus.COMPLETED,
            highest_severity=report.highest_severity,
            email_sent=email_sent,
            archive_paths=archive_paths,
            report=report,
            bundle=bundle,
        )

    except Exception as exc:  # noqa: BLE001
        err_msg = f"[{stage}] {type(exc).__name__}: {exc}"
        logger.exception("Monitor pipeline failed at stage=%s: %s", stage, exc)

        if run_started:
            try:
                storage.fail_run(run_id, error_summary=err_msg, finished_at=local_now)
            except Exception:  # noqa: BLE001
                logger.exception("Failed to record failed status in SQLite for run_id=%s", run_id)

        alert_sent = False
        critical_path: Path | None = None
        if notif_cfg.send_alert_email_on_failure and not dry_run and not no_email:
            alert_email = renderer.render_failure_alert(
                run_id=run_id,
                stage=stage,
                error_summary=err_msg,
                log_file=str(log_path),
                report_date=report_date,
            )
            try:
                active_notifier.send(alert_email)
                alert_sent = True
            except Exception as smtp_exc:  # noqa: BLE001
                logger.error("Failure alert email could not be sent: %s", smtp_exc)
                critical_path = write_critical_error_file(
                    storage_cfg.log_dir,
                    run_id=run_id,
                    stage=stage,
                    error_summary=err_msg,
                    smtp_error=f"{type(smtp_exc).__name__}: {smtp_exc}",
                    timestamp=local_now,
                )
        else:
            critical_path = write_critical_error_file(
                storage_cfg.log_dir,
                run_id=run_id,
                stage=stage,
                error_summary=err_msg,
                timestamp=local_now,
            )

        return PipelineRunResult(
            run_id=run_id,
            mode=run_mode,
            status=RunStatus.FAILED,
            highest_severity=SeverityLevel.ROUTINE,
            email_sent=False,
            alert_sent=alert_sent,
            error_summary=err_msg,
            critical_alert_path=critical_path,
        )
