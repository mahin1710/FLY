"""
PART 1: Seat Map, Fare Rules & Breakdown Routes
Source: fly/routes/catalog.py
"""

import json
import time
from flask import Blueprint, request, jsonify, send_from_directory, current_app, Response
import database
from config import Config
from fly.middleware.auth import get_current_user
from fly.services.travel_providers import HotelProviderAdapter, CarRentalProviderAdapter, get_booking_today_str

@catalog_bp.route("/api/flights/fare-rules", methods=["GET"])
def api_fare_rules():
    """Exposes authoritative backend traveller & seat pricing rules so UI never hardcodes rates."""
    return jsonify(Config.get_traveller_fare_rules())


@catalog_bp.route("/api/flights/<int:flight_id>/seats", methods=["GET"])
def api_flight_seats(flight_id):
    user = get_current_user()
    account_id = user["id"] if user else None
    seats = database.get_flight_seats(flight_id, account_id)
    return jsonify({"flightId": flight_id, "seats": seats, "fareRules": Config.get_traveller_fare_rules()})


@catalog_bp.route("/api/flights/<int:flight_id>/seats/stream", methods=["GET"])
def api_flight_seats_stream(flight_id):
    """Lightweight Server-Sent Events stream for real-time seat status updates."""
    user = get_current_user()
    account_id = user["id"] if user else None

    def generate():
        for _ in range(12):
            seats = database.get_flight_seats(flight_id, account_id)
            yield f"data: {json.dumps({'flightId': flight_id, 'seats': seats})}\n\n"
            time.sleep(5)

    return Response(generate(), mimetype="text/event-stream")


@catalog_bp.route("/api/flights/fare-breakdown", methods=["GET", "POST"])
def api_fare_breakdown():
    try:
        if request.method == "POST":
            data = request.get_json() or {}
            flight_ids = data.get("flightIds") or ([data["flightId"]] if data.get("flightId") else [1])
            cabin = data.get("cabinClass") or "Economy"
            adults = max(1, int(data.get("adults") or 1))
            children = max(0, int(data.get("children") or 0))
            infants = max(0, int(data.get("infants") or 0))
            luggage_count = max(0, int(data.get("luggageCount") or 0))
            luggage_weight = max(0.0, float(data.get("luggageWeight") or 0.0))
            meal_fee = max(0.0, float(data.get("mealFee") or 0.0))
            insurance = bool(data.get("insurance", False))
            seat_upgrade_fee = max(0.0, float(data.get("seatUpgradeFee") or 0.0))
            promo_code = data.get("promoCode")
            raw_sids = data.get("seatIds") or []
            seat_ids = [int(s["id"] if isinstance(s, dict) else s) for s in raw_sids if s is not None]
            pax_assignments = data.get("passengerAssignments") or data.get("passengers")
            seated_infants = data.get("seatedInfants")
        else:
            f_str = request.args.get("flightIds") or request.args.get("flightId") or "1"
            flight_ids = [int(x.strip()) for x in f_str.split(",") if x.strip().isdigit()]
            cabin = request.args.get("cabinClass") or "Economy"
            adults = max(1, int(request.args.get("adults") or 1))
            children = max(0, int(request.args.get("children") or 0))
            infants = max(0, int(request.args.get("infants") or 0))
            luggage_count = max(0, int(request.args.get("luggageCount") or 0))
            luggage_weight = max(0.0, float(request.args.get("luggageWeight") or 0.0))
            meal_fee = max(0.0, float(request.args.get("mealFee") or 0.0))
            insurance = request.args.get("insurance", "false").lower() == "true"
            seat_upgrade_fee = max(0.0, float(request.args.get("seatUpgradeFee") or 0.0))
            promo_code = request.args.get("promoCode")
            sid_str = request.args.get("seatIds") or ""
            seat_ids = [int(x.strip()) for x in sid_str.split(",") if x.strip().isdigit()]
            pax_assignments = None
            seated_infants = int(request.args.get("seatedInfants")) if request.args.get("seatedInfants") is not None else None
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid numeric parameter for fare calculation."}), 400

    if not Config.ALLOW_INFANTS_EXCEED_ADULTS and infants > adults:
        return jsonify({"error": "Each infant must be accompanied by an adult passenger."}), 400

    breakdown = database.calculate_fare_breakdown(
        flight_ids=flight_ids,
        cabin_class=cabin,
        adults=adults,
        children=children,
        infants=infants,
        luggage_count=luggage_count,
        luggage_weight=luggage_weight,
        meal_fee=meal_fee,
        insurance=insurance,
        seat_upgrade_fee=seat_upgrade_fee,
        promo_code=promo_code,
        seat_ids=seat_ids,
        passenger_assignments=pax_assignments,
        seated_infants=seated_infants,
    )
    return jsonify(breakdown)


@catalog_bp.route("/api/promos/validate", methods=["POST"])
def api_validate_promo():
    data = request.get_json() or {}
    code = (data.get("code") or "").strip()
    fare_amount = float(data.get("baseFare") or data.get("fareAmount") or 0)
    airline_id = data.get("airlineId")
    ok, msg, discount, promo = database.validate_promo_code(code, fare_amount, airline_id)
    if not ok:
        return jsonify({"valid": False, "error": msg, "discount": 0}), 400
    return jsonify({"valid": True, "code": promo["code"], "message": msg, "discount": discount})



# --- Booking Hold, Checkout Payment & E-Ticket Confirmation Routes ---

"""
PART 1: Seat Hold, Checkout, Payment & Ticket Confirmation Routes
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

@bookings_bp.route("/api/bookings/validate", methods=["POST"])
def api_validate_booking():
    database.cleanup_expired_holds()
    data = request.get_json() or {}
    flight_ids = data.get("flightIds") or ([data["flightId"]] if data.get("flightId") else [])
    if not flight_ids:
        return jsonify({"valid": False, "error": "At least one flight must be selected."}), 400

    seat_ids = sorted({int(s["id"] if isinstance(s, dict) else s) for s in (data.get("seatIds") or [])})
    cabin = data.get("cabinClass") or "Economy"
    adults = int(data.get("adults") or 1)
    children = int(data.get("children") or 0)
    infants = int(data.get("infants") or 0)
    luggage_count = int(data.get("luggageCount") or 0)
    luggage_weight = float(data.get("luggageWeight") or 0.0)
    meal_fee = float(data.get("mealFee") or 0.0)
    insurance = bool(data.get("insurance", False))
    seat_upgrade_fee = float(data.get("seatUpgradeFee") or 0.0)
    promo_code = data.get("promoCode")
    expected_total = data.get("expectedTotal")
    passengers = data.get("passengerData") or data.get("passengers") or []

    if passengers and isinstance(passengers, list):
        for idx, p in enumerate(passengers):
            full_name = (p.get("fullName") or "").strip()
            fn = (p.get("firstName") or "").strip()
            ln = (p.get("lastName") or "").strip()
            if not full_name and not (fn and ln):
                return jsonify({"valid": False, "error": f"Passenger {idx + 1}: Full name is required.", "code": "INVALID_PASSENGER_DATA"}), 400

    conn = database.get_db()
    cursor = conn.cursor()
    for fid in flight_ids:
        frow = cursor.execute("SELECT id, status, COALESCE(is_active, 1) as is_active FROM flights WHERE id = ?", (int(fid),)).fetchone()
        if not frow or not frow["is_active"] or (frow["status"] or "").upper() == "CANCELLED":
            conn.close()
            return jsonify({"valid": False, "error": f"Flight #{fid} is not available.", "code": "FLIGHT_NOT_FOUND"}), 404

    if seat_ids:
        ph = ",".join("?" for _ in seat_ids)
        conflicts = cursor.execute(
            f"""
            SELECT id_seat, status, expires_at FROM reservations
            WHERE id_flight = ? AND id_seat IN ({ph}) AND status IN ('CONFIRMED', 'PENDING_PAYMENT', 'HELD', 'LOCKED')
            """,
            [int(flight_ids[0])] + seat_ids,
        ).fetchall()
        for c in conflicts:
            if c["status"] == "CONFIRMED" or not database.is_expired(c["expires_at"]):
                conn.close()
                return jsonify({"valid": False, "error": "One or more selected seats are already reserved or locked.", "code": "SEAT_UNAVAILABLE"}), 409
    conn.close()

    current_fare = database.calculate_fare_breakdown(
        flight_ids=flight_ids,
        cabin_class=cabin,
        adults=adults,
        children=children,
        infants=infants,
        luggage_count=luggage_count,
        luggage_weight=luggage_weight,
        meal_fee=meal_fee,
        insurance=insurance,
        seat_upgrade_fee=seat_upgrade_fee,
        promo_code=promo_code,
        seat_ids=seat_ids,
    )

    if expected_total is not None and float(expected_total) > 0:
        if abs(float(expected_total) - float(current_fare["totalPayable"])) > 2.0:
            return jsonify(
                {
                    "valid": False,
                    "priceChanged": True,
                    "error": f"Flight fare updated from ৳{int(expected_total):,} to ৳{int(current_fare['totalPayable']):,}. Please confirm updated pricing.",
                    "code": "FARE_CHANGED",
                    "currentFare": current_fare,
                }
            ), 200

    return jsonify({"valid": True, "message": "Availability and fare revalidated.", "currentFare": current_fare})


@bookings_bp.route("/api/bookings/hold", methods=["POST"])
@require_auth
def api_hold_seats():
    user = get_current_user()
    data = request.get_json() or {}
    flight_id = data.get("flightId")
    seat_ids = data.get("seatIds") or data.get("seats") or []

    if not flight_id:
        return jsonify({"error": "flightId is required."}), 400
    if not seat_ids or not isinstance(seat_ids, list):
        return jsonify({"error": "seatIds must be a non-empty list."}), 400

    int_seat_ids = []
    for s in seat_ids:
        try:
            int_seat_ids.append(int(s["id"] if isinstance(s, dict) else s))
        except (ValueError, TypeError):
            continue

    ret_seat_ids = []
    for rs in (data.get("returnSeatIds") or []):
        try:
            ret_seat_ids.append(int(rs["id"] if isinstance(rs, dict) else rs))
        except (ValueError, TypeError):
            continue

    try:
        nbr_luggages = max(0, int(data.get("nbrLuggages") or data.get("nbr_luggages") or 0))
        weight = max(0.0, float(data.get("weight") or 0.0))
        meal_fee = max(0.0, float(data.get("mealFee") or 0.0))
        seat_upgrade_fee = max(0.0, float(data.get("seatUpgradeFee") or 0.0))
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid baggage or add-on numeric values."}), 400

    pax_list = data.get("passengerAssignments") or data.get("passengerData") or data.get("passengers") or []
    if not pax_list and (data.get("adults") or data.get("children") or data.get("infants")):
        try:
            a_cnt = max(0, int(data.get("adults") if data.get("adults") is not None else 1))
            c_cnt = max(0, int(data.get("children") or 0))
            i_cnt = max(0, int(data.get("infants") or 0))
            si_cnt = max(0, int(data.get("seatedInfants") or 0))
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid passenger category counts."}), 400
        if a_cnt < 1:
            return jsonify({"error": "At least 1 accompanying Adult (12+ years) is required per booking.", "code": "INVALID_PASSENGERS"}), 400
        if not Config.ALLOW_INFANTS_EXCEED_ADULTS and i_cnt > a_cnt:
            return jsonify({"error": "Each infant must be accompanied by an adult passenger.", "code": "INVALID_PASSENGERS"}), 400
        if si_cnt > i_cnt:
            si_cnt = i_cnt
        needed_seats = a_cnt + c_cnt + si_cnt
        if len(int_seat_ids) != needed_seats:
            return jsonify({"error": f"Selected seats ({len(int_seat_ids)}) must match Adults + Children + Seated Infants ({needed_seats}).", "code": "SEAT_PAX_MISMATCH"}), 400
        pax_list = (
            [{"type": "adult", "hasOwnSeat": True} for _ in range(a_cnt)]
            + [{"type": "child", "hasOwnSeat": True} for _ in range(c_cnt)]
            + [{"type": "infant", "hasOwnSeat": True} for _ in range(si_cnt)]
            + [{"type": "infant", "hasOwnSeat": False} for _ in range(i_cnt - si_cnt)]
        )

    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "local").split(",")[0].strip()
    success, msg, code, hold_info = database.hold_seats_atomic(
        flight_id=int(flight_id),
        seat_ids=int_seat_ids,
        account_id=user["id"],
        nbr_luggages=nbr_luggages,
        weight=weight,
        passenger_data=pax_list,
        return_flight_id=data.get("returnFlightId"),
        return_seat_ids=ret_seat_ids,
        multi_leg_data=data.get("multiLegData") or [],
        cabin_class=data.get("cabinClass") or "Economy",
        trip_type=data.get("tripType") or "one_way",
        expected_fare=data.get("expectedFare") or data.get("totalAmount"),
        meal_fee=meal_fee,
        insurance=bool(data.get("insurance", False)),
        seat_upgrade_fee=seat_upgrade_fee,
        promo_code=data.get("promoCode"),
        extras_data=data.get("extrasData"),
        contact_email=data.get("contactEmail"),
        contact_phone=data.get("contactPhone"),
        ip_address=ip,
    )

    if not success:
        status_code = 409 if code in ("SEAT_UNAVAILABLE", "FARE_CHANGED") else 400
        return jsonify({"error": msg, "code": code, "details": hold_info}), status_code

    return jsonify({"success": True, "status": "PENDING_PAYMENT", "message": msg, **hold_info}), 201


@bookings_bp.route("/api/bookings/<string:booking_ref>/extend-lock", methods=["POST"])
@require_auth
def api_extend_lock(booking_ref):
    user = get_current_user()
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "local").split(",")[0].strip()
    ok, msg, code, info = database.extend_lock_atomic(booking_ref.strip(), user["id"], ip_address=ip)
    if not ok:
        status_code = 403 if code == "FORBIDDEN" else (410 if code == "RESERVATION_EXPIRED" else 400)
        return jsonify({"error": msg, "code": code}), status_code
    return jsonify({"success": True, "message": msg, **info})


@bookings_bp.route("/api/bookings/<string:booking_ref>", methods=["GET"])
@require_auth
def api_get_booking(booking_ref):
    database.cleanup_expired_holds()
    user = get_current_user()
    conn = database.get_db()
    booking = conn.execute(
        """
        SELECT b.*,
               a.username, a.emailAddress, a.display_name,
               f.id as flightId, f.flight_number, f.aircraft_model, f.dep_datetime, f.arr_datetime, f.id_airline,
               al.id as airlineId, al.name as airlineName, al.IATA as airlineIATA,
               da.name as depAirportName, da.IATA as depIATA, da.city as depCity, da.country as depCountry,
               aa.name as arrAirportName, aa.IATA as arrIATA, aa.city as arrCity, aa.country as arrCountry
        FROM bookings b
        JOIN accounts a ON b.id_account = a.id
        JOIN flights f ON b.id_flight = f.id
        JOIN airLines al ON f.id_airline = al.id
        JOIN airports da ON f.dep_airport = da.id
        JOIN airports aa ON f.arr_airport = aa.id
        WHERE b.booking_reference = ? OR UPPER(b.pnr_code) = UPPER(?)
        """,
        (booking_ref.strip(), booking_ref.strip()),
    ).fetchone()

    if not booking:
        conn.close()
        return jsonify({"error": "Booking not found."}), 404

    allowed, err_msg = verify_booking_access(booking, user)
    if not allowed:
        conn.close()
        return jsonify({"error": err_msg, "code": "FORBIDDEN"}), 403

    seats = conn.execute(
        """
        SELECT s.id, s.column, s.row, s.type
        FROM reservations r
        JOIN seats s ON r.id_seat = s.id
        WHERE r.booking_reference = ?
          AND (? IN ('CANCELLED', 'EXPIRED', 'REFUNDED') OR r.status != 'CANCELLED')
        ORDER BY r.id ASC
        """,
        (booking["booking_reference"], booking["status"]),
    ).fetchall()
    conn.close()

    b_dict = dict(booking)
    b_dict["seats"] = [dict(s) for s in seats]
    b_dict["seatCodes"] = [f"{s['column']}{s['row']}" for s in seats]
    b_dict["seatNumbers"] = ", ".join(b_dict["seatCodes"])

    expires_dt = database.parse_dt_utc(b_dict.get("expires_at"))
    b_dict["secondsRemaining"] = max(0, int((expires_dt - datetime.utcnow()).total_seconds())) if expires_dt else 0

    for json_col, out_key in [("passenger_data", "passengerData"), ("fare_breakdown", "fareBreakdown"), ("extras_data", "extrasData")]:
        if b_dict.get(json_col):
            try:
                b_dict[out_key] = json.loads(b_dict[json_col])
            except Exception:
                b_dict[out_key] = None

    return jsonify(b_dict)


@bookings_bp.route("/api/bookings/<string:booking_ref>/details", methods=["PUT"])
@require_auth
def api_update_booking_details(booking_ref):
    """Updates passengers, contact details, extras & promo code on a held PENDING_PAYMENT booking."""
    user = get_current_user()
    data = request.get_json() or {}
    ref = booking_ref.strip()

    passengers = data.get("passengerData") or data.get("passengers") or []
    if passengers and isinstance(passengers, list):
        for idx, p in enumerate(passengers):
            full_name = (p.get("fullName") or "").strip()
            fn = (p.get("firstName") or "").strip()
            ln = (p.get("lastName") or "").strip()
            if not full_name and not (fn and ln):
                return jsonify({"error": f"Passenger {idx + 1}: first and last name required."}), 400

    conn = database.get_db(isolation_level=None)
    cursor = conn.cursor()
    try:
        cursor.execute("BEGIN IMMEDIATE;")
        booking = cursor.execute("SELECT * FROM bookings WHERE booking_reference = ?", (ref,)).fetchone()
        if not booking:
            cursor.execute("ROLLBACK;")
            return jsonify({"error": "Booking not found."}), 404
        if booking["id_account"] != user["id"] and user["role"] not in ("SYSTEM_ADMIN", "SUPER_ADMIN"):
            cursor.execute("ROLLBACK;")
            return jsonify({"error": "Forbidden.", "code": "FORBIDDEN"}), 403
        if booking["status"] != "PENDING_PAYMENT" or database.is_expired(booking["expires_at"]):
            cursor.execute("ROLLBACK;")
            return jsonify({"error": "Seat lock has expired. Please select seats again.", "code": "RESERVATION_EXPIRED"}), 410

        seat_rows = cursor.execute(
            """
            SELECT r.id as res_id, s.id, s.column, s.row FROM reservations r
            JOIN seats s ON r.id_seat = s.id
            WHERE r.booking_reference = ? AND r.id_flight = ? AND r.status IN ('PENDING_PAYMENT', 'HELD', 'LOCKED')
            ORDER BY r.id ASC
            """,
            (ref, booking["id_flight"]),
        ).fetchall()
        held_seat_ids = [int(r["id"]) for r in seat_rows]
        held_seat_set = set(held_seat_ids)

        f_dep_row = cursor.execute("SELECT dep_datetime, id_airline FROM flights WHERE id = ?", (booking["id_flight"],)).fetchone()
        dep_date_str = str(f_dep_row["dep_datetime"] or "")[:10] if f_dep_row else None
        flight_airline_id = f_dep_row["id_airline"] if f_dep_row else None

        nbr_luggages = int(data.get("nbrLuggages") if data.get("nbrLuggages") is not None else (booking["nbr_luggages"] or 0))
        weight = float(data.get("weight") if data.get("weight") is not None else (booking["weight"] or 0.0))
        meal_fee = float(data.get("mealFee") or 0.0)
        insurance = bool(data.get("insurance", False))
        promo_code = (data.get("promoCode") or "").strip() or None
        contact_email = (data.get("contactEmail") or booking["contact_email"] or user.get("email") or "").strip()
        contact_phone = (data.get("contactPhone") or booking["contact_phone"] or "").strip()
        extras_data = data.get("extrasData") if data.get("extrasData") is not None else {
            "extraBaggageKg": weight,
            "mealFee": meal_fee,
            "insurance": insurance,
        }

        all_fids = [int(booking["id_flight"])]
        if booking["return_flight_id"]:
            all_fids.append(int(booking["return_flight_id"]))

        adults_count, children_count, infants_count, seated_infants_count = 0, 0, 0, 0
        existing_pax = []
        if booking["passenger_data"]:
            try:
                existing_pax = json.loads(booking["passenger_data"]) or []
            except Exception:
                existing_pax = []

        normalized_pax = []
        if passengers and isinstance(passengers, list):
            for idx, p in enumerate(passengers):
                prev = existing_pax[idx] if idx < len(existing_pax) and isinstance(existing_pax[idx], dict) else {}
                pt_raw = str(p.get("type") or p.get("passengerType") or prev.get("type") or "adult").lower()
                if "infant" in pt_raw:
                    pt = "infant"
                    infants_count += 1
                    has_own = bool(p.get("hasOwnSeat", p.get("hasSeat", prev.get("hasOwnSeat", p.get("seatId") is not None or prev.get("seatId") is not None))))
                    if has_own:
                        seated_infants_count += 1
                elif "child" in pt_raw:
                    pt = "child"
                    children_count += 1
                    has_own = True
                elif "adult" in pt_raw:
                    pt = "adult"
                    adults_count += 1
                    has_own = True
                else:
                    cursor.execute("ROLLBACK;")
                    return jsonify({"error": f"Passenger {idx + 1}: invalid category '{pt_raw}'.", "code": "INVALID_PASSENGER_AGE"}), 400

                dob_val = p.get("dob") or p.get("dateOfBirth")
                age_val = p.get("age")
                ok_age, err_age, computed_age = database.validate_passenger_category_and_age(pt, dob_val, age_val, dep_date_str)
                if not ok_age:
                    cursor.execute("ROLLBACK;")
                    return jsonify({"error": f"Passenger {idx + 1}: {err_age}", "code": "INVALID_PASSENGER_AGE"}), 400

                merged = dict(prev)
                merged.update(p)
                merged["type"] = pt
                merged["hasOwnSeat"] = has_own
                if not has_own:
                    merged["seatId"] = None
                elif merged.get("seatId") is not None:
                    try:
                        merged["seatId"] = int(merged["seatId"])
                    except (ValueError, TypeError):
                        merged["seatId"] = prev.get("seatId")
                if computed_age is not None:
                    merged["computedAge"] = computed_age
                normalized_pax.append(merged)

        if adults_count == 0:
            if normalized_pax:
                cursor.execute("ROLLBACK;")
                return jsonify({"error": "At least 1 accompanying Adult (12+ years) is required per booking.", "code": "INVALID_PASSENGERS"}), 400
            adults_count = max(1, len(seat_rows) or 1)
        if not Config.ALLOW_INFANTS_EXCEED_ADULTS and infants_count > adults_count:
            cursor.execute("ROLLBACK;")
            return jsonify({"error": "Each infant must be accompanied by an adult passenger.", "code": "INVALID_PASSENGERS"}), 400

        # Dynamically sync seat locks when an infant switches between Separate Seat and Lap Infant
        desired_seat_ids = [int(p["seatId"]) for p in normalized_pax if p.get("hasOwnSeat") and p.get("seatId") is not None]
        if normalized_pax:
            # 1) Reserve any newly requested seats (e.g. Lap Infant switching to Separate Seat)
            for new_sid in desired_seat_ids:
                if new_sid not in held_seat_set:
                    seat_exists = cursor.execute("SELECT id, column, row FROM seats WHERE id = ?", (new_sid,)).fetchone()
                    if not seat_exists:
                        cursor.execute("ROLLBACK;")
                        return jsonify({"error": f"Seat #{new_sid} does not exist.", "code": "INVALID_SEAT"}), 400
                    conflict = cursor.execute(
                        """
                        SELECT booking_reference FROM reservations
                        WHERE id_flight = ? AND id_seat = ? AND status IN ('CONFIRMED', 'PENDING_PAYMENT', 'HELD', 'LOCKED')
                        """,
                        (booking["id_flight"], new_sid),
                    ).fetchone()
                    if conflict:
                        cursor.execute("ROLLBACK;")
                        return jsonify({"error": f"Seat {seat_exists['column']}{seat_exists['row']} is no longer available.", "code": "SEAT_UNAVAILABLE"}), 409
                    now_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
                    cursor.execute(
                        """
                        INSERT INTO reservations (
                            id_flight, id_account, id_seat, nbr_luggages, weight,
                            booking_reference, status, created_at, expires_at, total_price
                        )
                        VALUES (?, ?, ?, 0, 0, ?, 'PENDING_PAYMENT', ?, ?, 0)
                        """,
                        (booking["id_flight"], user["id"], new_sid, ref, now_str, booking["expires_at"]),
                    )
                    held_seat_set.add(new_sid)
                    held_seat_ids.append(new_sid)
                    database.log_audit_event(
                        cursor,
                        event_type="INFANT_SEAT_RESERVED",
                        result="LOCKED",
                        actor_id=user["id"],
                        actor_role=user["role"],
                        airline_id=flight_airline_id,
                        flight_id=booking["id_flight"],
                        seat_codes=f"{seat_exists['column']}{seat_exists['row']}",
                        reservation_ref=ref,
                        details=f"Infant switched from Lap Infant to Separate Seat ({seat_exists['column']}{seat_exists['row']}).",
                    )

            # 2) Release previously held seats when an infant switches from Separate Seat -> Lap Infant
            needed_seats = adults_count + children_count + seated_infants_count
            if len(held_seat_ids) > needed_seats:
                desired_set = set(desired_seat_ids)
                if desired_set:
                    to_release = [sid for sid in held_seat_ids if sid not in desired_set]
                else:
                    to_release = held_seat_ids[needed_seats:]
                excess_count = len(held_seat_ids) - needed_seats
                to_release = to_release[:excess_count]
                for rel_sid in to_release:
                    cursor.execute(
                        """
                        DELETE FROM reservations
                        WHERE booking_reference = ? AND id_flight = ? AND id_seat = ?
                          AND status IN ('PENDING_PAYMENT', 'HELD', 'LOCKED')
                        """,
                        (ref, booking["id_flight"], rel_sid),
                    )
                    s_info = cursor.execute("SELECT column, row FROM seats WHERE id = ?", (rel_sid,)).fetchone()
                    sc_txt = f"{s_info['column']}{s_info['row']}" if s_info else f"#{rel_sid}"
                    database.log_audit_event(
                        cursor,
                        event_type="INFANT_SEAT_RELEASED",
                        result="AVAILABLE",
                        actor_id=user["id"],
                        actor_role=user["role"],
                        airline_id=flight_airline_id,
                        flight_id=booking["id_flight"],
                        seat_codes=sc_txt,
                        reservation_ref=ref,
                        details=f"Infant switched to Lap Infant; released seat {sc_txt} back to inventory.",
                    )
                    held_seat_set.discard(rel_sid)
                held_seat_ids = [sid for sid in held_seat_ids if sid in held_seat_set]

            # Refresh active reservations after adjustments
            seat_rows = cursor.execute(
                """
                SELECT r.id as res_id, s.id, s.column, s.row FROM reservations r
                JOIN seats s ON r.id_seat = s.id
                WHERE r.booking_reference = ? AND r.id_flight = ? AND r.status IN ('PENDING_PAYMENT', 'HELD', 'LOCKED')
                ORDER BY r.id ASC
                """,
                (ref, booking["id_flight"]),
            ).fetchall()

        needed_seats = adults_count + children_count + seated_infants_count
        if normalized_pax and len(seat_rows) != needed_seats:
            cursor.execute("ROLLBACK;")
            return jsonify({"error": f"Reserved seats ({len(seat_rows)}) do not match seated passengers ({needed_seats}).", "code": "SEAT_PAX_MISMATCH"}), 400

        has_exp_sids = any(p.get("seatId") is not None for p in normalized_pax)
        fare_breakdown = database.calculate_fare_breakdown(
            flight_ids=all_fids,
            cabin_class=booking["cabin_class"] or "Economy",
            adults=adults_count,
            children=children_count,
            infants=infants_count,
            luggage_count=nbr_luggages,
            luggage_weight=weight,
            meal_fee=meal_fee,
            insurance=insurance,
            promo_code=promo_code,
            seat_ids=desired_seat_ids if (has_exp_sids and len(desired_seat_ids) == len(seat_rows)) else [r["id"] for r in seat_rows],
            passenger_assignments=normalized_pax if has_exp_sids else None,
            seated_infants=seated_infants_count if normalized_pax else None,
        )
        pf_list = fare_breakdown.get("passengerFares") or []
        for idx, entry in enumerate(normalized_pax):
            if idx < len(pf_list):
                pf = pf_list[idx]
                entry["travelType"] = pf["travelType"]
                entry["seatId"] = pf["seatId"]
                entry["seatCode"] = pf["seatCode"]
                entry["seatClass"] = pf["seatClass"]
                entry["baseFare"] = pf["baseFare"]
                entry["fareRatePct"] = pf["fareRatePct"]
                entry["lapFeePct"] = pf["lapFeePct"]
                entry["ticketFare"] = pf["ticketFare"]
                entry["lapFee"] = pf["lapFee"]
                entry["seatSelectionFee"] = pf["seatSelectionFee"]
                entry["finalFare"] = pf["finalFare"]

        total_fare = float(fare_breakdown["totalPayable"])
        discount_amt = float(fare_breakdown.get("discount") or 0.0)
        resolved_cabin = fare_breakdown.get("cabinClass") or booking["cabin_class"]

        cursor.execute(
            """
            UPDATE bookings
            SET passenger_data = ?, nbr_luggages = ?, weight = ?, extras_data = ?,
                promo_code = ?, discount_amount = ?, fare_breakdown = ?, total_amount = ?,
                cabin_class = ?, contact_email = ?, contact_phone = ?
            WHERE booking_reference = ?
            """,
            (
                json.dumps(normalized_pax) if normalized_pax else booking["passenger_data"],
                nbr_luggages,
                weight,
                json.dumps(extras_data),
                promo_code.upper() if promo_code and discount_amt > 0 else None,
                discount_amt,
                json.dumps(fare_breakdown),
                total_fare,
                resolved_cabin,
                contact_email,
                contact_phone,
                ref,
            ),
        )
        cursor.execute("COMMIT;")
        if str(booking["status"] or "").upper() == "PENDING_PAYMENT":
            try:
                from fly.services import email_service
                email_service.trigger_payment_pending(ref)
            except Exception:
                pass
        return jsonify({
            "success": True,
            "bookingReference": ref,
            "totalAmount": total_fare,
            "discountAmount": discount_amt,
            "promoCode": promo_code.upper() if promo_code and discount_amt > 0 else None,
            "fareBreakdown": fare_breakdown,
        })
    except Exception:
        try:
            cursor.execute("ROLLBACK;")
        except Exception:
            pass
        return jsonify({"error": "Failed to update checkout details due to a server error."}), 500
    finally:
        conn.close()


@bookings_bp.route("/api/bookings/<string:booking_ref>/payment-otp", methods=["POST"])
@require_auth
def api_send_payment_otp(booking_ref):
    user = get_current_user()
    if not check_rate_limit("payment_otp", limit=10, window_seconds=300, key_suffix=f"{user['id']}:{booking_ref}") or not check_rate_limit("payment_otp_ip", limit=150, window_seconds=300):
        return jsonify({"error": "Too many OTP requests. Please wait a few minutes.", "code": "RATE_LIMITED"}), 429
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or data.get("contactEmail") or "").strip() or None
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "local").split(",")[0].strip()
    status_code, payload = otp_service.send_payment_otp(booking_ref, user, recipient_email=email, ip_address=ip)
    return jsonify(payload), status_code


@bookings_bp.route("/api/bookings/confirm", methods=["POST"])
@require_auth
def api_confirm_payment():
    user = get_current_user()
    data = request.get_json() or {}
    booking_ref = (data.get("bookingReference") or "").strip()
    payment_method = (data.get("paymentMethod") or "SIMULATED_CARD").strip()
    transaction_ref = data.get("transactionRef")
    idempotency_key = (data.get("idempotencyKey") or request.headers.get("Idempotency-Key") or "").strip()
    scenario = (data.get("scenario") or "SIMULATE_SUCCESS").strip().upper()
    otp_code = (data.get("otpCode") or data.get("otp") or "").strip()

    if not booking_ref:
        return jsonify({"error": "bookingReference is required."}), 400

    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "local").split(",")[0].strip()
    success, msg, code, result_data = database.confirm_payment_atomic(
        booking_ref=booking_ref,
        account_id=user["id"],
        payment_method=payment_method,
        transaction_ref=transaction_ref,
        idempotency_key=idempotency_key or None,
        scenario=scenario,
        issuance_scenario=data.get("issuanceScenario") or "ISSUED_IMMEDIATELY",
        ip_address=ip,
        otp_code=otp_code or None,
        accept_price_change=bool(data.get("acceptPriceChange") or data.get("confirmPriceChange")),
    )

    if not success:
        status_code = (
            410 if code in ("RESERVATION_EXPIRED", "PAYMENT_TIMEOUT", "OTP_EXPIRED") else
            (403 if code == "FORBIDDEN" else
            (429 if code == "OTP_LOCKED" else
            (409 if code in ("CONFLICT", "DUPLICATE_PAYMENT_ATTEMPT", "FARE_CHANGED", "SEAT_UNAVAILABLE") else 400)))
        )
        return jsonify({"error": msg, "code": code, "details": result_data}), status_code

    return jsonify({"success": True, "status": "CONFIRMED", "message": msg, **result_data})


@bookings_bp.route("/api/reservations/ticket/<string:ticket_id>", methods=["GET"])
@require_auth
def api_get_ticket(ticket_id):
    user = get_current_user()
    req_tid = request.args.get("ticketId")
    ticket = database.get_ticket_data(ticket_id.strip(), ticket_id=int(req_tid) if req_tid and req_tid.isdigit() else None)
    if not ticket:
        return jsonify({"error": "Ticket not found."}), 404

    allowed, err_msg = verify_booking_access(ticket, user)
    if not allowed:
        return jsonify({"error": err_msg, "code": "FORBIDDEN"}), 403

    # Fetch notification outbox records for this ticket
    conn = database.get_db()
    notifs = [
        dict(n)
        for n in conn.execute(
            "SELECT subject, body_summary, status, created_at FROM notification_outbox WHERE booking_reference = ? ORDER BY id DESC LIMIT 10",
            (ticket["bookingReference"],),
        ).fetchall()
    ]
    conn.close()
    ticket["notifications"] = notifs
    ticket["qrVerifyBaseUrl"] = Config.get_qr_verify_base_url()
    return jsonify(ticket)


@bookings_bp.route("/api/tickets/<string:pnr_or_ref>/qr.png", methods=["GET"])
def api_download_ticket_qr_png(pnr_or_ref):
    user = get_current_user()
    vtoken = (request.args.get("vtoken") or "").strip()
    req_tid = request.args.get("ticketId")
    ticket = database.get_ticket_data(pnr_or_ref.strip(), ticket_id=int(req_tid) if req_tid and req_tid.isdigit() else None)
    if not ticket:
        return jsonify({"error": "Ticket not found."}), 404

    if vtoken and ticket.get("verificationToken") == vtoken:
        pass
    elif user:
        allowed, err_msg = verify_booking_access(ticket, user)
        if not allowed:
            return jsonify({"error": err_msg}), 403
    else:
        return jsonify({"error": "Authentication or valid verification token required."}), 401

    if not ticket.get("verifyUrl"):
        return jsonify({"error": f"QR unavailable: ticket is in {ticket.get('issuanceState')} state."}), 409

    png_bytes = qr_service.generate_qr_png_bytes(ticket["verifyUrl"], target_px=380)
    return Response(
        png_bytes,
        mimetype="image/png",
        headers={"Cache-Control": "no-store"},
    )


@bookings_bp.route("/api/tickets/<string:pnr_or_ref>/pdf", methods=["GET"])
def api_download_ticket_pdf(pnr_or_ref):
    user = get_current_user()
    vtoken = (request.args.get("vtoken") or "").strip()
    req_tid = request.args.get("ticketId")
    ticket = database.get_ticket_data(pnr_or_ref.strip(), ticket_id=int(req_tid) if req_tid and req_tid.isdigit() else None)
    if not ticket:
        return jsonify({"error": "Ticket not found."}), 404

    if vtoken and ticket.get("verificationToken") == vtoken:
        pass
    elif user:
        allowed, err_msg = verify_booking_access(ticket, user)
        if not allowed:
            return jsonify({"error": err_msg}), 403
    else:
        return jsonify({"error": "Authentication or valid verification token required."}), 401

    download_all = str(request.args.get("all") or "").lower() in ("1", "true", "yes")
    if download_all and not vtoken:
        pdf_bytes = build_all_tickets_pdf(ticket)
        suffix = ticket.get("pnrCode") or ticket["bookingReference"]
        filename = f"FLY-AllTickets-{suffix}.pdf"
    else:
        pdf_bytes = build_ticket_pdf(ticket, verify_url=ticket.get("verifyUrl"))
        suffix = ticket.get("ticketNumber") or ticket.get("pnrCode") or ticket["bookingReference"]
        filename = f"FLY-ETicket-{suffix}.pdf"
    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@bookings_bp.route("/api/tickets/verify/<string:token>", methods=["GET"])
def api_verify_ticket_token(token):
    if not check_rate_limit("qr_verify", limit=Config.QR_VERIFY_RATE_LIMIT, window_seconds=Config.QR_VERIFY_RATE_WINDOW):
        return jsonify({
            "valid": False,
            "verdict": "RATE_LIMITED",
            "headline": "TOO MANY REQUESTS",
            "error": "Too many verification attempts from this device. Please wait a minute and retry.",
        }), 429

    actor = get_current_user()
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "local").split(",")[0].strip()
    ua = request.headers.get("User-Agent", "")
    source = (request.args.get("source") or "PUBLIC_MOBILE").strip().upper()
    device_ref = request.args.get("device")

    status_code, payload = qr_service.verify_ticket_token(
        raw_token=token,
        scan_source=source if source in ("PUBLIC_MOBILE", "WEB_VERIFY", "API") else "PUBLIC_MOBILE",
        actor_user=actor,
        ip_address=ip,
        user_agent=ua,
        device_ref=device_ref,
    )
    resp = jsonify(payload)
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp, status_code


@bookings_bp.route("/api/staff/tickets/lookup", methods=["GET"])
@require_roles("AIRLINE_ADMIN", "SYSTEM_ADMIN", "SUPER_ADMIN")
def api_staff_lookup_ticket():
    staff = get_current_user()
    query = (request.args.get("q") or request.args.get("ticketId") or request.args.get("bookingReference") or "").strip()
    status_code, payload = qr_service.staff_lookup_ticket(query, staff)
    return jsonify(payload), status_code


@bookings_bp.route("/api/staff/tickets/verify/<string:token>/checkin", methods=["POST"])
@require_roles("AIRLINE_ADMIN", "SYSTEM_ADMIN", "SUPER_ADMIN")
def api_staff_checkin_ticket(token):
    staff = get_current_user()
    data = request.get_json(silent=True) or {}
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "local").split(",")[0].strip()
    status_code, payload = qr_service.staff_checkin_ticket(
        raw_token=token,
        staff_user=staff,
        ip_address=ip,
        device_ref=data.get("deviceRef"),
    )
    return jsonify(payload), status_code


@bookings_bp.route("/api/staff/tickets/verify/<string:token>/void", methods=["POST"])
@require_roles("AIRLINE_ADMIN", "SYSTEM_ADMIN", "SUPER_ADMIN")
def api_staff_void_ticket(token):
    staff = get_current_user()
    data = request.get_json(silent=True) or {}
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "local").split(",")[0].strip()
    status_code, payload = qr_service.staff_void_ticket(
        raw_token=token,
        staff_user=staff,
        reason=data.get("reason") or "Voided by authorized staff",
        ip_address=ip,
    )
    return jsonify(payload), status_code


@bookings_bp.route("/api/tickets/<string:booking_ref>/issue-deferred", methods=["POST"])
@require_roles("AIRLINE_ADMIN", "SYSTEM_ADMIN", "SUPER_ADMIN")
def api_issue_deferred_tickets(booking_ref):
    staff = get_current_user()
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "local").split(",")[0].strip()
    ok, msg, code, tk = database.issue_deferred_tickets_atomic(booking_ref.strip(), actor_id=staff["id"], ip_address=ip)
    if not ok:
        return jsonify({"error": msg, "code": code}), 409 if code in ("PAYMENT_REQUIRED", "INVALID_STATE") else 404
    try:
        from fly.services import email_service
        email_service.trigger_booking_confirmation_and_eticket(booking_ref.strip())
    except Exception:
        pass
    return jsonify({"success": True, "message": msg, "ticket": tk})


@bookings_bp.route("/api/tickets/<string:booking_ref>/scan-history", methods=["GET"])
@require_auth
def api_ticket_scan_history(booking_ref):
    user = get_current_user()
    ticket = database.get_ticket_data(booking_ref.strip())
    if not ticket:
        return jsonify({"error": "Ticket not found."}), 404
    allowed, err_msg = verify_booking_access(ticket, user)
    if not allowed:
        return jsonify({"error": err_msg}), 403

    conn = database.get_db()
    rows = [
        dict(r)
        for r in conn.execute(
            """
            SELECT sl.id, t.ticket_number, sl.scan_result, sl.scan_source, sl.checkin_event,
                   sl.device_ref, sl.scanned_at
            FROM ticket_scan_logs sl
            JOIN tickets t ON sl.ticket_id = t.id
            WHERE t.booking_reference = ?
            ORDER BY sl.id DESC LIMIT 50
            """,
            (ticket["bookingReference"],),
        ).fetchall()
    ]
    conn.close()
    return jsonify({"bookingReference": ticket["bookingReference"], "scans": rows})


