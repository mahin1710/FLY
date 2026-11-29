"""
FLY Authentication & Profile API Blueprint
"""

import hashlib
import secrets
from datetime import datetime, timedelta
from flask import Blueprint, request, jsonify, redirect, make_response, session
import database
from config import Config
from fly.config.email_config import get_email_config
from fly.middleware.auth import (
    check_rate_limit,
    get_auth_token_from_request,
    get_current_user,
    require_auth,
)
from fly.services import email_service

auth_bp = Blueprint("auth", __name__)


def _issue_session_response(acc_row, display_name: str, status_code: int = 200):
    token = secrets.token_hex(32)
    now_dt = datetime.utcnow()
    expires_dt = now_dt + timedelta(days=Config.SESSION_TTL_DAYS)
    created_at = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    expires_at = expires_dt.strftime("%Y-%m-%d %H:%M:%S")
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "local").split(",")[0].strip()
    ua = (request.headers.get("User-Agent") or "")[:200]

    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO auth_sessions (token, account_id, username, role, airline_id, ip_address, user_agent, created_at, expires_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (token, acc_row["id"], acc_row["username"], acc_row["role"], acc_row["id_airline"], ip, ua, created_at, expires_at),
    )
    conn.commit()
    conn.close()

    role_norm = (acc_row["role"] or "PASSENGER").upper()
    payload = {
        "success": True,
        "token": token,
        "user": {
            "id": acc_row["id"],
            "username": acc_row["username"],
            "role": role_norm,
            "displayName": display_name,
            "email": acc_row["emailAddress"],
            "location": acc_row["location"] or "Dhaka, Bangladesh",
            "airlineId": acc_row["id_airline"],
            "id_airline": acc_row["id_airline"],
        },
    }
    resp = make_response(jsonify(payload), status_code)
    resp.set_cookie(
        "auth_token",
        token,
        max_age=Config.SESSION_TTL_DAYS * 86400,
        httponly=True,
        samesite="Lax",
        secure=(Config.ENV == "production"),
        path="/",
    )
    return resp


@auth_bp.route("/api/auth/login", methods=["POST"])
def api_login():
    data = request.get_json() or {}
    username = (data.get("username") or "").strip()
    password = (data.get("password") or "").strip()
    if not check_rate_limit("login", limit=25, window_seconds=300, key_suffix=username.lower() or "anon") or not check_rate_limit("login_ip", limit=150, window_seconds=300):
        return jsonify({"error": "Too many login attempts. Please wait a few minutes.", "code": "RATE_LIMITED"}), 429
    if not username or not password:
        return jsonify({"error": "Username or email and password are required."}), 400

    conn = database.get_db()
    cursor = conn.cursor()
    acc = cursor.execute(
        """
        SELECT a.*, p.firstName, p.lastName
        FROM accounts a
        LEFT JOIN passengers p ON a.id_passenger = p.id
        WHERE (a.username = ? COLLATE NOCASE OR a.emailAddress = ? COLLATE NOCASE)
        """,
        (username, username),
    ).fetchone()

    if not acc or not database.verify_password(password, acc["password"]):
        conn.close()
        return jsonify({"error": "Invalid credentials."}), 401

    if "is_active" in acc.keys() and acc["is_active"] == 0:
        conn.close()
        return jsonify({"error": "Account is deactivated."}), 403

    # Upgrade plaintext legacy password transparently upon valid login
    if acc["password"] and not str(acc["password"]).startswith("scrypt:"):
        cursor.execute("UPDATE accounts SET password = ? WHERE id = ?", (database.hash_password(password), acc["id"]))
        conn.commit()
    conn.close()

    display_name = acc["display_name"]
    if not display_name and (acc["firstName"] or acc["lastName"]):
        display_name = f"{acc['firstName'] or ''} {acc['lastName'] or ''}".strip()
    if not display_name:
        display_name = acc["username"]

    return _issue_session_response(acc, display_name, 200)


@auth_bp.route("/api/auth/register", methods=["POST"])
def api_register():
    if not check_rate_limit("register", limit=15, window_seconds=300):
        return jsonify({"error": "Too many registration attempts. Please try again later.", "code": "RATE_LIMITED"}), 429

    data = request.get_json() or {}
    username = (data.get("username") or "").strip()
    password = (data.get("password") or "").strip()
    email = (data.get("email") or "").strip()
    first_name = (data.get("firstName") or "").strip()
    last_name = (data.get("lastName") or "").strip()
    location = (data.get("location") or "Dhaka, Bangladesh").strip()

    if not username or len(username) < 3:
        return jsonify({"error": "Username must be at least 3 characters."}), 400
    if not password or len(password) < 6:
        return jsonify({"error": "Password must be at least 6 characters."}), 400
    if not email or "@" not in email:
        return jsonify({"error": "A valid email address is required."}), 400
    if not first_name or not last_name:
        return jsonify({"error": "First name and last name are required."}), 400

    conn = database.get_db(isolation_level=None)
    cursor = conn.cursor()
    try:
        cursor.execute("BEGIN IMMEDIATE;")
        dup = cursor.execute(
            "SELECT id FROM accounts WHERE username = ? COLLATE NOCASE OR emailAddress = ? COLLATE NOCASE",
            (username, email),
        ).fetchone()
        if dup:
            cursor.execute("ROLLBACK;")
            return jsonify({"error": "Username or email is already registered.", "code": "DUPLICATE_ACCOUNT"}), 409

        cursor.execute(
            "INSERT INTO passengers (firstName, lastName, country) VALUES (?, ?, 'Bangladesh')",
            (first_name, last_name),
        )
        pax_id = cursor.lastrowid
        display_name = f"{first_name} {last_name}".strip()
        cursor.execute(
            """
            INSERT INTO accounts (id_passenger, id_airline, username, password, emailAddress, role, display_name, location, is_active)
            VALUES (?, NULL, ?, ?, ?, 'PASSENGER', ?, ?, 1)
            """,
            (pax_id, username, database.hash_password(password), email, display_name, location),
        )
        acc_id = cursor.lastrowid
        raw_ver_token = secrets.token_urlsafe(32)
        ver_hash = hashlib.sha256(f"{Config.SECRET_KEY}:{raw_ver_token}".encode("utf-8")).hexdigest()
        now_dt = datetime.utcnow()
        ver_exp = (now_dt + timedelta(hours=get_email_config().email_verification_expiry_hours)).strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute(
            """
            INSERT INTO email_verification_tokens (account_id, email, token_hash, expires_at, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (acc_id, email, ver_hash, ver_exp, now_dt.strftime("%Y-%m-%d %H:%M:%S")),
        )
        cursor.execute("COMMIT;")

        try:
            email_service.trigger_registration_confirmation(
                account_id=acc_id,
                full_name=display_name,
                username=username,
                email=email,
                verification_token=raw_ver_token,
            )
        except Exception:
            pass

        acc_row = conn.execute("SELECT * FROM accounts WHERE id = ?", (acc_id,)).fetchone()
        return _issue_session_response(acc_row, display_name, 201)
    except Exception:
        try:
            cursor.execute("ROLLBACK;")
        except Exception:
            pass
        return jsonify({"error": "Registration failed due to a server error. Please try again."}), 500
    finally:
        conn.close()


@auth_bp.route("/api/auth/me", methods=["GET"])
def api_auth_me():
    user = get_current_user()
    if not user:
        return jsonify({"error": "Unauthorized", "code": "UNAUTHORIZED"}), 401
    user_data = dict(user)
    user_data.pop("token", None)
    return jsonify({"authenticated": True, "user": user_data})


@auth_bp.route("/api/auth/profile", methods=["GET", "PUT"])
@require_auth
def api_auth_profile():
    user = get_current_user()
    conn = database.get_db()
    cursor = conn.cursor()

    if request.method == "GET":
        row = cursor.execute(
            """
            SELECT a.id, a.username, a.emailAddress, a.role, a.display_name, a.location, a.id_airline,
                   p.firstName, p.lastName, p.birthDate, p.gender, p.country
            FROM accounts a
            LEFT JOIN passengers p ON a.id_passenger = p.id
            WHERE a.id = ?
            """,
            (user["id"],),
        ).fetchone()
        conn.close()
        if not row:
            return jsonify({"error": "Account not found"}), 404
        return jsonify({"profile": dict(row)})

    data = request.get_json() or {}
    display_name = (data.get("displayName") or "").strip()
    email = (data.get("email") or "").strip()
    location = (data.get("location") or "").strip()
    first_name = (data.get("firstName") or "").strip()
    last_name = (data.get("lastName") or "").strip()
    current_password = (data.get("currentPassword") or "").strip()
    new_password = (data.get("newPassword") or "").strip()

    acc = cursor.execute("SELECT * FROM accounts WHERE id = ?", (user["id"],)).fetchone()
    if not acc:
        conn.close()
        return jsonify({"error": "Account not found"}), 404

    if new_password:
        if len(new_password) < 6:
            conn.close()
            return jsonify({"error": "New password must be at least 6 characters."}), 400
        if not database.verify_password(current_password, acc["password"]):
            conn.close()
            return jsonify({"error": "Current password is incorrect."}), 400
        cursor.execute("UPDATE accounts SET password = ? WHERE id = ?", (database.hash_password(new_password), user["id"]))

    if display_name:
        cursor.execute("UPDATE accounts SET display_name = ? WHERE id = ?", (display_name, user["id"]))
    if email:
        dup_email = cursor.execute(
            "SELECT id FROM accounts WHERE emailAddress = ? COLLATE NOCASE AND id != ?",
            (email, user["id"]),
        ).fetchone()
        if dup_email:
            conn.close()
            return jsonify({"error": "Email address already in use."}), 409
        cursor.execute("UPDATE accounts SET emailAddress = ? WHERE id = ?", (email, user["id"]))
    if location:
        cursor.execute("UPDATE accounts SET location = ? WHERE id = ?", (location, user["id"]))

    if acc["id_passenger"] and (first_name or last_name):
        if first_name:
            cursor.execute("UPDATE passengers SET firstName = ? WHERE id = ?", (first_name, acc["id_passenger"]))
        if last_name:
            cursor.execute("UPDATE passengers SET lastName = ? WHERE id = ?", (last_name, acc["id_passenger"]))

    conn.commit()
    updated = cursor.execute("SELECT id, username, emailAddress, role, display_name, location, id_airline FROM accounts WHERE id = ?", (user["id"],)).fetchone()
    conn.close()
    return jsonify({
        "success": True,
        "message": "Profile updated successfully.",
        "user": {
            "id": updated["id"],
            "username": updated["username"],
            "role": (updated["role"] or "PASSENGER").upper(),
            "displayName": updated["display_name"] or updated["username"],
            "email": updated["emailAddress"],
            "location": updated["location"] or "Dhaka, Bangladesh",
            "airlineId": updated["id_airline"],
        },
    })


@auth_bp.route("/logout", methods=["GET", "POST"])
def web_logout():
    token = get_auth_token_from_request()
    if token:
        try:
            conn = database.get_db()
            conn.execute("DELETE FROM auth_sessions WHERE token = ?", (token,))
            conn.commit()
            conn.close()
        except Exception:
            pass
    try:
        session.clear()
    except Exception:
        pass
    resp = make_response(redirect("/login"))
    resp.set_cookie("auth_token", "", expires=0, max_age=0, path="/")
    resp.set_cookie("session", "", expires=0, max_age=0, path="/")
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, private"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


@auth_bp.route("/api/auth/logout", methods=["POST"])
def api_logout():
    token = get_auth_token_from_request()
    if token:
        try:
            conn = database.get_db()
            conn.execute("DELETE FROM auth_sessions WHERE token = ?", (token,))
            conn.commit()
            conn.close()
        except Exception:
            pass
    try:
        session.clear()
    except Exception:
        pass
    resp = jsonify({"success": True, "message": "Logged out successfully."})
    resp.set_cookie("auth_token", "", expires=0, max_age=0, path="/")
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, private"
    return resp


def _hash_security_token(raw_token: str) -> str:
    return hashlib.sha256(f"{Config.SECRET_KEY}:{(raw_token or '').strip()}".encode("utf-8")).hexdigest()


@auth_bp.route("/api/auth/verify-email", methods=["GET", "POST"])
def api_verify_email():
    raw_token = (
        request.args.get("token")
        or (request.get_json(silent=True) or {}).get("token")
        or ""
    ).strip()
    if not raw_token:
        return jsonify({"error": "Verification token is required."}), 400

    tok_hash = _hash_security_token(raw_token)
    now_iso = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    conn = database.get_db()
    try:
        row = conn.execute(
            "SELECT * FROM email_verification_tokens WHERE token_hash = ?",
            (tok_hash,),
        ).fetchone()
        if not row:
            return jsonify({"error": "Invalid verification link."}), 404
        if row["verified_at"]:
            return jsonify({"success": True, "alreadyVerified": True, "message": "Email address is already verified."})
        if row["expires_at"] < now_iso:
            return jsonify({"error": "Verification link has expired.", "code": "TOKEN_EXPIRED"}), 410

        conn.execute(
            "UPDATE email_verification_tokens SET verified_at = ? WHERE id = ?",
            (now_iso, row["id"]),
        )
        conn.execute(
            "UPDATE accounts SET email_verified = 1, email_verified_at = ? WHERE id = ?",
            (now_iso, row["account_id"]),
        )
        database.log_audit_event(
            conn.cursor(),
            event_type="EMAIL_VERIFIED",
            result="SUCCESS",
            actor_id=row["account_id"],
            details=f"Verified email {row['email']}",
        )
        conn.commit()
        if request.method == "GET" and "text/html" in (request.headers.get("Accept") or ""):
            return redirect("/login?verified=1")
        return jsonify({"success": True, "message": "Your email address has been verified."})
    finally:
        conn.close()


@auth_bp.route("/api/auth/forgot-password", methods=["POST"])
def api_forgot_password():
    data = request.get_json(silent=True) or {}
    identifier = (data.get("email") or data.get("username") or "").strip()
    if not identifier:
        return jsonify({"error": "Email address or username is required."}), 400
    if not check_rate_limit("forgot_pw", limit=5, window_seconds=300, key_suffix=identifier.lower()) or not check_rate_limit("forgot_pw_ip", limit=25, window_seconds=300):
        return jsonify({"error": "Too many password reset requests. Please wait a few minutes.", "code": "RATE_LIMITED"}), 429

    generic_msg = "If an account matches that email address, a password reset link has been sent."
    conn = database.get_db()
    try:
        acc = conn.execute(
            """
            SELECT a.*, p.firstName, p.lastName
            FROM accounts a
            LEFT JOIN passengers p ON a.id_passenger = p.id
            WHERE (a.emailAddress = ? COLLATE NOCASE OR a.username = ? COLLATE NOCASE)
              AND COALESCE(a.is_active, 1) = 1
            """,
            (identifier, identifier),
        ).fetchone()
        if not acc or not acc["emailAddress"] or "@" not in acc["emailAddress"]:
            return jsonify({"success": True, "message": generic_msg})

        cfg = get_email_config()
        now_dt = datetime.utcnow()
        now_iso = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        exp_iso = (now_dt + timedelta(minutes=cfg.password_reset_expiry_minutes)).strftime("%Y-%m-%d %H:%M:%S")
        raw_token = secrets.token_urlsafe(32)
        tok_hash = _hash_security_token(raw_token)
        ip = request.headers.get("X-Forwarded-For", request.remote_addr or "local").split(",")[0].strip()

        cur = conn.cursor()
        cur.execute(
            "UPDATE password_reset_tokens SET used_at = ? WHERE account_id = ? AND used_at IS NULL",
            (now_iso, acc["id"]),
        )
        cur.execute(
            """
            INSERT INTO password_reset_tokens (account_id, token_hash, expires_at, requested_ip, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (acc["id"], tok_hash, exp_iso, ip, now_iso),
        )
        tok_id = cur.lastrowid
        database.log_audit_event(
            cur,
            event_type="PASSWORD_RESET_REQUESTED",
            result="SUCCESS",
            actor_id=acc["id"],
            details="Issued single-use password reset token",
            ip_address=ip,
        )
        conn.commit()
    finally:
        conn.close()

    full_name = acc["display_name"] or f"{acc['firstName'] or ''} {acc['lastName'] or ''}".strip() or acc["username"]
    try:
        email_service.trigger_password_reset_email(
            account_id=acc["id"],
            full_name=full_name,
            username=acc["username"],
            email=acc["emailAddress"],
            raw_token=raw_token,
            token_id=tok_id,
            expiry_minutes=cfg.password_reset_expiry_minutes,
        )
    except Exception:
        pass
    return jsonify({"success": True, "message": generic_msg})


@auth_bp.route("/api/auth/reset-password", methods=["POST"])
def api_reset_password():
    data = request.get_json(silent=True) or {}
    raw_token = (data.get("token") or "").strip()
    new_password = (data.get("newPassword") or data.get("password") or "").strip()
    if not raw_token:
        return jsonify({"error": "Reset token is required."}), 400
    if len(new_password) < 6:
        return jsonify({"error": "New password must be at least 6 characters."}), 400

    tok_hash = _hash_security_token(raw_token)
    now_iso = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "local").split(",")[0].strip()

    conn = database.get_db(isolation_level=None)
    cur = conn.cursor()
    try:
        cur.execute("BEGIN IMMEDIATE;")
        row = cur.execute(
            "SELECT * FROM password_reset_tokens WHERE token_hash = ?",
            (tok_hash,),
        ).fetchone()
        if not row:
            cur.execute("ROLLBACK;")
            return jsonify({"error": "Invalid password reset link.", "code": "INVALID_TOKEN"}), 400
        if row["used_at"]:
            cur.execute("ROLLBACK;")
            return jsonify({"error": "This password reset link has already been used.", "code": "TOKEN_USED"}), 400
        if row["expires_at"] < now_iso:
            cur.execute("ROLLBACK;")
            return jsonify({"error": "This password reset link has expired. Please request a new one.", "code": "TOKEN_EXPIRED"}), 410

        cur.execute(
            "UPDATE accounts SET password = ? WHERE id = ?",
            (database.hash_password(new_password), row["account_id"]),
        )
        cur.execute(
            "UPDATE password_reset_tokens SET used_at = ? WHERE id = ?",
            (now_iso, row["id"]),
        )
        # Invalidate existing sessions after password reset
        cur.execute("DELETE FROM auth_sessions WHERE account_id = ?", (row["account_id"],))
        database.log_audit_event(
            cur,
            event_type="PASSWORD_RESET_COMPLETED",
            result="SUCCESS",
            actor_id=row["account_id"],
            details="Password updated using single-use reset token",
            ip_address=ip,
        )
        cur.execute("COMMIT;")
        return jsonify({"success": True, "message": "Your password has been reset. You can now sign in."})
    except Exception:
        try:
            cur.execute("ROLLBACK;")
        except Exception:
            pass
        return jsonify({"error": "Could not reset password. Please try again."}), 500
    finally:
        conn.close()


@auth_bp.route("/api/auth/preferences", methods=["GET", "PUT"])
@require_auth
def api_email_preferences():
    user = get_current_user()
    conn = database.get_db()
    try:
        if request.method == "GET":
            row = conn.execute(
                """
                SELECT emailAddress, email_verified, email_verified_at,
                       notify_transactional_emails, notify_marketing_emails, notify_schedule_updates
                FROM accounts WHERE id = ?
                """,
                (user["id"],),
            ).fetchone()
            return jsonify({
                "email": row["emailAddress"],
                "emailVerified": bool(row["email_verified"]),
                "emailVerifiedAt": row["email_verified_at"],
                "notifyTransactionalEmails": True,  # Mandatory security & booking emails cannot be disabled
                "notifyMarketingEmails": bool(row["notify_marketing_emails"] if row["notify_marketing_emails"] is not None else 1),
                "notifyScheduleUpdates": True,
            })

        data = request.get_json(silent=True) or {}
        mkt = 1 if bool(data.get("notifyMarketingEmails", True)) else 0
        # Mandatory transactional & flight schedule updates stay locked ON (1)
        conn.execute(
            """
            UPDATE accounts
            SET notify_marketing_emails = ?,
                notify_transactional_emails = 1,
                notify_schedule_updates = 1
            WHERE id = ?
            """,
            (mkt, user["id"]),
        )
        conn.commit()
        return jsonify({
            "success": True,
            "notifyTransactionalEmails": True,
            "notifyMarketingEmails": bool(mkt),
            "notifyScheduleUpdates": True,
            "message": "Email preferences saved. Mandatory booking, payment, e-ticket, security, and schedule emails remain enabled.",
        })
    finally:
        conn.close()

# --- Password Hashing & Auth Helpers (from database.py) ---

"""
PART 3: Password Hashing & Audit Helpers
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

def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt.encode("utf-8"),
        n=16384,
        r=8,
        p=1,
        maxmem=0,
        dklen=64,
    )
    return f"scrypt:{salt}:{derived.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    if not stored_hash or not password:
        return False
    if stored_hash.startswith("scrypt:"):
        parts = stored_hash.split(":")
        if len(parts) != 3:
            return False
        salt = parts[1]
        orig_key = parts[2]
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt.encode("utf-8"),
            n=16384,
            r=8,
            p=1,
            maxmem=0,
            dklen=64,
        )
        if secrets.compare_digest(derived.hex(), orig_key):
            return True
        try:
            derived_hex = hashlib.scrypt(
                password.encode("utf-8"),
                salt=bytes.fromhex(salt),
                n=16384,
                r=8,
                p=1,
                maxmem=0,
                dklen=64,
            )
            if secrets.compare_digest(derived_hex.hex(), orig_key):
                return True
        except Exception:
            pass
        return False
    return secrets.compare_digest(stored_hash, password) or secrets.compare_digest(stored_hash, password.strip())


def log_audit_event(
    cursor,
    event_type: str,
    result: str,
    actor_id=None,
    actor_role=None,
    airline_id=None,
    flight_id=None,
    seat_codes=None,
    reservation_ref=None,
    details=None,
    ip_address=None,
):
    """Writes an immutable concurrency or administrative audit log record (no PII/secrets)."""
    try:
        now_iso = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute(
            """
            INSERT INTO audit_logs (
                event_type, result, actor_id, actor_role, id_airline,
                flight_id, seat_codes, reservation_ref, details, ip_address, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_type,
                result,
                actor_id,
                actor_role,
                airline_id,
                flight_id,
                seat_codes,
                reservation_ref,
                details,
                ip_address,
                now_iso,
            ),
        )
    except Exception:
        pass


