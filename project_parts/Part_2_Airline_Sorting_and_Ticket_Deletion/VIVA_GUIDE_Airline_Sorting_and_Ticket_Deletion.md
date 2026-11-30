# FLY Flight Booking System — Part 2 Viva & Code Walkthrough Guide
## Module Scope: **Airline Sorting** & **Ticket Deletion**

> **Purpose of this Document:**  
> Ei guide-ta specifically **Part 2 (Airline Sorting & Ticket Deletion)** er faculty viva / code-level presentation er jonno banano hoyeche. Ekhane **kon file-er kon line theke kon function call hoy**, **Frontend ↔ Flask Route ↔ Service ↔ SQLite DB** kibhabe connected, ar viva-te ki ki question korte pare shob simple-bhabe deya ache.

---

## 1. Quick File Map: Live App vs. Presentation Folder (`Part_2`)

| Layer | Live Running File | `Part_2` Presentation Copy | Responsibility |
|---|---|---|---|
| **Flight Search & Filter UI** | `templates/pages/flight_search.html` & `static/js/flight_results_controller.js` | `frontend/templates/flight_search.html` & `frontend/js/flight_results_controller.js` | Loads search results (`L156`), airline checkboxes (`L290`), stops/price/time filters (`L283-L343`), & sorting (`L274`, `L358-L386`) |
| **My Bookings & Cancel UI** | `templates/pages/my_bookings.html` & `static/js/my_bookings.js` | `frontend/templates/my_bookings.html` & `frontend/js/my_bookings.js` | Lists bookings (`L33`), direct hold release (`L183`), & links to `/cancel-booking/<ref>` |
| **Refund Preview & OTP UI** | `templates/pages/refund_preview.html` & `static/js/refund_preview.js` | `frontend/templates/refund_preview.html` & `frontend/js/refund_preview.js` | Generates itemized quote (`L113`), initiates OTP (`L208`), verifies OTP (`L266`) |
| **Refund Tracking UI** | `templates/pages/refund_tracking.html` & `static/js/refund_tracking.js` | `frontend/templates/refund_tracking.html` & `frontend/js/refund_tracking.js` | Tracks refund stages & gateway references (`L21`) |
| **Airline Sorting APIs** | `fly/routes/catalog.py` | `backend/airline_sorting_routes.py` | `/api/airports/search` (`L133`), `/api/flights/filter-options` (`L224`), `/api/flights` multi-sort & filter (`L279`, `L310-L380`) |
| **Ticket Deletion / Cancel APIs** | `fly/routes/bookings.py` | `backend/ticket_deletion_routes.py` | `/api/bookings/cancel` (`L649`), `/api/cancellations/quote` (`L692`), `/confirm` (`L715`), `/requests/initiate` (`L757`), `/verify-otp` (`L798`) |
| **Cancellation & Refund Engine** | `fly/services/cancellation_refund_service.py` | `backend/services/cancellation_refund_service.py` | `generate_refund_quote()` (`L484`), `confirm_cancellation_and_initiate_refund()` (`L934`), ledger + QR revocation + seat release |
| **QR Revocation** | `fly/services/qr_service.py` | *(Shared service)* | `revoke_qr_tokens()` — invalidates QR codes immediately on ticket deletion/cancellation |

---

## 2. Visual Connection Chains: Konta Kar Sathe Connected & Kibhabe Kaj Kore

```mermaid
flowchart LR
    S["flight_search.html + flight_results_controller.js"] -->|"1. GET /api/flights?from=...&sortBy=..."| CAT["catalog.py (api_search_flights)"]
    CAT -->|"2. SQL WHERE airlineId / stops / ORDER BY"| DB["SQLite (flights + airLines + airports)"]
    MB["my_bookings.js"] -->|"3A. Release unpaid hold: POST /api/bookings/cancel"| CAN["bookings.py -> cancellation_refund_service"]
    RP["refund_preview.js"] -->|"3B. Paid ticket: POST /api/cancellations/quote"| Q["generate_refund_quote()"]
    RP -->|"4. POST /api/cancellations/requests/initiate & verify-otp"| OTP["cancellation_approval_service + Brevo SMTP"]
    CAN -->|"5. Confirm delete/cancel"| EXEC["confirm_cancellation_and_initiate_refund()"]
    EXEC -->|"Release seats + Revoke QR + Ledger + Email"| DONE["SQLite + qr_service.revoke_qr_tokens() + email_service"]
```

### 6 Master Connection Chains (Ekbar Dekhlei Bujhbe)
1. **Chain 1 — Live Flight Search & Airline Filter Discovery:**  
   `flight_search.html` (`L202` loads `flight_results_controller.js`) → `init()` (`L90`) → `fetchFlights()` (`L136`, `L156` calls `GET /api/flights?...`) → `catalog.py` `api_search_flights()` (`L279`) → SQLite `flights JOIN airLines JOIN airports`.  
   *(Kaj: Past departure dates `Asia/Dhaka` / `GMT+6` timezone-e block kore active flights & live available seat counts return kore.)*
2. **Chain 2 — Backend SQL Airline Filtering & Multi-Criteria Sorting:**  
   `catalog.py` `api_search_flights()` (`L310-L380`) reads `airlines` / `airlineId` (`L310`) and `sortBy` (`L315`), mapping safely via `order_map` (`L372-L380`):  
   `cheapest` / `priceAsc` → `ORDER BY f.economy_price ASC`, `priceDesc` → `DESC`, `fastest` → `(julianday(arr) - julianday(dep)) ASC`, `earliestDep` / `closestDate` → `dep_datetime ASC`, `furthestDate` → `dep_datetime DESC`.  
   *(Kaj: Whitelisted `order_map` SQL injection block kore, ar `api_flight_filter_options()` `L224` dynamic airline checkboxes-er min/max price & count dey.)*
3. **Chain 3 — Instant Frontend Sorting & Multi-Filter (`flight_results_controller.js`):**  
   `bindEvents()` (`L273`) listens to `.sort-tab-btn` (`L274`), `.filter-airline-checkbox` (`L293`), stops (`L283`), departure/arrival time slots (`L301-L317`), price/duration sliders (`L319-L337`), & refundable/baggage checkboxes (`L339-L342`) → calls `applyFiltersAndSort()` (`L358-L386`).  
   *(Kaj: Page reload charai instant client-side sort — Cheapest, Fastest, Recommended — ar airline/stops/price filter kore.)*
4. **Chain 4 — Direct Ticket/Hold Deletion (`POST /api/bookings/cancel`):**  
   `my_bookings.js` (`L183`) / `checkout_portal.js` → `POST /api/bookings/cancel` (`bookings.py L649`) → `generate_refund_quote()` (`L665`) → `confirm_cancellation_and_initiate_refund()` (`L676`).  
   *(Kaj: Unpaid `PENDING_PAYMENT` hold release korte ba authorized cancellation execute korte seat free kore, booking `CANCELLED` kore, ar ledger/refund entry dey.)*
5. **Chain 5 — Paid Ticket Deletion with Itemized Quote & Email OTP:**  
   `/cancel-booking/<ref>` → `refund_preview.js`: `loadQuote()` (`L99`, calls `POST /api/cancellations/quote` at `L113`) → User agrees & clicks OTP (`L208`, `POST /api/cancellations/requests/initiate`) → Email OTP sent to purchase-time `contact_email` → User enters 6-digit OTP (`L266`, `POST /api/cancellations/requests/<ref>/verify-otp`).  
   *(Kaj: Customer age exact airline penalty, service fee, ar net refundable amount (`paisa`-te) dekhe; OTP verify howar age ticket cancel hoy na!)*
6. **Chain 6 — Seat Release, QR Revocation, Financial Ledger & Email (`cancellation_refund_service.py`):**  
   `confirm_cancellation_and_initiate_refund()` (`L934`) runs inside `BEGIN IMMEDIATE` → cancels `tickets` / `ticket_segments` (supports **Full** or **Partial** ticket/segment deletion!) → releases `reservations` (`CANCELLED` so seats become `AVAILABLE` on seat map!) → calls **`qr_service.revoke_qr_tokens()`** (`L1160`, `L1192`, `L1203`) → writes immutable `DEBIT` / `REFUND` ledger entries (`_record_ledger L439`) → queues `BOOKING_CANCELLATION` email!  
   *(Kaj: Cancelled ticket-er QR code keu airport/mobile-e scan korle sathe sathe `CANCELLED / REVOKED` dekhay, ebong seat abar notun customer book korte pare.)*

---

## 3. Exact Code & File Connection Cheat Sheet

| Feature / Action | Frontend Caller | Flask Route | Backend Function & File |
|---|---|---|---|
| Fetch airline filter list & price bounds | `flight_search.html` / widget | `GET /api/flights/filter-options` (`catalog.py L224`) | `api_flight_filter_options()` (`catalog.py L225`) |
| Search & sort flights (DB) | `flight_results_controller.js L156` | `GET /api/flights` (`catalog.py L279`) | `api_search_flights()` (`catalog.py L280`, `order_map L372`) |
| Instant UI airline filter & sort | `flight_results_controller.js L273-L386` | Client-side over fetched `allFlights` | `applyFiltersAndSort()` (`L358`) |
| Release unpaid hold / direct cancel | `my_bookings.js L183` | `POST /api/bookings/cancel` (`bookings.py L649`) | `api_cancel_booking()` -> `confirm_cancellation_and_initiate_refund()` |
| Generate itemized refund quote | `refund_preview.js L113` | `POST /api/cancellations/quote` (`bookings.py L692`) | `generate_refund_quote()` (`cancellation_refund_service.py L484`) |
| Initiate cancellation Email OTP | `refund_preview.js L208` | `POST /api/cancellations/requests/initiate` (`bookings.py L757`) | `initiate_cancellation_request()` (`cancellation_approval_service.py`) |
| Verify cancellation OTP | `refund_preview.js L266` | `POST /api/cancellations/requests/<ref>/verify-otp` (`bookings.py L798`) | `verify_cancellation_otp()` (`cancellation_approval_service.py`) |
| Execute ticket deletion & QR revoke | `bookings.py L676` / Admin approve | `POST /api/cancellations/confirm` (`bookings.py L715`) | `confirm_cancellation_and_initiate_refund()` (`L934`) + `qr_service.revoke_qr_tokens()` |
| Track refund timeline | `refund_tracking.js L21` | `GET /api/refunds/track/<ref>` (`bookings.py L830`) | `get_refund_tracking()` (`cancellation_refund_service.py L1413`) |

---

## 4. Top Expected Faculty Viva Questions & Ready Answers

1. **Q: How does Airline Sorting prevent SQL Injection when `sortBy` comes from URL query parameters?**  
   **Ans:** `api_search_flights()` (`catalog.py L372-L380`) never concatenates user input into `ORDER BY`. Instead, it looks up `sort_by` inside a strict server-side dictionary `order_map` (`cheapest`, `priceAsc`, `priceDesc`, `fastest`, `earliestDep`, `closestDate`, `furthestDate`) with a safe default.
2. **Q: How does "Fastest" sorting calculate flight duration in SQLite?**  
   **Ans:** Using `(julianday(f.arr_datetime) - julianday(f.dep_datetime)) ASC` in SQL (`catalog.py L375`), and in JavaScript `durationMinutes` (`flight_results_controller.js L379`).
3. **Q: Why do you filter both on the backend (`/api/flights`) AND in `flight_results_controller.js`?**  
   **Ans:** Backend filtering/sorting reduces DB payload and enforces date/timezone rules (`Asia/Dhaka` past-date rejection, `L291`), while `FlightResultsController.applyFiltersAndSort()` (`L358`) gives instant zero-latency UI filtering across airlines, stops, time slots, and price sliders without extra server round trips.
4. **Q: When a ticket is cancelled/deleted, what happens to its seats and QR code?**  
   **Ans:** Inside an atomic `BEGIN IMMEDIATE` transaction (`cancellation_refund_service.py L934`), `reservations` rows are updated to `CANCELLED` (freeing the seats back to `AVAILABLE` on the seat map), and `qr_service.revoke_qr_tokens()` (`L1160/L1192/L1203`) immediately revokes all QR tokens so scanning the old QR code returns `CANCELLED / REVOKED`.
5. **Q: How do you prevent double-refunding if someone calls the cancel API twice?**  
   **Ans:** Every cancellation uses an `idempotency_key` (`cancellations` table) and checks booking/ticket status inside `BEGIN IMMEDIATE`, returning the existing cancellation/refund state instead of issuing a second refund.
6. **Q: Can a passenger cancel only 1 person or 1 flight leg out of a multi-passenger booking?**  
   **Ans:** Yes! `generate_refund_quote()` and `confirm_cancellation_and_initiate_refund()` support `PARTIAL` cancellation via `selectedTicketIds` and `selectedSegmentIds`, revoking QR tokens only for the cancelled ticket/segments while keeping the remaining passengers' tickets `ISSUED` (`PARTIALLY_CANCELLED`).
7. **Q: Why are refund calculations stored in `minor` units (`paisa`)?**  
   **Ans:** Using integer `paisa` (`to_minor` / `from_minor`, `cancellation_refund_service.py L29-L34`) eliminates floating-point rounding errors across original fare, airline penalty, service fee, and `financial_ledger_entries`.
8. **Q: How did you test Airline Sorting and Ticket Deletion?**  
   **Ans:** Automated test suites `tests/e2e/test_search_expansion_and_controls.py` (airline filtering, sorting, past-date rejection) and `tests/e2e/test_cancellation_refund_system.py` (quotes, partial & full cancellation, QR revocation, seat release, idempotency).
