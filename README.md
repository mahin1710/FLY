# FLY — Flight Booking & Ticket Management System

A full-stack airline reservation, atomic seat-locking, ticketing, and airline operations management platform built with modular Python Flask Blueprints, SQLite WAL ACID transactions (plus target PostgreSQL 16+ schema), HTML5, CSS3, and Vanilla JavaScript.

---

## Core Features

1. **Double-Booking Prevention:** Server-side `BEGIN IMMEDIATE` write locks + partial unique active-reservation index (`idx_active_seat_reservation`), ascending seat-ID ordering (deadlock prevention), `15-minute` seat hold TTL with `1` controlled `2-minute` extension, and `30s` background auto-expiry worker.
2. **Passenger Booking Flow & Pricing:** Live airport autocomplete -> flight search & multi-filter sorting -> interactive cabin seat map (`SSE` + `5s` polling) -> age/type pricing (`100%` Adult, `75%` Child, `50%` Infant Separate Seat, `10%` Lap Infant Fee without seat hold) -> promo code engine (`FLY10`, `DHAKA500`) -> OTP-verified idempotent payment gateway (`SIMULATE_SUCCESS`, `SIMULATE_FAILURE`, `SIMULATE_TIMEOUT`) -> 6-character PNR, embedded QR verification SVG & downloadable `%PDF-1.4` e-ticket.
3. **Brevo SMTP Transactional Email System:** Dedicated Brevo SMTP transport & async queue (`fly/config/email_config.py`, `fly/services/brevo_smtp_service.py`, `fly/services/email_service.py`) with mobile-responsive HTML + plain-text templates (`templates/emails/`), PDF + inline QR attachments, single-use password reset & email verification tokens, flight schedule change alerts, settled-only refund confirmations, and delivery tracking in `email_logs`.
4. **Passenger Self-Service Portal:** Trip KPI dashboard, active checkout resumption, policy-calculated cancellations/refunds with admin approval & OTP verification, guest PNR lookup (`/manage-booking`), public ticket verification (`/ticket/verify/<token>`), email notification preferences, and saved travelers.
5. **Tenant-Isolated Airline Operations Console (`/admin`):** Strict RBAC (`AIRLINE_ADMIN`, `SYSTEM_ADMIN`), schedule conflict & confirmed-booking mutation guards, live seat inventory inspector, cancellation & refund queues, **Email Management** dashboard (`/admin/emails` with delivery stats, search/filters, retry & diagnostic test email), baggage policies, promo CRUD, and audit logs.

---

## Architecture & Directory Structure

- `app.py`, `config.py`, `database.py` — Flask entrypoint, centralized runtime/security config, and SQLite WAL ACID engine.
- `fly/` — Modular backend (`config/`, `middleware/`, `routes/`, `services/`).
- `templates/` — Jinja2 layouts, reusable components, pages, and responsive transactional `emails/`.
- `static/` — CSS stylesheets, verified destination `.webp` & brand assets, and modular vanilla JS controllers.
- `database/` — SQLite database (`flight_booking.db`), PostgreSQL schema (`migrations/`), and repeatable seeds (`seeds/`).
- `documentation/` — Categorized architecture specifications (`architecture/`) and QA/audit reports (`reports/`). See [PROJECT_STRUCTURE.md](documentation/architecture/PROJECT_STRUCTURE.md).
- `tests/` — Organized verification suites (`concurrency/`, `e2e/`, `integration/`, `ui/`).

---

## Prerequisites & Setup

- **Python:** `3.12+` with `Flask>=3.0.0` (`pip install -r requirements.txt`)
- **Optional Production PostgreSQL (`16+`):** Migrations and repeatable seeds are ready in [001_postgres_schema.sql](file:///c:/Users/mahed/Desktop/FLY/database/migrations/001_postgres_schema.sql) and [seed_postgres.sql](file:///c:/Users/mahed/Desktop/FLY/database/seeds/seed_postgres.sql) (`psql -d fly_db -f ...`). Local development runs automatically out-of-the-box on SQLite WAL (`database/flight_booking.db`).

### Environment Variables
Copy [.env.example](file:///c:/Users/mahed/Desktop/FLY/.env.example) to `.env` for custom environments (`FLY_SECRET_KEY`, `SEAT_LOCK_MINUTES=10`, `SEAT_EXTENSION_MINUTES=2`, `LOCK_SWEEP_INTERVAL_SECONDS=30`, `ALLOWED_ORIGINS`).

---

## Running & Testing Locally

Start the application server:
```bash
python app.py
```
Or double-click [start.bat](file:///c:/Users/mahed/Desktop/FLY/start.bat) on Windows to start the server and open `http://localhost:5000`.

With the server running on `http://127.0.0.1:5000`, execute the complete QA & 50-thread concurrency test suite:
```bash
python -m unittest discover -s tests -p "test_*.py" -v
```

---

## Known Limitations

- **PostgreSQL Live Runtime (`BLOCKED` on local evaluation machine):** `psql`, PostgreSQL port `5432`, and Docker are not installed on this Windows host; live runtime & stress tests ran against SQLite WAL (`BEGIN IMMEDIATE`), while PostgreSQL schema DDL & seeds are delivered for PostgreSQL deployment.
- **Simulated Payments & GDS:** Payment processing and flight inventory operate on internal database schedules and gateway simulation scenarios without live card charges or external GDS connections.
- **Headless Browser DOM Driver:** No `puppeteer`/`playwright` binary is installed locally; live HTML routes, asset HTTP `200` integrity, and responsive CSS rules are covered via [test_ui_assets_and_pages.py](file:///c:/Users/mahed/Desktop/FLY/tests/ui/test_ui_assets_and_pages.py).
