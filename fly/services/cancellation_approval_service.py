"""
FLY Secure Email OTP Verification & Admin-Approved Ticket Cancellation Workflow Service

Implements the full 12-stage cancellation lifecycle:
1. Customer reviews booking, ticket, fare rule, deduction & refund preview -> explicitly agrees.
2. Backend issues cryptographically random 6-digit OTP (HMAC-SHA256 hashed, 5-min expiry,
   60s resend cooldown, max 5 attempts, bound to customer + booking + request).
3. Customer verifies OTP -> status becomes PENDING_ADMIN_APPROVAL (ticket remains ISSUED/ACTIVE).
4. Admin reviews request in Admin Dashboard -> Approves or Rejects with reason.
5. Approval executes atomic supplier cancellation -> cancels ticket/QR/seats -> starts independent refund.
6. Rejection preserves active ticket/booking/seats and sends customer rejection email.
"""

import json
import secrets
from datetime import datetime, timedelta
import database
from config import Config
from fly.middleware.auth import verify_booking_access
from fly.services import cancellation_refund_service, otp_service


ACTIVE_REQUEST_STATUSES = ("OTP_PENDING", "PENDING_ADMIN_APPROVAL", "APPROVED", "CANCELLATION_PROCESSING")

CUSTOMER_CANCEL_STATUS_LABELS = {
    "NOT_REQUESTED": "Not Requested",
    "OTP_PENDING": "OTP Verification Pending",
    "PENDING_ADMIN_APPROVAL": "Pending Admin Approval",
    "APPROVED": "Cancellation Approved",
    "REJECTED": "Cancellation Rejected",
    "CANCELLATION_PROCESSING": "Cancellation Processing",
    "CANCELLED": "Cancelled",
    "FAILED": "Cancellation Failed",
}


def resolve_customer_progress_label(req_status: str, refund_status: str = None) -> str:
    rs = (refund_status or "").upper()
    if rs == "REFUNDED":
        return "Refund Successful"
    if rs == "FAILED":
        return "Refund Failed"
    if rs in ("GATEWAY_REFUND_PENDING", "GATEWAY_PROCESSING", "APPROVAL_PENDING", "SUBMITTED_TO_SUPPLIER"):
        return "Refund Processing"
    return CUSTOMER_CANCEL_STATUS_LABELS.get((req_status or "NOT_REQUESTED").upper(), str(req_status))


def _record_status_history(cursor, request_id: int, from_status, to_status: str, note: str, actor_id=None, actor_role: str = "SYSTEM"):
    now_iso = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    cursor.execute(
        """
        INSERT INTO cancellation_status_history (request_id, from_status, to_status, note, actor_id, actor_role, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (request_id, from_status, to_status, note, actor_id, actor_role, now_iso),
    )


def _format_bdt(minor: int) -> str:
    return cancellation_refund_service.format_bdt_minor(minor)


def initiate_cancellation_request(
    booking_ref_or_pnr: str,
    user: dict,
    quote_id: int = None,
    quote_ref: str = None,
    customer_agreed: bool = False,
    cancellation_type: str = "VOLUNTARY",
    reason: str = "",
    selected_ticket_ids: list = None,
    selected_segment_ids: list = None,
    ip_address: str = None,
) -> tuple:
    """
    Step 1 -> Step 2:
    Validates customer agreement, booking ownership, ticket eligibility, and duplicate-request prevention,
    creates cancellation_requests (OTP_PENDING), hashes a 6-digit OTP (5-min expiry), and sends email.
    Never reveals plaintext OTP in response or logs. Rolls back if email delivery fails.
    """
    if not customer_agreed:
        return 400, {
            "error": "You must acknowledge the cancellation warning and explicitly agree before requesting Email OTP.",
            "code": "AGREEMENT_REQUIRED",
        }

    clean_reason = (reason or "Customer requested ticket cancellation").strip()
    if len(clean_reason) < 3:
        return 400, {"error": "Please provide a brief cancellation reason.", "code": "REASON_REQUIRED"}

    key = (booking_ref_or_pnr or "").strip()
    if not key:
        return 400, {"error": "Booking reference or PNR is required.", "code": "MISSING_REF"}

    conn = database.get_db(isolation_level=None)
    cursor = conn.cursor()
    try:
        cursor.execute("BEGIN IMMEDIATE;")
        now_dt = datetime.utcnow()
        now_iso = now_dt.strftime("%Y-%m-%d %H:%M:%S")

        booking = cursor.execute(
            """
            SELECT b.*, a.username, a.emailAddress as accountEmail, a.display_name,
                   f.flight_number, f.dep_datetime, f.arr_datetime, f.id_airline,
                   al.name as airlineName, al.IATA as airlineIATA,
                   da.IATA as depIATA, da.city as depCity,
                   aa.IATA as arrIATA, aa.city as arrCity
            FROM bookings b
            JOIN accounts a ON b.id_account = a.id
            JOIN flights f ON b.id_flight = f.id
            JOIN airLines al ON f.id_airline = al.id
            JOIN airports da ON f.dep_airport = da.id
            JOIN airports aa ON f.arr_airport = aa.id
            WHERE b.booking_reference = ? OR UPPER(b.pnr_code) = UPPER(?)
            """,
            (key, key),
        ).fetchone()

        if not booking:
            cursor.execute("ROLLBACK;")
            return 404, {"error": "Booking not found.", "code": "NOT_FOUND"}

        ref = booking["booking_reference"]
        allowed, err_msg = verify_booking_access(booking, user)
        if not allowed or (str(user.get("role", "")).upper() == "PASSENGER" and booking["id_account"] != user["id"]):
            cursor.execute("ROLLBACK;")
            return 403, {"error": err_msg or "Forbidden: Only the booking owner can request cancellation.", "code": "FORBIDDEN"}

        if booking["status"] in ("CANCELLED", "REFUNDED", "EXPIRED"):
            cursor.execute("ROLLBACK;")
            return 409, {"error": f"Booking is already {booking['status']} and cannot be cancelled again.", "code": "ALREADY_CANCELLED"}

        if booking["status"] not in ("CONFIRMED", "TICKETING_PENDING", "PARTIALLY_CANCELLED"):
            cursor.execute("ROLLBACK;")
            return 400, {"error": f"Booking status {booking['status']} is not eligible for ticket cancellation.", "code": "NOT_ELIGIBLE"}

        # Check verified registered customer email
        recipient_email = (booking["contact_email"] or booking["accountEmail"] or "").strip()
        if not recipient_email or "@" not in recipient_email or "." not in recipient_email.split("@")[-1]:
            cursor.execute("ROLLBACK;")
            return 400, {"error": "No valid registered email found for OTP verification.", "code": "INVALID_EMAIL"}

        # Fetch tickets and enforce duplicate simultaneous cancellation request prevention
        tickets = cursor.execute(
            "SELECT * FROM tickets WHERE booking_reference = ? ORDER BY passenger_index ASC, id ASC",
            (ref,),
        ).fetchall()
        active_tickets = [t for t in tickets if str(t["status"] or "").upper() in ("ISSUED", "TICKETING_PENDING")]
        if not active_tickets:
            cursor.execute("ROLLBACK;")
            return 409, {"error": "No active tickets remain on this booking.", "code": "NO_ACTIVE_TICKETS"}

        sel_tids = [int(x) for x in (selected_ticket_ids or []) if str(x).isdigit()]
        sel_sids = [int(x) for x in (selected_segment_ids or []) if str(x).isdigit()]
        target_tickets = [t for t in active_tickets if t["id"] in sel_tids] if sel_tids else active_tickets
        if not target_tickets:
            cursor.execute("ROLLBACK;")
            return 400, {"error": "Selected ticket(s) are not active or eligible.", "code": "NO_ELIGIBLE_TICKETS"}

        target_tid_set = {int(t["id"]) for t in target_tickets}

        # Block checked-in tickets unless policy permits
        checked_in_tks = [t["ticket_number"] for t in target_tickets if str(t["checkin_status"] or "").upper() == "FLY_CHECKED_IN"]
        if checked_in_tks:
            cursor.execute("ROLLBACK;")
            return 409, {
                "error": f"Ticket(s) {', '.join(checked_in_tks)} are already checked in and cannot be cancelled via self-service.",
                "code": "ALREADY_CHECKED_IN",
            }

        # Check duplicate simultaneous cancellation requests for overlapping tickets
        existing_active = cursor.execute(
            """
            SELECT id, request_ref, status, selected_ticket_ids_json, ticket_ids_json
            FROM cancellation_requests
            WHERE booking_reference = ? AND status IN ('OTP_PENDING', 'PENDING_ADMIN_APPROVAL', 'APPROVED', 'CANCELLATION_PROCESSING')
            ORDER BY id DESC
            """,
            (ref,),
        ).fetchall()
        for ex in existing_active:
            ex_tids = set(json.loads(ex["selected_ticket_ids_json"] or ex["ticket_ids_json"] or "[]"))
            if not ex_tids or (ex_tids & target_tid_set):
                cursor.execute("ROLLBACK;")
                return 409, {
                    "error": f"An active cancellation request ({ex['request_ref']}) is already in progress ({ex['status']}).",
                    "code": "DUPLICATE_CANCELLATION_REQUEST",
                    "existingRequestRef": ex["request_ref"],
                    "existingStatus": ex["status"],
                }

        # Load & validate refund quote snapshot
        q_row = None
        if quote_id:
            q_row = cursor.execute("SELECT * FROM refund_quotes WHERE id = ? AND booking_reference = ?", (int(quote_id), ref)).fetchone()
        elif quote_ref:
            q_row = cursor.execute("SELECT * FROM refund_quotes WHERE quote_ref = ? AND booking_reference = ?", (quote_ref, ref)).fetchone()
        if not q_row:
            cursor.execute("ROLLBACK;")
            return 400, {"error": "A valid cancellation refund quote is required before requesting OTP.", "code": "QUOTE_REQUIRED"}
        if q_row["status"] != "ACTIVE" or database.is_expired(q_row["expires_at"]):
            cursor.execute("UPDATE refund_quotes SET status = 'EXPIRED' WHERE id = ?", (q_row["id"],))
            cursor.execute("COMMIT;")
            return 410, {"error": "Your refund quotation has expired. Please recalculate quote first.", "code": "QUOTE_EXPIRED"}

        q_items = [
            dict(qi)
            for qi in cursor.execute("SELECT * FROM refund_quote_items WHERE quote_id = ? ORDER BY id ASC", (q_row["id"],)).fetchall()
        ]
        snapshot = {
            "quoteRef": q_row["quote_ref"],
            "fareFamily": q_row["fare_family"],
            "feePolicyVersion": q_row["fee_policy_version"],
            "originalPaidMinor": int(q_row["original_paid_minor"] or 0),
            "airlinePenaltyMinor": int(q_row["airline_penalty_minor"] or 0),
            "flyServiceFeeMinor": int(q_row["fly_service_fee_minor"] or 0),
            "nonRefundableTaxesMinor": int(q_row["non_refundable_tax_minor"] or 0),
            "refundableAmountMinor": int(q_row["final_refund_minor"] or 0),
            "items": q_items,
        }

        req_ref = f"CRQ-{secrets.token_hex(4).upper()}"
        primary_tid = int(target_tickets[0]["id"])
        ticket_nums_str = ", ".join(t["ticket_number"] for t in target_tickets)
        pay_method = booking["payment_method"] or "SIMULATED_CARD"
        ctype = (cancellation_type or q_row["cancellation_type"] or "VOLUNTARY").strip().upper()

        cursor.execute(
            """
            INSERT INTO cancellation_requests (
                request_ref, id_account, id_booking, booking_reference, id_airline,
                primary_ticket_id, ticket_ids_json, ticket_numbers, quote_id, quote_ref,
                cancellation_type, reason, original_amount_minor, penalty_minor,
                service_fee_minor, refundable_amount_minor, refund_method,
                refund_calculation_snapshot_json, selected_ticket_ids_json, selected_segment_ids_json,
                otp_verified, status, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 'OTP_PENDING', ?, ?)
            """,
            (
                req_ref,
                user["id"],
                booking["id"],
                ref,
                booking["id_airline"],
                primary_tid,
                json.dumps(sorted(target_tid_set)),
                ticket_nums_str,
                q_row["id"],
                q_row["quote_ref"],
                ctype,
                clean_reason,
                int(q_row["original_paid_minor"] or 0),
                int(q_row["airline_penalty_minor"] or 0),
                int(q_row["fly_service_fee_minor"] or 0),
                int(q_row["final_refund_minor"] or 0),
                pay_method,
                json.dumps(snapshot),
                json.dumps(sel_tids),
                json.dumps(sel_sids),
                now_iso,
                now_iso,
            ),
        )
        req_id = cursor.lastrowid
        _record_status_history(cursor, req_id, None, "OTP_PENDING", "Customer agreed to preview and requested Email OTP.", user["id"], user["role"])

        # Generate secure 6-digit OTP bound to customer + booking + cancellation request
        raw_otp = f"{secrets.randbelow(1000000):06d}"
        otp_digest = otp_service.hash_otp(f"{req_ref}:{ref}:{user['id']}", raw_otp)
        otp_ttl = Config.CANCELLATION_OTP_TTL_MINUTES
        otp_exp_dt = now_dt + timedelta(minutes=otp_ttl)
        otp_exp_iso = otp_exp_dt.strftime("%Y-%m-%d %H:%M:%S")

        customer_name = target_tickets[0]["passenger_name"] or booking["display_name"] or booking["username"]
        dep_label = f"{booking['depCity']} ({booking['depIATA']})"
        arr_label = f"{booking['arrCity']} ({booking['arrIATA']})"

        # Dispatch email BEFORE committing! If email fails, refuse to accept unverified request!
        sent_ok, delivery_mode, mail_err = otp_service.send_cancellation_otp_email(
            recipient_email=recipient_email,
            customer_name=customer_name,
            booking_ref=ref,
            ticket_number=ticket_nums_str,
            dep_city=dep_label,
            arr_city=arr_label,
            dep_date=booking["dep_datetime"],
            raw_otp=raw_otp,
        )
        if not sent_ok:
            cursor.execute("ROLLBACK;")
            database.record_standalone_audit(
                event_type="CANCELLATION_OTP_EMAIL_FAILED",
                result="EMAIL_FAILED",
                actor_id=user["id"],
                actor_role=user["role"],
                airline_id=booking["id_airline"],
                flight_id=booking["id_flight"],
                reservation_ref=ref,
                details=f"Cancellation OTP email unavailable for {req_ref}: {mail_err}",
                ip_address=ip_address,
            )
            return 503, {
                "error": mail_err or "Email verification service unavailable. Please retry in a moment.",
                "code": "EMAIL_SERVICE_UNAVAILABLE",
            }

        cursor.execute(
            """
            INSERT INTO cancellation_otp (
                request_id, booking_reference, id_account, recipient_email, otp_hash,
                delivery_mode, attempts, max_attempts, created_at, last_sent_at, expires_at
            )
            VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
            """,
            (
                req_id,
                ref,
                user["id"],
                recipient_email,
                otp_digest,
                delivery_mode,
                Config.CANCELLATION_OTP_MAX_ATTEMPTS,
                now_iso,
                now_iso,
                otp_exp_iso,
            ),
        )
        cursor.execute(
            """
            INSERT INTO notification_outbox (booking_reference, recipient_email, channel, subject, body_summary, status, metadata_json, created_at)
            VALUES (?, ?, 'EMAIL_CANCEL_OTP', ?, ?, ?, ?, ?)
            """,
            (
                ref,
                recipient_email,
                "FLY - Verify Your Ticket Cancellation Request",
                f"Cancellation OTP dispatched to {otp_service.mask_email(recipient_email)} for request {req_ref} (expires {database.format_local_dt(otp_exp_iso, include_tz=True)}).",
                "SENT_SMTP" if delivery_mode == "SMTP_EMAIL" else "DEV_LOCAL_MAILBOX",
                json.dumps({"requestRef": req_ref, "deliveryMode": delivery_mode}),
                now_iso,
            ),
        )
        database.log_audit_event(
            cursor,
            event_type="CANCELLATION_OTP_SENT",
            result=delivery_mode,
            actor_id=user["id"],
            actor_role=user["role"],
            airline_id=booking["id_airline"],
            flight_id=booking["id_flight"],
            reservation_ref=ref,
            details=f"Cancellation request {req_ref} initiated; 6-digit OTP sent to {otp_service.mask_email(recipient_email)}.",
            ip_address=ip_address,
        )
        cursor.execute("COMMIT;")

        # Security requirement #3: NEVER return OTP value in API responses!
        return 201, {
            "success": True,
            "requestRef": req_ref,
            "bookingReference": ref,
            "ticketNumbers": ticket_nums_str,
            "status": "OTP_PENDING",
            "statusLabel": "OTP Verification Pending",
            "maskedEmail": otp_service.mask_email(recipient_email),
            "deliveryMode": delivery_mode,
            "expiresAt": otp_exp_iso,
            "ttlSeconds": otp_ttl * 60,
            "resendCooldownSeconds": Config.CANCELLATION_OTP_RESEND_COOLDOWN_SECONDS,
            "maxAttempts": Config.CANCELLATION_OTP_MAX_ATTEMPTS,
            "message": f"A 6-digit cancellation verification OTP has been sent to {otp_service.mask_email(recipient_email)}. It expires in {otp_ttl} minutes.",
        }
    except Exception as exc:
        try:
            cursor.execute("ROLLBACK;")
        except Exception:
            pass
        return 500, {"error": f"Failed to initiate cancellation OTP: {exc}", "code": "SERVER_ERROR"}
    finally:
        conn.close()


def resend_cancellation_otp(req_ref: str, user: dict, ip_address: str = None) -> tuple:
    """Issues a fresh 6-digit cancellation OTP enforcing a strict 60-second cooldown."""
    clean_ref = (req_ref or "").strip()
    conn = database.get_db(isolation_level=None)
    cursor = conn.cursor()
    try:
        cursor.execute("BEGIN IMMEDIATE;")
        now_dt = datetime.utcnow()
        now_iso = now_dt.strftime("%Y-%m-%d %H:%M:%S")

        req_row = cursor.execute(
            """
            SELECT cr.*, f.dep_datetime, a.display_name, a.username, a.emailAddress as accountEmail,
                   b.contact_email, da.city as depCity, da.IATA as depIATA, aa.city as arrCity, aa.IATA as arrIATA
            FROM cancellation_requests cr
            JOIN bookings b ON cr.id_booking = b.id
            JOIN accounts a ON cr.id_account = a.id
            JOIN flights f ON b.id_flight = f.id
            JOIN airports da ON f.dep_airport = da.id
            JOIN airports aa ON f.arr_airport = aa.id
            WHERE cr.request_ref = ?
            """,
            (clean_ref,),
        ).fetchone()

        if not req_row:
            cursor.execute("ROLLBACK;")
            return 404, {"error": "Cancellation request not found.", "code": "NOT_FOUND"}

        if req_row["id_account"] != user["id"]:
            cursor.execute("ROLLBACK;")
            return 403, {"error": "Forbidden.", "code": "FORBIDDEN"}

        if req_row["status"] != "OTP_PENDING":
            cursor.execute("ROLLBACK;")
            return 409, {"error": f"Cannot resend OTP when request is {req_row['status']}.", "code": "INVALID_STATE"}

        latest_otp = cursor.execute(
            "SELECT * FROM cancellation_otp WHERE request_id = ? ORDER BY id DESC LIMIT 1",
            (req_row["id"],),
        ).fetchone()

        cooldown = Config.CANCELLATION_OTP_RESEND_COOLDOWN_SECONDS
        if latest_otp and latest_otp["last_sent_at"]:
            last_dt = database.parse_dt_utc(latest_otp["last_sent_at"])
            if last_dt:
                elapsed = (now_dt - last_dt).total_seconds()
                if elapsed < cooldown:
                    wait_sec = max(1, int(cooldown - elapsed))
                    cursor.execute("ROLLBACK;")
                    return 429, {
                        "error": f"Please wait {wait_sec}s before requesting another cancellation OTP.",
                        "code": "COOLDOWN_ACTIVE",
                        "retryAfterSeconds": wait_sec,
                    }

        recipient_email = (req_row["contact_email"] or req_row["accountEmail"] or "").strip()
        raw_otp = f"{secrets.randbelow(1000000):06d}"
        otp_digest = otp_service.hash_otp(f"{clean_ref}:{req_row['booking_reference']}:{user['id']}", raw_otp)
        otp_ttl = Config.CANCELLATION_OTP_TTL_MINUTES
        otp_exp_iso = (now_dt + timedelta(minutes=otp_ttl)).strftime("%Y-%m-%d %H:%M:%S")

        sent_ok, delivery_mode, mail_err = otp_service.send_cancellation_otp_email(
            recipient_email=recipient_email,
            customer_name=req_row["display_name"] or req_row["username"],
            booking_ref=req_row["booking_reference"],
            ticket_number=req_row["ticket_numbers"] or "--",
            dep_city=f"{req_row['depCity']} ({req_row['depIATA']})",
            arr_city=f"{req_row['arrCity']} ({req_row['arrIATA']})",
            dep_date=req_row["dep_datetime"],
            raw_otp=raw_otp,
        )
        if not sent_ok:
            cursor.execute("ROLLBACK;")
            return 503, {"error": mail_err or "Email service unavailable.", "code": "EMAIL_SERVICE_UNAVAILABLE"}

        cursor.execute(
            "UPDATE cancellation_otp SET revoked_at = ? WHERE request_id = ? AND consumed_at IS NULL AND revoked_at IS NULL",
            (now_iso, req_row["id"]),
        )
        cursor.execute(
            """
            INSERT INTO cancellation_otp (
                request_id, booking_reference, id_account, recipient_email, otp_hash,
                delivery_mode, attempts, max_attempts, created_at, last_sent_at, expires_at
            )
            VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
            """,
            (
                req_row["id"],
                req_row["booking_reference"],
                user["id"],
                recipient_email,
                otp_digest,
                delivery_mode,
                Config.CANCELLATION_OTP_MAX_ATTEMPTS,
                now_iso,
                now_iso,
                otp_exp_iso,
            ),
        )
        database.log_audit_event(
            cursor,
            event_type="CANCELLATION_OTP_RESENT",
            result=delivery_mode,
            actor_id=user["id"],
            actor_role=user["role"],
            airline_id=req_row["id_airline"],
            reservation_ref=req_row["booking_reference"],
            details=f"Resent cancellation OTP for {clean_ref} to {otp_service.mask_email(recipient_email)}.",
            ip_address=ip_address,
        )
        cursor.execute("COMMIT;")
        return 200, {
            "success": True,
            "requestRef": clean_ref,
            "maskedEmail": otp_service.mask_email(recipient_email),
            "deliveryMode": delivery_mode,
            "expiresAt": otp_exp_iso,
            "ttlSeconds": otp_ttl * 60,
            "resendCooldownSeconds": cooldown,
            "message": f"A new 6-digit OTP has been sent to {otp_service.mask_email(recipient_email)}.",
        }
    except Exception as exc:
        try:
            cursor.execute("ROLLBACK;")
        except Exception:
            pass
        return 500, {"error": str(exc)}
    finally:
        conn.close()


def verify_cancellation_otp(req_ref: str, user: dict, otp_code: str, ip_address: str = None) -> tuple:
    """
    Step 3 -> Step 4:
    Verifies OTP hash atomically, enforces 5-min TTL, max 5 attempts & one-time use,
    sets status = PENDING_ADMIN_APPROVAL, sends Confirmation Email, and KEEPS ticket & booking ACTIVE.
    """
    clean_ref = (req_ref or "").strip()
    clean_otp = (otp_code or "").strip()
    if not clean_otp:
        return 400, {"error": "Please enter the 6-digit OTP sent to your email.", "code": "OTP_REQUIRED"}

    conn = database.get_db(isolation_level=None)
    cursor = conn.cursor()
    try:
        cursor.execute("BEGIN IMMEDIATE;")
        now_iso = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")

        req_row = cursor.execute(
            """
            SELECT cr.*, b.status as bookingStatus, b.contact_email,
                   a.emailAddress as accountEmail, a.display_name, a.username,
                   da.city as depCity, da.IATA as depIATA, aa.city as arrCity, aa.IATA as arrIATA
            FROM cancellation_requests cr
            JOIN bookings b ON cr.id_booking = b.id
            JOIN accounts a ON cr.id_account = a.id
            JOIN flights f ON b.id_flight = f.id
            JOIN airports da ON f.dep_airport = da.id
            JOIN airports aa ON f.arr_airport = aa.id
            WHERE cr.request_ref = ?
            """,
            (clean_ref,),
        ).fetchone()

        if not req_row:
            cursor.execute("ROLLBACK;")
            return 404, {"error": "Cancellation request not found.", "code": "NOT_FOUND"}

        if req_row["id_account"] != user["id"]:
            cursor.execute("ROLLBACK;")
            return 403, {"error": "Forbidden: You do not own this cancellation request.", "code": "FORBIDDEN"}

        if req_row["status"] != "OTP_PENDING":
            cursor.execute("ROLLBACK;")
            return 409, {
                "error": f"Request is already in {req_row['status']} state; OTP cannot be reused.",
                "code": "OTP_ALREADY_USED",
            }

        ch = cursor.execute(
            """
            SELECT * FROM cancellation_otp
            WHERE request_id = ? AND consumed_at IS NULL AND revoked_at IS NULL
            ORDER BY id DESC LIMIT 1
            """,
            (req_row["id"],),
        ).fetchone()

        if not ch:
            cursor.execute("ROLLBACK;")
            return 400, {"error": "No active OTP challenge found. Please resend OTP.", "code": "OTP_REQUIRED"}

        if database.is_expired(ch["expires_at"]):
            cursor.execute("UPDATE cancellation_otp SET revoked_at = ? WHERE id = ?", (now_iso, ch["id"]))
            cursor.execute("COMMIT;")
            return 410, {"error": "Cancellation OTP has expired (5-minute limit). Please request a new OTP.", "code": "OTP_EXPIRED"}

        max_att = int(ch["max_attempts"] or 5)
        if int(ch["attempts"] or 0) >= max_att:
            cursor.execute("ROLLBACK;")
            return 429, {
                "error": "Maximum OTP verification attempts exceeded. Please wait for cooldown and resend a new OTP.",
                "code": "OTP_LOCKED",
            }

        expected_digest = otp_service.hash_otp(f"{clean_ref}:{req_row['booking_reference']}:{user['id']}", clean_otp)
        import hmac
        if not hmac.compare_digest(expected_digest, ch["otp_hash"]):
            new_attempts = int(ch["attempts"] or 0) + 1
            cursor.execute("UPDATE cancellation_otp SET attempts = ? WHERE id = ?", (new_attempts, ch["id"]))
            rem = max(0, max_att - new_attempts)
            database.log_audit_event(
                cursor,
                event_type="CANCELLATION_OTP_FAILED",
                result="OTP_LOCKED" if rem == 0 else "INVALID_OTP",
                actor_id=user["id"],
                actor_role=user["role"],
                airline_id=req_row["id_airline"],
                reservation_ref=req_row["booking_reference"],
                details=f"Invalid cancellation OTP attempt {new_attempts}/{max_att} for {clean_ref}.",
                ip_address=ip_address,
            )
            cursor.execute("COMMIT;")
            if rem == 0:
                return 429, {
                    "error": "Maximum 5 incorrect attempts reached. Verification blocked until you request a new OTP.",
                    "code": "OTP_LOCKED",
                }
            return 400, {"error": f"Invalid OTP code. {rem} attempt(s) remaining.", "code": "INVALID_OTP", "attemptsRemaining": rem}

        # Valid OTP: consume atomically + advance request to PENDING_ADMIN_APPROVAL (ticket stays ISSUED!)
        cursor.execute(
            "UPDATE cancellation_otp SET verified_at = ?, consumed_at = ? WHERE id = ? AND consumed_at IS NULL",
            (now_iso, now_iso, ch["id"]),
        )
        if cursor.rowcount != 1:
            cursor.execute("ROLLBACK;")
            return 409, {"error": "OTP was already consumed.", "code": "OTP_ALREADY_USED"}

        cursor.execute(
            """
            UPDATE cancellation_requests
            SET otp_verified = 1, otp_verified_at = ?, customer_confirmed_at = ?,
                status = 'PENDING_ADMIN_APPROVAL', updated_at = ?
            WHERE id = ? AND status = 'OTP_PENDING'
            """,
            (now_iso, now_iso, now_iso, req_row["id"]),
        )
        _record_status_history(
            cursor,
            req_row["id"],
            "OTP_PENDING",
            "PENDING_ADMIN_APPROVAL",
            "Email OTP verified. Request queued for Administration Team review; ticket remains active.",
            user["id"],
            user["role"],
        )

        recipient_email = (req_row["contact_email"] or req_row["accountEmail"] or "").strip()
        customer_name = req_row["display_name"] or req_row["username"]
        refund_text = _format_bdt(req_row["refundable_amount_minor"])
        sent_ok, delivery_mode, mail_err = otp_service.send_cancellation_received_email(
            recipient_email=recipient_email,
            customer_name=customer_name,
            booking_ref=req_row["booking_reference"],
            ticket_number=req_row["ticket_numbers"] or "--",
            dep_city=f"{req_row['depCity']} ({req_row['depIATA']})",
            arr_city=f"{req_row['arrCity']} ({req_row['arrIATA']})",
            refund_amount_text=refund_text,
        )
        cursor.execute(
            """
            INSERT INTO notification_outbox (booking_reference, recipient_email, channel, subject, body_summary, status, metadata_json, created_at)
            VALUES (?, ?, 'EMAIL_CANCEL_RECEIVED', ?, ?, ?, ?, ?)
            """,
            (
                req_row["booking_reference"],
                recipient_email,
                "FLY - Cancellation Request Received",
                f"Cancellation request {clean_ref} confirmed via OTP and submitted for Admin Approval (Estimated refund: {refund_text}).",
                "SENT_SMTP" if sent_ok and delivery_mode == "SMTP_EMAIL" else ("DEV_LOCAL_MAILBOX" if sent_ok else "EMAIL_FAILED"),
                json.dumps({"requestRef": clean_ref, "error": mail_err}),
                now_iso,
            ),
        )
        database.log_audit_event(
            cursor,
            event_type="CANCELLATION_SUBMITTED_FOR_ADMIN_APPROVAL",
            result="PENDING_ADMIN_APPROVAL",
            actor_id=user["id"],
            actor_role=user["role"],
            airline_id=req_row["id_airline"],
            reservation_ref=req_row["booking_reference"],
            details=f"Request {clean_ref} verified by Email OTP and submitted for Admin Approval.",
            ip_address=ip_address,
        )
        cursor.execute("COMMIT;")

        return 200, {
            "success": True,
            "requestRef": clean_ref,
            "bookingReference": req_row["booking_reference"],
            "ticketNumbers": req_row["ticket_numbers"],
            "status": "PENDING_ADMIN_APPROVAL",
            "statusLabel": "Pending Admin Approval",
            "estimatedRefundBDT": cancellation_refund_service.from_minor(req_row["refundable_amount_minor"]),
            "ticketStatus": "ISSUED",
            "bookingStatus": req_row["bookingStatus"],
            "message": "OTP verified! Your cancellation request has been submitted for Admin Approval. Your ticket remains active until approved.",
        }
    except Exception as exc:
        try:
            cursor.execute("ROLLBACK;")
        except Exception:
            pass
        return 500, {"error": f"OTP verification failed: {exc}", "code": "SERVER_ERROR"}
    finally:
        conn.close()


def admin_list_requests(admin_user: dict, status_filter: str = "", q: str = "", airline_scope: int = None) -> tuple:
    role = str(admin_user.get("role") or "").upper()
    if role not in ("AIRLINE_ADMIN", "SYSTEM_ADMIN", "SUPER_ADMIN"):
        return 403, {"error": "Forbidden.", "code": "FORBIDDEN"}

    conn = database.get_db()
    try:
        where = ["1=1"]
        params = []
        if role == "AIRLINE_ADMIN":
            where.append("cr.id_airline = ?")
            params.append(int(admin_user["airlineId"]))
        elif airline_scope:
            where.append("cr.id_airline = ?")
            params.append(int(airline_scope))

        if status_filter:
            where.append("UPPER(cr.status) = UPPER(?)")
            params.append(status_filter.strip())

        if q:
            like = f"%{q.strip()}%"
            where.append(
                "(cr.request_ref LIKE ? OR cr.booking_reference LIKE ? OR cr.ticket_numbers LIKE ? OR a.emailAddress LIKE ? OR a.display_name LIKE ? OR a.username LIKE ? OR b.pnr_code LIKE ?)"
            )
            params.extend([like] * 7)

        rows = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT cr.id, cr.request_ref, cr.booking_reference, cr.id_airline, cr.ticket_numbers,
                       cr.cancellation_type, cr.reason, cr.original_amount_minor, cr.penalty_minor,
                       cr.service_fee_minor, cr.refundable_amount_minor, cr.refund_method,
                       cr.otp_verified, cr.otp_verified_at, cr.customer_confirmed_at,
                       cr.status, cr.admin_id, cr.admin_decision, cr.admin_decision_reason,
                       cr.decided_at, cr.cancellation_id, cr.refund_id, cr.created_at, cr.updated_at,
                       b.pnr_code, b.status as booking_status,
                       a.username, a.emailAddress as customerEmail, a.display_name as customerName,
                       f.flight_number, f.dep_datetime, al.name as airlineName, al.IATA as airlineIATA,
                       da.IATA as depIATA, da.city as depCity, aa.IATA as arrIATA, aa.city as arrCity,
                       rf.refund_ref, rf.status as refund_status
                FROM cancellation_requests cr
                JOIN bookings b ON cr.id_booking = b.id
                JOIN accounts a ON cr.id_account = a.id
                JOIN flights f ON b.id_flight = f.id
                JOIN airLines al ON cr.id_airline = al.id
                JOIN airports da ON f.dep_airport = da.id
                JOIN airports aa ON f.arr_airport = aa.id
                LEFT JOIN refunds rf ON cr.refund_id = rf.id
                WHERE {' AND '.join(where)}
                ORDER BY cr.id DESC LIMIT 150
                """,
                tuple(params),
            ).fetchall()
        ]
        for r in rows:
            r["originalAmountBDT"] = cancellation_refund_service.from_minor(r["original_amount_minor"])
            r["penaltyBDT"] = cancellation_refund_service.from_minor(r["penalty_minor"])
            r["serviceFeeBDT"] = cancellation_refund_service.from_minor(r["service_fee_minor"])
            r["refundableAmountBDT"] = cancellation_refund_service.from_minor(r["refundable_amount_minor"])
            r["flightNumber"] = r["flight_number"] or f"{r['airlineIATA']}-{r['id']}"
        return 200, {"requests": rows, "count": len(rows)}
    finally:
        conn.close()


def admin_get_request_detail(req_ref: str, admin_user: dict) -> tuple:
    role = str(admin_user.get("role") or "").upper()
    if role not in ("AIRLINE_ADMIN", "SYSTEM_ADMIN", "SUPER_ADMIN"):
        return 403, {"error": "Forbidden.", "code": "FORBIDDEN"}

    conn = database.get_db()
    try:
        row = conn.execute(
            """
            SELECT cr.id, cr.request_ref, cr.id_account, cr.id_booking, cr.booking_reference, cr.id_airline,
                   cr.primary_ticket_id, cr.ticket_ids_json, cr.ticket_numbers, cr.quote_id, cr.quote_ref,
                   cr.cancellation_type, cr.reason, cr.original_amount_minor, cr.penalty_minor,
                   cr.service_fee_minor, cr.refundable_amount_minor, cr.refund_method,
                   cr.refund_calculation_snapshot_json, cr.selected_ticket_ids_json, cr.selected_segment_ids_json,
                   cr.otp_verified, cr.otp_verified_at, cr.customer_confirmed_at, cr.status,
                   cr.admin_id, cr.admin_decision, cr.admin_decision_reason, cr.decided_at,
                   cr.cancellation_id, cr.refund_id, cr.created_at, cr.updated_at,
                   b.pnr_code, b.status as booking_status, b.contact_email, b.payment_ref,
                   a.username, a.emailAddress as customerEmail, a.display_name as customerName,
                   f.flight_number, f.dep_datetime, f.arr_datetime,
                   al.name as airlineName, al.IATA as airlineIATA,
                   da.IATA as depIATA, da.city as depCity, aa.IATA as arrIATA, aa.city as arrCity,
                   rf.refund_ref, rf.status as refund_status, rf.settled_amount_minor
            FROM cancellation_requests cr
            JOIN bookings b ON cr.id_booking = b.id
            JOIN accounts a ON cr.id_account = a.id
            JOIN flights f ON b.id_flight = f.id
            JOIN airLines al ON cr.id_airline = al.id
            JOIN airports da ON f.dep_airport = da.id
            JOIN airports aa ON f.arr_airport = aa.id
            LEFT JOIN refunds rf ON cr.refund_id = rf.id
            WHERE cr.request_ref = ?
            """,
            (req_ref.strip(),),
        ).fetchone()
        if not row:
            return 404, {"error": "Cancellation request not found."}
        if role == "AIRLINE_ADMIN" and int(row["id_airline"]) != int(admin_user.get("airlineId") or -1):
            return 403, {"error": "Forbidden: Cannot view another airline's cancellation request."}

        d = dict(row)
        d["snapshot"] = json.loads(d.pop("refund_calculation_snapshot_json") or "{}")
        d["originalAmountBDT"] = cancellation_refund_service.from_minor(d["original_amount_minor"])
        d["penaltyBDT"] = cancellation_refund_service.from_minor(d["penalty_minor"])
        d["serviceFeeBDT"] = cancellation_refund_service.from_minor(d["service_fee_minor"])
        d["refundableAmountBDT"] = cancellation_refund_service.from_minor(d["refundable_amount_minor"])
        d["history"] = [
            dict(h)
            for h in conn.execute("SELECT * FROM cancellation_status_history WHERE request_id = ? ORDER BY id ASC", (row["id"],)).fetchall()
        ]
        d["approvalLogs"] = [
            dict(l)
            for l in conn.execute("SELECT * FROM cancellation_approval_logs WHERE request_id = ? ORDER BY id DESC", (row["id"],)).fetchall()
        ]
        return 200, d
    finally:
        conn.close()


def admin_approve_request(
    req_ref: str,
    admin_user: dict,
    reason: str = "Approved by airline/system administration",
    gateway_scenario: str = "GATEWAY_PENDING",
    supplier_scenario: str = "SUPPLIER_OK",
    ip_address: str = None,
) -> tuple:
    """
    Step 7 & Step 8:
    Atomically claims PENDING_ADMIN_APPROVAL -> APPROVED (preventing concurrent dual admin approval),
    revalidates eligibility & fare rules, executes realistic cancellation & refund initiation,
    updates status to CANCELLED, and sends Acceptance Email only after confirmed cancellation.
    """
    role = str(admin_user.get("role") or "").upper()
    if role not in ("AIRLINE_ADMIN", "SYSTEM_ADMIN", "SUPER_ADMIN"):
        return 403, {"error": "Forbidden: Authorized admin role required.", "code": "FORBIDDEN"}

    clean_ref = (req_ref or "").strip()
    clean_note = (reason or "Approved after verifying fare rules and eligibility").strip()
    conn = database.get_db(isolation_level=None)
    cursor = conn.cursor()
    try:
        cursor.execute("BEGIN IMMEDIATE;")
        now_iso = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")

        req_row = cursor.execute(
            """
            SELECT cr.*, b.id_account as booking_owner_id, b.status as booking_status, b.total_amount,
                   b.payment_method, b.contact_email, a.emailAddress as accountEmail, a.display_name, a.username,
                   da.city as depCity, da.IATA as depIATA, aa.city as arrCity, aa.IATA as arrIATA
            FROM cancellation_requests cr
            JOIN bookings b ON cr.id_booking = b.id
            JOIN accounts a ON cr.id_account = a.id
            JOIN flights f ON b.id_flight = f.id
            JOIN airports da ON f.dep_airport = da.id
            JOIN airports aa ON f.arr_airport = aa.id
            WHERE cr.request_ref = ?
            """,
            (clean_ref,),
        ).fetchone()

        if not req_row:
            cursor.execute("ROLLBACK;")
            return 404, {"error": "Cancellation request not found.", "code": "NOT_FOUND"}

        if role == "AIRLINE_ADMIN" and int(req_row["id_airline"]) != int(admin_user.get("airlineId") or -1):
            cursor.execute("ROLLBACK;")
            return 403, {"error": "Forbidden: Cannot approve cancellation for another airline.", "code": "FORBIDDEN"}

        if not req_row["otp_verified"]:
            cursor.execute("ROLLBACK;")
            return 409, {"error": "Cannot approve cancellation before Email OTP verification.", "code": "OTP_NOT_VERIFIED"}

        if req_row["status"] != "PENDING_ADMIN_APPROVAL":
            cursor.execute("ROLLBACK;")
            return 409, {
                "error": f"Duplicate/concurrent approval blocked: request is already {req_row['status']}.",
                "code": "ALREADY_DECIDED",
            }

        # Revalidate booking & ticket eligibility
        if req_row["booking_status"] in ("CANCELLED", "REFUNDED", "EXPIRED"):
            cursor.execute("ROLLBACK;")
            return 409, {"error": f"Booking is already {req_row['booking_status']}.", "code": "ALREADY_CANCELLED"}

        sel_tids = json.loads(req_row["selected_ticket_ids_json"] or "[]")
        sel_sids = json.loads(req_row["selected_segment_ids_json"] or "[]")
        target_tids = sel_tids if sel_tids else json.loads(req_row["ticket_ids_json"] or "[]")
        if target_tids:
            ph = ",".join("?" for _ in target_tids)
            tk_rows = cursor.execute(f"SELECT id, status, checkin_status, ticket_number FROM tickets WHERE id IN ({ph})", tuple(target_tids)).fetchall()
            if not any(t["status"] in ("ISSUED", "TICKETING_PENDING") for t in tk_rows):
                cursor.execute("ROLLBACK;")
                return 409, {"error": "No active issued ticket remains for this cancellation request.", "code": "NOT_ELIGIBLE"}
            if any(str(t["checkin_status"] or "").upper() == "FLY_CHECKED_IN" for t in tk_rows):
                cursor.execute("ROLLBACK;")
                return 409, {"error": "Ticket was checked in after OTP request and is no longer eligible.", "code": "ALREADY_CHECKED_IN"}

        # Server-side safeguard: refundable amount never exceeds original captured payment
        if int(req_row["refundable_amount_minor"] or 0) > int(req_row["original_amount_minor"] or 0):
            cursor.execute("ROLLBACK;")
            return 400, {"error": "Invalid refund amount: exceeds original paid amount.", "code": "INVALID_REFUND_AMOUNT"}

        # Atomic conditional claim preventing simultaneous dual admin approvals
        cursor.execute(
            """
            UPDATE cancellation_requests
            SET status = 'CANCELLATION_PROCESSING', admin_id = ?, admin_decision = 'APPROVED',
                admin_decision_reason = ?, decided_at = ?, updated_at = ?
            WHERE id = ? AND status = 'PENDING_ADMIN_APPROVAL' AND otp_verified = 1
            """,
            (admin_user["id"], clean_note, now_iso, now_iso, req_row["id"]),
        )
        if cursor.rowcount != 1:
            cursor.execute("ROLLBACK;")
            return 409, {"error": "Concurrent approval prevented: request already claimed by another administrator.", "code": "ALREADY_DECIDED"}

        cursor.execute(
            """
            INSERT INTO cancellation_approval_logs (request_id, booking_reference, admin_id, admin_role, decision, decision_reason, refund_snapshot_json, created_at)
            VALUES (?, ?, ?, ?, 'APPROVED', ?, ?, ?)
            """,
            (req_row["id"], req_row["booking_reference"], admin_user["id"], role, clean_note, req_row["refund_calculation_snapshot_json"], now_iso),
        )
        _record_status_history(cursor, req_row["id"], "PENDING_ADMIN_APPROVAL", "APPROVED", f"Approved by {admin_user['username']}: {clean_note}", admin_user["id"], role)
        _record_status_history(cursor, req_row["id"], "APPROVED", "CANCELLATION_PROCESSING", "Executing supplier cancellation and ticket revocation.", admin_user["id"], "SYSTEM")
        cursor.execute("COMMIT;")
    except Exception as exc:
        try:
            cursor.execute("ROLLBACK;")
        except Exception:
            pass
        return 500, {"error": str(exc)}
    finally:
        conn.close()

    # Re-issue a fresh quote matching snapshot (or use existing active quote) and execute supplier cancellation
    q_code, q_payload = cancellation_refund_service.generate_refund_quote(
        booking_ref_or_pnr=req_row["booking_reference"],
        user=admin_user,
        cancellation_type=req_row["cancellation_type"],
        selected_ticket_ids=sel_tids or None,
        selected_segment_ids=sel_sids or None,
        reason=req_row["reason"],
    )
    if q_code != 200:
        _mark_request_failed(req_row["id"], f"Quote revalidation failed: {q_payload.get('error')}", admin_user["id"], role)
        return q_code, q_payload

    c_code, c_res = cancellation_refund_service.confirm_cancellation_and_initiate_refund(
        booking_ref_or_pnr=req_row["booking_reference"],
        user=admin_user,
        quote_id=q_payload["quoteId"],
        customer_confirmed=True,
        cancellation_type=req_row["cancellation_type"],
        reason=f"[{clean_ref}] {req_row['reason']} (Admin Approved: {clean_note})",
        idempotency_key=f"CREQ-{clean_ref}",
        supplier_scenario=supplier_scenario,
        gateway_scenario=gateway_scenario,
        selected_ticket_ids=sel_tids or None,
        selected_segment_ids=sel_sids or None,
        ip_address=ip_address,
    )

    if c_code != 200:
        _mark_request_failed(req_row["id"], c_res.get("error") or "Supplier cancellation failed", admin_user["id"], role)
        return c_code, c_res

    # Link cancellation & refund IDs and transition request to CANCELLED
    conn2 = database.get_db(isolation_level=None)
    cur2 = conn2.cursor()
    try:
        cur2.execute("BEGIN IMMEDIATE;")
        now2 = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        can_row = cur2.execute("SELECT id FROM cancellations WHERE cancellation_ref = ?", (c_res["cancellationRef"],)).fetchone()
        rf_row = cur2.execute("SELECT id FROM refunds WHERE refund_ref = ?", (c_res["refundRef"],)).fetchone()
        cur2.execute(
            """
            UPDATE cancellation_requests
            SET status = 'CANCELLED', cancellation_id = ?, refund_id = ?, updated_at = ?
            WHERE id = ?
            """,
            (can_row["id"] if can_row else None, rf_row["id"] if rf_row else None, now2, req_row["id"]),
        )
        _record_status_history(
            cur2,
            req_row["id"],
            "CANCELLATION_PROCESSING",
            "CANCELLED",
            f"Ticket(s) cancelled ({c_res['cancellationRef']}); refund {c_res['refundRef']} created in {c_res['refundStatus']} state.",
            admin_user["id"],
            role,
        )

        # Send Accepted/Cancelled Email ONLY AFTER confirmed cancellation!
        recipient_email = (req_row["contact_email"] or req_row["accountEmail"] or "").strip()
        deduction_minor = int(req_row["penalty_minor"] or 0) + int(req_row["service_fee_minor"] or 0)
        sent_ok, delivery_mode, mail_err = otp_service.send_cancellation_accepted_email(
            recipient_email=recipient_email,
            customer_name=req_row["display_name"] or req_row["username"],
            booking_ref=req_row["booking_reference"],
            ticket_number=req_row["ticket_numbers"] or "--",
            dep_city=f"{req_row['depCity']} ({req_row['depIATA']})",
            arr_city=f"{req_row['arrCity']} ({req_row['arrIATA']})",
            original_text=_format_bdt(req_row["original_amount_minor"]),
            deduction_text=_format_bdt(deduction_minor),
            refund_text=f"BDT {c_res['refundAmount']:,.2f}",
            refund_method=req_row["refund_method"] or "Original Payment Method",
            refund_status=c_res["refundStatus"],
        )
        cur2.execute(
            """
            INSERT INTO notification_outbox (booking_reference, recipient_email, channel, subject, body_summary, status, metadata_json, created_at)
            VALUES (?, ?, 'EMAIL_CANCEL_ACCEPTED', ?, ?, ?, ?, ?)
            """,
            (
                req_row["booking_reference"],
                recipient_email,
                "FLY - Your Ticket Cancellation Has Been Accepted",
                f"Cancellation accepted for {clean_ref}; refund {c_res['refundRef']} ({c_res['refundStatus']}).",
                "SENT_SMTP" if sent_ok and delivery_mode == "SMTP_EMAIL" else ("DEV_LOCAL_MAILBOX" if sent_ok else "EMAIL_FAILED"),
                json.dumps({"requestRef": clean_ref, "refundRef": c_res["refundRef"], "error": mail_err}),
                now2,
            ),
        )
        database.log_audit_event(
            cur2,
            event_type="ADMIN_CANCELLATION_APPROVED",
            result="CANCELLED",
            actor_id=admin_user["id"],
            actor_role=role,
            airline_id=req_row["id_airline"],
            reservation_ref=req_row["booking_reference"],
            details=f"Admin approved {clean_ref} -> Cancelled ({c_res['cancellationRef']}), Refund {c_res['refundRef']} [{c_res['refundStatus']}]",
            ip_address=ip_address,
        )
        cur2.execute("COMMIT;")
    finally:
        conn2.close()

    try:
        from fly.services import email_service
        email_service.trigger_booking_cancellation(
            req_row["booking_reference"],
            cancellation_ref=c_res.get("cancellationRef") or clean_ref,
            cancellation_fee_bdt=float(c_res.get("deductionAmount") or 0),
            refundable_bdt=float(c_res.get("refundAmount") or 0),
            refund_eligibility=str(c_res.get("refundStatus") or "APPROVED"),
            cancellation_status="CANCELLED",
        )
        if str(c_res.get("refundStatus") or "").upper() == "REFUNDED":
            email_service.trigger_refund_confirmation(c_res.get("refundRef") or "")
    except Exception:
        pass

    return 200, {
        "success": True,
        "requestRef": clean_ref,
        "status": "CANCELLED",
        **c_res,
    }


def _mark_request_failed(req_id: int, note: str, actor_id: int, actor_role: str):
    conn = database.get_db(isolation_level=None)
    cur = conn.cursor()
    try:
        cur.execute("BEGIN IMMEDIATE;")
        now_iso = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        cur.execute("UPDATE cancellation_requests SET status = 'FAILED', admin_decision_reason = ?, updated_at = ? WHERE id = ?", (note, now_iso, req_id))
        _record_status_history(cur, req_id, "CANCELLATION_PROCESSING", "FAILED", note, actor_id, actor_role)
        cur.execute("COMMIT;")
    finally:
        conn.close()


def admin_reject_request(req_ref: str, admin_user: dict, rejection_reason: str, ip_address: str = None) -> tuple:
    """Rejects a PENDING_ADMIN_APPROVAL request, keeps ticket/booking/seats ACTIVE, and notifies customer."""
    role = str(admin_user.get("role") or "").upper()
    if role not in ("AIRLINE_ADMIN", "SYSTEM_ADMIN", "SUPER_ADMIN"):
        return 403, {"error": "Forbidden.", "code": "FORBIDDEN"}

    clean_reason = (rejection_reason or "").strip()
    if len(clean_reason) < 3:
        return 400, {"error": "A clear rejection reason is required.", "code": "REASON_REQUIRED"}

    clean_ref = (req_ref or "").strip()
    conn = database.get_db(isolation_level=None)
    cursor = conn.cursor()
    try:
        cursor.execute("BEGIN IMMEDIATE;")
        now_iso = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")

        req_row = cursor.execute(
            """
            SELECT cr.*, b.contact_email, a.emailAddress as accountEmail, a.display_name, a.username
            FROM cancellation_requests cr
            JOIN bookings b ON cr.id_booking = b.id
            JOIN accounts a ON cr.id_account = a.id
            WHERE cr.request_ref = ?
            """,
            (clean_ref,),
        ).fetchone()
        if not req_row:
            cursor.execute("ROLLBACK;")
            return 404, {"error": "Cancellation request not found.", "code": "NOT_FOUND"}

        if role == "AIRLINE_ADMIN" and int(req_row["id_airline"]) != int(admin_user.get("airlineId") or -1):
            cursor.execute("ROLLBACK;")
            return 403, {"error": "Forbidden: Cannot reject another airline's cancellation request.", "code": "FORBIDDEN"}

        cursor.execute(
            """
            UPDATE cancellation_requests
            SET status = 'REJECTED', admin_id = ?, admin_decision = 'REJECTED',
                admin_decision_reason = ?, decided_at = ?, updated_at = ?
            WHERE id = ? AND status = 'PENDING_ADMIN_APPROVAL'
            """,
            (admin_user["id"], clean_reason, now_iso, now_iso, req_row["id"]),
        )
        if cursor.rowcount != 1:
            cursor.execute("ROLLBACK;")
            return 409, {"error": f"Request cannot be rejected (current status: {req_row['status']}).", "code": "ALREADY_DECIDED"}

        cursor.execute(
            """
            INSERT INTO cancellation_approval_logs (request_id, booking_reference, admin_id, admin_role, decision, decision_reason, refund_snapshot_json, created_at)
            VALUES (?, ?, ?, ?, 'REJECTED', ?, ?, ?)
            """,
            (req_row["id"], req_row["booking_reference"], admin_user["id"], role, clean_reason, req_row["refund_calculation_snapshot_json"], now_iso),
        )
        _record_status_history(cursor, req_row["id"], "PENDING_ADMIN_APPROVAL", "REJECTED", f"Rejected by {admin_user['username']}: {clean_reason}", admin_user["id"], role)

        recipient_email = (req_row["contact_email"] or req_row["accountEmail"] or "").strip()
        sent_ok, delivery_mode, mail_err = otp_service.send_cancellation_rejected_email(
            recipient_email=recipient_email,
            customer_name=req_row["display_name"] or req_row["username"],
            booking_ref=req_row["booking_reference"],
            ticket_number=req_row["ticket_numbers"] or "--",
            rejection_reason=clean_reason,
        )
        cursor.execute(
            """
            INSERT INTO notification_outbox (booking_reference, recipient_email, channel, subject, body_summary, status, metadata_json, created_at)
            VALUES (?, ?, 'EMAIL_CANCEL_REJECTED', ?, ?, ?, ?, ?)
            """,
            (
                req_row["booking_reference"],
                recipient_email,
                "FLY - Ticket Cancellation Request Update",
                f"Cancellation request {clean_ref} was rejected: {clean_reason}. Ticket remains active.",
                "SENT_SMTP" if sent_ok and delivery_mode == "SMTP_EMAIL" else ("DEV_LOCAL_MAILBOX" if sent_ok else "EMAIL_FAILED"),
                json.dumps({"requestRef": clean_ref, "error": mail_err}),
                now_iso,
            ),
        )
        database.log_audit_event(
            cursor,
            event_type="ADMIN_CANCELLATION_REJECTED",
            result="REJECTED",
            actor_id=admin_user["id"],
            actor_role=role,
            airline_id=req_row["id_airline"],
            reservation_ref=req_row["booking_reference"],
            details=f"Admin rejected cancellation request {clean_ref}: {clean_reason}",
            ip_address=ip_address,
        )
        cursor.execute("COMMIT;")
        return 200, {
            "success": True,
            "requestRef": clean_ref,
            "status": "REJECTED",
            "reason": clean_reason,
            "message": "Cancellation request rejected. Customer notified and ticket remains active.",
        }
    except Exception as exc:
        try:
            cursor.execute("ROLLBACK;")
        except Exception:
            pass
        return 500, {"error": str(exc)}
    finally:
        conn.close()


def get_my_cancellation_requests(user: dict) -> list:
    conn = database.get_db()
    try:
        rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT cr.*, rf.refund_ref, rf.status as refund_status, rf.settled_amount_minor,
                       b.pnr_code, f.flight_number, da.IATA as depIATA, aa.IATA as arrIATA
                FROM cancellation_requests cr
                JOIN bookings b ON cr.id_booking = b.id
                JOIN flights f ON b.id_flight = f.id
                JOIN airports da ON f.dep_airport = da.id
                JOIN airports aa ON f.arr_airport = aa.id
                LEFT JOIN refunds rf ON cr.refund_id = rf.id
                WHERE cr.id_account = ?
                ORDER BY cr.id DESC LIMIT 100
                """,
                (user["id"],),
            ).fetchall()
        ]
        for r in rows:
            r["progressLabel"] = resolve_customer_progress_label(r["status"], r.get("refund_status"))
            r["refundableAmountBDT"] = cancellation_refund_service.from_minor(r["refundable_amount_minor"])
            r["originalAmountBDT"] = cancellation_refund_service.from_minor(r["original_amount_minor"])
            r["history"] = [
                dict(h)
                for h in conn.execute(
                    "SELECT from_status, to_status, note, created_at FROM cancellation_status_history WHERE request_id = ? ORDER BY id ASC",
                    (r["id"],),
                ).fetchall()
            ]
        return rows
    finally:
        conn.close()
