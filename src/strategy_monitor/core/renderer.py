"""Jinja2 dual-format renderer (HTML email + plain text fallback + Markdown archive)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from strategy_monitor.config import NotificationConfig
from strategy_monitor.core.analyzer import format_source_health_summary
from strategy_monitor.models import AppChangeKind, BriefReport, DiffBundle

_TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"


@dataclass(frozen=True)
class RenderedEmail:
    """Rendered email payload with HTML, plain-text fallback, and Markdown archive text."""

    subject: str
    html_body: str
    plain_text_body: str
    markdown_body: str = ""


class BriefRenderer:
    """Single-source Jinja2 renderer producing HTML email, plain text, and Markdown."""

    def __init__(
        self,
        notification_cfg: NotificationConfig,
        *,
        templates_dir: Path | None = None,
    ) -> None:
        self._notif_cfg = notification_cfg
        tpl_dir = templates_dir or _TEMPLATES_DIR
        self._env = Environment(
            loader=FileSystemLoader(str(tpl_dir)),
            autoescape=select_autoescape(["html", "html.j2", "xml"]),
            trim_blocks=True,
            lstrip_blocks=True,
        )

    def _prefix(self, key: str, default: str) -> str:
        return self._notif_cfg.subject_prefix_map.get(key, default)

    def render_brief(self, report: BriefReport) -> RenderedEmail:
        """Render full 5-section platform strategy brief into HTML + plain text + Markdown."""
        sev_key = report.highest_severity.value
        prefix = self._prefix(sev_key, f"[{sev_key}]")
        subject = f"{prefix} 跨境电商平台策略简报 ({report.report_date})"
        substantive_apps = [
            d for d in report.app_diffs if d.change_kind == AppChangeKind.SUBSTANTIVE
        ]

        context = {
            "subject": subject,
            "report": report,
            "severity_badge": report.highest_severity.display_label,
            "substantive_apps": substantive_apps,
        }
        html_body = self._env.get_template("email_brief.html.j2").render(**context)
        markdown_body = self._env.get_template("brief.md.j2").render(**context)
        return RenderedEmail(
            subject=subject,
            html_body=html_body,
            plain_text_body=markdown_body,
            markdown_body=markdown_body,
        )

    def render_baseline_confirmation(
        self,
        bundle: DiffBundle,
        *,
        report_date: str,
        run_id: str,
    ) -> RenderedEmail:
        """Render first-run baseline confirmation email and Markdown archive note."""
        prefix = self._prefix("baseline", "[基线已建立]")
        subject = f"{prefix} 跨境电商平台策略监测初始化完成 ({report_date})"
        health_summary = format_source_health_summary(bundle.source_health)

        context = {
            "subject": subject,
            "report_date": report_date,
            "run_id": run_id,
            "source_health_summary": health_summary,
            "article_count": len(bundle.new_articles),
            "filtered_out_count": bundle.filtered_out_count,
            "app_count": len(bundle.app_diffs),
            "app_diffs": bundle.app_diffs,
        }
        html_body = self._env.get_template("email_baseline.html.j2").render(**context)

        md_lines = [
            f"# {subject}",
            "",
            f"- **运行编号**：`{run_id}`",
            f"- **日期**：{report_date}",
            f"- **信源健康度**：{health_summary}",
            f"- **初始文章指纹基线**：{len(bundle.new_articles)} 条（预筛过滤 {bundle.filtered_out_count} 条）",
            f"- **初始 L3 App 基线**：{len(bundle.app_diffs)} 个",
            "",
            "系统已建立历史基线，未对存量旧闻进行 P0/P1 分级轰炸。下次运行起将自动进入常规增量策略监测。",
            "",
        ]
        if bundle.app_diffs:
            md_lines.append("## L3 App 初始基线")
            md_lines.append("")
            for d in bundle.app_diffs:
                md_lines.append(
                    f"- **{d.platform.value}** | {d.current.track_name} (`v{d.current.version}`)"
                )
            md_lines.append("")

        markdown_body = "\n".join(md_lines)
        return RenderedEmail(
            subject=subject,
            html_body=html_body,
            plain_text_body=markdown_body,
            markdown_body=markdown_body,
        )

    def render_failure_alert(
        self,
        *,
        run_id: str,
        stage: str,
        error_summary: str,
        log_file: str,
        report_date: str,
    ) -> RenderedEmail:
        """Render core-pipeline failure alert email (anti-silent-failure guardrail)."""
        prefix = self._prefix("alert", "[运行异常告警]")
        subject = f"{prefix} 跨境电商平台策略监测执行失败 ({report_date})"

        context = {
            "subject": subject,
            "report_date": report_date,
            "run_id": run_id,
            "stage": stage,
            "error_summary": error_summary,
            "log_file": log_file,
        }
        html_body = self._env.get_template("email_alert.html.j2").render(**context)
        plain_text = (
            f"{subject}\n\n"
            f"运行编号: {run_id}\n"
            f"异常阶段: {stage}\n"
            f"错误摘要: {error_summary}\n"
            f"日志文件: {log_file}\n\n"
            "事务保护已生效：SQLite 已读基线未推进，修复后重跑不会漏报当日动态。\n"
        )
        return RenderedEmail(
            subject=subject,
            html_body=html_body,
            plain_text_body=plain_text,
            markdown_body=plain_text,
        )
