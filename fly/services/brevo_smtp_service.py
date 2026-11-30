"""
Brevo SMTP Transport Service for FLY.

Handles pure SMTP transport concerns over STARTTLS / SSL / plain test sink:
- Email address format validation
- MIME multipart/alternative + multipart/related (inline QR) + multipart/mixed (PDF/PNG)
- Attachment size and MIME type validation
- Credential-safe structured error sanitization and Message-ID generation
"""

import logging
import re
import smtplib
import ssl
import uuid
from dataclasses import dataclass
from email.header import Header
from email.mime.application import MIMEApplication
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, make_msgid
from typing import Dict, List, Optional

from fly.config.email_config import EmailConfig, get_email_config

logger = logging.getLogger("fly.email.smtp")

EMAIL_REGEX = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
ALLOWED_ATTACHMENT_MIMES = {"application/pdf", "image/png", "image/jpeg"}


@dataclass
class SmtpAttachment:
    filename: str
    content: bytes
    mime_type: str = "application/pdf"
    disposition: str = "attachment"  # 'attachment' or 'inline'
    cid: Optional[str] = None


@dataclass
class SmtpSendResult:
    success: bool
    provider: str = "BREVO_SMTP"
    provider_message_id: Optional[str] = None
    error_message: Optional[str] = None
    permanent: bool = False


def is_valid_email(email: str) -> bool:
    candidate = (email or "").strip()
    if not candidate or len(candidate) > 254:
        return False
    if any(ch in candidate for ch in ("\r", "\n", "\x00")):
        return False
    return bool(EMAIL_REGEX.match(candidate))


def sanitize_smtp_error(exc: Exception, cfg: EmailConfig) -> str:
    """Formats SMTP exceptions for logging/storage without ever leaking credentials."""
    msg = str(exc) if exc else exc.__class__.__name__
    for secret in (cfg.smtp_password, cfg.smtp_username):
        if secret and len(secret) >= 3:
            msg = msg.replace(secret, "***REDACTED***")
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        raw_err = exc.smtp_error.decode("utf-8", errors="replace") if isinstance(exc.smtp_error, bytes) else str(exc.smtp_error or "")
        for secret in (cfg.smtp_password, cfg.smtp_username):
            if secret and len(secret) >= 3:
                raw_err = raw_err.replace(secret, "***REDACTED***")
        detail = raw_err.strip() or "check Brevo SMTP login/key."
        if exc.smtp_code == 525 or "unauthorized ip" in detail.lower():
            return f"SMTP authentication rejected ({exc.smtp_code}): {detail} — Add your IP or disable IP restriction in Brevo Security -> Authorized IPs."
        return f"SMTP authentication rejected ({exc.smtp_code}): {detail}"
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return "Recipient email address was rejected by the SMTP relay."
    if isinstance(exc, smtplib.SMTPConnectError):
        return f"Could not connect to SMTP server {cfg.smtp_host}:{cfg.smtp_port}."
    if isinstance(exc, (smtplib.SMTPServerDisconnected, TimeoutError)):
        return f"SMTP connection timed out or disconnected while talking to {cfg.smtp_host}:{cfg.smtp_port}."
    return f"{exc.__class__.__name__}: {msg[:400]}"


def _validate_attachments(attachments: Optional[List[SmtpAttachment]], max_bytes: int) -> Optional[str]:
    if not attachments:
        return None
    total_size = 0
    for att in attachments:
        if att.mime_type not in ALLOWED_ATTACHMENT_MIMES:
            return f"Unsupported attachment MIME type: {att.mime_type}"
        size = len(att.content or b"")
        if size == 0:
            return f"Attachment {att.filename} is empty."
        total_size += size
        if total_size > max_bytes:
            return f"Total attachment size exceeds {max_bytes // (1024 * 1024)} MB limit."
    return None


def build_mime_message(
    *,
    from_email: str,
    from_name: str,
    to_email: str,
    to_name: str,
    subject: str,
    html_body: str,
    text_body: str,
    attachments: Optional[List[SmtpAttachment]] = None,
    headers: Optional[Dict[str, str]] = None,
) -> tuple[MIMEMultipart, str]:
    """Builds a standards-compliant MIME message with plain-text, HTML, inline CID, and PDF/PNG parts."""
    inline_atts = [a for a in (attachments or []) if a.disposition == "inline" and a.cid]
    file_atts = [a for a in (attachments or []) if not (a.disposition == "inline" and a.cid)]

    domain = from_email.split("@")[-1] if "@" in from_email else "fly-booking.com"
    msg_id = make_msgid(domain=domain)

    alt_part = MIMEMultipart("alternative")
    txt_str = text_body or ""
    html_str = html_body or ""
    alt_part.attach(MIMEText(txt_str, "plain", "us-ascii" if txt_str.isascii() else "utf-8"))
    alt_part.attach(MIMEText(html_str, "html", "us-ascii" if html_str.isascii() else "utf-8"))

    if inline_atts:
        related_part = MIMEMultipart("related")
        related_part.attach(alt_part)
        for att in inline_atts:
            subtype = att.mime_type.split("/")[-1]
            img = MIMEImage(att.content, _subtype=subtype)
            img.add_header("Content-ID", f"<{att.cid}>")
            img.add_header("Content-Disposition", "inline", filename=att.filename)
            related_part.attach(img)
        body_node = related_part
    else:
        body_node = alt_part

    if file_atts:
        root = MIMEMultipart("mixed")
        root.attach(body_node)
        for att in file_atts:
            if att.mime_type == "application/pdf":
                part = MIMEApplication(att.content, _subtype="pdf")
            elif att.mime_type.startswith("image/"):
                part = MIMEImage(att.content, _subtype=att.mime_type.split("/")[-1])
            else:
                part = MIMEApplication(att.content)
            part.add_header("Content-Disposition", "attachment", filename=att.filename)
            root.attach(part)
    else:
        root = body_node

    clean_subject = str(Header(re.sub(r"[\r\n]+", " ", subject or "FLY Notification"), "utf-8"))
    root["Subject"] = clean_subject
    root["From"] = formataddr((str(Header(from_name or "FLY Flight Booking", "utf-8")), from_email))
    root["To"] = formataddr((str(Header(to_name, "utf-8")), to_email)) if to_name else to_email
    root["Message-ID"] = msg_id
    if headers:
        for hk, hv in headers.items():
            if hk and hv and not any(ch in str(hv) for ch in ("\r", "\n")):
                root[str(hk)] = str(hv)
    return root, msg_id


def send_via_brevo_smtp(
    *,
    to_email: str,
    subject: str,
    html_body: str,
    text_body: str,
    to_name: str = "",
    attachments: Optional[List[SmtpAttachment]] = None,
    headers: Optional[Dict[str, str]] = None,
    config: Optional[EmailConfig] = None,
) -> SmtpSendResult:
    """Delivers an email through Brevo SMTP (STARTTLS/SSL) or local test SMTP sink."""
    cfg = config or get_email_config()
    recipient = (to_email or "").strip()
    if not is_valid_email(recipient):
        return SmtpSendResult(success=False, error_message="Invalid recipient email address.", permanent=True)

    att_err = _validate_attachments(attachments, cfg.max_attachment_bytes)
    if att_err:
        return SmtpSendResult(success=False, error_message=att_err, permanent=True)

    if not cfg.notifications_enabled:
        return SmtpSendResult(
            success=False,
            error_message="Transactional email delivery is disabled (NOTIFICATIONS_ENABLED=False).",
            permanent=False,
        )

    if not (cfg.is_ready_for_smtp or cfg.smtp_allow_noauth):
        return SmtpSendResult(
            success=False,
            error_message="Brevo SMTP credentials not configured (set SMTP_USERNAME, SMTP_PASSWORD, SMTP_FROM_EMAIL).",
            permanent=False,
        )

    sender_email = cfg.smtp_from_email if "@" in (cfg.smtp_from_email or "") else "no-reply@fly-booking.com"
    msg, msg_id = build_mime_message(
        from_email=sender_email,
        from_name=cfg.smtp_from_name,
        to_email=recipient,
        to_name=to_name,
        subject=subject,
        html_body=html_body,
        text_body=text_body,
        attachments=attachments,
        headers=headers,
    )

    try:
        server = None
        if cfg.smtp_encryption == "SSL" or cfg.smtp_port == 465:
            ctx = ssl.create_default_context()
            server = smtplib.SMTP_SSL(cfg.smtp_host, cfg.smtp_port, timeout=cfg.smtp_timeout_seconds, context=ctx)
        else:
            server = smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=cfg.smtp_timeout_seconds)
            server.ehlo()
            if cfg.smtp_encryption == "STARTTLS":
                ctx = ssl.create_default_context()
                server.starttls(context=ctx)
                server.ehlo()

        try:
            if not cfg.smtp_allow_noauth and cfg.smtp_username and cfg.smtp_password:
                server.login(cfg.smtp_username, cfg.smtp_password)
            refused = server.sendmail(sender_email, [recipient], msg.as_string())
            if refused:
                return SmtpSendResult(
                    success=False,
                    error_message=f"SMTP relay refused recipient {recipient}.",
                    permanent=True,
                )
        finally:
            try:
                server.quit()
            except Exception:
                pass

        # Use normalized unique Message-ID (assigns UUID trace ID cleanly alongside RFC header)
        trace_id = msg_id or f"<fly.{uuid.uuid4().hex}@fly-booking.com>"
        return SmtpSendResult(success=True, provider="BREVO_SMTP", provider_message_id=trace_id)

    except smtplib.SMTPRecipientsRefused as exc:
        err = sanitize_smtp_error(exc, cfg)
        logger.warning("Brevo SMTP recipient refused for email: %s", err)
        return SmtpSendResult(success=False, error_message=err, permanent=True)
    except Exception as exc:
        err = sanitize_smtp_error(exc, cfg)
        logger.error("Brevo SMTP delivery error (%s:%s): %s", cfg.smtp_host, cfg.smtp_port, err)
        return SmtpSendResult(success=False, error_message=err, permanent=False)
