"""
PART 1: ACID Seat Locking, Infant/Fare Calculation & E-Ticket DB Engine
Source: database.py
"""

import sqlite3
import os
import hashlib
import secrets
import json
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from config import Config

def cleanup_expired_holds():
    """
    Releases expired temporary seat locks safely without touching CONFIRMED bookings.
    Logs every auto-expired reservation to audit_logs.
    """
    conn = get_db(isolation_level=None)
    cursor = conn.cursor()
    try:
        cursor.execute("BEGIN IMMEDIATE;")
        rows = cursor.execute(
            "SELECT booking_reference, id_flight, id_account, expires_at FROM bookings WHERE status = 'PENDING_PAYMENT'"
        ).fetchall()
        expired_rows = [r for r in rows if is_expired(r["expires_at"])]
        for r in expired_rows:
            ref = r["booking_reference"]
            cursor.execute("UPDATE bookings SET status = 'EXPIRED' WHERE booking_reference = ? AND status = 'PENDING_PAYMENT'", (ref,))
            cursor.execute(
                "UPDATE reservations SET status = 'EXPIRED' WHERE booking_reference = ? AND status IN ('PENDING_PAYMENT', 'HELD', 'LOCKED')",
                (ref,),
            )
            log_audit_event(
                cursor,
                event_type="LOCK_EXPIRED",
                result="RELEASED",
                actor_id=r["id_account"],
                flight_id=r["id_flight"],
                reservation_ref=ref,
                details="Temporary seat lock expired automatically and seats were released.",
            )
        cursor.execute("COMMIT;")
        return len(expired_rows)
    except Exception:
        try:
            cursor.execute("ROLLBACK;")
        except Exception:
            pass
        return 0
    finally:
        conn.close()


def _seat_category(col: str, row_num: int) -> str:
    if row_num in (12, 13):
        return "Exit Row"
    if row_num in (1, 4, 8):
        return "Extra Legroom"
    c = (col or "").upper()
    if c in ("A", "F"):
        return "Window"
    if c in ("B", "E"):
        return "Middle"
    return "Aisle"


def _seat_class_label(tier_name: str) -> str:
    tn = (tier_name or "economy").strip().lower()
    if tn.startswith("first"):
        return "First Class"
    if tn.startswith("bus"):
        return "Business"
    if tn.startswith("prem"):
        return "Premium Economy"
    return "Economy"


def _seat_selection_fee_dec(col: str, row_num: int) -> Decimal:
    cat = _seat_category(col, row_num)
    if cat in ("Exit Row", "Extra Legroom"):
        return Decimal(str(Config.EXIT_ROW_SEAT_FEE_BDT)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return Decimal("0.00")


def _tier_unit_price_dec(f_dict: dict, tier_name: str) -> Decimal:
    econ = Decimal(str(f_dict.get("economy_price") or 3500))
    bus = Decimal(str(f_dict.get("business_price"))) if f_dict.get("business_price") else (econ * Decimal("1.7")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    first_p = Decimal(str(f_dict.get("first_price"))) if f_dict.get("first_price") else (econ * Decimal("2.4")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    prem = (econ * Decimal("1.35")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    tn = (tier_name or "economy").strip().lower()
    if tn.startswith("first"):
        return first_p.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if tn.startswith("bus"):
        return bus.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if tn.startswith("prem"):
        return prem.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return econ.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def validate_passenger_category_and_age(pax_type: str, dob_str: str = None, age_val=None, travel_date_str: str = None) -> tuple:
    """
    Validates passenger age or Date of Birth against FLY's backend traveller categories:
      - adult:  12+ years
      - child:  2–11 years
      - infant: Under 2 years (0–1 years)
    Returns (valid: bool, error_message: str|None, computed_age_years: int|None).
    """
    pt = (pax_type or "adult").strip().lower()
    if "infant" in pt:
        norm = "infant"
    elif "child" in pt:
        norm = "child"
    elif "adult" in pt:
        norm = "adult"
    else:
        return False, f"Invalid passenger category '{pax_type}'. Must be Adult, Child, or Infant.", None

    age_years = None
    if dob_str is not None and str(dob_str).strip():
        clean_dob = str(dob_str).strip()[:10]
        try:
            dob_date = datetime.strptime(clean_dob, "%Y-%m-%d").date()
        except ValueError:
            return False, f"Invalid Date of Birth '{dob_str}'. Expected YYYY-MM-DD format.", None

        ref_date = datetime.utcnow().date()
        if travel_date_str and str(travel_date_str).strip():
            try:
                ref_date = datetime.strptime(str(travel_date_str).strip()[:10], "%Y-%m-%d").date()
            except ValueError:
                pass
        if dob_date > ref_date or dob_date > datetime.utcnow().date():
            return False, "Date of Birth cannot be in the future.", None
        age_years = ref_date.year - dob_date.year - ((ref_date.month, ref_date.day) < (dob_date.month, dob_date.day))
    elif age_val is not None and str(age_val).strip() != "":
        try:
            age_years = int(age_val)
        except (ValueError, TypeError):
            return False, f"Invalid numeric age '{age_val}'.", None
        if age_years < 0 or age_years > 120:
            return False, f"Invalid age '{age_years}'. Must be between 0 and 120.", None
    else:
        return True, None, None

    if norm == "adult" and age_years < 12:
        return False, f"Adult passenger must be at least 12 years old on departure (provided age: {age_years}).", age_years
    if norm == "child" and not (2 <= age_years <= 11):
        return False, f"Child passenger must be between 2 and 11 years old on departure (provided age: {age_years}).", age_years
    if norm == "infant" and not (0 <= age_years < 2):
        return False, f"Infant passenger must be under 2 years old on departure (provided age: {age_years}).", age_years
    return True, None, age_years


def get_flight_seats(flight_id: int, current_account_id: int = None):
    cleanup_expired_holds()
    conn = get_db()
    cursor = conn.cursor()

    f_row = cursor.execute(
        "SELECT id, economy_price, business_price, first_price FROM flights WHERE id = ?",
        (flight_id,),
    ).fetchone()
    f_dict = dict(f_row) if f_row else {"economy_price": 3500.0}

    seats = cursor.execute("SELECT id, column, row, type FROM seats ORDER BY row ASC, column ASC").fetchall()
    res_rows = cursor.execute(
        """
        SELECT r.id_seat, r.status, r.id_account, r.booking_reference, r.expires_at
        FROM reservations r
        WHERE r.id_flight = ? AND r.status IN ('CONFIRMED', 'PENDING_PAYMENT', 'HELD', 'LOCKED')
        """,
        (flight_id,),
    ).fetchall()

    res_map = {}
    for r in res_rows:
        if r["status"] in ("PENDING_PAYMENT", "HELD", "LOCKED") and is_expired(r["expires_at"]):
            continue
        res_map[r["id_seat"]] = r

    result = []
    for s in seats:
        seat_id = s["id"]
        active = res_map.get(seat_id)
        if not active:
            seat_status = "AVAILABLE"
            is_held_by_me = False
            booking_ref = None
            expires_at = None
        elif active["status"] == "CONFIRMED":
            seat_status = "BOOKED"
            is_held_by_me = bool(current_account_id and active["id_account"] == current_account_id)
            booking_ref = active["booking_reference"] if is_held_by_me else None
            expires_at = None
        else:
            seat_status = "LOCKED"
            is_held_by_me = bool(current_account_id and active["id_account"] == current_account_id)
            booking_ref = active["booking_reference"] if is_held_by_me else None
            expires_at = active["expires_at"]

        code = f"{s['column']}{s['row']}"
        s_type = (s["type"] or "economy").lower()
        base_fare_dec = _tier_unit_price_dec(f_dict, s_type)
        seat_fee_dec = _seat_selection_fee_dec(s["column"], int(s["row"]))
        result.append(
            {
                "id": seat_id,
                "code": code,
                "seatCode": code,
                "column": s["column"],
                "row": s["row"],
                "type": s_type,
                "seatClass": _seat_class_label(s_type),
                "category": _seat_category(s["column"], int(s["row"])),
                "baseFare": float(base_fare_dec),
                "seatSelectionFee": float(seat_fee_dec),
                "status": seat_status,
                "isHeldByMe": is_held_by_me,
                "bookingReference": booking_ref,
                "expiresAt": expires_at,
            }
        )

    conn.close()
    return result


def get_baggage_policy(airline_id, is_domestic: bool, cursor=None):
    scope = "DOMESTIC" if is_domestic else "INTERNATIONAL"
    own_conn = False
    if cursor is None:
        conn = get_db()
        cursor = conn.cursor()
        own_conn = True

    row = None
    if airline_id:
        row = cursor.execute(
            "SELECT * FROM baggage_policies WHERE id_airline = ? AND route_scope = ?",
            (int(airline_id), scope),
        ).fetchone()
    if not row:
        row = cursor.execute(
            "SELECT * FROM baggage_policies WHERE id_airline IS NULL AND route_scope = ?",
            (scope,),
        ).fetchone()

    if own_conn:
        conn.close()

    if row:
        return dict(row)
    return {
        "route_scope": scope,
        "included_checked_kg": 23 if is_domestic else 40,
        "included_pieces": 1 if is_domestic else 2,
        "cabin_kg": 7,
        "extra_per_kg_fee": 120.0 if is_domestic else 250.0,
        "extra_piece_fee": 350.0 if is_domestic else 1200.0,
    }


def validate_promo_code(code: str, fare_amount: float, airline_id=None, cursor=None):
    clean_code = (code or "").strip().upper()
    if not clean_code:
        return False, "Promo code is empty.", 0.0, None

    own_conn = False
    if cursor is None:
        conn = get_db()
        cursor = conn.cursor()
        own_conn = True

    row = cursor.execute("SELECT * FROM promo_codes WHERE UPPER(code) = ?", (clean_code,)).fetchone()
    if own_conn:
        conn.close()

    if not row or not row["is_active"]:
        return False, "Invalid or inactive promo code.", 0.0, None
    if row["expires_at"] and is_expired(row["expires_at"]):
        return False, "This promo code has expired.", 0.0, None
    if row["used_count"] >= row["usage_limit"]:
        return False, "Promo code usage limit reached.", 0.0, None
    if row["id_airline"] and airline_id and int(row["id_airline"]) != int(airline_id):
        return False, "Promo code is not valid for this airline.", 0.0, None
    if float(fare_amount) < float(row["min_fare"] or 0):
        return False, f"Minimum fare of ৳{int(row['min_fare']):,} required for {clean_code}.", 0.0, None

    if row["discount_type"] == "PERCENT":
        disc = round(float(fare_amount) * (float(row["discount_value"]) / 100.0))
        if row["max_discount"]:
            disc = min(disc, float(row["max_discount"]))
    else:
        disc = min(float(row["discount_value"]), float(fare_amount))

    return True, f"Promo {clean_code} applied (-৳{int(disc):,}).", float(disc), dict(row)


def calculate_fare_breakdown(
    flight_ids: list,
    cabin_class: str = "Economy",
    adults: int = 1,
    children: int = 0,
    infants: int = 0,
    luggage_count: int = 0,
    luggage_weight: float = 0.0,
    meal_fee: float = 0.0,
    insurance: bool = False,
    seat_upgrade_fee: float = 0.0,
    promo_code: str = None,
    seat_ids: list = None,
    passenger_assignments: list = None,
    seated_infants: int = None,
):
    conn = get_db()
    cursor = conn.cursor()

    def _d(val) -> Decimal:
        try:
            return Decimal(str(val if val is not None else "0"))
        except Exception:
            return Decimal("0")

    def _q(val: Decimal) -> Decimal:
        return val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    rules = Config.get_traveller_fare_rules()
    adult_rate = _d(rules["adult"]["ratePct"])
    child_rate = _d(rules["child"]["ratePct"])
    seated_infant_rate = _d(rules["infant"]["seatedRatePct"])
    lap_infant_rate = _d(rules["infant"]["lapRatePct"])

    adults = max(1, int(adults or 1))
    children = max(0, int(children or 0))
    infants = max(0, int(infants or 0))
    luggage_count = max(0, int(luggage_count or 0))
    luggage_weight_dec = max(Decimal("0"), _d(luggage_weight))
    cabin_norm = (cabin_class or "Economy").strip()

    clean_seat_ids = []
    for sid in (seat_ids or []):
        try:
            if sid is not None and str(sid).strip():
                clean_seat_ids.append(int(sid))
        except (ValueError, TypeError):
            continue
    clean_seat_ids = sorted(set(clean_seat_ids))

    # Preserve input order for per-seat / assignment matching if caller ordered seat_ids intentionally
    ordered_seat_ids = []
    seen_sid = set()
    for sid in (seat_ids or []):
        try:
            if sid is not None and str(sid).strip():
                ival = int(sid)
                if ival not in seen_sid:
                    seen_sid.add(ival)
                    ordered_seat_ids.append(ival)
        except (ValueError, TypeError):
            continue

    seat_row_by_id = {}
    selected_seat_rows = []
    if clean_seat_ids:
        ph = ",".join("?" for _ in clean_seat_ids)
        fetched_seats = cursor.execute(
            f"SELECT id, column, row, type FROM seats WHERE id IN ({ph}) ORDER BY id ASC",
            clean_seat_ids,
        ).fetchall()
        seat_row_by_id = {int(s["id"]): s for s in fetched_seats}
        selected_seat_rows = [seat_row_by_id[sid] for sid in ordered_seat_ids if sid in seat_row_by_id]
        if selected_seat_rows:
            tiers = sorted({(s["type"] or "economy").strip().lower() for s in selected_seat_rows})
            if len(tiers) == 1:
                cabin_norm = _seat_class_label(tiers[0])
                if cabin_norm == "First Class":
                    cabin_norm = "First"
            else:
                cabin_norm = "Mixed (" + " + ".join(_seat_class_label(t) for t in tiers) + ")"

    # Normalize passenger assignments list cleanly
    normalized_assignments = []
    if passenger_assignments and isinstance(passenger_assignments, list):
        a_seen, c_seen, i_seen = 0, 0, 0
        for idx, p in enumerate(passenger_assignments, start=1):
            if not isinstance(p, dict):
                continue
            raw_pt = str(p.get("type") or p.get("passengerType") or "adult").lower()
            if "infant" in raw_pt:
                ptype = "infant"
                i_seen += 1
                default_lbl = f"Infant {i_seen}"
                age_rng = rules["infant"]["ageRange"]
            elif "child" in raw_pt:
                ptype = "child"
                c_seen += 1
                default_lbl = f"Child {c_seen}"
                age_rng = rules["child"]["ageRange"]
            else:
                ptype = "adult"
                a_seen += 1
                default_lbl = f"Adult {a_seen}"
                age_rng = rules["adult"]["ageRange"]

            raw_sid = p.get("seatId")
            try:
                sid_val = int(raw_sid) if raw_sid is not None and str(raw_sid).strip() != "" else None
            except (ValueError, TypeError):
                sid_val = None
            if sid_val is not None and sid_val not in seat_row_by_id:
                sid_val = None

            if ptype == "infant":
                has_seat = bool(p.get("hasOwnSeat", p.get("hasSeat", sid_val is not None)))
            else:
                has_seat = True

            normalized_assignments.append({
                "passengerIndex": int(p.get("passengerIndex") or idx),
                "passengerType": ptype,
                "label": (p.get("label") or p.get("fullName") or default_lbl).strip(),
                "ageRange": age_rng,
                "hasOwnSeat": has_seat,
                "seatId": sid_val if has_seat else None,
            })

        if normalized_assignments:
            adults = max(1, sum(1 for x in normalized_assignments if x["passengerType"] == "adult"))
            children = sum(1 for x in normalized_assignments if x["passengerType"] == "child")
            infants = sum(1 for x in normalized_assignments if x["passengerType"] == "infant")
    else:
        n_sel = len(selected_seat_rows)
        if seated_infants is not None:
            seated_inf_cnt = min(infants, max(0, int(seated_infants)))
        elif n_sel > (adults + children):
            seated_inf_cnt = min(infants, n_sel - (adults + children))
        else:
            seated_inf_cnt = 0

        seat_cursor = 0
        for a_idx in range(1, adults + 1):
            s_obj = selected_seat_rows[seat_cursor] if seat_cursor < n_sel else None
            if s_obj:
                seat_cursor += 1
            normalized_assignments.append({
                "passengerIndex": len(normalized_assignments) + 1,
                "passengerType": "adult",
                "label": f"Adult {a_idx}",
                "ageRange": rules["adult"]["ageRange"],
                "hasOwnSeat": True,
                "seatId": int(s_obj["id"]) if s_obj else None,
            })
        for c_idx in range(1, children + 1):
            s_obj = selected_seat_rows[seat_cursor] if seat_cursor < n_sel else None
            if s_obj:
                seat_cursor += 1
            normalized_assignments.append({
                "passengerIndex": len(normalized_assignments) + 1,
                "passengerType": "child",
                "label": f"Child {c_idx}",
                "ageRange": rules["child"]["ageRange"],
                "hasOwnSeat": True,
                "seatId": int(s_obj["id"]) if s_obj else None,
            })
        for i_idx in range(1, infants + 1):
            wants_seat = i_idx <= seated_inf_cnt
            s_obj = selected_seat_rows[seat_cursor] if (wants_seat and seat_cursor < n_sel) else None
            if wants_seat and s_obj:
                seat_cursor += 1
            normalized_assignments.append({
                "passengerIndex": len(normalized_assignments) + 1,
                "passengerType": "infant",
                "label": f"Infant {i_idx}",
                "ageRange": rules["infant"]["ageRange"],
                "hasOwnSeat": wants_seat,
                "seatId": int(s_obj["id"]) if s_obj else None,
            })
        # If extra seats were selected beyond explicit counts (incremental click flow)
        while seat_cursor < n_sel:
            extra_a_idx = sum(1 for x in normalized_assignments if x["passengerType"] == "adult") + 1
            s_obj = selected_seat_rows[seat_cursor]
            seat_cursor += 1
            adults += 1
            normalized_assignments.append({
                "passengerIndex": len(normalized_assignments) + 1,
                "passengerType": "adult",
                "label": f"Adult {extra_a_idx}",
                "ageRange": rules["adult"]["ageRange"],
                "hasOwnSeat": True,
                "seatId": int(s_obj["id"]),
            })

    seated_infants_count = sum(1 for x in normalized_assignments if x["passengerType"] == "infant" and x["hasOwnSeat"])
    lap_infants_count = sum(1 for x in normalized_assignments if x["passengerType"] == "infant" and not x["hasOwnSeat"])

    clean_flight_ids = []
    for fid in flight_ids:
        try:
            if fid is not None:
                clean_flight_ids.append(int(fid))
        except (ValueError, TypeError):
            continue
    if not clean_flight_ids:
        clean_flight_ids = [1]

    flights_info = []
    total_base_fare_dec = Decimal("0.00")
    total_adult_dec = Decimal("0.00")
    total_child_dec = Decimal("0.00")
    total_infant_seat_dec = Decimal("0.00")
    total_lap_fee_dec = Decimal("0.00")
    total_infant_dec = Decimal("0.00")
    total_taxes_dec = Decimal("0.00")
    total_airline_charges_dec = Decimal("0.00")
    total_luggage_fee_dec = Decimal("0.00")
    total_seat_fee_dec = Decimal("0.00")
    primary_airline_id = None

    pax_acc = {}
    for pslot in normalized_assignments:
        s_row = seat_row_by_id.get(pslot["seatId"]) if pslot["seatId"] else None
        is_lap_inf = (pslot["passengerType"] == "infant" and not pslot["hasOwnSeat"])
        s_code = f"{s_row['column']}{s_row['row']}" if s_row else ("Lap Infant – No Separate Seat" if is_lap_inf else "Unassigned")
        s_type = (s_row["type"] or "economy").lower() if s_row else (cabin_norm.lower() if not selected_seat_rows else "unassigned")
        s_class = "Not Assigned" if is_lap_inf else (_seat_class_label(s_type) if (s_row or not selected_seat_rows) else "Unassigned")
        s_cat = _seat_category(s_row["column"], int(s_row["row"])) if s_row else ("Lap Infant" if is_lap_inf else "Unassigned")
        if pslot["passengerType"] == "adult":
            rate = adult_rate
            lap_pct = 0
            travel_type = "Standard Seat"
        elif pslot["passengerType"] == "child":
            rate = child_rate
            lap_pct = 0
            travel_type = "Standard Seat"
        else:
            if pslot["hasOwnSeat"]:
                rate = seated_infant_rate
                lap_pct = 0
                travel_type = "Separate Seat"
            else:
                rate = lap_infant_rate
                lap_pct = lap_infant_rate
                travel_type = "Lap Infant"

        pax_acc[pslot["passengerIndex"]] = {
            "passengerIndex": pslot["passengerIndex"],
            "label": pslot["label"],
            "passengerType": pslot["passengerType"],
            "travelType": travel_type,
            "ageRange": pslot["ageRange"],
            "hasOwnSeat": pslot["hasOwnSeat"],
            "seatId": pslot["seatId"],
            "seatCode": s_code,
            "seatClass": s_class,
            "seatCategory": s_cat,
            "baseFare": Decimal("0.00"),
            "fareRatePct": int(rate),
            "lapFeePct": int(lap_pct),
            "ticketFare": Decimal("0.00"),
            "lapFee": Decimal("0.00"),
            "seatSelectionFee": Decimal("0.00"),
            "finalFare": Decimal("0.00"),
        }

    seat_unit_totals = {sid: Decimal("0.00") for sid in seat_row_by_id}

    for leg_idx, fid in enumerate(clean_flight_ids):
        f_row = cursor.execute(
            """
            SELECT f.*,
                   al.name as airlineName, al.IATA as airlineIATA,
                   da.name as depAirportName, da.IATA as depIATA, da.city as depCity, da.country as depCountry,
                   aa.name as arrAirportName, aa.IATA as arrIATA, aa.city as arrCity, aa.country as arrCountry
            FROM flights f
            JOIN airLines al ON f.id_airline = al.id
            JOIN airports da ON f.dep_airport = da.id
            JOIN airports aa ON f.arr_airport = aa.id
            WHERE f.id = ?
            """,
            (fid,),
        ).fetchone()
        if not f_row:
            continue

        f_dict = dict(f_row)
        if primary_airline_id is None:
            primary_airline_id = f_dict.get("id_airline")

        is_domestic = (f_dict.get("depCountry") == "Bangladesh" and f_dict.get("arrCountry") == "Bangladesh")
        policy = get_baggage_policy(f_dict.get("id_airline"), is_domestic, cursor=cursor)

        flight_base_dec = Decimal("0.00")
        flight_lap_fee_dec = Decimal("0.00")
        # Accompanying adult seat tier base fare for lap infants (first assigned adult seat, or cabin default)
        first_adult_slot = next((x for x in normalized_assignments if x["passengerType"] == "adult" and x["seatId"] in seat_row_by_id), None)
        if first_adult_slot:
            lap_ref_tier = seat_row_by_id[first_adult_slot["seatId"]]["type"]
            lap_ref_base_dec = _tier_unit_price_dec(f_dict, lap_ref_tier)
            has_assigned_adult = True
        elif selected_seat_rows:
            lap_ref_base_dec = _tier_unit_price_dec(f_dict, selected_seat_rows[0]["type"])
            has_assigned_adult = True
        else:
            lap_ref_base_dec = _tier_unit_price_dec(f_dict, cabin_norm)
            has_assigned_adult = (len(selected_seat_rows) == 0)

        assigned_seat_count_leg = 0
        adult_sum_dec = Decimal("0.00")
        adult_count_leg = 0

        for pslot in normalized_assignments:
            acc = pax_acc[pslot["passengerIndex"]]
            if pslot["hasOwnSeat"]:
                if selected_seat_rows:
                    if not pslot["seatId"] or pslot["seatId"] not in seat_row_by_id:
                        # CRITICAL: Never charge a passenger for an unassigned seat!
                        continue
                    s_row = seat_row_by_id[pslot["seatId"]]
                    unit_base_dec = _tier_unit_price_dec(f_dict, s_row["type"])
                    seat_fee_dec = _seat_selection_fee_dec(s_row["column"], int(s_row["row"])) if leg_idx == 0 else Decimal("0.00")
                else:
                    # Estimate mode without specific seat IDs (e.g. flight search estimate)
                    unit_base_dec = _tier_unit_price_dec(f_dict, cabin_norm)
                    seat_fee_dec = Decimal("0.00")

                assigned_seat_count_leg += 1
                ticket_dec = _q((unit_base_dec * _d(acc["fareRatePct"])) / Decimal("100"))
                lap_fee_dec = Decimal("0.00")
                if pslot["seatId"] and pslot["seatId"] in seat_unit_totals:
                    seat_unit_totals[pslot["seatId"]] += ticket_dec

                acc["baseFare"] += unit_base_dec
                acc["ticketFare"] += ticket_dec
                acc["seatSelectionFee"] += seat_fee_dec
                acc["finalFare"] += ticket_dec + seat_fee_dec

                flight_base_dec += ticket_dec
                total_seat_fee_dec += seat_fee_dec
                if pslot["passengerType"] == "adult":
                    total_adult_dec += ticket_dec
                    adult_sum_dec += ticket_dec
                    adult_count_leg += 1
                elif pslot["passengerType"] == "child":
                    total_child_dec += ticket_dec
                else:
                    # Seated infant: strictly 50% ticket fare + ৳0 lap fee
                    total_infant_seat_dec += ticket_dec
                    total_infant_dec += ticket_dec
            else:
                # Lap infant without separate seat -> Ticket Fare is strictly ৳0, charge ONLY 10% Lap Fee!
                if selected_seat_rows and not has_assigned_adult:
                    continue
                unit_base_dec = lap_ref_base_dec
                lap_fee_dec = _q((unit_base_dec * lap_infant_rate) / Decimal("100"))

                acc["baseFare"] += unit_base_dec
                acc["lapFee"] += lap_fee_dec
                acc["finalFare"] += lap_fee_dec

                flight_lap_fee_dec += lap_fee_dec
                total_lap_fee_dec += lap_fee_dec
                total_infant_dec += lap_fee_dec

        pax_tax_units = assigned_seat_count_leg
        vat_tax_dec = ((flight_base_dec + flight_lap_fee_dec) * _d(rules["vatRatePct"]) / Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        airport_tax_dec = _d(rules["airportTaxPerSeatBDT"]) * Decimal(pax_tax_units)
        flight_taxes_dec = vat_tax_dec + airport_tax_dec
        flight_airline_charges_dec = _d(rules["airlineSurchargePerSeatBDT"]) * Decimal(pax_tax_units)

        extra_kg_fee_dec = _d(policy.get("extra_per_kg_fee") or 120)
        extra_pc_fee_dec = _d(policy.get("extra_piece_fee") or 350)
        flight_luggage_fee_dec = _q((Decimal(luggage_count) * extra_pc_fee_dec) + (luggage_weight_dec * extra_kg_fee_dec))

        total_base_fare_dec += flight_base_dec
        total_taxes_dec += flight_taxes_dec
        total_airline_charges_dec += flight_airline_charges_dec
        total_luggage_fee_dec += flight_luggage_fee_dec

        f_dict["baggagePolicy"] = policy
        f_dict["cabinUnitPrices"] = {
            "economy": float(_tier_unit_price_dec(f_dict, "economy")),
            "premium_economy": float(_tier_unit_price_dec(f_dict, "premium_economy")),
            "business": float(_tier_unit_price_dec(f_dict, "business")),
            "first": float(_tier_unit_price_dec(f_dict, "first")),
        }
        f_dict["calculatedUnitPrice"] = float(_q(adult_sum_dec / Decimal(max(1, adult_count_leg)))) if adult_count_leg else float(_tier_unit_price_dec(f_dict, cabin_norm))
        f_dict["flightBaseFare"] = float(flight_base_dec)
        f_dict["flightTaxes"] = float(flight_taxes_dec)
        flights_info.append(f_dict)

    fee_pol = cursor.execute(
        "SELECT * FROM fee_policies WHERE is_active = 1 ORDER BY id DESC LIMIT 1"
    ).fetchone()
    pol_version = fee_pol["version"] if fee_pol else "FLY-POL-V1"
    booking_service_fee_dec = _q(Decimal(int(fee_pol["booking_service_fee_minor"] or 0)) / Decimal("100")) if fee_pol else Decimal("0.00")
    cancel_service_fee_dec = _q(Decimal(int(fee_pol["cancellation_service_fee_minor"] or 0)) / Decimal("100")) if fee_pol else Decimal("350.00")

    insurance_fee_dec = Decimal("450.00") * Decimal(adults + children) if insurance else Decimal("0.00")
    meal_total_dec = max(Decimal("0.00"), _d(meal_fee))
    # Strict anti-tampering: derive seat fee from DB seats whenever seats are supplied
    if selected_seat_rows:
        seat_fee_total_dec = total_seat_fee_dec
    else:
        seat_fee_total_dec = max(Decimal("0.00"), _d(seat_upgrade_fee))

    extras_total_dec = total_luggage_fee_dec + insurance_fee_dec + meal_total_dec + seat_fee_total_dec
    subtotal_dec = total_base_fare_dec + total_lap_fee_dec + total_taxes_dec + total_airline_charges_dec + extras_total_dec + booking_service_fee_dec

    discount_dec = Decimal("0.00")
    promo_info = None
    if promo_code:
        ok, pmsg, disc_val, pdata = validate_promo_code(promo_code, float(total_base_fare_dec), primary_airline_id, cursor=cursor)
        if ok:
            discount_dec = _d(disc_val)
            promo_info = {"valid": True, "code": promo_code.strip().upper(), "message": pmsg, "discount": float(discount_dec)}
        else:
            promo_info = {"valid": False, "code": promo_code.strip().upper(), "message": pmsg, "discount": 0.0}

    conn.close()

    seat_details = [
        {
            "id": s["id"],
            "code": f"{s['column']}{s['row']}",
            "type": (s["type"] or "economy").lower(),
            "seatClass": _seat_class_label(s["type"]),
            "category": _seat_category(s["column"], int(s["row"])),
            "baseFare": float(_tier_unit_price_dec(flights_info[0], s["type"])) if flights_info else 0.0,
            "unitPrice": float(_q(seat_unit_totals.get(int(s["id"]), Decimal("0.00")))),
            "seatFee": float(_seat_selection_fee_dec(s["column"], int(s["row"]))),
        }
        for s in selected_seat_rows
    ]

    passenger_fares_out = [
        {
            "passengerIndex": v["passengerIndex"],
            "label": v["label"],
            "passengerType": v["passengerType"],
            "travelType": v["travelType"],
            "ageRange": v["ageRange"],
            "hasOwnSeat": v["hasOwnSeat"],
            "seatId": v["seatId"],
            "seatCode": v["seatCode"],
            "seatClass": v["seatClass"],
            "seatCategory": v["seatCategory"],
            "baseFare": float(_q(v["baseFare"])),
            "fareRatePct": v["fareRatePct"],
            "lapFeePct": v["lapFeePct"],
            "ticketFare": float(_q(v["ticketFare"])),
            "lapFee": float(_q(v["lapFee"])),
            "seatSelectionFee": float(_q(v["seatSelectionFee"])),
            "finalFare": float(_q(v["finalFare"])),
        }
        for k, v in sorted(pax_acc.items(), key=lambda kv: kv[0])
    ]

    total_payable_dec = max(Decimal("0"), (subtotal_dec - discount_dec).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return {
        "currency": "BDT",
        "currencySymbol": "৳",
        "cabinClass": cabin_norm,
        "selectedSeats": seat_details,
        "passengerFares": passenger_fares_out,
        "fareRules": rules,
        "adults": adults,
        "children": children,
        "infants": infants,
        "seatedInfants": seated_infants_count,
        "lapInfants": lap_infants_count,
        "totalPassengers": adults + children + infants,
        "adultTotal": float(_q(total_adult_dec)),
        "childTotal": float(_q(total_child_dec)),
        "infantSeatTotal": float(_q(total_infant_seat_dec)),
        "lapFeeTotal": float(_q(total_lap_fee_dec)),
        "infantTotal": float(_q(total_infant_dec)),
        "baseFare": float(_q(total_base_fare_dec)),
        "taxes": float(_q(total_taxes_dec)),
        "airlineCharges": float(_q(total_airline_charges_dec)),
        "serviceCharges": float(_q(booking_service_fee_dec)),
        "taxesAndCharges": float(_q(total_taxes_dec + total_airline_charges_dec + booking_service_fee_dec)),
        "luggageFee": float(_q(total_luggage_fee_dec)),
        "mealFee": float(_q(meal_total_dec)),
        "insuranceFee": float(_q(insurance_fee_dec)),
        "seatUpgradeFee": float(_q(seat_fee_total_dec)),
        "seatSelectionFees": float(_q(seat_fee_total_dec)),
        "extrasTotal": float(_q(extras_total_dec)),
        "discounts": float(_q(discount_dec)),
        "discount": float(_q(discount_dec)),
        "promo": promo_info,
        "cabinUnitPrices": flights_info[0]["cabinUnitPrices"] if flights_info else {},
        "feePolicy": {
            "version": pol_version,
            "bookingServiceFeeBDT": float(_q(booking_service_fee_dec)),
            "cancellationServiceFeeBDT": float(_q(cancel_service_fee_dec)),
            "waiverNotice": fee_pol["legal_notes"] if fee_pol else "Cancellation service fee waived on airline-initiated cancellations.",
        },
        "totalPayable": float(total_payable_dec),
        "flights": flights_info,
    }


def hold_seats_atomic(
    flight_id: int,
    seat_ids: list,
    account_id: int,
    nbr_luggages: int = 0,
    weight: float = 0.0,
    passenger_data: list = None,
    return_flight_id: int = None,
    return_seat_ids: list = None,
    multi_leg_data: list = None,
    cabin_class: str = "Economy",
    trip_type: str = "one_way",
    expected_fare: float = None,
    meal_fee: float = 0.0,
    insurance: bool = False,
    seat_upgrade_fee: float = 0.0,
    promo_code: str = None,
    extras_data: dict = None,
    contact_email: str = None,
    contact_phone: str = None,
    ip_address: str = None,
):
    """
    Atomically locks requested seat(s) for Config.SEAT_LOCK_MINUTES (10 min default).
    - Uses BEGIN IMMEDIATE to eliminate read-then-write races in SQLite WAL.
    - Enforces partial unique index idx_active_seat_reservation across active statuses.
    - Sorts seat IDs consistently to avoid deadlocks.
    - Rolls back ALL seats across outbound + return legs if ANY seat is unavailable.
    """
    sorted_seats = sorted({int(s) for s in seat_ids})
    sorted_return_seats = sorted({int(s) for s in (return_seat_ids or [])})
    if not sorted_seats:
        return False, "No valid seat IDs provided.", "INVALID_SEATS", None
    if len(sorted_seats) > Config.MAX_SEATS_PER_BOOKING:
        return False, f"Maximum {Config.MAX_SEATS_PER_BOOKING} seats per booking.", "TOO_MANY_SEATS", None

    conn = get_db(isolation_level=None)
    cursor = conn.cursor()

    try:
        cursor.execute("BEGIN IMMEDIATE;")

        # 1. Sweep any expired temporary holds inside this immediate transaction
        exp_rows = cursor.execute(
            "SELECT booking_reference, id_flight, id_account, expires_at FROM bookings WHERE status = 'PENDING_PAYMENT'"
        ).fetchall()
        for er in exp_rows:
            if is_expired(er["expires_at"]):
                cursor.execute("UPDATE bookings SET status = 'EXPIRED' WHERE booking_reference = ?", (er["booking_reference"],))
                cursor.execute(
                    "UPDATE reservations SET status = 'EXPIRED' WHERE booking_reference = ? AND status IN ('PENDING_PAYMENT','HELD','LOCKED')",
                    (er["booking_reference"],),
                )

        # 2. Verify outbound flight availability and future departure boundary
        flight = cursor.execute("SELECT * FROM flights WHERE id = ? AND COALESCE(is_active, 1) = 1", (flight_id,)).fetchone()
        if not flight or (flight["status"] or "").upper() == "CANCELLED":
            cursor.execute("ROLLBACK;")
            return False, "Flight is not available for booking.", "FLIGHT_UNAVAILABLE", None

        from fly.services.travel_providers import get_booking_today_str
        dep_date_part = str(flight["dep_datetime"] or "")[:10]
        if dep_date_part and dep_date_part < get_booking_today_str(Config.BOOKING_TIMEZONE):
            cursor.execute("ROLLBACK;")
            return False, "Cannot book seats for a past flight departure.", "PAST_DATE_REJECTED", None

        airline_id = flight["id_airline"]

        # Helper to validate all seats for a leg in sorted order
        def _check_leg_conflicts(target_fid: int, target_seat_ids: list):
            ph = ",".join("?" for _ in target_seat_ids)
            rows = cursor.execute(f"SELECT id, column, row, type FROM seats WHERE id IN ({ph}) ORDER BY id ASC", target_seat_ids).fetchall()
            if len(rows) != len(target_seat_ids):
                return None, "One or more selected seats do not exist."
            conflicts = cursor.execute(
                f"""
                SELECT r.id_seat, r.status, r.id_account, r.expires_at
                FROM reservations r
                WHERE r.id_flight = ? AND r.id_seat IN ({ph})
                  AND r.status IN ('CONFIRMED', 'PENDING_PAYMENT', 'HELD', 'LOCKED')
                """,
                [target_fid] + target_seat_ids,
            ).fetchall()
            for c in conflicts:
                if c["status"] == "CONFIRMED" or not is_expired(c["expires_at"]):
                    return None, f"Seat #{c['id_seat']} is already locked or booked by another reservation."
            return rows, None

        seat_rows, err = _check_leg_conflicts(flight_id, sorted_seats)
        if err:
            log_audit_event(
                cursor,
                event_type="LOCK_ATTEMPT",
                result="CONFLICT",
                actor_id=account_id,
                airline_id=airline_id,
                flight_id=flight_id,
                seat_codes=",".join(str(x) for x in sorted_seats),
                details=err,
                ip_address=ip_address,
            )
            cursor.execute("COMMIT;")
            return False, err, "SEAT_UNAVAILABLE", None

        ret_seat_rows = []
        if return_flight_id and sorted_return_seats:
            ret_flight = cursor.execute("SELECT id, status FROM flights WHERE id = ? AND COALESCE(is_active, 1) = 1", (int(return_flight_id),)).fetchone()
            if not ret_flight or (ret_flight["status"] or "").upper() == "CANCELLED":
                cursor.execute("ROLLBACK;")
                return False, "Return flight is not available.", "FLIGHT_UNAVAILABLE", None
            ret_seat_rows, r_err = _check_leg_conflicts(int(return_flight_id), sorted_return_seats)
            if r_err:
                log_audit_event(
                    cursor,
                    event_type="LOCK_ATTEMPT",
                    result="CONFLICT",
                    actor_id=account_id,
                    airline_id=airline_id,
                    flight_id=int(return_flight_id),
                    seat_codes=",".join(str(x) for x in sorted_return_seats),
                    details=r_err,
                    ip_address=ip_address,
                )
                cursor.execute("COMMIT;")
                return False, r_err, "SEAT_UNAVAILABLE", None

        # 3. Compute authoritative fare server-side (validating passenger types, DOB/ages & seat assignments)
        adults_count, children_count, infants_count, seated_infants_count = 0, 0, 0, 0
        normalized_pax_data = []
        if passenger_data and isinstance(passenger_data, list):
            for idx, p in enumerate(passenger_data, start=1):
                if not isinstance(p, dict):
                    continue
                pt_raw = str(p.get("type") or p.get("passengerType") or "adult").lower()
                if "infant" in pt_raw:
                    pt = "infant"
                    infants_count += 1
                    has_own = bool(p.get("hasOwnSeat", p.get("hasSeat", p.get("seatId") is not None)))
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
                    return False, f"Passenger {idx}: invalid category '{pt_raw}'.", "INVALID_PASSENGER_AGE", None

                dob_val = p.get("dob") or p.get("dateOfBirth")
                age_val = p.get("age")
                ok_age, err_age, computed_age = validate_passenger_category_and_age(pt, dob_val, age_val, dep_date_part)
                if not ok_age:
                    cursor.execute("ROLLBACK;")
                    return False, f"Passenger {idx}: {err_age}", "INVALID_PASSENGER_AGE", None

                entry = dict(p)
                entry["type"] = pt
                entry["hasOwnSeat"] = has_own
                if computed_age is not None:
                    entry["computedAge"] = computed_age
                normalized_pax_data.append(entry)

        if adults_count == 0:
            if normalized_pax_data:
                cursor.execute("ROLLBACK;")
                return False, "At least 1 accompanying Adult (12+ years) is required per booking.", "INVALID_PASSENGERS", None
            adults_count = max(1, len(sorted_seats))

        if not Config.ALLOW_INFANTS_EXCEED_ADULTS and infants_count > adults_count:
            cursor.execute("ROLLBACK;")
            return False, "Each infant must be accompanied by an adult passenger.", "INVALID_PASSENGERS", None

        needed_seats = adults_count + children_count + seated_infants_count
        if normalized_pax_data and len(sorted_seats) != needed_seats:
            cursor.execute("ROLLBACK;")
            return (
                False,
                f"Selected seats ({len(sorted_seats)}) must match seated passengers ({needed_seats}: Adults + Children + Seated Infants).",
                "SEAT_PAX_MISMATCH",
                None,
            )

        all_fids = [int(flight_id)]
        if return_flight_id:
            all_fids.append(int(return_flight_id))

        # Preserve caller's seat order for assignment if provided, while keeping sorted_seats for lock safety
        ordered_seat_input = []
        seen_s = set()
        for sid in seat_ids:
            ival = int(sid)
            if ival not in seen_s:
                seen_s.add(ival)
                ordered_seat_input.append(ival)

        has_explicit_seat_ids = any(p.get("seatId") is not None for p in normalized_pax_data)
        fare_breakdown = calculate_fare_breakdown(
            flight_ids=all_fids,
            cabin_class=cabin_class,
            adults=adults_count,
            children=children_count,
            infants=infants_count,
            luggage_count=nbr_luggages,
            luggage_weight=weight,
            meal_fee=meal_fee,
            insurance=insurance,
            promo_code=promo_code,
            seat_ids=ordered_seat_input or sorted_seats,
            passenger_assignments=normalized_pax_data if has_explicit_seat_ids else None,
            seated_infants=seated_infants_count if normalized_pax_data else None,
        )
        # Synchronize enriched fare breakdown back onto normalized passenger list
        pf_list = fare_breakdown.get("passengerFares") or []
        if not normalized_pax_data:
            normalized_pax_data = [
                {
                    "type": pf["passengerType"],
                    "passengerIndex": pf["passengerIndex"],
                    "label": pf["label"],
                    "travelType": pf["travelType"],
                    "hasOwnSeat": pf["hasOwnSeat"],
                    "seatId": pf["seatId"],
                    "seatCode": pf["seatCode"],
                    "seatClass": pf["seatClass"],
                    "baseFare": pf["baseFare"],
                    "fareRatePct": pf["fareRatePct"],
                    "lapFeePct": pf["lapFeePct"],
                    "ticketFare": pf["ticketFare"],
                    "lapFee": pf["lapFee"],
                    "seatSelectionFee": pf["seatSelectionFee"],
                    "finalFare": pf["finalFare"],
                }
                for pf in pf_list
            ]
        else:
            for idx, entry in enumerate(normalized_pax_data):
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
        discount_amt = float(fare_breakdown["discount"] or 0.0)
        resolved_cabin = fare_breakdown.get("cabinClass") or cabin_class

        if expected_fare is not None and float(expected_fare) > 0:
            if abs(float(expected_fare) - total_fare) > 2.0:
                cursor.execute("ROLLBACK;")
                return (
                    False,
                    f"Flight fare updated from ৳{int(expected_fare):,} to ৳{int(total_fare):,}. Please confirm updated pricing.",
                    "FARE_CHANGED",
                    {"fareBreakdown": fare_breakdown},
                )

        # 4. Create booking + atomic reservations with configurable lock window (default 10 mins)
        lock_mins = Config.SEAT_LOCK_MINUTES
        booking_ref = f"BK-{flight_id}-{secrets.token_hex(3).upper()}-{secrets.token_hex(2).upper()}"
        created_dt = datetime.utcnow()
        expires_dt = created_dt + timedelta(minutes=lock_mins)
        created_str = created_dt.strftime("%Y-%m-%d %H:%M:%S")
        expires_str = expires_dt.strftime("%Y-%m-%d %H:%M:%S")

        fee_ver = (fare_breakdown.get("feePolicy") or {}).get("version") or "FLY-POL-V1"
        rc_low = resolved_cabin.lower()
        fare_fam = "FIRST" if "first" in rc_low else ("BUSINESS" if "business" in rc_low else ("FLEX" if "prem" in rc_low else "STANDARD"))

        cursor.execute(
            """
            INSERT INTO bookings (
                booking_reference, id_account, id_flight, status, total_amount,
                nbr_luggages, weight, created_at, expires_at,
                passenger_data, return_flight_id, multi_leg_data, fare_breakdown,
                trip_type, cabin_class, extras_data, discount_amount, promo_code,
                lock_extensions, contact_email, contact_phone,
                fee_policy_version, fare_family, is_test_booking
            )
            VALUES (?, ?, ?, 'PENDING_PAYMENT', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, 1)
            """,
            (
                booking_ref,
                account_id,
                flight_id,
                total_fare,
                nbr_luggages,
                weight,
                created_str,
                expires_str,
                json.dumps(normalized_pax_data) if normalized_pax_data else None,
                return_flight_id,
                json.dumps(multi_leg_data) if multi_leg_data else None,
                json.dumps(fare_breakdown),
                trip_type,
                resolved_cabin,
                json.dumps(extras_data) if extras_data else None,
                discount_amt,
                promo_code.strip().upper() if promo_code and discount_amt > 0 else None,
                contact_email,
                contact_phone,
                fee_ver,
                fare_fam,
            ),
        )

        per_seat_price = round(total_fare / max(1, len(seat_rows) + len(ret_seat_rows)), 2)
        for s in seat_rows:
            cursor.execute(
                """
                INSERT INTO reservations (
                    id_flight, id_account, id_seat, nbr_luggages, weight,
                    booking_reference, status, created_at, expires_at, total_price
                )
                VALUES (?, ?, ?, ?, ?, ?, 'PENDING_PAYMENT', ?, ?, ?)
                """,
                (flight_id, account_id, s["id"], nbr_luggages, weight, booking_ref, created_str, expires_str, per_seat_price),
            )
        for rs in ret_seat_rows:
            cursor.execute(
                """
                INSERT INTO reservations (
                    id_flight, id_account, id_seat, nbr_luggages, weight,
                    booking_reference, status, created_at, expires_at, total_price
                )
                VALUES (?, ?, ?, 0, 0, ?, 'PENDING_PAYMENT', ?, ?, ?)
                """,
                (int(return_flight_id), account_id, rs["id"], booking_ref, created_str, expires_str, per_seat_price),
            )

        seat_codes = [f"{s['column']}{s['row']}" for s in seat_rows]
        ret_codes = [f"{s['column']}{s['row']}" for s in ret_seat_rows]

        log_audit_event(
            cursor,
            event_type="LOCK_SUCCESS",
            result="LOCKED",
            actor_id=account_id,
            airline_id=airline_id,
            flight_id=flight_id,
            seat_codes=",".join(seat_codes + ret_codes),
            reservation_ref=booking_ref,
            details=f"Locked {len(seat_codes) + len(ret_codes)} seat(s) for {lock_mins} minutes.",
            ip_address=ip_address,
        )

        cursor.execute("COMMIT;")

        hold_info = {
            "bookingReference": booking_ref,
            "flightId": flight_id,
            "seatIds": sorted_seats,
            "returnFlightId": return_flight_id,
            "tripType": trip_type,
            "cabinClass": cabin_class,
            "expiresAt": expires_str,
            "secondsRemaining": lock_mins * 60,
            "totalAmount": total_fare,
            "fareBreakdown": fare_breakdown,
            "passengerData": passenger_data or [],
            "seatCodes": seat_codes,
            "returnSeatCodes": ret_codes,
        }
        return True, f"Seats locked for {lock_mins} minutes.", None, hold_info

    except sqlite3.IntegrityError as ie:
        try:
            cursor.execute("ROLLBACK;")
        except Exception:
            pass
        record_standalone_audit(
            event_type="LOCK_CONFLICT",
            result="REJECTED",
            actor_id=account_id,
            flight_id=flight_id,
            seat_codes=",".join(str(x) for x in sorted_seats),
            details=f"Unique constraint prevented double-booking: {ie}",
            ip_address=ip_address,
        )
        return False, "One or more selected seats were just locked by another traveler.", "SEAT_UNAVAILABLE", None
    except Exception as e:
        try:
            cursor.execute("ROLLBACK;")
        except Exception:
            pass
        return False, f"Seat holding failed: {str(e)}", "SERVER_ERROR", None
    finally:
        conn.close()


def extend_lock_atomic(booking_ref: str, account_id: int, ip_address: str = None):
    """Allows one controlled 2-minute extension for an active PENDING_PAYMENT hold."""
    cleanup_expired_holds()
    conn = get_db(isolation_level=None)
    cursor = conn.cursor()
    try:
        cursor.execute("BEGIN IMMEDIATE;")
        b = cursor.execute("SELECT * FROM bookings WHERE booking_reference = ?", (booking_ref,)).fetchone()
        if not b:
            cursor.execute("ROLLBACK;")
            return False, "Booking hold not found.", "NOT_FOUND", None
        if b["id_account"] != account_id:
            cursor.execute("ROLLBACK;")
            return False, "Access denied.", "FORBIDDEN", None
        if b["status"] != "PENDING_PAYMENT" or is_expired(b["expires_at"]):
            cursor.execute("ROLLBACK;")
            return False, "Reservation lock has already expired or completed.", "RESERVATION_EXPIRED", None
        if int(b["lock_extensions"] or 0) >= Config.MAX_LOCK_EXTENSIONS:
            cursor.execute("ROLLBACK;")
            return False, "Maximum lock extension limit (1) reached.", "EXTENSION_LIMIT_REACHED", None

        cur_exp = parse_dt_utc(b["expires_at"]) or datetime.utcnow()
        new_exp = cur_exp + timedelta(minutes=Config.SEAT_EXTENSION_MINUTES)
        new_exp_str = new_exp.strftime("%Y-%m-%d %H:%M:%S")

        cursor.execute(
            "UPDATE bookings SET expires_at = ?, lock_extensions = COALESCE(lock_extensions, 0) + 1 WHERE booking_reference = ?",
            (new_exp_str, booking_ref),
        )
        cursor.execute("UPDATE reservations SET expires_at = ? WHERE booking_reference = ?", (new_exp_str, booking_ref))
        log_audit_event(
            cursor,
            event_type="LOCK_EXTENDED",
            result="SUCCESS",
            actor_id=account_id,
            flight_id=b["id_flight"],
            reservation_ref=booking_ref,
            details=f"Extended seat lock by {Config.SEAT_EXTENSION_MINUTES} minutes.",
            ip_address=ip_address,
        )
        cursor.execute("COMMIT;")

        remaining = max(0, int((new_exp - datetime.utcnow()).total_seconds()))
        return True, f"Seat lock extended by {Config.SEAT_EXTENSION_MINUTES} minutes.", None, {
            "bookingReference": booking_ref,
            "expiresAt": new_exp_str,
            "secondsRemaining": remaining,
        }
    except Exception as e:
        try:
            cursor.execute("ROLLBACK;")
        except Exception:
            pass
        return False, str(e), "SERVER_ERROR", None
    finally:
        conn.close()


def _generate_unique_pnr(cursor) -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    for _ in range(25):
        candidate = "".join(secrets.choice(alphabet) for _ in range(6))
        if not cursor.execute("SELECT 1 FROM bookings WHERE pnr_code = ?", (candidate,)).fetchone():
            return candidate
    return secrets.token_hex(3).upper()


def _generate_unique_ticket_number(cursor) -> str:
    for _ in range(25):
        num = f"997-{secrets.randbelow(8999999999) + 1000000000}"
        if not cursor.execute("SELECT 1 FROM tickets WHERE ticket_number = ?", (num,)).fetchone():
            return num
    return f"997-{int(datetime.utcnow().timestamp())}"


def _to_minor_units(amount_val) -> int:
    from decimal import Decimal, ROUND_HALF_UP
    d = Decimal(str(amount_val if amount_val is not None else "0")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return int(d * 100)


def _extract_passengers_for_booking(booking_row, seat_codes: list) -> list:
    pax_entries = []
    fb_pax = []
    if booking_row["fare_breakdown"]:
        try:
            fb_pax = json.loads(booking_row["fare_breakdown"]).get("passengerFares") or []
        except Exception:
            fb_pax = []

    if booking_row["passenger_data"]:
        try:
            raw_list = json.loads(booking_row["passenger_data"])
            seat_idx = 0
            for idx, p in enumerate(raw_list, start=1):
                nm = p.get("fullName") or f"{p.get('title', '')} {p.get('firstName', '')} {p.get('lastName', '')}".strip()
                ptype = str(p.get("type") or p.get("passengerType") or "adult").lower()
                has_seat = bool(p.get("hasOwnSeat", p.get("hasSeat", "infant" not in ptype or p.get("seatId") is not None)))
                fb_item = fb_pax[idx - 1] if (idx - 1) < len(fb_pax) else {}
                assigned = p.get("seatCode") or fb_item.get("seatCode") or ""
                if not assigned or assigned == "Unassigned":
                    if "infant" in ptype and not has_seat:
                        assigned = "Lap Infant – No Separate Seat"
                    elif seat_idx < len(seat_codes):
                        assigned = seat_codes[seat_idx]
                        seat_idx += 1
                    else:
                        assigned = seat_codes[0] if seat_codes else "Assigned"
                pax_entries.append({
                    "passenger_index": idx,
                    "name": nm or fb_item.get("label") or f"Passenger {idx}",
                    "seat_code": assigned,
                    "cabin_class": p.get("seatClass") or fb_item.get("seatClass") or booking_row["cabin_class"] or "Economy",
                    "type": ptype,
                    "has_own_seat": has_seat,
                })
        except Exception:
            pax_entries = []
    if not pax_entries:
        # Fallback: 1 ticket per occupied seat or single primary passenger
        if seat_codes and len(seat_codes) > 1:
            for idx, sc in enumerate(seat_codes, start=1):
                fb_item = fb_pax[idx - 1] if (idx - 1) < len(fb_pax) else {}
                pax_entries.append({
                    "passenger_index": idx,
                    "name": fb_item.get("label") or f"Passenger {idx}",
                    "seat_code": sc,
                    "cabin_class": fb_item.get("seatClass") or booking_row["cabin_class"] or "Economy",
                    "type": fb_item.get("passengerType") or "adult",
                })
        else:
            fb_item = fb_pax[0] if fb_pax else {}
            pax_entries.append({
                "passenger_index": 1,
                "name": fb_item.get("label") or "Passenger",
                "seat_code": ", ".join(seat_codes) or "Assigned",
                "cabin_class": fb_item.get("seatClass") or booking_row["cabin_class"] or "Economy",
                "type": fb_item.get("passengerType") or "adult",
            })
    return pax_entries


def _issue_tickets_and_qr_in_tx(cursor, booking, pnr_code: str, seat_codes: list, now_iso: str, issue_qr: bool = True):
    """Issues per-passenger e-tickets, segment records, QR tokens (only if issued), and notifications."""
    from fly.services import qr_service

    booking_ref = booking["booking_reference"]
    is_dom = (booking["depCountry"] == "Bangladesh" and booking["arrCountry"] == "Bangladesh")
    bpol = get_baggage_policy(booking["id_airline"], is_dom, cursor=cursor)
    baggage_str = f"Check-in: {bpol['included_checked_kg']} kg ({bpol['included_pieces']} pc) • Cabin: {bpol['cabin_kg']} kg"
    if int(booking["nbr_luggages"] or 0) > 0:
        baggage_str += f" + {booking['nbr_luggages']} extra pc"

    pax_entries = _extract_passengers_for_booking(booking, seat_codes)
    issuance_state = "ISSUED" if issue_qr else "TICKETING_PENDING"
    fare_family = (booking["fare_family"] if "fare_family" in booking.keys() and booking["fare_family"] else "STANDARD")
    fee_ver = (booking["fee_policy_version"] if "fee_policy_version" in booking.keys() and booking["fee_policy_version"] else "FLY-POL-V1")
    is_test = int(booking["is_test_booking"]) if "is_test_booking" in booking.keys() and booking["is_test_booking"] is not None else 1

    # Segment rows (outbound + optional return / multi-leg)
    flight_legs = []
    main_leg = cursor.execute(
        """
        SELECT f.id, f.dep_datetime, f.arr_datetime, da.IATA as origin_iata, aa.IATA as dest_iata
        FROM flights f
        JOIN airports da ON f.dep_airport = da.id
        JOIN airports aa ON f.arr_airport = aa.id
        WHERE f.id = ?
        """,
        (booking["id_flight"],),
    ).fetchone()
    if main_leg:
        flight_legs.append(dict(main_leg))
    if booking["return_flight_id"]:
        ret_leg = cursor.execute(
            """
            SELECT f.id, f.dep_datetime, f.arr_datetime, da.IATA as origin_iata, aa.IATA as dest_iata
            FROM flights f
            JOIN airports da ON f.dep_airport = da.id
            JOIN airports aa ON f.arr_airport = aa.id
            WHERE f.id = ?
            """,
            (int(booking["return_flight_id"]),),
        ).fetchone()
        if ret_leg:
            flight_legs.append(dict(ret_leg))

    issued_numbers = []
    qr_urls = []
    for pax in pax_entries:
        t_num = _generate_unique_ticket_number(cursor) if issue_qr else f"PEND-{booking_ref}-{pax['passenger_index']}"
        placeholder_digest = hashlib.sha256(f"{booking_ref}:{pax['passenger_index']}:{secrets.token_hex(8)}".encode()).hexdigest()
        cursor.execute(
            """
            INSERT INTO tickets (
                ticket_number, pnr_code, booking_reference, id_account, id_flight, id_airline,
                passenger_name, passenger_index, seat_codes, cabin_class, baggage_allowance,
                verification_token, status, issuance_state, checkin_status, is_test_ticket,
                fare_family, provider_name, airline_pnr, fee_policy_version, issued_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ISSUED', ?, 'NOT_CHECKED_IN', ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                t_num,
                pnr_code,
                booking_ref,
                booking["id_account"],
                booking["id_flight"],
                booking["id_airline"],
                pax["name"],
                pax["passenger_index"],
                pax["seat_code"],
                pax.get("cabin_class") or booking["cabin_class"] or "Economy",
                baggage_str,
                placeholder_digest,
                issuance_state,
                is_test,
                fare_family,
                Config.FLIGHT_PROVIDER_ACTIVE,
                pnr_code,
                fee_ver,
                now_iso if issue_qr else "PENDING",
                now_iso,
            ),
        )
        t_id = cursor.lastrowid
        for seg_idx, leg in enumerate(flight_legs, start=1):
            cursor.execute(
                """
                INSERT INTO ticket_segments (
                    ticket_id, booking_reference, id_flight, segment_order,
                    origin_iata, dest_iata, dep_datetime, arr_datetime,
                    coupon_status, seat_code, cabin_class
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?)
                """,
                (
                    t_id,
                    booking_ref,
                    leg["id"],
                    seg_idx,
                    leg["origin_iata"],
                    leg["dest_iata"],
                    leg["dep_datetime"],
                    leg["arr_datetime"],
                    pax["seat_code"] if seg_idx == 1 else "Assigned",
                    pax.get("cabin_class") or booking["cabin_class"] or "Economy",
                ),
            )
        if issue_qr:
            raw_tok, vurl, _ = qr_service.issue_qr_for_ticket(
                cursor, t_id, issuance_state="ISSUED", is_test_ticket=bool(is_test)
            )
            if vurl:
                qr_urls.append(vurl)
        issued_numbers.append(t_num)

    # Notification outbox entry (A3: dispatch e-ticket notification upon genuine issuance)
    if issue_qr:
        cursor.execute(
            """
            INSERT INTO notification_outbox (
                booking_reference, recipient_email, channel, subject, body_summary, status, metadata_json, created_at
            )
            VALUES (?, ?, 'EMAIL', ?, ?, 'DISPATCHED_LOCAL_OUTBOX', ?, ?)
            """,
            (
                booking_ref,
                booking["contact_email"] or "",
                f"FLY E-Ticket Issued — PNR {pnr_code}",
                f"Issued {len(issued_numbers)} e-ticket(s) ({', '.join(issued_numbers)}). Verification links & PDF available.",
                json.dumps({"ticketNumbers": issued_numbers, "verifyUrls": qr_urls}),
                now_iso,
            ),
        )
    return issued_numbers


def issue_deferred_tickets_atomic(booking_ref: str, actor_id: int = None, ip_address: str = None):
    """Transitions a TICKETING_PENDING / AWAITING_ISSUANCE booking to confirmed ISSUED tickets & QRs."""
    from fly.services import qr_service
    conn = get_db(isolation_level=None)
    cursor = conn.cursor()
    try:
        cursor.execute("BEGIN IMMEDIATE;")
        now_iso = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        booking = cursor.execute(
            """
            SELECT b.*, f.id_airline, da.country as depCountry, aa.country as arrCountry
            FROM bookings b
            JOIN flights f ON b.id_flight = f.id
            JOIN airports da ON f.dep_airport = da.id
            JOIN airports aa ON f.arr_airport = aa.id
            WHERE b.booking_reference = ? OR UPPER(b.pnr_code) = UPPER(?)
            """,
            (booking_ref, booking_ref),
        ).fetchone()
        if not booking:
            cursor.execute("ROLLBACK;")
            return False, "Booking not found.", "NOT_FOUND", None

        ref = booking["booking_reference"]
        if booking["status"] not in ("TICKETING_PENDING", "CONFIRMED"):
            cursor.execute("ROLLBACK;")
            return False, f"Cannot issue tickets for booking in status {booking['status']}.", "INVALID_STATE", None

        paid = cursor.execute(
            "SELECT 1 FROM payments WHERE booking_reference = ? AND status = 'CAPTURED'",
            (ref,),
        ).fetchone()
        if not paid:
            cursor.execute("ROLLBACK;")
            return False, "Cannot issue tickets before captured payment is verified.", "PAYMENT_REQUIRED", None

        pending_rows = cursor.execute(
            "SELECT * FROM tickets WHERE booking_reference = ? AND COALESCE(issuance_state, status) != 'ISSUED'",
            (ref,),
        ).fetchall()
        issued_nums = []
        for row in pending_rows:
            t_num = _generate_unique_ticket_number(cursor) if str(row["ticket_number"]).startswith("PEND-") else row["ticket_number"]
            cursor.execute(
                "UPDATE tickets SET ticket_number = ?, status = 'ISSUED', issuance_state = 'ISSUED', issued_at = ?, updated_at = ? WHERE id = ?",
                (t_num, now_iso, now_iso, row["id"]),
            )
            qr_service.issue_qr_for_ticket(cursor, row["id"], issuance_state="ISSUED", is_test_ticket=bool(row["is_test_ticket"]))
            issued_nums.append(t_num)

        cursor.execute("UPDATE bookings SET status = 'CONFIRMED', issuance_status = 'ISSUED' WHERE booking_reference = ?", (ref,))
        log_audit_event(
            cursor,
            event_type="DEFERRED_TICKETS_ISSUED",
            result="ISSUED",
            actor_id=actor_id,
            airline_id=booking["id_airline"],
            flight_id=booking["id_flight"],
            reservation_ref=ref,
            details=f"Issued deferred e-tickets: {', '.join(issued_nums)}",
            ip_address=ip_address,
        )
        cursor.execute("COMMIT;")
        return True, "Tickets issued and QR credentials generated.", None, get_ticket_data(ref)
    except Exception as exc:
        try:
            cursor.execute("ROLLBACK;")
        except Exception:
            pass
        return False, str(exc), "SERVER_ERROR", None
    finally:
        conn.close()


def confirm_payment_atomic(
    booking_ref: str,
    account_id: int,
    payment_method: str = "SIMULATED_CARD",
    transaction_ref: str = None,
    idempotency_key: str = None,
    scenario: str = "SIMULATE_SUCCESS",
    issuance_scenario: str = "ISSUED_IMMEDIATELY",
    ip_address: str = None,
    otp_code: str = None,
    accept_price_change: bool = False,
):
    """
    Idempotently processes payment scenarios:
      - SIMULATE_SUCCESS + ISSUED_IMMEDIATELY: Captures payment, records ledger, issues per-passenger tickets & cryptographic QR tokens.
      - SIMULATE_SUCCESS + DEFER_ISSUANCE: Captures payment & creates PNR, sets TICKETING_PENDING with NO QR until airline confirms issuance.
      - SIMULATE_FAILURE: Logs failure, cancels hold & releases seats immediately.
      - SIMULATE_TIMEOUT: Logs timeout, expires hold & releases seats immediately.
    """
    cleanup_expired_holds()
    conn = get_db(isolation_level=None)
    cursor = conn.cursor()

    try:
        cursor.execute("BEGIN IMMEDIATE;")
        now_dt = datetime.utcnow()
        now_iso = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        idem_key = (idempotency_key or f"AUTO-{booking_ref}").strip()

        # 1. Idempotency check in payments table
        prior_pay = cursor.execute("SELECT * FROM payments WHERE idempotency_key = ?", (idem_key,)).fetchone()
        if prior_pay:
            if prior_pay["status"] == "CAPTURED":
                cursor.execute("COMMIT;")
                ticket = get_ticket_data(prior_pay["booking_reference"])
                return True, "Payment already processed (idempotent replay).", None, {
                    "alreadyConfirmed": True,
                    "bookingReference": prior_pay["booking_reference"],
                    "paymentRef": prior_pay["transaction_ref"],
                    "pnrCode": ticket.get("pnrCode") if ticket else None,
                    "ticket": ticket,
                }
            cursor.execute("COMMIT;")
            return False, f"Duplicate payment attempt blocked (prior result: {prior_pay['status']}).", "DUPLICATE_PAYMENT_ATTEMPT", None

        booking = cursor.execute(
            """
            SELECT b.*, f.id_airline, da.country as depCountry, aa.country as arrCountry
            FROM bookings b
            JOIN flights f ON b.id_flight = f.id
            JOIN airports da ON f.dep_airport = da.id
            JOIN airports aa ON f.arr_airport = aa.id
            WHERE b.booking_reference = ?
            """,
            (booking_ref,),
        ).fetchone()

        if not booking:
            cursor.execute("ROLLBACK;")
            return False, "Booking not found.", "NOT_FOUND", None

        # 2. Strict ownership & airline isolation check
        acc = cursor.execute("SELECT role, id_airline FROM accounts WHERE id = ?", (account_id,)).fetchone()
        role = (acc["role"] if acc and acc["role"] else "PASSENGER").upper()
        if role == "PASSENGER" and booking["id_account"] != account_id:
            cursor.execute("ROLLBACK;")
            return False, "Access denied: You cannot pay for another customer's booking.", "FORBIDDEN", None
        if role == "AIRLINE_ADMIN" and booking["id_airline"] != acc["id_airline"]:
            cursor.execute("ROLLBACK;")
            return False, "Access denied: Booking belongs to another airline.", "FORBIDDEN", None

        # 3. Already confirmed idempotency
        if booking["status"] in ("CONFIRMED", "TICKETING_PENDING"):
            cursor.execute("COMMIT;")
            ticket = get_ticket_data(booking_ref)
            return True, "Payment already confirmed for this reservation.", None, {
                "alreadyConfirmed": True,
                "bookingReference": booking_ref,
                "pnrCode": booking["pnr_code"],
                "ticket": ticket,
            }

        # 4. Expiration check (rejects delayed callbacks!)
        if booking["status"] == "EXPIRED" or is_expired(booking["expires_at"]):
            cursor.execute("UPDATE bookings SET status = 'EXPIRED' WHERE booking_reference = ?", (booking_ref,))
            cursor.execute("UPDATE reservations SET status = 'EXPIRED' WHERE booking_reference = ?", (booking_ref,))
            log_audit_event(
                cursor,
                event_type="PAYMENT_EXPIRED_REJECTED",
                result="EXPIRED",
                actor_id=account_id,
                airline_id=booking["id_airline"],
                flight_id=booking["id_flight"],
                reservation_ref=booking_ref,
                details="Payment rejected because seat lock expired.",
                ip_address=ip_address,
            )
            cursor.execute("COMMIT;")
            return False, "Seat lock has expired. Seats were released back to inventory.", "RESERVATION_EXPIRED", None

        if booking["status"] in ("CANCELLED", "REFUNDED"):
            cursor.execute("ROLLBACK;")
            return False, "This reservation was already cancelled.", "CANCELLED", None

        scen = (scenario or "SIMULATE_SUCCESS").strip().upper()
        txn_ref = transaction_ref or f"TXN-{int(now_dt.timestamp())}-{secrets.token_hex(3).upper()}"

        # 5. Handle Simulated Failure or Timeout
        if scen == "SIMULATE_FAILURE":
            cursor.execute(
                """
                INSERT INTO payments (booking_reference, id_account, idempotency_key, amount, currency, payment_method, scenario, status, transaction_ref, error_message, created_at)
                VALUES (?, ?, ?, ?, 'BDT', ?, ?, 'FAILED', ?, 'Simulated gateway decline', ?)
                """,
                (booking_ref, account_id, idem_key, booking["total_amount"], payment_method, scen, txn_ref, now_iso),
            )
            cursor.execute("UPDATE bookings SET status = 'CANCELLED', cancelled_at = ?, cancellation_reason = 'Payment failed' WHERE booking_reference = ?", (now_iso, booking_ref))
            cursor.execute("UPDATE reservations SET status = 'CANCELLED' WHERE booking_reference = ?", (booking_ref,))
            log_audit_event(
                cursor,
                event_type="PAYMENT_FAILED",
                result="FAILED",
                actor_id=account_id,
                airline_id=booking["id_airline"],
                flight_id=booking["id_flight"],
                reservation_ref=booking_ref,
                details="Simulated payment failure; temporary seat lock released.",
                ip_address=ip_address,
            )
            cursor.execute("COMMIT;")
            try:
                from fly.services import email_service
                email_service.trigger_payment_failed(
                    booking_ref,
                    failure_status="FAILED",
                    failure_reason="Payment declined by gateway. Your temporary seat hold has been released.",
                    attempt_key=f"payfail:{booking_ref}:{txn_ref}",
                )
            except Exception:
                pass
            return False, "Simulated payment declined by gateway. Reserved seats were released.", "PAYMENT_FAILED", None

        if scen == "SIMULATE_TIMEOUT":
            cursor.execute(
                """
                INSERT INTO payments (booking_reference, id_account, idempotency_key, amount, currency, payment_method, scenario, status, transaction_ref, error_message, created_at)
                VALUES (?, ?, ?, ?, 'BDT', ?, ?, 'TIMEOUT', ?, 'Simulated gateway timeout', ?)
                """,
                (booking_ref, account_id, idem_key, booking["total_amount"], payment_method, scen, txn_ref, now_iso),
            )
            cursor.execute("UPDATE bookings SET status = 'EXPIRED' WHERE booking_reference = ?", (booking_ref,))
            cursor.execute("UPDATE reservations SET status = 'EXPIRED' WHERE booking_reference = ?", (booking_ref,))
            log_audit_event(
                cursor,
                event_type="PAYMENT_TIMEOUT",
                result="EXPIRED",
                actor_id=account_id,
                airline_id=booking["id_airline"],
                flight_id=booking["id_flight"],
                reservation_ref=booking_ref,
                details="Simulated payment timeout; temporary seat lock expired and released.",
                ip_address=ip_address,
            )
            cursor.execute("COMMIT;")
            try:
                from fly.services import email_service
                email_service.trigger_payment_failed(
                    booking_ref,
                    failure_status="TIMEOUT",
                    failure_reason="Payment verification timed out before gateway confirmation.",
                    attempt_key=f"payfail:{booking_ref}:{txn_ref}",
                )
            except Exception:
                pass
            return False, "Simulated payment gateway timed out. Seats released back to inventory.", "PAYMENT_TIMEOUT", None

        # 6. Verify seats remain held and revalidate authoritative DB fare before OTP & payment capture
        held_seats = cursor.execute(
            """
            SELECT r.id_seat, r.status, s.column, s.row, s.type
            FROM reservations r
            JOIN seats s ON r.id_seat = s.id
            WHERE r.booking_reference = ? AND r.id_flight = ?
              AND r.status IN ('PENDING_PAYMENT', 'HELD', 'LOCKED')
            ORDER BY r.id ASC
            """,
            (booking_ref, booking["id_flight"]),
        ).fetchall()
        if not held_seats:
            cursor.execute("ROLLBACK;")
            return False, "One or more reserved seats became unavailable prior to payment.", "SEAT_UNAVAILABLE", None

        # Recompute live fare against current DB flight pricing & locked seats
        ex_data = {}
        if booking["extras_data"]:
            try:
                ex_data = json.loads(booking["extras_data"]) or {}
            except Exception:
                ex_data = {}
        stored_pax = []
        if booking["passenger_data"]:
            try:
                stored_pax = json.loads(booking["passenger_data"]) or []
            except Exception:
                stored_pax = []
        all_fids = [int(booking["id_flight"])]
        if booking["return_flight_id"]:
            all_fids.append(int(booking["return_flight_id"]))
        a_cnt = sum(1 for p in stored_pax if "adult" in str(p.get("type") or "adult").lower()) or max(1, len(held_seats))
        c_cnt = sum(1 for p in stored_pax if "child" in str(p.get("type") or "").lower())
        i_cnt = sum(1 for p in stored_pax if "infant" in str(p.get("type") or "").lower())
        si_cnt = sum(1 for p in stored_pax if "infant" in str(p.get("type") or "").lower() and bool(p.get("hasOwnSeat", p.get("hasSeat", p.get("seatId") is not None))))
        has_exp_sids = any(p.get("seatId") is not None for p in stored_pax)

        recalc_fb = calculate_fare_breakdown(
            flight_ids=all_fids,
            cabin_class=booking["cabin_class"] or "Economy",
            adults=a_cnt,
            children=c_cnt,
            infants=i_cnt,
            luggage_count=int(booking["nbr_luggages"] or 0),
            luggage_weight=float(booking["weight"] or 0.0),
            meal_fee=float(ex_data.get("mealFee") or 0.0),
            insurance=bool(ex_data.get("insurance", False)),
            promo_code=booking["promo_code"],
            seat_ids=[hs["id_seat"] for hs in held_seats],
            passenger_assignments=stored_pax if has_exp_sids else None,
            seated_infants=si_cnt if stored_pax else None,
        )
        recalc_total = float(recalc_fb["totalPayable"])
        locked_total = float(booking["total_amount"] or 0.0)
        booking_fb_json = booking["fare_breakdown"]
        charge_total = locked_total
        if abs(recalc_total - locked_total) > 2.0:
            if not accept_price_change:
                cursor.execute("ROLLBACK;")
                return (
                    False,
                    f"Flight fare updated from ৳{int(locked_total):,} to ৳{int(recalc_total):,} prior to payment. Please review and confirm.",
                    "FARE_CHANGED",
                    {
                        "previousAmount": locked_total,
                        "updatedAmount": recalc_total,
                        "fareBreakdown": recalc_fb,
                    },
                )
            charge_total = recalc_total
            booking_fb_json = json.dumps(recalc_fb)
            cursor.execute(
                "UPDATE bookings SET total_amount = ?, fare_breakdown = ? WHERE booking_reference = ?",
                (charge_total, booking_fb_json, booking_ref),
            )

        # Verify Email OTP, then capture payment + PNR + ledger + issue tickets/QR
        from fly.services import otp_service
        otp_ok, otp_err, otp_code_err, commit_counter = otp_service.verify_and_consume_otp_in_tx(
            cursor, booking_ref, otp_code, account_id, ip_address=ip_address
        )
        if not otp_ok:
            log_audit_event(
                cursor,
                event_type="PAYMENT_OTP_REJECTED",
                result=otp_code_err or "INVALID_OTP",
                actor_id=account_id,
                airline_id=booking["id_airline"],
                flight_id=booking["id_flight"],
                reservation_ref=booking_ref,
                details=otp_err or "Payment OTP validation failed.",
                ip_address=ip_address,
            )
            if commit_counter:
                cursor.execute("COMMIT;")
            else:
                cursor.execute("ROLLBACK;")
            return False, otp_err, otp_code_err, None

        defer_issue = (str(issuance_scenario or "").strip().upper() == "DEFER_ISSUANCE")
        pnr_code = booking["pnr_code"] or _generate_unique_pnr(cursor)
        target_b_status = "TICKETING_PENDING" if defer_issue else "CONFIRMED"
        target_iss_status = "TICKETING_PENDING" if defer_issue else "ISSUED"

        cursor.execute(
            """
            UPDATE bookings
            SET status = 'CONFIRMED', issuance_status = ?, pnr_code = ?, payment_ref = ?, payment_method = ?, paid_at = ?, idempotency_key = ?
            WHERE booking_reference = ?
            """,
            (target_iss_status, pnr_code, txn_ref, payment_method, now_iso, idem_key, booking_ref),
        )
        cursor.execute(
            "UPDATE reservations SET status = 'CONFIRMED', payment_ref = ? WHERE booking_reference = ? AND status IN ('PENDING_PAYMENT', 'HELD', 'LOCKED')",
            (txn_ref, booking_ref),
        )
        cursor.execute(
            """
            INSERT INTO payments (booking_reference, id_account, idempotency_key, amount, currency, payment_method, scenario, status, transaction_ref, created_at)
            VALUES (?, ?, ?, ?, 'BDT', ?, ?, 'CAPTURED', ?, ?)
            """,
            (booking_ref, account_id, idem_key, charge_total, payment_method, scen, txn_ref, now_iso),
        )

        # Immutable Ledger Credit Entry (exact integer minor units / paisa)
        cursor.execute(
            """
            INSERT INTO financial_ledger_entries (
                entry_ref, booking_reference, entry_type, direction, amount_minor, currency,
                original_currency, fx_rate, reference_id, description, created_by, created_at
            )
            VALUES (?, ?, 'PAYMENT_CAPTURE', 'CREDIT', ?, 'BDT', 'BDT', '1.0000', ?, ?, ?, ?)
            """,
            (
                f"LED-PAY-{secrets.token_hex(4).upper()}",
                booking_ref,
                _to_minor_units(charge_total),
                txn_ref,
                f"Captured payment via {payment_method} for PNR {pnr_code}",
                account_id,
                now_iso,
            ),
        )

        if booking["promo_code"]:
            cursor.execute(
                "UPDATE promo_codes SET used_count = used_count + 1 WHERE UPPER(code) = ? AND used_count < usage_limit AND is_active = 1",
                (booking["promo_code"].upper(),),
            )

        seats = cursor.execute(
            """
            SELECT s.column, s.row, s.type
            FROM reservations r
            JOIN seats s ON r.id_seat = s.id
            WHERE r.booking_reference = ? AND r.id_flight = ? AND r.status = 'CONFIRMED'
            ORDER BY r.id ASC
            """,
            (booking_ref, booking["id_flight"]),
        ).fetchall()
        seat_codes = [f"{s['column']}{s['row']}" for s in seats]
        seat_codes_str = ", ".join(seat_codes) or "Assigned"

        issued_nums = _issue_tickets_and_qr_in_tx(
            cursor, booking, pnr_code, seat_codes, now_iso, issue_qr=(not defer_issue)
        )

        log_audit_event(
            cursor,
            event_type="BOOKING_CONFIRMED" if not defer_issue else "BOOKING_TICKETING_PENDING",
            result=target_b_status,
            actor_id=account_id,
            airline_id=booking["id_airline"],
            flight_id=booking["id_flight"],
            seat_codes=seat_codes_str,
            reservation_ref=booking_ref,
            details=f"PNR {pnr_code} {'issued tickets ' + ','.join(issued_nums) if not defer_issue else 'awaiting airline ticket issuance (no QR generated)'}.",
            ip_address=ip_address,
        )

        cursor.execute("COMMIT;")

        ticket = get_ticket_data(booking_ref)
        if not defer_issue and ticket and ticket.get("contactEmail") and not Config.is_smtp_configured():
            try:
                otp_service.send_booking_confirmation_email(
                    recipient_email=ticket["contactEmail"],
                    customer_name=ticket.get("passengerName") or "Passenger",
                    booking_ref=booking_ref,
                    pnr_code=pnr_code,
                    route_text=f"{ticket.get('depCity')} ({ticket.get('depIATA')}) -> {ticket.get('arrCity')} ({ticket.get('arrIATA')})",
                    dep_datetime=ticket.get("depDateTime") or "",
                    fare_breakdown=ticket.get("fareBreakdown") or {},
                    total_amount=charge_total,
                    ticket_numbers=issued_nums,
                )
            except Exception:
                pass
        try:
            from fly.services import email_service
            email_service.trigger_booking_confirmation_and_eticket(booking_ref)
        except Exception:
            pass
        msg = "Payment confirmed and e-ticket issued." if not defer_issue else "Payment captured; booking is awaiting airline ticket issuance (QR withheld until issued)."
        return True, msg, None, {
            "bookingReference": booking_ref,
            "pnrCode": pnr_code,
            "paymentRef": txn_ref,
            "paidAt": now_iso,
            "status": target_b_status,
            "ticket": ticket,
        }

    except sqlite3.IntegrityError:
        try:
            cursor.execute("ROLLBACK;")
        except Exception:
            pass
        return False, "Payment could not be completed due to a seat reservation conflict.", "CONFLICT", None
    except Exception:
        try:
            cursor.execute("ROLLBACK;")
        except Exception:
            pass
        return False, "Payment confirmation failed due to an unexpected server error.", "SERVER_ERROR", None
    finally:
        conn.close()


def get_ticket_data(ref_or_pnr: str, ticket_id: int = None):
    """Retrieves full per-passenger tickets, segments, & in-memory QR URLs (never exposes plaintext tokens on non-ISSUED tickets)."""
    from fly.services import qr_service

    key = (ref_or_pnr or "").strip()
    if not key:
        return None

    conn = get_db()
    cursor = conn.cursor()

    b = cursor.execute(
        """
        SELECT b.*,
               a.username, a.emailAddress, a.display_name,
               p.firstName, p.lastName,
               f.id as flightId, f.flight_number, f.aircraft_model, f.dep_datetime, f.arr_datetime,
               f.first_price, f.business_price, f.economy_price,
               al.id as airlineId, al.name as airlineName, al.IATA as airlineIATA,
               da.name as depAirportName, da.IATA as depIATA, da.city as depCity, da.country as depCountry,
               aa.name as arrAirportName, aa.IATA as arrIATA, aa.city as arrCity, aa.country as arrCountry
        FROM bookings b
        JOIN accounts a ON b.id_account = a.id
        LEFT JOIN passengers p ON a.id_passenger = p.id
        JOIN flights f ON b.id_flight = f.id
        JOIN airLines al ON f.id_airline = al.id
        JOIN airports da ON f.dep_airport = da.id
        JOIN airports aa ON f.arr_airport = aa.id
        WHERE b.booking_reference = ? OR UPPER(b.pnr_code) = UPPER(?)
           OR b.booking_reference IN (SELECT booking_reference FROM tickets WHERE ticket_number = ?)
        """,
        (key, key, key),
    ).fetchone()

    if not b:
        conn.close()
        return None

    t_rows = cursor.execute(
        "SELECT * FROM tickets WHERE booking_reference = ? ORDER BY passenger_index ASC, id ASC",
        (b["booking_reference"],),
    ).fetchall()
    selected_row = None
    if ticket_id is not None:
        selected_row = next((r for r in t_rows if int(r["id"]) == int(ticket_id)), None)
    if selected_row is None and t_rows:
        # Match by ticket_number if queried directly by ticket number
        selected_row = next((r for r in t_rows if r["ticket_number"] == key), t_rows[0])

    seats = cursor.execute(
        """
        SELECT s.id, s.column, s.row, s.type
        FROM reservations r
        JOIN seats s ON r.id_seat = s.id
        WHERE r.booking_reference = ? AND r.id_flight = ?
          AND (? IN ('CANCELLED', 'EXPIRED', 'REFUNDED') OR r.status != 'CANCELLED')
        ORDER BY r.id ASC
        """,
        (b["booking_reference"], b["id_flight"], b["status"]),
    ).fetchall()

    is_dom = (b["depCountry"] == "Bangladesh" and b["arrCountry"] == "Bangladesh")
    bpol = get_baggage_policy(b["airlineId"], is_dom, cursor=cursor)

    # Enrich each individual ticket record with segments and active QR credential (only when ISSUED / PARTIALLY_USED)
    enriched_tickets = []
    for tr in t_rows:
        segs = [
            dict(s)
            for s in cursor.execute(
                "SELECT * FROM ticket_segments WHERE ticket_id = ? ORDER BY segment_order ASC",
                (tr["id"],),
            ).fetchall()
        ]
        raw_tok, verify_url = qr_service.resolve_raw_token_for_ticket(cursor, tr)
        tr_dict = {
            "ticketId": tr["id"],
            "ticketNumber": tr["ticket_number"],
            "passengerName": tr["passenger_name"],
            "passengerIndex": tr["passenger_index"] if "passenger_index" in tr.keys() else 1,
            "seatCodes": tr["seat_codes"],
            "cabinClass": tr["cabin_class"],
            "baggageAllowance": tr["baggage_allowance"],
            "ticketStatus": tr["status"],
            "issuanceState": tr["issuance_state"] if "issuance_state" in tr.keys() and tr["issuance_state"] else tr["status"],
            "checkinStatus": tr["checkin_status"] if "checkin_status" in tr.keys() and tr["checkin_status"] else "NOT_CHECKED_IN",
            "checkedInAt": tr["checked_in_at"] if "checked_in_at" in tr.keys() else None,
            "isTestTicket": bool(tr["is_test_ticket"]) if "is_test_ticket" in tr.keys() and tr["is_test_ticket"] is not None else True,
            "fareFamily": tr["fare_family"] if "fare_family" in tr.keys() and tr["fare_family"] else "STANDARD",
            "verificationToken": raw_tok,
            "verifyUrl": verify_url,
            "qrSvg": qr_service.generate_qr_svg(verify_url, size=180) if verify_url else None,
            "segments": segs,
            "issuedAt": tr["issued_at"],
        }
        enriched_tickets.append(tr_dict)

    conn.close()

    lead_enriched = None
    if selected_row:
        lead_enriched = next((x for x in enriched_tickets if x["ticketId"] == selected_row["id"]), None)
    if not lead_enriched and enriched_tickets:
        lead_enriched = enriched_tickets[0]

    passenger_name = f"{b['firstName'] or ''} {b['lastName'] or ''}".strip()
    passenger_names = []
    if b["passenger_data"]:
        try:
            for p_item in json.loads(b["passenger_data"]):
                nm = p_item.get("fullName") or f"{p_item.get('title', '')} {p_item.get('firstName', '')} {p_item.get('lastName', '')}".strip()
                if nm:
                    passenger_names.append(nm)
        except Exception:
            pass
    if passenger_names:
        passenger_name = passenger_names[0]
    elif not passenger_name:
        passenger_name = b["display_name"] or b["username"]

    seat_codes = [f"{s['column']}{s['row']}" for s in seats]
    seat_class = b["cabin_class"] or (seats[0]["type"].capitalize() if seats else "Economy")
    f_num = b["flight_number"] or f"{b['airlineIATA']}-{100 + (b['flightId'] % 900)}"
    baggage_text = (lead_enriched["baggageAllowance"] if lead_enriched else None) or f"Check-in: {bpol['included_checked_kg']} kg ({bpol['included_pieces']} pc) • Cabin: {bpol['cabin_kg']} kg"

    return {
        "ticketId": lead_enriched["ticketId"] if lead_enriched else None,
        "bookingReference": b["booking_reference"],
        "pnrCode": b["pnr_code"] or (selected_row["pnr_code"] if selected_row else None),
        "ticketNumber": lead_enriched["ticketNumber"] if lead_enriched else None,
        "verificationToken": lead_enriched["verificationToken"] if lead_enriched else None,
        "verifyUrl": lead_enriched["verifyUrl"] if lead_enriched else None,
        "qrSvg": lead_enriched["qrSvg"] if lead_enriched else None,
        "ticketStatus": lead_enriched["ticketStatus"] if lead_enriched else b["status"],
        "issuanceState": lead_enriched["issuanceState"] if lead_enriched else b["status"],
        "checkinStatus": lead_enriched["checkinStatus"] if lead_enriched else "NOT_CHECKED_IN",
        "checkedInAt": lead_enriched["checkedInAt"] if lead_enriched else None,
        "isTestTicket": lead_enriched["isTestTicket"] if lead_enriched else True,
        "segments": lead_enriched["segments"] if lead_enriched else [],
        "tickets": enriched_tickets,
        "id_account": b["id_account"],
        "id_airline": b["airlineId"],
        "flightId": b["flightId"],
        "flightNumber": f_num,
        "aircraft": b["aircraft_model"] or "Boeing 737-800",
        "passengerName": lead_enriched["passengerName"] if lead_enriched else passenger_name,
        "passengerNames": passenger_names if passenger_names else [passenger_name],
        "contactEmail": b["contact_email"] or b["emailAddress"],
        "tripType": b["trip_type"] or "one_way",
        "fareFamily": b["fare_family"] if "fare_family" in b.keys() and b["fare_family"] else "STANDARD",
        "feePolicyVersion": b["fee_policy_version"] if "fee_policy_version" in b.keys() and b["fee_policy_version"] else "FLY-POL-V1",
        "fareBreakdown": json.loads(b["fare_breakdown"]) if b["fare_breakdown"] else None,
        "airlineName": b["airlineName"],
        "airlineIATA": b["airlineIATA"],
        "airlineId": b["airlineId"],
        "depAirportName": b["depAirportName"],
        "depIATA": b["depIATA"],
        "depCity": b["depCity"],
        "arrAirportName": b["arrAirportName"],
        "arrIATA": b["arrIATA"],
        "arrCity": b["arrCity"],
        "depDateTime": b["dep_datetime"],
        "arrDateTime": b["arr_datetime"],
        "seatNumbers": ", ".join(seat_codes) if seat_codes else "Assigned",
        "seatClass": seat_class,
        "baggageAllowance": baggage_text,
        "nbrLuggages": b["nbr_luggages"],
        "weight": b["weight"],
        "totalAmount": b["total_amount"],
        "discountAmount": b["discount_amount"] or 0,
        "promoCode": b["promo_code"],
        "paymentRef": b["payment_ref"],
        "paymentMethod": b["payment_method"],
        "paymentStatus": "PAID" if b["status"] in ("CONFIRMED", "TICKETING_PENDING") else b["status"],
        "status": b["status"],
        "gate": f"G{b['flightId'] % 12 + 1}",
        "terminal": f"T{b['flightId'] % 3 + 1}",
        "returnFlightId": b["return_flight_id"],
        "issuedAt": lead_enriched["issuedAt"] if lead_enriched else b["paid_at"],
    }


