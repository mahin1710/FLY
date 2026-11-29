# Module Walkthrough: Airline Sorting & Ticket Deletion

- **Branch:** `feature/airline-sorting-and-ticket-deletion`
- **Maintainer Account:** `@mansurarashidrime50`

## 1. Airline Filtering & Multi-Criteria Sorting
- Backend Routes: `backend/airline_sorting_routes.py` (`/api/airports/search`, `/api/flights/filter-options`, `/api/flights`)
- Provider Boundary: `backend/services/travel_providers.py`
- Frontend: `frontend/js/flight_search_widget.js`, `frontend/js/flight_results_controller.js`, `frontend/templates/flight_search.html`

## 2. Ticket Deletion, Seat Release & Policy Refund
- Backend Routes: `backend/ticket_deletion_routes.py` (`/api/bookings/cancel`, `/api/cancellations/quote`, `/api/cancellations/confirm`, `/api/cancellations/requests/initiate`, `/api/refunds/track/...`)
- Refund & Seat Release Engine: `backend/services/cancellation_refund_service.py` (atomic seat release, QR revocation, financial ledger, `BOOKING_CANCELLATION` email trigger)
- Frontend: `frontend/js/my_bookings.js`, `frontend/js/refund_preview.js`, `frontend/js/refund_tracking.js`, `frontend/templates/my_bookings.html`, `frontend/templates/refund_preview.html`

## 3. Verification Suites Included
- `tests/test_search_expansion_and_controls.py`
- `tests/test_cancellation_refund_system.py`
