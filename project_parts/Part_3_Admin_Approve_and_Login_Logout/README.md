# Part 3 — Admin Approve and Login-Logout

## Scope Covered
1. **Login, Registration, Logout & Password Security**
   - `scrypt` salted password hashing (`hash_password` / `verify_password`), transparent legacy upgrade on login, `POST /api/auth/login`, `POST /api/auth/register` (with Brevo confirmation email & email verification token), `GET /api/auth/verify-email`, single-use `POST /api/auth/forgot-password` & `POST /api/auth/reset-password`, and full session invalidation on `POST /api/auth/logout` & `/logout` (clears DB `auth_sessions`, Flask session, and `auth_token` cookie).
   - Protected by `require_auth`, `require_roles`, IDOR ownership check (`verify_booking_access`), sliding-window rate limiting, and `csrf_origin_guard`.
2. **Admin Cancellation Approval, Refund Settlement & Operations Console**
   - Tenant-isolated admin operations (`AIRLINE_ADMIN` restricted to own airline; `SYSTEM_ADMIN`/`SUPER_ADMIN` global):
     - **Approve / Reject Cancellation Requests:** `GET /api/admin/cancellations`, `POST /api/admin/cancellations/<req_ref>/approve` (`admin_approve_request`), and `POST /api/admin/cancellations/<req_ref>/reject` (`admin_reject_request`). Approving releases seats and triggers gateway/manual refund + cancellation/OTP emails; rejecting preserves ticket and seats active.
     - **Refund Settlement & Schedule Notifications:** Gateway reconciliation (`reconcile_gateway_refund`), manual refund settlement (`process_manual_refund_operation`), flight schedule updates triggering `FLIGHT_SCHEDULE_CHANGE` emails, and **Email Management** dashboard (`/api/admin/emails`, retry, test email).

## Files in This Folder

### Backend (`backend/`)
- [auth_login_logout_routes.py](./backend/auth_login_logout_routes.py) — Login, registration, logout, profile, email verification, password reset, notification preferences (`fly/routes/auth.py`), and `scrypt` password helpers (`database.py`).
- [security_middleware.py](./backend/security_middleware.py) — Auth decorators, RBAC guard, rate limiter (`fly/middleware/auth.py`), and CSRF origin protection (`app.py`).
- [admin_approve_routes.py](./backend/admin_approve_routes.py) — Admin dashboard KPIs, cancellation approve/reject, refund reconciliation/manual approval, flight management, and email logs/retry endpoints extracted from `fly/routes/admin.py`.
- Services (`backend/services/`): `cancellation_approval_service.py`, `otp_service.py`, `brevo_smtp_service.py`, `email_service.py`, `email_config.py`.

### Frontend (`frontend/`)
- Templates: `base.html`, `auth.html`, `admin_operations.html`, `registration_confirmation.html`, `password_reset.html`, `refund_confirmation.html`, `flight_schedule_changed.html`.
- JavaScript: `auth_portal.js`, `shell.js` (navbar auth state & logout action), `admin_console.js`, `api_client.js`.
