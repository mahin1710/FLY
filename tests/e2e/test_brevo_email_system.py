"""
End-to-End & Integration Tests for FLY Brevo SMTP Transactional Email System.

Uses a local Python RFC-5321 mock SMTP socket server + mocked auth failures
so NO real emails are ever transmitted externally during test execution.
"""

import email
from email.header import decode_header
import os
import re
import smtplib
import socket
import sys
import threading
import time
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import database  # noqa: E402
from app import app as flask_app  # noqa: E402
from config import Config  # noqa: E402
from fly.config.email_config import get_email_config, validate_email_config  # noqa: E402
from fly.services import email_service  # noqa: E402


def _decode_mime_summary(raw_msg: str) -> dict:
    msg = email.message_from_string(raw_msg)
    subj_parts = decode_header(msg.get("Subject") or "")
    subject = "".join(
        part.decode(charset or "utf-8", errors="replace") if isinstance(part, bytes) else str(part)
        for part, charset in subj_parts
    )
    html_body, text_body = "", ""
    parts_ct = []
    pdf_bytes = b""
    for part in msg.walk():
        ct = part.get_content_type()
        parts_ct.append(ct)
        payload = part.get_payload(decode=True)
        if ct == "text/html" and isinstance(payload, bytes):
            html_body = payload.decode("utf-8", errors="replace")
        elif ct == "text/plain" and isinstance(payload, bytes):
            text_body = payload.decode("utf-8", errors="replace")
        elif ct == "application/pdf" and isinstance(payload, bytes):
            pdf_bytes = payload
    return {
        "msg": msg,
        "subject": subject,
        "html": html_body,
        "text": text_body,
        "parts_ct": parts_ct,
        "pdf": pdf_bytes,
    }


class LocalMockSmtpSink:
    """Thread-safe lightweight local SMTP server capturing full raw MIME payloads."""

    def __init__(self):
        self.messages = []
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self._sock.settimeout(0.2)
        self.port = self._sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        try:
            self._sock.close()
        except Exception:
            pass
        self._thread.join(timeout=2)

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_client, args=(conn,), daemon=True).start()

    def _handle_client(self, conn: socket.socket):
        try:
            conn.sendall(b"220 127.0.0.1 ESMTP FLY-Mock\r\n")
            buf = b""
            in_data = False
            data_chunks = []
            rcpts = []
            while True:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf += chunk
                if in_data:
                    end_idx = buf.find(b"\r\n.\r\n")
                    if end_idx != -1:
                        data_chunks.append(buf[:end_idx])
                        raw_msg = b"".join(data_chunks).decode("utf-8", errors="replace").replace("\r\n..", "\r\n.")
                        self.messages.append({"rcpts": list(rcpts), "raw": raw_msg})
                        in_data = False
                        data_chunks = []
                        buf = buf[end_idx + 5 :]
                        conn.sendall(b"250 2.0.0 OK queued\r\n")
                    else:
                        data_chunks.append(buf)
                        buf = b""
                    continue

                while b"\r\n" in buf:
                    line, buf = buf.split(b"\r\n", 1)
                    cmd = line.decode("utf-8", errors="replace").strip()
                    upper = cmd.upper()
                    if upper.startswith("EHLO") or upper.startswith("HELO"):
                        conn.sendall(b"250-127.0.0.1\r\n250 AUTH PLAIN LOGIN\r\n")
                    elif upper.startswith("AUTH"):
                        conn.sendall(b"235 2.7.0 Authentication successful\r\n")
                    elif upper.startswith("MAIL FROM"):
                        conn.sendall(b"250 OK\r\n")
                    elif upper.startswith("RCPT TO"):
                        rcpts.append(cmd)
                        conn.sendall(b"250 OK\r\n")
                    elif upper == "DATA":
                        in_data = True
                        conn.sendall(b"354 End data with <CR><LF>.<CR><LF>\r\n")
                        break
                    elif upper == "QUIT":
                        conn.sendall(b"221 Bye\r\n")
                        return
                    else:
                        conn.sendall(b"250 OK\r\n")
        finally:
            try:
                conn.close()
            except Exception:
                pass


class BrevoEmailSystemTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        database.init_db()
        flask_app.config["TESTING"] = True
        cls.sink = LocalMockSmtpSink()
        cls.sink.start()

        conn = database.get_db()
        try:
            flight = conn.execute(
                """
                SELECT f.id, f.id_airline, f.economy_price, f.dep_datetime, f.arr_datetime, f.status
                FROM flights f
                JOIN airports da ON f.dep_airport = da.id
                JOIN airports aa ON f.arr_airport = aa.id
                WHERE f.is_active = 1 AND da.country = 'Bangladesh' AND aa.country = 'Bangladesh'
                ORDER BY f.id ASC LIMIT 1
                """
            ).fetchone()
            cls.flight_id = flight["id"]
            cls.airline_id = flight["id_airline"]
            cls.avail_seats = [
                r["id"]
                for r in conn.execute(
                    """
                    SELECT s.id FROM seats s
                    WHERE UPPER(s.type) = 'ECONOMY'
                      AND s.id NOT IN (SELECT id_seat FROM reservations WHERE id_flight = ? AND status IN ('CONFIRMED','PENDING_PAYMENT','HELD','LOCKED'))
                    ORDER BY s.row ASC, s.column ASC LIMIT 12
                    """,
                    (cls.flight_id,),
                ).fetchall()
            ]
            admin = conn.execute(
                "SELECT id, username, emailAddress, role, id_airline FROM accounts WHERE UPPER(role) IN ('SYSTEM_ADMIN', 'SUPER_ADMIN') LIMIT 1"
            ).fetchone()
            if not admin:
                admin = conn.execute(
                    "SELECT id, username, emailAddress, role, id_airline FROM accounts WHERE UPPER(role) = 'AIRLINE_ADMIN' AND id_airline = ? LIMIT 1",
                    (cls.airline_id,),
                ).fetchone()
            cls.admin_acc = dict(admin)
        finally:
            conn.close()

    @classmethod
    def tearDownClass(cls):
        cls.sink.stop()

    def setUp(self):
        self.client = flask_app.test_client()
        self.sink.messages.clear()
        self._orig_env = {k: os.environ.get(k) for k in (
            "SMTP_HOST", "SMTP_PORT", "SMTP_ENCRYPTION", "SMTP_USERNAME",
            "SMTP_PASSWORD", "SMTP_FROM_EMAIL", "SMTP_FROM_NAME",
            "SMTP_ALLOW_NOAUTH", "NOTIFICATIONS_ENABLED", "EMAIL_WORKER_ENABLED",
        )}
        os.environ["SMTP_HOST"] = "127.0.0.1"
        os.environ["SMTP_PORT"] = str(self.sink.port)
        os.environ["SMTP_ENCRYPTION"] = "NONE"
        os.environ["SMTP_USERNAME"] = "brevo_test_login"
        os.environ["SMTP_PASSWORD"] = "brevo_secret_key_not_leaked"
        os.environ["SMTP_FROM_EMAIL"] = "no-reply@fly-booking.com"
        os.environ["SMTP_FROM_NAME"] = "FLY Flight Booking"
        os.environ["SMTP_ALLOW_NOAUTH"] = "1"
        os.environ["NOTIFICATIONS_ENABLED"] = "True"
        os.environ["EMAIL_WORKER_ENABLED"] = "False"

    def tearDown(self):
        for k, v in self._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _login_user(self, username: str, password: str) -> str:
        res = self.client.post("/api/auth/login", json={"username": username, "password": password})
        self.assertEqual(res.status_code, 200, res.get_json())
        return res.get_json()["token"]

    def _confirm_with_real_otp(self, headers: dict, ref: str, method: str = "BKASH_WALLET") -> dict:
        prev_host, prev_port, prev_tls = Config.SMTP_HOST, Config.SMTP_PORT, Config.SMTP_USE_TLS
        Config.SMTP_HOST = "127.0.0.1"
        Config.SMTP_PORT = self.sink.port
        Config.SMTP_USE_TLS = False
        try:
            before_cnt = len(self.sink.messages)
            otp_res = self.client.post(f"/api/bookings/{ref}/payment-otp", headers=headers, json={})
            self.assertEqual(otp_res.status_code, 200, otp_res.get_json())
            otp_code = None
            for _ in range(30):
                for m in self.sink.messages[before_cnt:]:
                    dec = _decode_mime_summary(m["raw"])
                    if "Payment Verification OTP" not in (dec.get("subject") or ""):
                        continue
                    m_otp = re.search(r"(?<![A-Za-z0-9-])(\d{6})(?![A-Za-z0-9-])", dec["text"]) or re.search(r"(?<![A-Za-z0-9-#])(\d{6})(?![A-Za-z0-9-])", dec["html"])
                    if m_otp:
                        otp_code = m_otp.group(1)
                        break
                if otp_code:
                    break
                time.sleep(0.05)
            self.assertIsNotNone(otp_code, "Did not capture payment OTP from SMTP sink")
            conf = self.client.post(
                "/api/bookings/confirm",
                headers=headers,
                json={"bookingReference": ref, "paymentMethod": method, "scenario": "SIMULATE_SUCCESS", "otpCode": otp_code},
            )
            self.assertEqual(conf.status_code, 200, conf.get_json())
            return conf.get_json()
        finally:
            Config.SMTP_HOST, Config.SMTP_PORT, Config.SMTP_USE_TLS = prev_host, prev_port, prev_tls

    def _admin_headers(self):
        tok = f"adm_test_{int(time.time()*1000)}"
        conn = database.get_db()
        exp = (datetime.utcnow() + timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        now = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            "INSERT INTO auth_sessions (token, account_id, username, role, airline_id, ip_address, user_agent, created_at, expires_at) VALUES (?, ?, ?, ?, ?, '127.0.0.1', 'unittest', ?, ?)",
            (tok, self.admin_acc["id"], self.admin_acc["username"], self.admin_acc["role"], self.admin_acc["id_airline"], now, exp),
        )
        conn.commit()
        conn.close()
        return {"Authorization": f"Bearer {tok}"}

    def _register_fresh_user(self, suffix: str):
        uname = f"flymail_{suffix}"
        uemail = f"flymail_{suffix}@example.com"
        pw = "FlyPass#2026"
        res = self.client.post(
            "/api/auth/register",
            json={
                "firstName": "Test<script>",
                "lastName": "Traveller",
                "username": uname,
                "email": uemail,
                "password": pw,
                "location": "Dhaka, Bangladesh",
            },
        )
        self.assertEqual(res.status_code, 201, res.get_json())
        data = res.get_json()
        return data["user"], data["token"], pw

    def test_01_smtp_config_validation_and_no_secret_leak(self):
        ready, missing, _ = validate_email_config(log_warnings=False)
        self.assertTrue(ready)
        self.assertEqual(missing, [])
        summary = get_email_config().public_summary()
        self.assertNotIn("brevo_secret_key_not_leaked", str(summary))
        self.assertEqual(summary["provider"], "BREVO_SMTP")

        os.environ["SMTP_PASSWORD"] = "YOUR_BREVO_SMTP_KEY"
        os.environ["SMTP_ALLOW_NOAUTH"] = "0"
        ready2, missing2, _ = validate_email_config(log_warnings=False)
        self.assertFalse(ready2)
        self.assertIn("SMTP_PASSWORD", missing2)

    def test_02_registration_welcome_and_email_verification(self):
        user, token, _ = self._register_fresh_user(f"reg_{int(time.time()*1000)}")
        email_service.process_pending_emails(limit=20)
        self.assertTrue(any(user["email"] in str(m["rcpts"]) for m in self.sink.messages))

        raw = next(m["raw"] for m in self.sink.messages if user["email"] in str(m["rcpts"]))
        parsed = email.message_from_string(raw)
        html_part = ""
        text_part = ""
        for part in parsed.walk():
            ct = part.get_content_type()
            if ct == "text/html":
                html_part = part.get_payload(decode=True).decode("utf-8")
            elif ct == "text/plain":
                text_part = part.get_payload(decode=True).decode("utf-8")

        self.assertIn("Fly Beyond Borders", html_part)
        # XSS escaping verified
        self.assertNotIn("<script>", html_part)
        self.assertIn("&lt;script&gt;", html_part)
        self.assertIn(user["email"], text_part)

        m_tok = re.search(r"/api/auth/verify-email\?token=([A-Za-z0-9_\-]+)", html_part)
        self.assertIsNotNone(m_tok, "Verification link missing from registration email")
        vres = self.client.get(f"/api/auth/verify-email?token={m_tok.group(1)}")
        self.assertEqual(vres.status_code, 200)
        self.assertTrue(vres.get_json()["success"])

        conn = database.get_db()
        acc_row = conn.execute("SELECT email_verified FROM accounts WHERE id = ?", (user["id"],)).fetchone()
        conn.close()
        self.assertEqual(int(acc_row["email_verified"]), 1)

    def test_03_booking_confirmation_eticket_pdf_qr_and_payment_success_and_dedup(self):
        user, token, _ = self._register_fresh_user(f"bk_{int(time.time()*1000)}")
        headers = {"Authorization": f"Bearer {token}"}
        seat_ids = [self.avail_seats[0]]

        hold = self.client.post(
            "/api/bookings/hold",
            headers=headers,
            json={"flightId": self.flight_id, "seatIds": seat_ids, "cabinClass": "ECONOMY"},
        )
        self.assertIn(hold.status_code, (200, 201), hold.get_json())
        ref = hold.get_json()["bookingReference"]

        det = self.client.put(
            f"/api/bookings/{ref}/details",
            headers=headers,
            json={
                "contactEmail": user["email"],
                "contactPhone": "01711000111",
                "passengers": [
                    {"firstName": "Arif", "lastName": "Rahman", "passengerType": "ADULT", "seatId": seat_ids[0]},
                    {"firstName": "Baby", "lastName": "Rahman", "passengerType": "INFANT", "infantSeatMode": "LAP", "dob": "2025-11-01"},
                ],
                "luggageCount": 1,
                "weight": 15,
            },
        )
        self.assertEqual(det.status_code, 200, det.get_json())

        # Complete real OTP + payment checkout via HTTP API
        self.sink.messages.clear()
        p_data = self._confirm_with_real_otp(headers, ref, method="BKASH_WALLET")
        pnr = p_data["pnrCode"]
        email_service.process_pending_emails(limit=20)

        # Verify Payment OTP email was sent over Brevo SMTP & logged without exposing raw OTP in DB
        conn_otp = database.get_db()
        otp_log = conn_otp.execute(
            "SELECT email_type, status, payload_json FROM email_logs WHERE booking_reference = ? AND email_type = 'PAYMENT_OTP' ORDER BY id DESC LIMIT 1",
            (ref,),
        ).fetchone()
        conn_otp.close()
        self.assertIsNotNone(otp_log, "PAYMENT_OTP must be logged in email_logs")
        self.assertEqual(otp_log["status"], "SENT")
        self.assertIn("[REDACTED]", otp_log["payload_json"])

        decoded_msgs = [_decode_mime_summary(m["raw"]) for m in self.sink.messages]
        subjects = [d["subject"] for d in decoded_msgs]
        self.assertTrue(any("Booking Confirmed" in s for s in subjects), subjects)
        self.assertTrue(any("Payment Successful" in s for s in subjects), subjects)
        self.assertTrue(any("E-Ticket Issued" in s for s in subjects), subjects)

        # Inspect E-Ticket MIME for PDF attachment + inline QR image
        eticket_dec = next(d for d in decoded_msgs if "E-Ticket Issued" in d["subject"])
        self.assertIn("application/pdf", eticket_dec["parts_ct"])
        self.assertIn("image/png", eticket_dec["parts_ct"])
        self.assertTrue(eticket_dec["pdf"].startswith(b"%PDF-1.4"))

        # Verify duplicate trigger prevention
        count_before = len(self.sink.messages)
        email_service.trigger_booking_confirmation_and_eticket(ref, sync=True)
        self.assertEqual(len(self.sink.messages), count_before, "Duplicate transactional email must not be resent")

        # Marketing opt-out must NEVER block mandatory transactional emails
        pref_res = self.client.put("/api/auth/preferences", headers=headers, json={"notifyMarketingEmails": False})
        self.assertEqual(pref_res.status_code, 200)
        self.assertTrue(pref_res.get_json()["notifyTransactionalEmails"])

        # Schedule Change notification reaches confirmed booking even when marketing disabled
        conn = database.get_db()
        cur_f = conn.execute("SELECT dep_datetime, arr_datetime, status FROM flights WHERE id = ?", (self.flight_id,)).fetchone()
        conn.close()
        new_dep_dt = (database.parse_dt_utc(cur_f["dep_datetime"]) + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M")
        new_arr_dt = (database.parse_dt_utc(cur_f["arr_datetime"]) + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M")

        adm_hdrs = self._admin_headers()
        try:
            sched_res = self.client.put(
                f"/api/airline/flights/{self.flight_id}",
                headers=adm_hdrs,
                json={"depDateTime": new_dep_dt, "arrDateTime": new_arr_dt, "status": "DELAYED", "force": True},
            )
            self.assertEqual(sched_res.status_code, 200, sched_res.get_json())
            email_service.process_pending_emails(limit=30)
            all_subjects = [_decode_mime_summary(m["raw"])["subject"] for m in self.sink.messages]
            self.assertTrue(
                any("Flight Schedule Change" in s and pnr in s for s in all_subjects),
                all_subjects,
            )
        finally:
            conn_restore = database.get_db()
            conn_restore.execute(
                "UPDATE flights SET dep_datetime = ?, arr_datetime = ?, status = ? WHERE id = ?",
                (cur_f["dep_datetime"], cur_f["arr_datetime"], cur_f["status"], self.flight_id),
            )
            conn_restore.commit()
            conn_restore.close()

    def test_04_payment_failed_and_cancellation_and_confirmed_refund_only(self):
        user, token, _ = self._register_fresh_user(f"failref_{int(time.time()*1000)}")
        headers = {"Authorization": f"Bearer {token}"}
        seat_fail = [self.avail_seats[2]]
        seat_can = [self.avail_seats[3]]

        # 4A) Payment Failed workflow
        h1 = self.client.post("/api/bookings/hold", headers=headers, json={"flightId": self.flight_id, "seatIds": seat_fail}).get_json()
        ref1 = h1["bookingReference"]
        self.client.put(
            f"/api/bookings/{ref1}/details",
            headers=headers,
            json={"contactEmail": user["email"], "contactPhone": "01711000222", "passengers": [{"firstName": "Fail", "lastName": "Case", "passengerType": "ADULT", "seatId": seat_fail[0]}]},
        )
        self.sink.messages.clear()
        ok_f, _, code_f, _ = database.confirm_payment_atomic(
            booking_ref=ref1, account_id=user["id"], payment_method="CARD", scenario="SIMULATE_FAILURE"
        )
        self.assertFalse(ok_f)
        self.assertEqual(code_f, "PAYMENT_FAILED")
        email_service.process_pending_emails(limit=20)
        fail_subjects = [_decode_mime_summary(m["raw"])["subject"] for m in self.sink.messages]
        self.assertTrue(any("Payment Failed" in s for s in fail_subjects), fail_subjects)

        # 4B) Cancellation (GATEWAY_PENDING first -> must NOT send Refund Confirmation yet -> Reconcile SETTLED -> MUST send Refund Confirmation)
        h2 = self.client.post("/api/bookings/hold", headers=headers, json={"flightId": self.flight_id, "seatIds": seat_can}).get_json()
        ref2 = h2["bookingReference"]
        self.client.put(
            f"/api/bookings/{ref2}/details",
            headers=headers,
            json={"contactEmail": user["email"], "contactPhone": "01711000333", "passengers": [{"firstName": "Cancel", "lastName": "Flow", "passengerType": "ADULT", "seatId": seat_can[0]}]},
        )
        self._confirm_with_real_otp(headers, ref2, method="CARD")
        self.sink.messages.clear()

        can_res = self.client.post(
            "/api/bookings/cancel",
            headers=headers,
            json={"bookingReference": ref2, "reason": "Travel plan changed", "gatewayScenario": "GATEWAY_PENDING"},
        )
        self.assertEqual(can_res.status_code, 200, can_res.get_json())
        can_data = can_res.get_json()
        refund_ref = can_data["refundRef"]
        self.assertNotEqual(can_data["refundStatus"], "REFUNDED")
        email_service.process_pending_emails(limit=20)

        subjects_after_cancel = [_decode_mime_summary(m["raw"])["subject"] for m in self.sink.messages]
        self.assertTrue(any("Booking Cancelled" in s for s in subjects_after_cancel), subjects_after_cancel)
        self.assertFalse(any("Refund Confirmed" in s for s in subjects_after_cancel), "Refund confirmation must NOT send before REFUNDED settlement")

        # Now reconcile gateway refund to SETTLED (REFUNDED)
        adm_hdrs = self._admin_headers()
        rec_res = self.client.post(
            f"/api/admin/refunds/{refund_ref}/reconcile",
            headers=adm_hdrs,
            json={"outcome": "SETTLED", "note": "Gateway batch settled"},
        )
        self.assertEqual(rec_res.status_code, 200, rec_res.get_json())
        email_service.process_pending_emails(limit=20)
        subjects_after_settle = [_decode_mime_summary(m["raw"])["subject"] for m in self.sink.messages]
        self.assertTrue(any("Refund Confirmed" in s and ref2 in s for s in subjects_after_settle), subjects_after_settle)

    def test_05_password_reset_single_use_and_expiry(self):
        user, _, old_pw = self._register_fresh_user(f"pw_{int(time.time()*1000)}")
        self.sink.messages.clear()
        xhr = {"X-Requested-With": "XMLHttpRequest"}

        r1 = self.client.post("/api/auth/forgot-password", headers=xhr, json={"email": user["email"]})
        self.assertEqual(r1.status_code, 200, r1.get_json())
        dec = next(_decode_mime_summary(m["raw"]) for m in self.sink.messages if "Password Reset" in _decode_mime_summary(m["raw"])["subject"])
        m_tok = re.search(r"/reset-password\?token=([A-Za-z0-9_\-]+)", dec["html"] + "\n" + dec["text"])
        self.assertIsNotNone(m_tok)
        reset_token = m_tok.group(1)

        # Single use resets password
        r2 = self.client.post("/api/auth/reset-password", headers=xhr, json={"token": reset_token, "newPassword": "NewFlyPassword99!"})
        self.assertEqual(r2.status_code, 200, r2.get_json())

        # Reuse rejected
        r3 = self.client.post("/api/auth/reset-password", headers=xhr, json={"token": reset_token, "newPassword": "AnotherPassword99!"})
        self.assertEqual(r3.status_code, 400)

        # New password works, old fails
        self.assertEqual(self.client.post("/api/auth/login", headers=xhr, json={"username": user["username"], "password": old_pw}).status_code, 401)
        self.assertEqual(self.client.post("/api/auth/login", headers=xhr, json={"username": user["username"], "password": "NewFlyPassword99!"}).status_code, 200)

        # Expired token returns 410
        conn = database.get_db()
        row = conn.execute("SELECT id FROM password_reset_tokens WHERE account_id = ? ORDER BY id DESC LIMIT 1", (user["id"],)).fetchone()
        conn.execute("UPDATE password_reset_tokens SET used_at = NULL, expires_at = '2020-01-01 00:00:00' WHERE id = ?", (row["id"],))
        conn.commit()
        conn.close()
        r_exp = self.client.post("/api/auth/reset-password", headers=xhr, json={"token": reset_token, "newPassword": "ExpiredPassword99!"})
        self.assertEqual(r_exp.status_code, 410)

    def test_06_smtp_failure_non_blocking_admin_retry_and_rbac(self):
        user, u_token, _ = self._register_fresh_user(f"retry_{int(time.time()*1000)}")
        email_service.process_pending_emails(limit=20)
        adm_hdrs = self._admin_headers()

        # Non-admin denied on email admin endpoints
        self.assertEqual(self.client.get("/api/admin/emails", headers={"Authorization": f"Bearer {u_token}"}).status_code, 403)
        self.assertEqual(self.client.post("/api/admin/emails/test", headers={"Authorization": f"Bearer {u_token}"}, json={"recipientEmail": "x@example.com"}).status_code, 403)

        # Simulate Brevo SMTP auth failure during diagnostic email send
        os.environ["SMTP_ALLOW_NOAUTH"] = "0"
        with patch("smtplib.SMTP.login", side_effect=smtplib.SMTPAuthenticationError(535, b"5.7.8 Invalid Brevo key")):
            fail_res = self.client.post(
                "/api/admin/emails/test",
                headers=adm_hdrs,
                json={"recipientEmail": "diag@example.com", "note": "Check failure handling"},
            )
            self.assertEqual(fail_res.status_code, 502)
            fail_email = fail_res.get_json()["email"]
            self.assertEqual(fail_email["status"], "FAILED")
            self.assertNotIn("brevo_secret_key_not_leaked", str(fail_email))
            log_id = fail_email["id"]

        # Recover SMTP and test Admin Retry
        os.environ["SMTP_ALLOW_NOAUTH"] = "1"
        retry_res = self.client.post(f"/api/admin/emails/{log_id}/retry", headers=adm_hdrs, json={})
        self.assertEqual(retry_res.status_code, 200, retry_res.get_json())
        self.assertEqual(retry_res.get_json()["email"]["status"], "SENT")
        self.assertGreaterEqual(retry_res.get_json()["email"]["attempt_count"], 2)

        # Invalid email rejected cleanly
        bad_res = self.client.post("/api/admin/emails/test", headers=adm_hdrs, json={"recipientEmail": "not-an-email"})
        self.assertEqual(bad_res.status_code, 400)

        # Search & filter in admin emails dashboard
        list_res = self.client.get("/api/admin/emails?status=SENT&emailType=ADMIN_TEST_EMAIL", headers=adm_hdrs)
        self.assertEqual(list_res.status_code, 200)
        body = list_res.get_json()
        self.assertGreaterEqual(body["stats"]["sentCount"], 1)
        self.assertNotIn("brevo_secret_key_not_leaked", str(body))

    def test_07_purchase_and_cancellation_otp_use_checkout_email_not_login_default(self):
        user, token, _ = self._register_fresh_user(f"custmail_{int(time.time()*1000)}")
        headers = {"Authorization": f"Bearer {token}"}
        seat_id = self.avail_seats[4]
        purchase_email = f"checkout.buyer.{int(time.time()*1000)}@example.com"

        h = self.client.post("/api/bookings/hold", headers=headers, json={"flightId": self.flight_id, "seatIds": [seat_id]}).get_json()
        ref = h["bookingReference"]

        # Updating details with blank contactEmail must NOT silently inject login email
        upd = self.client.put(
            f"/api/bookings/{ref}/details",
            headers=headers,
            json={"contactEmail": "", "contactPhone": "01711000444", "passengers": [{"firstName": "Custom", "lastName": "Buyer", "passengerType": "ADULT", "seatId": seat_id}]},
        )
        self.assertEqual(upd.status_code, 200, upd.get_json())
        b_get = self.client.get(f"/api/bookings/{ref}", headers=headers).get_json()
        self.assertEqual((b_get.get("contact_email") or ""), "")

        # Customer provides custom purchase email -> Purchase OTP goes to custom email
        prev_host, prev_port, prev_tls = Config.SMTP_HOST, Config.SMTP_PORT, Config.SMTP_USE_TLS
        Config.SMTP_HOST = "127.0.0.1"
        Config.SMTP_PORT = self.sink.port
        Config.SMTP_USE_TLS = False
        try:
            self.sink.messages.clear()
            otp_res = self.client.post(f"/api/bookings/{ref}/payment-otp", headers=headers, json={"email": purchase_email})
            self.assertEqual(otp_res.status_code, 200, otp_res.get_json())
            pay_rcpts = " ".join(rcpt for m in self.sink.messages for rcpt in m["rcpts"])
            self.assertIn(purchase_email, pay_rcpts)
            self.assertNotIn(user["email"], pay_rcpts)

            otp_code = None
            for m in self.sink.messages:
                dec = _decode_mime_summary(m["raw"])
                if "Payment Verification OTP" in (dec.get("subject") or ""):
                    m_otp = re.search(r"(?<![A-Za-z0-9-])(\d{6})(?![A-Za-z0-9-])", dec["text"])
                    if m_otp:
                        otp_code = m_otp.group(1)
                        break
            self.assertIsNotNone(otp_code)

            conf = self.client.post(
                "/api/bookings/confirm",
                headers=headers,
                json={"bookingReference": ref, "paymentMethod": "CARD", "scenario": "SIMULATE_SUCCESS", "otpCode": otp_code},
            )
            self.assertEqual(conf.status_code, 200, conf.get_json())

            # Cancellation OTP must go to the purchase email (purchase_email), NOT login account email
            q_res = self.client.post("/api/cancellations/quote", headers=headers, json={"bookingReference": ref, "cancellationType": "VOLUNTARY"})
            self.assertEqual(q_res.status_code, 200, q_res.get_json())
            quote_id = q_res.get_json()["quoteId"]

            self.sink.messages.clear()
            init_res = self.client.post(
                "/api/cancellations/requests/initiate",
                headers=headers,
                json={"bookingReference": ref, "quoteId": quote_id, "customerAgreed": True, "reason": "Test purchase email OTP"},
            )
            self.assertEqual(init_res.status_code, 201, init_res.get_json())
            can_rcpts = " ".join(rcpt for m in self.sink.messages for rcpt in m["rcpts"])
            self.assertIn(purchase_email, can_rcpts)
            self.assertNotIn(user["email"], can_rcpts)
        finally:
            Config.SMTP_HOST, Config.SMTP_PORT, Config.SMTP_USE_TLS = prev_host, prev_port, prev_tls


if __name__ == "__main__":
    unittest.main(verbosity=2)
