/* ==========================================================================
   FLY — Authorized Staff Mobile Camera QR Scanner & Manual Check-In Portal
   ========================================================================== */
(function () {
  'use strict';

  const root = document.getElementById('staffScannerApp');
  if (!root) return;

  const authAlert = document.getElementById('scannerAuthAlert');
  const secNotice = document.getElementById('scannerSecurityNotice');
  const workspace = document.getElementById('scannerWorkspace');
  const video = document.getElementById('scannerVideo');
  const canvas = document.getElementById('scannerCanvas');
  const placeholder = document.getElementById('scannerPlaceholder');
  const camBadge = document.getElementById('cameraStatusBadge');
  const camErr = document.getElementById('cameraErrorMsg');
  const btnStart = document.getElementById('btnStartCamera');
  const btnStop = document.getElementById('btnStopCamera');
  const lookupForm = document.getElementById('manualLookupForm');
  const lookupInput = document.getElementById('manualLookupInput');
  const resultBox = document.getElementById('scanResultBox');
  const esc = s => window.FlyApi ? window.FlyApi.escapeHtml(s) : String(s || '');

  const user = window.FlyApi ? window.FlyApi.getUser() : null;
  const role = String((user && user.role) || '').toUpperCase();
  if (!user || !['AIRLINE_ADMIN', 'SYSTEM_ADMIN', 'SUPER_ADMIN'].includes(role)) {
    authAlert.textContent = 'Authorized FLY staff account required (AIRLINE_ADMIN or SYSTEM_ADMIN). Please sign in.';
    authAlert.className = 'fly-alert fly-alert-danger';
    authAlert.classList.remove('is-hidden');
    if (workspace) workspace.classList.add('is-hidden');
    return;
  }

  // Inform staff honestly when running on non-HTTPS LAN address
  if (!window.isSecureContext && location.hostname !== 'localhost' && location.hostname !== '127.0.0.1') {
    secNotice.innerHTML =
      '<strong>HTTPS Notice for Mobile Camera:</strong> Browsers block live camera access on plain HTTP LAN IP addresses. ' +
      'Enable <code>ENABLE_DEV_HTTPS=true</code> on the FLY server for in-browser scanning, or scan the QR with your phone camera app / use Manual Lookup.';
    secNotice.classList.remove('is-hidden');
  }

  let mediaStream = null;
  let scanLoopId = null;
  let lastScannedValue = '';
  let lastScannedAt = 0;

  function badgeMeta(verdict, checkinStatus) {
    const v = String(verdict || '').toUpperCase();
    const ci = String(checkinStatus || '').toUpperCase();
    if (v === 'USED' || ci === 'FLY_CHECKED_IN') return { text: 'ALREADY CHECKED IN', cls: 'fly-badge-warning' };
    if (v === 'VALID_ISSUED' || v === 'PARTIALLY_USED') return { text: 'VALID TICKET', cls: 'fly-badge-success' };
    if (v === 'CANCELLED') return { text: 'CANCELLED', cls: 'fly-badge-danger' };
    if (v === 'REFUNDED') return { text: 'REFUNDED', cls: 'fly-badge-danger' };
    if (v.includes('PENDING') || v === 'AWAITING_ISSUANCE') return { text: 'PAYMENT PENDING', cls: 'fly-badge-warning' };
    return { text: 'INVALID TICKET', cls: 'fly-badge-danger' };
  }

  function renderLookupTickets(tickets) {
    if (!Array.isArray(tickets) || !tickets.length) {
      resultBox.innerHTML = '<div class="fly-alert fly-alert-danger">No matching tickets found.</div>';
      return;
    }
    resultBox.innerHTML = tickets.map(tk => {
      const b = badgeMeta(tk.verdict, tk.checkinStatus);
      const canCheckin = (tk.verdict === 'VALID_ISSUED' || tk.verdict === 'PARTIALLY_USED') && tk.checkinStatus !== 'FLY_CHECKED_IN' && tk.verificationToken;
      return `
        <div style="padding:14px;background:var(--bg-card,#fff);border:1px solid var(--border-subtle);border-radius:10px;margin-bottom:12px;">
          <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;margin-bottom:10px;">
            <div>
              <div style="font-size:0.75rem;color:var(--text-muted);font-family:var(--font-mono);">${esc(tk.ticketNumber)} &bull; Ref: ${esc(tk.bookingReference)}</div>
              <strong style="font-size:1.05rem;">${esc(tk.passengerName)}</strong>
            </div>
            <span class="fly-badge ${b.cls}">${b.text}</span>
          </div>
          <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:8px;font-size:0.84rem;margin-bottom:12px;">
            <div><span style="color:var(--text-muted);display:block;font-size:0.72rem;">AIRLINE &amp; FLIGHT</span><strong>${esc(tk.airlineName)} (${esc(tk.flightNumber)})</strong></div>
            <div><span style="color:var(--text-muted);display:block;font-size:0.72rem;">ROUTE</span><strong>${esc(tk.depIATA)} ➔ ${esc(tk.arrIATA)}</strong></div>
            <div><span style="color:var(--text-muted);display:block;font-size:0.72rem;">DEPARTURE</span><strong>${esc(tk.departureDateTime)}</strong></div>
            <div><span style="color:var(--text-muted);display:block;font-size:0.72rem;">SEAT</span><strong>${esc(tk.seatCodes || 'Assigned')}</strong></div>
            <div><span style="color:var(--text-muted);display:block;font-size:0.72rem;">BOOKING / PAY</span><strong>${esc(tk.bookingStatus)} / ${esc(tk.paymentStatus)}</strong></div>
            <div><span style="color:var(--text-muted);display:block;font-size:0.72rem;">CHECK-IN</span><strong>${esc(tk.checkinStatus)}</strong></div>
          </div>
          ${canCheckin
            ? `<button type="button" class="fly-btn fly-btn-primary btn-staff-checkin" data-vtoken="${esc(tk.verificationToken)}" style="width:100%;">Complete FLY Check-In</button>`
            : (tk.checkinStatus === 'FLY_CHECKED_IN'
                ? `<div class="fly-alert fly-alert-info">Already checked in at ${esc(tk.checkedInAt || '--')}. Duplicate check-in prevented.</div>`
                : `<div class="fly-alert fly-alert-danger">Check-in unavailable (${b.text}).</div>`)}
        </div>
      `;
    }).join('');

    resultBox.querySelectorAll('.btn-staff-checkin').forEach(btn => {
      btn.addEventListener('click', async () => {
        const tok = btn.getAttribute('data-vtoken');
        btn.disabled = true;
        btn.textContent = 'Recording check-in...';
        try {
          const r = await window.FlyApi.post('/api/staff/tickets/verify/' + encodeURIComponent(tok) + '/checkin', {
            deviceRef: 'STAFF_SCANNER:' + navigator.userAgent.slice(0, 48)
          });
          lookupTicket(r.ticketNumber || lookupInput.value);
        } catch (err) {
          btn.disabled = false;
          btn.textContent = 'Complete FLY Check-In';
          resultBox.insertAdjacentHTML('afterbegin', `<div class="fly-alert fly-alert-danger" style="margin-bottom:10px;">${esc(err.message || 'Check-in rejected.')}</div>`);
        }
      });
    });
  }

  async function lookupTicket(query) {
    const q = String(query || '').trim();
    if (!q) return;
    resultBox.innerHTML = '<div style="color:var(--text-muted);">Verifying against FLY server...</div>';
    try {
      const data = await window.FlyApi.get('/api/staff/tickets/lookup?q=' + encodeURIComponent(q));
      renderLookupTickets(data.tickets || []);
    } catch (err) {
      resultBox.innerHTML = `<div class="fly-alert fly-alert-danger"><strong>INVALID TICKET:</strong> ${esc(err.message || 'Verification failed.')}</div>`;
    }
  }

  function handleDecodedQr(rawValue) {
    const val = String(rawValue || '').trim();
    if (!val) return;
    const now = Date.now();
    // Prevent repeated scanning of the same ticket within 3 seconds
    if (val === lastScannedValue && (now - lastScannedAt) < 3000) return;
    lastScannedValue = val;
    lastScannedAt = now;
    lookupInput.value = val;
    lookupTicket(val);
  }

  function stopCamera() {
    if (scanLoopId) {
      cancelAnimationFrame(scanLoopId);
      scanLoopId = null;
    }
    if (mediaStream) {
      mediaStream.getTracks().forEach(t => t.stop());
      mediaStream = null;
    }
    video.style.display = 'none';
    placeholder.style.display = 'block';
    camBadge.textContent = 'Camera Idle';
    camBadge.className = 'fly-badge';
    btnStart.disabled = false;
    btnStop.disabled = true;
  }

  async function startCamera() {
    camErr.classList.add('is-hidden');
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      camErr.textContent = 'Camera API unavailable in this browser context. Use HTTPS on LAN or use Manual Lookup.';
      camErr.classList.remove('is-hidden');
      return;
    }

    try {
      mediaStream = await navigator.mediaDevices.getUserMedia({
        video: { facingMode: { ideal: 'environment' } },
        audio: false
      });
      video.srcObject = mediaStream;
      await video.play();
      video.style.display = 'block';
      placeholder.style.display = 'none';
      camBadge.textContent = 'Scanning Live';
      camBadge.className = 'fly-badge fly-badge-success';
      btnStart.disabled = true;
      btnStop.disabled = false;

      const hasNativeDetector = ('BarcodeDetector' in window);
      const detector = hasNativeDetector ? new window.BarcodeDetector({ formats: ['qr_code'] }) : null;
      const ctx = canvas.getContext('2d', { willReadFrequently: true });

      const tick = async () => {
        if (!mediaStream) return;
        if (video.readyState >= 2) {
          if (detector) {
            try {
              const codes = await detector.detect(video);
              if (codes && codes.length && codes[0].rawValue) {
                handleDecodedQr(codes[0].rawValue);
              }
            } catch (_) {}
          } else if (typeof window.jsQR === 'function') {
            canvas.width = video.videoWidth || 640;
            canvas.height = video.videoHeight || 480;
            ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
            const imgData = ctx.getImageData(0, 0, canvas.width, canvas.height);
            const code = window.jsQR(imgData.data, imgData.width, imgData.height);
            if (code && code.data) {
              handleDecodedQr(code.data);
            }
          }
        }
        scanLoopId = requestAnimationFrame(tick);
      };
      scanLoopId = requestAnimationFrame(tick);
    } catch (err) {
      stopCamera();
      const denied = err && (err.name === 'NotAllowedError' || err.name === 'PermissionDeniedError');
      camErr.textContent = denied
        ? 'Camera permission denied. Enable camera access in browser settings (requires HTTPS on LAN) or use Manual Lookup.'
        : ('Unable to open camera: ' + (err && err.message ? err.message : 'Camera error') + '. Use Manual Lookup on the right.');
      camErr.classList.remove('is-hidden');
    }
  }

  btnStart.addEventListener('click', startCamera);
  btnStop.addEventListener('click', stopCamera);
  lookupForm.addEventListener('submit', e => {
    e.preventDefault();
    lookupTicket(lookupInput.value);
  });
})();
