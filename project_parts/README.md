# FLY Project — 3-Part Code-Level Presentation Guide

This folder organizes the **FLY Flight Booking & Ticket Management System** into **3 clear functional parts** so each part's backend logic, database code, services, HTML templates, and JavaScript controllers can be reviewed easily at the code level without modifying the live runnable application (`app.py`, `fly/`, `templates/`, `static/`, `database/`).

> **How to run the live application during demonstration:**
> ```bash
> python app.py
> ```
> Open **http://localhost:5000** in the browser.

---

## Project Division Overview

| Part | Focus Area | Folder | Key Code & UI |
|---|---|---|---|
| **Part 1** | **Seat Management & Ticket Confirmation** | [Part_1_Seat_Management_and_Ticket_Confirmation](./Part_1_Seat_Management_and_Ticket_Confirmation/README.md) | Atomic seat locking (`BEGIN IMMEDIATE`), SSE real-time seat map, Adult/Child/Infant (`50%`/`10%`) fare rules, OTP-verified payment confirmation, QR & `%PDF-1.4` e-ticket generation |
| **Part 2** | **Airline Sorting & Ticket Deletion** | [Part_2_Airline_Sorting_and_Ticket_Deletion](./Part_2_Airline_Sorting_and_Ticket_Deletion/README.md) | Airport autocomplete, airline/stops/cabin filtering, multi-criteria flight sorting, booking/ticket cancellation & deletion, seat release, QR revocation, and policy refund calculation |
| **Part 3** | **Admin Approve & Login-Logout** | [Part_3_Admin_Approve_and_Login_Logout](./Part_3_Admin_Approve_and_Login_Logout/README.md) | `scrypt` authentication, login/logout session cookies/tokens, password reset & email verification, CSRF/RBAC middleware, admin cancellation approval/rejection, refund settlement, and Brevo SMTP email management |
