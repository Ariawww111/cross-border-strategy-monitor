"""163.com SMTP_SSL email notifier sending multipart/alternative (HTML + plain text) emails."""

from __future__ import annotations

from collections.abc import Callable
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formatdate
import logging
import smtplib
from typing import Any

from strategy_monitor.config import EnvSecretsConfig
from strategy_monitor.core.renderer import RenderedEmail

logger = logging.getLogger(__name__)


class SMTPDeliveryError(RuntimeError):
    """Raised when sending an email over SMTP_SSL fails."""


def build_email_message(
    *,
    sender_addr: str,
    recipients: list[str],
    rendered: RenderedEmail,
    sender_display_name: str = "Platform Strategy Monitor",
) -> EmailMessage:
    """Construct RFC-compliant UTF-8 multipart/alternative EmailMessage."""
    msg = EmailMessage()
    msg["Subject"] = rendered.subject
    msg["From"] = str(Address(display_name=sender_display_name, addr_spec=sender_addr))
    msg["To"] = ", ".join(recipients)
    msg["Date"] = formatdate(localtime=True)

    msg.set_content(rendered.plain_text_body, subtype="plain", charset="utf-8")
    msg.add_alternative(rendered.html_body, subtype="html", charset="utf-8")
    return msg


_NETEASE_SSL_HOSTS = ("smtp.163.com", "smtp.126.com", "smtp.yeah.net")


class SMTPNotifier:
    """OS-agnostic SMTP_SSL notifier configured from ``EnvSecretsConfig``.

    Automatically falls back from port ``465`` to NetEase's official alternate SSL port
    ``994`` when ``smtp.163.com:465`` encounters a TLS/network timeout (e.g., TUN/proxy
    nodes blocking outbound port 465).
    """

    def __init__(
        self,
        env_cfg: EnvSecretsConfig,
        *,
        timeout_seconds: float = 15.0,
        smtp_factory: Callable[..., Any] | None = None,
    ) -> None:
        self._env = env_cfg
        self._timeout = timeout_seconds
        self._smtp_factory = smtp_factory or smtplib.SMTP_SSL

    def _candidate_ports(self) -> list[int]:
        ports = [self._env.smtp_port]
        if (
            self._env.smtp_host.lower() in _NETEASE_SSL_HOSTS
            and self._env.smtp_port == 465
            and 994 not in ports
        ):
            ports.append(994)
        return ports

    def send(self, rendered: RenderedEmail) -> None:
        """Send rendered email to all configured ``MAIL_TO`` recipients over SMTP_SSL."""
        self._env.require_smtp_credentials()
        assert self._env.smtp_user is not None
        assert self._env.smtp_auth_code is not None

        msg = build_email_message(
            sender_addr=self._env.smtp_user,
            recipients=self._env.mail_to,
            rendered=rendered,
        )

        ports = self._candidate_ports()
        last_exc: Exception | None = None
        used_port = self._env.smtp_port

        for idx, port in enumerate(ports):
            used_port = port
            try:
                with self._smtp_factory(
                    self._env.smtp_host,
                    port,
                    timeout=self._timeout,
                ) as server:
                    server.login(
                        self._env.smtp_user,
                        self._env.smtp_auth_code.get_secret_value(),
                    )
                    server.send_message(msg)
                last_exc = None
                break
            except smtplib.SMTPAuthenticationError as exc:
                # Never retry wrong credentials on another port
                raise SMTPDeliveryError(
                    f"SMTP authentication failed via {self._env.smtp_host}:{port}: {exc}"
                ) from exc
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if idx + 1 < len(ports):
                    logger.warning(
                        "SMTP connection via %s:%s failed (%s: %s); falling back to port %s.",
                        self._env.smtp_host,
                        port,
                        type(exc).__name__,
                        exc,
                        ports[idx + 1],
                    )

        if last_exc is not None:
            raise SMTPDeliveryError(
                f"SMTP delivery failed via {self._env.smtp_host}:{used_port}: "
                f"{type(last_exc).__name__}: {last_exc}"
            ) from last_exc

        logger.info(
            "Email sent successfully via %s:%s | recipients=%d | subject=%s",
            self._env.smtp_host,
            used_port,
            len(self._env.mail_to),
            rendered.subject,
        )
