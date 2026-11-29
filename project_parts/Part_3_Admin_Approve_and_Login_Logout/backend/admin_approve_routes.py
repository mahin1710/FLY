"""
PART 3: Admin Approval, Refund Settlement, RBAC & Email Operations Routes
Source: fly/routes/admin.py
"""

import secrets
from datetime import datetime
from flask import Blueprint, request, jsonify
import database
from fly.middleware.auth import get_current_user, require_roles
from fly.services import cancellation_refund_service, cancellation_approval_service

def _resolve_airline_scope(user):
    """
    Returns (allowed_airline_id, error_response).
    For AIRLINE_ADMIN: strictly bound to user['airlineId']; client airlineId override rejected with 403.
    For SYSTEM_ADMIN / SUPER_ADMIN: None (global) or validated query airlineId.
    """
    role = (user.get("role") or "").upper()
    req_airline = request.args.get("airlineId")
    if role == "AIRLINE_ADMIN":
        if req_airline and str(req_airline).isdigit() and int(req_airline) != int(user.get("airlineId") or -1):
            return None, (jsonify({"error": "Forbidden: Airline admin cannot access another airline's records.", "code": "FORBIDDEN"}), 403)
        return int(user["airlineId"]), None
    if req_airline and str(req_airline).isdigit():
        return int(req_airline), None
    return None, None


@admin_bp.route("/api/admin/dashboard", methods=["GET"])
@admin_bp.route("/api/airline/stats", methods=["GET"])
@require_roles("AIRLINE_ADMIN", "SYSTEM_ADMIN", "SUPER_ADMIN")
def api_admin_dashboard():
    database.cleanup_expired_holds()
    user = get_current_user()
    airline_scope, err = _resolve_airline_scope(user)
    if err:
        return err

    conn = database.get_db()
    cursor = conn.cursor()

    flight_where = "COALESCE(f.is_active, 1) = 1" + (" AND f.id_airline = ?" if airline_scope else "")
    f_params = (airline_scope,) if airline_scope else ()

    total_flights = cursor.execute(f"SELECT COUNT(*) FROM flights f WHERE {flight_where}", f_params).fetchone()[0]

    b_row = cursor.execute(
        f"""
        SELECT COUNT(*) as totalBookings,
               SUM(CASE WHEN b.status = 'CONFIRMED' THEN 1 ELSE 0 END) as confirmedBookings,
               SUM(CASE WHEN b.status = 'CANCELLED' OR b.status = 'REFUNDED' THEN 1 ELSE 0 END) as cancelledBookings,
               SUM(CASE WHEN b.status = 'PENDING_PAYMENT' THEN 1 ELSE 0 END) as activeLocks,
               COALESCE(SUM(CASE WHEN b.status = 'CONFIRMED' THEN b.total_amount ELSE 0 END), 0) as totalRevenue
        FROM bookings b
        JOIN flights f ON b.id_flight = f.id
        WHERE 1=1 {"AND f.id_airline = ?" if airline_scope else ""}
        """,
        f_params,
    ).fetchone()

    seat_booked_row = cursor.execute(
        f"""
        SELECT COUNT(*) as occupiedSeats
        FROM reservations r
        JOIN flights f ON r.id_flight = f.id
        WHERE r.status IN ('CONFIRMED', 'PENDING_PAYMENT', 'HELD', 'LOCKED')
          {"AND f.id_airline = ?" if airline_scope else ""}
        """,
        f_params,
    ).fetchone()

    total_capacity = max(1, total_flights * 120)
    occupancy_pct = round((float(seat_booked_row["occupiedSeats"] or 0) / total_capacity) * 100.0, 2)

    recent_flights = [
        dict(r)
        for r in cursor.execute(
            f"""
            SELECT f.id, COALESCE(f.flight_number, al.IATA || '-' || (100 + (f.id % 900))) as flightNumber,
                   f.dep_datetime, f.arr_datetime, f.status, f.economy_price,
                   al.name as airlineName, al.IATA as airlineIATA,
                   da.IATA as depIATA, aa.IATA as arrIATA,
                   (SELECT COUNT(*) FROM reservations r WHERE r.id_flight = f.id AND r.status = 'CONFIRMED') as bookedSeats
            FROM flights f
            JOIN airLines al ON f.id_airline = al.id
            JOIN airports da ON f.dep_airport = da.id
            JOIN airports aa ON f.arr_airport = aa.id
            WHERE {flight_where}
            ORDER BY f.dep_datetime DESC
            LIMIT 8
            """,
            f_params,
        ).fetchall()
    ]
    conn.close()

    return jsonify(
        {
            "airlineId": airline_scope,
            "role": user["role"],
            "totalFlights": total_flights,
            "totalBookings": int(b_row["totalBookings"] or 0),
            "confirmedBookings": int(b_row["confirmedBookings"] or 0),
            "cancelledBookings": int(b_row["cancelledBookings"] or 0),
            "activeLocks": int(b_row["activeLocks"] or 0),
            "totalRevenue": float(b_row["totalRevenue"] or 0),
            "seatOccupancyPct": occupancy_pct,
            "occupiedSeats": int(seat_booked_row["occupiedSeats"] or 0),
            "recentFlights": recent_flights,
        }
    )


@admin_bp.route("/api/airline/flights", methods=["GET", "POST"])
@require_roles("AIRLINE_ADMIN", "SYSTEM_ADMIN", "SUPER_ADMIN")
def api_airline_flights():
    database.cleanup_expired_holds()
    user = get_current_user()
    airline_scope, err = _resolve_airline_scope(user)
    if err:
        return err

    conn = database.get_db()
    cursor = conn.cursor()

    if request.method == "GET":
        where = "COALESCE(f.is_active, 1) = 1" + (" AND f.id_airline = ?" if airline_scope else "")
        params = (airline_scope,) if airline_scope else ()
        rows = cursor.execute(
            f"""
            SELECT f.*, al.name as airlineName, al.IATA as airlineIATA,
                   da.city as depCity, da.IATA as depIATA, aa.city as arrCity, aa.IATA as arrIATA,
                   (SELECT COUNT(*) FROM reservations r WHERE r.id_flight = f.id AND r.status = 'CONFIRMED') as bookedCount,
                   (SELECT COUNT(*) FROM reservations r WHERE r.id_flight = f.id AND r.status IN ('PENDING_PAYMENT','HELD','LOCKED')) as lockedCount
            FROM flights f
            JOIN airLines al ON f.id_airline = al.id
            JOIN airports da ON f.dep_airport = da.id
            JOIN airports aa ON f.arr_airport = aa.id
            WHERE {where}
            ORDER BY f.dep_datetime DESC
            LIMIT 100
            """,
            params,
        ).fetchall()
        conn.close()
        return jsonify([dict(r) for r in rows])

    # POST -> Create new flight strictly inside authorized airline
    data = request.get_json() or {}
    target_airline = airline_scope if airline_scope else data.get("airlineId")
    if not target_airline:
        conn.close()
        return jsonify({"error": "airlineId is required."}), 400
    if airline_scope and data.get("airlineId") and int(data.get("airlineId")) != airline_scope:
        conn.close()
        return jsonify({"error": "Forbidden: Cannot create flight for another airline."}), 403

    dep_iata = (data.get("depIATA") or "").strip().upper()
    arr_iata = (data.get("arrIATA") or "").strip().upper()
    dep_dt = (data.get("depDateTime") or "").strip().replace("T", " ")
    arr_dt = (data.get("arrDateTime") or "").strip().replace("T", " ")
    flight_num = (data.get("flightNumber") or "").strip().upper()
    aircraft = (data.get("aircraftModel") or "Boeing 737-800").strip()
    try:
        econ = float(data.get("economyPrice") or 0)
        bus = float(data.get("businessPrice") or round(econ * 2.1))
        first = float(data.get("firstPrice") or round(econ * 3.2))
    except (ValueError, TypeError):
        conn.close()
        return jsonify({"error": "Invalid numeric fare amount."}), 400

    if not dep_iata or not arr_iata or dep_iata == arr_iata:
        conn.close()
        return jsonify({"error": "Distinct departure and arrival IATA codes are required."}), 400
    if not dep_dt or not arr_dt or econ <= 0 or bus < 0 or first < 0:
        conn.close()
        return jsonify({"error": "Valid departure/arrival times and positive economy price required."}), 400
    dep_parsed = database.parse_dt_utc(dep_dt)
    arr_parsed = database.parse_dt_utc(arr_dt)
    if not dep_parsed or not arr_parsed or arr_parsed <= dep_parsed:
        conn.close()
        return jsonify({"error": "Arrival timestamp must be strictly after departure timestamp."}), 400
    dep_dt = dep_parsed.strftime("%Y-%m-%d %H:%M")
    arr_dt = arr_parsed.strftime("%Y-%m-%d %H:%M")

    dep_ap = cursor.execute("SELECT id FROM airports WHERE UPPER(IATA) = ?", (dep_iata,)).fetchone()
    arr_ap = cursor.execute("SELECT id FROM airports WHERE UPPER(IATA) = ?", (arr_iata,)).fetchone()
    if not dep_ap or not arr_ap:
        conn.close()
        return jsonify({"error": "Unknown departure or arrival IATA code."}), 400

    al_row = cursor.execute("SELECT IATA FROM airLines WHERE id = ?", (int(target_airline),)).fetchone()
    if not flight_num and al_row:
        flight_num = f"{al_row['IATA']}-{int(datetime.utcnow().timestamp()) % 900 + 100}"

    conflict = cursor.execute(
        """
        SELECT id FROM flights
        WHERE id_airline = ? AND UPPER(COALESCE(flight_number, '')) = UPPER(?)
          AND dep_datetime = ? AND COALESCE(is_active, 1) = 1
        """,
        (int(target_airline), flight_num, dep_dt),
    ).fetchone()
    if conflict:
        conn.close()
        return jsonify({"error": f"Schedule conflict: Flight {flight_num} already departs at {dep_dt}.", "code": "SCHEDULE_CONFLICT"}), 409

    cursor.execute(
        """
        INSERT INTO flights (
            id_airline, flight_number, dep_airport, arr_airport,
            dep_datetime, arr_datetime, aircraft_model, stops, status,
            first_price, business_price, economy_price, luggage_price, weight_price, is_active
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'SCHEDULED', ?, ?, ?, 350.0, 120.0, 1)
        """,
        (int(target_airline), flight_num, dep_ap["id"], arr_ap["id"], dep_dt, arr_dt, aircraft, int(data.get("stops") or 0), first, bus, econ),
    )
    new_fid = cursor.lastrowid
    database.log_audit_event(
        cursor,
        event_type="ADMIN_FLIGHT_CREATED",
        result="SUCCESS",
        actor_id=user["id"],
        actor_role=user["role"],
        airline_id=int(target_airline),
        flight_id=new_fid,
        details=f"Scheduled {flight_num} ({dep_iata}->{arr_iata}) at {dep_dt}",
    )
    conn.commit()
    conn.close()
    return jsonify({"success": True, "flightId": new_fid, "flightNumber": flight_num}), 201


@admin_bp.route("/api/airline/flights/<int:flight_id>", methods=["PUT", "DELETE"])
@require_roles("AIRLINE_ADMIN", "SYSTEM_ADMIN", "SUPER_ADMIN")
def api_airline_flight_mutate(flight_id):
    user = get_current_user()
    airline_scope, err = _resolve_airline_scope(user)
    if err:
        return err

    conn = database.get_db()
    cursor = conn.cursor()
    flight = cursor.execute("SELECT * FROM flights WHERE id = ?", (flight_id,)).fetchone()
    if not flight:
        conn.close()
        return jsonify({"error": "Flight not found."}), 404
    if airline_scope and flight["id_airline"] != airline_scope:
        conn.close()
        return jsonify({"error": "Forbidden: Cannot modify another airline's flight."}), 403

    if request.method == "DELETE":
        confirmed = cursor.execute(
            "SELECT COUNT(*) FROM reservations WHERE id_flight = ? AND status = 'CONFIRMED'",
            (flight_id,),
        ).fetchone()[0]
        if confirmed > 0:
            conn.close()
            return jsonify({"error": f"Cannot delete flight with {confirmed} confirmed seat reservation(s). Cancel flight status instead."}), 409
        cursor.execute("UPDATE flights SET is_active = 0, status = 'CANCELLED' WHERE id = ?", (flight_id,))
        database.log_audit_event(
            cursor,
            event_type="ADMIN_FLIGHT_DEACTIVATED",
            result="SUCCESS",
            actor_id=user["id"],
            actor_role=user["role"],
            airline_id=flight["id_airline"],
            flight_id=flight_id,
            details=f"Deactivated flight #{flight_id}",
        )
        conn.commit()
        conn.close()
        return jsonify({"success": True, "message": "Flight deactivated."})

    data = request.get_json() or {}
    updates = []
    params = []
    new_dep = (str(data.get("depDateTime") or flight["dep_datetime"]).strip().replace("T", " "))
    new_arr = (str(data.get("arrDateTime") or flight["arr_datetime"]).strip().replace("T", " "))
    dep_p = database.parse_dt_utc(new_dep)
    arr_p = database.parse_dt_utc(new_arr)
    if ("depDateTime" in data or "arrDateTime" in data) and (not dep_p or not arr_p or arr_p <= dep_p):
        conn.close()
        return jsonify({"error": "Arrival timestamp must be strictly after departure timestamp."}), 400

    confirmed_cnt = cursor.execute(
        "SELECT COUNT(*) FROM reservations WHERE id_flight = ? AND status = 'CONFIRMED'",
        (flight_id,),
    ).fetchone()[0]
    new_status = str(data.get("status") or "").upper()
    if confirmed_cnt > 0 and not data.get("force"):
        if new_status == "CANCELLED" or ("depDateTime" in data and new_dep != flight["dep_datetime"]):
            conn.close()
            return jsonify({
                "error": f"Flight has {confirmed_cnt} confirmed seat reservation(s). Confirm explicit disruption force override or process refunds first.",
                "code": "CONFIRMED_BOOKINGS_EXIST",
            }), 409

    for body_k, col in [
        ("status", "status"),
        ("depDateTime", "dep_datetime"),
        ("arrDateTime", "arr_datetime"),
        ("economyPrice", "economy_price"),
        ("businessPrice", "business_price"),
        ("firstPrice", "first_price"),
        ("aircraftModel", "aircraft_model"),
    ]:
        if body_k in data and data[body_k] is not None and str(data[body_k]).strip() != "":
            val = data[body_k]
            if body_k == "depDateTime":
                val = dep_p.strftime("%Y-%m-%d %H:%M")
            elif body_k == "arrDateTime":
                val = arr_p.strftime("%Y-%m-%d %H:%M")
            elif body_k == "economyPrice" and float(val) <= 0:
                conn.close()
                return jsonify({"error": "Economy price must be greater than zero."}), 400
            elif body_k in ("businessPrice", "firstPrice") and float(val) < 0:
                conn.close()
                return jsonify({"error": "Fare prices cannot be negative."}), 400
            elif body_k == "status":
                val = str(val).upper()
                if val not in ("SCHEDULED", "ON_TIME", "DELAYED", "CANCELLED", "COMPLETED"):
                    conn.close()
                    return jsonify({"error": "Invalid flight status."}), 400
            updates.append(f"{col} = ?")
            params.append(val)

    if not updates:
        conn.close()
        return jsonify({"error": "No valid update fields supplied."}), 400

    old_dep = flight["dep_datetime"]
    old_arr = flight["arr_datetime"]
    old_status = flight["status"] or "SCHEDULED"

    cursor.execute(f"UPDATE flights SET {', '.join(updates)} WHERE id = ?", params + [flight_id])
    database.log_audit_event(
        cursor,
        event_type="ADMIN_FLIGHT_UPDATED",
        result="SUCCESS",
        actor_id=user["id"],
        actor_role=user["role"],
        airline_id=flight["id_airline"],
        flight_id=flight_id,
        details=f"Updated flight #{flight_id}: {', '.join(updates)}",
    )
    conn.commit()
    updated_flight = cursor.execute("SELECT dep_datetime, arr_datetime, status FROM flights WHERE id = ?", (flight_id,)).fetchone()
    conn.close()

    if updated_flight:
        try:
            from fly.services import email_service
            email_service.trigger_flight_schedule_change(
                flight_id=flight_id,
                old_dep=old_dep,
                old_arr=old_arr,
                old_status=old_status,
                new_dep=updated_flight["dep_datetime"],
                new_arr=updated_flight["arr_datetime"],
                new_status=updated_flight["status"] or "SCHEDULED",
            )
        except Exception:
            pass

    return jsonify({"success": True, "message": "Flight updated."})


@admin_bp.route("/api/admin/all-bookings", methods=["GET"])
@require_roles("AIRLINE_ADMIN", "SYSTEM_ADMIN", "SUPER_ADMIN")
def api_admin_all_bookings():
    database.cleanup_expired_holds()
    user = get_current_user()
    airline_scope, err = _resolve_airline_scope(user)
    if err:
        return err

    q = (request.args.get("q") or "").strip()
    where = ["1=1"]
    params = []
    if airline_scope:
        where.append("f.id_airline = ?")
        params.append(airline_scope)
    if q:
        kw = f"%{q}%"
        where.append("(b.booking_reference LIKE ? OR b.pnr_code LIKE ? OR a.username LIKE ? OR a.emailAddress LIKE ?)")
        params.extend([kw, kw, kw, kw])

    conn = database.get_db()
    rows = [
        dict(r)
        for r in conn.execute(
            f"""
            SELECT b.id as bookingId, b.booking_reference as bookingReference, b.pnr_code as pnrCode,
                   b.status, b.total_amount, b.cabin_class, b.created_at, b.paid_at, b.refund_status, b.refund_amount,
                   a.username, a.emailAddress, a.display_name,
                   f.id as flightId, COALESCE(f.flight_number, al.IATA || '-' || (100 + (f.id % 900))) as flightNumber,
                   f.dep_datetime, f.arr_datetime, f.id_airline,
                   al.name as airlineName, al.IATA as airlineIATA,
                   da.city as depCity, da.IATA as depIATA, aa.city as arrCity, aa.IATA as arrIATA
            FROM bookings b
            JOIN accounts a ON b.id_account = a.id
            JOIN flights f ON b.id_flight = f.id
            JOIN airLines al ON f.id_airline = al.id
            JOIN airports da ON f.dep_airport = da.id
            JOIN airports aa ON f.arr_airport = aa.id
            WHERE {' AND '.join(where)}
            ORDER BY b.created_at DESC
            LIMIT 100
            """,
            params,
        ).fetchall()
    ]
    conn.close()
    return jsonify({"airlineId": airline_scope, "bookings": rows})


@admin_bp.route("/api/admin/audit-logs", methods=["GET"])
@require_roles("AIRLINE_ADMIN", "SYSTEM_ADMIN", "SUPER_ADMIN")
def api_admin_audit_logs():
    user = get_current_user()
    airline_scope, err = _resolve_airline_scope(user)
    if err:
        return err

    conn = database.get_db()
    where = "WHERE id_airline = ?" if airline_scope else ""
    params = (airline_scope,) if airline_scope else ()
    rows = [
        dict(r)
        for r in conn.execute(
            f"SELECT * FROM audit_logs {where} ORDER BY id DESC LIMIT 150",
            params,
        ).fetchall()
    ]
    conn.close()
    return jsonify({"logs": rows})


@admin_bp.route("/api/admin/refunds", methods=["GET"])
@admin_bp.route("/api/admin/refunds/<int:req_id>/decision", methods=["POST"])
@require_roles("AIRLINE_ADMIN", "SYSTEM_ADMIN", "SUPER_ADMIN")
def api_admin_refunds(req_id=None):
    user = get_current_user()
    airline_scope, err = _resolve_airline_scope(user)
    if err:
        return err

    conn = database.get_db()
    cursor = conn.cursor()

    if request.method == "GET":
        where = "WHERE rr.id_airline = ?" if airline_scope else ""
        params = (airline_scope,) if airline_scope else ()
        rows = [
            dict(r)
            for r in cursor.execute(
                f"""
                SELECT rr.*, a.username, b.pnr_code, al.IATA as airlineIATA
                FROM refund_requests rr
                JOIN accounts a ON rr.id_account = a.id
                JOIN bookings b ON rr.booking_reference = b.booking_reference
                JOIN airLines al ON rr.id_airline = al.id
                {where}
                ORDER BY rr.id DESC LIMIT 100
                """,
                params,
            ).fetchall()
        ]
        conn.close()
        return jsonify({"refunds": rows})

    row = cursor.execute("SELECT * FROM refund_requests WHERE id = ?", (req_id,)).fetchone()
    if not row:
        conn.close()
        return jsonify({"error": "Refund request not found."}), 404
    if airline_scope and row["id_airline"] != airline_scope:
        conn.close()
        return jsonify({"error": "Forbidden: Cannot process refund for another airline."}), 403

    data = request.get_json() or {}
    decision = (data.get("decision") or "APPROVED").strip().upper()
    note = (data.get("note") or "Processed by airline admin").strip()
    now_iso = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")

    if decision not in ("APPROVED", "REJECTED"):
        conn.close()
        return jsonify({"error": "Decision must be APPROVED or REJECTED."}), 400

    approved_amt = float(row["requested_amount"]) if decision == "APPROVED" else 0.0
    cursor.execute(
        "UPDATE refund_requests SET status = ?, approved_amount = ?, reviewed_by = ?, review_note = ?, updated_at = ? WHERE id = ?",
        (decision, approved_amt, user["id"], note, now_iso, req_id),
    )
    if decision == "APPROVED":
        cursor.execute(
            "UPDATE bookings SET status = 'REFUNDED', refund_status = 'APPROVED', refund_amount = ? WHERE booking_reference = ?",
            (approved_amt, row["booking_reference"]),
        )
        cursor.execute("UPDATE reservations SET status = 'CANCELLED' WHERE booking_reference = ?", (row["booking_reference"],))
        cursor.execute("UPDATE tickets SET status = 'REFUNDED' WHERE booking_reference = ?", (row["booking_reference"],))

    database.log_audit_event(
        cursor,
        event_type=f"ADMIN_REFUND_{decision}",
        result=decision,
        actor_id=user["id"],
        actor_role=user["role"],
        airline_id=row["id_airline"],
        reservation_ref=row["booking_reference"],
        details=note,
    )
    conn.commit()
    conn.close()
    return jsonify({"success": True, "decision": decision})


@admin_bp.route("/api/admin/refunds/dashboard", methods=["GET"])
@require_roles("AIRLINE_ADMIN", "SYSTEM_ADMIN", "SUPER_ADMIN")
def api_admin_refunds_dashboard():
    user = get_current_user()
    airline_scope, err = _resolve_airline_scope(user)
    if err:
        return err

    conn = database.get_db()
    cursor = conn.cursor()
    where = "WHERE id_airline = ?" if airline_scope else ""
    params = (airline_scope,) if airline_scope else ()

    summary = cursor.execute(
        f"""
        SELECT COUNT(*) as totalRequests,
               SUM(CASE WHEN status IN ('SUBMITTED_TO_SUPPLIER', 'SUPPLIER_APPROVED') THEN 1 ELSE 0 END) as pendingSupplierRefunds,
               SUM(CASE WHEN status IN ('GATEWAY_REFUND_PENDING', 'GATEWAY_PROCESSING') THEN 1 ELSE 0 END) as pendingGatewayRefunds,
               SUM(CASE WHEN status IN ('APPROVAL_PENDING', 'SUPPLIER_APPROVED') THEN 1 ELSE 0 END) as approvedOrPendingApproval,
               SUM(CASE WHEN status = 'REFUNDED' THEN 1 ELSE 0 END) as completedRefunds,
               SUM(CASE WHEN status = 'FAILED' THEN 1 ELSE 0 END) as failedRefunds,
               SUM(CASE WHEN status = 'RECONCILIATION_REQUIRED' THEN 1 ELSE 0 END) as reconciliationRequired,
               COALESCE(SUM(approved_amount_minor), 0) as totalApprovedMinor,
               COALESCE(SUM(settled_amount_minor), 0) as totalSettledMinor
        FROM refunds {where}
        """,
        params,
    ).fetchone()

    by_method = [
        {
            "paymentMethod": r["payment_method"],
            "count": r["cnt"],
            "approvedAmountBDT": cancellation_refund_service.from_minor(r["approved_minor"]),
            "settledAmountBDT": cancellation_refund_service.from_minor(r["settled_minor"]),
        }
        for r in cursor.execute(
            f"""
            SELECT payment_method, COUNT(*) as cnt,
                   COALESCE(SUM(approved_amount_minor), 0) as approved_minor,
                   COALESCE(SUM(settled_amount_minor), 0) as settled_minor
            FROM refunds {where}
            GROUP BY payment_method
            ORDER BY approved_minor DESC
            """,
            params,
        ).fetchall()
    ]
    conn.close()
    return jsonify({
        "airlineId": airline_scope,
        "totalRequests": int(summary["totalRequests"] or 0),
        "pendingSupplierRefunds": int(summary["pendingSupplierRefunds"] or 0),
        "pendingGatewayRefunds": int(summary["pendingGatewayRefunds"] or 0),
        "approvedRefunds": int(summary["approvedOrPendingApproval"] or 0),
        "completedRefunds": int(summary["completedRefunds"] or 0),
        "failedRefunds": int(summary["failedRefunds"] or 0),
        "reconciliationRequired": int(summary["reconciliationRequired"] or 0),
        "totalApprovedBDT": cancellation_refund_service.from_minor(summary["totalApprovedMinor"] or 0),
        "totalSettledBDT": cancellation_refund_service.from_minor(summary["totalSettledMinor"] or 0),
        "byPaymentMethod": by_method,
    })


@admin_bp.route("/api/admin/refunds/list", methods=["GET"])
@require_roles("AIRLINE_ADMIN", "SYSTEM_ADMIN", "SUPER_ADMIN")
def api_admin_refunds_list():
    user = get_current_user()
    airline_scope, err = _resolve_airline_scope(user)
    if err:
        return err

    q = (request.args.get("q") or "").strip()
    status_f = (request.args.get("status") or "").strip().upper()
    method_f = (request.args.get("paymentMethod") or "").strip().upper()
    ctype_f = (request.args.get("cancellationType") or "").strip().upper()
    from_date = (request.args.get("fromDate") or "").strip()
    to_date = (request.args.get("toDate") or "").strip()
    travel_date = (request.args.get("travelDate") or "").strip()

    where = ["1=1"]
    params = []
    if airline_scope:
        where.append("r.id_airline = ?")
        params.append(airline_scope)
    if status_f:
        where.append("UPPER(r.status) = ?")
        params.append(status_f)
    if method_f:
        where.append("UPPER(r.payment_method) LIKE ?")
        params.append(f"%{method_f}%")
    if ctype_f:
        where.append("UPPER(r.cancellation_type) = ?")
        params.append(ctype_f)
    if from_date:
        where.append("substr(r.created_at, 1, 10) >= ?")
        params.append(from_date[:10])
    if to_date:
        where.append("substr(r.created_at, 1, 10) <= ?")
        params.append(to_date[:10])
    if travel_date:
        where.append("substr(f.dep_datetime, 1, 10) = ?")
        params.append(travel_date[:10])
    if q:
        like = f"%{q}%"
        where.append(
            "("
            "r.refund_ref LIKE ? OR r.booking_reference LIKE ? OR COALESCE(b.pnr_code, '') LIKE ? "
            "OR COALESCE(r.original_payment_ref, '') LIKE ? OR COALESCE(r.provider_ref, '') LIKE ? "
            "OR COALESCE(a.emailAddress, '') LIKE ? OR COALESCE(a.username, '') LIKE ? "
            "OR EXISTS (SELECT 1 FROM tickets t WHERE t.booking_reference = r.booking_reference AND (t.ticket_number LIKE ? OR t.passenger_name LIKE ?))"
            ")"
        )
        params.extend([like] * 9)

    conn = database.get_db()
    rows = [
        dict(row)
        for row in conn.execute(
            f"""
            SELECT r.*, b.pnr_code, b.total_amount as originalBookingAmount, b.fare_family,
                   a.username, a.emailAddress, a.display_name,
                   al.name as airlineName, al.IATA as airlineIATA,
                   f.flight_number, f.dep_datetime,
                   da.IATA as depIATA, aa.IATA as arrIATA,
                   c.cancellation_ref, c.status as cancellation_status,
                   (SELECT GROUP_CONCAT(t.ticket_number, ', ') FROM tickets t WHERE t.booking_reference = r.booking_reference) as ticketNumbers,
                   (SELECT GROUP_CONCAT(t.passenger_name, ', ') FROM tickets t WHERE t.booking_reference = r.booking_reference) as passengerNames
            FROM refunds r
            JOIN bookings b ON r.booking_reference = b.booking_reference
            JOIN accounts a ON r.id_account = a.id
            JOIN airLines al ON r.id_airline = al.id
            JOIN flights f ON b.id_flight = f.id
            JOIN airports da ON f.dep_airport = da.id
            JOIN airports aa ON f.arr_airport = aa.id
            LEFT JOIN cancellations c ON r.cancellation_id = c.id
            WHERE {' AND '.join(where)}
            ORDER BY r.id DESC
            LIMIT 150
            """,
            params,
        ).fetchall()
    ]
    conn.close()
    for row in rows:
        row["approvedAmountBDT"] = cancellation_refund_service.from_minor(row["approved_amount_minor"])
        row["settledAmountBDT"] = cancellation_refund_service.from_minor(row["settled_amount_minor"])
    return jsonify({"airlineId": airline_scope, "refunds": rows})


@admin_bp.route("/api/admin/refunds/<string:refund_id_or_ref>/details", methods=["GET"])
@require_roles("AIRLINE_ADMIN", "SYSTEM_ADMIN", "SUPER_ADMIN")
def api_admin_refund_details(refund_id_or_ref):
    user = get_current_user()
    airline_scope, err = _resolve_airline_scope(user)
    if err:
        return err

    key = refund_id_or_ref.strip()
    conn = database.get_db()
    cursor = conn.cursor()
    row = cursor.execute(
        """
        SELECT r.*, b.pnr_code, b.status as booking_status, b.total_amount, b.fee_policy_version, b.fare_family,
               a.username, a.emailAddress, a.display_name,
               al.name as airlineName, al.IATA as airlineIATA,
               f.flight_number, f.dep_datetime, f.arr_datetime,
               c.cancellation_ref, c.status as cancellation_status, c.reason, c.customer_confirmed_at, c.supplier_response_json
        FROM refunds r
        JOIN bookings b ON r.booking_reference = b.booking_reference
        JOIN accounts a ON r.id_account = a.id
        JOIN airLines al ON r.id_airline = al.id
        JOIN flights f ON b.id_flight = f.id
        LEFT JOIN cancellations c ON r.cancellation_id = c.id
        WHERE UPPER(r.refund_ref) = UPPER(?) OR r.id = ?
        """,
        (key, int(key) if key.isdigit() else -1),
    ).fetchone()
    if not row:
        conn.close()
        return jsonify({"error": "Refund record not found."}), 404
    if airline_scope and int(row["id_airline"]) != airline_scope:
        conn.close()
        return jsonify({"error": "Forbidden: Refund belongs to another airline."}), 403

    ref_id = row["id"]
    b_ref = row["booking_reference"]
    d = dict(row)
    d["approvedAmountBDT"] = cancellation_refund_service.from_minor(row["approved_amount_minor"])
    d["settledAmountBDT"] = cancellation_refund_service.from_minor(row["settled_amount_minor"])
    d["tickets"] = [dict(x) for x in cursor.execute("SELECT id, ticket_number, passenger_name, seat_codes, status, issuance_state, checkin_status, fare_family FROM tickets WHERE booking_reference = ?", (b_ref,)).fetchall()]
    d["quoteItems"] = [dict(x) for x in cursor.execute("SELECT * FROM refund_quote_items WHERE quote_id = ? ORDER BY id ASC", (row["quote_id"],)).fetchall()] if row["quote_id"] else []
    d["payments"] = [dict(x) for x in cursor.execute("SELECT id, amount, currency, payment_method, status, transaction_ref, created_at FROM payments WHERE booking_reference = ? ORDER BY id DESC", (b_ref,)).fetchall()]
    d["transactions"] = [dict(x) for x in cursor.execute("SELECT * FROM refund_transactions WHERE refund_id = ? ORDER BY id DESC", (ref_id,)).fetchall()]
    d["history"] = [dict(x) for x in cursor.execute("SELECT * FROM refund_status_history WHERE refund_id = ? ORDER BY id ASC", (ref_id,)).fetchall()]
    d["supplierRefs"] = [dict(x) for x in cursor.execute("SELECT * FROM supplier_refund_references WHERE refund_id = ? ORDER BY id DESC", (ref_id,)).fetchall()]
    d["manualApprovals"] = [dict(x) for x in cursor.execute("SELECT * FROM manual_refund_approvals WHERE refund_id = ? ORDER BY id DESC", (ref_id,)).fetchall()]
    d["ledgerEntries"] = [dict(x) for x in cursor.execute("SELECT * FROM financial_ledger_entries WHERE booking_reference = ? ORDER BY id DESC", (b_ref,)).fetchall()]
    d["auditLogs"] = [dict(x) for x in cursor.execute("SELECT * FROM audit_logs WHERE reservation_ref = ? ORDER BY id DESC LIMIT 30", (b_ref,)).fetchall()]
    conn.close()
    return jsonify(d)


@admin_bp.route("/api/admin/refunds/<string:refund_id_or_ref>/reconcile", methods=["POST"])
@require_roles("AIRLINE_ADMIN", "SYSTEM_ADMIN", "SUPER_ADMIN")
def api_admin_reconcile_refund(refund_id_or_ref):
    user = get_current_user()
    data = request.get_json() or {}
    st_code, payload = cancellation_refund_service.reconcile_gateway_refund(
        refund_ref=refund_id_or_ref,
        staff_user=user,
        simulate_outcome=data.get("outcome") or "SETTLED",
        settled_amount_bdt=data.get("settledAmountBDT"),
        provider_ref=data.get("providerRef"),
        note=data.get("note") or "Admin settlement reconciliation",
    )
    return jsonify(payload), st_code


@admin_bp.route("/api/admin/refunds/<string:refund_id_or_ref>/manual", methods=["POST"])
@require_roles("AIRLINE_ADMIN", "SYSTEM_ADMIN", "SUPER_ADMIN")
def api_admin_manual_refund(refund_id_or_ref):
    user = get_current_user()
    data = request.get_json() or {}
    st_code, payload = cancellation_refund_service.process_manual_refund_operation(
        refund_id_or_ref=refund_id_or_ref,
        staff_user=user,
        action=data.get("action") or "",
        reason=data.get("reason") or "",
        transfer_reference=data.get("transferReference") or "",
        evidence_ref=data.get("evidenceRef") or "",
        bank_account_masked=data.get("bankAccountMasked") or "",
    )
    return jsonify(payload), st_code


@admin_bp.route("/api/admin/cancellations", methods=["GET"])
@require_roles("AIRLINE_ADMIN", "SYSTEM_ADMIN", "SUPER_ADMIN")
def api_admin_list_cancellations():
    user = get_current_user()
    airline_scope, err = _resolve_airline_scope(user)
    if err:
        return err
    status_filter = (request.args.get("status") or "").strip().upper()
    q = (request.args.get("q") or "").strip()
    status_code, payload = cancellation_approval_service.admin_list_requests(
        admin_user=user,
        status_filter=status_filter,
        q=q,
        airline_scope=airline_scope,
    )
    return jsonify(payload), status_code


@admin_bp.route("/api/admin/cancellations/<string:req_ref>", methods=["GET"])
@require_roles("AIRLINE_ADMIN", "SYSTEM_ADMIN", "SUPER_ADMIN")
def api_admin_get_cancellation(req_ref):
    user = get_current_user()
    airline_scope, err = _resolve_airline_scope(user)
    if err:
        return err
    status_code, payload = cancellation_approval_service.admin_get_request_detail(req_ref.strip(), user)
    if status_code == 200 and airline_scope and payload.get("id_airline") != airline_scope:
        return jsonify({"error": "Forbidden: Cancellation request belongs to another airline."}), 403
    return jsonify(payload), status_code


@admin_bp.route("/api/admin/cancellations/<string:req_ref>/approve", methods=["POST"])
@require_roles("AIRLINE_ADMIN", "SYSTEM_ADMIN", "SUPER_ADMIN")
def api_admin_approve_cancellation(req_ref):
    user = get_current_user()
    airline_scope, err = _resolve_airline_scope(user)
    if err:
        return err
    # Verify tenant scope before approval
    sc_detail, detail_payload = cancellation_approval_service.admin_get_request_detail(req_ref.strip(), user)
    if sc_detail == 200 and airline_scope and detail_payload.get("id_airline") != airline_scope:
        return jsonify({"error": "Forbidden: Cannot approve cancellation for another airline."}), 403
    data = request.get_json(silent=True) or {}
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "local").split(",")[0].strip()
    status_code, payload = cancellation_approval_service.admin_approve_request(
        req_ref=req_ref.strip(),
        admin_user=user,
        reason=(data.get("reason") or data.get("note") or "Approved after administrative review").strip(),
        gateway_scenario=(data.get("gatewayScenario") or "GATEWAY_PENDING").strip().upper(),
        supplier_scenario=(data.get("supplierScenario") or "SUPPLIER_OK").strip().upper(),
        ip_address=ip,
    )
    return jsonify(payload), status_code


@admin_bp.route("/api/admin/cancellations/<string:req_ref>/reject", methods=["POST"])
@require_roles("AIRLINE_ADMIN", "SYSTEM_ADMIN", "SUPER_ADMIN")
def api_admin_reject_cancellation(req_ref):
    user = get_current_user()
    airline_scope, err = _resolve_airline_scope(user)
    if err:
        return err
    sc_detail, detail_payload = cancellation_approval_service.admin_get_request_detail(req_ref.strip(), user)
    if sc_detail == 200 and airline_scope and detail_payload.get("id_airline") != airline_scope:
        return jsonify({"error": "Forbidden: Cannot reject another airline."}), 403
    data = request.get_json(silent=True) or {}
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "local").split(",")[0].strip()
    status_code, payload = cancellation_approval_service.admin_reject_request(
        req_ref=req_ref.strip(),
        admin_user=user,
        rejection_reason=(data.get("reason") or data.get("rejectionReason") or "").strip(),
        ip_address=ip,
    )
    return jsonify(payload), status_code


@admin_bp.route("/api/admin/emails", methods=["GET"])
@require_roles("AIRLINE_ADMIN", "SYSTEM_ADMIN", "SUPER_ADMIN")
def api_admin_list_emails():
    from fly.config.email_config import get_email_config
    from fly.services import email_service

    user = get_current_user()
    airline_scope, err = _resolve_airline_scope(user)
    if err:
        return err

    q = (request.args.get("q") or "").strip()
    email_type = (request.args.get("emailType") or "").strip()
    status = (request.args.get("status") or "").strip()
    limit = request.args.get("limit", type=int) or 100

    stats = email_service.get_email_stats(airline_scope=airline_scope)
    rows = email_service.list_email_logs(
        q=q,
        email_type=email_type,
        status=status,
        airline_scope=airline_scope,
        limit=limit,
    )
    return jsonify({
        "airlineId": airline_scope,
        "stats": stats,
        "smtpStatus": get_email_config().public_summary(),
        "emailTypes": list(email_service.ALL_EMAIL_TYPES),
        "emails": rows,
    })


@admin_bp.route("/api/admin/emails/<int:log_id>", methods=["GET"])
@require_roles("AIRLINE_ADMIN", "SYSTEM_ADMIN", "SUPER_ADMIN")
def api_admin_email_detail(log_id):
    from fly.services import email_service

    user = get_current_user()
    airline_scope, err = _resolve_airline_scope(user)
    if err:
        return err

    detail = email_service.get_email_log_detail(log_id, airline_scope=airline_scope)
    if not detail:
        return jsonify({"error": "Email log entry not found."}), 404
    if detail.get("_forbidden"):
        return jsonify({"error": "Forbidden: Email belongs to another airline."}), 403
    return jsonify({"email": detail})


@admin_bp.route("/api/admin/emails/<int:log_id>/retry", methods=["POST"])
@require_roles("AIRLINE_ADMIN", "SYSTEM_ADMIN", "SUPER_ADMIN")
def api_admin_email_retry(log_id):
    from fly.middleware.auth import check_rate_limit
    from fly.services import email_service

    user = get_current_user()
    if not check_rate_limit("admin_email_retry", limit=25, window_seconds=300, key_suffix=str(user["id"])):
        return jsonify({"error": "Too many retry attempts. Please wait a few minutes.", "code": "RATE_LIMITED"}), 429

    airline_scope, err = _resolve_airline_scope(user)
    if err:
        return err

    detail = email_service.get_email_log_detail(log_id, airline_scope=airline_scope)
    if not detail:
        return jsonify({"error": "Email log entry not found."}), 404
    if detail.get("_forbidden"):
        return jsonify({"error": "Forbidden: Cannot retry email for another airline."}), 403

    st_code, payload = email_service.retry_email_log(log_id, actor=user)
    return jsonify(payload), st_code


@admin_bp.route("/api/admin/emails/test", methods=["POST"])
@require_roles("AIRLINE_ADMIN", "SYSTEM_ADMIN", "SUPER_ADMIN")
def api_admin_email_test():
    from fly.middleware.auth import check_rate_limit
    from fly.services import email_service

    user = get_current_user()
    if not check_rate_limit("admin_email_test", limit=10, window_seconds=300, key_suffix=str(user["id"])):
        return jsonify({"error": "Test email rate limit reached. Please wait a few minutes.", "code": "RATE_LIMITED"}), 429

    data = request.get_json(silent=True) or {}
    recipient = (data.get("recipientEmail") or data.get("email") or user.get("email") or "").strip()
    note = (data.get("note") or "").strip()
    st_code, payload = email_service.send_admin_test_email(recipient, note=note, actor=user)
    return jsonify(payload), st_code


