"""
FLY Transactional Email Notification Orchestration, Rendering, Queue & Tracking Service.

Connects domain events (registration, booking confirmation, e-ticket issuance with PDF+QR,
payment success/failure/pending, cancellation, confirmed refund settlement, password reset,
flight schedule updates, and admin diagnostics) to Brevo SMTP via `brevo_smtp_service`.

Guarantees:
- Uses real database records (bookings, PNRs, tickets, fares, payments, QR URLs, PDF bytes).
- Never blocks or rolls back business transactions if email delivery fails.
- Enforces duplicate prevention via `(email_type, event_key, recipient_email)` uniqueness.
- Stores complete audit/delivery logs in `email_logs` without exposing SMTP credentials.
- Supports asynchronous background delivery worker and manual Admin retry.
"""

import json
import logging
import os
import secrets
import sys
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from jinja2 import Environment, FileSystemLoader, select_autoescape

import database
from fly.config.email_config import EmailConfig, get_email_config
from fly.services import pdf_service, qr_service
from fly.services.brevo_smtp_service import SmtpAttachment, is_valid_email, send_via_brevo_smtp

logger = logging.getLogger("fly.email.service")

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TEMPLATE_DIR = os.path.join(BASE_DIR, "templates")

_jinja_env = Environment(
    loader=FileSystemLoader(TEMPLATE_DIR),
    autoescape=select_autoescape(["html", "xml"]),
)

# Canonical Transactional Email Types
EMAIL_TYPE_REGISTRATION = "REGISTRATION_CONFIRMATION"
EMAIL_TYPE_BOOKING_CONFIRMATION = "BOOKING_CONFIRMATION"
EMAIL_TYPE_ETICKET = "ETICKET_ISSUED"
EMAIL_TYPE_PAYMENT_SUCCESS = "PAYMENT_SUCCESS"
EMAIL_TYPE_PAYMENT_FAILED = "PAYMENT_FAILED"
EMAIL_TYPE_PAYMENT_PENDING = "PAYMENT_PENDING"
EMAIL_TYPE_BOOKING_CANCELLATION = "BOOKING_CANCELLATION"
EMAIL_TYPE_REFUND_CONFIRMATION = "REFUND_CONFIRMATION"
EMAIL_TYPE_PASSWORD_RESET = "PASSWORD_RESET"
EMAIL_TYPE_FLIGHT_SCHEDULE_CHANGE = "FLIGHT_SCHEDULE_CHANGE"
EMAIL_TYPE_PAYMENT_OTP = "PAYMENT_OTP"
EMAIL_TYPE_CANCELLATION_OTP = "CANCELLATION_OTP"
EMAIL_TYPE_ADMIN_TEST = "ADMIN_TEST_EMAIL"

ALL_EMAIL_TYPES = (
    EMAIL_TYPE_REGISTRATION,
    EMAIL_TYPE_BOOKING_CONFIRMATION,
    EMAIL_TYPE_ETICKET,
    EMAIL_TYPE_PAYMENT_SUCCESS,
    EMAIL_TYPE_PAYMENT_FAILED,
    EMAIL_TYPE_PAYMENT_PENDING,
    EMAIL_TYPE_BOOKING_CANCELLATION,
    EMAIL_TYPE_REFUND_CONFIRMATION,
    EMAIL_TYPE_PASSWORD_RESET,
    EMAIL_TYPE_FLIGHT_SCHEDULE_CHANGE,
    EMAIL_TYPE_PAYMENT_OTP,
    EMAIL_TYPE_CANCELLATION_OTP,
    EMAIL_TYPE_ADMIN_TEST,
)

MANDATORY_TRANSACTIONAL_TYPES = set(ALL_EMAIL_TYPES)

TEMPLATE_CONFIG: Dict[str, Dict[str, str]] = {
    EMAIL_TYPE_REGISTRATION: {
        "template": "emails/registration_confirmation.html",
        "badge_text": "Account Ready",
        "badge_bg": "#1D4ED8",
        "badge_fg": "#FFFFFF",
        "accent_color": "#2563EB",
    },
    EMAIL_TYPE_BOOKING_CONFIRMATION: {
        "template": "emails/booking_confirmation.html",
        "badge_text": "Booking Confirmed",
        "badge_bg": "#047857",
        "badge_fg": "#FFFFFF",
        "accent_color": "#059669",
    },
    EMAIL_TYPE_ETICKET: {
        "template": "emails/ticket_issued.html",
        "badge_text": "E-Ticket Issued",
        "badge_bg": "#047857",
        "badge_fg": "#FFFFFF",
        "accent_color": "#059669",
    },
    EMAIL_TYPE_PAYMENT_SUCCESS: {
        "template": "emails/payment_success.html",
        "badge_text": "Payment Paid",
        "badge_bg": "#047857",
        "badge_fg": "#FFFFFF",
        "accent_color": "#059669",
    },
    EMAIL_TYPE_PAYMENT_FAILED: {
        "template": "emails/payment_failed.html",
        "badge_text": "Payment Failed",
        "badge_bg": "#B91C1C",
        "badge_fg": "#FFFFFF",
        "accent_color": "#DC2626",
    },
    EMAIL_TYPE_PAYMENT_PENDING: {
        "template": "emails/payment_pending.html",
        "badge_text": "Payment Pending",
        "badge_bg": "#B45309",
        "badge_fg": "#FFFFFF",
        "accent_color": "#D97706",
    },
    EMAIL_TYPE_BOOKING_CANCELLATION: {
        "template": "emails/booking_cancelled.html",
        "badge_text": "Cancelled",
        "badge_bg": "#B91C1C",
        "badge_fg": "#FFFFFF",
        "accent_color": "#DC2626",
    },
    EMAIL_TYPE_REFUND_CONFIRMATION: {
        "template": "emails/refund_confirmation.html",
        "badge_text": "Refund Settled",
        "badge_bg": "#047857",
        "badge_fg": "#FFFFFF",
        "accent_color": "#059669",
    },
    EMAIL_TYPE_PASSWORD_RESET: {
        "template": "emails/password_reset.html",
        "badge_text": "Security Alert",
        "badge_bg": "#1E40AF",
        "badge_fg": "#FFFFFF",
        "accent_color": "#2563EB",
    },
    EMAIL_TYPE_FLIGHT_SCHEDULE_CHANGE: {
        "template": "emails/flight_schedule_changed.html",
        "badge_text": "Schedule Update",
        "badge_bg": "#B45309",
        "badge_fg": "#FFFFFF",
        "accent_color": "#D97706",
    },
    EMAIL_TYPE_PAYMENT_OTP: {
        "template": "emails/payment_otp.html",
        "badge_text": "Payment OTP",
        "badge_bg": "#1D4ED8",
        "badge_fg": "#FFFFFF",
        "accent_color": "#2563EB",
    },
    EMAIL_TYPE_CANCELLATION_OTP: {
        "template": "emails/generic_notification.html",
        "badge_text": "Verification OTP",
        "badge_bg": "#B45309",
        "badge_fg": "#FFFFFF",
        "accent_color": "#D97706",
    },
    EMAIL_TYPE_ADMIN_TEST: {
        "template": "emails/generic_notification.html",
        "badge_text": "SMTP Diagnostic",
        "badge_bg": "#1D4ED8",
        "badge_fg": "#FFFFFF",
        "accent_color": "#2563EB",
    },
}

_worker_lock = threading.Lock()
_worker_thread: Optional[threading.Thread] = None
_worker_wake = threading.Event()
_worker_stop = threading.Event()


def _format_bdt(amount: Any) -> str:
    try:
        val = float(amount or 0)
    except (ValueError, TypeError):
        val = 0.0
    if abs(val - round(val)) < 0.005:
        return f"BDT {int(round(val)):,}"
    return f"BDT {val:,.2f}"


def _now_iso() -> str:
    return datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")


def _safe_json_loads(raw: Optional[str]) -> dict:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _scrub_sensitive_context(ctx: dict) -> dict:
    """Removes ephemeral secrets (like one-time reset links) from inspection API outputs."""
    out = dict(ctx or {})
    for sensitive_key in ("reset_url", "verification_url", "smtp_password", "smtp_username"):
        if sensitive_key in out and out[sensitive_key]:
            out[sensitive_key] = "[REDACTED]"
    return out


def _render_plain_text(email_type: str, ctx: dict) -> str:
    """Produces clean multipart/alternative plain-text body matching the HTML template."""
    lines = [
        "FLY - Fly Beyond Borders",
        f"Notification Type: {email_type}",
        "=" * 54,
    ]
    if ctx.get("preheader"):
        lines.append(str(ctx["preheader"]))
        lines.append("")

    if email_type == EMAIL_TYPE_REGISTRATION:
        lines.extend([
            f"Welcome to FLY, {ctx.get('full_name')}!",
            f"Username: {ctx.get('username')}",
            f"Email: {ctx.get('email')}",
        ])
        if ctx.get("verification_url"):
            lines.append(f"Verify Email: {ctx['verification_url']}")
    elif email_type == EMAIL_TYPE_PASSWORD_RESET:
        lines.extend([
            f"Hello {ctx.get('full_name')},",
            f"Use this single-use link within {ctx.get('expiry_minutes')} minutes to reset your password:",
            str(ctx.get("reset_url") or ""),
            "If you did not request this, ignore this email.",
        ])
    elif email_type == EMAIL_TYPE_BOOKING_CONFIRMATION:
        lines.extend([
            f"Passenger: {ctx.get('passenger_name')}",
            f"Booking Reference: {ctx.get('booking_reference')} | PNR: {ctx.get('pnr_code')}",
            f"Flight: {ctx.get('airline_name')} {ctx.get('flight_number')}",
            f"Route: {ctx.get('dep_city')} ({ctx.get('dep_iata')}) -> {ctx.get('arr_city')} ({ctx.get('arr_iata')})",
            f"Departure: {ctx.get('dep_datetime')} | Arrival: {ctx.get('arr_datetime')}",
            f"Cabin: {ctx.get('cabin_class')} | Passengers: {ctx.get('passenger_count')}",
            f"Total: {ctx.get('total_amount_formatted')} | Payment: {ctx.get('payment_status')} | Status: {ctx.get('booking_status')}",
            f"Manage Booking: {ctx.get('view_booking_url')}",
        ])
    elif email_type == EMAIL_TYPE_ETICKET:
        lines.extend([
            f"Passenger: {ctx.get('primary_passenger')} | PNR: {ctx.get('pnr_code')}",
            f"Primary Ticket No.: {ctx.get('primary_ticket_number')} | Booking Ref: {ctx.get('booking_reference')}",
            f"Flight: {ctx.get('airline_name')} {ctx.get('flight_number')}",
            f"Route: {ctx.get('dep_city')} ({ctx.get('dep_iata')}) -> {ctx.get('arr_city')} ({ctx.get('arr_iata')})",
            f"Departure: {ctx.get('dep_datetime')} | Arrival: {ctx.get('arr_datetime')}",
            f"Baggage: {ctx.get('baggage_summary')}",
        ])
        for t in ctx.get("tickets") or []:
            lines.append(f"  - {t.get('passenger_name')} | Ticket {t.get('ticket_number')} | {t.get('seat_display')}")
        if ctx.get("verify_url"):
            lines.append(f"QR Verification URL: {ctx['verify_url']}")
        lines.append(f"View E-Ticket: {ctx.get('view_ticket_url')}")
    elif email_type == EMAIL_TYPE_PAYMENT_SUCCESS:
        lines.extend([
            f"Transaction ID: {ctx.get('transaction_id')}",
            f"Booking Reference: {ctx.get('booking_reference')} | PNR: {ctx.get('pnr_code')}",
            f"Method: {ctx.get('payment_method')}",
            f"Amount: {ctx.get('paid_amount_formatted')} ({ctx.get('currency')})",
            f"Date: {ctx.get('payment_date')} | Status: {ctx.get('payment_status')}",
            f"View Booking: {ctx.get('view_booking_url')}",
        ])
    elif email_type == EMAIL_TYPE_PAYMENT_FAILED:
        lines.extend([
            f"Booking Reference: {ctx.get('booking_reference')}",
            f"Transaction Status: {ctx.get('payment_status')}",
            f"Details: {ctx.get('failure_reason')}",
            f"Retry Payment: {ctx.get('retry_payment_url')}",
        ])
    elif email_type == EMAIL_TYPE_PAYMENT_PENDING:
        lines.extend([
            f"Booking Reference: {ctx.get('booking_reference')}",
            f"Flight: {ctx.get('airline_name')} {ctx.get('flight_number')} ({ctx.get('route_display')})",
            f"Total Due: {ctx.get('total_amount_formatted')}",
            f"Complete Payment: {ctx.get('retry_payment_url')}",
        ])
    elif email_type == EMAIL_TYPE_BOOKING_CANCELLATION:
        lines.extend([
            f"Booking Reference: {ctx.get('booking_reference')} | PNR: {ctx.get('pnr_code')}",
            f"Flight: {ctx.get('airline_name')} {ctx.get('flight_number')} ({ctx.get('route_display')})",
            f"Passengers: {ctx.get('passenger_names')}",
            f"Cancellation Status: {ctx.get('cancellation_status')} on {ctx.get('cancellation_date')}",
            f"Original Paid: {ctx.get('original_paid_formatted')} | Cancellation Charges: {ctx.get('cancellation_fee_formatted')}",
            f"Refund Eligibility: {ctx.get('refund_eligibility')} ({ctx.get('estimated_refund_formatted')})",
            f"Details: {ctx.get('view_booking_url')}",
        ])
    elif email_type == EMAIL_TYPE_REFUND_CONFIRMATION:
        lines.extend([
            f"Booking Reference: {ctx.get('booking_reference')} | PNR: {ctx.get('pnr_code')}",
            f"Original Transaction ID: {ctx.get('original_transaction_id')}",
            f"Refund ID: {ctx.get('refund_transaction_id')}",
            f"Original Paid: {ctx.get('original_paid_formatted')} | Charges: {ctx.get('cancellation_fee_formatted')}",
            f"Confirmed Refund Amount: {ctx.get('refund_amount_formatted')}",
            f"Method: {ctx.get('refund_method')} | Date: {ctx.get('refund_date')} | Status: {ctx.get('refund_status')}",
        ])
    elif email_type == EMAIL_TYPE_FLIGHT_SCHEDULE_CHANGE:
        lines.extend([
            f"Booking Reference: {ctx.get('booking_reference')} | PNR: {ctx.get('pnr_code')}",
            f"Flight: {ctx.get('airline_name')} {ctx.get('flight_number')} ({ctx.get('route_display')})",
            f"Previous Departure: {ctx.get('old_dep_datetime')} -> Updated: {ctx.get('new_dep_datetime')}",
            f"Previous Arrival: {ctx.get('old_arr_datetime')} -> Updated: {ctx.get('new_arr_datetime')}",
            f"Status: {ctx.get('old_status')} -> {ctx.get('new_status')}",
            f"Manage Booking: {ctx.get('view_booking_url')}",
        ])
    elif email_type == EMAIL_TYPE_PAYMENT_OTP:
        lines.extend([
            f"Your FLY payment verification OTP is: {ctx.get('otp_code')}",
            f"Booking Reference: {ctx.get('booking_reference')} | Amount: {ctx.get('amount_formatted')}",
            f"Valid for {ctx.get('ttl_minutes')} minutes (expires {ctx.get('expires_at_local')}).",
            "Do not share this code with anyone.",
        ])
    else:
        lines.append(str(ctx.get("headline") or ctx.get("subject") or ""))
        lines.append(str(ctx.get("message_body") or ""))
        for row in ctx.get("details") or []:
            lines.append(f"- {row.get('label')}: {row.get('value')}")

    lines.extend([
        "",
        "-" * 54,
        f"Support: {ctx.get('support_email', 'support@fly-booking.com')} | {ctx.get('support_phone', '')}",
    ])
    return "\n".join(lines)


def render_email_bodies(email_type: str, subject: str, payload: dict, cfg: Optional[EmailConfig] = None) -> Tuple[str, str]:
    """Renders responsive HTML (auto-escaped Jinja2) + plain text companion."""
    cfg = cfg or get_email_config()
    meta = TEMPLATE_CONFIG.get(email_type, TEMPLATE_CONFIG[EMAIL_TYPE_ADMIN_TEST])
    ctx = {
        "subject": subject,
        "badge_text": meta["badge_text"],
        "badge_bg": meta["badge_bg"],
        "badge_fg": meta["badge_fg"],
        "accent_color": meta["accent_color"],
        "support_email": cfg.support_email,
        "support_phone": cfg.support_phone,
        "current_year": str(datetime.utcnow().year),
        **payload,
    }
    tpl = _jinja_env.get_template(meta["template"])
    html_body = tpl.render(**ctx)
    text_body = _render_plain_text(email_type, ctx)
    return html_body, text_body


def _build_eticket_attachments(booking_reference: str, pnr_code: str) -> Tuple[List[SmtpAttachment], Optional[str]]:
    """
    Reuses existing `pdf_service` and `qr_service` without duplicating generation logic.
    Returns (attachments, verify_url).
    """
    bundle = database.get_ticket_data(booking_reference)
    if not bundle:
        return [], None

    attachments: List[SmtpAttachment] = []
    safe_pnr = (pnr_code or booking_reference or "TICKET").replace(" ", "_")

    try:
        pdf_bytes = pdf_service.build_all_tickets_pdf(bundle)
        if pdf_bytes:
            attachments.append(
                SmtpAttachment(
                    filename=f"FLY-E-Ticket-{safe_pnr}.pdf",
                    content=pdf_bytes,
                    mime_type="application/pdf",
                    disposition="attachment",
                )
            )
    except Exception as exc:
        logger.warning("PDF generation failed for E-Ticket email %s: %s", booking_reference, exc)

    verify_url = bundle.get("verifyUrl")
    if not verify_url and bundle.get("tickets"):
        verify_url = bundle["tickets"][0].get("verifyUrl")

    if verify_url:
        try:
            qr_png = qr_service.generate_qr_png_bytes(verify_url, target_px=260)
            if qr_png:
                attachments.append(
                    SmtpAttachment(
                        filename=f"FLY-QR-{safe_pnr}.png",
                        content=qr_png,
                        mime_type="image/png",
                        disposition="inline",
                        cid="fly_ticket_qr",
                    )
                )
        except Exception as exc:
            logger.warning("QR PNG generation failed for E-Ticket email %s: %s", booking_reference, exc)

    return attachments, verify_url


def _deliver_log_row(log_row: dict, runtime_payload_overrides: Optional[dict] = None) -> dict:
    """Synchronously processes a single `email_logs` row and updates database state."""
    log_id = int(log_row["id"])
    email_type = log_row["email_type"]
    recipient = log_row["recipient_email"]
    recipient_name = log_row.get("recipient_name") or ""
    subject = log_row["subject"]
    booking_ref = log_row.get("booking_reference")
    pnr_code = log_row.get("pnr_code")
    payload = _safe_json_loads(log_row.get("payload_json"))
    if runtime_payload_overrides:
        payload.update(runtime_payload_overrides)

    cfg = get_email_config()
    now = _now_iso()

    conn = database.get_db()
    try:
        conn.execute(
            "UPDATE email_logs SET status = 'PROCESSING', updated_at = ? WHERE id = ?",
            (now, log_id),
        )
        conn.commit()
    finally:
        conn.close()

    attachments: List[SmtpAttachment] = []
    if email_type == EMAIL_TYPE_ETICKET and booking_ref:
        attachments, verify_url = _build_eticket_attachments(booking_ref, pnr_code or "")
        if verify_url:
            payload["verify_url"] = verify_url
        has_qr_cid = any(a.cid == "fly_ticket_qr" for a in attachments)
        payload["has_qr_cid"] = has_qr_cid
        payload["qr_cid"] = "fly_ticket_qr"
        has_pdf = any(a.mime_type == "application/pdf" for a in attachments)
    elif email_type == EMAIL_TYPE_PAYMENT_OTP:
        lines.extend([
            f"Your FLY payment verification OTP is: {ctx.get('otp_code')}",
            f"Booking Reference: {ctx.get('booking_reference')} | Amount: {ctx.get('amount_formatted')}",
            f"Valid for {ctx.get('ttl_minutes')} minutes (expires {ctx.get('expires_at_local')}).",
            "Do not share this code with anyone.",
        ])
    else:
        has_pdf = False
        has_qr_cid = False

    try:
        html_body, text_body = render_email_bodies(email_type, subject, payload, cfg=cfg)
        result = send_via_brevo_smtp(
            to_email=recipient,
            subject=subject,
            html_body=html_body,
            text_body=text_body,
            to_name=recipient_name,
            attachments=attachments,
            headers={
                "X-FLY-Email-Type": email_type,
                "X-FLY-Booking-Ref": booking_ref or "",
                "X-FLY-PNR": pnr_code or "",
            },
            config=cfg,
        )
    except Exception as exc:
        logger.error("Template rendering failed for email log #%s: %s", log_id, exc)
        result = None
        render_err = str(exc)[:400]
    else:
        render_err = None

    done_at = _now_iso()
    conn = database.get_db()
    try:
        if result and result.success:
            conn.execute(
                """
                UPDATE email_logs
                SET status = 'SENT',
                    provider = ?,
                    provider_message_id = ?,
                    attempt_count = attempt_count + 1,
                    last_error = NULL,
                    has_pdf_attachment = ?,
                    has_qr_attachment = ?,
                    updated_at = ?,
                    sent_at = ?
                WHERE id = ?
                """,
                (
                    result.provider,
                    result.provider_message_id,
                    1 if has_pdf else 0,
                    1 if has_qr_cid else 0,
                    done_at,
                    done_at,
                    log_id,
                ),
            )
        elif email_type == EMAIL_TYPE_PAYMENT_OTP:
        lines.extend([
            f"Your FLY payment verification OTP is: {ctx.get('otp_code')}",
            f"Booking Reference: {ctx.get('booking_reference')} | Amount: {ctx.get('amount_formatted')}",
            f"Valid for {ctx.get('ttl_minutes')} minutes (expires {ctx.get('expires_at_local')}).",
            "Do not share this code with anyone.",
        ])
    else:
            err_msg = render_err or (result.error_message if result else "Unknown email delivery failure")
            conn.execute(
                """
                UPDATE email_logs
                SET status = 'FAILED',
                    attempt_count = attempt_count + 1,
                    last_error = ?,
                    has_pdf_attachment = ?,
                    has_qr_attachment = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (err_msg[:500], 1 if has_pdf else 0, 1 if has_qr_cid else 0, done_at, log_id),
            )
        conn.commit()
        updated = dict(conn.execute("SELECT * FROM email_logs WHERE id = ?", (log_id,)).fetchone())
        return updated
    finally:
        conn.close()


def queue_email(
    *,
    email_type: str,
    event_key: str,
    recipient_email: str,
    subject: str,
    payload: dict,
    recipient_name: str = "",
    user_id: Optional[int] = None,
    booking_id: Optional[int] = None,
    booking_reference: Optional[str] = None,
    pnr_code: Optional[str] = None,
    sync: bool = False,
    allow_duplicate: bool = False,
) -> Optional[dict]:
    """
    Enqueues a transactional email in `email_logs` with duplicate prevention.
    If `sync=True` or background worker is disabled, processes immediately.
    Never raises exceptions to callers (logs safely instead).
    """
    recipient = (recipient_email or "").strip()
    if not recipient or "@" not in recipient:
        logger.warning("Skipping %s email: missing/invalid recipient (%r).", email_type, recipient)
        return None

    eff_event_key = f"{event_key}:{secrets.token_hex(4)}" if allow_duplicate else str(event_key)
    stored_payload = _scrub_sensitive_context(payload) if email_type == EMAIL_TYPE_PASSWORD_RESET else dict(payload)
    now = _now_iso()
    conn = database.get_db()
    log_row = None
    try:
        existing = conn.execute(
            """
            SELECT * FROM email_logs
            WHERE email_type = ? AND event_key = ? AND recipient_email = ?
            """,
            (email_type, eff_event_key, recipient),
        ).fetchone()
        if existing:
            return dict(existing)

        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO email_logs (
                user_id, booking_id, booking_reference, pnr_code,
                recipient_email, recipient_name, email_type, event_key,
                subject, status, provider, attempt_count, payload_json,
                created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', 'BREVO_SMTP', 0, ?, ?, ?)
            """,
            (
                user_id,
                booking_id,
                booking_reference,
                pnr_code,
                recipient,
                recipient_name,
                email_type,
                eff_event_key,
                subject,
                json.dumps(stored_payload, ensure_ascii=False),
                now,
                now,
            ),
        )
        conn.commit()
        log_id = cursor.lastrowid
        log_row = dict(conn.execute("SELECT * FROM email_logs WHERE id = ?", (log_id,)).fetchone())
    except Exception as exc:
        logger.error("Failed to enqueue email (%s / %s): %s", email_type, eff_event_key, exc)
        return None
    finally:
        conn.close()

    if not log_row:
        return None

    cfg = get_email_config()
    if sync or not cfg.worker_enabled or email_type == EMAIL_TYPE_PASSWORD_RESET:
        # Password resets send synchronously with live reset_url so plaintext token is never stored in DB
        runtime_overrides = payload if email_type == EMAIL_TYPE_PASSWORD_RESET else None
        return _deliver_log_row(log_row, runtime_payload_overrides=runtime_overrides)

    _worker_wake.set()
    return log_row


def process_pending_emails(limit: int = 25) -> int:
    """Processes up to `limit` queued `PENDING` email jobs synchronously."""
    conn = database.get_db()
    try:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM email_logs WHERE status = 'PENDING' ORDER BY id ASC LIMIT ?",
                (int(limit),),
            ).fetchall()
        ]
    finally:
        conn.close()

    processed = 0
    for row in rows:
        try:
            _deliver_log_row(row)
            processed += 1
        except Exception as exc:
            logger.error("Worker exception delivering email log #%s: %s", row.get("id"), exc)
    return processed


def _email_worker_loop():
    while not _worker_stop.is_set():
        try:
            process_pending_emails(limit=15)
        except Exception as exc:
            logger.error("Background email worker iteration error: %s", exc)
        interval = get_email_config().worker_poll_interval_seconds
        _worker_wake.wait(timeout=interval)
        _worker_wake.clear()


def start_email_worker():
    """Starts the single background daemon worker for async transactional email delivery."""
    global _worker_thread
    if "unittest" in sys.modules:
        return
    cfg = get_email_config()
    if not cfg.worker_enabled:
        return
    with _worker_lock:
        if _worker_thread and _worker_thread.is_alive():
            return
        _worker_stop.clear()
        _worker_thread = threading.Thread(target=_email_worker_loop, name="fly-email-worker", daemon=True)
        _worker_thread.start()


def retry_email_log(log_id: int, actor: Optional[dict] = None) -> Tuple[int, dict]:
    """Retries a failed (or pending) email log entry synchronously and returns (status_code, payload)."""
    conn = database.get_db()
    try:
        row = conn.execute("SELECT * FROM email_logs WHERE id = ?", (int(log_id),)).fetchone()
        if not row:
            return 404, {"error": "Email log entry not found."}
        row_dict = dict(row)
    finally:
        conn.close()

    if row_dict["status"] == "SENT":
        return 409, {"error": "This email has already been delivered (SENT).", "email": row_dict}
    if row_dict["email_type"] == EMAIL_TYPE_PASSWORD_RESET:
        return 400, {"error": "Password reset emails contain one-time tokens and cannot be replayed after creation; ask user to request a new reset."}

    updated = _deliver_log_row(row_dict)
    if actor:
        conn = database.get_db()
        try:
            database.log_audit_event(
                conn.cursor(),
                event_type="ADMIN_EMAIL_RETRY",
                result=updated.get("status") or "FAILED",
                actor_id=actor.get("id"),
                actor_role=actor.get("role"),
                reservation_ref=updated.get("booking_reference"),
                details=f"Retried email log #{log_id} ({updated.get('email_type')} -> {updated.get('status')})",
            )
            conn.commit()
        finally:
            conn.close()
    safe_row = dict(updated)
    safe_row["payload"] = _scrub_sensitive_context(_safe_json_loads(safe_row.pop("payload_json", None)))
    return (200 if updated["status"] == "SENT" else 502), {
        "success": updated["status"] == "SENT",
        "email": safe_row,
    }


def send_admin_test_email(recipient_email: str, note: str = "", actor: Optional[dict] = None) -> Tuple[int, dict]:
    """Sends an explicit diagnostic email through Brevo SMTP for Admin verification."""
    target = (recipient_email or "").strip()
    if not is_valid_email(target):
        return 400, {"error": "Please enter a valid recipient email address."}

    cfg = get_email_config()
    actor_name = (actor or {}).get("displayName") or (actor or {}).get("username") or "System Administrator"
    event_key = f"admin_test:{int(time.time() * 1000)}:{secrets.token_hex(3)}"
    payload = {
        "preheader": "FLY Brevo SMTP diagnostic test email.",
        "headline": "FLY Transactional Email Diagnostic",
        "message_body": note.strip() or "This test message confirms your Brevo SMTP integration and responsive FLY email templates are operational.",
        "details": [
            {"label": "Triggered By", "value": actor_name},
            {"label": "SMTP Host", "value": f"{cfg.smtp_host}:{cfg.smtp_port} ({cfg.smtp_encryption})"},
            {"label": "Sender", "value": f"{cfg.smtp_from_name} <{cfg.smtp_from_email}>"},
            {"label": "Timestamp (UTC)", "value": _now_iso()},
        ],
        "cta_label": "Open Admin Operations",
        "cta_url": f"{cfg.app_base_url}/admin/emails",
    }
    res = queue_email(
        email_type=EMAIL_TYPE_ADMIN_TEST,
        event_key=event_key,
        recipient_email=target,
        recipient_name=target.split("@")[0],
        user_id=(actor or {}).get("id"),
        subject="FLY Brevo SMTP Diagnostic Test Email",
        payload=payload,
        sync=True,
    )
    if not res:
        return 500, {"error": "Could not enqueue diagnostic test email."}
    safe_res = dict(res)
    safe_res["payload"] = _scrub_sensitive_context(_safe_json_loads(safe_res.pop("payload_json", None)))
    return (200 if res["status"] == "SENT" else 502), {
        "success": res["status"] == "SENT",
        "email": safe_res,
    }


# ------------------------------------------------------------------------------
# DOMAIN DATA LOADERS & 9 TRANSACTIONAL EMAIL TRIGGERS
# ------------------------------------------------------------------------------

def _load_booking_context(booking_reference: str) -> Optional[dict]:
    conn = database.get_db()
    try:
        row = conn.execute(
            """
            SELECT b.*, a.id as account_id, a.username, a.emailAddress as account_email, a.display_name,
                   al.name as airline_name, al.IATA as airline_iata,
                   f.flight_number, f.dep_datetime, f.arr_datetime, f.status as flight_status,
                   da.name as dep_airport, da.city as dep_city, da.IATA as dep_iata,
                   aa.name as arr_airport, aa.city as arr_city, aa.IATA as arr_iata
            FROM bookings b
            JOIN accounts a ON b.id_account = a.id
            JOIN flights f ON b.id_flight = f.id
            JOIN airLines al ON f.id_airline = al.id
            JOIN airports da ON f.dep_airport = da.id
            JOIN airports aa ON f.arr_airport = aa.id
            WHERE b.booking_reference = ?
            """,
            (booking_reference,),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["payments"] = [
            dict(p)
            for p in conn.execute(
                "SELECT * FROM payments WHERE booking_reference = ? ORDER BY id DESC",
                (booking_reference,),
            ).fetchall()
        ]
        d["tickets"] = [
            dict(t)
            for t in conn.execute(
                "SELECT * FROM tickets WHERE booking_reference = ? ORDER BY passenger_index ASC, id ASC",
                (booking_reference,),
            ).fetchall()
        ]
        return d
    finally:
        conn.close()


def trigger_registration_confirmation(
    *,
    account_id: int,
    full_name: str,
    username: str,
    email: str,
    verification_token: Optional[str] = None,
    sync: bool = False,
) -> Optional[dict]:
    cfg = get_email_config()
    verification_url = f"{cfg.app_base_url}/api/auth/verify-email?token={verification_token}" if verification_token else None
    payload = {
        "preheader": f"Welcome to FLY, {full_name}. Your account is ready.",
        "full_name": full_name or username,
        "username": username,
        "email": email,
        "verification_url": verification_url,
        "login_url": f"{cfg.app_base_url}/login",
    }
    return queue_email(
        email_type=EMAIL_TYPE_REGISTRATION,
        event_key=f"account:{account_id}:welcome",
        recipient_email=email,
        recipient_name=full_name or username,
        user_id=account_id,
        subject="Welcome to FLY — Account Registration Confirmation",
        payload=payload,
        sync=sync,
    )


def trigger_booking_confirmation_and_eticket(
    booking_reference: str,
    sync: bool = False,
) -> dict:
    """
    Triggers:
    1) Booking Confirmation Email (B)
    2) Payment Successful Email (D)
    3) E-Ticket Email with PDF + QR Verification (C) (when tickets are ISSUED)
    Uses real database records and never rolls back confirmed transactions.
    """
    results: Dict[str, Optional[dict]] = {"booking": None, "payment": None, "eticket": None}
    ctx = _load_booking_context(booking_reference)
    if not ctx:
        return results

    cfg = get_email_config()
    recipient = (ctx.get("contact_email") or ctx.get("account_email") or "").strip()
    if not recipient:
        return results

    bundle = database.get_ticket_data(booking_reference) or {}
    fb = bundle.get("fareBreakdown") or _safe_json_loads(ctx.get("fare_breakdown_json"))
    pax_list = fb.get("passengerFares") or []
    pax_names = bundle.get("passengerNames") or [p.get("passengerName") for p in pax_list if p.get("passengerName")] or [ctx.get("display_name") or ctx.get("username")]
    lead_name = pax_names[0] if pax_names else "Passenger"
    flight_num = ctx.get("flight_number") or f"{ctx.get('airline_iata')}-{100 + int(ctx['id_flight']) % 900}"
    pnr = ctx.get("pnr_code") or booking_reference
    latest_pay = next((p for p in ctx["payments"] if p.get("status") == "PAID"), None) or (ctx["payments"][0] if ctx["payments"] else {})
    view_url = f"{cfg.app_base_url}/booking-status/{booking_reference}"
    ticket_url = f"{cfg.app_base_url}/ticket/{booking_reference}"

    # B. Booking Confirmation Email
    booking_payload = {
        "preheader": f"Confirmed flight {ctx['airline_name']} {flight_num} | PNR {pnr}",
        "passenger_name": lead_name,
        "booking_reference": booking_reference,
        "pnr_code": pnr,
        "booking_date": database.format_local_dt(ctx.get("created_at"), include_tz=True),
        "airline_name": ctx.get("airline_name"),
        "flight_number": flight_num,
        "dep_airport": ctx.get("dep_airport"),
        "dep_city": ctx.get("dep_city"),
        "dep_iata": ctx.get("dep_iata"),
        "arr_airport": ctx.get("arr_airport"),
        "arr_city": ctx.get("arr_city"),
        "arr_iata": ctx.get("arr_iata"),
        "dep_datetime": ctx.get("dep_datetime"),
        "arr_datetime": ctx.get("arr_datetime"),
        "cabin_class": ctx.get("cabin_class") or "ECONOMY",
        "passenger_count": len(ctx["tickets"]) or len(pax_list) or 1,
        "total_amount_formatted": _format_bdt(ctx.get("total_amount")),
        "payment_status": latest_pay.get("status") or ctx.get("payment_status") or "PAID",
        "booking_status": ctx.get("status") or "CONFIRMED",
        "view_booking_url": view_url,
    }
    results["booking"] = queue_email(
        email_type=EMAIL_TYPE_BOOKING_CONFIRMATION,
        event_key=f"booking:{booking_reference}:confirmed",
        recipient_email=recipient,
        recipient_name=lead_name,
        user_id=ctx.get("account_id"),
        booking_id=ctx.get("id"),
        booking_reference=booking_reference,
        pnr_code=pnr,
        subject=f"FLY Booking Confirmed — {ctx['dep_iata']} to {ctx['arr_iata']} (PNR: {pnr})",
        payload=booking_payload,
        sync=sync,
    )

    # D. Payment Successful Email
    if latest_pay:
        txn_id = latest_pay.get("transaction_ref") or f"PAY-{ctx['id']}"
        pay_payload = {
            "preheader": f"Payment received: {_format_bdt(latest_pay.get('amount') or ctx.get('total_amount'))} for {booking_reference}",
            "passenger_name": lead_name,
            "transaction_id": txn_id,
            "booking_reference": booking_reference,
            "pnr_code": pnr,
            "payment_method": latest_pay.get("payment_method") or "CARD",
            "paid_amount_formatted": _format_bdt(latest_pay.get("amount") or ctx.get("total_amount")),
            "currency": latest_pay.get("currency") or "BDT",
            "payment_date": database.format_local_dt(ctx.get("paid_at") or latest_pay.get("created_at"), include_tz=True),
            "payment_status": latest_pay.get("status") or "PAID",
            "view_booking_url": view_url,
        }
        results["payment"] = queue_email(
            email_type=EMAIL_TYPE_PAYMENT_SUCCESS,
            event_key=f"payment:{booking_reference}:{txn_id}:PAID",
            recipient_email=recipient,
            recipient_name=lead_name,
            user_id=ctx.get("account_id"),
            booking_id=ctx.get("id"),
            booking_reference=booking_reference,
            pnr_code=pnr,
            subject=f"FLY Payment Successful — {booking_reference} ({_format_bdt(latest_pay.get('amount'))})",
            payload=pay_payload,
            sync=sync,
        )

    # C. E-Ticket Email (only when at least one ticket is actually ISSUED)
    bundle_tickets = bundle.get("tickets") or []
    issued_tickets = [t for t in bundle_tickets if str(t.get("issuanceState") or t.get("ticketStatus") or "").upper() in ("ISSUED", "PARTIALLY_USED")]
    if issued_tickets:
        ticket_rows = []
        for idx, tr in enumerate(issued_tickets):
            pf = pax_list[idx] if idx < len(pax_list) else {}
            ptype = (pf.get("passengerType") or "").upper()
            seat_mode = (pf.get("infantSeatMode") or "").upper()
            seat_str = tr.get("seatCodes") or "--"
            if ptype == "INFANT" and seat_mode == "LAP":
                seat_str = "Lap Infant – No Separate Seat"
            ticket_rows.append({
                "passenger_name": tr.get("passengerName") or lead_name,
                "passenger_type": ptype.title() if ptype else "",
                "ticket_number": tr.get("ticketNumber"),
                "seat_display": seat_str,
            })

        fare_rows = []
        if fb:
            if float(fb.get("adultTotal") or 0) > 0:
                fare_rows.append({"label": "Adult Fare (100%)", "amount": _format_bdt(fb.get("adultTotal"))})
            if float(fb.get("childTotal") or 0) > 0:
                fare_rows.append({"label": "Child Fare (75%)", "amount": _format_bdt(fb.get("childTotal"))})
            if float(fb.get("infantSeatTotal") or 0) > 0:
                fare_rows.append({"label": "Infant Separate Seat Fare (50%)", "amount": _format_bdt(fb.get("infantSeatTotal"))})
            if float(fb.get("lapFeeTotal") or 0) > 0:
                fare_rows.append({"label": "Lap Infant Fee (10%)", "amount": _format_bdt(fb.get("lapFeeTotal"))})
            if float(fb.get("taxesAndCharges") or 0) > 0 or float(fb.get("taxes") or 0) > 0:
                taxes = fb.get("taxesAndCharges") or (float(fb.get("taxes") or 0) + float(fb.get("airlineCharges") or 0))
                fare_rows.append({"label": "Taxes & Airport Charges", "amount": _format_bdt(taxes)})
            if float(fb.get("baggageFee") or 0) > 0:
                fare_rows.append({"label": "Extra Baggage", "amount": _format_bdt(fb.get("baggageFee"))})
            if float(fb.get("promoDiscount") or 0) > 0:
                fare_rows.append({"label": "Promo Discount", "amount": f"-{_format_bdt(fb.get('promoDiscount'))}"})
        fare_rows.append({"label": "Grand Total Paid", "amount": _format_bdt(ctx.get("total_amount")), "is_total": True})

        eticket_payload = {
            "preheader": f"E-Ticket issued for {ctx['dep_iata']}->{ctx['arr_iata']} (PNR {pnr})",
            "primary_passenger": lead_name,
            "primary_ticket_number": issued_tickets[0].get("ticketNumber"),
            "booking_reference": booking_reference,
            "pnr_code": pnr,
            "airline_name": ctx.get("airline_name"),
            "flight_number": flight_num,
            "dep_airport": ctx.get("dep_airport"),
            "dep_city": ctx.get("dep_city"),
            "dep_iata": ctx.get("dep_iata"),
            "arr_airport": ctx.get("arr_airport"),
            "arr_city": ctx.get("arr_city"),
            "arr_iata": ctx.get("arr_iata"),
            "dep_datetime": ctx.get("dep_datetime"),
            "arr_datetime": ctx.get("arr_datetime"),
            "cabin_class": ctx.get("cabin_class") or "ECONOMY",
            "baggage_summary": issued_tickets[0].get("baggageAllowance") or "Standard Cabin & Checked Allowance",
            "tickets": ticket_rows,
            "fare_rows": fare_rows,
            "verify_url": issued_tickets[0].get("verifyUrl"),
            "view_ticket_url": ticket_url,
        }
        results["eticket"] = queue_email(
            email_type=EMAIL_TYPE_ETICKET,
            event_key=f"eticket:{booking_reference}:{issued_tickets[0].get('ticketNumber')}",
            recipient_email=recipient,
            recipient_name=lead_name,
            user_id=ctx.get("account_id"),
            booking_id=ctx.get("id"),
            booking_reference=booking_reference,
            pnr_code=pnr,
            subject=f"FLY E-Ticket Issued — {ctx['airline_name']} {flight_num} (PNR: {pnr})",
            payload=eticket_payload,
            sync=sync,
        )

    return results


def trigger_payment_failed(
    booking_reference: str,
    *,
    failure_status: str = "FAILED",
    failure_reason: str = "Payment gateway declined or timed out.",
    attempt_key: Optional[str] = None,
    sync: bool = False,
) -> Optional[dict]:
    ctx = _load_booking_context(booking_reference)
    if not ctx:
        return None
    recipient = (ctx.get("contact_email") or ctx.get("account_email") or "").strip()
    if not recipient:
        return None
    cfg = get_email_config()
    lead_name = ctx.get("display_name") or ctx.get("username") or "Passenger"
    payload = {
        "preheader": f"Action required: payment for {booking_reference} was {failure_status}.",
        "passenger_name": lead_name,
        "booking_reference": booking_reference,
        "pnr_code": ctx.get("pnr_code") or "--",
        "payment_status": failure_status,
        "amount_formatted": _format_bdt(ctx.get("total_amount")),
        "failure_reason": failure_reason,
        "retry_payment_url": f"{cfg.app_base_url}/checkout/{booking_reference}",
    }
    key = attempt_key or f"payfail:{booking_reference}:{int(time.time())}"
    return queue_email(
        email_type=EMAIL_TYPE_PAYMENT_FAILED,
        event_key=key,
        recipient_email=recipient,
        recipient_name=lead_name,
        user_id=ctx.get("account_id"),
        booking_id=ctx.get("id"),
        booking_reference=booking_reference,
        pnr_code=ctx.get("pnr_code"),
        subject=f"FLY Payment Failed — Action Required ({booking_reference})",
        payload=payload,
        sync=sync,
    )


def trigger_payment_pending(booking_reference: str, sync: bool = False) -> Optional[dict]:
    ctx = _load_booking_context(booking_reference)
    if not ctx:
        return None
    recipient = (ctx.get("contact_email") or ctx.get("account_email") or "").strip()
    if not recipient:
        return None
    cfg = get_email_config()
    lead_name = ctx.get("display_name") or ctx.get("username") or "Passenger"
    flight_num = ctx.get("flight_number") or f"{ctx.get('airline_iata')}-{100 + int(ctx['id_flight']) % 900}"
    payload = {
        "preheader": f"Complete payment for your held seats ({booking_reference}).",
        "passenger_name": lead_name,
        "booking_reference": booking_reference,
        "airline_name": ctx.get("airline_name"),
        "flight_number": flight_num,
        "route_display": f"{ctx.get('dep_iata')} -> {ctx.get('arr_iata')}",
        "total_amount_formatted": _format_bdt(ctx.get("total_amount")),
        "hold_expires_at": ctx.get("lock_expires_at") or "",
        "retry_payment_url": f"{cfg.app_base_url}/checkout/{booking_reference}",
    }
    return queue_email(
        email_type=EMAIL_TYPE_PAYMENT_PENDING,
        event_key=f"paypending:{booking_reference}",
        recipient_email=recipient,
        recipient_name=lead_name,
        user_id=ctx.get("account_id"),
        booking_id=ctx.get("id"),
        booking_reference=booking_reference,
        pnr_code=ctx.get("pnr_code"),
        subject=f"FLY Booking Held — Complete Payment ({booking_reference})",
        payload=payload,
        sync=sync,
    )


def trigger_booking_cancellation(
    booking_reference: str,
    *,
    cancellation_ref: str = "",
    cancellation_fee_bdt: float = 0.0,
    refundable_bdt: float = 0.0,
    refund_eligibility: str = "PENDING_REVIEW",
    cancellation_status: str = "CANCELLED",
    sync: bool = False,
) -> Optional[dict]:
    ctx = _load_booking_context(booking_reference)
    if not ctx:
        return None
    recipient = (ctx.get("contact_email") or ctx.get("account_email") or "").strip()
    if not recipient:
        return None
    cfg = get_email_config()
    pax_names = [t.get("passenger_name") for t in ctx.get("tickets") or [] if t.get("passenger_name")]
    lead_name = pax_names[0] if pax_names else (ctx.get("display_name") or ctx.get("username") or "Passenger")
    flight_num = ctx.get("flight_number") or f"{ctx.get('airline_iata')}-{100 + int(ctx['id_flight']) % 900}"
    pnr = ctx.get("pnr_code") or booking_reference
    paid_bdt = sum(float(p.get("amount") or 0) for p in ctx["payments"] if p.get("status") == "PAID") or float(ctx.get("total_amount") or 0)

    payload = {
        "preheader": f"Cancellation confirmation for {booking_reference} (PNR {pnr}).",
        "passenger_name": lead_name,
        "passenger_names": ", ".join(pax_names) if pax_names else lead_name,
        "booking_reference": booking_reference,
        "pnr_code": pnr,
        "cancellation_ref": cancellation_ref,
        "airline_name": ctx.get("airline_name"),
        "flight_number": flight_num,
        "route_display": f"{ctx.get('dep_iata')} -> {ctx.get('arr_iata')}",
        "dep_datetime": ctx.get("dep_datetime"),
        "cancellation_date": database.format_local_dt(include_tz=True),
        "cancellation_status": cancellation_status,
        "original_paid_formatted": _format_bdt(paid_bdt),
        "cancellation_fee_formatted": _format_bdt(cancellation_fee_bdt),
        "refund_eligibility": refund_eligibility,
        "estimated_refund_formatted": _format_bdt(refundable_bdt),
        "view_booking_url": f"{cfg.app_base_url}/booking-status/{booking_reference}",
    }
    return queue_email(
        email_type=EMAIL_TYPE_BOOKING_CANCELLATION,
        event_key=f"cancel:{booking_reference}:{cancellation_ref or cancellation_status}",
        recipient_email=recipient,
        recipient_name=lead_name,
        user_id=ctx.get("account_id"),
        booking_id=ctx.get("id"),
        booking_reference=booking_reference,
        pnr_code=pnr,
        subject=f"FLY Booking Cancelled — {booking_reference} (PNR: {pnr})",
        payload=payload,
        sync=sync,
    )


def trigger_refund_confirmation(
    refund_ref: str,
    sync: bool = False,
) -> Optional[dict]:
    """
    Triggers Refund Confirmation Email strictly after refund reaches confirmed `REFUNDED` status.
    """
    conn = database.get_db()
    try:
        r = conn.execute(
            """
            SELECT r.*, b.pnr_code, b.contact_email, b.total_amount,
                   a.emailAddress as account_email, a.display_name, a.username
            FROM refunds r
            JOIN bookings b ON r.booking_reference = b.booking_reference
            JOIN accounts a ON r.id_account = a.id
            WHERE UPPER(r.refund_ref) = UPPER(?)
            """,
            (refund_ref,),
        ).fetchone()
        if not r:
            return None
        r_dict = dict(r)
        if str(r_dict.get("status") or "").upper() != "REFUNDED":
            # Guard: NEVER send settled refund confirmation before REFUNDED state
            return None

        pay_row = conn.execute(
            "SELECT transaction_ref, payment_method, amount FROM payments WHERE booking_reference = ? AND status = 'PAID' ORDER BY id DESC LIMIT 1",
            (r_dict["booking_reference"],),
        ).fetchone()
        quote_row = None
        if r_dict.get("quote_id"):
            quote_row = conn.execute(
                "SELECT original_paid_minor, final_refund_minor FROM refund_quotes WHERE id = ?",
                (r_dict["quote_id"],),
            ).fetchone()
    finally:
        conn.close()

    recipient = (r_dict.get("contact_email") or r_dict.get("account_email") or "").strip()
    if not recipient:
        return None
    cfg = get_email_config()
    lead_name = r_dict.get("display_name") or r_dict.get("username") or "Passenger"
    b_ref = r_dict["booking_reference"]
    pnr = r_dict.get("pnr_code") or b_ref
    orig_paid_bdt = (quote_row["original_paid_minor"] / 100.0) if quote_row else float(r_dict.get("total_amount") or 0)
    refund_bdt = (r_dict.get("settled_amount_minor") or r_dict.get("approved_amount_minor") or 0) / 100.0
    fee_bdt = max(0.0, orig_paid_bdt - ((quote_row["final_refund_minor"] / 100.0) if quote_row else refund_bdt))

    payload = {
        "preheader": f"Refund of {_format_bdt(refund_bdt)} confirmed for {b_ref}.",
        "passenger_name": lead_name,
        "booking_reference": b_ref,
        "pnr_code": pnr,
        "original_transaction_id": (pay_row["transaction_ref"] if pay_row else "ORIGINAL-PAYMENT"),
        "refund_transaction_id": r_dict.get("provider_ref") or r_dict["refund_ref"],
        "original_paid_formatted": _format_bdt(orig_paid_bdt),
        "cancellation_fee_formatted": _format_bdt(fee_bdt),
        "refund_amount_formatted": _format_bdt(refund_bdt),
        "refund_method": r_dict.get("refund_method") or (pay_row["payment_method"] if pay_row else "ORIGINAL_PAYMENT_METHOD"),
        "refund_date": database.format_local_dt(r_dict.get("updated_at"), include_tz=True),
        "refund_status": "REFUNDED",
        "view_booking_url": f"{cfg.app_base_url}/booking-status/{b_ref}",
    }
    return queue_email(
        email_type=EMAIL_TYPE_REFUND_CONFIRMATION,
        event_key=f"refund:{r_dict['refund_ref']}:REFUNDED",
        recipient_email=recipient,
        recipient_name=lead_name,
        user_id=r_dict.get("id_account"),
        booking_reference=b_ref,
        pnr_code=pnr,
        subject=f"FLY Refund Confirmed — {b_ref} ({_format_bdt(refund_bdt)})",
        payload=payload,
        sync=sync,
    )


def trigger_password_reset_email(
    *,
    account_id: int,
    full_name: str,
    username: str,
    email: str,
    raw_token: str,
    token_id: int,
    expiry_minutes: int,
) -> Optional[dict]:
    cfg = get_email_config()
    reset_url = f"{cfg.app_base_url}/reset-password?token={raw_token}"
    payload = {
        "preheader": "Reset your FLY Flight Booking password (single-use link).",
        "full_name": full_name or username,
        "username": username,
        "reset_url": reset_url,
        "expiry_minutes": expiry_minutes,
    }
    return queue_email(
        email_type=EMAIL_TYPE_PASSWORD_RESET,
        event_key=f"pwdreset:{token_id}",
        recipient_email=email,
        recipient_name=full_name or username,
        user_id=account_id,
        subject="FLY Security — Password Reset Request",
        payload=payload,
        sync=True,
    )


def trigger_flight_schedule_change(
    *,
    flight_id: int,
    old_dep: str,
    old_arr: str,
    old_status: str,
    new_dep: str,
    new_arr: str,
    new_status: str,
    sync: bool = False,
) -> int:
    """
    Notifies all CONFIRMED (or ISSUED) bookings on `flight_id` when schedule/status changes meaningfully.
    Returns count of queued/sent notifications.
    """
    if (old_dep, old_arr, str(old_status).upper()) == (new_dep, new_arr, str(new_status).upper()):
        return 0

    conn = database.get_db()
    try:
        rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT b.id as booking_id, b.booking_reference, b.pnr_code, b.contact_email,
                       a.id as account_id, a.emailAddress as account_email, a.display_name, a.username,
                       al.name as airline_name, al.IATA as airline_iata,
                       f.flight_number, da.IATA as dep_iata, aa.IATA as arr_iata
                FROM bookings b
                JOIN accounts a ON b.id_account = a.id
                JOIN flights f ON b.id_flight = f.id
                JOIN airLines al ON f.id_airline = al.id
                JOIN airports da ON f.dep_airport = da.id
                JOIN airports aa ON f.arr_airport = aa.id
                WHERE b.id_flight = ? AND b.status IN ('CONFIRMED', 'AWAITING_TICKET_ISSUANCE')
                """,
                (flight_id,),
            ).fetchall()
        ]
    finally:
        conn.close()

    cfg = get_email_config()
    change_sig = f"{new_dep}|{new_arr}|{str(new_status).upper()}"
    sent_count = 0
    for row in rows:
        recipient = (row.get("contact_email") or row.get("account_email") or "").strip()
        if not recipient:
            continue
        lead_name = row.get("display_name") or row.get("username") or "Passenger"
        flight_num = row.get("flight_number") or f"{row.get('airline_iata')}-{100 + int(flight_id) % 900}"
        b_ref = row["booking_reference"]
        pnr = row.get("pnr_code") or b_ref
        payload = {
            "preheader": f"Important schedule update for {flight_num} ({b_ref}).",
            "passenger_name": lead_name,
            "booking_reference": b_ref,
            "pnr_code": pnr,
            "airline_name": row.get("airline_name"),
            "flight_number": flight_num,
            "route_display": f"{row.get('dep_iata')} -> {row.get('arr_iata')}",
            "old_dep_datetime": old_dep,
            "old_arr_datetime": old_arr,
            "old_status": old_status,
            "new_dep_datetime": new_dep,
            "new_arr_datetime": new_arr,
            "new_status": new_status,
            "view_booking_url": f"{cfg.app_base_url}/booking-status/{b_ref}",
        }
        res = queue_email(
            email_type=EMAIL_TYPE_FLIGHT_SCHEDULE_CHANGE,
            event_key=f"sched:{flight_id}:{b_ref}:{change_sig}",
            recipient_email=recipient,
            recipient_name=lead_name,
            user_id=row.get("account_id"),
            booking_id=row.get("booking_id"),
            booking_reference=b_ref,
            pnr_code=pnr,
            subject=f"FLY Flight Schedule Change — {row.get('airline_name')} {flight_num} (PNR: {pnr})",
            payload=payload,
            sync=sync,
        )
        if res:
            sent_count += 1
    return sent_count


# ------------------------------------------------------------------------------
# ADMIN DASHBOARD QUERIES (NO SECRETS EXPOSED)
# ------------------------------------------------------------------------------

def get_email_stats(airline_scope: Optional[int] = None) -> dict:
    conn = database.get_db()
    try:
        where = "1=1"
        params: list = []
        if airline_scope:
            where = "b.id_flight IN (SELECT id FROM flights WHERE id_airline = ?)"
            params.append(int(airline_scope))
        row = conn.execute(
            f"""
            SELECT COUNT(*) as total,
                   SUM(CASE WHEN e.status = 'SENT' THEN 1 ELSE 0 END) as sentCount,
                   SUM(CASE WHEN e.status = 'FAILED' THEN 1 ELSE 0 END) as failedCount,
                   SUM(CASE WHEN e.status IN ('PENDING', 'PROCESSING') THEN 1 ELSE 0 END) as pendingCount
            FROM email_logs e
            LEFT JOIN bookings b ON e.booking_reference = b.booking_reference
            WHERE {where}
            """,
            params,
        ).fetchone()
        return {
            "total": int(row["total"] or 0),
            "sentCount": int(row["sentCount"] or 0),
            "failedCount": int(row["failedCount"] or 0),
            "pendingCount": int(row["pendingCount"] or 0),
        }
    finally:
        conn.close()


def list_email_logs(
    *,
    q: str = "",
    email_type: str = "",
    status: str = "",
    airline_scope: Optional[int] = None,
    limit: int = 100,
) -> List[dict]:
    where = ["1=1"]
    params: list = []
    if airline_scope:
        where.append("b.id_flight IN (SELECT id FROM flights WHERE id_airline = ?)")
        params.append(int(airline_scope))
    if q:
        kw = f"%{q.strip()}%"
        where.append("(e.pnr_code LIKE ? OR e.booking_reference LIKE ? OR e.recipient_email LIKE ? OR e.subject LIKE ?)")
        params.extend([kw, kw, kw, kw])
    if email_type:
        where.append("UPPER(e.email_type) = UPPER(?)")
        params.append(email_type.strip())
    if status:
        where.append("UPPER(e.status) = UPPER(?)")
        params.append(status.strip())

    params.append(max(1, min(int(limit), 300)))
    conn = database.get_db()
    try:
        rows = conn.execute(
            f"""
            SELECT e.id, e.user_id, e.booking_id, e.booking_reference, e.pnr_code,
                   e.recipient_email, e.recipient_name, e.email_type, e.subject,
                   e.status, e.provider, e.provider_message_id, e.attempt_count,
                   e.last_error, e.has_pdf_attachment, e.has_qr_attachment,
                   e.created_at, e.updated_at, e.sent_at
            FROM email_logs e
            LEFT JOIN bookings b ON e.booking_reference = b.booking_reference
            WHERE {' AND '.join(where)}
            ORDER BY e.id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_email_log_detail(log_id: int, airline_scope: Optional[int] = None) -> Optional[dict]:
    conn = database.get_db()
    try:
        row = conn.execute(
            """
            SELECT e.*, f.id_airline as booking_airline_id
            FROM email_logs e
            LEFT JOIN bookings b ON e.booking_reference = b.booking_reference
            LEFT JOIN flights f ON b.id_flight = f.id
            WHERE e.id = ?
            """,
            (int(log_id),),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        if airline_scope and d.get("booking_airline_id") and int(d["booking_airline_id"]) != int(airline_scope):
            return {"_forbidden": True}
        d["payload"] = _scrub_sensitive_context(_safe_json_loads(d.pop("payload_json", None)))
        return d
    finally:
        conn.close()
