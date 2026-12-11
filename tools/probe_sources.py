"""Configuration-driven, OS-agnostic data source probe tool for MVP v0.1.

Tests reachability (direct vs explicit HTTP proxy), validates payload format
(catching HTTP 200 WAF/HTML disguises), measures update cadence & freshness,
and evaluates signal quality across L1 / L1+ / L2 / L3 candidate sources.
"""

from __future__ import annotations

import argparse
import asyncio
import calendar
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
from pathlib import Path
import re
import socket
import time
from typing import Any, Literal
from urllib.parse import urljoin

from bs4 import BeautifulSoup
import feedparser
import httpx
from pydantic import BaseModel, Field
import yaml

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "application/rss+xml, application/atom+xml, application/xml, "
        "text/xml, application/json, text/html;q=0.9, */*;q=0.8"
    ),
}

LayerType = Literal["L1", "L1+", "L2", "L3"]
ParserType = Literal["rss", "itunes_json", "html_shein_newsroom", "html_letschuhai"]
RoleType = Literal["recommended", "optional", "rejected_control"]
PreFilterMode = Literal["none", "platform_or_crossborder", "platform_strict", "not_applicable"]
ProbeStatus = Literal[
    "ok",
    "http_error",
    "waf_or_invalid_format",
    "empty_items",
    "network_error",
    "skipped",
]

BOILERPLATE_PATTERNS = [
    r"^bug fixes[,.\s]*(and|&)?[,.\s]*(performance|stability|user experience)[a-z\s,.!]*$",
    r"we're frequently updating the app in order to give you the best experience",
    r"we're committed to providing you with the best shopping experience",
    r"we've fixed some issues and made performance improvements to provide you with a better experience",
    r"^sharing your favou?rite tiktok content with friends is now a lot easier\.?$",
]


class ProbeSettings(BaseModel):
    timeout_seconds: float = 12.0
    default_proxy_url: str | None = "http://127.0.0.1:7897"
    platform_keywords: list[str] = Field(default_factory=list)


class CandidateSource(BaseModel):
    id: str
    name: str
    layer: LayerType
    confidence_tier: str
    parser_type: ParserType
    url: str
    native_cn_direct: bool = True
    candidate_role: RoleType = "recommended"
    pre_filter_mode: PreFilterMode = "none"
    platform: str | None = None
    notes: str = ""


class ProbeConfig(BaseModel):
    probe_settings: ProbeSettings = Field(default_factory=ProbeSettings)
    candidates: list[CandidateSource]


class ParsedEntry(BaseModel):
    title: str
    url: str
    published_at: datetime | None = None
    summary: str = ""
    extra: dict[str, Any] = Field(default_factory=dict)


class TransportProbeOutcome(BaseModel):
    mode: Literal["direct", "proxy"]
    status: ProbeStatus
    http_status: int | None = None
    latency_ms: int | None = None
    content_type: str = ""
    detected_format: str = ""
    item_count: int = 0
    latest_published_at: str | None = None
    age_hours: float | None = None
    update_cadence: str = "未知"
    keyword_hit_count: int = 0
    sample_title: str = ""
    app_meta: dict[str, Any] | None = None
    error_message: str = ""


class SourceProbeResult(BaseModel):
    candidate: CandidateSource
    direct: TransportProbeOutcome
    proxy: TransportProbeOutcome
    recommended_decision: str
    decision_reason: str


class FullProbeReport(BaseModel):
    generated_at_utc: str
    environment_notes: dict[str, Any]
    total_candidates: int
    reachable_count: int
    results: list[SourceProbeResult]


def load_probe_config(config_path: Path) -> ProbeConfig:
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    return ProbeConfig.model_validate(raw)


def is_boilerplate_release_note(notes: str | None) -> bool:
    """Return True if App Store releaseNotes only contain generic bugfix/boilerplate text."""
    if not notes or not notes.strip():
        return True
    cleaned = re.sub(r"\s+", " ", notes.strip()).lower()
    cleaned_no_num = re.sub(r"^recent updates:\s*\d+\.\s*", "", cleaned)
    for pat in BOILERPLATE_PATTERNS:
        if re.search(pat, cleaned_no_num, flags=re.IGNORECASE):
            # Ensure there isn't a second numbered bullet with real feature info
            if "2." not in cleaned:
                return True
    return False


def _parse_datetime_safe(raw_value: Any, struct_time_val: Any = None) -> datetime | None:
    if struct_time_val is not None:
        try:
            ts = calendar.timegm(struct_time_val)
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except Exception:
            pass
    if not raw_value or not isinstance(raw_value, str):
        return None
    text = raw_value.strip()
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        pass
    for iso_candidate in (text.replace("Z", "+00:00"), text):
        try:
            dt = datetime.fromisoformat(iso_candidate)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except Exception:
            pass
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
            return dt
        except Exception:
            pass
    return None


def parse_rss_or_atom(
    raw_text: str, content_type: str = ""
) -> tuple[ProbeStatus, str, list[ParsedEntry], str]:
    parsed = feedparser.parse(raw_text)
    version = (parsed.version or "").strip()
    entries_raw = parsed.entries or []

    if not entries_raw:
        lower_head = raw_text[:1500].lower()
        if "<html" in lower_head or "<!doctype html" in lower_head or "text/html" in content_type.lower():
            return (
                "waf_or_invalid_format",
                "HTML（非有效 RSS/Atom，疑似 JS WAF 拦截或错误页）",
                [],
                "Expected RSS/Atom XML but received HTML document with 0 feed entries",
            )
        if not version:
            return (
                "waf_or_invalid_format",
                "未知格式（无法解析为 RSS/Atom）",
                [],
                "Unrecognized feed format",
            )
        return ("empty_items", f"XML ({version})", [], "Valid XML feed header but 0 entries")

    fmt_label = {
        "rss20": "RSS 2.0",
        "rss10": "RSS 1.0",
        "atom10": "Atom 1.0",
        "atom03": "Atom 0.3",
    }.get(version, f"Feed ({version or 'XML'})")

    entries: list[ParsedEntry] = []
    for item in entries_raw:
        title = (item.get("title") or "").strip()
        link = (item.get("link") or "").strip()
        summary = BeautifulSoup(item.get("summary") or "", "html.parser").get_text(" ", strip=True)[:300]
        dt = _parse_datetime_safe(
            item.get("published") or item.get("updated"),
            item.get("published_parsed") or item.get("updated_parsed"),
        )
        entries.append(ParsedEntry(title=title, url=link, published_at=dt, summary=summary))
    return ("ok", fmt_label, entries, "")


def parse_itunes_json(raw_text: str) -> tuple[ProbeStatus, str, list[ParsedEntry], dict[str, Any] | None, str]:
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        return ("waf_or_invalid_format", "非有效 JSON", [], None, f"JSON decode error: {exc}")

    results = payload.get("results")
    if not isinstance(results, list) or not results:
        return ("empty_items", "iTunes JSON (0 results)", [], None, "iTunes Lookup returned 0 results")

    app = results[0]
    track_name = str(app.get("trackName") or "")
    version = str(app.get("version") or "")
    release_date_raw = str(app.get("currentVersionReleaseDate") or "")
    release_notes = str(app.get("releaseNotes") or "").strip()
    dt = _parse_datetime_safe(release_date_raw)
    boilerplate = is_boilerplate_release_note(release_notes)

    meta = {
        "trackId": app.get("trackId"),
        "bundleId": app.get("bundleId"),
        "trackName": track_name,
        "sellerName": app.get("sellerName"),
        "version": version,
        "releaseDate": release_date_raw,
        "isBoilerplateBugfix": boilerplate,
        "releaseNotesPreview": re.sub(r"\s+", " ", release_notes)[:160],
    }
    entry = ParsedEntry(
        title=f"{track_name} v{version}",
        url=str(app.get("trackViewUrl") or ""),
        published_at=dt,
        summary=release_notes[:300],
        extra=meta,
    )
    return ("ok", "iTunes JSON", [entry], meta, "")


def parse_shein_newsroom_html(
    raw_text: str, base_url: str = "https://www.sheingroup.com"
) -> tuple[ProbeStatus, str, list[ParsedEntry], str]:
    soup = BeautifulSoup(raw_text, "html.parser")
    date_pattern = re.compile(
        r"(January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2},\s+\d{4}"
    )
    seen_urls: set[str] = set()
    entries: list[ParsedEntry] = []

    for anchor in soup.find_all("a", href=True):
        href = anchor["href"].strip()
        if not href.startswith("/newsroom/") or href.rstrip("/") == "/newsroom":
            continue
        full_url = urljoin(base_url, href)
        if full_url in seen_urls:
            continue

        card = anchor.find_parent(["article", "div", "li"])
        card_text = card.get_text(" | ", strip=True) if card else anchor.get_text(" ", strip=True)
        anchor_text = anchor.get_text(" ", strip=True)

        # Pick clean title (ignore 'Read More' links when title link also exists or extract from card)
        parts = [p.strip() for p in card_text.split("|") if p.strip()]
        title = anchor_text if len(anchor_text) > 20 else ""
        if not title:
            candidates = [
                p for p in parts
                if len(p) > 20 and "—" not in p and p.lower() not in {"read more", "learn more"}
            ]
            title = candidates[0] if candidates else ""
        if not title:
            continue

        seen_urls.add(full_url)
        date_match = date_pattern.search(card_text)
        dt = _parse_datetime_safe(date_match.group(0)) if date_match else None
        entries.append(
            ParsedEntry(
                title=title,
                url=full_url,
                published_at=dt,
                summary=card_text[:240],
            )
        )

    if not entries:
        return (
            "waf_or_invalid_format",
            "HTML（未提取到 SHEIN 新闻条目）",
            [],
            "No /newsroom/<slug> cards matched in HTML",
        )
    return ("ok", "SSR HTML (SHEIN Newsroom)", entries, "")


def parse_letschuhai_html(
    raw_text: str, base_url: str = "https://www.letschuhai.com"
) -> tuple[ProbeStatus, str, list[ParsedEntry], str]:
    soup = BeautifulSoup(raw_text, "html.parser")
    slug_pattern = re.compile(r"^/[0-9a-f]{8}$")
    seen: set[str] = set()
    entries: list[ParsedEntry] = []

    for anchor in soup.find_all("a", href=True):
        href = anchor["href"].strip()
        if not slug_pattern.match(href):
            continue
        title = anchor.get_text(" ", strip=True)
        if len(title) < 10:
            continue
        full_url = urljoin(base_url, href)
        if full_url in seen:
            continue
        seen.add(full_url)
        entries.append(ParsedEntry(title=title, url=full_url, published_at=None, summary=title))

    if not entries:
        return ("waf_or_invalid_format", "HTML（未提取到 36氪出海条目）", [], "No article slugs matched")
    return ("ok", "SSR HTML (36氪出海列表)", entries, "")


def estimate_update_cadence(
    entries: list[ParsedEntry],
    parser_type: ParserType,
    now_utc: datetime | None = None,
) -> tuple[str | None, float | None, str]:
    now = now_utc or datetime.now(timezone.utc)
    dated = sorted(
        [e.published_at for e in entries if e.published_at is not None],
        reverse=True,
    )
    if not dated:
        return (None, None, "无显式时间戳（需按抓取首次见时间建基线）")

    latest = dated[0]
    age_hours = round(max(0.0, (now - latest).total_seconds() / 3600.0), 1)
    latest_iso = latest.strftime("%Y-%m-%d %H:%M UTC")

    if parser_type == "itunes_json":
        days = round(age_hours / 24.0, 1)
        return (latest_iso, age_hours, f"按 App 发版周期（最近更新距今 {days} 天）")

    if len(dated) < 2:
        return (latest_iso, age_hours, f"单条时间样本（距今 {age_hours} 小时）")

    span_hours = max(0.1, (dated[0] - dated[-1]).total_seconds() / 3600.0)
    avg_interval_hours = span_hours / (len(dated) - 1)

    if avg_interval_hours <= 3.0:
        daily_est = round(24.0 / avg_interval_hours, 1)
        cadence = f"极高频/实时日更（约 {daily_est} 篇/天）"
    elif avg_interval_hours <= 24.0:
        daily_est = round(24.0 / avg_interval_hours, 1)
        cadence = f"日更级（约 {daily_est} 篇/天）"
    elif avg_interval_hours <= 168.0:
        avg_days = round(avg_interval_hours / 24.0, 1)
        cadence = f"周更/多日更（平均间隔 {avg_days} 天）"
    else:
        avg_days = round(avg_interval_hours / 24.0, 1)
        cadence = f"月更/按需官方发稿（平均间隔 {avg_days} 天）"
    return (latest_iso, age_hours, cadence)


def count_keyword_hits(entries: list[ParsedEntry], keywords: list[str]) -> int:
    if not keywords:
        return 0
    lowered_kw = [k.lower() for k in keywords]
    hits = 0
    for entry in entries:
        haystack = f"{entry.title} {entry.summary}".lower()
        if any(kw in haystack for kw in lowered_kw):
            hits += 1
    return hits


async def probe_single_transport(
    candidate: CandidateSource,
    mode: Literal["direct", "proxy"],
    settings: ProbeSettings,
    proxy_url: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    now_utc: datetime | None = None,
) -> TransportProbeOutcome:
    if mode == "proxy" and not proxy_url and transport is None:
        return TransportProbeOutcome(
            mode="proxy",
            status="skipped",
            error_message="No local proxy URL configured or reachable",
        )

    client_kwargs: dict[str, Any] = {
        "headers": DEFAULT_HEADERS,
        "follow_redirects": True,
        "timeout": httpx.Timeout(settings.timeout_seconds),
        "trust_env": False,
    }
    if transport is not None:
        client_kwargs["transport"] = transport
    elif mode == "proxy" and proxy_url:
        client_kwargs["proxy"] = proxy_url

    start = time.perf_counter()
    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.get(candidate.url)
        latency_ms = int((time.perf_counter() - start) * 1000)
    except Exception as exc:
        latency_ms = int((time.perf_counter() - start) * 1000)
        return TransportProbeOutcome(
            mode=mode,
            status="network_error",
            latency_ms=latency_ms,
            error_message=f"{type(exc).__name__}: {exc}",
        )

    content_type = resp.headers.get("content-type", "")
    if resp.status_code >= 400:
        return TransportProbeOutcome(
            mode=mode,
            status="http_error",
            http_status=resp.status_code,
            latency_ms=latency_ms,
            content_type=content_type,
            detected_format=f"HTTP {resp.status_code}",
            error_message=f"HTTP {resp.status_code}",
        )

    app_meta: dict[str, Any] | None = None
    if candidate.parser_type == "rss":
        status, fmt, entries, err = parse_rss_or_atom(resp.text, content_type)
    elif candidate.parser_type == "itunes_json":
        status, fmt, entries, app_meta, err = parse_itunes_json(resp.text)
    elif candidate.parser_type == "html_shein_newsroom":
        status, fmt, entries, err = parse_shein_newsroom_html(resp.text)
    elif candidate.parser_type == "html_letschuhai":
        status, fmt, entries, err = parse_letschuhai_html(resp.text)
    else:
        status, fmt, entries, err = ("waf_or_invalid_format", "Unsupported", [], "Unsupported parser")

    if status != "ok":
        return TransportProbeOutcome(
            mode=mode,
            status=status,
            http_status=resp.status_code,
            latency_ms=latency_ms,
            content_type=content_type,
            detected_format=fmt,
            error_message=err,
        )

    latest_iso, age_hours, cadence = estimate_update_cadence(
        entries, candidate.parser_type, now_utc=now_utc
    )
    kw_hits = count_keyword_hits(entries, settings.platform_keywords)
    sample_title = entries[0].title[:90] if entries else ""

    return TransportProbeOutcome(
        mode=mode,
        status="ok",
        http_status=resp.status_code,
        latency_ms=latency_ms,
        content_type=content_type,
        detected_format=fmt,
        item_count=len(entries),
        latest_published_at=latest_iso,
        age_hours=age_hours,
        update_cadence=cadence,
        keyword_hit_count=kw_hits,
        sample_title=sample_title,
        app_meta=app_meta,
    )


def evaluate_decision(
    candidate: CandidateSource,
    direct: TransportProbeOutcome,
    proxy: TransportProbeOutcome,
) -> tuple[str, str]:
    best = direct if direct.status == "ok" else (proxy if proxy.status == "ok" else direct)
    if best.status != "ok":
        reason = best.error_message or best.detected_format or best.status
        return ("淘汰", f"不可用（{reason}）")

    if candidate.candidate_role == "rejected_control":
        return ("淘汰（对照组）", candidate.notes or "内容信噪比不达标")

    if candidate.candidate_role == "optional":
        return ("备选可插拔", candidate.notes or "格式可用，可按需开启")

    if candidate.native_cn_direct:
        return ("推荐纳入 MVP（直连保底）", f"{best.detected_format}，{best.update_cadence}")
    return ("推荐纳入 MVP（代理增强/自动降级）", f"{best.detected_format}，{best.update_cadence}")


def detect_network_environment(proxy_url: str | None) -> dict[str, Any]:
    """Read-only diagnostic of local proxy port and TUN Fake-IP DNS presence."""
    tun_fake_ip_detected = False
    resolved_ip = ""
    try:
        resolved_ip = socket.gethostbyname("news.google.com")
        if resolved_ip.startswith("198.18.") or resolved_ip.startswith("198.19."):
            tun_fake_ip_detected = True
    except Exception:
        pass

    proxy_port_listening = False
    if proxy_url and "://" in proxy_url:
        try:
            host_port = proxy_url.split("://", 1)[1].split("/", 1)[0]
            host, port_str = host_port.split(":", 1)
            with socket.create_connection((host, int(port_str)), timeout=1.0):
                proxy_port_listening = True
        except Exception:
            proxy_port_listening = False

    return {
        "configured_proxy_url": proxy_url,
        "proxy_port_listening": proxy_port_listening,
        "tun_fake_ip_detected": tun_fake_ip_detected,
        "sample_google_news_dns_ip": resolved_ip,
    }


async def run_probe_suite(
    config: ProbeConfig,
    proxy_url_override: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    now_utc: datetime | None = None,
) -> FullProbeReport:
    proxy_url = (
        proxy_url_override
        if proxy_url_override is not None
        else config.probe_settings.default_proxy_url
    )
    env_notes = (
        detect_network_environment(proxy_url)
        if transport is None
        else {"mock_transport": True, "configured_proxy_url": proxy_url}
    )
    active_proxy = (
        proxy_url
        if (transport is not None or env_notes.get("proxy_port_listening"))
        else None
    )

    sem = asyncio.Semaphore(6)

    async def _probe_one(cand: CandidateSource) -> SourceProbeResult:
        async with sem:
            direct_res, proxy_res = await asyncio.gather(
                probe_single_transport(
                    cand,
                    "direct",
                    config.probe_settings,
                    proxy_url=None,
                    transport=transport,
                    now_utc=now_utc,
                ),
                probe_single_transport(
                    cand,
                    "proxy",
                    config.probe_settings,
                    proxy_url=active_proxy,
                    transport=transport,
                    now_utc=now_utc,
                ),
            )
            decision, reason = evaluate_decision(cand, direct_res, proxy_res)
            return SourceProbeResult(
                candidate=cand,
                direct=direct_res,
                proxy=proxy_res,
                recommended_decision=decision,
                decision_reason=reason,
            )

    results = await asyncio.gather(*[_probe_one(c) for c in config.candidates])
    reachable = sum(
        1 for r in results if r.direct.status == "ok" or r.proxy.status == "ok"
    )
    gen_time = (now_utc or datetime.now(timezone.utc)).strftime("%Y-%m-%d %H:%M:%S UTC")

    return FullProbeReport(
        generated_at_utc=gen_time,
        environment_notes=env_notes,
        total_candidates=len(results),
        reachable_count=reachable,
        results=list(results),
    )


def render_markdown_summary(report: FullProbeReport) -> str:
    lines: list[str] = [
        "# 跨境电商平台策略竞品监测 Agent — 前置抓取探针实测数据快照",
        "",
        f"- **实测时间（UTC）**：`{report.generated_at_utc}`",
        f"- **探测候选总数**：`{report.total_candidates}` 个（实测技术可达 `{report.reachable_count}` 个，含反爬/无价值淘汰对照组）",
        f"- **当前主机网络环境诊断**：显式代理 `{report.environment_notes.get('configured_proxy_url')}` "
        f"(端口监听: `{report.environment_notes.get('proxy_port_listening')}`)，"
        f"TUN 虚拟网卡分流 (`198.18.0.0/15` Fake-IP): `{report.environment_notes.get('tun_fake_ip_detected')}`",
        "",
        "| 层级 | 数据源名称 | 原生国内直连 | 实测状态（直连 / 代理） | 返回格式 | 条目数 | 最新内容时间 | 估算更新频率 | 策略词命中 | 建议结论 |",
        "| :--- | :--- | :---: | :--- | :--- | :---: | :--- | :--- | :---: | :--- |",
    ]
    for item in report.results:
        c = item.candidate
        d = item.direct
        p = item.proxy
        best = d if d.status == "ok" else (p if p.status == "ok" else d)
        d_badge = f"OK({d.latency_ms}ms)" if d.status == "ok" else f"{d.status}({d.http_status or 'ERR'})"
        p_badge = f"OK({p.latency_ms}ms)" if p.status == "ok" else f"{p.status}({p.http_status or 'ERR'})"
        cn_flag = "是" if c.native_cn_direct else "否（需代理）"
        hit_str = f"{best.keyword_hit_count}/{best.item_count}" if best.item_count else "-"
        latest_str = best.latest_published_at or "-"
        lines.append(
            f"| `{c.layer}` | **{c.name}** | {cn_flag} | `{d_badge}` / `{p_badge}` | "
            f"{best.detected_format} | {best.item_count} | {latest_str} | "
            f"{best.update_cadence} | {hit_str} | **{item.recommended_decision}** |"
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run empirical data source probe.")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("config/probe_candidates.yaml"),
        help="Path to candidate YAML file.",
    )
    parser.add_argument(
        "--proxy",
        type=str,
        default=None,
        help="Optional explicit HTTP proxy override (e.g., http://127.0.0.1:7897).",
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        default=Path("data/probe_results.json"),
        help="Path to write raw JSON probe output.",
    )
    parser.add_argument(
        "--output-md",
        type=Path,
        default=None,
        help="Optional path to write auto-generated Markdown snapshot.",
    )
    args = parser.parse_args(argv)

    config = load_probe_config(args.config)
    report = asyncio.run(run_probe_suite(config, proxy_url_override=args.proxy))

    args.output_json.parent.mkdir(parents=True, exist_ok=True)
    args.output_json.write_text(
        json.dumps(report.model_dump(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    md_text = render_markdown_summary(report)
    if args.output_md is not None:
        args.output_md.parent.mkdir(parents=True, exist_ok=True)
        args.output_md.write_text(md_text, encoding="utf-8")

    print(
        f"Probe finished: {report.reachable_count}/{report.total_candidates} reachable. "
        f"Saved JSON to {args.output_json}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
