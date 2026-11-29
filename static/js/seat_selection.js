/* ==========================================================================
   FLY — Travellers Selection, Passenger-Seat Assignment & Interactive Fare Engine
   ========================================================================== */
(function () {
  'use strict';

  const root = document.getElementById('seatMapApp');
  if (!root) return;

  const flightId = Number(root.getAttribute('data-flight-id') || '0');
  const params = new URLSearchParams(window.location.search);

  const state = {
    flight: null,
    seats: [],
    fareRules: null,
    adults: Math.max(1, Math.min(9, parseInt(params.get('adults') || params.get('pax') || '1', 10) || 1)),
    children: Math.max(0, Math.min(8, parseInt(params.get('children') || '0', 10) || 0)),
    infants: Math.max(0, Math.min(4, parseInt(params.get('infants') || '0', 10) || 0)),
    seatedInfants: Math.max(0, parseInt(params.get('seatedInfants') || '0', 10) || 0),
    passengers: [],
    activePaxIndex: 0,
    lastClickedSeatId: null,
    lastBreakdown: null,
    cabin: params.get('cabin') || 'Economy',
    tripType: params.get('tripType') || params.get('trip_type') || 'oneway',
    autoAdultsAdded: 0,
    lastKnownFare: null,
    pollTimer: null,
    sse: null
  };

  if (state.infants > state.adults) state.infants = state.adults;
  if (state.seatedInfants > state.infants) state.seatedInfants = state.infants;

  const gridContainer = document.getElementById('cabinGridContainer');
  const holdBtn = document.getElementById('btnHoldSeatsContinue');
  const alertBox = document.getElementById('seatMapAlert');
  const revalidateNotice = document.getElementById('fareRevalidateNotice');

  function esc(s) {
    return window.FlyApi ? window.FlyApi.escapeHtml(s) : String(s || '');
  }

  function formatTaka(val) {
    return '৳' + Math.round(Number(val || 0)).toLocaleString('en-US');
  }

  function getSeatMap() {
    return new Map(state.seats.map(s => [Number(s.id), s]));
  }

  function requiredSeatCount() {
    return state.adults + state.children + state.seatedInfants;
  }

  function totalTravellersCount() {
    return state.adults + state.children + state.infants;
  }

  function getSelectedSeatIds() {
    return state.passengers
      .filter(p => p.hasOwnSeat && p.seatId != null)
      .map(p => Number(p.seatId));
  }

  function showAlert(msg, type) {
    if (!alertBox) return;
    alertBox.textContent = msg;
    alertBox.className = 'fly-alert ' + (type === 'danger' ? 'fly-alert-danger' : (type === 'info' ? 'fly-alert-info' : 'fly-alert-success'));
    alertBox.classList.remove('is-hidden');
  }

  function hideAlert() {
    if (alertBox) alertBox.classList.add('is-hidden');
  }

  function getSeatUpgradeFee(seat) {
    if (seat && seat.seatSelectionFee != null) return Number(seat.seatSelectionFee || 0);
    const cat = String((seat && seat.category) || '').toLowerCase();
    const feeCfg = state.fareRules && state.fareRules.exitRowSeatFeeBDT != null ? Number(state.fareRules.exitRowSeatFeeBDT) : 800;
    return (cat.includes('exit') || cat.includes('legroom')) ? feeCfg : 0;
  }

  function computeAgeYears(dobStr) {
    if (!dobStr) return null;
    const d = new Date(dobStr + 'T00:00:00Z');
    if (isNaN(d.getTime())) return null;
    const depRaw = state.flight && state.flight.dep_datetime ? String(state.flight.dep_datetime).slice(0, 10) : '';
    const ref = depRaw ? new Date(depRaw + 'T00:00:00Z') : new Date();
    if (d > ref || d > new Date()) return -1;
    let age = ref.getUTCFullYear() - d.getUTCFullYear();
    const m = ref.getUTCMonth() - d.getUTCMonth();
    if (m < 0 || (m === 0 && ref.getUTCDate() < d.getUTCDate())) age -= 1;
    return age;
  }

  function validateSlotDob(pax) {
    if (!pax.dob) return { valid: true, msg: '' };
    const age = computeAgeYears(pax.dob);
    if (age === null || age < 0) return { valid: false, msg: 'Invalid or future DOB.' };
    if (pax.type === 'adult' && age < 12) return { valid: false, msg: `Age ${age}: Adult must be 12+ yrs.` };
    if (pax.type === 'child' && (age < 2 || age > 11)) return { valid: false, msg: `Age ${age}: Child must be 2–11 yrs.` };
    if (pax.type === 'infant' && age >= 2) return { valid: false, msg: `Age ${age}: Infant must be under 2 yrs.` };
    return { valid: true, msg: `Age ${age} yrs (Valid)` };
  }

  function syncPassengersStructure(preserveOld) {
    const oldAdults = (preserveOld ? state.passengers.filter(p => p.type === 'adult') : []);
    const oldChildren = (preserveOld ? state.passengers.filter(p => p.type === 'child') : []);
    const oldInfants = (preserveOld ? state.passengers.filter(p => p.type === 'infant') : []);

    const next = [];
    for (let a = 0; a < state.adults; a++) {
      const prev = oldAdults[a] || {};
      next.push({
        passengerIndex: next.length + 1,
        type: 'adult',
        label: `Adult ${a + 1}`,
        hasOwnSeat: true,
        seatId: prev.seatId != null ? Number(prev.seatId) : null,
        dob: prev.dob || ''
      });
    }
    for (let c = 0; c < state.children; c++) {
      const prev = oldChildren[c] || {};
      next.push({
        passengerIndex: next.length + 1,
        type: 'child',
        label: `Child ${c + 1}`,
        hasOwnSeat: true,
        seatId: prev.seatId != null ? Number(prev.seatId) : null,
        dob: prev.dob || ''
      });
    }
    for (let i = 0; i < state.infants; i++) {
      const prev = oldInfants[i] || {};
      const wantsSeat = i < state.seatedInfants;
      next.push({
        passengerIndex: next.length + 1,
        type: 'infant',
        label: `Infant ${i + 1}`,
        hasOwnSeat: wantsSeat,
        seatId: (wantsSeat && prev.seatId != null) ? Number(prev.seatId) : null,
        dob: prev.dob || ''
      });
    }

    // De-duplicate any conflicting seatId
    const used = new Set();
    next.forEach(p => {
      if (!p.hasOwnSeat || p.seatId == null) {
        p.seatId = null;
        return;
      }
      if (used.has(p.seatId)) {
        p.seatId = null;
      } else {
        used.add(p.seatId);
      }
    });

    state.passengers = next;
    if (state.activePaxIndex >= state.passengers.length || !state.passengers[state.activePaxIndex].hasOwnSeat) {
      const firstUnassigned = state.passengers.findIndex(p => p.hasOwnSeat && p.seatId == null);
      const firstSeated = state.passengers.findIndex(p => p.hasOwnSeat);
      state.activePaxIndex = firstUnassigned >= 0 ? firstUnassigned : (firstSeated >= 0 ? firstSeated : 0);
    }
  }

  function applyBackendRulesUI(rules) {
    if (!rules) return;
    state.fareRules = rules;
    const aBadge = document.getElementById('rateAdultsBadge');
    const cBadge = document.getElementById('rateChildrenBadge');
    const iBadge = document.getElementById('rateInfantsBadge');
    if (aBadge && rules.adult) aBadge.textContent = `${rules.adult.ratePct}% of base fare`;
    if (cBadge && rules.child) cBadge.textContent = `${rules.child.ratePct}% of base fare`;
    if (iBadge && rules.infant) {
      iBadge.textContent = `${rules.infant.seatedRatePct}% if seated / ${rules.infant.lapRatePct}% lap`;
    }
  }

  function updateTravellersUI() {
    document.getElementById('valAdults').textContent = String(state.adults);
    document.getElementById('valChildren').textContent = String(state.children);
    document.getElementById('valInfants').textContent = String(state.infants);
    const valSi = document.getElementById('valSeatedInfants');
    if (valSi) valSi.textContent = String(state.seatedInfants);
    const siRow = document.getElementById('seatedInfantsRow');
    if (siRow) siRow.classList.toggle('is-hidden', state.infants === 0);

    const tot = totalTravellersCount();
    const totBadge = document.getElementById('valTotalTravellers');
    if (totBadge) totBadge.textContent = `${tot} Traveller${tot > 1 ? 's' : ''}`;
    document.getElementById('seatsRequiredLabel').textContent = String(requiredSeatCount());

    const parts = [`${state.adults} Adult${state.adults > 1 ? 's' : ''}`];
    if (state.children > 0) parts.push(`${state.children} Child${state.children > 1 ? 'ren' : ''}`);
    if (state.infants > 0) {
      const lap = state.infants - state.seatedInfants;
      if (state.seatedInfants > 0 && lap > 0) {
        parts.push(`${state.seatedInfants} Seated Infant, ${lap} Lap Infant`);
      } else if (state.seatedInfants > 0) {
        parts.push(`${state.seatedInfants} Infant (Seated)`);
      } else {
        parts.push(`${state.infants} Infant${state.infants > 1 ? 's' : ''} (Lap)`);
      }
    }
    const sumEl = document.getElementById('farePaxSummary');
    if (sumEl) sumEl.textContent = parts.join(', ');
  }

  function adjustTravellers(kind, delta) {
    hideAlert();
    let a = state.adults;
    let c = state.children;
    let i = state.infants;
    let si = state.seatedInfants;

    if (kind === 'adults') a += delta;
    if (kind === 'children') c += delta;
    if (kind === 'infants') i += delta;
    if (kind === 'seatedInfants') si += delta;

    if (a < 1) {
      showAlert('Minimum 1 Adult (12+ years) is required per booking.', 'info');
      return;
    }
    if (a > 9 || c < 0 || c > 8 || i < 0 || i > 4) return;
    if (si < 0) si = 0;
    if (si > i) si = i;
    if (a + c + i > 9) {
      showAlert('Maximum 9 travellers permitted per reservation.', 'info');
      return;
    }
    const allowExceed = Boolean(state.fareRules && state.fareRules.allowInfantsExceedAdults);
    if (!allowExceed && i > a) {
      if (kind === 'adults' && delta < 0) {
        i = a;
        if (si > i) si = i;
      } else {
        showAlert('Airline Policy: Infants cannot exceed accompanying Adults unless permitted.', 'info');
        return;
      }
    }

    state.adults = a;
    state.children = c;
    state.infants = i;
    state.seatedInfants = si;
    state.autoAdultsAdded = 0;

    syncPassengersStructure(true);
    updateTravellersUI();
    renderSeatGrid();
    updateSelectionSummary(true);
  }

  function renderPassengerAssignmentSlots(fb) {
    const box = document.getElementById('passengerAssignmentList');
    if (!box) return;
    const seatMap = getSeatMap();
    const pfMap = new Map(((fb && fb.passengerFares) || []).map(pf => [Number(pf.passengerIndex), pf]));
    const rules = state.fareRules || {
      adult: { ageRange: '12+ years', ratePct: 100 },
      child: { ageRange: '2–11 years', ratePct: 75 },
      infant: { ageRange: 'Under 2 years', seatedRatePct: 50, lapRatePct: 10 }
    };

    box.innerHTML = state.passengers.map((p, idx) => {
      const pf = pfMap.get(p.passengerIndex);
      const seat = p.seatId != null ? seatMap.get(Number(p.seatId)) : null;
      const isActive = idx === state.activePaxIndex;
      const ratePct = pf ? pf.fareRatePct : (
        p.type === 'adult' ? rules.adult.ratePct :
        (p.type === 'child' ? rules.child.ratePct : (p.hasOwnSeat ? rules.infant.seatedRatePct : rules.infant.lapRatePct))
      );
      const seatBadge = !p.hasOwnSeat
        ? `<span class="fly-badge">Lap Infant – No Separate Seat</span>`
        : (seat
          ? `<span class="fly-badge fly-badge-success">${esc(seat.code)} &bull; ${esc(seat.seatClass || String(seat.type).toUpperCase())}</span>`
          : `<span class="fly-badge fly-badge-warning">Unassigned</span>`);

      const ticketAmt = pf ? Number(pf.ticketFare || 0) : 0;
      const lapAmt = pf ? Number(pf.lapFee || 0) : 0;
      const finalStr = pf
        ? formatTaka(pf.finalFare)
        : (p.hasOwnSeat && !seat ? '৳0 (Select Seat)' : '--');

      const baseStr = pf ? formatTaka(pf.baseFare) : (seat ? formatTaka(seat.baseFare) : '৳0');
      const dobCheck = validateSlotDob(p);
      const infantOptHtml = p.type === 'infant' ? `
        <div style="display:flex;align-items:center;gap:6px;margin-top:6px;flex-wrap:wrap;">
          <label style="font-size:0.72rem;color:var(--text-muted);font-weight:600;">Travel Option:</label>
          <select class="fly-select pax-infant-mode" data-pax-idx="${idx}" aria-label="Infant travel option" style="padding:3px 8px;font-size:0.74rem;height:28px;width:auto;">
            <option value="lap" ${!p.hasOwnSeat ? 'selected' : ''}>B. Lap Infant (10% Lap Fee • No Separate Seat)</option>
            <option value="seated" ${p.hasOwnSeat ? 'selected' : ''}>A. Separate Seat (50% Fare • Lap Fee ৳0)</option>
          </select>
        </div>` : '';

      const rateDetailLine = p.type === 'infant'
        ? (p.hasOwnSeat
          ? `Base: ${baseStr} &bull; Infant Fare: <strong>${ratePct}%</strong> (${formatTaka(ticketAmt)}) &bull; Lap Fee: <strong>৳0</strong>${pf && pf.seatSelectionFee > 0 ? ` &bull; Seat Fee: ${formatTaka(pf.seatSelectionFee)}` : ''}`
          : `Base: ${baseStr} &bull; Ticket Fare: <strong>৳0</strong> &bull; Lap Fee (${ratePct}%): <strong>${formatTaka(lapAmt)}</strong>`)
        : `Base: ${baseStr} &bull; Rate: <strong>${ratePct}%</strong>${pf && pf.seatSelectionFee > 0 ? ` &bull; Seat Fee: ${formatTaka(pf.seatSelectionFee)}` : ''}`;

      return `
        <div class="pax-assign-card" data-slot-idx="${idx}" style="padding:9px 10px;border-radius:8px;border:1px solid ${isActive ? 'var(--accent-primary)' : 'var(--border-subtle)'};background:var(--bg-primary, #fff);font-size:0.8rem;">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;">
            <div>
              <strong>Passenger ${p.passengerIndex} – ${esc(p.type.charAt(0).toUpperCase() + p.type.slice(1))}</strong>
              <span style="color:var(--text-muted);font-size:0.72rem;">(${esc(pf ? pf.ageRange : (p.type === 'adult' ? '12+ yrs' : (p.type === 'child' ? '2–11 yrs' : '<2 yrs')))})</span>
            </div>
            <div style="display:flex;align-items:center;gap:6px;">
              ${seatBadge}
              ${p.hasOwnSeat ? `<button type="button" class="fly-btn ${isActive ? 'fly-btn-primary' : 'fly-btn-outline'} btn-focus-pax" data-pax-idx="${idx}" style="padding:2px 8px;font-size:0.72rem;">${seat ? (isActive ? 'Assigning' : 'Change') : (isActive ? 'Selecting...' : 'Assign')}</button>` : ''}
            </div>
          </div>
          ${infantOptHtml}
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-top:5px;color:var(--text-muted);font-size:0.74rem;flex-wrap:wrap;">
            <span>${rateDetailLine}</span>
            <strong style="color:var(--accent-primary);">Amount: ${finalStr}</strong>
          </div>
          <div style="display:flex;align-items:center;gap:6px;margin-top:6px;">
            <label style="font-size:0.72rem;color:var(--text-muted);">DOB Check:</label>
            <input type="date" class="fly-input pax-slot-dob" data-pax-idx="${idx}" value="${esc(p.dob || '')}" style="padding:2px 6px;font-size:0.74rem;height:26px;max-width:140px;">
            ${p.dob ? `<span style="font-size:0.71rem;color:${dobCheck.valid ? '#059669' : '#dc2626'};">${esc(dobCheck.msg)}</span>` : ''}
          </div>
        </div>`;
    }).join('');

    box.querySelectorAll('.pax-infant-mode').forEach(sel => {
      sel.addEventListener('change', () => {
        const idx = Number(sel.getAttribute('data-pax-idx'));
        const pax = state.passengers[idx];
        if (!pax || pax.type !== 'infant') return;
        const wantsSeat = (sel.value === 'seated');
        pax.hasOwnSeat = wantsSeat;
        if (!wantsSeat) {
          pax.seatId = null;
        } else {
          state.activePaxIndex = idx;
        }
        // Re-order infants so seatedInfants count stays consistent while preserving this slot's choice
        const infants = state.passengers.filter(x => x.type === 'infant');
        const seatedList = infants.filter(x => x.hasOwnSeat);
        const lapList = infants.filter(x => !x.hasOwnSeat);
        const orderedInfants = seatedList.concat(lapList);
        state.seatedInfants = seatedList.length;
        state.passengers = state.passengers
          .filter(x => x.type !== 'infant')
          .concat(orderedInfants)
          .map((x, nIdx) => Object.assign({}, x, { passengerIndex: nIdx + 1 }));
        if (wantsSeat) {
          const newIdx = state.passengers.findIndex(x => x.type === 'infant' && x.hasOwnSeat && x.seatId == null);
          if (newIdx >= 0) state.activePaxIndex = newIdx;
        }
        updateTravellersUI();
        renderSeatGrid();
        updateSelectionSummary(true);
      });
    });

    box.querySelectorAll('.btn-focus-pax').forEach(btn => {
      btn.addEventListener('click', () => {
        state.activePaxIndex = Number(btn.getAttribute('data-pax-idx'));
        renderPassengerAssignmentSlots(state.lastBreakdown);
      });
    });

    box.querySelectorAll('.pax-slot-dob').forEach(inp => {
      inp.addEventListener('change', () => {
        const idx = Number(inp.getAttribute('data-pax-idx'));
        const pax = state.passengers[idx];
        if (!pax) return;
        pax.dob = inp.value;
        const chk = validateSlotDob(pax);
        if (!chk.valid) {
          showAlert(`Passenger ${pax.passengerIndex} (${pax.label}): ${chk.msg}`, 'danger');
        } else {
          hideAlert();
        }
        renderPassengerAssignmentSlots(state.lastBreakdown);
      });
    });
  }

  function renderSelectedSeatInspector(fb) {
    const card = document.getElementById('selectedSeatInspector');
    if (!card) return;
    const seatMap = getSeatMap();
    let targetSeat = state.lastClickedSeatId ? seatMap.get(Number(state.lastClickedSeatId)) : null;
    if (!targetSeat || !getSelectedSeatIds().includes(Number(targetSeat.id))) {
      const firstId = getSelectedSeatIds()[0];
      targetSeat = firstId != null ? seatMap.get(firstId) : null;
    }
    if (!targetSeat) {
      card.classList.add('is-hidden');
      return;
    }

    const assignedPax = state.passengers.find(p => p.hasOwnSeat && Number(p.seatId) === Number(targetSeat.id));
    const pf = (fb && Array.isArray(fb.passengerFares))
      ? fb.passengerFares.find(x => Number(x.seatId) === Number(targetSeat.id))
      : null;

    const baseFare = pf ? pf.baseFare : Number(targetSeat.baseFare || 0);
    const ratePct = pf ? pf.fareRatePct : (assignedPax && assignedPax.type === 'child' ? 75 : (assignedPax && assignedPax.type === 'infant' ? 50 : 100));
    const ticketFare = pf ? pf.ticketFare : Math.round((baseFare * ratePct) / 100);
    const seatFee = pf ? pf.seatSelectionFee : getSeatUpgradeFee(targetSeat);
    const totalLine = pf ? pf.finalFare : (ticketFare + seatFee);

    document.getElementById('inspSeatCode').textContent = `${targetSeat.code} (${targetSeat.category})`;
    const avEl = document.getElementById('inspSeatAvail');
    avEl.textContent = targetSeat.isHeldByMe ? 'Held by You' : (targetSeat.status === 'AVAILABLE' ? 'Available' : targetSeat.status);
    avEl.className = 'fly-badge ' + (targetSeat.status === 'AVAILABLE' || targetSeat.isHeldByMe ? 'fly-badge-success' : 'fly-badge-danger');

    document.getElementById('inspSeatClass').textContent = (pf && pf.seatClass) || targetSeat.seatClass || String(targetSeat.type || 'economy').toUpperCase();
    document.getElementById('inspBaseFare').textContent = formatTaka(baseFare);
    document.getElementById('inspPaxType').textContent = assignedPax ? `${assignedPax.label} (${assignedPax.type})` : 'Passenger';
    document.getElementById('inspRatePct').textContent = `${ratePct}%`;
    document.getElementById('inspTicketFare').textContent = formatTaka(ticketFare);
    const lapEl = document.getElementById('inspLapFee');
    if (lapEl) lapEl.textContent = formatTaka(pf ? (pf.lapFee || 0) : 0);
    document.getElementById('inspSeatFee').textContent = formatTaka(seatFee);
    document.getElementById('inspSeatTotal').textContent = formatTaka(totalLine);

    card.classList.remove('is-hidden');
  }

  async function loadFlightDetails() {
    try {
      const f = await window.FlyApi.get('/api/flights/' + flightId);
      state.flight = f;
      document.getElementById('seatFlightAirline').textContent = (f.airlineName || 'FLY Airline') + ' • ' + (f.flightNumber || ('FL-' + f.id));
      document.getElementById('seatFlightRoute').textContent = `${f.depCity || f.depIATA} (${f.depIATA}) ➔ ${f.arrCity || f.arrIATA} (${f.arrIATA})`;
      document.getElementById('seatFlightMeta').textContent = `${f.dep_datetime || ''} • ${f.aircraft || 'Jet'} • Baggage: ${f.baggageAllowance || '23kg Checked'}`;
      document.getElementById('seatAvailableBadge').textContent = `${f.availableSeats != null ? f.availableSeats : '--'} Seats Open`;
    } catch (err) {
      showAlert(err.message || 'Could not load flight details.', 'danger');
    }
  }

  async function loadSeats() {
    try {
      const data = await window.FlyApi.get('/api/flights/' + flightId + '/seats');
      if (data.fareRules) applyBackendRulesUI(data.fareRules);
      applySeatsSnapshot(data.seats || []);
    } catch (err) {
      showAlert(err.message || 'Unable to fetch seat map.', 'danger');
    }
  }

  function applySeatsSnapshot(seats) {
    state.seats = seats;
    const availMap = new Map(seats.map(s => [Number(s.id), s]));
    let lostSeats = [];
    state.passengers.forEach(p => {
      if (p.seatId != null) {
        const s = availMap.get(Number(p.seatId));
        if (!s || (s.status !== 'AVAILABLE' && !s.isHeldByMe)) {
          lostSeats.push(s ? s.code : ('#' + p.seatId));
          p.seatId = null;
        }
      }
    });
    if (lostSeats.length) {
      showAlert(`Seat ${lostSeats.join(', ')} became unavailable and was released from your selection. Fare recalculated.`, 'danger');
    }

    const openCount = seats.filter(s => s.status === 'AVAILABLE').length;
    const openBadge = document.getElementById('seatAvailableBadge');
    if (openBadge) openBadge.textContent = `${openCount} Seats Open`;
    renderSeatGrid();
    updateSelectionSummary(lostSeats.length > 0);
  }

  function renderSeatGrid() {
    if (!state.seats.length) {
      gridContainer.innerHTML = '<div style="padding:28px;text-align:center;color:var(--text-muted);">No seats configured for this aircraft.</div>';
      return;
    }

    const selectedSet = new Set(getSelectedSeatIds());
    const rowsMap = new Map();
    state.seats.forEach(s => {
      const rNum = Number(s.row || 1);
      if (!rowsMap.has(rNum)) rowsMap.set(rNum, { row: rNum, type: s.type || 'economy', seats: {} });
      rowsMap.get(rNum).seats[String(s.column || '').toUpperCase()] = s;
    });

    const sortedRows = Array.from(rowsMap.values()).sort((a, b) => a.row - b.row);
    const leftCols = ['A', 'B', 'C'];
    const rightCols = ['D', 'E', 'F'];

    let html = '';
    let lastCabin = '';
    sortedRows.forEach(rowObj => {
      const cabinLabel = String(rowObj.type || 'economy').toUpperCase();
      if (cabinLabel !== lastCabin) {
        lastCabin = cabinLabel;
        const sampleSeat = Object.values(rowObj.seats)[0];
        const cabinFareNote = sampleSeat && sampleSeat.baseFare ? ` • Base ${formatTaka(sampleSeat.baseFare)}` : '';
        html += `<div class="cabin-section-title">${esc(cabinLabel)} CABIN${esc(cabinFareNote)}</div>`;
      }

      const renderCol = col => {
        const s = rowObj.seats[col];
        if (!s) return '<span></span>';
        const isSel = selectedSet.has(Number(s.id));
        const isExtra = getSeatUpgradeFee(s) > 0;
        const disabled = (s.status === 'BOOKED') || (s.status === 'LOCKED' && !s.isHeldByMe);
        let cls = 'seat-cell';
        if (isSel) cls += ' is-selected';
        else if (s.status === 'BOOKED') cls += ' is-booked';
        else if (s.status === 'LOCKED') cls += s.isHeldByMe ? ' is-locked-mine' : ' is-locked';

        const title = `${s.code} • ${s.seatClass || cabinLabel} • Base ${formatTaka(s.baseFare || 0)}${isExtra ? ' (+Seat Fee)' : ''} • ${s.status}`;
        return `<button type="button" class="${cls}" data-seat-id="${s.id}" data-extra="${isExtra ? '1' : '0'}" title="${esc(title)}" aria-label="${esc(title)}" ${disabled ? 'disabled' : ''}>
          <span>${esc(s.code)}</span>
          ${isExtra ? '<span style="font-size:0.6rem;opacity:0.85;">XL</span>' : ''}
        </button>`;
      };

      html += `
        <div class="seat-row-grid">
          ${leftCols.map(renderCol).join('')}
          <div class="seat-row-num">${rowObj.row}</div>
          ${rightCols.map(renderCol).join('')}
        </div>`;
    });

    gridContainer.innerHTML = html;
    gridContainer.querySelectorAll('.seat-cell:not([disabled])').forEach(btn => {
      btn.addEventListener('click', () => toggleSeat(Number(btn.getAttribute('data-seat-id'))));
    });
  }

  function toggleSeat(seatId) {
    hideAlert();
    const existingOwnerIdx = state.passengers.findIndex(p => p.hasOwnSeat && Number(p.seatId) === Number(seatId));

    if (existingOwnerIdx >= 0) {
      // Deselect seat from passenger
      state.passengers[existingOwnerIdx].seatId = null;
      state.activePaxIndex = existingOwnerIdx;
      if (state.autoAdultsAdded > 0 && state.adults > 1 && requiredSeatCount() > getSelectedSeatIds().length && state.adults > state.infants) {
        state.adults -= 1;
        state.autoAdultsAdded -= 1;
        syncPassengersStructure(true);
        updateTravellersUI();
      }
      if (state.lastClickedSeatId === seatId) state.lastClickedSeatId = null;
    } else {
      state.lastClickedSeatId = seatId;
      let targetIdx = -1;
      const cur = state.passengers[state.activePaxIndex];
      if (cur && cur.hasOwnSeat && cur.seatId == null) {
        targetIdx = state.activePaxIndex;
      } else {
        targetIdx = state.passengers.findIndex(p => p.hasOwnSeat && p.seatId == null);
      }

      if (targetIdx < 0) {
        // If active passenger already has a seat and caller clicked another seat -> replace active passenger's seat or add adult if capped?
        if (cur && cur.hasOwnSeat && requiredSeatCount() === 1) {
          // Single-passenger flow: allow direct swap when clicking another seat OR add if holding Ctrl
          cur.seatId = seatId;
          targetIdx = state.activePaxIndex;
        } else if (cur && cur.hasOwnSeat && getSelectedSeatIds().length >= requiredSeatCount()) {
          // Incrementally add adult up to 9 max (preserving seamless multi-seat clicking UX)
          if (totalTravellersCount() + 1 > 9) {
            showAlert('All required passenger seats assigned (max 9 travellers). Click "Change" on a passenger to swap a seat.', 'info');
            return;
          }
          state.adults += 1;
          state.autoAdultsAdded += 1;
          syncPassengersStructure(true);
          updateTravellersUI();
          targetIdx = state.passengers.findIndex(p => p.hasOwnSeat && p.seatId == null);
          if (targetIdx >= 0) state.passengers[targetIdx].seatId = seatId;
        }
      } else {
        state.passengers[targetIdx].seatId = seatId;
      }

      // Advance focus to next unassigned seated passenger
      const nextUnassigned = state.passengers.findIndex(p => p.hasOwnSeat && p.seatId == null);
      if (nextUnassigned >= 0) state.activePaxIndex = nextUnassigned;
    }

    renderSeatGrid();
    updateSelectionSummary(false);
  }

  async function updateSelectionSummary(paxChanged) {
    const reqSeats = requiredSeatCount();
    const selIds = getSelectedSeatIds();
    const hint = document.getElementById('seatTargetHint');
    if (hint) hint.textContent = `Selected ${selIds.length} of ${reqSeats} required seat(s)`;

    const seatMap = getSeatMap();
    const chosen = selIds.map(id => seatMap.get(Number(id))).filter(Boolean);
    const listEl = document.getElementById('selectedSeatsList');
    if (listEl) {
      listEl.innerHTML = chosen.length
        ? chosen.map(s => `<span class="fly-badge">${esc(s.code)} &bull; ${esc(s.seatClass || String(s.type || 'economy').toUpperCase())} &bull; Base ${formatTaka(s.baseFare || 0)}</span>`).join('')
        : '<span style="color: var(--text-muted); font-size: 0.82rem;">No seats selected yet</span>';
    }

    const upgradeFee = chosen.reduce((sum, s) => sum + getSeatUpgradeFee(s), 0);
    holdBtn.disabled = chosen.length !== reqSeats;
    holdBtn.textContent = chosen.length === reqSeats
      ? `Lock ${chosen.length} Seat${chosen.length > 1 ? 's' : ''} & Continue`
      : `Select ${reqSeats - chosen.length} More Seat${(reqSeats - chosen.length) > 1 ? 's' : ''}`;

    const awaitingEl = document.getElementById('fareAwaitingSeatNotice');
    const breakdownEl = document.getElementById('fareBreakdownRows');

    if (!chosen.length) {
      state.lastKnownFare = null;
      state.lastBreakdown = null;
      renderPassengerAssignmentSlots(null);
      renderSelectedSeatInspector(null);
      if (awaitingEl) awaitingEl.classList.remove('is-hidden');
      if (breakdownEl) breakdownEl.classList.add('is-hidden');
      if (revalidateNotice) revalidateNotice.classList.add('is-hidden');
      return;
    }

    if (awaitingEl) awaitingEl.classList.add('is-hidden');
    if (breakdownEl) breakdownEl.classList.remove('is-hidden');

    try {
      const fb = await window.FlyApi.post('/api/flights/fare-breakdown', {
        flightId: flightId,
        seatIds: chosen.map(s => s.id),
        adults: state.adults,
        children: state.children,
        infants: state.infants,
        seatedInfants: state.seatedInfants,
        passengerAssignments: state.passengers.map(p => ({
          passengerIndex: p.passengerIndex,
          type: p.type,
          label: p.label,
          hasOwnSeat: p.hasOwnSeat,
          seatId: p.seatId
        }))
      });
      state.lastBreakdown = fb;
      if (fb.fareRules) applyBackendRulesUI(fb.fareRules);
      if (fb.cabinClass) state.cabin = fb.cabinClass;
      const tierEl = document.getElementById('fareSeatTierLabel');
      if (tierEl) tierEl.textContent = fb.cabinClass || state.cabin || 'Economy';

      renderPassengerAssignmentSlots(fb);
      renderSelectedSeatInspector(fb);

      const tbody = document.getElementById('fareSummaryTableBody');
      if (tbody && Array.isArray(fb.passengerFares)) {
        tbody.innerHTML = fb.passengerFares.map(pf => {
          const isLap = (pf.passengerType === 'infant' && !pf.hasOwnSeat);
          const seatCell = isLap ? 'Not Assigned' : `${esc(pf.seatCode)} (${esc(pf.seatClass)})`;
          const ticketStr = isLap ? '৳0' : `${formatTaka(pf.ticketFare)} (${pf.fareRatePct}%)`;
          const lapStr = isLap ? `${formatTaka(pf.lapFee)} (${pf.lapFeePct || 10}%)` : '৳0';
          return `
          <tr style="border-bottom:1px solid var(--border-subtle);">
            <td style="padding:5px 3px;"><strong>${esc(pf.label)}</strong></td>
            <td style="padding:5px 3px;">${esc(pf.travelType || (isLap ? 'Lap Infant' : 'Seat'))}</td>
            <td style="padding:5px 3px;">${seatCell}</td>
            <td style="padding:5px 3px;text-align:right;">${ticketStr}</td>
            <td style="padding:5px 3px;text-align:right;">${lapStr}</td>
            <td style="padding:5px 3px;text-align:right;font-weight:700;">${formatTaka(pf.finalFare)}</td>
          </tr>`;
        }).join('');
      }

      const newTotal = Number(fb.totalPayable || 0);
      if (paxChanged && state.lastKnownFare !== null && newTotal !== state.lastKnownFare && revalidateNotice) {
        revalidateNotice.textContent = `Fare recalculated for ${document.getElementById('farePaxSummary').textContent}: ${formatTaka(newTotal)}`;
        revalidateNotice.classList.remove('is-hidden');
      }
      state.lastKnownFare = newTotal;

      document.getElementById('fareAdultTotalVal').textContent = formatTaka(fb.adultTotal || 0);
      document.getElementById('fareChildTotalVal').textContent = formatTaka(fb.childTotal || 0);
      document.getElementById('fareChildTotalRow').classList.toggle('is-hidden', Number(fb.childTotal || 0) <= 0 && state.children === 0);
      const seatInfEl = document.getElementById('fareInfantSeatTotalVal');
      const seatInfRow = document.getElementById('fareInfantSeatTotalRow');
      if (seatInfEl) seatInfEl.textContent = formatTaka(fb.infantSeatTotal || 0);
      if (seatInfRow) seatInfRow.classList.toggle('is-hidden', Number(fb.infantSeatTotal || 0) <= 0 && state.seatedInfants === 0);
      const lapFeeEl = document.getElementById('fareLapFeeTotalVal');
      const lapFeeRow = document.getElementById('fareLapFeeTotalRow');
      if (lapFeeEl) lapFeeEl.textContent = formatTaka(fb.lapFeeTotal || 0);
      if (lapFeeRow) lapFeeRow.classList.toggle('is-hidden', Number(fb.lapFeeTotal || 0) <= 0 && (state.infants - state.seatedInfants) <= 0);
      document.getElementById('fareInfantTotalVal').textContent = formatTaka(fb.infantTotal || 0);
      document.getElementById('fareBaseVal').textContent = formatTaka(fb.baseFare || 0);
      document.getElementById('fareSeatFeeVal').textContent = formatTaka(fb.seatSelectionFees != null ? fb.seatSelectionFees : (fb.seatUpgradeFee != null ? fb.seatUpgradeFee : upgradeFee));
      document.getElementById('fareTaxVal').textContent = formatTaka(fb.taxesAndCharges != null ? fb.taxesAndCharges : ((fb.taxes || 0) + (fb.airlineCharges || 0) + (fb.serviceCharges || 0)));
      document.getElementById('fareTotalVal').textContent = formatTaka(newTotal);
    } catch (_) {}
  }

  async function holdSelectedSeats() {
    hideAlert();
    for (let i = 0; i < state.passengers.length; i++) {
      const chk = validateSlotDob(state.passengers[i]);
      if (!chk.valid) {
        showAlert(`Passenger ${state.passengers[i].passengerIndex} (${state.passengers[i].label}): ${chk.msg}`, 'danger');
        return;
      }
    }

    if (!window.FlyApi.getToken()) {
      try {
        sessionStorage.setItem('fly_pending_booking_' + flightId, JSON.stringify({
          seats: getSelectedSeatIds(),
          adults: state.adults,
          children: state.children,
          infants: state.infants,
          seatedInfants: state.seatedInfants,
          passengers: state.passengers,
          cabin: state.cabin
        }));
      } catch (_) {}
      window.location.href = '/login?next=' + encodeURIComponent(window.location.pathname + window.location.search);
      return;
    }

    const seatMap = getSeatMap();
    const selIds = getSelectedSeatIds();
    const passengerAssignments = state.passengers.map(p => {
      const s = p.seatId != null ? seatMap.get(Number(p.seatId)) : null;
      return {
        passengerIndex: p.passengerIndex,
        type: p.type,
        label: p.label,
        hasOwnSeat: p.hasOwnSeat,
        seatId: p.hasOwnSeat ? p.seatId : null,
        seatCode: p.hasOwnSeat ? (s ? s.code : '') : 'Lap (Shared Adult Seat)',
        dob: p.dob || ''
      };
    });

    holdBtn.disabled = true;
    holdBtn.textContent = 'Locking seats atomically...';
    try {
      const res = await window.FlyApi.post('/api/bookings/hold', {
        flightId: flightId,
        seatIds: selIds,
        adults: state.adults,
        children: state.children,
        infants: state.infants,
        seatedInfants: state.seatedInfants,
        passengerAssignments: passengerAssignments,
        cabinClass: state.cabin,
        tripType: state.tripType,
        nbrLuggages: requiredSeatCount()
      });
      try {
        sessionStorage.setItem('fly_active_booking_ref', res.bookingReference);
      } catch (_) {}
      window.location.href = '/checkout?ref=' + encodeURIComponent(res.bookingReference);
    } catch (err) {
      showAlert(err.message || 'Seat lock failed. Another traveler may have reserved this seat.', 'danger');
      await loadSeats();
      holdBtn.disabled = getSelectedSeatIds().length !== requiredSeatCount();
    }
  }

  function startRealtimeSync() {
    if (typeof EventSource !== 'undefined') {
      try {
        state.sse = new EventSource('/api/flights/' + flightId + '/seats/stream');
        state.sse.onmessage = function (ev) {
          try {
            const payload = JSON.parse(ev.data);
            if (Array.isArray(payload.seats)) applySeatsSnapshot(payload.seats);
          } catch (_) {}
        };
      } catch (_) {}
    }
    state.pollTimer = setInterval(loadSeats, 5000);
  }

  document.getElementById('btnMinusAdults').addEventListener('click', () => adjustTravellers('adults', -1));
  document.getElementById('btnPlusAdults').addEventListener('click', () => adjustTravellers('adults', 1));
  document.getElementById('btnMinusChildren').addEventListener('click', () => adjustTravellers('children', -1));
  document.getElementById('btnPlusChildren').addEventListener('click', () => adjustTravellers('children', 1));
  document.getElementById('btnMinusInfants').addEventListener('click', () => adjustTravellers('infants', -1));
  document.getElementById('btnPlusInfants').addEventListener('click', () => adjustTravellers('infants', 1));
  const btnMinusSi = document.getElementById('btnMinusSeatedInfants');
  const btnPlusSi = document.getElementById('btnPlusSeatedInfants');
  if (btnMinusSi) btnMinusSi.addEventListener('click', () => adjustTravellers('seatedInfants', -1));
  if (btnPlusSi) btnPlusSi.addEventListener('click', () => adjustTravellers('seatedInfants', 1));

  if (holdBtn) {
    holdBtn.addEventListener('click', holdSelectedSeats);
  }

  try {
    const saved = sessionStorage.getItem('fly_pending_booking_' + flightId);
    if (saved) {
      const obj = JSON.parse(saved);
      if (obj.adults) state.adults = obj.adults;
      if (obj.children != null) state.children = obj.children;
      if (obj.infants != null) state.infants = obj.infants;
      if (obj.seatedInfants != null) state.seatedInfants = obj.seatedInfants;
      if (Array.isArray(obj.passengers) && obj.passengers.length) state.passengers = obj.passengers;
      if (obj.cabin) state.cabin = obj.cabin;
      sessionStorage.removeItem('fly_pending_booking_' + flightId);
    }
  } catch (_) {}

  syncPassengersStructure(state.passengers.length > 0);
  updateTravellersUI();
  renderPassengerAssignmentSlots(null);
  loadFlightDetails();
  loadSeats();
  startRealtimeSync();
})();
