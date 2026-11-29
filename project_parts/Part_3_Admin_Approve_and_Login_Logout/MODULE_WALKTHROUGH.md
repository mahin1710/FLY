# Module Walkthrough: Admin Approve & Login-Logout

- **Branch:** `feature/admin-approve-and-login-logout`
- **Maintainer Account:** `@Sanr001`

## 1. Login, Registration, Logout & Password Security
- Backend Routes & Hashing: `backend/auth_login_logout_routes.py` (`/api/auth/login`, `/api/auth/register`, `/logout`, `/api/auth/logout`, `/api/auth/verify-email`, `/api/auth/forgot-password`, `/api/auth/reset-password`, `scrypt` hashing)
- Security Middleware: `backend/security_middleware.py` (`require_auth`, `require_roles`, `verify_booking_access`, rate limiting, CSRF origin guard)
- Frontend: `frontend/js/auth_portal.js`, `frontend/js/shell.js`, `frontend/js/api_client.js`, `frontend/templates/auth.html`, `frontend/templates/base.html`

## 2. Admin Approval, Refund Settlement & Operations
- Admin Routes: `backend/admin_approve_routes.py` (`/api/admin/cancellations/.../approve`, `/reject`, `/api/admin/refunds/.../reconcile`, `/manual`, `/api/admin/emails/...`)
- Services: `backend/services/cancellation_approval_service.py`, `otp_service.py`, `brevo_smtp_service.py`, `email_service.py`
- Frontend: `frontend/templates/admin_operations.html`, `frontend/js/admin_console.js`

## 3. Verification Suites Included
- `tests/test_admin_approved_cancellation_otp.py`
- `tests/test_security_rbac_isolation.py`
- `tests/test_brevo_email_system.py`
