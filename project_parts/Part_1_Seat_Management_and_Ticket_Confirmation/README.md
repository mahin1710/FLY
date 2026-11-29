# Part 1 — Seat Management and Ticket Confirmation

## Scope Covered
1. **Real-Time Cabin Seat Management**
   - Fetches live cabin layout (`First`, `Business`, `Economy`), seat categories (`Standard` vs `Exit Row` / Extra Legroom fee), and availability (`AVAILABLE`, `HELD`, `BOOKED`) plus live `SSE` stream updates.
   - Prevents double booking via SQLite `BEGIN IMMEDIATE` write locks, ascending seat-ID locking order, partial unique active-reservation index (`idx_active_seat_reservation`), `15-minute` hold TTL, controlled `2-minute` extension (`extend_lock_atomic`), and automatic expiry cleanup (`cleanup_expired_holds`).
2. **Dynamic Passenger & Infant Seat Pricing**
   - Server-revalidated decimal-safe pricing (`calculate_fare_breakdown`): Adult (`100%`), Child (`75%`), Seated Infant (`50%`, `BDT 0` lap fee), Lap Infant (`10%` lap fee, no aircraft seat reserved), plus taxes, baggage, and promo discounts.
   - Switching an infant from Separate Seat to Lap Infant releases the seat immediately back to inventory.
3. **Payment Confirmation, QR & PDF E-Ticket Generation**
   - Checkout email OTP verification (`api_send_payment_otp`), idempotent payment processing (`confirm_payment_atomic` supporting `SIMULATE_SUCCESS`, `SIMULATE_FAILURE`, `SIMULATE_TIMEOUT`), unique 6-character PNR, per-passenger e-ticket numbers, cryptographic HMAC-SHA256 QR tokens (`qr_service.py`), downloadable `%PDF-1.4` tickets (`pdf_service.py`), and Brevo SMTP Booking Confirmation + E-Ticket emails.

## Files in This Folder

### Backend (`backend/`)
- [seat_and_ticket_routes.py](./backend/seat_and_ticket_routes.py) — API endpoints extracted from `fly/routes/catalog.py` & `fly/routes/bookings.py` (`/api/flights/<id>/seats`, `/seats/stream`, `/api/flights/fare-breakdown`, `/api/bookings/hold`, `/extend-lock`, `/details`, `/payment-otp`, `/confirm`, `/api/tickets/<ref>/pdf`, `/qr.png`, `/verify/<token>`).
- [seat_and_ticket_db.py](./backend/seat_and_ticket_db.py) — ACID SQLite transaction & fare functions extracted from `database.py` (`get_flight_seats`, `calculate_fare_breakdown`, `hold_seats_atomic`, `extend_lock_atomic`, `_issue_tickets_and_qr_in_tx`, `confirm_payment_atomic`, `get_ticket_data`).
- [qr_service.py](./backend/services/qr_service.py) — Cryptographic QR token derivation/hashing, SVG/PNG/RGB generation, verification, and staff check-in.
- [pdf_service.py](./backend/services/pdf_service.py) — `%PDF-1.4` multi-passenger electronic ticket generator embedding lossless QR code + fare breakdown.

### Frontend (`frontend/`)
- Templates: `seat_map.html`, `checkout.html`, `ticket.html`, `ticket_verify.html`, `booking_status.html`, `payment_result.html`, `staff_scanner.html`, `booking_confirmation.html`, `ticket_issued.html`, `payment_success.html`, `payment_failed.html`.
- JavaScript: `seat_selection.js`, `checkout_portal.js`, `staff_scanner.js`.
