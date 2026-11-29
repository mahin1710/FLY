"""
Dedicated Brevo SMTP & Transactional Email Configuration for FLY.

Keeps SMTP transport settings strictly separate from business logic and prevents
hardcoding or leaking credentials in logs, admin responses, or frontend code.
"""

import logging
import os
from dataclasses import dataclass
from typing import List, Tuple

logger = logging.getLogger("fly.email.config")

PLACEHOLDER_VALUES = {
    "",
    "your_brevo_smtp_login",
    "your_brevo_smtp_key",
    "your_verified_email",
    "your_app_password_placeholder",
    "replace_with_real_value",
}


def _env_str(key: str, default: str = "") -> str:
    val = os.environ.get(key)
    return val.strip() if val is not None else default


def _env_bool(key: str, default: bool = False) -> bool:
    raw = os.environ.get(key)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def _env_int(key: str, default: int) -> int:
    raw = os.environ.get(key)
    if raw is None or not str(raw).strip():
        return default
    try:
        return int(str(raw).strip())
    except ValueError:
        return default


def _is_placeholder(val: str) -> bool:
    return (val or "").strip().lower() in PLACEHOLDER_VALUES


@dataclass(frozen=True)
class EmailConfig:
    """Immutable snapshot of email & Brevo SMTP delivery configuration."""

    smtp_host: str
    smtp_port: int
    smtp_encryption: str
    smtp_username: str
    smtp_password: str
    smtp_from_email: str
    smtp_from_name: str
    smtp_allow_noauth: bool
    smtp_timeout_seconds: int
    notifications_enabled: bool
    app_base_url: str
    support_email: str
    support_phone: str
    email_verification_required: bool
    password_reset_expiry_minutes: int
    email_verification_expiry_hours: int
    worker_enabled: bool
    worker_poll_interval_seconds: float
    max_retries: int
    max_attachment_bytes: int

    @classmethod
    def from_env(cls) -> "EmailConfig":
        """Builds EmailConfig from current environment variables (supports Brevo & legacy aliases)."""
        smtp_host = (
            _env_str("SMTP_HOST")
            or _env_str("MAIL_SERVER")
            or "smtp-relay.brevo.com"
        )
        smtp_port = _env_int("SMTP_PORT", _env_int("MAIL_PORT", 587))
        encryption_raw = (
            _env_str("SMTP_ENCRYPTION")
            or ("STARTTLS" if _env_bool("SMTP_USE_TLS", _env_bool("MAIL_USE_TLS", True)) else "NONE")
        ).upper()
        if encryption_raw not in ("STARTTLS", "SSL", "NONE"):
            encryption_raw = "STARTTLS"

        smtp_username = (
            _env_str("SMTP_USERNAME")
            or _env_str("SMTP_USER")
            or _env_str("MAIL_USERNAME")
        )
        smtp_password = (
            _env_str("SMTP_PASSWORD")
            or _env_str("MAIL_PASSWORD")
        )
        smtp_from_email = (
            _env_str("SMTP_FROM_EMAIL")
            or _env_str("SMTP_FROM")
            or _env_str("MAIL_DEFAULT_SENDER")
            or ("no-reply@fly-booking.com" if _is_placeholder(smtp_username) or "@" not in smtp_username else smtp_username)
        )
        smtp_from_name = (
            _env_str("SMTP_FROM_NAME")
            or "FLY Flight Booking"
        )
        app_base_url = (
            _env_str("APP_BASE_URL")
            or "http://localhost:5000"
        ).rstrip("/")

        return cls(
            smtp_host=smtp_host,
            smtp_port=smtp_port,
            smtp_encryption=encryption_raw,
            smtp_username=smtp_username,
            smtp_password=smtp_password,
            smtp_from_email=smtp_from_email,
            smtp_from_name=smtp_from_name,
            smtp_allow_noauth=_env_bool("SMTP_ALLOW_NOAUTH", False),
            smtp_timeout_seconds=max(5, _env_int("SMTP_TIMEOUT_SECONDS", 20)),
            notifications_enabled=_env_bool("NOTIFICATIONS_ENABLED", True),
            app_base_url=app_base_url,
            support_email=_env_str("SUPPORT_EMAIL", "support@fly-booking.com"),
            support_phone=_env_str("SUPPORT_PHONE", "+880-9612-359359"),
            email_verification_required=_env_bool("EMAIL_VERIFICATION_REQUIRED", False),
            password_reset_expiry_minutes=max(5, _env_int("PASSWORD_RESET_EXPIRY_MINUTES", 30)),
            email_verification_expiry_hours=max(1, _env_int("EMAIL_VERIFICATION_EXPIRY_HOURS", 24)),
            worker_enabled=_env_bool("EMAIL_WORKER_ENABLED", True),
            worker_poll_interval_seconds=max(0.2, float(os.environ.get("EMAIL_WORKER_POLL_SECONDS", "1.5") or 1.5)),
            max_retries=max(1, _env_int("EMAIL_MAX_RETRIES", 3)),
            max_attachment_bytes=max(256 * 1024, _env_int("EMAIL_MAX_ATTACHMENT_BYTES", 10 * 1024 * 1024)),
        )

    @property
    def has_valid_credentials(self) -> bool:
        if not self.smtp_host:
            return False
        if self.smtp_allow_noauth:
            return True
        return bool(
            self.smtp_username
            and self.smtp_password
            and not _is_placeholder(self.smtp_username)
            and not _is_placeholder(self.smtp_password)
        )

    @property
    def is_ready_for_smtp(self) -> bool:
        return bool(
            self.has_valid_credentials
            and self.smtp_from_email
            and "@" in self.smtp_from_email
            and not _is_placeholder(self.smtp_from_email)
        )

    def public_summary(self) -> dict:
        """Safe non-secret status for admin dashboard diagnostics."""
        return {
            "provider": "BREVO_SMTP",
            "host": self.smtp_host,
            "port": self.smtp_port,
            "encryption": self.smtp_encryption,
            "fromEmail": self.smtp_from_email if not _is_placeholder(self.smtp_from_email) else "(unconfigured)",
            "fromName": self.smtp_from_name,
            "configured": self.is_ready_for_smtp,
            "notificationsEnabled": self.notifications_enabled,
            "workerEnabled": self.worker_enabled,
        }


def get_email_config() -> EmailConfig:
    return EmailConfig.from_env()


def validate_email_config(log_warnings: bool = True) -> Tuple[bool, List[str], List[str]]:
    """
    Validates required Brevo SMTP configuration without printing any credentials.
    Returns (is_ready, missing_or_placeholder_vars, warnings).
    """
    cfg = get_email_config()
    missing: List[str] = []
    warnings: List[str] = []

    if not cfg.smtp_host:
        missing.append("SMTP_HOST")
    if not (1 <= cfg.smtp_port <= 65535):
        missing.append("SMTP_PORT")
    if not cfg.smtp_allow_noauth:
        if not cfg.smtp_username or _is_placeholder(cfg.smtp_username):
            missing.append("SMTP_USERNAME")
        if not cfg.smtp_password or _is_placeholder(cfg.smtp_password):
            missing.append("SMTP_PASSWORD")
    if not cfg.smtp_from_email or "@" not in cfg.smtp_from_email or _is_placeholder(cfg.smtp_from_email):
        missing.append("SMTP_FROM_EMAIL")
    if cfg.smtp_encryption not in ("STARTTLS", "SSL", "NONE"):
        warnings.append("SMTP_ENCRYPTION should be STARTTLS, SSL, or NONE.")

    is_ready = len(missing) == 0
    if log_warnings:
        if is_ready:
            logger.info(
                "Brevo SMTP configured (host=%s port=%s encryption=%s from=%s).",
                cfg.smtp_host,
                cfg.smtp_port,
                cfg.smtp_encryption,
                cfg.smtp_from_email,
            )
        else:
            logger.warning(
                "Email SMTP delivery is not fully configured (missing/placeholder: %s). "
                "Emails will be queued/logged to .dev_mailbox or marked FAILED until configured.",
                ", ".join(missing),
            )
    return is_ready, missing, warnings
