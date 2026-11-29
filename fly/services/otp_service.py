"""
FLY Payment Email OTP Service
Generates, hashes, dispatches, and atomically verifies 6-digit single-use OTP
codes sent to the booking email address before confirming payment and issuing tickets.
Supports live SMTP delivery when configured, and honest notification_outbox + dev preview fallback in local development.
"""

import hashlib
import hmac
import json
import os
import secrets
import smtplib
from datetime import datetime, timedelta
from email.message import EmailMessage
import database
from config import Config
from fly.middleware.auth import verify_booking_access

DEV_MAILBOX_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "database", ".dev_mailbox")


def send_fly_email(recipient_email: str, subject: str, body: str, allow_dev_mailbox: bool = True) -> tuple:
    """
    Central email dispatcher for FLY (OTP verification & cancellation notifications).
    - If SMTP/MAIL_* is configured in environment: sends real email via smtplib (supports auth and local test SMTP).
    - If explicitly disabled/unavailable (EMAIL_SIMULATED_UNAVAILABLE=true or SMTP error): fails loudly without silently accepting.
    - If unconfigured in local development: stores message in gitignored database/.dev_mailbox/ (NEVER in API JSON or Admin UI).
    Returns (ok: bool, delivery_mode: str, error_msg: str|None).
    """
    if os.environ.get("EMAIL_SIMULATED_UNAVAILABLE", "").lower() in ("1", "true", "yes"):
        return False, "UNAVAILABLE", "Email delivery service is temporarily unavailable. Please retry shortly."

    if Config.is_smtp_configured():
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = Config.SMTP_FROM
        msg["To"] = recipient_email
        msg.set_content(body)
        try:
            if Config.SMTP_PORT == 465 and not Config.SMTP_USE_TLS:
                with smtplib.SMTP_SSL(Config.SMTP_HOST, Config.SMTP_PORT, timeout=12) as server:
                    if Config.SMTP_USER and Config.SMTP_PASSWORD:
                        server.login(Config.SMTP_USER, Config.SMTP_PASSWORD)
                    server.send_message(msg)
            else:
                with smtplib.SMTP(Config.SMTP_HOST, Config.SMTP_PORT, timeout=12) as server:
                    if Config.SMTP_USE_TLS:
                        server.starttls()
                    if Config.SMTP_USER and Config.SMTP_PASSWORD:
                        server.login(Config.SMTP_USER, Config.SMTP_PASSWORD)
                    server.send_message(msg)
            return True, "SMTP_EMAIL", None
        except Exception as exc:
            return False, "SMTP_FAILED", f"Email delivery failed ({type(exc).__name__})."

    if allow_dev_mailbox and Config.ENV != "production":
        try:
            os.makedirs(DEV_MAILBOX_DIR, exist_ok=True)
            ts = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
            fname = f"{ts}_{secrets.token_hex(4)}.json"
            with open(os.path.join(DEV_MAILBOX_DIR, fname), "w", encoding="utf-8") as fp:
                json.dump(
                    {
                        "to": recipient_email,
                        "from": Config.SMTP_FROM,
                        "subject": subject,
                        "body": body,
                        "createdAt": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
                    },
                    fp,
                    indent=2,
                )
            return True, "DEV_LOCAL_MAILBOX", None
        except Exception as exc:
            return False, "MAILBOX_ERROR", str(exc)

    return False, "UNCONFIGURED", "Email service is not configured on this server (MAIL_SERVER / SMTP_HOST missing)."


def send_cancellation_otp_email(recipient_email: str, customer_name: str, booking_ref: str, ticket_number: str, dep_city: str, arr_city: str, dep_date: str, raw_otp: str) -> tuple:
    subject = "FLY - Verify Your Ticket Cancellation Request"
    body = (
        f"Dear {customer_name},\n\n"
        f"We received a request to cancel your flight ticket.\n\n"
        f"Booking Reference: {booking_ref}\n"
        f"Ticket Number: {ticket_number}\n"
        f"Flight: {dep_city} to {arr_city}\n"
        f"Departure Date: {dep_date}\n\n"
        f"Your cancellation verification code is:\n\n"
        f"{raw_otp}\n\n"
        f"This OTP will expire in {Config.CANCELLATION_OTP_TTL_MINUTES} minutes.\n\n"
        f"If you did not request this cancellation, please do not share this code with anyone.\n\n"
        f"Your ticket will NOT be cancelled until our administration team reviews and approves your request.\n\n"
        f"Thank you,\n"
        f"FLY Customer Support Team\n"
    )
    return send_fly_email(recipient_email, subject, body)



def send_cancellation_received_email(recipient_email: str, customer_name: str, booking_ref: str, ticket_number: str, dep_city: str, arr_city: str, refund_amount_text: str) -> tuple:
    subject = "FLY - Cancellation Request Received"
    body = (
        f"Dear {customer_name},\n\n"
        f"Your ticket cancellation request has been successfully submitted.\n\n"
        f"Booking Reference: {booking_ref}\n"
        f"Ticket Number: {ticket_number}\n"
        f"Flight: {dep_city} to {arr_city}\n\n"
        f"Request Status: Pending Admin Approval\n\n"
        f"Estimated Refund: {refund_amount_text}\n\n"
        f"Our administration team will review your request.\n\n"
        f"Your ticket is still active until the cancellation is officially approved.\n\n"
        f"We will notify you by email once a decision has been made.\n\n"
        f"Thank you,\n"
        f"FLY Customer Support Team\n"
    )
    return send_fly_email(recipient_email, subject, body)



def send_cancellation_accepted_email(recipient_email: str, customer_name: str, booking_ref: str, ticket_number: str, dep_city: str, arr_city: str, original_text: str, deduction_text: str, refund_text: str, refund_method: str, refund_status: str) -> tuple:
    subject = "FLY - Your Ticket Cancellation Has Been Accepted"
    body = (
        f"Dear {customer_name},\n\n"
        f"Your ticket cancellation request has been approved and your ticket has been successfully cancelled.\n\n"
        f"Cancellation Details:\n\n"
        f"Booking Reference: {booking_ref}\n"
        f"Ticket Number: {ticket_number}\n"
        f"Flight: {dep_city} to {arr_city}\n\n"
        f"Original Ticket Amount: {original_text}\n"
        f"Cancellation Charges: {deduction_text}\n"
        f"Refund Amount: {refund_text}\n"
        f"Refund Method: {refund_method}\n\n"
        f"Cancellation Status: CANCELLED\n\n"
        f"Refund Status: {refund_status}\n\n"
        f"Your refund will be processed according to the applicable payment provider's processing timeline.\n\n"
        f"You can track the refund from your My Bookings section.\n\n"
        f"Thank you,\n"
        f"FLY Customer Support Team\n"
    )
    return send_fly_email(recipient_email, subject, body)



def send_cancellation_rejected_email(recipient_email: str, customer_name: str, booking_ref: str, ticket_number: str, rejection_reason: str) -> tuple:
    subject = "FLY - Ticket Cancellation Request Update"
    body = (
        f"Dear {customer_name},\n\n"
        f"We have reviewed your ticket cancellation request.\n\n"
        f"Unfortunately, your request could not be approved.\n\n"
        f"Booking Reference: {booking_ref}\n"
        f"Ticket Number: {ticket_number}\n\n"
        f"Reason: {rejection_reason}\n\n"
        f"Your ticket remains active and has not been cancelled.\n\n"
        f"Please visit My Bookings for more information.\n\n"
        f"Thank you,\n"
        f"FLY Customer Support Team\n"
    )
    return send_fly_email(recipient_email, subject, body)



def send_booking_confirmation_email(
    recipient_email: str,
    customer_name: str,
    booking_ref: str,
    pnr_code: str,
    route_text: str,
    dep_datetime: str,
    fare_breakdown: dict,
    total_amount: float,
    ticket_numbers: list,
) -> tuple:
    if not recipient_email or "@" not in recipient_email:
        return False, "SKIPPED", "Missing recipient email"
    fb = fare_breakdown or {}
    pax_lines = []
    for pf in fb.get("passengerFares") or []:
        is_lap = (pf.get("passengerType") == "infant" and not pf.get("hasOwnSeat"))
        if is_lap:
            pax_lines.append(
                f"- {pf.get('label', 'Infant')} (Lap Infant) | Seat: Not Assigned | "
                f"Ticket Fare: BDT 0 | Lap Fee ({pf.get('lapFeePct', 10)}%): BDT {int(round(float(pf.get('lapFee') or pf.get('finalFare') or 0))):,} "
                f"-> Amount: BDT {int(round(float(pf.get('finalFare') or 0))):,}"
            )
        else:
            pax_lines.append(
                f"- {pf.get('label', 'Passenger')} ({pf.get('travelType') or pf.get('passengerType', 'adult').title()}) | "
                f"Seat: {pf.get('seatCode', '--')} ({pf.get('seatClass', 'Economy')}) | "
                f"Base: BDT {int(round(float(pf.get('baseFare') or 0))):,} x {pf.get('fareRatePct', 100)}% = "
                f"Ticket BDT {int(round(float(pf.get('ticketFare') or 0))):,} | Lap Fee: BDT 0"
                + (f" | Seat Fee: BDT {int(round(float(pf.get('seatSelectionFee') or 0))):,}" if float(pf.get("seatSelectionFee") or 0) > 0 else "")
                + f" -> Amount: BDT {int(round(float(pf.get('finalFare') or 0))):,}"
            )
    pax_block = "\n".join(pax_lines) if pax_lines else "Standard itinerary fare applied."
    subject = f"FLY - Booking Confirmed & E-Ticket Issued (PNR {pnr_code})"
    body = (
        f"Dear {customer_name or 'Customer'},\n\n"
        f"Your FLY flight booking is confirmed and your e-ticket(s) have been issued.\n\n"
        f"Booking Reference: {booking_ref}\n"
        f"PNR Code: {pnr_code}\n"
        f"Route: {route_text}\n"
        f"Departure: {dep_datetime}\n"
        f"E-Ticket Number(s): {', '.join(ticket_numbers or []) or 'Issued'}\n\n"
        f"Passenger Fare Summary:\n{pax_block}\n\n"
        f"Adult Total: BDT {int(round(float(fb.get('adultTotal') or 0))):,}\n"
        f"Child Total: BDT {int(round(float(fb.get('childTotal') or 0))):,}\n"
        f"Infant Seat Fare (50%): BDT {int(round(float(fb.get('infantSeatTotal') or 0))):,}\n"
        f"Infant Lap Fee (10%): BDT {int(round(float(fb.get('lapFeeTotal') or 0))):,}\n"
        f"Seat Selection Fees: BDT {int(round(float(fb.get('seatSelectionFees') or fb.get('seatUpgradeFee') or 0))):,}\n"
        f"Taxes & Other Charges: BDT {int(round(float(fb.get('taxesAndCharges') or ((fb.get('taxes') or 0) + (fb.get('airlineCharges') or 0))))):,}\n"
        f"Promo Discount: -BDT {int(round(float(fb.get('discount') or 0))):,}\n"
        f"Grand Total Paid: BDT {int(round(float(total_amount or fb.get('totalPayable') or 0))):,}\n\n"
        f"You can view, download PDF, or verify QR tickets anytime from My Bookings.\n\n"
        f"Thank you,\n"
        f"FLY Aviation Support ({Config.SUPPORT_EMAIL})\n"
    )
    return send_fly_email(recipient_email, subject, body)


def hash_otp(booking_ref: str, otp_code: str) -> str:
    msg = f"{(booking_ref or '').strip().upper()}:{(otp_code or '').strip()}".encode("utf-8")
    key = (Config.SECRET_KEY or "fly-dev-secret").encode("utf-8")
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def mask_email(email: str) -> str:
    clean = (email or "").strip()
    if "@" not in clean:
        return "***"
    local, domain = clean.split("@", 1)
    if len(local) <= 2:
        masked_local = local[0] + "*" if local else "*"
    else:
        masked_local = local[:2] + ("*" * min(5, len(local) - 2))
    return f"{masked_local}@{domain}"


def _send_smtp_email(recipient_email: str, booking_ref: str, raw_otp: str, total_amount: float, ttl_minutes: int) -> tuple:
    """Attempts real SMTP email dispatch using configured environment credentials."""
    msg = EmailMessage()
    msg["Subject"] = f"FLY Payment Verification OTP ({raw_otp}) — Booking {booking_ref}"
    msg["From"] = Config.SMTP_FROM
    msg["To"] = recipient_email
    msg.set_content(
        f"Hello,\n\n"
        f"Your FLY Flight Booking payment verification code is: {raw_otp}\n\n"
        f"Booking Reference: {booking_ref}\n"
        f"Amount Payable: BDT {int(round(float(total_amount or 0))):,}\n"
        f"Valid For: {ttl_minutes} minutes (while your seat hold remains active)\n\n"
        f"Enter this 6-digit OTP on the Checkout & Payment page to confirm your booking and issue your e-ticket.\n"
        f"If you did not initiate this booking, do not share this code.\n\n"
        f"— FLY Aviation Support ({Config.SUPPORT_EMAIL})\n"
    )

    try:
        if Config.SMTP_PORT == 465 and not Config.SMTP_USE_TLS:
            with smtplib.SMTP_SSL(Config.SMTP_HOST, Config.SMTP_PORT, timeout=12) as server:
                server.login(Config.SMTP_USER, Config.SMTP_PASSWORD)
                server.send_message(msg)
        else:
            with smtplib.SMTP(Config.SMTP_HOST, Config.SMTP_PORT, timeout=12) as server:
                if Config.SMTP_USE_TLS:
                    server.starttls()
                server.login(Config.SMTP_USER, Config.SMTP_PASSWORD)
                server.send_message(msg)
        return True, None
    except Exception as exc:
        return False, str(exc)


def send_payment_otp(booking_ref: str, user: dict, recipient_email: str = None, ip_address: str = None) -> tuple:
    """
    Creates a new 6-digit OTP challenge for an active PENDING_PAYMENT booking, stores only its
    HMAC-SHA256 digest in SQLite, dispatches via SMTP if configured (or notification_outbox in dev),
    and returns (http_status, payload_dict).
    """
    ref = (booking_ref or "").strip()
    if not ref:
        return 400, {"error": "Booking reference is required.", "code": "MISSING_REF"}

    database.cleanup_expired_holds()
    conn = database.get_db(isolation_level=None)
    cursor = conn.cursor()
    try:
        cursor.execute("BEGIN IMMEDIATE;")
        booking = cursor.execute(
            """
            SELECT b.*, a.emailAddress as accountEmail, f.id_airline
            FROM bookings b
            JOIN accounts a ON b.id_account = a.id
            JOIN flights f ON b.id_flight = f.id
            WHERE b.booking_reference = ?
            """,
            (ref,),
        ).fetchone()

        if not booking:
            cursor.execute("ROLLBACK;")
            return 404, {"error": "Booking not found.", "code": "NOT_FOUND"}

        allowed, err_msg = verify_booking_access(booking, user)
        if not allowed:
            cursor.execute("ROLLBACK;")
            return 403, {"error": err_msg, "code": "FORBIDDEN"}

        if booking["status"] == "EXPIRED" or database.is_expired(booking["expires_at"]):
            cursor.execute("UPDATE bookings SET status = 'EXPIRED' WHERE booking_reference = ?", (ref,))
            cursor.execute("UPDATE reservations SET status = 'EXPIRED' WHERE booking_reference = ?", (ref,))
            cursor.execute("COMMIT;")
            return 410, {"error": "Your 15-minute seat hold has expired. Please select seats again.", "code": "RESERVATION_EXPIRED"}

        if booking["status"] != "PENDING_PAYMENT":
            cursor.execute("ROLLBACK;")
            return 409, {"error": f"OTP is only issued for pending payments (current status: {booking['status']}).", "code": "INVALID_STATE"}

        target_email = (recipient_email or booking["contact_email"] or booking["accountEmail"] or "").strip()
        if not target_email or "@" not in target_email or "." not in target_email.split("@")[-1]:
            cursor.execute("ROLLBACK;")
            return 400, {"error": "A valid booking email address is required to receive your payment OTP.", "code": "INVALID_EMAIL"}

        # Persist chosen booking email onto booking record cleanly
        if target_email != (booking["contact_email"] or "").strip():
            cursor.execute("UPDATE bookings SET contact_email = ? WHERE booking_reference = ?", (target_email, ref))

        now_dt = datetime.utcnow()
        now_iso = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        otp_ttl = min(Config.PAYMENT_OTP_TTL_MINUTES, Config.SEAT_LOCK_MINUTES)
        otp_exp_dt = now_dt + timedelta(minutes=otp_ttl)
        lock_exp_dt = database.parse_dt_utc(booking["expires_at"])
        if lock_exp_dt and lock_exp_dt < otp_exp_dt:
            otp_exp_dt = lock_exp_dt
        exp_iso = otp_exp_dt.strftime("%Y-%m-%d %H:%M:%S")

        raw_otp = f"{secrets.randbelow(1000000):06d}"
        otp_digest = hash_otp(ref, raw_otp)

        # Invalidate prior unconsumed OTPs for this booking before issuing fresh one
        cursor.execute(
            "UPDATE payment_otp_challenges SET revoked_at = ? WHERE booking_reference = ? AND consumed_at IS NULL AND revoked_at IS NULL",
            (now_iso, ref),
        )

        delivery_mode = "DEV_OUTBOX"
        outbox_status = "DISPATCHED_LOCAL_OUTBOX"
        smtp_err = None
        if Config.is_smtp_configured():
            sent_ok, smtp_err = _send_smtp_email(target_email, ref, raw_otp, booking["total_amount"], otp_ttl)
            if not sent_ok:
                cursor.execute("ROLLBACK;")
                return 502, {"error": f"Failed to deliver OTP email via SMTP: {smtp_err}", "code": "SMTP_DELIVERY_FAILED"}
            delivery_mode = "SMTP_EMAIL"
            outbox_status = "SENT_SMTP"

        cursor.execute(
            """
            INSERT INTO payment_otp_challenges (
                booking_reference, id_account, recipient_email, otp_hash, delivery_mode,
                attempts, max_attempts, created_at, expires_at
            )
            VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?)
            """,
            (ref, user["id"], target_email, otp_digest, delivery_mode, Config.PAYMENT_OTP_MAX_ATTEMPTS, now_iso, exp_iso),
        )

        # Never record plaintext OTP inside permanent audit logs; log safe delivery summary in outbox
        cursor.execute(
            """
            INSERT INTO notification_outbox (
                booking_reference, recipient_email, channel, subject, body_summary, status, metadata_json, created_at
            )
            VALUES (?, ?, 'EMAIL_OTP', ?, ?, ?, ?, ?)
            """,
            (
                ref,
                target_email,
                f"FLY Payment Verification OTP — {ref}",
                f"6-digit payment OTP dispatched to {mask_email(target_email)} via {delivery_mode} (valid until {exp_iso} UTC).",
                outbox_status,
                json.dumps({"deliveryMode": delivery_mode, "expiresAt": exp_iso}),
                now_iso,
            ),
        )

        database.log_audit_event(
            cursor,
            event_type="PAYMENT_OTP_SENT",
            result=delivery_mode,
            actor_id=user["id"],
            actor_role=user["role"],
            airline_id=booking["id_airline"],
            flight_id=booking["id_flight"],
            reservation_ref=ref,
            details=f"6-digit payment OTP issued to {mask_email(target_email)} ({delivery_mode}).",
            ip_address=ip_address,
        )
        cursor.execute("COMMIT;")

        payload = {
            "success": True,
            "bookingReference": ref,
            "maskedEmail": mask_email(target_email),
            "deliveryMode": delivery_mode,
            "expiresAt": exp_iso,
            "ttlSeconds": max(1, int((otp_exp_dt - now_dt).total_seconds())),
            "maxAttempts": Config.PAYMENT_OTP_MAX_ATTEMPTS,
            "message": (
                f"A 6-digit verification OTP was sent to {mask_email(target_email)}. Check your inbox and enter it below to confirm payment."
                if delivery_mode == "SMTP_EMAIL"
                else f"Local Dev Outbox Mode: SMTP is not configured, so your 6-digit OTP for {mask_email(target_email)} was logged to notification_outbox."
            ),
        }
        # Only reveal devOtp in non-production local sandbox when SMTP is unconfigured
        if delivery_mode == "DEV_OUTBOX" and Config.ENV != "production":
            payload["devOtp"] = raw_otp
        return 200, payload
    except Exception as exc:
        try:
            cursor.execute("ROLLBACK;")
        except Exception:
            pass
        return 500, {"error": f"Could not issue payment OTP: {exc}", "code": "SERVER_ERROR"}
    finally:
        conn.close()


def verify_and_consume_otp_in_tx(cursor, booking_ref: str, raw_otp: str, actor_id: int, ip_address: str = None) -> tuple:
    """
    Validates and consumes the active OTP challenge inside confirm_payment_atomic's BEGIN IMMEDIATE lock.
    Returns (ok: bool, err_msg: str|None, err_code: str|None, should_commit_counter: bool).
    When invalid attempt is recorded, caller commits the counter update cleanly without confirming payment!
    """
    clean_otp = (raw_otp or "").strip()
    if not clean_otp:
        return False, "Please enter the 6-digit OTP sent to your booking email before confirming payment.", "OTP_REQUIRED", False

    now_iso = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    ch = cursor.execute(
        """
        SELECT * FROM payment_otp_challenges
        WHERE booking_reference = ? AND consumed_at IS NULL AND revoked_at IS NULL
        ORDER BY id DESC LIMIT 1
        """,
        (booking_ref,),
    ).fetchone()

    if not ch:
        return False, "No active payment OTP found. Please request an OTP to your booking email first.", "OTP_REQUIRED", False

    if database.is_expired(ch["expires_at"]):
        cursor.execute("UPDATE payment_otp_challenges SET revoked_at = ? WHERE id = ?", (now_iso, ch["id"]))
        return False, "Your email OTP has expired. Please request a new OTP.", "OTP_EXPIRED", True

    if int(ch["attempts"] or 0) >= int(ch["max_attempts"] or 5):
        return False, "Maximum OTP verification attempts reached. Please request a new OTP.", "OTP_LOCKED", False

    candidate_digest = hash_otp(booking_ref, clean_otp)
    if not secrets.compare_digest(candidate_digest, ch["otp_hash"]):
        new_attempts = int(ch["attempts"] or 0) + 1
        max_att = int(ch["max_attempts"] or 5)
        cursor.execute("UPDATE payment_otp_challenges SET attempts = ? WHERE id = ?", (new_attempts, ch["id"]))
        rem = max(0, max_att - new_attempts)
        if rem == 0:
            return False, "Invalid OTP code. Maximum attempts exceeded — please request a new OTP.", "OTP_LOCKED", True
        return False, f"Invalid OTP code. {rem} attempt(s) remaining before lock.", "INVALID_OTP", True

    cursor.execute(
        "UPDATE payment_otp_challenges SET consumed_at = ? WHERE id = ? AND consumed_at IS NULL",
        (now_iso, ch["id"]),
    )
    if cursor.rowcount != 1:
        return False, "OTP code was already used. Please request a new OTP.", "OTP_REQUIRED", False

    return True, None, None, False
