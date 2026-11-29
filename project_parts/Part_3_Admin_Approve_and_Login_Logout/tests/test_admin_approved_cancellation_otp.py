"""
FLY — Comprehensive E2E & Security Tests for Email OTP Verification +
Admin-Approved Ticket Cancellation & Refund Workflow.
"""

import glob
import json
import os
import re
import socket
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import database  # noqa: E402
from config import Config  # noqa: E402
from fly.services import otp_service, cancellation_approval_service  # noqa: E402

BASE_URL = os.environ.get("FLY_BASE_URL", "http://127.0.0.1:5000")
MAILBOX_DIR = os.path.join(ROOT, "database", ".dev_mailbox")


def req(method, path, payload=None, token=None, extra_headers=None):
    headers = {"X-Requested-With": "XMLHttpRequest"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if extra_headers:
        headers.update(extra_headers)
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


def _wait_new_email(prev_files, subject_substring=None, to_email=None, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        cur = set(glob.glob(os.path.join(MAILBOX_DIR, "*.json"))) if os.path.isdir(MAILBOX_DIR) else set()
        new_files = sorted(cur - prev_files, key=os.path.getmtime, reverse=True)
        for fp in new_files:
            try:
                with open(fp, "r", encoding="utf-8") as f:
                    msg = json.load(f)
                if subject_substring and subject_substring not in msg.get("subject", ""):
                    continue
                if to_email and to_email.lower() not in msg.get("to", "").lower():
                    continue
                return msg
            except Exception:
                continue
        time.sleep(0.1)
    return None


def _extract_6digit_otp(email_body: str) -> str:
    m = re.search(r"Your cancellation verification code is:\s+(\d{6})\b", email_body or "")
    if not m:
        m = re.search(r"\b(\d{6})\b", email_body or "")
    return m.group(1) if m else ""


class AdminApprovedCancellationOtpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        database.init_db()
        _, r0 = req("POST", "/api/auth/login", {"username": "Mahin0", "password": "Mahin0"})
        _, r1 = req("POST", "/api/auth/login", {"username": "Mahin1", "password": "Mahin1"})
        _, rbg = req("POST", "/api/auth/login", {"username": "Admin_Biman", "password": "Admin_Biman"})
        _, rbs = req("POST", "/api/auth/login", {"username": "Admin_USB", "password": "Admin_USB"})
        _, rsa = req("POST", "/api/auth/login", {"username": "SystemAdmin", "password": "SystemAdmin"})
        cls.tok_m0 = r0["token"]
        cls.user_m0 = r0["user"]
        cls.tok_m1 = r1["token"]
        cls.tok_bg = rbg["token"]
        cls.tok_bs = rbs["token"]
        cls.tok_sa = rsa["token"]

        _, fl_res = req("GET", "/api/flights?from=DAC&to=DXB")
        fl_list = fl_res.get("flights", fl_res if isinstance(fl_res, list) else [])
        bg_intl = next((f for f in fl_list if int(f.get("id_airline") or f.get("airlineId") or 0) == 839), fl_list[0])
        cls.flight_id = bg_intl["id"]

        # Release any stale test holds or pick free seats
        _, sm = req("GET", f"/api/flights/{cls.flight_id}/seats")
        cls.avail_seats = [s["id"] for s in sm["seats"] if s["status"] == "AVAILABLE"]
        assert len(cls.avail_seats) >= 6, f"Not enough available seats on flight {cls.flight_id}"

    def _create_paid_booking(self, seat_ids, fare_family="FLEX"):
        st, hold = req(
            "POST",
            "/api/bookings/hold",
            {"flightId": self.flight_id, "seatIds": seat_ids},
            token=self.tok_m0,
        )
        self.assertEqual(st, 201, f"Hold failed: {hold}")
        ref = hold["bookingReference"]
        st_otp, otp_res = req("POST", f"/api/bookings/{ref}/payment-otp", {}, token=self.tok_m0)
        self.assertEqual(st_otp, 200)
        st_c, conf = req(
            "POST",
            "/api/bookings/confirm",
            {
                "bookingReference": ref,
                "paymentMethod": "SIMULATED_CARD",
                "scenario": "SIMULATE_SUCCESS",
                "issuanceScenario": "ISSUED_IMMEDIATELY",
                "otpCode": otp_res["devOtp"],
                "idempotencyKey": uuid.uuid4().hex,
            },
            token=self.tok_m0,
        )
        self.assertEqual(st_c, 200, f"Confirm failed: {conf}")
        if fare_family:
            conn = database.get_db()
            conn.execute("UPDATE bookings SET fare_family = ? WHERE booking_reference = ?", (fare_family, ref))
            conn.execute("UPDATE tickets SET fare_family = ? WHERE booking_reference = ?", (fare_family, ref))
            conn.commit()
            conn.close()
        return ref, conf

    def _get_quote(self, ref, token=None):
        st, q = req(
            "POST",
            "/api/cancellations/quote",
            {"bookingReference": ref, "cancellationType": "VOLUNTARY", "reason": "Schedule changed"},
            token=token or self.tok_m0,
        )
        self.assertEqual(st, 200, f"Quote failed: {q}")
        return q

    def test_01_agreement_required_and_otp_never_exposed_in_api(self):
        ref, _ = self._create_paid_booking([self.avail_seats[0]])
        q = self._get_quote(ref)

        # Must fail if customer did not explicitly agree
        st_no_agree, err_no_agree = req(
            "POST",
            "/api/cancellations/requests/initiate",
            {
                "bookingReference": ref,
                "quoteId": q["quoteId"],
                "quoteRef": q["quoteRef"],
                "customerAgreed": False,
                "reason": "Need to cancel",
            },
            token=self.tok_m0,
        )
        self.assertEqual(st_no_agree, 400)
        self.assertEqual(err_no_agree.get("code"), "AGREEMENT_REQUIRED")

        # Initiate cleanly and verify OTP is sent via email & NEVER returned in JSON
        snap = _snapshot_mailbox()
        st_init, res_init = req(
            "POST",
            "/api/cancellations/requests/initiate",
            {
                "bookingReference": ref,
                "quoteId": q["quoteId"],
                "quoteRef": q["quoteRef"],
                "customerAgreed": True,
                "reason": "Medical conflict",
            },
            token=self.tok_m0,
        )
        self.assertEqual(st_init, 201, f"Initiate failed: {res_init}")
        self.assertNotIn("devOtp", res_init)
        self.assertNotIn("otpCode", res_init)
        self.assertNotIn("otpHash", res_init)
        self.assertEqual(res_init["status"], "OTP_PENDING")

        email_msg = _wait_new_email(snap, subject_substring="FLY - Verify Your Ticket Cancellation Request")
        self.assertIsNotNone(email_msg, "Cancellation OTP email was not delivered")
        self.assertIn("Your ticket will NOT be cancelled until our administration team reviews and approves your request", email_msg["body"])
        raw_otp = _extract_6digit_otp(email_msg["body"])
        self.assertEqual(len(raw_otp), 6)
        self.assertNotIn(raw_otp, json.dumps(res_init))

        # Verify OTP is stored ONLY hashed in DB
        conn = database.get_db()
        otp_row = conn.execute(
            "SELECT otp_hash, attempts, consumed_at FROM cancellation_otp co JOIN cancellation_requests cr ON co.request_id = cr.id WHERE cr.request_ref = ? ORDER BY co.id DESC LIMIT 1",
            (res_init["requestRef"],),
        ).fetchone()
        conn.close()
        self.assertIsNotNone(otp_row)
        self.assertNotEqual(otp_row["otp_hash"], raw_otp)
        self.assertGreaterEqual(len(otp_row["otp_hash"]), 32)

        # Clean up this booking via OTP + admin approve so seat becomes free again
        st_v, res_v = req("POST", f"/api/cancellations/requests/{res_init['requestRef']}/verify-otp", {"otpCode": raw_otp}, token=self.tok_m0)
        self.assertEqual(st_v, 200)
        self.assertEqual(res_v["status"], "PENDING_ADMIN_APPROVAL")
        st_a, _ = req("POST", f"/api/admin/cancellations/{res_init['requestRef']}/approve", {"reason": "Test cleanup"}, token=self.tok_bg)
        self.assertEqual(st_a, 200)

    def test_02_wrong_otp_attempts_lockout_cooldown_expiry_and_reuse(self):
        ref, _ = self._create_paid_booking([self.avail_seats[1]])
        q = self._get_quote(ref)

        snap = _snapshot_mailbox()
        st_init, res_init = req(
            "POST",
            "/api/cancellations/requests/initiate",
            {
                "bookingReference": ref,
                "quoteId": q["quoteId"],
                "quoteRef": q["quoteRef"],
                "customerAgreed": True,
                "reason": "Testing OTP protections",
            },
            token=self.tok_m0,
        )
        self.assertEqual(st_init, 201)
        req_ref = res_init["requestRef"]
        email_msg = _wait_new_email(snap, subject_substring="Verify Your Ticket Cancellation Request")
        first_otp = _extract_6digit_otp(email_msg["body"])
        wrong_otp = "000000" if first_otp != "000000" else "999999"

        # Cooldown check: immediate resend within 60s must be blocked (429)
        st_cd, res_cd = req("POST", f"/api/cancellations/requests/{req_ref}/resend-otp", {}, token=self.tok_m0)
        self.assertEqual(st_cd, 429)
        self.assertEqual(res_cd.get("code"), "COOLDOWN_ACTIVE")

        # 5 wrong attempts -> lockout on 5th attempt
        for i in range(1, 5):
            st_w, _ = req("POST", f"/api/cancellations/requests/{req_ref}/verify-otp", {"otpCode": wrong_otp}, token=self.tok_m0)
            self.assertEqual(st_w, 400)
        st_lock, res_lock = req("POST", f"/api/cancellations/requests/{req_ref}/verify-otp", {"otpCode": wrong_otp}, token=self.tok_m0)
        self.assertEqual(st_lock, 429)
        self.assertEqual(res_lock.get("code"), "OTP_LOCKED")

        # Even valid first_otp must now fail while locked!
        st_still_locked, _ = req("POST", f"/api/cancellations/requests/{req_ref}/verify-otp", {"otpCode": first_otp}, token=self.tok_m0)
        self.assertEqual(st_still_locked, 429)

        # Backdate cooldown & test Expiry rejection + Resend recovery
        conn = database.get_db()
        past_ts = (datetime.utcnow() - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            "UPDATE cancellation_otp SET last_sent_at = ? WHERE request_id = (SELECT id FROM cancellation_requests WHERE request_ref = ?)",
            (past_ts, req_ref),
        )
        conn.commit()
        conn.close()

        snap2 = _snapshot_mailbox()
        st_rs, res_rs = req("POST", f"/api/cancellations/requests/{req_ref}/resend-otp", {}, token=self.tok_m0)
        self.assertEqual(st_rs, 200)
        email_msg2 = _wait_new_email(snap2, subject_substring="Verify Your Ticket Cancellation Request")
        second_otp = _extract_6digit_otp(email_msg2["body"])

        # Force expire the new OTP to verify 410 OTP_EXPIRED
        conn = database.get_db()
        conn.execute(
            "UPDATE cancellation_otp SET expires_at = ? WHERE request_id = (SELECT id FROM cancellation_requests WHERE request_ref = ?) AND consumed_at IS NULL AND revoked_at IS NULL",
            (past_ts, req_ref),
        )
        conn.commit()
        conn.close()
        st_exp, res_exp = req("POST", f"/api/cancellations/requests/{req_ref}/verify-otp", {"otpCode": second_otp}, token=self.tok_m0)
        self.assertEqual(st_exp, 410)
        self.assertEqual(res_exp.get("code"), "OTP_EXPIRED")

        # Allow one more resend, verify valid OTP, then test reuse rejection
        conn = database.get_db()
        conn.execute(
            "UPDATE cancellation_otp SET last_sent_at = ? WHERE request_id = (SELECT id FROM cancellation_requests WHERE request_ref = ?)",
            (past_ts, req_ref),
        )
        conn.commit()
        conn.close()
        snap3 = _snapshot_mailbox()
        st_rs2, _ = req("POST", f"/api/cancellations/requests/{req_ref}/resend-otp", {}, token=self.tok_m0)
        self.assertEqual(st_rs2, 200)
        email_msg3 = _wait_new_email(snap3, subject_substring="Verify Your Ticket Cancellation Request")
        third_otp = _extract_6digit_otp(email_msg3["body"])

        snap_rcv = _snapshot_mailbox()
        st_ok, res_ok = req("POST", f"/api/cancellations/requests/{req_ref}/verify-otp", {"otpCode": third_otp}, token=self.tok_m0)
        self.assertEqual(st_ok, 200)
        self.assertEqual(res_ok["status"], "PENDING_ADMIN_APPROVAL")

        # Confirmation email check
        rcv_mail = _wait_new_email(snap_rcv, subject_substring="FLY - Cancellation Request Received")
        self.assertIsNotNone(rcv_mail)
        self.assertIn("Pending Admin Approval", rcv_mail["body"])

        # OTP reuse must fail
        st_reuse, _ = req("POST", f"/api/cancellations/requests/{req_ref}/verify-otp", {"otpCode": third_otp}, token=self.tok_m0)
        self.assertEqual(st_reuse, 409)

        # Clean up via admin approve
        st_a, _ = req("POST", f"/api/admin/cancellations/{req_ref}/approve", {"reason": "Cleanup"}, token=self.tok_bg)
        self.assertEqual(st_a, 200)

    def test_03_rbac_csrf_ticket_remains_active_rejection_and_approval_race(self):
        ref, conf = self._create_paid_booking([self.avail_seats[2]])
        q = self._get_quote(ref)

        # CSRF cross-origin rejection check
        st_csrf, res_csrf = req(
            "POST",
            "/api/cancellations/requests/initiate",
            {"bookingReference": ref, "quoteId": q["quoteId"], "customerAgreed": True},
            token=self.tok_m0,
            extra_headers={"Origin": "https://attacker.example"},
        )
        self.assertEqual(st_csrf, 403)
        self.assertEqual(res_csrf.get("code"), "CSRF_REJECTED")

        # Another customer cannot initiate cancellation on Mahin0's booking
        st_other, _ = req(
            "POST",
            "/api/cancellations/requests/initiate",
            {"bookingReference": ref, "quoteId": q["quoteId"], "customerAgreed": True},
            token=self.tok_m1,
        )
        self.assertEqual(st_other, 403)

        snap = _snapshot_mailbox()
        st_init, res_init = req(
            "POST",
            "/api/cancellations/requests/initiate",
            {"bookingReference": ref, "quoteId": q["quoteId"], "quoteRef": q["quoteRef"], "customerAgreed": True, "reason": "Flight reschedule"},
            token=self.tok_m0,
        )
        self.assertEqual(st_init, 201)
        req_ref = res_init["requestRef"]
        otp_code = _extract_6digit_otp(_wait_new_email(snap, subject_substring="Verify Your Ticket Cancellation Request")["body"])

        st_v, _ = req("POST", f"/api/cancellations/requests/{req_ref}/verify-otp", {"otpCode": otp_code}, token=self.tok_m0)
        self.assertEqual(st_v, 200)

        # Duplicate simultaneous initiation must be rejected (409)
        st_dup, _ = req(
            "POST",
            "/api/cancellations/requests/initiate",
            {"bookingReference": ref, "quoteId": q["quoteId"], "customerAgreed": True},
            token=self.tok_m0,
        )
        self.assertEqual(st_dup, 409)

        # CRITICAL INVARIANT: Ticket & QR remain ACTIVE while PENDING_ADMIN_APPROVAL!
        st_tk, tk_data = req("GET", f"/api/reservations/ticket/{conf['pnrCode']}", token=self.tok_m0)
        self.assertEqual(st_tk, 200)
        self.assertEqual(tk_data.get("status") or tk_data.get("bookingStatus"), "CONFIRMED")
        tk_item = tk_data["tickets"][0]
        self.assertEqual(tk_item["ticketStatus"], "ISSUED")
        vtoken = tk_item.get("verificationToken") or tk_item.get("qrToken")
        st_qr, qr_res = req("GET", f"/api/tickets/verify/{vtoken}")
        self.assertEqual(st_qr, 200)
        self.assertTrue(qr_res.get("valid"))

        # Unauthorized passenger & wrong-airline admin cannot view or approve
        st_p_adm, _ = req("POST", f"/api/admin/cancellations/{req_ref}/approve", {"reason": "Self approve"}, token=self.tok_m0)
        self.assertEqual(st_p_adm, 403)
        st_wrong_air, _ = req("POST", f"/api/admin/cancellations/{req_ref}/approve", {"reason": "Wrong airline"}, token=self.tok_bs)
        self.assertEqual(st_wrong_air, 403)

        # Authorized Biman admin searches & rejects without reason -> 400, with reason -> 200
        st_list, list_res = req("GET", f"/api/admin/cancellations?status=PENDING_ADMIN_APPROVAL&q={ref}", token=self.tok_bg)
        self.assertEqual(st_list, 200)
        self.assertTrue(any(r["request_ref"] == req_ref for r in list_res["requests"]))

        st_rej_empty, _ = req("POST", f"/api/admin/cancellations/{req_ref}/reject", {"reason": ""}, token=self.tok_bg)
        self.assertEqual(st_rej_empty, 400)

        snap_rej = _snapshot_mailbox()
        st_rej, res_rej = req(
            "POST",
            f"/api/admin/cancellations/{req_ref}/reject",
            {"reason": "Fare class non-refundable promotional rule"},
            token=self.tok_bg,
        )
        self.assertEqual(st_rej, 200)
        self.assertEqual(res_rej["status"], "REJECTED")
        rej_mail = _wait_new_email(snap_rej, subject_substring="FLY - Ticket Cancellation Request Update")
        self.assertIsNotNone(rej_mail)
        self.assertIn("Fare class non-refundable promotional rule", rej_mail["body"])

        # After rejection, ticket MUST remain ISSUED & QR still valid!
        st_qr2, qr_res2 = req("GET", f"/api/tickets/verify/{vtoken}")
        self.assertEqual(st_qr2, 200)
        self.assertTrue(qr_res2.get("valid"))

        # Customer submits a NEW request after rejection, verifies OTP, and two admins race to approve!
        q2 = self._get_quote(ref)
        snap2 = _snapshot_mailbox()
        st_init2, res_init2 = req(
            "POST",
            "/api/cancellations/requests/initiate",
            {"bookingReference": ref, "quoteId": q2["quoteId"], "quoteRef": q2["quoteRef"], "customerAgreed": True, "reason": "Waiver exception applied"},
            token=self.tok_m0,
        )
        self.assertEqual(st_init2, 201)
        req_ref2 = res_init2["requestRef"]
        otp2 = _extract_6digit_otp(_wait_new_email(snap2, subject_substring="Verify Your Ticket Cancellation Request")["body"])
        st_v2, _ = req("POST", f"/api/cancellations/requests/{req_ref2}/verify-otp", {"otpCode": otp2}, token=self.tok_m0)
        self.assertEqual(st_v2, 200)

        # Concurrent dual approval test
        snap_acc = _snapshot_mailbox()
        results = []
        barrier = threading.Barrier(2)

        def _approve_worker(tok):
            barrier.wait()
            results.append(req("POST", f"/api/admin/cancellations/{req_ref2}/approve", {"reason": "Exception waiver approved"}, token=tok))

        t1 = threading.Thread(target=_approve_worker, args=(self.tok_bg,))
        t2 = threading.Thread(target=_approve_worker, args=(self.tok_sa,))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        codes = sorted(r[0] for r in results)
        self.assertEqual(codes, [200, 409], f"Expected 1 winner (200) and 1 conflict (409), got: {results}")
        win_payload = next(r[1] for r in results if r[0] == 200)
        self.assertEqual(win_payload["status"], "CANCELLED")
        self.assertNotEqual(win_payload["refundStatus"], "REFUNDED")
        self.assertIn(win_payload["refundStatus"], ("APPROVAL_PENDING", "GATEWAY_PENDING", "GATEWAY_REFUND_PENDING"))

        # Acceptance email sent AFTER cancellation finalized
        acc_mail = _wait_new_email(snap_acc, subject_substring="FLY - Your Ticket Cancellation Has Been Accepted")
        self.assertIsNotNone(acc_mail)
        self.assertIn("has been successfully cancelled", acc_mail["body"])

        # Ticket must now be CANCELLED and QR MUST be invalidated
        st_qr3, qr_res3 = req("GET", f"/api/tickets/verify/{vtoken}")
        self.assertFalse(qr_res3.get("valid"))
        self.assertEqual(qr_res3.get("ticketStatus"), "CANCELLED")
        self.assertIn(qr_res3.get("verdict"), ("CANCELLED", "REFUND_PENDING", "REFUND_IN_PROGRESS", "REVOKED", "INVALID"))

    def test_04_email_unavailable_fails_closed_and_real_smtp_delivery(self):
        # 1) Test live local SMTP delivery through send_fly_email using a real socket listener
        received = []
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        def _smtp_sink():
            conn_sock, _ = srv.accept()
            conn_sock.sendall(b"220 127.0.0.1 ESMTP Test\r\n")
            data_mode = False
            buf = b""
            while True:
                chunk = conn_sock.recv(4096)
                if not chunk:
                    break
                buf += chunk
                if data_mode:
                    if b"\r\n.\r\n" in buf:
                        received.append(buf.decode("utf-8", errors="replace"))
                        conn_sock.sendall(b"250 2.0.0 OK\r\n")
                        data_mode = False
                        buf = b""
                else:
                    line = buf.decode("utf-8", errors="replace").strip().upper()
                    buf = b""
                    if line.startswith("EHLO") or line.startswith("HELO"):
                        conn_sock.sendall(b"250-127.0.0.1\r\n250 OK\r\n")
                    elif line.startswith("MAIL FROM") or line.startswith("RCPT TO"):
                        conn_sock.sendall(b"250 OK\r\n")
                    elif line == "DATA":
                        data_mode = True
                        conn_sock.sendall(b"354 End data with <CR><LF>.<CR><LF>\r\n")
                    elif line == "QUIT":
                        conn_sock.sendall(b"221 Bye\r\n")
                        break
                    else:
                        conn_sock.sendall(b"250 OK\r\n")
            conn_sock.close()
            srv.close()

        t = threading.Thread(target=_smtp_sink, daemon=True)
        t.start()

        orig_host, orig_port, orig_tls = Config.SMTP_HOST, Config.SMTP_PORT, Config.SMTP_USE_TLS
        orig_noauth = os.environ.get("SMTP_ALLOW_NOAUTH")
        try:
            Config.SMTP_HOST = "127.0.0.1"
            Config.SMTP_PORT = port
            Config.SMTP_USE_TLS = False
            os.environ["SMTP_ALLOW_NOAUTH"] = "1"
            ok, mode, err = otp_service.send_cancellation_otp_email(
                "passenger@example.com", "Mahin", "FLY-TEST", "BG123", "Dhaka", "Dubai", "2026-12-01", "654321"
            )
            self.assertTrue(ok, f"SMTP sink send failed: {err}")
            self.assertEqual(mode, "SMTP_EMAIL")
            t.join(timeout=3)
            self.assertTrue(received and "654321" in received[0])

            # 2) Email unavailable must fail closed cleanly (never create dangling OTP_PENDING request)
            os.environ["EMAIL_SIMULATED_UNAVAILABLE"] = "1"
            ref, _ = self._create_paid_booking([self.avail_seats[3]])
            q = self._get_quote(ref)
            user_row = dict(database.get_db().execute("SELECT * FROM accounts WHERE id = ?", (self.user_m0["id"],)).fetchone())
            sc, err_payload = cancellation_approval_service.initiate_cancellation_request(
                booking_ref_or_pnr=ref,
                user=user_row,
                quote_id=q["quoteId"],
                quote_ref=q["quoteRef"],
                customer_agreed=True,
                reason="Test unavailable email",
            )
            self.assertEqual(sc, 503)
            self.assertEqual(err_payload.get("code"), "EMAIL_SERVICE_UNAVAILABLE")
            dangling = database.get_db().execute("SELECT COUNT(*) c FROM cancellation_requests WHERE booking_reference = ?", (ref,)).fetchone()["c"]
            self.assertEqual(dangling, 0)
        finally:
            os.environ.pop("EMAIL_SIMULATED_UNAVAILABLE", None)
            if orig_noauth is None:
                os.environ.pop("SMTP_ALLOW_NOAUTH", None)
            else:
                os.environ["SMTP_ALLOW_NOAUTH"] = orig_noauth
            Config.SMTP_HOST = orig_host
            Config.SMTP_PORT = orig_port
            Config.SMTP_USE_TLS = orig_tls


if __name__ == "__main__":
    unittest.main()
