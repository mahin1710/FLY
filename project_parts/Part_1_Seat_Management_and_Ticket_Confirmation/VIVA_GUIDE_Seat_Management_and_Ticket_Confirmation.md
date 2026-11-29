# FLY Flight Booking System — Part 1 Viva & Code Walkthrough Guide
## Module Scope: **Seat Management** & **Ticket Confirmation**

> **Purpose of this Document:**  
> Ei guide-ta specifically faculty viva / code-level presentation er jonno banano hoyeche. Ekhane **kon file-er kon line theke kon function call hoy**, **frontend ↔ backend ↔ database ↔ email/QR/PDF kibhabe linked**, ebong **common viva questions** shob exact file path ebong line number shoho deya ache.

---

## 1. Quick File Map: Live App vs. Presentation Folder (`Part_1`)

Code-gulo **live running project**-e structured modular folder-e ache, ebong tomar faculty-ke shohoje dekhanor jonno shei exact code-er organized copy `project_parts/Part_1_Seat_Management_and_Ticket_Confirmation/` folder-e rakha ache:

| Layer | Live Running File | `Part_1` Presentation Copy | Responsibility |
|---|---|---|---|
| **App Boot & Background Sweeper** | `app.py` | *(Core entrypoint)* | Blueprint registration (`L44-L48`), CSRF protection (`L51-L67`), expired seat-lock sweeper (`L104-L121`) |
| **Config & LAN/SMTP Rules** | `config.py` | *(Shared config)* | Traveller fare rules (`L175`), Brevo SMTP check (`L231`), LAN IP QR URL builder (`L77`, `L256`) |
| **Seat Selection UI (HTML)** | `templates/pages/seat_map.html` | `frontend/templates/seat_map.html` | Cabin grid, passenger slots, `#btnHoldSeatsContinue` (`L182`), loads `seat_selection.js` (`L195`) |
| **Seat Selection UI (JS)** | `static/js/seat_selection.js` | `frontend/js/seat_selection.js` | Loads seats (`L445`), SSE live sync (`L772`), passenger-seat mapping (`L540`), calls `/api/bookings/hold` (`L749`) |
| **Checkout UI (HTML + JS)** | `templates/pages/checkout.html` & `static/js/checkout_portal.js` | `frontend/templates/checkout.html` & `frontend/js/checkout_portal.js` | 15-min countdown (`L48`), `+2 Min Extend` (`L473`), Email OTP (`L505`), Confirm Payment (`L541`) |
| **E-Ticket & QR UI (HTML)** | `templates/pages/ticket.html` & `templates/pages/ticket_verify.html` | `frontend/templates/ticket.html` & `frontend/templates/ticket_verify.html` | Displays PNR, QR SVG/PNG, PDF download (`L27-L28`, `L178-L235`), mobile QR scan verification page |
| **Page Routes (SSR)** | `fly/routes/pages.py` | *(Flask page router)* | `/flights/<id>/seats` (`L24`), `/checkout` (`L44`), `/ticket/<pnr>` (`L86`), `/ticket/verify/<token>` (`L91`) |
| **Seat & Fare APIs** | `fly/routes/catalog.py` | `backend/seat_and_ticket_routes.py` (`L14-L132`) | `/api/flights/<id>/seats`, `/seats/stream`, `/api/flights/fare-breakdown`, `/api/promos/validate` |
| **Booking, OTP & Ticket APIs** | `fly/routes/bookings.py` | `backend/seat_and_ticket_routes.py` (`L134-L952`) | `/api/bookings/hold`, `/extend-lock`, `/details`, `/payment-otp`, `/confirm`, `/qr.png`, `/pdf`, `/verify/<token>` |
| **ACID DB & Fare Logic** | `database.py` | `backend/seat_and_ticket_db.py` (`L15-L2145`) | `get_flight_seats`, `calculate_fare_breakdown`, `hold_seats_atomic`, `extend_lock_atomic`, `confirm_payment_atomic`, `get_ticket_data` |
| **OTP & Brevo SMTP** | `fly/services/otp_service.py` & `fly/services/email_service.py` | *(Shared services)* | 6-digit OTP generation/hashing (`L438`, `L623`), confirmation & e-ticket emails with PDF (`L813`) |
| **QR Token & Verification** | `fly/services/qr_service.py` | `backend/services/qr_service.py` | HMAC-SHA256 QR token (`L31`), SVG/PNG QR (`L82`, `L104`), token verification (`L270`), staff check-in (`L539`) |
| **PDF Ticket Generator** | `fly/services/pdf_service.py` | `backend/services/pdf_service.py` | Generates `%PDF-1.4` e-ticket with embedded QR bitmap & fare breakdown (`L20`, `L215`, `L224`) |

---

## 2. End-to-End Architecture Flow Diagram

```mermaid
flowchart LR
    U["Passenger Browser"] -->|"1. Open /flights/<id>/seats"| SM["seat_map.html + seat_selection.js"]
    SM -->|"2. GET /api/flights/<id>/seats & SSE /seats/stream"| CAT["catalog.py -> database.get_flight_seats()"]
    SM -->|"3. POST /api/flights/fare-breakdown"| FARE["catalog.py -> database.calculate_fare_breakdown()"]
    SM -->|"4. POST /api/bookings/hold"| HOLD["bookings.py -> database.hold_seats_atomic()"]
    HOLD -->|"Redirect /checkout?ref=BK-..."| CHK["checkout.html + checkout_portal.js"]
    CHK -->|"5. POST /api/bookings/<ref>/payment-otp"| OTP["bookings.py -> otp_service.send_payment_otp() -> Brevo SMTP"]
    CHK -->|"6. POST /api/bookings/confirm"| PAY["bookings.py -> database.confirm_payment_atomic()"]
    PAY -->|"Verify OTP + Capture Ledger + Issue PNR/QR"| TK["database._issue_tickets_and_qr_in_tx() -> qr_service"]
    PAY -->|"Queue Confirmation + PDF E-Ticket Email"| MAIL["email_service.trigger_booking_confirmation_and_eticket()"]
    CHK -->|"Redirect /ticket/<PNR>"| TKP["ticket.html -> /api/reservations/ticket/<PNR>"]
    TKP -->|"Download PDF / QR PNG"| EXP["bookings.py -> pdf_service / qr_service"]
    MOB["Phone QR Scanner (Same LAN)"] -->|"GET /ticket/verify/<token>"| VER["pages.py -> qr_service.verify_ticket_token() -> ticket_verify.html"]
```

### Quick Connection Chains: Konta Kar Sathe Connected & Kibhabe Kaj Kore
1. **Seat Map Load + Live SSE:** `/flights/<id>/seats` (`pages.py L24`) → `seat_map.html` → `seat_selection.js` (`loadSeats L445` + `startRealtimeSync L772`) → `GET /api/flights/<id>/seats` & `/seats/stream` (`catalog.py L478, L486`) → `get_flight_seats()` (`database.py L1559`) → SQLite `[seats + reservations]`. *(Kaj: Expired hold clean kore live AVAILABLE/LOCKED/BOOKED status UI-te dekhay.)*
2. **Seat Click + Infant Rule + Fare:** `seat_selection.js` (`toggleSeat L540` + `updateSelectionSummary L597`) → `POST /api/flights/fare-breakdown` (`catalog.py L501`) → `calculate_fare_breakdown()` (`database.py L1707`) → `Config.get_traveller_fare_rules()` (`config.py L175`). *(Kaj: Server Decimal math diye Adult=100%, Child=75%, Seated Infant=50% & BDT 0 lap fee, ar Lap Infant=10% calculate kore.)*
3. **Double-Booking Prevention Lock:** `#btnHoldSeatsContinue` (`seat_map.html L182`) → `holdSelectedSeats()` (`seat_selection.js L705`) → `POST /api/bookings/hold` (`bookings.py L115`) → `hold_seats_atomic()` (`database.py L2214`) → `BEGIN IMMEDIATE` + sorted IDs + `idx_active_seat_reservation` → Redirect `/checkout?ref=BK-...`. *(Kaj: 50 jon ekshathe click korleo 1 jon pay `201`, baki 49 jon `409 Conflict`; 15 min pore `app.py L104` daemon lock free kore.)*
4. **Checkout Countdown, Extend & Seat Swap:** `checkout.html` → `checkout_portal.js` (`initCheckout L68`, `startCountdown L48`) → `GET /api/bookings/<ref>` (`bookings.py L218`), `+2 Min Extend` (`#btnExtendLock L473` → `extend_lock_atomic L2615`), ebong `syncDetailsToServer L387` → `PUT /api/bookings/<ref>/details` (`bookings.py L285, L412+`). *(Kaj: Timer chole, 1-bar extend kora jay, ebong infant seat swap korle DB-te seat lock/release auto update hoy.)*
5. **Brevo Payment Email OTP:** `#btnSendPaymentOtp` (`checkout.html L118`) → `checkout_portal.js L505` → `POST /api/bookings/<ref>/payment-otp` (`bookings.py L594`) → `otp_service.send_payment_otp()` (`otp_service.py L438`) → `_send_smtp_email()` (`L389`) → Brevo SMTP + `[payment_otp_challenges + email_logs]`. *(Kaj: 6-digit OTP-er SHA-256 hash DB-te save kore real email pathay.)*
6. **Payment Capture, PNR, Ticket/QR & Email:** `#btnConfirmPay` (`checkout_portal.js L541`) → `POST /api/bookings/confirm` (`bookings.py L607`) → `confirm_payment_atomic()` (`database.py L2967`) → `verify_and_consume_otp_in_tx()` + `payments(idempotency_key)` + `financial_ledger_entries` + `_issue_tickets_and_qr_in_tx()` (`L2757`) → `qr_service.issue_qr_for_ticket()` (`L131`) → post-commit `email_service.trigger_booking_confirmation_and_eticket()` (`email_service.py L813`). *(Kaj: Double-charge atkay, ledger & ticket/QR commit kore, ebong confirmation + PDF email pathay.)*
7. **E-Ticket View, PDF & Phone QR Scan:** `/ticket/<pnr>` (`ticket.html L178`) → `GET /api/reservations/ticket/<pnr>` (`bookings.py L1018`) & `GET /api/tickets/<pnr>/pdf` (`bookings.py L1075` → `pdf_service.py L215`); Phone scan → `http://<LAN-IP>:5000/ticket/verify/<token>` (`config.py L77`) → `pages.py L91` → `qr_service.verify_ticket_token()` (`L270`) → `ticket_verify.html`. *(Kaj: Laptop LAN IP use koray same Wi-Fi-er phone QR scan kore live verification dekhte pare.)*

---

---

## 3. Part 1A: **Seat Management** — Line-by-Line Execution & Call Links

### Step 1: User Opens Seat Map Page
1. **`fly/routes/pages.py` (`L24-L26`)** — `@pages_bp.route("/flights/<int:flight_id>/seats")`:
   - `flight_seat_selection_page(flight_id)` renders `templates/pages/seat_map.html` passing `flight_id`.
2. **`templates/pages/seat_map.html` (`L195`)**:
   - Loads `<script src="/js/seat_selection.js"></script>`.
   - Key button: `#btnHoldSeatsContinue` at `L182`.
3. **`static/js/seat_selection.js` (`L816-L821`)**:
   - On page load, `syncPassengersStructure()` (`L108`) builds passenger slots (Adults, Children, Infants, Seated Infants).
   - Calls `loadFlightDetails()` (`L432`), `loadSeats()` (`L445`), and `startRealtimeSync()` (`L772`).

---

### Step 2: Loading Live Seats & Real-Time SSE Updates
1. **`static/js/seat_selection.js` (`L445-L453`) — `loadSeats()`**:
   - Calls `GET /api/flights/${flightId}/seats` (`L447`).
   - Also **`startRealtimeSync()` (`L772-L785`)** opens a live Server-Sent Events stream `new EventSource('/api/flights/' + flightId + '/seats/stream')` (`L775`) + a `5s` polling fallback (`L784`).
2. **`fly/routes/catalog.py` (`L478-L498`)** *(Part 1 copy: `seat_and_ticket_routes.py L20-L40`)*:
   - `api_flight_seats(flight_id)` (`L479`) calls **`database.get_flight_seats(flight_id, account_id)`** (`L482`) and attaches `Config.get_traveller_fare_rules()` (`L483`).
   - `api_flight_seats_stream(flight_id)` (`L487`) streams JSON snapshots every 5 seconds.
3. **`database.py` (`L1559-L1630`) — `get_flight_seats()`** *(Part 1 copy: `seat_and_ticket_db.py L156`)*:
   - **Line `L1560`:** First calls `cleanup_expired_holds()` (`L1418`) so expired locks automatically become `AVAILABLE` again.
   - **Line `L1570-L1578`:** Fetches all aircraft seats from `seats` table and checks active rows in `reservations` (`CONFIRMED`, `PENDING_PAYMENT`, `HELD`, `LOCKED`).
   - **Line `L1589-L1605`:** Marks each seat as:
     - `AVAILABLE` (free to pick)
     - `BOOKED` (`CONFIRMED`, disabled in UI)
     - `LOCKED` (`PENDING_PAYMENT`/`HELD`/`LOCKED`, disabled unless `isHeldByMe == True`)
   - **Line `L1608-L1609`:** Computes base fare (`_tier_unit_price_dec`) and exit-row / extra-legroom upgrade fee (`_seat_selection_fee_dec`).
4. **`static/js/seat_selection.js` (`L479-L538`) — `renderSeatGrid()`**:
   - Groups seats by row (`A-C` | aisle | `D-F`), marks `disabled` at `L513` if `BOOKED` or locked by someone else, and attaches `click -> toggleSeat(seatId)` (`L536`).

---

### Step 3: Seat Selection, Passenger Assignment & Infant Fare Rule
1. **`static/js/seat_selection.js` (`L540-L595`) — `toggleSeat(seatId)`**:
   - Assigns or unassigns clicked seat to the active passenger with `hasOwnSeat = true` (`L557-L586`).
   - Calls `renderSeatGrid()` and `updateSelectionSummary(false)` (`L593-L594`).
2. **`static/js/seat_selection.js` (`L597-L703`) — `updateSelectionSummary()`**:
   - Calls `POST /api/flights/fare-breakdown` with flightId, `seatIds`, `adults`, `children`, `infants`, `seatedInfants`, and `passengerAssignments`.
3. **`fly/routes/catalog.py` (`L501-L560`) — `api_fare_breakdown()`** *(Part 1 copy: `seat_and_ticket_routes.py L43`)*:
   - Rejects invalid infant-to-adult ratio (`L541`, unless `ALLOW_INFANTS_EXCEED_ADULTS` is enabled).
   - Calls **`database.calculate_fare_breakdown(...)`** (`L544`).
4. **`database.py` (`L1707-L2213`) — `calculate_fare_breakdown()`** *(Part 1 copy: `seat_and_ticket_db.py L301`)*:
   - Uses Python `Decimal` (`_d`, `_q` at `L1726-L1733`) — never floating-point rounding drift!
   - Reads pricing percentages from `Config.get_traveller_fare_rules()` (`config.py L175`):
     - **Adult:** 100% fare + own seat
     - **Child (2-11 yrs):** 75% fare + own seat
     - **Seated Infant (<2 yrs with own seat):** 50% fare + **BDT 0 lap fee** (`has_seat == True` checks `p.get("hasOwnSeat")` at `L1822`)
     - **Lap Infant (<2 yrs on adult's lap):** 0% seat fare, 10% lap fee, **no aircraft seat locked**

---

### Step 4: Atomic Seat Lock (`Hold Seats` — Concurrency & Double-Booking Prevention)
1. **`static/js/seat_selection.js` (`L705-L770`) — `holdSelectedSeats()`**:
   - Triggered when clicking `#btnHoldSeatsContinue` (`seat_map.html L182` -> `seat_selection.js L799`).
   - Validates passenger DOBs (`L707-L713`).
   - If user isn't logged in (`!window.FlyApi.getToken()` at `L715`), saves selection to `sessionStorage` and redirects to `/login?next=...`.
   - Sends `POST /api/bookings/hold` (`L749`) with `flightId`, `seatIds`, `passengerAssignments`, `cabinClass`, `tripType`.
   - On `201 Created`, saves `bookingReference` and redirects to `/checkout?ref=...` (`L762-L764`).
2. **`fly/routes/bookings.py` (`L115-L203`) — `api_hold_seats()`** *(Part 1 copy: `seat_and_ticket_routes.py L217`)*:
   - Protected by `@require_auth`.
   - Validates passenger counts (`L159-L167`, ensuring `len(int_seat_ids) == adults + children + seatedInfants`).
   - Calls **`database.hold_seats_atomic(...)`** at `L176`.
3. **`database.py` (`L2214-L2612`) — `hold_seats_atomic()`** *(Part 1 copy: `seat_and_ticket_db.py L805`)*:
   - **Line `L2243`:** Sorts `seat_ids` in ascending order (`sorted(...)`) to prevent lock-ordering deadlocks.
   - **Line `L2254`:** Executes `BEGIN IMMEDIATE;` (SQLite WAL write lock — prevents 2 concurrent users from reading the same seat as free at the same millisecond!).
   - **Line `L2257-L2266`:** Expires any stale `PENDING_PAYMENT` holds inside the transaction.
   - **Line `L2283-L2316`:** `_check_leg_conflicts()` checks if any requested seat is `CONFIRMED` or has an unexpired `LOCKED/PENDING_PAYMENT` row. If conflict -> logs `LOCK_ATTEMPT / CONFLICT` audit event and returns `409 SEAT_UNAVAILABLE`.
   - **Line `L2340-L2467`:** Validates passenger ages (`validate_passenger_category_and_age`) and recomputes authoritative fare server-side via `calculate_fare_breakdown()`.
   - **Line `L2483-L2553`:** Generates `booking_ref = BK-<flight_id>-...`, sets `expires_at = now + Config.SEAT_LOCK_MINUTES` (15 min), inserts row into `bookings` (`L2494`) and one row per locked seat into `reservations` (`L2533`, protected by DB-level partial unique index `idx_active_seat_reservation`).
   - **Line `L2558-L2571`:** Logs `LOCK_SUCCESS` in `audit_logs` and runs `COMMIT;`.
4. **Automatic Background Lock Expiry (`app.py L104-L121`)**:
   - `_start_lock_expiry_scheduler()` runs `database.cleanup_expired_holds()` (`database.py L1418`) every `Config.LOCK_SWEEP_INTERVAL_SECONDS`, automatically marking expired locks `EXPIRED` and freeing seats even if the user closes their browser tab.

---

### Step 5: Lock Extension & Seat Changes During Checkout
1. **`static/js/checkout_portal.js` (`L473-L485`) — `+2 Min Extend` (`#btnExtendLock`)**:
   - Sends `POST /api/bookings/${bookingRef}/extend-lock` -> **`bookings.py` (`L206-L215`)** -> **`database.extend_lock_atomic()` (`L2615-L2670`)**.
   - Allows at most 1 extension (`Config.MAX_LOCK_EXTENSIONS = 1`, adds `Config.SEAT_EXTENSION_MINUTES = 2` min inside `BEGIN IMMEDIATE`, updates both `bookings` and `reservations`).
2. **Dynamic Infant Seat Swap (`bookings.py L412+` called from `checkout_portal.js L387 syncDetailsToServer()`)**:
   - If the user switches an infant in checkout from **Lap Infant ↔ Separate Seat**, `PUT /api/bookings/<ref>/details` atomically reserves the new seat or releases the old seat inside `BEGIN IMMEDIATE` and recalculates `fare_breakdown`.

---

## 4. Part 1B: **Ticket Confirmation** — Line-by-Line Execution & Call Links

### Step 1: Checkout Page Initialization
1. **`fly/routes/pages.py` (`L44-L46`)** renders `templates/pages/checkout.html`, which loads `static/js/checkout_portal.js` (`L188`).
2. **`static/js/checkout_portal.js` (`L68-L126`) — `initCheckout()`**:
   - Calls `GET /api/bookings/${bookingRef}` -> **`fly/routes/bookings.py` (`L218-L284` `api_get_booking`)**.
   - Loads locked seat badges (`L95`), contact info (`L99`), passenger forms (`L145`), fare breakdown (`L332`), and starts live countdown timer **`startCountdown()`** (`L48-L66`).

---

### Step 2: Payment Verification Email OTP (Brevo SMTP)
1. **`static/js/checkout_portal.js` (`L505-L539`) — `#btnSendPaymentOtp`**:
   - First syncs passenger/contact details via `syncDetailsToServer(false)` (`L516`), then sends `POST /api/bookings/${bookingRef}/payment-otp` (`L517`).
2. **`fly/routes/bookings.py` (`L594-L604`) — `api_send_payment_otp()`**:
   - Enforces rate limit (`10` OTPs per 5 min per user+booking, `L598`).
   - Calls **`otp_service.send_payment_otp(...)`** (`L603`).
3. **`fly/services/otp_service.py` (`L438-L620`) — `send_payment_otp()`**:
   - Verifies booking belongs to user, is `PENDING_PAYMENT`, and is not expired.
   - Generates secure 6-digit OTP (`secrets.randbelow`) and hashes it using HMAC/SHA256 (`hash_otp` at `L371`).
   - **Line `L514-L529`:** If Brevo SMTP is ready (`is_ready_for_smtp`), calls **`_send_smtp_email()` (`L389`)** via `brevo_smtp_service` and records delivery in `email_logs` (`_record_otp_email_log` at `L71`). *(In local unconfigured dev mode only, writes to `.dev_mailbox` at `L530`.)*
   - **Line `L550-L592`:** Stores hashed OTP in `payment_otp_challenges` (`max_attempts = 5`), adds record in `notification_outbox`, logs `PAYMENT_OTP_SENT` in `audit_logs`, and commits.

---

### Step 3: Payment Authorization, Ledger Capture, PNR & Ticket/QR Creation
1. **`static/js/checkout_portal.js` (`L541-L618`) — `#btnConfirmPay`**:
   - Validates passenger names & DOBs (`L543-L568`), ensures 6-digit OTP is entered when `scenario === 'SIMULATE_SUCCESS'` (`L573-L577`).
   - Calls `syncDetailsToServer(false)` (`L582`), then posts `POST /api/bookings/confirm` (`L592`) with `bookingReference`, `paymentMethod`, `scenario`, `otpCode`, and `idempotencyKey`.
   - If backend detects a fare drift (`FARE_CHANGED` at `L594`), prompts user to confirm updated total and retries with `acceptPriceChange: true` (`L601-L603`).
   - On success, redirects to `/ticket/${pnr}` (`L609-L610`).
2. **`fly/routes/bookings.py` (`L607-L645`) — `api_confirm_payment()`** *(Part 1 copy: `seat_and_ticket_routes.py L707`)*:
   - Delegates atomically to **`database.confirm_payment_atomic(...)`** (`L623`).
3. **`database.py` (`L2967-L3370`) — `confirm_payment_atomic()`** *(Part 1 copy: `seat_and_ticket_db.py L1558`)*:
   - **Line `L2991`:** Starts `BEGIN IMMEDIATE;` transaction.
   - **Line `L2997-L3010`:** **Idempotency Guard:** Checks `payments.idempotency_key` so double-clicking Pay or retrying a callback never double-charges (`alreadyConfirmed: True`).
   - **Line `L3029-L3037`:** Ownership & airline tenant isolation check.
   - **Line `L3050-L3065`:** Rejects expired holds (`RESERVATION_EXPIRED`).
   - **Line `L3075-L3141`:** Handles **`SIMULATE_FAILURE`** (marks `CANCELLED`, frees seats, triggers `email_service.trigger_payment_failed`) and **`SIMULATE_TIMEOUT`** (marks `EXPIRED`, frees seats, triggers payment failure email).
   - **Line `L3181-L3218`:** Recomputes authoritative fare (`calculate_fare_breakdown`) — blocks silent price drift unless `accept_price_change=True`.
   - **Line `L3222-L3241`:** Calls **`otp_service.verify_and_consume_otp_in_tx()` (`otp_service.py L623-L670`)**:
     - Uses `secrets.compare_digest` (`L654`), increments `attempts` (`L657`), locks after 5 wrong tries (`L659`), and atomically sets `consumed_at` (`L663`) so an OTP can only ever be used once!
   - **Line `L3244-L3286`:**
     - Generates unique 6-char **`pnr_code`** (`_generate_unique_pnr`, `L2673`).
     - Updates `bookings` (`status='CONFIRMED'`, `pnr_code`, `payment_ref`, `paid_at`) and `reservations` (`status='CONFIRMED'`).
     - Inserts `CAPTURED` row into **`payments`**.
     - Inserts immutable `CREDIT` entry in **`financial_ledger_entries`** (`_to_minor_units(charge_total)` in paisa).
   - **Line `L3307-L3309`:** Calls **`_issue_tickets_and_qr_in_tx()` (`L2757-L2890`)**:
     - Loops over every passenger (`_extract_passengers_for_booking` at `L2696`, including Lap Infants!).
     - Inserts one **`tickets`** row per passenger (`ticket_number = _generate_unique_ticket_number`, `L2682`).
     - Inserts itinerary legs into **`ticket_segments`**.
     - Calls **`qr_service.issue_qr_for_ticket()` (`qr_service.py L131`)** to generate & persist cryptographic QR token in **`qr_tokens`**.
   - **Line `L3324`:** `COMMIT;` — Now booking, payment, ledger, tickets, and QR tokens are permanently saved together!
   - **Line `L3342-L3346`:** Calls **`email_service.trigger_booking_confirmation_and_eticket(booking_ref)` (`email_service.py L813`)** which queues/sends Booking Confirmation + E-Ticket (with PDF attachment & QR) via Brevo SMTP. *(Note: Email failure never rolls back the confirmed booking!)*

---

### Step 4: Ticket Display, QR Code Generation & PDF E-Ticket Download
1. **`fly/routes/pages.py` (`L86-L88`)** renders `templates/pages/ticket.html` (`pnr=pnr`).
2. **`templates/pages/ticket.html` (`L178-L250`)**:
   - Fetches `GET /api/reservations/ticket/${pnr}` -> **`bookings.py` (`L1018`)** -> **`database.get_ticket_data()` (`L3373`)**.
   - Renders passenger switcher (if multiple tickets on 1 PNR), segment itinerary, local machine timestamp (`format_local_dt` in `database.py L136`), QR SVG (`item.qrSvg`), QR PNG download link (`/api/tickets/<pnr>/qr.png`, `L224`), and PDF download link (`/api/tickets/<pnr>/pdf`, `L234`).
3. **Cryptographic QR Code (`fly/services/qr_service.py`):**
   - **`derive_raw_token()` (`L31`) & `hash_token()` (`L41`):** Derives HMAC-SHA256 signature from `(ticket_id, token_version, token_nonce)` and stores ONLY `SHA-256(raw_token)` in `qr_tokens.token_hash` (so even a DB dump can't forge QR tokens).
   - **`build_verification_url()` (`L50`):** Uses **`Config.get_qr_verify_base_url()` (`config.py L256`)**, which auto-detects the local machine's LAN IPv4 (`detect_lan_ipv4` at `config.py L77`, e.g. `http://192.168.0.x:5000/ticket/verify/<token>`) instead of `localhost`, so any phone on the same Wi-Fi/network can scan the QR and load the ticket immediately!
   - **`generate_qr_svg()` (`L82`) & `generate_qr_png_bytes()` (`L104`):** Generates crisp vector SVG / PNG QR images.
4. **PDF E-Ticket Generator (`fly/services/pdf_service.py`):**
   - `bookings.py` `api_download_ticket_pdf()` (`L1075-L1106`) calls **`build_ticket_pdf()` (`L215`)** (single passenger) or **`build_all_tickets_pdf()` (`L224`)** (all passengers in one file via `?all=1`).
   - Embeds passenger info, PNR, route, flight times (in local timezone), fare breakdown, AND lossless RGB QR bitmap image (`qr_service.generate_qr_rgb_image`, `L118`) inside a valid `%PDF-1.4` binary stream (`_assemble_pdf`, `L146`).

---

### Step 5: Same-Network QR Scan Verification & Airport Staff Check-In
1. **Public / Mobile QR Scan (`GET /ticket/verify/<token>`):**
   - Handled Server-Side (SSR) in **`fly/routes/pages.py` (`L91-L105` `ticket_verify_page`)**.
   - Calls **`qr_service.verify_ticket_token(raw_token=token, scan_source="PUBLIC_MOBILE", ...)` (`qr_service.py L270`)** right on the server and passes `initial_result` directly into **`templates/pages/ticket_verify.html`** (so mobile phones render the verified ticket immediately even without extra API round-trips).
   - Masks sensitive passenger name (`mask_passenger_name`, `L56`) for public scans and logs every scan in `qr_scan_logs` (`_record_scan_log`, `L245`).
2. **Airport Staff Check-In (`templates/pages/staff_scanner.html` + `static/js/staff_scanner.js`):**
   - Uses camera `BarcodeDetector` (`L175`) or manual PNR/token lookup (`L112`).
   - Calls `POST /api/staff/tickets/verify/<token>/checkin` (`bookings.py L1147`, protected by `@require_roles("AIRLINE_ADMIN", "SYSTEM_ADMIN", "SUPER_ADMIN")`) -> **`qr_service.staff_checkin_ticket()` (`L539`)**, marking ticket `CHECKED_IN` and updating segment coupon status to `USED`.

---

## 5. Key SQLite Tables Linked to Part 1

| Table | Role in Seat Management & Ticket Confirmation |
|---|---|
| `seats` | Master seat layout (`id`, `column`, `row`, `type` = economy/business/first) |
| `bookings` | Master booking hold & confirmed record (`booking_reference`, `pnr_code`, `status`, `expires_at`, `lock_extensions`, `fare_breakdown`, `passenger_data`, `idempotency_key`) |
| `reservations` | Per-seat lock & booking link (`id_flight`, `id_seat`, `status`) with partial unique index **`idx_active_seat_reservation`** preventing two active reservations for the same `(id_flight, id_seat)` |
| `payment_otp_challenges` | Hashed 6-digit checkout OTPs (`otp_hash`, `attempts`, `max_attempts`, `expires_at`, `consumed_at`) |
| `payments` | Gateway payment records (`idempotency_key` unique, `transaction_ref`, `status` = `CAPTURED` / `FAILED` / `TIMEOUT`) |
| `financial_ledger_entries` | Immutable accounting ledger (`PAYMENT_CAPTURE`, `CREDIT`, `amount_minor` in paisa) |
| `tickets` & `ticket_segments` | One row per passenger (`ticket_number`, `pnr_code`, `seat_codes`, `issuance_state`, `checkin_status`) + flight leg segments |
| `qr_tokens` & `qr_scan_logs` | SHA-256 hash of HMAC verification tokens + scan audit trail (`VALID_ISSUED`, `CANCELLED`, `EXPIRED`, etc.) |
| `email_logs` | Delivery audit log for Brevo SMTP OTP, Booking Confirmation, Payment Failed, and E-Ticket emails |

---

## 6. Top Faculty Viva Questions & Ready Answers

1. **Q: Dui jon user jodi exact same millisecond-e same seat-e click kore, double booking kibhabe prevent hoy?**  
   **Ans:** Tin-ta layer-e prevent hoy:  
   - **Layer 1 (Transaction Lock):** `hold_seats_atomic()` (`database.py L2254`) SQLite **`BEGIN IMMEDIATE;`** lock ney, tai ekshathe ekjon-i write transaction chalate pare.  
   - **Layer 2 (Deadlock Prevention):** Seat ID-gulo **`sorted()`** (`L2243`) kore check kora hoy jate circular deadlock na hoy.  
   - **Layer 3 (DB Constraint):** `reservations` table-e partial unique index **`idx_active_seat_reservation`** ache (`CONFIRMED`, `PENDING_PAYMENT`, `HELD`, `LOCKED` status-er jonno), tai DB level-eo same `(id_flight, id_seat)` duplicate insert impossible.

2. **Q: User jodi seat lock kore browser bondho kore dey, shei seat ki forever locked thakbe?**  
   **Ans:** Na. Prottekta hold-er `expires_at` (`15 minutes`) thake. `app.py` (`L104-L121`) ekta background daemon scheduler chalay, ebong `get_flight_seats()` (`database.py L1560`), `hold_seats_atomic()` (`L2257`), ar `confirm_payment_atomic()` (`L2986`) shobai `cleanup_expired_holds()` run kore expired seat-gulo auto-free kore dey.

3. **Q: Infant-er jonno separate seat nile ki lap fee add hoy? Ar eta kothay handle hoy?**  
   **Ans:** Na! `calculate_fare_breakdown()` (`database.py L1821-L1822`) check kore `hasOwnSeat`. Infant jodi separate seat ney (`hasOwnSeat=True`), tahole `seatedRatePct` (`50%`) apply hoy ar `lapFee = BDT 0` hoy; shudhu lap infant (`hasOwnSeat=False`) hole `10%` lap fee add hoy ebong kono aircraft seat lock hoy na. Checkout-eo `PUT /api/bookings/<ref>/details` (`bookings.py L412+`) live seat swap & price recalculation kore.

4. **Q: Price frontend-e manipulate korle ki kom dam-e ticket confirm kora jabe?**  
   **Ans:** Na. Frontend kono price decide kore na. Both `hold_seats_atomic()` (`database.py L2340+`) ebong `confirm_payment_atomic()` (`L3181`) database theke flight price, seat upgrade fee, promo, ebong passenger categories niye server-side `calculate_fare_breakdown()` (using `Decimal`, `L1726`) diye recalculate kore.

5. **Q: User jodi "Pay" button-e double-click kore ba network retry hoy, double charge hobe?**  
   **Ans:** Na. `checkout_portal.js` (`L22`, `L588`) unique `idempotencyKey` pathay, ebong `confirm_payment_atomic()` (`database.py L2997-L3010`) `payments.idempotency_key` check kore — age `CAPTURED` thakle notun charge na kore `alreadyConfirmed: True` replay kore dey.

6. **Q: Payment OTP system kibhabe secure ebong Brevo SMTP fail hole ki hoy?**  
   **Ans:** `send_payment_otp()` (`otp_service.py L438`) 6-digit OTP generate kore `hash_otp()` diye digest kore `payment_otp_challenges`-e save kore (plaintext OTP kokhono DB-te thake na), ebong Brevo SMTP diye pathay. Confirm korar shomoy `verify_and_consume_otp_in_tx()` (`L623`) constant-time `secrets.compare_digest` (`L654`), max 5 attempts (`L659`), ebong single-use `consumed_at` (`L663`) enforce kore. Ar booking confirmation-er pore `email_service.trigger_booking_confirmation_and_eticket()` (`database.py L3344`) alada `try/except`-e run hoy jate email issue holeo confirmed booking rollback na hoy.

7. **Q: Same Wi-Fi network-e phone diye QR scan korle kaj kore kivabe?**  
   **Ans:** `config.py`-er `detect_lan_ipv4()` (`L77`) ar `get_qr_verify_base_url()` (`L256`) `localhost`-er poriborte machine-er real LAN IP (`192.168.x.x:5000`) use kore QR URL banay (`/ticket/verify/<token>`). Phone oi URL hit korle `pages.py` (`L91-L105`) server-side-ei `qr_service.verify_ticket_token()` run kore `ticket_verify.html` render kore dey — ebong QR token HMAC-SHA256 derived (`qr_service.py L31`) ar DB-te only `SHA-256` hash (`L41`) stored thake bole keu QR forge korte pare na.
