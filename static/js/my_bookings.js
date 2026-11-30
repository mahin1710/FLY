/* ==========================================================================
   FLY — Passenger Dashboard & Reservations Portal
   ========================================================================== */
(function () {
  'use strict';

  const root = document.getElementById('myBookingsApp');
  if (!root) return;

  const listEl = document.getElementById('myBookingsList');
  const alertEl = document.getElementById('myBookingsAlert');
  const esc = s => window.FlyApi.escapeHtml(s);

  let allBookings = [];
  let cancelReqByBooking = {};
  let activeTab = 'all';

  function showAlert(msg, isError) {
    alertEl.textContent = msg;
    alertEl.className = 'fly-alert ' + (isError ? 'fly-alert-danger' : 'fly-alert-success');
    alertEl.classList.remove('is-hidden');
  }

  function classify(b) {
    const st = String(b.status || '').toUpperCase();
    if (st === 'PENDING_PAYMENT') return 'pending';
    if (st === 'CANCELLED' || st === 'EXPIRED' || st === 'REFUNDED') return 'cancelled';
    const dep = new Date(String(b.dep_datetime || '').replace(' ', 'T'));
    if (st === 'CONFIRMED' && !isNaN(dep.getTime()) && dep < new Date()) return 'past';
    return 'upcoming';
  }

  async function loadBookings() {
    if (!window.FlyApi.getToken()) {
      window.location.href = '/login?next=' + encodeURIComponent('/my-bookings');
      return;
    }

    try {
      const [data, reqData] = await Promise.all([
        window.FlyApi.get('/api/reservations/my'),
        window.FlyApi.get('/api/cancellations/requests/my').catch(() => ({ requests: [] }))
      ]);
      allBookings = Array.isArray(data) ? data : [];
      cancelReqByBooking = {};
      const reqList = (reqData && Array.isArray(reqData.requests)) ? reqData.requests : [];
      reqList.forEach(r => {
        if (r && r.booking_reference && !cancelReqByBooking[r.booking_reference]) {
          cancelReqByBooking[r.booking_reference] = r;
        }
      });

      const counts = { upcoming: 0, pending: 0, past: 0, cancelled: 0 };
      allBookings.forEach(b => { counts[classify(b)] += 1; });

      document.getElementById('kpiConfirmed').textContent = String(counts.upcoming + counts.past);
      document.getElementById('kpiPending').textContent = String(counts.pending);
      document.getElementById('kpiPast').textContent = String(counts.past);
      document.getElementById('kpiCancelled').textContent = String(counts.cancelled);

      renderBookings();
    } catch (err) {
      showAlert(err.message || 'Unable to load bookings.', true);
    }
  }

  function renderBookings() {
    if (activeTab === 'cancelled') {
      loadAndRenderMyRefundsSection();
    }
    const filtered = activeTab === 'all' ? allBookings : allBookings.filter(b => classify(b) === activeTab);
    if (!filtered.length) {
      listEl.innerHTML = `
        <div class="fly-card" style="padding:30px;text-align:center;">
          <h3 style="margin-top:0;">No reservations in this view</h3>
          <p style="color:var(--text-muted);">Search live flights to lock your seats and issue a boarding pass.</p>
          <a href="/flights/search" class="fly-btn fly-btn-primary">Search Flights</a>
        </div>`;
      return;
    }

    listEl.innerHTML = filtered.map(b => {
      const st = String(b.status || '').toUpperCase();
      const badgeCls = st === 'CONFIRMED' ? 'fly-badge-success' : (st === 'PENDING_PAYMENT' ? 'fly-badge-warning' : 'fly-badge-danger');
      const ref = b.bookingReference || b.booking_reference;
      const pnr = b.pnrCode || b.pnr_code || ref;
      const cReq = cancelReqByBooking[ref] || null;
      const cStatus = cReq ? String(cReq.status || cReq.request_status || '').toUpperCase() : '';
      const hasOpenCancelReq = ['OTP_PENDING', 'PENDING_ADMIN_APPROVAL', 'APPROVED', 'CANCELLATION_PROCESSING'].includes(cStatus);

      let actions = '';
      if (st === 'CONFIRMED' || st === 'PARTIALLY_CANCELLED') {
        actions += `<a href="/ticket/${encodeURIComponent(pnr)}" class="fly-btn fly-btn-primary">View E-Ticket</a>`;
        actions += `<button type="button" class="fly-btn fly-btn-outline" data-show-qr="${esc(pnr)}">Show QR Code</button>`;
        actions += `<a href="/api/tickets/${encodeURIComponent(pnr)}/pdf" class="fly-btn fly-btn-outline">Download PDF Ticket</a>`;
        actions += `<a href="/ticket/${encodeURIComponent(pnr)}?print=1" target="_blank" rel="noopener" class="fly-btn fly-btn-outline">Print Ticket</a>`;
        if (Number(b.ticketCount || 1) > 1) {
          actions += `<a href="/api/tickets/${encodeURIComponent(pnr)}/pdf?all=1" class="fly-btn fly-btn-outline">Download All Tickets</a>`;
        }
        actions += `<a href="/booking/status/${encodeURIComponent(ref)}" class="fly-btn fly-btn-outline">View Booking Details</a>`;
        if (cStatus === 'OTP_PENDING') {
          actions += `<a href="/cancel-booking/${encodeURIComponent(ref)}?req=${encodeURIComponent(cReq.request_ref)}" class="fly-btn fly-btn-warning">Verify Cancellation OTP</a>`;
        } else if (!hasOpenCancelReq) {
          actions += `<a href="/cancel-booking/${encodeURIComponent(ref)}" class="fly-btn fly-btn-danger">Cancel Ticket</a>`;
        }
      } else if (st === 'TICKETING_PENDING') {
        actions += `<a href="/booking/status/${encodeURIComponent(ref)}" class="fly-btn fly-btn-outline">Ticketing Pending</a>`;
        if (cStatus === 'OTP_PENDING') {
          actions += `<a href="/cancel-booking/${encodeURIComponent(ref)}?req=${encodeURIComponent(cReq.request_ref)}" class="fly-btn fly-btn-warning">Verify Cancellation OTP</a>`;
        } else if (!hasOpenCancelReq) {
          actions += `<a href="/cancel-booking/${encodeURIComponent(ref)}" class="fly-btn fly-btn-danger">Cancel Ticket</a>`;
        }
      } else if (st === 'PENDING_PAYMENT') {
        actions += `<a href="/checkout?ref=${encodeURIComponent(ref)}" class="fly-btn fly-btn-primary">Complete Checkout (${b.secondsRemaining || 0}s left)</a>`;
        actions += `<button type="button" class="fly-btn fly-btn-outline" data-cancel-ref="${esc(ref)}">Release Lock</button>`;
      } else {
        actions += `<a href="/booking/status/${encodeURIComponent(ref)}" class="fly-btn fly-btn-outline">Booking Details</a>`;
        if (b.refundRef || st === 'CANCELLED' || st === 'REFUNDED') {
          actions += `<a href="/refunds/track/${encodeURIComponent(b.refundRef || ref)}" class="fly-btn fly-btn-primary">Track Refund</a>`;
        }
      }

      let cancelStatusBanner = '';
      if (cReq) {
        const cBadge = (cStatus === 'REJECTED') ? 'fly-badge-danger' : (['CANCELLED', 'APPROVED'].includes(cStatus) ? 'fly-badge-success' : 'fly-badge-warning');
        const hist = Array.isArray(cReq.history) ? cReq.history : (Array.isArray(cReq.statusHistory) ? cReq.statusHistory : []);
        const histText = hist.map(h => `${esc(h.to_status)} (${esc(window.FlyApi.formatGmt6(h.created_at))})`).join(' → ');
        cancelStatusBanner = `
          <div style="margin-top:8px;padding:8px 10px;border-radius:8px;border:1px solid var(--border-subtle);background:var(--surface-alt);font-size:0.8rem;">
            <span class="fly-badge ${cBadge}">${esc(cReq.progressLabel || cStatus)}</span>
            <span style="font-family:var(--font-mono);color:var(--text-muted);margin-left:6px;">${esc(cReq.request_ref)}</span>
            ${cReq.admin_decision_reason && cStatus === 'REJECTED' ? `<div style="margin-top:4px;color:#b91c1c;"><strong>Rejection Reason:</strong> ${esc(cReq.admin_decision_reason)}</div>` : ''}
            ${cReq.refund_ref ? `<div style="margin-top:4px;"><a href="/refunds/track/${encodeURIComponent(cReq.refund_ref)}" style="color:var(--accent-primary);text-decoration:underline;">Track Refund (${esc(cReq.refund_ref)}: ${esc(cReq.refund_status || cReq.live_refund_status || 'PENDING')})</a></div>` : ''}
            ${histText ? `<div style="margin-top:4px;font-size:0.74rem;color:var(--text-muted);">Timeline: ${histText}</div>` : ''}
          </div>`;
      }

      const fbPax = (b.fareBreakdown && Array.isArray(b.fareBreakdown.passengerFares)) ? b.fareBreakdown.passengerFares : [];
      const paxSummaryLine = fbPax.length
        ? `<div style="font-size:0.78rem;color:var(--text-secondary);margin-top:4px;display:flex;gap:6px;flex-wrap:wrap;">` + fbPax.map(pf => {
            const isLap = (pf.passengerType === 'infant' && !pf.hasOwnSeat);
            const tag = isLap
              ? `Lap Infant – No Seat • Lap Fee ${pf.lapFeePct || 10}%`
              : `${esc(pf.seatCode)} (${pf.fareRatePct}%${pf.passengerType === 'infant' ? ' • Lap ৳0' : ''})`;
            return `<span class="fly-badge">${esc(pf.label)}: ${tag} &bull; ৳${Math.round(Number(pf.finalFare || 0)).toLocaleString('en-US')}</span>`;
          }).join('') + `</div>`
        : '';

      return `
        <article class="fly-card" style="padding:20px;display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:16px;">
          <div style="min-width:260px;flex:1;">
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:6px;">
              <span class="fly-badge ${badgeCls}">${esc(st)}</span>
              ${b.pnrCode ? `<span class="fly-badge">PNR: ${esc(b.pnrCode)}</span>` : ''}
              <span style="font-size:0.8rem;color:var(--text-muted);font-family:var(--font-mono);">${esc(ref)}</span>
            </div>
            <h3 style="margin:2px 0 4px;font-size:1.15rem;">${esc(b.depCity)} (${esc(b.depIATA)}) ➔ ${esc(b.arrCity)} (${esc(b.arrIATA)})</h3>
            <div style="font-size:0.88rem;color:var(--text-secondary);">
              ${esc(b.airlineName)} &bull; ${esc(b.flight_number || ('FL-' + b.flightId))} &bull; Departs: <strong>${esc(b.dep_datetime)}</strong>
            </div>
            <div style="font-size:0.84rem;color:var(--text-muted);margin-top:4px;">
              Cabin: ${esc(b.cabin_class || 'Economy')} &bull; Seats: <strong>${esc(b.seatNumbers || '--')}</strong>
              ${(b.paidAtLocal || b.createdAtLocal) ? ` &bull; ${b.paidAtLocal ? 'Purchased' : 'Booked'}: <strong>${esc(b.paidAtLocal || b.createdAtLocal)}</strong>` : ''}
              ${b.refund_amount ? ` &bull; Refund: ${window.FlyApi.formatBDT(b.refund_amount)} (${esc(b.refund_status || '')})` : ''}
            </div>
            ${paxSummaryLine}
            ${cancelStatusBanner}
          </div>
          <div style="text-align:right;">
            <div style="font-size:1.15rem;font-weight:800;margin-bottom:10px;color:var(--accent-primary);">${window.FlyApi.formatBDT(b.total_amount)}</div>
            <div style="display:flex;gap:8px;flex-wrap:wrap;justify-content:flex-end;">
              ${actions}
            </div>
          </div>
        </article>`;
    }).join('');

    listEl.querySelectorAll('[data-cancel-ref]').forEach(btn => {
      btn.addEventListener('click', async () => {
        const ref = btn.getAttribute('data-cancel-ref');
        if (!window.confirm(`Cancel reservation ${ref} and release seats?`)) return;
        try {
          const res = await window.FlyApi.post('/api/bookings/cancel', { bookingReference: ref });
          showAlert(res.message || 'Reservation cancelled.', false);
          loadBookings();
        } catch (err) {
          showAlert(err.message || 'Cancellation failed.', true);
        }
      });
    });

    listEl.querySelectorAll('[data-show-qr]').forEach(btn => {
      btn.addEventListener('click', () => openQrModal(btn.getAttribute('data-show-qr')));
    });
  }

  async function openQrModal(pnrKey) {
    const modal = document.getElementById('qrQuickModal');
    const body = document.getElementById('qrModalBody');
    if (!modal || !body) return;
    modal.classList.remove('is-hidden');
    body.innerHTML = '<div style="padding:20px;color:var(--text-muted);">Loading QR ticket from server...</div>';
    try {
      const data = await window.FlyApi.get('/api/reservations/ticket/' + encodeURIComponent(pnrKey));
      const tickets = data.tickets || [data];
      body.innerHTML = tickets.map((tk, idx) => `
        <div style="${idx > 0 ? 'margin-top:16px;padding-top:16px;border-top:1px solid var(--border-subtle);' : ''}">
          <div style="font-weight:700;">${esc(tk.passengerName || data.passengerName)}</div>
          <div style="font-size:0.8rem;color:var(--text-muted);font-family:var(--font-mono);margin-bottom:8px;">
            Ticket: ${esc(tk.ticketNumber)} &bull; PNR: ${esc(data.pnrCode)} &bull; Seat: ${esc(tk.seatCodes || data.seatNumbers)}
          </div>
          ${tk.qrSvg ? `<div style="display:inline-block;padding:10px;background:#fff;border:1px solid var(--border-subtle);border-radius:10px;">${tk.qrSvg}</div>` : `<div class="fly-alert fly-alert-danger">QR unavailable (${esc(tk.issuanceState || tk.ticketStatus)})</div>`}
          ${tk.verifyUrl ? `<div style="margin-top:8px;font-size:0.72rem;word-break:break-all;font-family:var(--font-mono);color:var(--text-muted);">${esc(tk.verifyUrl)}</div>` : ''}
        </div>
      `).join('');
    } catch (err) {
      body.innerHTML = `<div class="fly-alert fly-alert-danger">${esc(err.message || 'Failed to load QR code.')}</div>`;
    }
  }

  const closeQrBtn = document.getElementById('btnCloseQrModal');
  if (closeQrBtn) {
    closeQrBtn.addEventListener('click', () => {
      document.getElementById('qrQuickModal').classList.add('is-hidden');
    });
  }

  async function loadAndRenderMyRefundsSection() {
    try {
      const res = await window.FlyApi.get('/api/refunds/my');
      const items = (res && res.refunds) || [];
      if (!items.length) return;
      const box = document.createElement('div');
      box.className = 'fly-card';
      box.style.padding = '18px';
      box.innerHTML = `<h3 style="margin:0 0 12px;font-size:1.05rem;">My Refund Requests &amp; Settlements</h3>` + items.map(rf => `
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;padding:10px 0;border-bottom:1px solid var(--border-subtle);font-size:0.88rem;">
          <div>
            <strong style="font-family:var(--font-mono);">${esc(rf.refund_ref)}</strong> &bull; Can: ${esc(rf.cancellation_ref || '--')} &bull; PNR: ${esc(rf.pnr_code || '--')}
            <div style="font-size:0.78rem;color:var(--text-muted);">Original: ${window.FlyApi.formatBDT(rf.originalBookingAmount)} &bull; Eligible Refund: ${window.FlyApi.formatBDT(rf.amountBDT)} &bull; Method: ${esc(rf.payment_method)}</div>
          </div>
          <div style="display:flex;gap:8px;align-items:center;">
            <span class="fly-badge ${rf.status === 'REFUNDED' ? 'fly-badge-success' : 'fly-badge-warning'}">${esc(rf.status)}</span>
            <a href="/refunds/track/${encodeURIComponent(rf.refund_ref)}" class="fly-btn fly-btn-outline" style="padding:4px 10px;font-size:0.78rem;">9-Stage Timeline</a>
          </div>
        </div>
      `).join('');
      listEl.prepend(box);
    } catch (_) {}
  }

  document.querySelectorAll('#myBookingsTabs [data-tab]').forEach(btn => {
    btn.addEventListener('click', () => {
      activeTab = btn.getAttribute('data-tab');
      document.querySelectorAll('#myBookingsTabs [data-tab]').forEach(b => {
        b.className = 'fly-btn ' + (b === btn ? 'fly-btn-primary' : 'fly-btn-outline');
      });
      renderBookings();
    });
  });

  loadBookings();
})();
