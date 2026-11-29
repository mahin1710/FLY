"""
FLY FLIGHT BOOKING & TICKET MANAGEMENT SYSTEM — PYTHON FLASK ENTRYPOINT
Author: mahin1710

Modular Blueprint Architecture:
- pages_bp:     Public, Passenger, and Administration HTML routes
- auth_bp:      scrypt authentication, registration, profile, logout
- catalog_bp:   Airports, live flight search, SSE/polling seat map, fares, promos
- bookings_bp:  Atomic 10-min seat locks, extensions, mock payment, PNR/PDF/QR tickets
- admin_bp:     Tenant-isolated Airline Admin & System Admin operations
"""

import os
import threading
from urllib.parse import urlparse
from flask import Flask, render_template, send_from_directory, request, jsonify
from config import Config
import database
from fly.routes.pages import pages_bp
from fly.routes.auth import auth_bp
from fly.routes.catalog import catalog_bp
from fly.routes.bookings import bookings_bp
from fly.routes.admin import admin_bp
from fly.config.email_config import validate_email_config
from fly.services import email_service

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

app = Flask(
    __name__,
    template_folder=os.path.join(BASE_DIR, "templates"),
    static_folder=os.path.join(BASE_DIR, "static"),
    static_url_path="",
)
app.secret_key = Config.SECRET_KEY
app.config["TEMPLATES_AUTO_RELOAD"] = True

# Non-destructive database schema migration & seed check
database.init_db()
validate_email_config(log_warnings=True)
email_service.start_email_worker()

# Register modular Blueprints
app.register_blueprint(pages_bp)
app.register_blueprint(auth_bp)
app.register_blueprint(catalog_bp)
app.register_blueprint(bookings_bp)
app.register_blueprint(admin_bp)


@app.before_request
def csrf_origin_guard():
    """Enforce strict same-origin/CORS boundary on state-changing API routes."""
    if request.method in ("POST", "PUT", "DELETE", "PATCH") and request.path.startswith("/api/"):
        origin = (request.headers.get("Origin") or "").strip()
        if origin and not Config.is_allowed_origin(origin):
            return jsonify({"error": "Cross-origin state-changing request rejected by CSRF protection.", "code": "CSRF_REJECTED"}), 403
        referer = (request.headers.get("Referer") or "").strip()
        if not origin and referer:
            parsed = urlparse(referer)
            ref_origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else ""
            if ref_origin and not Config.is_allowed_origin(ref_origin):
                return jsonify({"error": "Cross-site referer rejected by CSRF protection.", "code": "CSRF_REJECTED"}), 403
        # Reject browser cookie-only form submissions lacking CSRF custom header or Bearer token
        if request.headers.get("Cookie") and not request.headers.get("Authorization") and not request.headers.get("X-Requested-With") and not origin:
            return jsonify({"error": "Missing CSRF request header.", "code": "CSRF_HEADER_REQUIRED"}), 403


@app.after_request
def apply_security_and_cors_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")

    origin = request.headers.get("Origin")
    if origin and Config.is_allowed_origin(origin):
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Credentials"] = "true"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, Idempotency-Key, X-Requested-With"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
    return response


@app.errorhandler(404)
def page_not_found(e):
    return render_template("404.html"), 404


@app.route("/css/<path:filename>")
def serve_css(filename):
    return send_from_directory(os.path.join(app.static_folder, "css"), filename)


@app.route("/js/<path:filename>")
def serve_js(filename):
    return send_from_directory(os.path.join(app.static_folder, "js"), filename)


@app.route("/images/<path:filename>")
def serve_images(filename):
    return send_from_directory(os.path.join(app.static_folder, "images"), filename)


def _start_lock_expiry_scheduler():
    """Background daemon that automatically releases expired temporary seat locks and polls pending gateway refunds."""
    interval = max(10, Config.LOCK_SWEEP_INTERVAL_SECONDS)

    def _sweep_loop():
        try:
            database.cleanup_expired_holds()
            from fly.services import cancellation_refund_service
            cancellation_refund_service.run_background_reconciliation_sweep()
        except Exception:
            pass
        timer = threading.Timer(interval, _sweep_loop)
        timer.daemon = True
        timer.start()

    timer = threading.Timer(interval, _sweep_loop)
    timer.daemon = True
    timer.start()


if __name__ == "__main__":
    _start_lock_expiry_scheduler()
    ssl_ctx = None
    if Config.ENABLE_DEV_HTTPS:
        if Config.SSL_CERT_FILE and Config.SSL_KEY_FILE:
            ssl_ctx = (Config.SSL_CERT_FILE, Config.SSL_KEY_FILE)
        else:
            try:
                import cryptography  # noqa: F401
                ssl_ctx = "adhoc"
            except ImportError:
                print("  [WARN] ENABLE_DEV_HTTPS requested but 'cryptography' is not installed; falling back to HTTP.")

    proto = "https" if ssl_ctx else "http"
    print("========================================================")
    print("  FLY Flight Booking & Ticket Management System")
    print("  Author: mahin1710")
    print(f"  Server running on {proto}://{Config.HOST}:{Config.PORT}")
    print(f"  Local URL: {proto}://localhost:{Config.PORT}")
    print(f"  QR Verify Base URL ({Config.ENV}): {Config.get_qr_verify_base_url()}")
    print("========================================================")
    app.run(host=Config.HOST, port=Config.PORT, debug=Config.DEBUG, threaded=True, ssl_context=ssl_ctx)
