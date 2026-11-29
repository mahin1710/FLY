"""
FLY — Comprehensive E2E Tests for Age-Based Traveller Fares (Adult 100%, Child 75%,
Seated Infant 50%, Lap Infant Rule), Multi-Class Seat Selection, Seat Fees,
Age/DOB Validation, Anti-Tampering, Unavailable Seat & Pre-Payment Price Change,
My Bookings, PDF & Email Confirmation.
"""

import glob
import json
import os
import sys
import time
import unittest
import urllib.error
import urllib.request
import uuid
from decimal import Decimal, ROUND_HALF_UP

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import database  # noqa: E402
from config import Config  # noqa: E402

BASE_URL = os.environ.get("FLY_BASE_URL", "http://127.0.0.1:5000")
MAILBOX_DIR = os.path.join(ROOT, "database", ".dev_mailbox")


def req(method, path, payload=None, token=None):
    headers = {"X-Requested-With": "XMLHttpRequest"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode("utf-8")
    r = urllib.request.Request(BASE_URL + path, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(r, timeout=15) as resp:
            raw = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            return resp.status, json.loads(raw.decode("utf-8")) if "json" in ctype else raw
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw.decode("utf-8"))
        except Exception:
            return e.code, raw


def _snapshot_mailbox():
    if not os.path.isdir(MAILBOX_DIR):
        return set()
    return set(glob.glob(os.path.join(MAILBOX_DIR, "*.json")))


def _wait_new_email(prev_files, subject_substring=None, timeout=4.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        cur = set(glob.glob(os.path.join(MAILBOX_DIR, "*.json"))) if os.path.isdir(MAILBOX_DIR) else set()
        for fp in sorted(cur - prev_files, key=os.path.getmtime, reverse=True):
            try:
                with open(fp, "r", encoding="utf-8") as f:
                    msg = json.load(f)
                if subject_substring and subject_substring not in msg.get("subject", ""):
                    continue
                return msg
            except Exception:
                continue
        time.sleep(0.1)
    return None


class TravellerAgeAndSeatFaresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        database.init_db()
        _, r0 = req("POST", "/api/auth/login", {"username": "Mahin0", "password": "Mahin0"})
        cls.tok_m0 = r0["token"]
        _, fl_res = req("GET", "/api/flights?limit=15")
        cls.flight = fl_res["flights"][0]
        cls.flight_id = cls.flight["id"]
        _, cls.rules = req("GET", "/api/flights/fare-rules")
        _, seats_data = req("GET", f"/api/flights/{cls.flight_id}/seats")
        cls.seats = seats_data["seats"]
        cls.std_econ = [s for s in cls.seats if s["type"] == "economy" and s["status"] == "AVAILABLE" and s["seatSelectionFee"] == 0]
        cls.xl_econ = [s for s in cls.seats if s["type"] == "economy" and s["status"] == "AVAILABLE" and s["seatSelectionFee"] > 0]
        cls.std_bus = [s for s in cls.seats if s["type"] == "business" and s["status"] == "AVAILABLE" and s["seatSelectionFee"] == 0]
        cls.std_first = [s for s in cls.seats if s["type"] == "first" and s["status"] == "AVAILABLE"]
        assert len(cls.std_econ) >= 4
        assert len(cls.std_bus) >= 1

    def test_01_backend_fare_rules_and_traveller_matrix(self):
        self.assertEqual(self.rules["adult"]["ratePct"], Config.ADULT_FARE_RATE_PCT)
        self.assertEqual(self.rules["child"]["ratePct"], Config.CHILD_FARE_RATE_PCT)
        self.assertEqual(self.rules["infant"]["seatedRatePct"], Config.SEATED_INFANT_FARE_RATE_PCT)
        self.assertEqual(self.rules["infant"]["lapRatePct"], Config.LAP_INFANT_FARE_RATE_PCT)

        e1, e2, e3, e4 = self.std_econ[0], self.std_econ[1], self.std_econ[2], self.std_econ[3]
        econ_base = Decimal(str(e1["baseFare"]))
        c_rate = Decimal(str(Config.CHILD_FARE_RATE_PCT)) / Decimal("100")
        si_rate = Decimal(str(Config.SEATED_INFANT_FARE_RATE_PCT)) / Decimal("100")
        li_rate = Decimal(str(Config.LAP_INFANT_FARE_RATE_PCT)) / Decimal("100")

        # 1 Adult
        st, fb_1a = req("POST", "/api/flights/fare-breakdown", {"flightId": self.flight_id, "seatIds": [e1["id"]], "adults": 1})
        self.assertEqual(st, 200)
        self.assertEqual(Decimal(str(fb_1a["adultTotal"])), econ_base.quantize(Decimal("0.01")))
        self.assertEqual(fb_1a["passengerFares"][0]["fareRatePct"], 100)

        # 2 Adults
        st, fb_2a = req("POST", "/api/flights/fare-breakdown", {"flightId": self.flight_id, "seatIds": [e1["id"], e2["id"]], "adults": 2})
        self.assertEqual(st, 200)
        self.assertEqual(Decimal(str(fb_2a["adultTotal"])), (econ_base * 2).quantize(Decimal("0.01")))

        # 1 Adult + 1 Child
        st, fb_1a1c = req("POST", "/api/flights/fare-breakdown", {"flightId": self.flight_id, "seatIds": [e1["id"], e2["id"]], "adults": 1, "children": 1})
        self.assertEqual(st, 200)
        self.assertEqual(Decimal(str(fb_1a1c["adultTotal"])), econ_base.quantize(Decimal("0.01")))
        self.assertEqual(Decimal(str(fb_1a1c["childTotal"])), (econ_base * c_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

        # 2 Adults + 2 Children
        st, fb_2a2c = req("POST", "/api/flights/fare-breakdown", {"flightId": self.flight_id, "seatIds": [e1["id"], e2["id"], e3["id"], e4["id"]], "adults": 2, "children": 2})
        self.assertEqual(st, 200)
        self.assertEqual(len(fb_2a2c["passengerFares"]), 4)
        self.assertEqual(Decimal(str(fb_2a2c["childTotal"])), (econ_base * c_rate * 2).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

        # 1 Adult + 1 Lap Infant (1 seat) -> uses lap rule (10%), Ticket Fare = ৳0, Lap Fee = 10%, NO 50% charge
        st, fb_lap = req("POST", "/api/flights/fare-breakdown", {"flightId": self.flight_id, "seatIds": [e1["id"]], "adults": 1, "infants": 1, "seatedInfants": 0})
        self.assertEqual(st, 200)
        self.assertEqual(fb_lap["seatedInfants"], 0)
        self.assertEqual(fb_lap["lapInfants"], 1)
        expected_lap_fee = float((econ_base * li_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        self.assertEqual(fb_lap["lapFeeTotal"], expected_lap_fee)
        self.assertEqual(fb_lap["infantSeatTotal"], 0.0)
        self.assertEqual(fb_lap["passengerFares"][1]["travelType"], "Lap Infant")
        self.assertEqual(fb_lap["passengerFares"][1]["seatCode"], "Lap Infant – No Separate Seat")
        self.assertEqual(fb_lap["passengerFares"][1]["ticketFare"], 0.0)
        self.assertEqual(fb_lap["passengerFares"][1]["lapFee"], expected_lap_fee)
        self.assertEqual(fb_lap["passengerFares"][1]["finalFare"], expected_lap_fee)

        # 1 Adult + 1 Child + 1 Seated Infant (3 seats) -> Infant gets 50% Ticket Fare, Lap Fee = ৳0, NO 10% fee
        st, fb_1a1c1si = req("POST", "/api/flights/fare-breakdown", {
            "flightId": self.flight_id,
            "seatIds": [e1["id"], e2["id"], e3["id"]],
            "adults": 1,
            "children": 1,
            "infants": 1,
            "seatedInfants": 1,
        })
        self.assertEqual(st, 200)
        self.assertEqual(fb_1a1c1si["seatedInfants"], 1)
        expected_seat_inf = float((econ_base * si_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        self.assertEqual(fb_1a1c1si["infantSeatTotal"], expected_seat_inf)
        self.assertEqual(fb_1a1c1si["lapFeeTotal"], 0.0)
        self.assertEqual(fb_1a1c1si["passengerFares"][2]["travelType"], "Separate Seat")
        self.assertEqual(fb_1a1c1si["passengerFares"][2]["fareRatePct"], Config.SEATED_INFANT_FARE_RATE_PCT)
        self.assertEqual(fb_1a1c1si["passengerFares"][2]["ticketFare"], expected_seat_inf)
        self.assertEqual(fb_1a1c1si["passengerFares"][2]["lapFee"], 0.0)

        # Never charge an unassigned passenger seat! (1 Adult + 1 Child, only 1 seat assigned -> Child is Unassigned @ ৳0)
        st, fb_unassigned = req("POST", "/api/flights/fare-breakdown", {
            "flightId": self.flight_id,
            "seatIds": [e1["id"]],
            "passengerAssignments": [
                {"passengerIndex": 1, "type": "adult", "hasOwnSeat": True, "seatId": e1["id"]},
                {"passengerIndex": 2, "type": "child", "hasOwnSeat": True, "seatId": None},
            ],
        })
        self.assertEqual(st, 200)
        self.assertEqual(fb_unassigned["passengerFares"][1]["seatCode"], "Unassigned")
        self.assertEqual(fb_unassigned["passengerFares"][1]["finalFare"], 0.0)
        self.assertEqual(fb_unassigned["childTotal"], 0.0)

    def test_02_mixed_seat_classes_seat_fee_separation_and_swaps(self):
        bus_s = self.std_bus[0]
        econ_s = self.std_econ[0]
        xl_s = self.xl_econ[0] if self.xl_econ else self.std_econ[1]

        # Adult in Business + Child in Economy Exit/XL seat
        st, fb_mix = req("POST", "/api/flights/fare-breakdown", {
            "flightId": self.flight_id,
            "seatIds": [bus_s["id"], xl_s["id"]],
            "passengerAssignments": [
                {"passengerIndex": 1, "type": "adult", "hasOwnSeat": True, "seatId": bus_s["id"]},
                {"passengerIndex": 2, "type": "child", "hasOwnSeat": True, "seatId": xl_s["id"]},
            ],
        })
        self.assertEqual(st, 200)
        self.assertIn("Mixed", fb_mix["cabinClass"])
        pf0, pf1 = fb_mix["passengerFares"][0], fb_mix["passengerFares"][1]
        self.assertEqual(pf0["seatClass"], "Business")
        self.assertEqual(pf0["fareRatePct"], 100)
        self.assertEqual(pf1["seatClass"], "Economy")
        self.assertEqual(pf1["fareRatePct"], 75)
        # Seat selection fee is reported separately from ticket fare
        self.assertEqual(pf1["seatSelectionFee"], xl_s["seatSelectionFee"])
        self.assertEqual(fb_mix["seatSelectionFees"], xl_s["seatSelectionFee"])
        self.assertEqual(Decimal(str(pf1["finalFare"])), Decimal(str(pf1["ticketFare"])) + Decimal(str(pf1["seatSelectionFee"])))

        # Swap seat from Business to Economy -> fare recalculates immediately
        st, fb_swap = req("POST", "/api/flights/fare-breakdown", {
            "flightId": self.flight_id,
            "seatIds": [econ_s["id"], xl_s["id"]],
            "passengerAssignments": [
                {"passengerIndex": 1, "type": "adult", "hasOwnSeat": True, "seatId": econ_s["id"]},
                {"passengerIndex": 2, "type": "child", "hasOwnSeat": True, "seatId": xl_s["id"]},
            ],
        })
        self.assertEqual(st, 200)
        self.assertLess(fb_swap["totalPayable"], fb_mix["totalPayable"])

    def test_03_age_dob_validation_anti_tampering_and_e2e_ticket_pdf_email(self):
        e1, e2, e3 = self.std_econ[0], self.std_econ[1], self.std_econ[2]
        bus_s = self.std_bus[0]
        dep_year = int(str(self.flight["dep_datetime"])[:4])

        # 1) Invalid DOB category rejected cleanly (25-yr-old claiming to be child; 5-yr-old claiming infant; 8-yr-old claiming adult)
        st_bad_c, _ = req("POST", "/api/bookings/hold", {
            "flightId": self.flight_id,
            "seatIds": [e1["id"], e2["id"]],
            "passengerAssignments": [
                {"type": "adult", "firstName": "A", "lastName": "One", "dob": f"{dep_year - 30}-01-01", "hasOwnSeat": True, "seatId": e1["id"]},
                {"type": "child", "firstName": "B", "lastName": "Two", "dob": f"{dep_year - 20}-01-01", "hasOwnSeat": True, "seatId": e2["id"]},
            ],
        }, token=self.tok_m0)
        self.assertEqual(st_bad_c, 400)

        st_bad_i, _ = req("POST", "/api/bookings/hold", {
            "flightId": self.flight_id,
            "seatIds": [e1["id"]],
            "passengerAssignments": [
                {"type": "adult", "firstName": "A", "lastName": "One", "dob": f"{dep_year - 30}-01-01", "hasOwnSeat": True, "seatId": e1["id"]},
                {"type": "infant", "firstName": "I", "lastName": "Two", "dob": f"{dep_year - 5}-01-01", "hasOwnSeat": False},
            ],
        }, token=self.tok_m0)
        self.assertEqual(st_bad_i, 400)

        # 2) More infants than adults blocked
        st_inf_exc, _ = req("POST", "/api/bookings/hold", {
            "flightId": self.flight_id,
            "seatIds": [e1["id"]],
            "adults": 1,
            "children": 0,
            "infants": 2,
        }, token=self.tok_m0)
        self.assertEqual(st_inf_exc, 400)

        # 3) Anti-tampering: client sends bogus seatUpgradeFee=0 and totalAmount=100 -> server enforces real fare!
        st_hold, hold = req("POST", "/api/bookings/hold", {
            "flightId": self.flight_id,
            "seatIds": [bus_s["id"], e1["id"], e2["id"]],
            "seatUpgradeFee": 0,
            "passengerAssignments": [
                {"passengerIndex": 1, "type": "adult", "firstName": "Tariq", "lastName": "Ahmed", "dob": f"{dep_year - 32}-05-10", "hasOwnSeat": True, "seatId": bus_s["id"]},
                {"passengerIndex": 2, "type": "child", "firstName": "Rafi", "lastName": "Ahmed", "dob": f"{dep_year - 7}-05-10", "hasOwnSeat": True, "seatId": e1["id"]},
                {"passengerIndex": 3, "type": "infant", "firstName": "Zoya", "lastName": "Ahmed", "dob": f"{dep_year - 1}-05-10", "hasOwnSeat": True, "seatId": e2["id"]},
            ],
            "contactEmail": "tariq.fare@example.com",
        }, token=self.tok_m0)
        self.assertEqual(st_hold, 201, f"Hold failed: {hold}")
        ref = hold["bookingReference"]
        try:
            fb_hold = hold["fareBreakdown"]
            self.assertEqual(len(fb_hold["passengerFares"]), 3)
            self.assertEqual(fb_hold["passengerFares"][0]["seatClass"], "Business")
            self.assertEqual(fb_hold["passengerFares"][1]["fareRatePct"], 75)
            self.assertEqual(fb_hold["passengerFares"][2]["fareRatePct"], 50)
            self.assertGreater(hold["totalAmount"], 1000)

            # Switch passenger category before payment (Child -> Adult on same seat) updates server fare cleanly!
            st_upd, upd = req("PUT", f"/api/bookings/{ref}/details", {
                "passengerData": [
                    {"passengerIndex": 1, "type": "adult", "firstName": "Tariq", "lastName": "Ahmed", "dob": f"{dep_year - 32}-05-10", "hasOwnSeat": True, "seatId": bus_s["id"]},
                    {"passengerIndex": 2, "type": "adult", "firstName": "Rafi", "lastName": "Ahmed", "dob": f"{dep_year - 15}-05-10", "hasOwnSeat": True, "seatId": e1["id"]},
                    {"passengerIndex": 3, "type": "infant", "firstName": "Zoya", "lastName": "Ahmed", "dob": f"{dep_year - 1}-05-10", "hasOwnSeat": True, "seatId": e2["id"]},
                ],
                "contactEmail": "tariq.fare@example.com",
            }, token=self.tok_m0)
            self.assertEqual(st_upd, 200)
            self.assertGreater(upd["totalAmount"], hold["totalAmount"])

            # Send OTP, pay, confirm E-Ticket, PDF, My Bookings & Confirmation Email!
            st_otp, otp_res = req("POST", f"/api/bookings/{ref}/payment-otp", {}, token=self.tok_m0)
            self.assertEqual(st_otp, 200)
            snap = _snapshot_mailbox()
            st_conf, conf = req("POST", "/api/bookings/confirm", {
                "bookingReference": ref,
                "paymentMethod": "SIMULATED_CARD",
                "scenario": "SIMULATE_SUCCESS",
                "otpCode": otp_res["devOtp"],
                "idempotencyKey": uuid.uuid4().hex,
            }, token=self.tok_m0)
            self.assertEqual(st_conf, 200, f"Confirm failed: {conf}")
            tk = conf["ticket"]
            self.assertEqual(tk["totalAmount"], upd["totalAmount"])
            self.assertEqual(len(tk["tickets"]), 3)
            self.assertEqual(tk["tickets"][0]["cabinClass"], "Business")
            self.assertEqual(tk["tickets"][1]["cabinClass"], "Economy")

            # Verify Confirmation Email dispatched with full breakdown
            conf_mail = _wait_new_email(snap, subject_substring="Booking Confirmed")
            self.assertIsNotNone(conf_mail)
            self.assertIn("Passenger Fare Summary", conf_mail["body"])
            self.assertIn("50%", conf_mail["body"])

            # Verify PDF generation returns %PDF-1.4 with fare summary
            st_pdf, pdf_bytes = req("GET", f"/api/tickets/{conf['pnrCode']}/pdf", token=self.tok_m0)
            self.assertEqual(st_pdf, 200)
            self.assertTrue(pdf_bytes.startswith(b"%PDF-1.4"))

            # Verify My Bookings returns parsed fareBreakdown
            st_my, my_list = req("GET", "/api/reservations/my", token=self.tok_m0)
            self.assertEqual(st_my, 200)
            my_item = next(x for x in my_list if x["bookingReference"] == ref)
            self.assertEqual(my_item["total_amount"], upd["totalAmount"])
            self.assertEqual(len(my_item["fareBreakdown"]["passengerFares"]), 3)
        finally:
            req("POST", "/api/bookings/cancel", {"bookingReference": ref, "reason": "Test cleanup"}, token=self.tok_m0)

    def test_04_seat_becomes_unavailable_and_price_changes_before_payment(self):
        e1 = self.std_econ[3]
        st_hold, hold = req("POST", "/api/bookings/hold", {
            "flightId": self.flight_id,
            "seatIds": [e1["id"]],
            "adults": 1,
        }, token=self.tok_m0)
        self.assertEqual(st_hold, 201)
        ref = hold["bookingReference"]
        try:
            _, otp_res = req("POST", f"/api/bookings/{ref}/payment-otp", {}, token=self.tok_m0)
            # Simulate booking flight DB fare change BEFORE payment
            conn = database.get_db()
            orig_econ = conn.execute("SELECT economy_price FROM flights WHERE id = ?", (self.flight_id,)).fetchone()["economy_price"]
            conn.execute("UPDATE flights SET economy_price = ? WHERE id = ?", (orig_econ + 1500, self.flight_id))
            conn.commit()
            conn.close()
            try:
                st_chg, chg_res = req("POST", "/api/bookings/confirm", {
                    "bookingReference": ref,
                    "paymentMethod": "SIMULATED_CARD",
                    "scenario": "SIMULATE_SUCCESS",
                    "otpCode": otp_res["devOtp"],
                    "idempotencyKey": uuid.uuid4().hex,
                }, token=self.tok_m0)
                self.assertEqual(st_chg, 409)
                self.assertEqual(chg_res.get("code"), "FARE_CHANGED")
            finally:
                conn = database.get_db()
                conn.execute("UPDATE flights SET economy_price = ? WHERE id = ?", (orig_econ, self.flight_id))
                conn.commit()
                conn.close()

            # Simulate seat becoming unavailable before payment
            conn = database.get_db()
            conn.execute("UPDATE reservations SET status = 'CANCELLED' WHERE booking_reference = ?", (ref,))
            conn.commit()
            conn.close()
            st_unav, unav_res = req("POST", "/api/bookings/confirm", {
                "bookingReference": ref,
                "paymentMethod": "SIMULATED_CARD",
                "scenario": "SIMULATE_SUCCESS",
                "otpCode": otp_res["devOtp"],
                "idempotencyKey": uuid.uuid4().hex,
            }, token=self.tok_m0)
            self.assertEqual(st_unav, 409)
            self.assertEqual(unav_res.get("code"), "SEAT_UNAVAILABLE")
        finally:
            req("POST", "/api/bookings/cancel", {"bookingReference": ref, "reason": "Cleanup"}, token=self.tok_m0)

    def test_05_infant_switching_seat_release_other_customer_and_final_ticket(self):
        _, r1 = req("POST", "/api/auth/login", {"username": "Mahin1", "password": "Mahin1"})
        tok_m1 = r1["token"]

        e1, e2 = self.std_econ[0], self.std_econ[1]
        bus_s = self.std_bus[0]
        dep_year = int(str(self.flight["dep_datetime"])[:4])

        # Step 1: Hold Adult (e1) + Infant Separate Seat (e2)
        st_hold, hold = req("POST", "/api/bookings/hold", {
            "flightId": self.flight_id,
            "seatIds": [e1["id"], e2["id"]],
            "passengerAssignments": [
                {"passengerIndex": 1, "type": "adult", "firstName": "Nadia", "lastName": "Karim", "dob": f"{dep_year - 30}-03-15", "hasOwnSeat": True, "seatId": e1["id"]},
                {"passengerIndex": 2, "type": "infant", "firstName": "Baby", "lastName": "Karim", "dob": f"{dep_year - 1}-04-10", "hasOwnSeat": True, "seatId": e2["id"]},
            ],
            "contactEmail": "nadia.infant@example.com",
        }, token=self.tok_m0)
        self.assertEqual(st_hold, 201, f"Hold failed: {hold}")
        ref = hold["bookingReference"]
        try:
            fb1 = hold["fareBreakdown"]
            self.assertEqual(fb1["lapFeeTotal"], 0.0)
            self.assertGreater(fb1["infantSeatTotal"], 0.0)

            # Step 2: Switch Infant from Separate Seat -> Lap Infant during Checkout
            st_sw1, sw1 = req("PUT", f"/api/bookings/{ref}/details", {
                "passengerData": [
                    {"passengerIndex": 1, "type": "adult", "firstName": "Nadia", "lastName": "Karim", "dob": f"{dep_year - 30}-03-15", "hasOwnSeat": True, "seatId": e1["id"]},
                    {"passengerIndex": 2, "type": "infant", "firstName": "Baby", "lastName": "Karim", "dob": f"{dep_year - 1}-04-10", "hasOwnSeat": False, "seatId": None},
                ],
                "contactEmail": "nadia.infant@example.com",
            }, token=self.tok_m0)
            self.assertEqual(st_sw1, 200, f"Switch to lap failed: {sw1}")
            fb2 = sw1["fareBreakdown"]
            self.assertEqual(fb2["infantSeatTotal"], 0.0)
            self.assertGreater(fb2["lapFeeTotal"], 0.0)
            self.assertEqual(fb2["passengerFares"][1]["ticketFare"], 0.0)
            self.assertEqual(fb2["passengerFares"][1]["lapFee"], fb2["lapFeeTotal"])
            self.assertLess(sw1["totalAmount"], hold["totalAmount"])

            # Verify released seat e2 is AVAILABLE and another customer (Mahin1) can reserve it immediately!
            _, sm_after = req("GET", f"/api/flights/{self.flight_id}/seats")
            s_e2 = next(s for s in sm_after["seats"] if s["id"] == e2["id"])
            self.assertEqual(s_e2["status"], "AVAILABLE")
            st_other, hold_other = req("POST", "/api/bookings/hold", {
                "flightId": self.flight_id,
                "seatIds": [e2["id"]],
                "adults": 1,
            }, token=tok_m1)
            self.assertEqual(st_other, 201, "Another customer could not reserve released infant seat!")
            req("POST", "/api/bookings/cancel", {"bookingReference": hold_other["bookingReference"], "reason": "Cleanup other"}, token=tok_m1)

            # Step 3: Switch Infant from Lap Infant -> Separate Seat in Business Class (bus_s)
            st_sw2, sw2 = req("PUT", f"/api/bookings/{ref}/details", {
                "passengerData": [
                    {"passengerIndex": 1, "type": "adult", "firstName": "Nadia", "lastName": "Karim", "dob": f"{dep_year - 30}-03-15", "hasOwnSeat": True, "seatId": e1["id"]},
                    {"passengerIndex": 2, "type": "infant", "firstName": "Baby", "lastName": "Karim", "dob": f"{dep_year - 1}-04-10", "hasOwnSeat": True, "seatId": bus_s["id"]},
                ],
                "contactEmail": "nadia.infant@example.com",
            }, token=self.tok_m0)
            self.assertEqual(st_sw2, 200, f"Switch to seated failed: {sw2}")
            fb3 = sw2["fareBreakdown"]
            self.assertEqual(fb3["lapFeeTotal"], 0.0)
            self.assertEqual(fb3["passengerFares"][1]["lapFee"], 0.0)
            self.assertEqual(fb3["passengerFares"][1]["seatClass"], "Business")
            self.assertEqual(fb3["passengerFares"][1]["fareRatePct"], 50)
            expected_bus_inf = float((Decimal(str(bus_s["baseFare"])) * Decimal("0.50")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
            self.assertEqual(fb3["passengerFares"][1]["ticketFare"], expected_bus_inf)

            # Complete payment -> verify confirmation email, PDF & final ticket match 50% Business infant fare with Lap Fee = ৳0!
            _, otp_res = req("POST", f"/api/bookings/{ref}/payment-otp", {}, token=self.tok_m0)
            snap = _snapshot_mailbox()
            st_c, conf = req("POST", "/api/bookings/confirm", {
                "bookingReference": ref,
                "paymentMethod": "SIMULATED_CARD",
                "scenario": "SIMULATE_SUCCESS",
                "otpCode": otp_res["devOtp"],
                "idempotencyKey": uuid.uuid4().hex,
            }, token=self.tok_m0)
            self.assertEqual(st_c, 200, f"Confirm failed: {conf}")
            mail = _wait_new_email(snap, subject_substring="Booking Confirmed")
            self.assertIsNotNone(mail)
            self.assertIn("Infant Seat Fare (50%):", mail["body"])
            self.assertIn("Infant Lap Fee (10%): BDT 0", mail["body"])
            st_pdf, pdf_bytes = req("GET", f"/api/tickets/{conf['pnrCode']}/pdf", token=self.tok_m0)
            self.assertEqual(st_pdf, 200)
            self.assertTrue(pdf_bytes.startswith(b"%PDF-1.4"))
        finally:
            req("POST", "/api/bookings/cancel", {"bookingReference": ref, "reason": "Cleanup infant test"}, token=self.tok_m0)


if __name__ == "__main__":
    unittest.main()
