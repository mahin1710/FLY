# Part 2 — Airline Sorting and Ticket Deletion

## Scope Covered
1. **Live Flight Search, Airline Filtering & Multi-Criteria Sorting**
   - Autocomplete airport/city/country lookup (`api_airports_search`), popular routes, filter facet discovery (`api_flight_filter_options`), and live flight search (`api_search_flights`).
   - Supports filtering by **airline (`airlineId`)**, **stops (`0`, `1+`)**, **cabin class**, **price range**, and **departure time window**, plus sorting by cheapest fare, duration, or departure timestamp across one-way, round-trip, and multi-city searches.
2. **Ticket Deletion, Booking Cancellation & Refund Engine**
   - Allows passengers to delete/cancel held or confirmed tickets either via direct cancellation (`POST /api/bookings/cancel`), immutable quote-and-confirm cancellation (`POST /api/cancellations/quote`, `POST /api/cancellations/confirm`), or OTP-verified cancellation requests (`POST /api/cancellations/requests/initiate`, `verify-otp`).
   - Atomically releases held/booked aircraft seats back to public inventory, revokes ticket QR verification tokens (`qr_service.revoke_qr_tokens`), computes airline penalties and service fees in minor units (`paisa`), records ledger entries, and dispatches `BOOKING_CANCELLATION` transactional emails.

## Files in This Folder

### Backend (`backend/`)
- [airline_sorting_routes.py](./backend/airline_sorting_routes.py) — Airport lookup, airline filters, multi-criteria sorting, and flight search endpoints extracted from `fly/routes/catalog.py`.
- [ticket_deletion_routes.py](./backend/ticket_deletion_routes.py) — Booking lookup, cancellation quote, ticket deletion/cancellation, OTP initiation, and refund tracking routes extracted from `fly/routes/bookings.py`.
- [cancellation_refund_service.py](./backend/services/cancellation_refund_service.py) — Policy-driven cancellation engine, seat release, QR revocation, gateway refund adapters, and financial ledger entries.
- [travel_providers.py](./backend/services/travel_providers.py) — Flight supplier/provider adapter abstraction (`DEMO_LOCAL`, GDS/NDC extension boundary).

### Frontend (`frontend/`)
- Templates: `home.html`, `flight_search.html`, `my_bookings.html`, `manage_booking.html`, `refund_preview.html`, `refund_tracking.html`, `booking_cancelled.html`.
- JavaScript: `flight_search_widget.js`, `flight_results_controller.js`, `my_bookings.js`, `manage_booking.js`, `refund_preview.js`, `refund_tracking.js`.
