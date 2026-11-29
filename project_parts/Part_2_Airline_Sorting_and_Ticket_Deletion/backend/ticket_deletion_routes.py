"""
PART 2: Ticket Deletion, Cancellation Requests & Refund Preview Routes
Source: fly/routes/bookings.py
"""

import json
from datetime import datetime
from flask import Blueprint, request, jsonify, Response
from config import Config
import database
from fly.middleware.auth import check_rate_limit, get_current_user, require_auth, require_roles, verify_booking_access
from fly.services.pdf_service import build_ticket_pdf, build_all_tickets_pdf
from fly.services import qr_service, cancellation_refund_service, otp_service, cancellation_approval_service

def _compute_refund_amount(booking_row, dep_datetime_str: str) -> float:
    total = float(booking_row["total_amount"] or 0.0)
    if booking_row["status"] == "PENDING_PAYMENT":
        return 0.0
    dep_dt = database.parse_dt_utc(dep_datetime_str)
    if not dep_dt:
        return round(total * 0.75, 2)
    hours_left = (dep_dt - datetime.utcnow()).total_seconds() / 3600.0
    if hours_left >= 24:
        return round(total * 0.85, 2)
    if hours_left >= 6:
        return round(total * 0.50, 2)
    return 0.0


@bookings_bp.route("/api/bookings/cancel", methods=["POST"])
@require_auth
def api_cancel_booking():
    """
    Direct cancellation endpoint (backwards-compatible with automated flows & quick hold releases).
    Routes through the authoritative fare-rule & financial ledger engine, revokes QR tokens,
    and releases seats upon supplier confirmation.
    """
    user = get_current_user()
    data = request.get_json() or {}
    booking_ref = (data.get("bookingReference") or "").strip()
    reason = (data.get("reason") or "Passenger requested cancellation").strip()
    if not booking_ref:
        return jsonify({"error": "bookingReference is required."}), 400

    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "local").split(",")[0].strip()
    q_code, q_payload = cancellation_refund_service.generate_refund_quote(
        booking_ref_or_pnr=booking_ref,
        user=user,
        cancellation_type=data.get("cancellationType") or "VOLUNTARY",
        selected_ticket_ids=data.get("selectedTicketIds"),
        selected_segment_ids=data.get("selectedSegmentIds"),
        reason=reason,
    )
    if q_code != 200:
        return jsonify(q_payload), q_code

    c_code, c_payload = cancellation_refund_service.confirm_cancellation_and_initiate_refund(
        booking_ref_or_pnr=booking_ref,
        user=user,
        quote_id=q_payload["quoteId"],
        customer_confirmed=True,
        reason=reason,
        idempotency_key=data.get("idempotencyKey"),
        supplier_scenario=data.get("supplierScenario") or "SUPPLIER_OK",
        gateway_scenario=data.get("gatewayScenario") or "GATEWAY_PENDING",
        selected_ticket_ids=data.get("selectedTicketIds"),
        selected_segment_ids=data.get("selectedSegmentIds"),
        ip_address=ip,
    )
    return jsonify(c_payload), c_code


@bookings_bp.route("/api/cancellations/quote", methods=["POST"])
@require_auth
def api_cancellation_quote():
    """Generates an itemized, time-limited refund preview quote without submitting cancellation."""
    user = get_current_user()
    data = request.get_json() or {}
    booking_ref = (data.get("bookingReference") or data.get("pnr") or "").strip()
    if not booking_ref:
        return jsonify({"error": "bookingReference is required."}), 400

    status_code, payload = cancellation_refund_service.generate_refund_quote(
        booking_ref_or_pnr=booking_ref,
        user=user,
        cancellation_type=data.get("cancellationType") or "VOLUNTARY",
        selected_ticket_ids=data.get("selectedTicketIds"),
        selected_segment_ids=data.get("selectedSegmentIds"),
        reason=data.get("reason") or "",
        simulate_coupon_state=data.get("simulateCouponState"),
        simulate_no_show=bool(data.get("simulateNoShow", False)),
    )
    return jsonify(payload), status_code


@bookings_bp.route("/api/cancellations/confirm", methods=["POST"])
@require_auth
def api_cancellation_confirm():
    """Submits explicit customer-confirmed cancellation using a valid unexpired quote."""
    user = get_current_user()
    data = request.get_json() or {}
    booking_ref = (data.get("bookingReference") or data.get("pnr") or "").strip()
    if not booking_ref:
        return jsonify({"error": "bookingReference is required."}), 400

    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "local").split(",")[0].strip()
    idem = (data.get("idempotencyKey") or request.headers.get("Idempotency-Key") or "").strip() or None
    status_code, payload = cancellation_refund_service.confirm_cancellation_and_initiate_refund(
        booking_ref_or_pnr=booking_ref,
        user=user,
        quote_id=data.get("quoteId"),
        quote_ref=data.get("quoteRef"),
        customer_confirmed=bool(data.get("customerConfirmed", False)),
        cancellation_type=data.get("cancellationType") or "VOLUNTARY",
        reason=(data.get("reason") or "Customer confirmed cancellation after reviewing quote").strip(),
        idempotency_key=idem,
        supplier_scenario=data.get("supplierScenario") or "SUPPLIER_OK",
        gateway_scenario=data.get("gatewayScenario") or "GATEWAY_PENDING",
        bank_account=data.get("bankAccount"),
        selected_ticket_ids=data.get("selectedTicketIds"),
        selected_segment_ids=data.get("selectedSegmentIds"),
        ip_address=ip,
    )
    return jsonify(payload), status_code


@bookings_bp.route("/api/refund-quotes/<string:quote_ref>/reject", methods=["POST"])
@require_auth
def api_reject_refund_quote(quote_ref):
    user = get_current_user()
    data = request.get_json() or {}
    status_code, payload = cancellation_refund_service.reject_refund_quote(
        quote_ref, user, reason=(data.get("reason") or "Customer declined quote").strip()
    )
    return jsonify(payload), status_code


@bookings_bp.route("/api/cancellations/requests/initiate", methods=["POST"])
@require_auth
def api_initiate_cancellation_request():
    user = get_current_user()
    data = request.get_json(silent=True) or {}
    booking_ref = (data.get("bookingReference") or data.get("pnr") or "").strip()
    if not booking_ref:
        return jsonify({"error": "bookingReference is required."}), 400
    if not check_rate_limit("cancel_otp_initiate", limit=10, window_seconds=300, key_suffix=f"{user['id']}:{booking_ref}") or not check_rate_limit("cancel_otp_initiate_ip", limit=150, window_seconds=300):
        return jsonify({"error": "Too many cancellation OTP requests. Please wait before trying again.", "code": "RATE_LIMITED"}), 429
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "local").split(",")[0].strip()
    status_code, payload = cancellation_approval_service.initiate_cancellation_request(
        booking_ref_or_pnr=booking_ref,
        user=user,
        quote_id=data.get("quoteId"),
        quote_ref=data.get("quoteRef"),
        customer_agreed=bool(data.get("customerAgreed") or data.get("confirmAgreement")),
        cancellation_type=(data.get("cancellationType") or "VOLUNTARY").strip().upper(),
        reason=(data.get("reason") or "").strip(),
        selected_ticket_ids=data.get("selectedTicketIds"),
        selected_segment_ids=data.get("selectedSegmentIds"),
        ip_address=ip,
    )
    return jsonify(payload), status_code


@bookings_bp.route("/api/cancellations/requests/<string:req_ref>/resend-otp", methods=["POST"])
@require_auth
def api_resend_cancellation_otp(req_ref):
    user = get_current_user()
    if not check_rate_limit("cancel_otp_resend", limit=10, window_seconds=300, key_suffix=f"{user['id']}:{req_ref}") or not check_rate_limit("cancel_otp_resend_ip", limit=150, window_seconds=300):
        return jsonify({"error": "Too many resend attempts. Please wait a few minutes.", "code": "RATE_LIMITED"}), 429
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "local").split(",")[0].strip()
    status_code, payload = cancellation_approval_service.resend_cancellation_otp(
        req_ref=req_ref.strip(),
        user=user,
        ip_address=ip,
    )
    return jsonify(payload), status_code


@bookings_bp.route("/api/cancellations/requests/<string:req_ref>/verify-otp", methods=["POST"])
@require_auth
def api_verify_cancellation_otp(req_ref):
    user = get_current_user()
    if not check_rate_limit("cancel_otp_verify", limit=15, window_seconds=300, key_suffix=f"{user['id']}:{req_ref}") or not check_rate_limit("cancel_otp_verify_ip", limit=150, window_seconds=300):
        return jsonify({"error": "Too many verification attempts. Please wait a few minutes.", "code": "RATE_LIMITED"}), 429
    data = request.get_json(silent=True) or {}
    otp_code = (data.get("otpCode") or data.get("otp") or "").strip()
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "local").split(",")[0].strip()
    status_code, payload = cancellation_approval_service.verify_cancellation_otp(
        req_ref=req_ref.strip(),
        user=user,
        otp_code=otp_code,
        ip_address=ip,
    )
    return jsonify(payload), status_code


@bookings_bp.route("/api/cancellations/requests/my", methods=["GET"])
@require_auth
def api_my_cancellation_requests():
    user = get_current_user()
    return jsonify({"requests": cancellation_approval_service.get_my_cancellation_requests(user)})


@bookings_bp.route("/api/refunds/my", methods=["GET"])
@require_auth
def api_my_refunds():
    user = get_current_user()
    return jsonify({"refunds": cancellation_refund_service.get_my_refunds_list(user)})


@bookings_bp.route("/api/refunds/track/<string:ref_or_booking>", methods=["GET"])
@require_auth
def api_track_refund(ref_or_booking):
    user = get_current_user()
    status_code, payload = cancellation_refund_service.get_refund_tracking(ref_or_booking, user)
    return jsonify(payload), status_code


@bookings_bp.route("/api/bookings/<string:booking_ref>/refund-request", methods=["POST"])
@require_auth
def api_request_refund(booking_ref):
    user = get_current_user()
    data = request.get_json() or {}
    reason = (data.get("reason") or "Schedule change / passenger cancellation").strip()

    conn = database.get_db()
    cursor = conn.cursor()
    booking = cursor.execute(
        """
        SELECT b.*, f.id_airline, f.dep_datetime
        FROM bookings b
        JOIN flights f ON b.id_flight = f.id
        WHERE b.booking_reference = ? OR UPPER(b.pnr_code) = UPPER(?)
        """,
        (booking_ref.strip(), booking_ref.strip()),
    ).fetchone()

    if not booking:
        conn.close()
        return jsonify({"error": "Booking not found."}), 404
    if booking["id_account"] != user["id"]:
        conn.close()
        return jsonify({"error": "Forbidden."}), 403
    if booking["status"] != "CONFIRMED":
        conn.close()
        return jsonify({"error": "Only confirmed bookings can submit a refund request."}), 400

    existing = cursor.execute(
        "SELECT id FROM refund_requests WHERE booking_reference = ? AND status = 'PENDING'",
        (booking["booking_reference"],),
    ).fetchone()
    if existing:
        conn.close()
        return jsonify({"error": "A pending refund request already exists for this booking."}), 409

    eligible_amt = _compute_refund_amount(booking, booking["dep_datetime"])
    now_iso = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    cursor.execute(
        """
        INSERT INTO refund_requests (booking_reference, id_account, id_airline, reason, requested_amount, status, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, 'PENDING', ?, ?)
        """,
        (booking["booking_reference"], user["id"], booking["id_airline"], reason, eligible_amt, now_iso, now_iso),
    )
    cursor.execute(
        "UPDATE bookings SET refund_status = 'PENDING', refund_amount = ? WHERE booking_reference = ?",
        (eligible_amt, booking["booking_reference"]),
    )
    database.log_audit_event(
        cursor,
        event_type="REFUND_REQUESTED",
        result="PENDING",
        actor_id=user["id"],
        actor_role=user["role"],
        airline_id=booking["id_airline"],
        flight_id=booking["id_flight"],
        reservation_ref=booking["booking_reference"],
        details=f"Requested refund ৳{eligible_amt:.0f}: {reason}",
    )
    conn.commit()
    req_id = cursor.lastrowid
    conn.close()
    return jsonify({"success": True, "requestId": req_id, "requestedAmount": eligible_amt, "status": "PENDING"}), 201


@bookings_bp.route("/api/bookings/lookup", methods=["POST"])
def api_lookup_booking():
    """Public guest PNR / Reference lookup requiring matching booking email or surname."""
    if not check_rate_limit("pnr_lookup", limit=25, window_seconds=300):
        return jsonify({"error": "Too many lookup attempts. Please wait a few minutes."}), 429

    database.cleanup_expired_holds()
    data = request.get_json() or {}
    ref_or_pnr = (data.get("reference") or data.get("pnr") or "").strip()
    verifier = (data.get("verifier") or data.get("email") or data.get("lastName") or "").strip().lower()

    if not ref_or_pnr or not verifier:
        return jsonify({"error": "Both PNR/Booking Reference and booking email or last name are required."}), 400

    ticket = database.get_ticket_data(ref_or_pnr)
    if not ticket:
        return jsonify({"error": "No matching reservation found. Please verify your PNR and email/surname."}), 404

    contact_email = (ticket.get("contactEmail") or "").strip().lower()
    pax_names = [n.lower() for n in (ticket.get("passengerNames") or [])]
    matched = (verifier == contact_email) or any(verifier in nm.split() or verifier == nm for nm in pax_names)
    if not matched:
        return jsonify({"error": "No matching reservation found. Please verify your PNR and email/surname."}), 404

    # Return sanitized view (do not leak passport numbers or raw payment methods)
    return jsonify(
        {
            "success": True,
            "booking": {
                "bookingReference": ticket["bookingReference"],
                "pnrCode": ticket["pnrCode"],
                "ticketNumber": ticket["ticketNumber"],
                "verificationToken": ticket["verificationToken"],
                "status": ticket["status"],
                "paymentStatus": ticket["paymentStatus"],
                "airlineName": ticket["airlineName"],
                "airlineIATA": ticket["airlineIATA"],
                "flightNumber": ticket["flightNumber"],
                "depCity": ticket["depCity"],
                "depIATA": ticket["depIATA"],
                "arrCity": ticket["arrCity"],
                "arrIATA": ticket["arrIATA"],
                "depDateTime": ticket["depDateTime"],
                "arrDateTime": ticket["arrDateTime"],
                "seatNumbers": ticket["seatNumbers"],
                "seatClass": ticket["seatClass"],
                "baggageAllowance": ticket["baggageAllowance"],
                "passengerName": ticket["passengerName"],
                "totalAmount": ticket["totalAmount"],
            },
        }
    )


@bookings_bp.route("/api/reservations/my", methods=["GET"])
@require_auth
def api_my_reservations():
    database.cleanup_expired_holds()
    user = get_current_user()
    conn = database.get_db()
    rows = conn.execute(
        """
        SELECT b.id as bookingId, b.booking_reference as bookingReference, b.pnr_code as pnrCode,
               b.status, b.total_amount, b.discount_amount, b.promo_code, b.cabin_class,
               b.nbr_luggages, b.weight, b.created_at, b.expires_at, b.paid_at,
               b.cancelled_at, b.refund_amount, b.refund_status, b.passenger_data, b.fare_breakdown, b.return_flight_id, b.trip_type,
               b.fare_family, b.fee_policy_version,
               f.id as flightId, f.flight_number, f.dep_datetime, f.arr_datetime, f.status as flightStatus,
               al.id as airlineId, al.name as airlineName, al.IATA as airlineIATA,
               da.name as depAirportName, da.IATA as depIATA, da.city as depCity, da.country as depCountry,
               aa.name as arrAirportName, aa.IATA as arrIATA, aa.city as arrCity, aa.country as arrCountry,
               (SELECT ticket_number FROM tickets t WHERE t.booking_reference = b.booking_reference ORDER BY t.id ASC LIMIT 1) as ticketNumber,
               (SELECT COUNT(*) FROM tickets t WHERE t.booking_reference = b.booking_reference) as ticketCount,
               (SELECT COALESCE(t.issuance_state, t.status) FROM tickets t WHERE t.booking_reference = b.booking_reference ORDER BY t.id ASC LIMIT 1) as issuanceState,
               (SELECT r2.refund_ref FROM refunds r2 WHERE r2.booking_reference = b.booking_reference ORDER BY r2.id DESC LIMIT 1) as refundRef,
               (SELECT r2.status FROM refunds r2 WHERE r2.booking_reference = b.booking_reference ORDER BY r2.id DESC LIMIT 1) as detailedRefundStatus,
               (SELECT GROUP_CONCAT(s.column || s.row, ', ')
                FROM reservations r JOIN seats s ON r.id_seat = s.id
                WHERE r.booking_reference = b.booking_reference AND r.id_flight = b.id_flight
                  AND (b.status IN ('CANCELLED', 'EXPIRED', 'REFUNDED') OR r.status != 'CANCELLED')) as seatNumbers
        FROM bookings b
        JOIN flights f ON b.id_flight = f.id
        JOIN airLines al ON f.id_airline = al.id
        JOIN airports da ON f.dep_airport = da.id
        JOIN airports aa ON f.arr_airport = aa.id
        WHERE b.id_account = ?
        ORDER BY b.created_at DESC
        """,
        (user["id"],),
    ).fetchall()
    conn.close()

    now_dt = datetime.utcnow()
    bookings_list = []
    for r in rows:
        d = dict(r)
        if d["status"] == "PENDING_PAYMENT" and d["expires_at"]:
            exp_dt = database.parse_dt_utc(d["expires_at"])
            d["secondsRemaining"] = max(0, int((exp_dt - now_dt).total_seconds())) if exp_dt else 0
        else:
            d["secondsRemaining"] = 0
        if d.get("detailedRefundStatus"):
            d["refund_status"] = d["detailedRefundStatus"]
        if d.get("fare_breakdown"):
            try:
                d["fareBreakdown"] = json.loads(d["fare_breakdown"])
            except Exception:
                d["fareBreakdown"] = None
        bookings_list.append(d)
    return jsonify(bookings_list)


