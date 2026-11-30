/* ==========================================================================
   FLY — Connected Checkout, Seat Lock Timer, Promo Validation & Payment
   ========================================================================== */
(function () {
  'use strict';

  const root = document.getElementById('checkoutApp');
  if (!root) return;

  const params = new URLSearchParams(window.location.search);
  let bookingRef = params.get('ref') || '';
  if (!bookingRef) {
    try { bookingRef = sessionStorage.getItem('fly_active_booking_ref') || ''; } catch (_) {}
  }

  const state = {
    booking: null,
    flightSeats: [],
    secondsLeft: 0,
    timerHandle: null,
    promoCode: '',
    idempotencyKey: 'PAY-' + (bookingRef || 'NEW') + '-' + Date.now()
  };

  const alertBox = document.getElementById('checkoutAlert');
  const clockEl = document.getElementById('lockCountdownClock');
  const payBtn = document.getElementById('btnConfirmPay');
  const extendBtn = document.getElementById('btnExtendLock');

  function esc(s) {
    return window.FlyApi ? window.FlyApi.escapeHtml(s) : String(s || '');
  }

  function showAlert(msg, isError) {
    if (!alertBox) return;
    alertBox.textContent = msg;
    alertBox.className = 'fly-alert ' + (isError ? 'fly-alert-danger' : 'fly-alert-success');
    alertBox.classList.remove('is-hidden');
  }

  function formatMMSS(sec) {
    const s = Math.max(0, Math.floor(sec));
    const m = Math.floor(s / 60);
    const r = s % 60;
    return String(m).padStart(2, '0') + ':' + String(r).padStart(2, '0');
  }

  function startCountdown() {
    if (state.timerHandle) clearInterval(state.timerHandle);
    clockEl.textContent = formatMMSS(state.secondsLeft);
    state.timerHandle = setInterval(() => {
      if (state.secondsLeft <= 0) {
        clearInterval(state.timerHandle);
        clockEl.textContent = '00:00';
        clockEl.style.color = '#dc2626';
        document.getElementById('lockStatusBadge').textContent = 'Expired';
        document.getElementById('lockStatusBadge').className = 'fly-badge fly-badge-danger';
        if (payBtn) payBtn.disabled = true;
        if (extendBtn) extendBtn.disabled = true;
        showAlert('Your 15-minute seat lock has expired and seats were released. Please select seats again.', true);
        return;
      }
      state.secondsLeft -= 1;
      clockEl.textContent = formatMMSS(state.secondsLeft);
    }, 1000);
  }

  async function initCheckout() {
    if (!window.FlyApi.getToken()) {
      window.location.href = '/login?next=' + encodeURIComponent(window.location.pathname + window.location.search);
      return;
    }
    if (!bookingRef) {
      showAlert('No active seat hold found. Please choose a flight and seats first.', true);
      if (payBtn) payBtn.disabled = true;
      return;
    }

    try {
      const b = await window.FlyApi.get('/api/bookings/' + encodeURIComponent(bookingRef));
      state.booking = b;
      if (b.status === 'CONFIRMED' && b.pnrCode) {
        window.location.href = '/ticket/' + encodeURIComponent(b.pnrCode);
        return;
      }
      if (b.status !== 'PENDING_PAYMENT' || (b.secondsRemaining || 0) <= 0) {
        state.secondsLeft = 0;
        startCountdown();
        return;
      }

      document.getElementById('checkoutRefLabel').textContent = 'Ref: ' + b.booking_reference;
      document.getElementById('checkoutFlightSummary').textContent =
        `${b.airlineName} (${b.flight_number || ('FL-' + b.flightId)}) • ${b.depCity} (${b.depIATA}) ➔ ${b.arrCity} (${b.arrIATA}) • ${b.dep_datetime}`;
      document.getElementById('checkoutSeatsBadge').textContent =
        `Locked Seats (${b.cabin_class || 'Economy'}): ${b.seatNumbers || '--'}`;

      document.getElementById('contactEmail').value = b.contact_email || '';
      document.getElementById('contactPhone').value = b.contact_phone || '';

      try {
        const seatResp = await window.FlyApi.get('/api/flights/' + encodeURIComponent(b.flightId) + '/seats');
        state.flightSeats = Array.isArray(seatResp && seatResp.seats) ? seatResp.seats : [];
      } catch (_) {
        state.flightSeats = [];
      }

      const paxList = Array.isArray(b.passengerData) ? b.passengerData : [];
      const totalPaxForms = Math.max(1, (b.seatCodes || []).length, paxList.length);
      renderPassengerInputs(totalPaxForms, paxList);
      renderFareSummary(b.fareBreakdown || { baseFare: b.total_amount, taxes: 0, totalPayable: b.total_amount });

      if (extendBtn && Number(b.lock_extensions || 0) >= 1) {
        extendBtn.disabled = true;
        extendBtn.textContent = 'Extension Used';
      }

      state.secondsLeft = Number(b.secondsRemaining || 0);
      startCountdown();
      loadSavedTravelers();
    } catch (err) {
      showAlert(err.message || 'Unable to load booking lock.', true);
      if (payBtn) payBtn.disabled = true;
    }
  }

  function formatTaka(val) {
    return '৳' + Math.round(Number(val || 0)).toLocaleString('en-US');
  }

  function computeAgeOnDeparture(dobStr) {
    if (!dobStr) return null;
    const d = new Date(dobStr + 'T00:00:00Z');
    if (isNaN(d.getTime())) return null;
    const depRaw = state.booking && state.booking.dep_datetime ? String(state.booking.dep_datetime).slice(0, 10) : '';
    const ref = depRaw ? new Date(depRaw + 'T00:00:00Z') : new Date();
    if (d > ref || d > new Date()) return -1;
    let age = ref.getUTCFullYear() - d.getUTCFullYear();
    const m = ref.getUTCMonth() - d.getUTCMonth();
    if (m < 0 || (m === 0 && ref.getUTCDate() < d.getUTCDate())) age -= 1;
    return age;
  }

  function renderPassengerInputs(count, existingList) {
    const container = document.getElementById('passengersFormsList');
    const seats = (state.booking && state.booking.seatCodes) || [];
    const pfList = (state.booking && state.booking.fareBreakdown && state.booking.fareBreakdown.passengerFares) || [];
    const user = window.FlyApi.getUser() || {};
    let html = '';
    let seatIdx = 0;
    for (let i = 0; i < count; i++) {
      const p = existingList[i] || (i === 0 ? { type: 'adult', firstName: user.firstName || '', lastName: user.lastName || '' } : { type: 'adult' });
      const pf = pfList[i] || {};
      const pType = String(p.type || pf.passengerType || 'adult').toLowerCase();
      const hasSeat = pType === 'infant' ? Boolean(p.hasOwnSeat != null ? p.hasOwnSeat : (pf.hasOwnSeat != null ? pf.hasOwnSeat : (p.seatId != null))) : true;
      const seatCode = p.seatCode || pf.seatCode || (!hasSeat ? 'Lap (Shared Adult Seat)' : (seats[seatIdx++] || ''));
      const seatClass = p.seatClass || pf.seatClass || (state.booking && state.booking.cabin_class) || 'Economy';
      const ratePct = pf.fareRatePct != null ? pf.fareRatePct : (pType === 'child' ? 75 : (pType === 'infant' ? (hasSeat ? 50 : 10) : 100));
      const dobRequired = (pType === 'child' || pType === 'infant');
      const age = computeAgeOnDeparture(p.dob || p.dateOfBirth || '');
      const ageHint = age !== null ? (age < 0 ? 'Invalid DOB' : `Age: ${age} yrs`) : (dobRequired ? 'DOB required for validation' : 'Optional for adult');
      const seatIdVal = p.seatId != null ? p.seatId : (pf.seatId != null ? pf.seatId : '');
      const seatTag = (!hasSeat && pType === 'infant')
        ? ' — Lap Infant – No Separate Seat (Lap Fee 10%)'
        : (seatCode ? ` — Seat ${esc(seatCode)} (${esc(seatClass)} • ${ratePct}%)` : '');

      let headerControlsHtml = '';
      if (pType === 'infant') {
        const openSeats = (state.flightSeats || []).filter(s => s.status === 'AVAILABLE' || Number(s.id) === Number(seatIdVal));
        const seatOpts = openSeats.map(s => `<option value="${s.id}" data-code="${esc(s.code)}" ${Number(s.id) === Number(seatIdVal) ? 'selected' : ''}>${esc(s.code)} • ${esc(s.seatClass || s.type)} (${formatTaka(Math.round(Number(s.baseFare || 0) * 0.5))})</option>`).join('');
        headerControlsHtml = `
          <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;">
            <select class="fly-select pax-infant-travel-select" aria-label="Infant travel option" style="width:auto;padding:4px 8px;font-size:0.78rem;">
              <option value="lap" ${!hasSeat ? 'selected' : ''}>B. Lap Infant (10% Lap Fee • No Seat)</option>
              <option value="seated" ${hasSeat ? 'selected' : ''}>A. Separate Seat (50% Fare • Lap Fee ৳0)</option>
            </select>
            <select class="fly-select pax-infant-seat-picker ${hasSeat ? '' : 'is-hidden'}" aria-label="Infant separate seat" style="width:auto;padding:4px 8px;font-size:0.78rem;">
              <option value="">Choose Infant Seat...</option>
              ${seatOpts}
            </select>
          </div>`;
      } else {
        headerControlsHtml = `
          <select class="fly-select pax-cat-select" aria-label="Passenger category" style="width:auto;padding:4px 8px;font-size:0.8rem;">
            <option value="adult" ${pType === 'adult' ? 'selected' : ''}>Adult (12+ yrs • 100%)</option>
            <option value="child" ${pType === 'child' ? 'selected' : ''}>Child (2–11 yrs • 75%)</option>
          </select>`;
      }

      html += `
        <div class="pax-form-block" data-pax-idx="${i}" data-pax-type="${esc(pType)}" data-has-seat="${hasSeat ? '1' : '0'}" data-seat-id="${esc(seatIdVal)}" data-seat-code="${esc(seatCode)}" style="padding:14px;background:var(--bg-secondary);border-radius:10px;">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:10px;">
            <div style="font-weight:700;">Passenger ${i + 1}${seatTag}</div>
            ${headerControlsHtml}
          </div>
          <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:10px;">
            <div class="fly-field">
              <label class="fly-label">First Name *</label>
              <input type="text" class="fly-input pax-fn" value="${esc(p.firstName || '')}" required>
            </div>
            <div class="fly-field">
              <label class="fly-label">Last Name *</label>
              <input type="text" class="fly-input pax-ln" value="${esc(p.lastName || '')}" required>
            </div>
            <div class="fly-field">
              <label class="fly-label">Passport / NID</label>
              <input type="text" class="fly-input pax-doc" value="${esc(p.passportNumber || p.documentNumber || '')}">
            </div>
            <div class="fly-field">
              <label class="fly-label">Date of Birth ${dobRequired ? '*' : ''}</label>
              <input type="date" class="fly-input pax-dob" value="${esc(p.dob || p.dateOfBirth || '')}" ${dobRequired ? 'required' : ''}>
              <div class="pax-age-hint" style="font-size:0.72rem;color:var(--text-muted);margin-top:3px;">${esc(ageHint)}</div>
            </div>
          </div>
        </div>`;
    }
    container.innerHTML = html;

    container.querySelectorAll('.pax-cat-select').forEach(sel => {
      sel.addEventListener('change', async () => {
        const blk = sel.closest('.pax-form-block');
        if (!blk) return;
        blk.setAttribute('data-pax-type', sel.value);
        const dobInp = blk.querySelector('.pax-dob');
        if (dobInp) dobInp.required = (sel.value === 'child' || sel.value === 'infant');
        try {
          await syncDetailsToServer(true);
        } catch (err) {
          showAlert(err.message || 'Could not update passenger category.', true);
        }
      });
    });

    container.querySelectorAll('.pax-infant-travel-select').forEach(sel => {
      sel.addEventListener('change', async () => {
        const blk = sel.closest('.pax-form-block');
        if (!blk) return;
        const picker = blk.querySelector('.pax-infant-seat-picker');
        const wantsSeat = (sel.value === 'seated');
        if (wantsSeat) {
          blk.setAttribute('data-has-seat', '1');
          if (picker) picker.classList.remove('is-hidden');
          // Auto-select first open seat if user switched from lap -> seated, or wait for selection
          if (picker && !picker.value) {
            const firstAvail = Array.from(picker.options).find(o => o.value);
            if (firstAvail) picker.value = firstAvail.value;
          }
          if (picker && picker.value) {
            const opt = picker.options[picker.selectedIndex];
            blk.setAttribute('data-seat-id', picker.value);
            blk.setAttribute('data-seat-code', opt ? (opt.getAttribute('data-code') || '') : '');
            try {
              await syncDetailsToServer(true);
            } catch (err) {
              showAlert(err.message || 'Could not assign separate infant seat.', true);
            }
          }
        } else {
          blk.setAttribute('data-has-seat', '0');
          blk.setAttribute('data-seat-id', '');
          blk.setAttribute('data-seat-code', 'Lap Infant – No Separate Seat');
          if (picker) picker.classList.add('is-hidden');
          try {
            await syncDetailsToServer(true);
          } catch (err) {
            showAlert(err.message || 'Could not switch infant to Lap Infant.', true);
          }
        }
      });
    });

    container.querySelectorAll('.pax-infant-seat-picker').forEach(picker => {
      picker.addEventListener('change', async () => {
        const blk = picker.closest('.pax-form-block');
        if (!blk || !picker.value) return;
        const opt = picker.options[picker.selectedIndex];
        blk.setAttribute('data-has-seat', '1');
        blk.setAttribute('data-seat-id', picker.value);
        blk.setAttribute('data-seat-code', opt ? (opt.getAttribute('data-code') || '') : '');
        try {
          await syncDetailsToServer(true);
        } catch (err) {
          showAlert(err.message || 'Could not update infant seat.', true);
        }
      });
    });

    container.querySelectorAll('.pax-dob').forEach(inp => {
      inp.addEventListener('change', () => {
        const blk = inp.closest('.pax-form-block');
        const hintEl = blk && blk.querySelector('.pax-age-hint');
        const ptype = (blk && blk.getAttribute('data-pax-type')) || 'adult';
        const age = computeAgeOnDeparture(inp.value);
        if (!hintEl) return;
        if (age === null) {
          hintEl.textContent = (ptype === 'child' || ptype === 'infant') ? 'DOB required for validation' : 'Optional for adult';
          hintEl.style.color = 'var(--text-muted)';
          return;
        }
        const ok = age >= 0 && ((ptype === 'adult' && age >= 12) || (ptype === 'child' && age >= 2 && age <= 11) || (ptype === 'infant' && age < 2));
        hintEl.textContent = ok ? `Age ${age} yrs • Valid ${ptype}` : `Invalid age (${age} yrs) for ${ptype}`;
        hintEl.style.color = ok ? '#059669' : '#dc2626';
      });
    });
  }

  async function loadSavedTravelers() {
    const picker = document.getElementById('savedTravelerPicker');
    if (!picker) return;
    try {
      const list = await window.FlyApi.get('/api/travelers');
      if (!Array.isArray(list) || !list.length) return;
      list.forEach((t, idx) => {
        const opt = document.createElement('option');
        opt.value = String(idx);
        opt.textContent = [t.first_name, t.last_name].filter(Boolean).join(' ') + (t.document_number_masked ? ` (${t.document_number_masked})` : '');
        picker.appendChild(opt);
      });
      picker.addEventListener('change', () => {
        const t = list[parseInt(picker.value, 10)];
        if (!t) return;
        const firstBlock = document.querySelector('.pax-form-block');
        if (!firstBlock) return;
        firstBlock.querySelector('.pax-fn').value = t.first_name || '';
        firstBlock.querySelector('.pax-ln').value = t.last_name || '';
        firstBlock.querySelector('.pax-dob').value = t.date_of_birth || '';
      });
    } catch (_) {}
  }

  function renderFareSummary(fb) {
    const base = Number(fb.baseFare || 0);
    const seatFee = Number(fb.seatSelectionFees != null ? fb.seatSelectionFees : (fb.seatUpgradeFee || 0));
    const tax = Number(fb.taxes != null ? fb.taxes : (fb.taxesAndFees || 0)) + Number(fb.airlineCharges || 0) + Number(fb.serviceCharges || 0);
    const extras = Number(fb.baggageFee || fb.luggageFee || 0) + Number(fb.mealFee || 0) + Number(fb.insuranceFee || 0);
    const disc = Number(fb.discount || 0);
    const total = Number(fb.totalPayable || (base + seatFee + tax + extras - disc));

    const pfBody = document.getElementById('coPassengerFareBody');
    if (pfBody) {
      const rows = fb.passengerFares || [];
      pfBody.innerHTML = rows.map(pf => {
        const isLap = (pf.passengerType === 'infant' && !pf.hasOwnSeat);
        const seatTxt = isLap ? 'Lap Infant – No Separate Seat' : `${esc(pf.seatCode)} (${esc(pf.seatClass)})`;
        const ticketTxt = isLap ? '৳0' : `${formatTaka(pf.ticketFare)} (${pf.fareRatePct}%)`;
        const lapTxt = isLap ? `${formatTaka(pf.lapFee)} (${pf.lapFeePct || 10}%)` : '৳0';
        return `
        <tr style="border-bottom:1px solid var(--border-subtle);">
          <td style="padding:4px 2px;"><strong>${esc(pf.label)}</strong></td>
          <td style="padding:4px 2px;">${seatTxt}</td>
          <td style="padding:4px 2px;text-align:right;">${ticketTxt}</td>
          <td style="padding:4px 2px;text-align:right;">${lapTxt}</td>
          <td style="padding:4px 2px;text-align:right;font-weight:700;">${formatTaka(pf.finalFare)}</td>
        </tr>`;
      }).join('') || '<tr><td colspan="5" style="padding:4px;color:var(--text-muted);">Per-seat summary loaded</td></tr>';
    }

    document.getElementById('coAdultTotal').textContent = formatTaka(fb.adultTotal != null ? fb.adultTotal : base);
    document.getElementById('coChildTotal').textContent = formatTaka(fb.childTotal || 0);
    document.getElementById('coChildTotalRow').classList.toggle('is-hidden', Number(fb.childTotal || 0) <= 0);
    const coInfSeat = document.getElementById('coInfantSeatTotal');
    const coInfSeatRow = document.getElementById('coInfantSeatTotalRow');
    if (coInfSeat) coInfSeat.textContent = formatTaka(fb.infantSeatTotal || 0);
    if (coInfSeatRow) coInfSeatRow.classList.toggle('is-hidden', Number(fb.infantSeatTotal || 0) <= 0);
    const coLapEl = document.getElementById('coLapFeeTotal');
    const coLapRow = document.getElementById('coLapFeeTotalRow');
    if (coLapEl) coLapEl.textContent = formatTaka(fb.lapFeeTotal || 0);
    if (coLapRow) coLapRow.classList.toggle('is-hidden', Number(fb.lapFeeTotal || 0) <= 0);
    document.getElementById('coInfantTotal').textContent = formatTaka(fb.infantTotal || 0);
    document.getElementById('coBase').textContent = formatTaka(base);
    document.getElementById('coSeatFee').textContent = formatTaka(seatFee);
    document.getElementById('coTaxes').textContent = formatTaka(tax);
    document.getElementById('coExtras').textContent = formatTaka(extras);
    document.getElementById('coDiscount').textContent = '-' + formatTaka(disc);
    document.getElementById('coTotal').textContent = formatTaka(total);
  }

  function collectExtrasPayload() {
    const bagKg = Number(document.getElementById('extraBaggageSelect').value || 0);
    const bagPieces = bagKg > 0 ? Math.ceil(bagKg / 10) : 0;
    const mealFee = Number(document.getElementById('mealSelect').value || 0);
    const insurance = Boolean(document.getElementById('insuranceCheck').checked);
    return { bagKg, bagPieces, mealFee, insurance };
  }

  async function syncDetailsToServer(showOk) {
    if (!state.booking) return null;
    const paxBlocks = Array.from(document.querySelectorAll('.pax-form-block'));
    const passengerData = paxBlocks.map((blk) => {
      const fn = blk.querySelector('.pax-fn').value.trim();
      const ln = blk.querySelector('.pax-ln').value.trim();
      const doc = blk.querySelector('.pax-doc').value.trim();
      const dob = blk.querySelector('.pax-dob').value;
      const sidAttr = blk.getAttribute('data-seat-id');
      return {
        type: blk.getAttribute('data-pax-type') || 'adult',
        hasOwnSeat: blk.getAttribute('data-has-seat') !== '0',
        seatId: sidAttr ? Number(sidAttr) : null,
        firstName: fn,
        lastName: ln,
        fullName: (fn + ' ' + ln).trim(),
        passportNumber: doc,
        dob: dob,
        seatCode: blk.getAttribute('data-seat-code') || ''
      };
    });

    const extras = collectExtrasPayload();
    const res = await window.FlyApi.put('/api/bookings/' + encodeURIComponent(bookingRef) + '/details', {
      passengerData: passengerData,
      contactEmail: document.getElementById('contactEmail').value.trim(),
      contactPhone: document.getElementById('contactPhone').value.trim(),
      nbrLuggages: extras.bagPieces,
      weight: extras.bagKg,
      mealFee: extras.mealFee,
      insurance: extras.insurance,
      promoCode: state.promoCode
    });
    if (res && res.fareBreakdown) {
      renderFareSummary(res.fareBreakdown);
      try {
        const fresh = await window.FlyApi.get('/api/bookings/' + encodeURIComponent(bookingRef));
        state.booking = fresh;
        const badge = document.getElementById('checkoutSeatsBadge');
        if (badge) badge.textContent = `Locked Seats (${fresh.cabin_class || 'Economy'}): ${fresh.seatNumbers || '--'}`;
        const seatResp = await window.FlyApi.get('/api/flights/' + encodeURIComponent(fresh.flightId) + '/seats');
        state.flightSeats = Array.isArray(seatResp && seatResp.seats) ? seatResp.seats : [];
        if (Array.isArray(fresh.passengerData) && showOk) {
          renderPassengerInputs(fresh.passengerData.length, fresh.passengerData);
        }
      } catch (_) {}
    }
    if (showOk) showAlert('Checkout details, infant seat assignment, and pricing updated.', false);
    return res;
  }

  ['extraBaggageSelect', 'mealSelect', 'insuranceCheck'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.addEventListener('change', () => { syncDetailsToServer(false).catch(() => {}); });
  });

  const promoBtn = document.getElementById('btnApplyPromo');
  if (promoBtn) {
    promoBtn.addEventListener('click', async () => {
      const msgEl = document.getElementById('promoStatusMsg');
      const code = document.getElementById('promoCodeInput').value.trim().toUpperCase();
      if (!code) {
        state.promoCode = '';
        msgEl.textContent = '';
        await syncDetailsToServer(false).catch(() => {});
        return;
      }
      try {
        const fb = state.booking.fareBreakdown || {};
        const v = await window.FlyApi.post('/api/promos/validate', {
          code: code,
          baseFare: Number(fb.baseFare || state.booking.total_amount || 0),
          airlineId: state.booking.airlineId
        });
        state.promoCode = v.code || code;
        msgEl.style.color = '#059669';
        msgEl.textContent = v.message || ('Promo applied: -BDT ' + v.discount);
        await syncDetailsToServer(false);
      } catch (err) {
        state.promoCode = '';
        msgEl.style.color = '#dc2626';
        msgEl.textContent = err.message || 'Invalid promo code.';
      }
    });
  }

  if (extendBtn) {
    extendBtn.addEventListener('click', async () => {
      try {
        const res = await window.FlyApi.post('/api/bookings/' + encodeURIComponent(bookingRef) + '/extend-lock', {});
        state.secondsLeft = Number(res.secondsRemaining || state.secondsLeft);
        extendBtn.disabled = true;
        extendBtn.textContent = 'Extension Used';
        showAlert(res.message || 'Seat lock extended by 2 minutes.', false);
      } catch (err) {
        showAlert(err.message || 'Could not extend seat lock.', true);
      }
    });
  }

  const releaseBtn = document.getElementById('btnReleaseHold');
  if (releaseBtn) {
    releaseBtn.addEventListener('click', async () => {
      try {
        await window.FlyApi.post('/api/bookings/cancel', { bookingReference: bookingRef, reason: 'Released during checkout' });
        try { sessionStorage.removeItem('fly_active_booking_ref'); } catch (_) {}
        window.location.href = '/flights/search';
      } catch (err) {
        showAlert(err.message || 'Could not release reservation.', true);
      }
    });
  }

  const sendOtpBtn = document.getElementById('btnSendPaymentOtp');
  const otpInput = document.getElementById('paymentOtpInput');
  const otpNotice = document.getElementById('otpDeliveryNotice');
  const otpHint = document.getElementById('otpExpiryHint');

  if (sendOtpBtn) {
    sendOtpBtn.addEventListener('click', async () => {
      const emailEl = document.getElementById('contactEmail');
      const email = emailEl ? emailEl.value.trim() : '';
      if (!email || !email.includes('@')) {
        showAlert('Please enter a valid Booking Contact Email before requesting your OTP.', true);
        return;
      }
      sendOtpBtn.disabled = true;
      sendOtpBtn.textContent = 'Sending OTP...';
      try {
        await syncDetailsToServer(false).catch(() => {});
        const res = await window.FlyApi.post('/api/bookings/' + encodeURIComponent(bookingRef) + '/payment-otp', { email });
        if (otpNotice) {
          let html = `<strong>${window.FlyApi.escapeHtml(res.message || 'OTP dispatched.')}</strong>`;
          if (res.devOtp) {
            html += `<div style="margin-top:6px;">Dev Sandbox OTP: <strong style="font-family:var(--font-mono);font-size:1rem;">${window.FlyApi.escapeHtml(res.devOtp)}</strong> <span style="font-size:0.78rem;opacity:0.85;">(Set Brevo credentials in <code>.env</code> for live inbox delivery)</span></div>`;
          }
          otpNotice.innerHTML = html;
          otpNotice.className = 'fly-alert ' + (res.deliveryMode === 'SMTP_EMAIL' ? 'fly-alert-success' : 'fly-alert-info');
          otpNotice.classList.remove('is-hidden');
        }
        if (otpHint && res.ttlSeconds) {
          otpHint.textContent = `Valid for ${Math.ceil(Number(res.ttlSeconds) / 60)} min (until ${res.expiresAtLocal || res.expiresAt || 'hold expiry'})`;
        }
        sendOtpBtn.textContent = 'Resend Email OTP';
        if (otpInput) otpInput.focus();
      } catch (err) {
        showAlert(err.message || 'Could not send email OTP.', true);
        sendOtpBtn.textContent = 'Send Email OTP';
      } finally {
        sendOtpBtn.disabled = false;
      }
    });
  }

  if (payBtn) {
    payBtn.addEventListener('click', async () => {
      const paxBlocks = Array.from(document.querySelectorAll('.pax-form-block'));
      for (let i = 0; i < paxBlocks.length; i++) {
        const blk = paxBlocks[i];
        const ptype = blk.getAttribute('data-pax-type') || 'adult';
        const dobVal = blk.querySelector('.pax-dob').value;
        if (!blk.querySelector('.pax-fn').value.trim() || !blk.querySelector('.pax-ln').value.trim()) {
          showAlert(`Please enter First Name and Last Name for Passenger ${i + 1}.`, true);
          return;
        }
        if ((ptype === 'child' || ptype === 'infant') && !dobVal) {
          showAlert(`Please enter Date of Birth for Passenger ${i + 1} (${ptype}) to verify age eligibility.`, true);
          return;
        }
        if (dobVal) {
          const age = computeAgeOnDeparture(dobVal);
          const ok = age !== null && age >= 0 && ((ptype === 'adult' && age >= 12) || (ptype === 'child' && age >= 2 && age <= 11) || (ptype === 'infant' && age < 2));
          if (!ok) {
            showAlert(`Passenger ${i + 1} Date of Birth does not match selected category (${ptype}).`, true);
            return;
          }
        }
      }
      const emailVal = document.getElementById('contactEmail').value.trim();
      if (!emailVal || !emailVal.includes('@') || !emailVal.split('@')[1].includes('.')) {
        showAlert('Please enter a valid Booking Contact Email for your OTP and e-ticket.', true);
        document.getElementById('contactEmail').focus();
        return;
      }

      const method = document.getElementById('paymentMethodSelect').value;
      const scenario = document.getElementById('paymentScenarioSelect').value;
      const otpCode = otpInput ? otpInput.value.trim() : '';
      if (scenario === 'SIMULATE_SUCCESS' && !/^\d{6}$/.test(otpCode)) {
        showAlert('Please click "Send Email OTP" and enter the 6-digit verification code sent to your email.', true);
        if (otpInput) otpInput.focus();
        return;
      }

      payBtn.disabled = true;
      payBtn.textContent = 'Verifying OTP & Authorizing Payment...';
      try {
        await syncDetailsToServer(false);
        const confirmPayload = {
          bookingReference: bookingRef,
          paymentMethod: method,
          scenario: scenario,
          otpCode: otpCode,
          idempotencyKey: state.idempotencyKey
        };
        let res;
        try {
          res = await window.FlyApi.post('/api/bookings/confirm', confirmPayload);
        } catch (errFirst) {
          if (errFirst && errFirst.code === 'FARE_CHANGED' && errFirst.data && errFirst.data.details) {
            const det = errFirst.data.details;
            if (det.fareBreakdown) renderFareSummary(det.fareBreakdown);
            const accept = window.confirm(
              `Booking fare updated from ${formatTaka(det.previousAmount)} to ${formatTaka(det.updatedAmount)} before payment. Proceed with the updated fare?`
            );
            if (!accept) throw errFirst;
            confirmPayload.acceptPriceChange = true;
            confirmPayload.idempotencyKey = 'PAY-' + bookingRef + '-' + Date.now();
            res = await window.FlyApi.post('/api/bookings/confirm', confirmPayload);
          } else {
            throw errFirst;
          }
        }
        try { sessionStorage.removeItem('fly_active_booking_ref'); } catch (_) {}
        const pnr = res.pnrCode || (res.ticket && res.ticket.pnrCode) || bookingRef;
        window.location.href = '/ticket/' + encodeURIComponent(pnr);
      } catch (err) {
        state.idempotencyKey = 'PAY-' + bookingRef + '-' + Date.now();
        showAlert(err.message || 'Payment authorization failed.', true);
        payBtn.disabled = false;
        payBtn.textContent = 'Complete Payment & Issue E-Ticket';
      }
    });
  }

  initCheckout();
})();
