/* ==========================================================================
   FLY — Airline & System Administration Console (Role & Tenant Guarded)
   ========================================================================== */
(function () {
  'use strict';

  const root = document.getElementById('adminConsoleApp');
  if (!root) return;

  const alertEl = document.getElementById('adminAlert');
  const esc = s => window.FlyApi.escapeHtml(s);
  let activeTab = root.getAttribute('data-initial-tab') || 'dashboard';
  let currentUser = null;

  function showAlert(msg, isError) {
    alertEl.textContent = msg;
    alertEl.className = 'fly-alert ' + (isError ? 'fly-alert-danger' : 'fly-alert-success');
    alertEl.classList.remove('is-hidden');
  }

  function hideAlert() {
    alertEl.classList.add('is-hidden');
  }

  function switchTab(tab) {
    activeTab = tab;
    document.querySelectorAll('#adminNavTabs [data-admin-tab]').forEach(a => {
      const isCur = a.getAttribute('data-admin-tab') === tab;
      a.className = 'fly-btn ' + (isCur ? 'fly-btn-primary' : 'fly-btn-outline');
    });
    document.querySelectorAll('.admin-panel').forEach(p => {
      p.classList.toggle('is-hidden', p.getAttribute('data-panel') !== tab);
    });
    loadTabData(tab);
  }

  document.querySelectorAll('#adminNavTabs [data-admin-tab]').forEach(a => {
    a.addEventListener('click', e => {
      e.preventDefault();
      const tab = a.getAttribute('data-admin-tab');
      if (window.history && window.history.pushState) {
        window.history.pushState({}, '', a.getAttribute('href'));
      }
      switchTab(tab);
    });
  });

  async function initAdmin() {
    if (!window.FlyApi.getToken()) {
      window.location.href = '/login?next=' + encodeURIComponent(window.location.pathname);
      return;
    }
    const u = await window.FlyApi.refreshUser();
    currentUser = u;
    const role = String((u && u.role) || '').toUpperCase();
    if (!u || !['AIRLINE_ADMIN', 'SYSTEM_ADMIN', 'SUPER_ADMIN'].includes(role)) {
      document.getElementById('adminRolePill').textContent = 'ACCESS DENIED';
      document.getElementById('adminRolePill').className = 'fly-badge fly-badge-danger';
      showAlert('Restricted: This console is limited to authorized Airline and System Administrators.', true);
      document.querySelectorAll('.admin-panel').forEach(p => p.classList.add('is-hidden'));
      return;
    }

    document.getElementById('adminRolePill').textContent = role + (u.airlineId ? (' • Airline #' + u.airlineId) : ' • Global');
    document.getElementById('adminRolePill').className = 'fly-badge fly-badge-success';
    document.getElementById('adminScopeSubtitle').textContent =
      role === 'AIRLINE_ADMIN'
        ? `Strict Airline Isolation Active (${u.displayName || u.username} • Airline ID ${u.airlineId})`
        : 'Global System Operations Across All Airlines';

    const cfAir = document.getElementById('cfAirlineField');
    if (cfAir && role !== 'AIRLINE_ADMIN') cfAir.classList.remove('is-hidden');

    switchTab(activeTab);
  }

  async function loadTabData(tab) {
    hideAlert();
    try {
      if (tab === 'dashboard') await loadDashboard();
      else if (tab === 'flights') await loadFlights();
      else if (tab === 'bookings') await loadBookingsAndRefunds();
      else if (tab === 'cancellations') await loadCancellationRequests();
      else if (tab === 'refunds') await loadRefundManagement();
      else if (tab === 'inventory') await loadInventoryTab();
      else if (tab === 'audit-logs') await loadAuditLogs();
      else if (tab === 'emails') await loadEmailsDashboard();
      else if (tab === 'settings') await loadSettings();
    } catch (err) {
      showAlert(err.message || 'Failed to load admin data.', true);
    }
  }

  async function loadDashboard() {
    const d = await window.FlyApi.get('/api/admin/dashboard');
    document.getElementById('admKpiFlights').textContent = String(d.totalFlights || 0);
    document.getElementById('admKpiConfirmed').textContent = String(d.confirmedBookings || 0);
    document.getElementById('admKpiLocks').textContent = String(d.activeLocks || 0);
    document.getElementById('admKpiOcc').textContent = (d.seatOccupancyPct || 0) + '%';
    document.getElementById('admKpiRev').textContent = window.FlyApi.formatBDT(d.totalRevenue || 0);

    const tbody = document.getElementById('admRecentFlightsBody');
    tbody.innerHTML = (d.recentFlights || []).map(f => `
      <tr style="border-bottom:1px solid var(--border-subtle);">
        <td style="padding:8px;"><strong>${esc(f.flightNumber)}</strong><div style="font-size:0.78rem;color:var(--text-muted);">${esc(f.airlineName)}</div></td>
        <td style="padding:8px;">${esc(f.depIATA)} ➔ ${esc(f.arrIATA)}</td>
        <td style="padding:8px;">${esc(f.dep_datetime)}</td>
        <td style="padding:8px;"><span class="fly-badge">${esc(f.status || 'SCHEDULED')}</span></td>
        <td style="padding:8px;">${f.bookedSeats || 0}</td>
        <td style="padding:8px;">${window.FlyApi.formatBDT(f.economy_price)}</td>
      </tr>`).join('') || '<tr><td colspan="6" style="padding:14px;color:var(--text-muted);">No flights found.</td></tr>';
  }

  async function loadFlights() {
    const list = await window.FlyApi.get('/api/airline/flights');
    const tbody = document.getElementById('admFlightsTableBody');
    tbody.innerHTML = (list || []).map(f => `
      <tr style="border-bottom:1px solid var(--border-subtle);">
        <td style="padding:8px;"><strong>${esc(f.flight_number || ('FL-' + f.id))}</strong><div style="font-size:0.76rem;color:var(--text-muted);">${esc(f.airlineIATA)} • ${esc(f.aircraft_model || '')}</div></td>
        <td style="padding:8px;">${esc(f.depIATA)} ➔ ${esc(f.arrIATA)}</td>
        <td style="padding:8px;">${esc(f.dep_datetime)}</td>
        <td style="padding:8px;">${f.bookedCount || 0} booked / ${f.lockedCount || 0} locked</td>
        <td style="padding:8px;">${window.FlyApi.formatBDT(f.economy_price)}</td>
        <td style="padding:8px;">
          <select class="fly-select adm-flight-status" data-fid="${f.id}" style="min-height:34px;padding:4px 8px;">
            ${['SCHEDULED', 'ON_TIME', 'DELAYED', 'CANCELLED'].map(st => `<option value="${st}" ${String(f.status || 'SCHEDULED').toUpperCase() === st ? 'selected' : ''}>${st}</option>`).join('')}
          </select>
        </td>
        <td style="padding:8px;">
          <button type="button" class="fly-btn fly-btn-outline adm-del-flight" data-fid="${f.id}" style="padding:4px 10px;font-size:0.78rem;">Deactivate</button>
        </td>
      </tr>`).join('');

    tbody.querySelectorAll('.adm-flight-status').forEach(sel => {
      sel.addEventListener('change', async () => {
        try {
          await window.FlyApi.put('/api/airline/flights/' + sel.getAttribute('data-fid'), { status: sel.value });
          showAlert('Flight status updated.', false);
        } catch (err) {
          showAlert(err.message, true);
        }
      });
    });

    tbody.querySelectorAll('.adm-del-flight').forEach(btn => {
      btn.addEventListener('click', async () => {
        const fid = btn.getAttribute('data-fid');
        if (!window.confirm('Deactivate flight #' + fid + '?')) return;
        try {
          await window.FlyApi.del('/api/airline/flights/' + fid);
          showAlert('Flight deactivated.', false);
          loadFlights();
        } catch (err) {
          showAlert(err.message, true);
        }
      });
    });
  }

  const createFlightForm = document.getElementById('createFlightForm');
  if (createFlightForm) {
    createFlightForm.addEventListener('submit', async e => {
      e.preventDefault();
      try {
        const body = {
          flightNumber: document.getElementById('cfFlightNum').value.trim(),
          depIATA: document.getElementById('cfDepIata').value.trim(),
          arrIATA: document.getElementById('cfArrIata').value.trim(),
          depDateTime: document.getElementById('cfDepDt').value,
          arrDateTime: document.getElementById('cfArrDt').value,
          aircraftModel: document.getElementById('cfAircraft').value.trim(),
          economyPrice: Number(document.getElementById('cfEconPrice').value),
        };
        if (currentUser && currentUser.role !== 'AIRLINE_ADMIN') {
          body.airlineId = Number(document.getElementById('cfAirlineId').value);
        }
        await window.FlyApi.post('/api/airline/flights', body);
        createFlightForm.reset();
        showAlert('New flight scheduled successfully.', false);
        loadFlights();
      } catch (err) {
        showAlert(err.message, true);
      }
    });
  }

  async function loadBookingsAndRefunds() {
    const q = encodeURIComponent(document.getElementById('admBookingSearchInput').value.trim());
    const [bRes, rRes] = await Promise.all([
      window.FlyApi.get('/api/admin/all-bookings' + (q ? ('?q=' + q) : '')),
      window.FlyApi.get('/api/admin/refunds')
    ]);
    const bBody = document.getElementById('admBookingsBody');
    bBody.innerHTML = (bRes.bookings || []).map(b => `
      <tr style="border-bottom:1px solid var(--border-subtle);">
        <td style="padding:8px;"><strong>${esc(b.pnrCode || '--')}</strong><div style="font-size:0.75rem;color:var(--text-muted);">${esc(b.bookingReference)}</div></td>
        <td style="padding:8px;">${esc(b.display_name || b.username)}<div style="font-size:0.75rem;color:var(--text-muted);">${esc(b.emailAddress || '')}</div></td>
        <td style="padding:8px;">${esc(b.flightNumber)} (${esc(b.depIATA)} ➔ ${esc(b.arrIATA)})</td>
        <td style="padding:8px;"><span class="fly-badge">${esc(b.status)}</span></td>
        <td style="padding:8px;">${window.FlyApi.formatBDT(b.total_amount)}</td>
        <td style="padding:8px;">${esc(window.FlyApi.formatGmt6(b.created_at))}</td>
      </tr>`).join('') || '<tr><td colspan="6" style="padding:14px;color:var(--text-muted);">No matching bookings.</td></tr>';

    const rBody = document.getElementById('admRefundsBody');
    rBody.innerHTML = (rRes.refunds || []).map(r => `
      <tr style="border-bottom:1px solid var(--border-subtle);">
        <td style="padding:8px;"><strong>${esc(r.pnr_code || r.booking_reference)}</strong></td>
        <td style="padding:8px;">${esc(r.username)}</td>
        <td style="padding:8px;">${esc(r.reason)}</td>
        <td style="padding:8px;">${window.FlyApi.formatBDT(r.requested_amount)}</td>
        <td style="padding:8px;"><span class="fly-badge">${esc(r.status)}</span></td>
        <td style="padding:8px;">
          ${r.status === 'PENDING'
            ? `<button type="button" class="fly-btn fly-btn-primary adm-ref-dec" data-rid="${r.id}" data-dec="APPROVED" style="padding:4px 10px;font-size:0.78rem;">Approve</button>
               <button type="button" class="fly-btn fly-btn-danger adm-ref-dec" data-rid="${r.id}" data-dec="REJECTED" style="padding:4px 10px;font-size:0.78rem;">Reject</button>`
            : esc(r.review_note || 'Reviewed')}
        </td>
      </tr>`).join('') || '<tr><td colspan="6" style="padding:14px;color:var(--text-muted);">No refund requests.</td></tr>';

    rBody.querySelectorAll('.adm-ref-dec').forEach(btn => {
      btn.addEventListener('click', async () => {
        try {
          await window.FlyApi.post(`/api/admin/refunds/${btn.getAttribute('data-rid')}/decision`, {
            decision: btn.getAttribute('data-dec')
          });
          showAlert('Refund decision processed.', false);
          loadBookingsAndRefunds();
        } catch (err) {
          showAlert(err.message, true);
        }
      });
    });
  }

  const bSearchBtn = document.getElementById('btnAdmBookingSearch');
  if (bSearchBtn) bSearchBtn.addEventListener('click', loadBookingsAndRefunds);

  async function loadInventoryTab() {
    const sel = document.getElementById('admInventoryFlightSelect');
    const flights = await window.FlyApi.get('/api/airline/flights');
    if (!flights.length) {
      document.getElementById('admInventoryGrid').innerHTML = '<p style="color:var(--text-muted);">No flights available.</p>';
      return;
    }
    sel.innerHTML = flights.map(f => `<option value="${f.id}">${esc(f.flight_number || ('FL-' + f.id))} (${esc(f.depIATA)}➔${esc(f.arrIATA)} • ${esc(f.dep_datetime)})</option>`).join('');
    sel.onchange = () => renderFlightInventory(sel.value);
    renderFlightInventory(sel.value);
  }

  async function renderFlightInventory(fid) {
    const res = await window.FlyApi.get('/api/admin/inventory/' + fid);
    const sum = res.summary || {};
    document.getElementById('admInventorySummary').innerHTML = `
      <span class="fly-badge fly-badge-success">AVAILABLE: ${sum.AVAILABLE || 0}</span>
      <span class="fly-badge fly-badge-warning">LOCKED: ${sum.LOCKED || 0}</span>
      <span class="fly-badge fly-badge-danger">BOOKED: ${sum.BOOKED || 0}</span>`;
    const rows = new Map();
    (res.seats || []).forEach(s => {
      if (!rows.has(s.row)) rows.set(s.row, {});
      rows.get(s.row)[s.column] = s;
    });
    const sorted = Array.from(rows.entries()).sort((a, b) => a[0] - b[0]);
    document.getElementById('admInventoryGrid').innerHTML = sorted.map(([r, cols]) => {
      const render = c => {
        const s = cols[c];
        if (!s) return '<span></span>';
        const cls = s.status === 'BOOKED' ? 'is-booked' : (s.status === 'LOCKED' ? 'is-locked' : '');
        return `<span class="seat-cell ${cls}" style="cursor:default;">${esc(s.code)}</span>`;
      };
      return `<div class="seat-row-grid">${['A', 'B', 'C'].map(render).join('')}<div class="seat-row-num">${r}</div>${['D', 'E', 'F'].map(render).join('')}</div>`;
    }).join('');
  }

  async function loadAuditLogs() {
    const [res, qrRes] = await Promise.all([
      window.FlyApi.get('/api/admin/audit-logs'),
      window.FlyApi.get('/api/admin/qr-scans')
    ]);
    const tbody = document.getElementById('admAuditLogsBody');
    tbody.innerHTML = (res.logs || []).map(l => `
      <tr style="border-bottom:1px solid var(--border-subtle);">
        <td style="padding:8px;white-space:nowrap;">${esc(window.FlyApi.formatGmt6(l.created_at))}</td>
        <td style="padding:8px;"><strong>${esc(l.event_type)}</strong></td>
        <td style="padding:8px;"><span class="fly-badge ${l.result === 'CONFLICT' ? 'fly-badge-danger' : 'fly-badge-success'}">${esc(l.result)}</span></td>
        <td style="padding:8px;">${esc(l.reservation_ref || ('Flight #' + (l.flight_id || '--')))}</td>
        <td style="padding:8px;">${esc(l.details)}</td>
      </tr>`).join('') || '<tr><td colspan="5" style="padding:14px;color:var(--text-muted);">No audit events logged yet.</td></tr>';

    const qBody = document.getElementById('admQrScansBody');
    if (qBody) {
      qBody.innerHTML = (qrRes.scans || []).map(s => `
        <tr style="border-bottom:1px solid var(--border-subtle);">
          <td style="padding:8px;white-space:nowrap;">${esc(window.FlyApi.formatGmt6(s.scanned_at))}</td>
          <td style="padding:8px;">${esc(s.ticket_number || '--')} (${esc(s.pnr_code || '--')})</td>
          <td style="padding:8px;"><span class="fly-badge">${esc(s.scan_result)}</span></td>
          <td style="padding:8px;">${esc(s.scan_source)}</td>
          <td style="padding:8px;">${s.checkin_event ? 'Staff Check-In' : 'Read-Only'}</td>
        </tr>`).join('') || '<tr><td colspan="5" style="padding:14px;color:var(--text-muted);">No QR scans recorded yet.</td></tr>';
    }
  }

  async function loadRefundManagement() {
    const q = encodeURIComponent(document.getElementById('rfSearchQ').value.trim());
    const st = encodeURIComponent(document.getElementById('rfFilterStatus').value);
    const pm = encodeURIComponent(document.getElementById('rfFilterMethod').value);
    const ct = encodeURIComponent(document.getElementById('rfFilterType').value);
    const dt = encodeURIComponent(document.getElementById('rfFilterReqDate').value);
    const qs = `?q=${q}&status=${st}&paymentMethod=${pm}&cancellationType=${ct}&fromDate=${dt}&toDate=${dt}`;

    const [dash, listRes, repRes] = await Promise.all([
      window.FlyApi.get('/api/admin/refunds/dashboard'),
      window.FlyApi.get('/api/admin/refunds/list' + qs),
      window.FlyApi.get('/api/admin/refunds/reports')
    ]);

    document.getElementById('rfKpiTotal').textContent = String(dash.totalRequests || 0);
    document.getElementById('rfKpiPendingSup').textContent = String(dash.pendingSupplierRefunds || 0);
    document.getElementById('rfKpiPendingGw').textContent = String(dash.pendingGatewayRefunds || 0);
    document.getElementById('rfKpiCompleted').textContent = String(dash.completedRefunds || 0);
    document.getElementById('rfKpiFailed').textContent = String((dash.failedRefunds || 0) + (dash.reconciliationRequired || 0));
    document.getElementById('rfKpiAmount').textContent = `${window.FlyApi.formatBDT(dash.totalApprovedBDT)} / ${window.FlyApi.formatBDT(dash.totalSettledBDT)}`;

    const tbody = document.getElementById('admRefundListBody');
    tbody.innerHTML = (listRes.refunds || []).map(r => `
      <tr style="border-bottom:1px solid var(--border-subtle);">
        <td style="padding:8px;font-family:var(--font-mono);"><strong>${esc(r.refund_ref)}</strong><div style="font-size:0.74rem;color:var(--text-muted);">${esc(r.created_at)}</div></td>
        <td style="padding:8px;"><strong>${esc(r.pnr_code || '--')}</strong> / ${esc(r.booking_reference)}<div style="font-size:0.74rem;color:var(--text-muted);">${esc(r.ticketNumbers || '--')}</div></td>
        <td style="padding:8px;">${esc(r.passengerNames || r.username)}<div style="font-size:0.74rem;color:var(--text-muted);">${esc(r.cancellation_type)}</div></td>
        <td style="padding:8px;">${esc(r.payment_method)}</td>
        <td style="padding:8px;"><strong>${window.FlyApi.formatBDT(r.approvedAmountBDT)}</strong><div style="font-size:0.74rem;color:#059669;">Settled: ${window.FlyApi.formatBDT(r.settledAmountBDT)}</div></td>
        <td style="padding:8px;"><span class="fly-badge ${r.status === 'REFUNDED' ? 'fly-badge-success' : (r.status === 'FAILED' ? 'fly-badge-danger' : 'fly-badge-warning')}">${esc(r.status)}</span></td>
        <td style="padding:8px;"><button type="button" class="fly-btn fly-btn-outline adm-rf-inspect" data-rfid="${esc(r.refund_ref)}" style="padding:4px 10px;font-size:0.78rem;">Inspect / Act</button></td>
      </tr>
    `).join('') || '<tr><td colspan="7" style="padding:14px;color:var(--text-muted);">No refunds match the active filters.</td></tr>';

    tbody.querySelectorAll('.adm-rf-inspect').forEach(btn => {
      btn.addEventListener('click', () => inspectAdminRefund(btn.getAttribute('data-rfid')));
    });

    const ag = repRes.pendingAging || {};
    document.getElementById('admRefundReportsBox').innerHTML = `
      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:10px;">
        <div style="padding:10px;border:1px solid var(--border-subtle);border-radius:8px;"><strong>Total Penalties Retained:</strong> ${window.FlyApi.formatBDT(repRes.totalCancellationPenaltiesBDT)}</div>
        <div style="padding:10px;border:1px solid var(--border-subtle);border-radius:8px;"><strong>Actual Disbursed Total:</strong> ${window.FlyApi.formatBDT(repRes.totalDisbursedBDT)}</div>
        <div style="padding:10px;border:1px solid var(--border-subtle);border-radius:8px;"><strong>Pending Aging:</strong> 0-3d: ${ag['0_3_days'] || 0} &bull; 4-7d: ${ag['4_7_days'] || 0} &bull; 8+d: ${ag['8_plus_days'] || 0}</div>
      </div>
      <div style="font-size:0.84rem;"><strong>By Airline:</strong> ${(repRes.airlineWiseRefunds || []).map(a => `${esc(a.airlineIATA)}: ${a.requests} (${window.FlyApi.formatBDT(a.settledBDT)} settled)`).join(' | ') || 'None'}</div>
      <div style="font-size:0.84rem;"><strong>By Payment Method:</strong> ${(repRes.paymentMethodWiseRefunds || []).map(m => `${esc(m.paymentMethod)}: ${m.requests} (${window.FlyApi.formatBDT(m.approvedBDT)})`).join(' | ') || 'None'}</div>
    `;
  }

  async function inspectAdminRefund(refundRef) {
    const card = document.getElementById('admRefundDetailCard');
    const body = document.getElementById('admRfDetailBody');
    const d = await window.FlyApi.get('/api/admin/refunds/' + encodeURIComponent(refundRef) + '/details');
    document.getElementById('admRfDetailTitle').textContent = `Refund Inspector — ${d.refund_ref} (${d.status})`;
    card.classList.remove('is-hidden');

    body.innerHTML = `
      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:10px;">
        <div><strong>Booking / PNR:</strong> ${esc(d.booking_reference)} (${esc(d.pnr_code)})</div>
        <div><strong>Payment Method:</strong> ${esc(d.payment_method)}</div>
        <div><strong>Destination:</strong> ${esc(d.refund_destination)}</div>
        <div><strong>Approved / Settled:</strong> ${window.FlyApi.formatBDT(d.approvedAmountBDT)} / ${window.FlyApi.formatBDT(d.settledAmountBDT)}</div>
        <div><strong>Policy / Fare:</strong> ${esc(d.fee_policy_version)} / ${esc(d.fare_family)}</div>
        <div><strong>Provider Ref:</strong> ${esc(d.provider_ref || 'Pending')}</div>
      </div>
      <div><strong>Quote Breakdown:</strong> ${(d.quoteItems || []).map(q => `${esc(q.label)}: BDT ${(Number(q.amount_minor || 0) / 100).toFixed(2)}`).join(' &bull; ')}</div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;padding:12px;background:var(--bg-secondary);border-radius:10px;">
        <button type="button" class="fly-btn fly-btn-primary" id="btnAdmReconcileOk">Reconcile Gateway Settled</button>
        <button type="button" class="fly-btn fly-btn-outline" id="btnAdmManualApprove">Manual Approve</button>
        <button type="button" class="fly-btn fly-btn-outline" id="btnAdmManualDual">Dual Approve (2nd Sign-off)</button>
        <input type="text" id="admManTransferRef" class="fly-input" placeholder="Transfer Ref (e.g. NPSB-8812)" style="width:190px;">
        <input type="text" id="admManEvidenceRef" class="fly-input" placeholder="Evidence / Slip ID" style="width:170px;">
        <button type="button" class="fly-btn fly-btn-primary" id="btnAdmManualSettle">Confirm Settlement w/ Evidence</button>
      </div>
    `;

    document.getElementById('btnAdmReconcileOk').onclick = async () => {
      try {
        await window.FlyApi.post(`/api/admin/refunds/${encodeURIComponent(refundRef)}/reconcile`, { outcome: 'SETTLED' });
        showAlert('Gateway settlement reconciled as REFUNDED.', false);
        loadRefundManagement();
        inspectAdminRefund(refundRef);
      } catch (e) { showAlert(e.message, true); }
    };
    document.getElementById('btnAdmManualApprove').onclick = async () => {
      try {
        await window.FlyApi.post(`/api/admin/refunds/${encodeURIComponent(refundRef)}/manual`, { action: 'APPROVE', reason: 'Verified original payer & fare rule eligibility' });
        showAlert('Manual approval recorded.', false);
        loadRefundManagement();
        inspectAdminRefund(refundRef);
      } catch (e) { showAlert(e.message, true); }
    };
    document.getElementById('btnAdmManualDual').onclick = async () => {
      try {
        await window.FlyApi.post(`/api/admin/refunds/${encodeURIComponent(refundRef)}/manual`, { action: 'DUAL_APPROVE', reason: 'Second finance approver authorization' });
        showAlert('Dual finance approval recorded.', false);
        loadRefundManagement();
        inspectAdminRefund(refundRef);
      } catch (e) { showAlert(e.message, true); }
    };
    document.getElementById('btnAdmManualSettle').onclick = async () => {
      try {
        await window.FlyApi.post(`/api/admin/refunds/${encodeURIComponent(refundRef)}/manual`, {
          action: 'SETTLE',
          reason: 'Verified bank/manual payout settlement',
          transferReference: document.getElementById('admManTransferRef').value.trim(),
          evidenceRef: document.getElementById('admManEvidenceRef').value.trim()
        });
        showAlert('Manual refund marked REFUNDED with evidence.', false);
        loadRefundManagement();
        inspectAdminRefund(refundRef);
      } catch (e) { showAlert(e.message, true); }
    };
  }

  const rfBtn = document.getElementById('btnAdmRefundFilter');
  if (rfBtn) rfBtn.addEventListener('click', loadRefundManagement);
  const closeRfBtn = document.getElementById('btnCloseRfDetail');
  if (closeRfBtn) closeRfBtn.addEventListener('click', () => document.getElementById('admRefundDetailCard').classList.add('is-hidden'));

  async function loadCancellationRequests() {
    const stFilter = (document.getElementById('admCancelStatusFilter') || {}).value || '';
    const q = (document.getElementById('admCancelSearch') || {}).value || '';
    const params = new URLSearchParams();
    if (stFilter) params.set('status', stFilter);
    if (q.trim()) params.set('q', q.trim());
    const data = await window.FlyApi.get('/api/admin/cancellations?' + params.toString());
    const rows = (data && data.requests) || [];

    const allCountsRes = stFilter ? await window.FlyApi.get('/api/admin/cancellations') : data;
    const allRows = (allCountsRes && allCountsRes.requests) || rows;
    document.getElementById('canKpiPending').textContent = String(allRows.filter(r => r.status === 'PENDING_ADMIN_APPROVAL').length);
    document.getElementById('canKpiCancelled').textContent = String(allRows.filter(r => ['CANCELLED', 'APPROVED', 'CANCELLATION_PROCESSING'].includes(r.status)).length);
    document.getElementById('canKpiRejected').textContent = String(allRows.filter(r => r.status === 'REJECTED').length);
    document.getElementById('canKpiTotal').textContent = String(allRows.length);

    const tbody = document.getElementById('admCancelListBody');
    tbody.innerHTML = rows.map(r => {
      const st = String(r.status || '');
      const badgeCls = st === 'REJECTED' ? 'fly-badge-danger' : (['CANCELLED', 'APPROVED'].includes(st) ? 'fly-badge-success' : 'fly-badge-warning');
      const otpBadge = r.otp_verified ? '<span class="fly-badge fly-badge-success">OTP VERIFIED</span>' : '<span class="fly-badge fly-badge-warning">OTP PENDING</span>';
      return `
        <tr style="border-bottom:1px solid var(--border-subtle);">
          <td style="padding:8px;font-family:var(--font-mono);"><strong>${esc(r.request_ref)}</strong><div style="font-size:0.74rem;color:var(--text-muted);">${esc(window.FlyApi.formatGmt6(r.created_at))}</div></td>
          <td style="padding:8px;"><strong>${esc(r.booking_reference)}</strong> (${esc(r.pnr_code || '--')})<div style="font-size:0.74rem;color:var(--text-muted);">${esc(r.ticket_numbers || '--')}</div></td>
          <td style="padding:8px;"><strong>${esc(r.customerName || r.username || '--')}</strong><div style="font-size:0.74rem;color:var(--text-muted);">${esc(r.customerEmail || '--')}</div></td>
          <td style="padding:8px;">${esc(r.airlineName || '')} ${esc(r.flightNumber || r.flight_number || '')} (${esc(r.depIATA || '')} ➔ ${esc(r.arrIATA || '')})<div style="font-size:0.74rem;color:var(--text-muted);">Dep: ${esc(r.dep_datetime || '--')}</div></td>
          <td style="padding:8px;">Orig: ${window.FlyApi.formatBDT(r.originalAmountBDT || (r.original_amount_minor || 0) / 100)}<div style="font-size:0.74rem;color:#059669;">Est. Refund: <strong>${window.FlyApi.formatBDT(r.refundableAmountBDT !== undefined ? r.refundableAmountBDT : (r.refundable_amount_minor || 0) / 100)}</strong></div></td>
          <td style="padding:8px;">${esc(r.reason || '--')}<div style="margin-top:4px;">${otpBadge}</div></td>
          <td style="padding:8px;"><span class="fly-badge ${badgeCls}">${esc(st)}</span></td>
          <td style="padding:8px;"><button type="button" class="fly-btn fly-btn-outline adm-can-inspect" data-reqref="${esc(r.request_ref)}" style="padding:4px 10px;font-size:0.78rem;">Inspect / Decide</button></td>
        </tr>`;
    }).join('') || '<tr><td colspan="8" style="padding:14px;color:var(--text-muted);">No cancellation requests match the current filters.</td></tr>';

    tbody.querySelectorAll('.adm-can-inspect').forEach(btn => {
      btn.addEventListener('click', () => inspectCancellationRequest(btn.getAttribute('data-reqref')));
    });
  }

  async function inspectCancellationRequest(reqRef) {
    const card = document.getElementById('admCancelDetailCard');
    const body = document.getElementById('admCancelDetailBody');
    const r = await window.FlyApi.get('/api/admin/cancellations/' + encodeURIComponent(reqRef));
    document.getElementById('admCancelDetailTitle').textContent = `Cancellation Inspector — ${r.request_ref} (${r.status})`;
    card.classList.remove('is-hidden');

    const canDecide = r.status === 'PENDING_ADMIN_APPROVAL';
    const items = (r.snapshot && r.snapshot.items) || [];
    const logs = r.approvalLogs || [];
    const hist = r.history || [];

    body.innerHTML = `
      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:10px;">
        <div><strong>Booking / PNR:</strong> ${esc(r.booking_reference)} (${esc(r.pnr_code || '--')})</div>
        <div><strong>Ticket Numbers:</strong> ${esc(r.ticket_numbers || '--')}</div>
        <div><strong>Customer:</strong> ${esc(r.customerName || r.username || '--')} (${esc(r.customerEmail || '--')})</div>
        <div><strong>Flight:</strong> ${esc(r.flight_number || '--')} (${esc(r.depIATA || '')} ➔ ${esc(r.arrIATA || '')})</div>
        <div><strong>Departure:</strong> ${esc(r.dep_datetime || '--')}</div>
        <div><strong>OTP Verified:</strong> ${r.otp_verified ? ('Yes (' + esc(window.FlyApi.formatGmt6(r.otp_verified_at || '')) + ')') : 'Pending'}</div>
        <div><strong>Original Price:</strong> ${window.FlyApi.formatBDT(r.originalAmountBDT || (r.original_amount_minor || 0) / 100)}</div>
        <div><strong>Refundable Snapshot:</strong> <strong>${window.FlyApi.formatBDT(r.refundableAmountBDT !== undefined ? r.refundableAmountBDT : (r.refundable_amount_minor || 0) / 100)}</strong></div>
      </div>
      <div><strong>Quote Breakdown Snapshot:</strong> ${items.map(q => `${esc(q.label)}: BDT ${(Number(q.amount_minor || 0) / 100).toFixed(2)}`).join(' &bull; ') || 'N/A'}</div>
      <div><strong>Reason:</strong> ${esc(r.reason || 'Passenger requested cancellation')}</div>
      ${r.admin_decision_reason ? `<div><strong>Admin Decision Note:</strong> ${esc(r.admin_decision_reason)} (${esc(window.FlyApi.formatGmt6(r.decided_at || ''))})</div>` : ''}
      ${hist.length ? `<div style="font-size:0.8rem;color:var(--text-muted);"><strong>Timeline:</strong> ${hist.map(h => `${esc(h.to_status)} (${esc(window.FlyApi.formatGmt6(h.created_at))})`).join(' → ')}</div>` : ''}
      ${logs.length ? `<div style="font-size:0.8rem;color:var(--text-muted);"><strong>Audit Logs:</strong> ${logs.map(l => `${esc(l.decision)} by ${esc(l.admin_role)} (${esc(window.FlyApi.formatGmt6(l.created_at))}): ${esc(l.decision_reason)}`).join(' | ')}</div>` : ''}
      ${canDecide ? `
      <div style="display:flex;gap:10px;flex-wrap:wrap;align-items:center;padding:12px;background:var(--bg-secondary);border-radius:10px;">
        <input type="text" id="admCancelDecisionNote" class="fly-input" placeholder="Admin decision note / rejection reason..." style="flex:1;min-width:240px;">
        <button type="button" class="fly-btn fly-btn-primary" id="btnAdmCancelApprove">Approve Cancellation</button>
        <button type="button" class="fly-btn fly-btn-danger" id="btnAdmCancelReject">Reject Cancellation</button>
      </div>` : `<div style="font-size:0.84rem;color:var(--text-muted);">Decision finalized (${esc(r.status)}). ${r.refund_ref ? `<a href="/refunds/track/${encodeURIComponent(r.refund_ref)}" style="color:var(--accent-primary);text-decoration:underline;">Inspect Refund (${esc(r.refund_ref)})</a>` : ''}</div>`}
    `;

    const appBtn = document.getElementById('btnAdmCancelApprove');
    if (appBtn) {
      appBtn.onclick = async () => {
        const note = (document.getElementById('admCancelDecisionNote').value || '').trim() || 'Approved by administration team';
        if (!window.confirm(`Approve cancellation ${r.request_ref} and cancel booking ${r.booking_reference}?`)) return;
        appBtn.disabled = true;
        try {
          const res = await window.FlyApi.post(`/api/admin/cancellations/${encodeURIComponent(reqRef)}/approve`, { reason: note });
          showAlert(res.message || 'Cancellation approved and refund workflow started.', false);
          loadCancellationRequests();
          inspectCancellationRequest(reqRef);
        } catch (e) {
          showAlert(e.message, true);
          appBtn.disabled = false;
        }
      };
    }

    const rejBtn = document.getElementById('btnAdmCancelReject');
    if (rejBtn) {
      rejBtn.onclick = async () => {
        const note = (document.getElementById('admCancelDecisionNote').value || '').trim();
        if (note.length < 3) {
          showAlert('Please enter a clear rejection reason before rejecting.', true);
          return;
        }
        rejBtn.disabled = true;
        try {
          const res = await window.FlyApi.post(`/api/admin/cancellations/${encodeURIComponent(reqRef)}/reject`, { reason: note });
          showAlert(res.message || 'Cancellation rejected; ticket remains active.', false);
          loadCancellationRequests();
          inspectCancellationRequest(reqRef);
        } catch (e) {
          showAlert(e.message, true);
          rejBtn.disabled = false;
        }
      };
    }
  }

  const canBtn = document.getElementById('btnAdmCancelFilter');
  if (canBtn) canBtn.addEventListener('click', loadCancellationRequests);
  const canSearch = document.getElementById('admCancelSearch');
  if (canSearch) canSearch.addEventListener('keydown', e => { if (e.key === 'Enter') loadCancellationRequests(); });
  const closeCanBtn = document.getElementById('btnCloseCancelDetail');
  if (closeCanBtn) closeCanBtn.addEventListener('click', () => document.getElementById('admCancelDetailCard').classList.add('is-hidden'));

  async function loadSettings() {
    const [res, fpRes] = await Promise.all([
      window.FlyApi.get('/api/admin/settings'),
      window.FlyApi.get('/api/admin/fee-policies')
    ]);
    const fpList = document.getElementById('admFeePoliciesList');
    if (fpList) {
      fpList.innerHTML = (fpRes.policies || []).map(fp => `
        <div style="padding:8px 10px;border:1px solid var(--border-subtle);border-radius:8px;display:flex;justify-content:space-between;align-items:center;gap:8px;">
          <div>
            <strong>${esc(fp.version)}</strong> — ${esc(fp.name)}
            <div style="font-size:0.78rem;color:var(--text-muted);">Booking Fee: BDT ${(Number(fp.booking_service_fee_minor || 0) / 100).toFixed(0)} &bull; Cancel Fee: BDT ${(Number(fp.cancellation_service_fee_minor || 0) / 100).toFixed(0)}</div>
          </div>
          <span class="fly-badge ${fp.is_active ? 'fly-badge-success' : ''}">${fp.is_active ? 'ACTIVE' : 'ARCHIVED'}</span>
        </div>
      `).join('');
    }
    const ov = document.getElementById('admSettingsOverview');
    const pols = (res.baggagePolicies || []).map(p =>
      `<div style="padding:10px;border:1px solid var(--border-subtle);border-radius:8px;">
        <strong>${esc(p.route_scope)}</strong> (${p.id_airline ? ('Airline #' + p.id_airline) : 'Global Default'}):
        ${p.included_checked_kg} kg checked, ${p.cabin_kg} kg cabin, BDT ${p.extra_per_kg_fee}/kg extra
      </div>`).join('');
    const promos = (res.promoCodes || []).map(c =>
      `<div style="display:flex;justify-content:space-between;align-items:center;padding:10px;border:1px solid var(--border-subtle);border-radius:8px;gap:8px;">
        <div><strong>${esc(c.code)}</strong> — ${esc(c.discount_type)} ${c.discount_value} (min BDT ${c.min_fare}, used ${c.used_count}/${c.usage_limit})</div>
        <button type="button" class="fly-btn fly-btn-outline adm-toggle-promo" data-pid="${c.id}" data-act="${c.is_active ? 0 : 1}" style="padding:4px 10px;font-size:0.78rem;">${c.is_active ? 'Disable' : 'Enable'}</button>
      </div>`).join('');
    ov.innerHTML = `<h3 style="margin:0;font-size:0.95rem;">Baggage Policies</h3>${pols}<h3 style="margin:8px 0 0;font-size:0.95rem;">Promo Codes</h3>${promos}`;
    ov.querySelectorAll('.adm-toggle-promo').forEach(btn => {
      btn.addEventListener('click', async () => {
        try {
          await window.FlyApi.put('/api/admin/promos/' + btn.getAttribute('data-pid'), {
            isActive: btn.getAttribute('data-act') === '1'
          });
          showAlert('Promo status updated.', false);
          loadSettings();
        } catch (err) {
          showAlert(err.message, true);
        }
      });
    });
  }

  const prForm = document.getElementById('admPromoForm');
  if (prForm) {
    prForm.addEventListener('submit', async e => {
      e.preventDefault();
      try {
        await window.FlyApi.post('/api/admin/promos', {
          code: document.getElementById('prCode').value.trim(),
          discountType: document.getElementById('prType').value,
          discountValue: Number(document.getElementById('prVal').value),
          minFare: Number(document.getElementById('prMinFare').value)
        });
        prForm.reset();
        showAlert('Promo code created.', false);
        loadSettings();
      } catch (err) {
        showAlert(err.message, true);
      }
    });
  }

  const bpForm = document.getElementById('admBaggageForm');
  if (bpForm) {
    bpForm.addEventListener('submit', async e => {
      e.preventDefault();
      try {
        await window.FlyApi.put('/api/admin/settings', {
          routeScope: document.getElementById('bpScope').value,
          includedCheckedKg: Number(document.getElementById('bpKg').value),
          extraPerKgFee: Number(document.getElementById('bpPerKg').value)
        });
        showAlert('Baggage policy updated.', false);
        loadSettings();
      } catch (err) {
        showAlert(err.message, true);
      }
    });
  }

  const fpForm = document.getElementById('admFeePolicyForm');
  if (fpForm) {
    fpForm.addEventListener('submit', async e => {
      e.preventDefault();
      try {
        await window.FlyApi.post('/api/admin/fee-policies', {
          version: document.getElementById('fpVersion').value.trim(),
          name: document.getElementById('fpName').value.trim(),
          bookingServiceFeeBDT: Number(document.getElementById('fpBookFee').value),
          cancellationServiceFeeBDT: Number(document.getElementById('fpCancelFee').value),
          legalNotes: document.getElementById('fpNotes').value.trim()
        });
        fpForm.reset();
        showAlert('New fee policy version published (prior bookings preserve original version).', false);
        loadSettings();
      } catch (err) {
        showAlert(err.message, true);
      }
    });
  }

  async function loadEmailsDashboard() {
    const q = (document.getElementById('admEmailSearch')?.value || '').trim();
    const emailType = (document.getElementById('admEmailTypeFilter')?.value || '').trim();
    const status = (document.getElementById('admEmailStatusFilter')?.value || '').trim();
    const params = new URLSearchParams();
    if (q) params.set('q', q);
    if (emailType) params.set('emailType', emailType);
    if (status) params.set('status', status);

    const res = await window.FlyApi.get('/api/admin/emails' + (params.toString() ? ('?' + params.toString()) : ''));
    const stats = res.stats || {};
    document.getElementById('admEmailTotal').textContent = String(stats.total || 0);
    document.getElementById('admEmailSent').textContent = String(stats.sentCount || 0);
    document.getElementById('admEmailFailed').textContent = String(stats.failedCount || 0);
    document.getElementById('admEmailPending').textContent = String(stats.pendingCount || 0);

    const typeSel = document.getElementById('admEmailTypeFilter');
    if (typeSel && typeSel.options.length <= 1 && Array.isArray(res.emailTypes)) {
      res.emailTypes.forEach(t => {
        const opt = document.createElement('option');
        opt.value = t;
        opt.textContent = t;
        typeSel.appendChild(opt);
      });
      if (emailType) typeSel.value = emailType;
    }

    const smtp = res.smtpStatus || {};
    const statusBox = document.getElementById('admSmtpStatusBox');
    if (statusBox) {
      statusBox.innerHTML =
        `<div><strong>Provider:</strong> ${esc(smtp.provider || 'BREVO_SMTP')} &nbsp; ` +
        `<span class="fly-badge ${smtp.configured ? 'fly-badge-success' : 'fly-badge-danger'}">${smtp.configured ? 'CONFIGURED' : 'NOT CONFIGURED'}</span></div>` +
        `<div style="margin-top:6px;"><strong>Host:</strong> ${esc(smtp.host || '--')}:${esc(smtp.port || 587)} (${esc(smtp.encryption || 'STARTTLS')})</div>` +
        `<div><strong>Sender:</strong> ${esc(smtp.fromName || 'FLY Flight Booking')} &lt;${esc(smtp.fromEmail || '--')}&gt;</div>`;
    }

    const tbody = document.getElementById('admEmailsBody');
    const list = res.emails || [];
    tbody.innerHTML = list.map(e => {
      const stCls = e.status === 'SENT' ? 'fly-badge-success' : (e.status === 'FAILED' ? 'fly-badge-danger' : '');
      const attachTags = [e.has_pdf_attachment ? 'PDF' : '', e.has_qr_attachment ? 'QR' : ''].filter(Boolean).join(' + ') || '—';
      return `<tr style="border-bottom:1px solid var(--border-subtle);">
        <td style="padding:8px;white-space:nowrap;">${esc(e.created_at ? window.FlyApi.formatGmt6(e.created_at) : '--')}</td>
        <td style="padding:8px;"><span class="fly-badge">${esc(e.email_type)}</span></td>
        <td style="padding:8px;">${esc(e.recipient_email)}<div style="font-size:0.75rem;color:var(--text-muted);">${esc(e.subject || '')}</div></td>
        <td style="padding:8px;"><strong>${esc(e.pnr_code || '--')}</strong><div style="font-size:0.75rem;color:var(--text-muted);">${esc(e.booking_reference || '--')}</div></td>
        <td style="padding:8px;">${esc(attachTags)}</td>
        <td style="padding:8px;"><span class="fly-badge ${stCls}">${esc(e.status)}</span></td>
        <td style="padding:8px;">${Number(e.attempt_count || 0)}</td>
        <td style="padding:8px;display:flex;gap:6px;flex-wrap:wrap;">
          <button type="button" class="fly-btn fly-btn-outline adm-email-view" data-eid="${e.id}" style="padding:4px 8px;font-size:0.76rem;">Details</button>
          ${e.status === 'FAILED' ? `<button type="button" class="fly-btn fly-btn-primary adm-email-retry" data-eid="${e.id}" style="padding:4px 8px;font-size:0.76rem;">Retry</button>` : ''}
        </td>
      </tr>`;
    }).join('') || '<tr><td colspan="8" style="padding:14px;color:var(--text-muted);">No email logs match the current filter.</td></tr>';

    tbody.querySelectorAll('.adm-email-view').forEach(b => {
      b.addEventListener('click', () => inspectEmailLog(b.getAttribute('data-eid')));
    });
    tbody.querySelectorAll('.adm-email-retry').forEach(b => {
      b.addEventListener('click', () => retryEmailLog(b.getAttribute('data-eid'), b));
    });
  }

  async function inspectEmailLog(logId) {
    const res = await window.FlyApi.get(`/api/admin/emails/${logId}`);
    const e = res.email || {};
    const card = document.getElementById('admEmailDetailCard');
    document.getElementById('admEmailDetailId').textContent = `#${e.id} (${e.status})`;
    const body = document.getElementById('admEmailDetailContent');
    body.innerHTML =
      `<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:10px;margin-bottom:10px;">` +
        `<div><strong>Recipient:</strong> ${esc(e.recipient_email)}</div>` +
        `<div><strong>Type:</strong> ${esc(e.email_type)}</div>` +
        `<div><strong>PNR / Booking:</strong> ${esc(e.pnr_code || '--')} / ${esc(e.booking_reference || '--')}</div>` +
        `<div><strong>Provider Message ID:</strong> <code>${esc(e.provider_message_id || 'N/A')}</code></div>` +
        `<div><strong>Attempts:</strong> ${Number(e.attempt_count || 0)}</div>` +
        `<div><strong>Sent At:</strong> ${esc(e.sent_at ? window.FlyApi.formatGmt6(e.sent_at) : '--')}</div>` +
      `</div>` +
      `<div style="margin-bottom:8px;"><strong>Subject:</strong> ${esc(e.subject || '')}</div>` +
      (e.last_error ? `<div class="fly-alert fly-alert-danger" style="margin-bottom:10px;"><strong>Delivery Error:</strong> ${esc(e.last_error)}</div>` : '') +
      `<pre style="background:var(--bg-muted,#f8fafc);padding:10px;border-radius:8px;overflow:auto;max-height:220px;font-size:0.78rem;">${esc(JSON.stringify(e.payload || {}, null, 2))}</pre>`;
    card.classList.remove('is-hidden');
  }

  async function retryEmailLog(logId, btn) {
    if (btn) btn.disabled = true;
    try {
      const res = await window.FlyApi.post(`/api/admin/emails/${logId}/retry`, {});
      showAlert(res.success ? `Email #${logId} delivered on retry.` : `Retry failed for email #${logId}.`, !res.success);
      await loadEmailsDashboard();
    } catch (err) {
      showAlert(err.message || 'Retry failed.', true);
      if (btn) btn.disabled = false;
    }
  }

  const emailFilterBtn = document.getElementById('btnAdmEmailFilter');
  if (emailFilterBtn) emailFilterBtn.addEventListener('click', loadEmailsDashboard);
  const emailSearchEl = document.getElementById('admEmailSearch');
  if (emailSearchEl) emailSearchEl.addEventListener('keydown', e => { if (e.key === 'Enter') loadEmailsDashboard(); });
  const closeEmailBtn = document.getElementById('btnCloseEmailDetail');
  if (closeEmailBtn) closeEmailBtn.addEventListener('click', () => document.getElementById('admEmailDetailCard').classList.add('is-hidden'));

  const testEmailForm = document.getElementById('admTestEmailForm');
  if (testEmailForm) {
    testEmailForm.addEventListener('submit', async e => {
      e.preventDefault();
      const recipientEmail = document.getElementById('admTestEmailRecipient').value.trim();
      const note = document.getElementById('admTestEmailNote').value.trim();
      const btn = document.getElementById('btnAdmSendTestEmail');
      btn.disabled = true;
      try {
        const res = await window.FlyApi.post('/api/admin/emails/test', { recipientEmail, note });
        showAlert(res.success ? `Diagnostic test email sent to ${recipientEmail}.` : 'Test email delivery failed.', !res.success);
        await loadEmailsDashboard();
      } catch (err) {
        showAlert(err.message || 'Test email delivery failed.', true);
      } finally {
        btn.disabled = false;
      }
    });
  }

  initAdmin();
})();
