"""Wake-from-sleep network readiness probe and dual-channel (direct/proxy) HTTP client."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import time
from typing import Any

import httpx

from strategy_monitor.config import NetworkConfig

DEFAULT_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "application/rss+xml, application/atom+xml, application/xml, "
        "text/xml, application/json, text/html;q=0.9, */*;q=0.8"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7",
}


class NetworkNotReadyError(RuntimeError):
    """Raised when network connectivity is not established after all backoff retries."""


@dataclass(frozen=True)
class NetworkProbeResult:
    """Result summary of wake-from-sleep network readiness probing."""

    ready: bool
    attempts: int
    endpoint_succeeded: str | None = None
    elapsed_seconds: float = 0.0
    delays_waited: tuple[float, ...] = ()
    last_error: str = ""


@dataclass(frozen=True)
class HttpResponseData:
    """Normalized HTTP response returned by DualChannelHttpClient."""

    url: str
    status_code: int
    text: str
    content_type: str
    latency_ms: int
    used_proxy: bool


async def wait_for_network_ready(
    network_cfg: NetworkConfig,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    raise_on_failure: bool = True,
) -> NetworkProbeResult:
    """Probe high-availability direct endpoints with stepped backoff after wake-from-sleep.

    Executes an immediate probe first, then retries after each interval in
    ``network_cfg.network_retry_delays_seconds`` (default ``[2, 4, 8, 10, 10, 10]``).
    Any HTTP response with ``status_code < 500`` confirms the network stack is ready.
    """
    start_ts = time.perf_counter()
    delays = list(network_cfg.network_retry_delays_seconds)
    waited: list[float] = []
    attempts = 0
    last_error = ""

    client_kwargs: dict[str, Any] = {
        "headers": DEFAULT_HEADERS,
        "follow_redirects": True,
        "timeout": httpx.Timeout(network_cfg.probe_timeout_seconds),
        "trust_env": False,
    }
    if transport is not None:
        client_kwargs["transport"] = transport

    async with httpx.AsyncClient(**client_kwargs) as client:
        max_attempts = len(delays) + 1
        for attempt_idx in range(max_attempts):
            attempts += 1
            for endpoint in network_cfg.probe_endpoints:
                try:
                    resp = await client.get(endpoint)
                    if resp.status_code < 500:
                        return NetworkProbeResult(
                            ready=True,
                            attempts=attempts,
                            endpoint_succeeded=endpoint,
                            elapsed_seconds=round(time.perf_counter() - start_ts, 3),
                            delays_waited=tuple(waited),
                            last_error="",
                        )
                    last_error = f"HTTP {resp.status_code} from {endpoint}"
                except Exception as exc:  # noqa: BLE001
                    last_error = f"{type(exc).__name__}: {exc}"

            if attempt_idx < len(delays):
                delay = delays[attempt_idx]
                waited.append(delay)
                await sleep_fn(delay)

    result = NetworkProbeResult(
        ready=False,
        attempts=attempts,
        endpoint_succeeded=None,
        elapsed_seconds=round(time.perf_counter() - start_ts, 3),
        delays_waited=tuple(waited),
        last_error=last_error,
    )
    if raise_on_failure:
        raise NetworkNotReadyError(
            f"Network failed to become ready after {attempts} attempts "
            f"(waited {waited}s). Last error: {last_error}"
        )
    return result


class DualChannelHttpClient:
    """Async HTTP client supporting native CN direct and explicit proxy channels.

    - ``native_cn_direct=True`` sources always use the direct channel (``trust_env=False``).
    - Overseas sources (``native_cn_direct=False``) prefer the explicit proxy channel when
      enabled and configured, falling back to direct once if the local proxy port is down
      (e.g., TUN virtual NIC is active or proxy daemon is restarting).
    """

    def __init__(
        self,
        *,
        timeout_seconds: float = 15.0,
        proxy_url: str | None = None,
        use_proxy_for_overseas: bool = True,
        transient_connect_retries: int = 1,
        transient_retry_delay_seconds: float = 0.6,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        direct_transport: httpx.AsyncBaseTransport | None = None,
        proxy_transport: httpx.AsyncBaseTransport | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self._timeout = httpx.Timeout(timeout_seconds)
        self._proxy_url = proxy_url
        self._use_proxy_for_overseas = use_proxy_for_overseas
        self._transient_connect_retries = max(0, transient_connect_retries)
        self._transient_retry_delay_seconds = max(0.0, transient_retry_delay_seconds)
        self._sleep_fn = sleep_fn
        self._direct_transport = direct_transport
        self._proxy_transport = proxy_transport
        self._headers = dict(headers or DEFAULT_HEADERS)
        self._direct_client: httpx.AsyncClient | None = None
        self._proxy_client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> DualChannelHttpClient:
        direct_kwargs: dict[str, Any] = {
            "headers": self._headers,
            "follow_redirects": True,
            "timeout": self._timeout,
            "trust_env": False,
        }
        if self._direct_transport is not None:
            direct_kwargs["transport"] = self._direct_transport
        self._direct_client = httpx.AsyncClient(**direct_kwargs)

        if self._use_proxy_for_overseas and (self._proxy_url or self._proxy_transport is not None):
            proxy_kwargs: dict[str, Any] = {
                "headers": self._headers,
                "follow_redirects": True,
                "timeout": self._timeout,
                "trust_env": False,
            }
            if self._proxy_transport is not None:
                proxy_kwargs["transport"] = self._proxy_transport
            elif self._proxy_url:
                proxy_kwargs["proxy"] = self._proxy_url
            self._proxy_client = httpx.AsyncClient(**proxy_kwargs)
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._direct_client is not None:
            await self._direct_client.aclose()
            self._direct_client = None
        if self._proxy_client is not None:
            await self._proxy_client.aclose()
            self._proxy_client = None

    async def _send(self, client: httpx.AsyncClient, url: str, *, used_proxy: bool) -> HttpResponseData:
        start = time.perf_counter()
        resp = await client.get(url)
        latency_ms = int((time.perf_counter() - start) * 1000)
        return HttpResponseData(
            url=str(resp.url),
            status_code=resp.status_code,
            text=resp.text,
            content_type=resp.headers.get("content-type", ""),
            latency_ms=latency_ms,
            used_proxy=used_proxy,
        )

    async def _send_with_retry(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        used_proxy: bool,
    ) -> HttpResponseData:
        attempt = 0
        while True:
            try:
                return await self._send(client, url, used_proxy=used_proxy)
            except httpx.ConnectError:
                if attempt >= self._transient_connect_retries:
                    raise
                attempt += 1
                await self._sleep_fn(self._transient_retry_delay_seconds)

    async def fetch(
        self,
        url: str,
        *,
        native_cn_direct: bool,
    ) -> HttpResponseData:
        """Fetch URL via direct or proxy channel with transient ConnectError retry & fallback."""
        if self._direct_client is None:
            raise RuntimeError("DualChannelHttpClient must be used inside an 'async with' block.")

        if native_cn_direct or self._proxy_client is None:
            return await self._send_with_retry(self._direct_client, url, used_proxy=False)

        try:
            return await self._send_with_retry(self._proxy_client, url, used_proxy=True)
        except httpx.HTTPError:
            # Proxy may be unavailable after sleep wake-up while direct/TUN is reachable.
            return await self._send_with_retry(self._direct_client, url, used_proxy=False)
