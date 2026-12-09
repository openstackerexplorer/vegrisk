// Shared state, API client and small helpers.

export const state = {
  token: localStorageGet('vegrisk.token'),
  user: null,
  regions: [],
  regionId: localStorageGet('vegrisk.region'),
  selection: new Set(),     // segment IDs picked for a work order
  filters: { bands: ['critical', 'high', 'medium', 'low'], feeder: '', vclass: '', confidence: '', changed: false, q: '' },
};

function localStorageGet(k) { try { return localStorage.getItem(k); } catch { return null; } }
export function localStorageSet(k, v) { try { v == null ? localStorage.removeItem(k) : localStorage.setItem(k, v); } catch {} }

export class ApiError extends Error {
  constructor(status, detail) { super(detail); this.status = status; }
}

export async function api(path, opts = {}) {
  const headers = { ...(opts.headers || {}) };
  if (state.token) headers.Authorization = `Bearer ${state.token}`;
  let body = opts.body;
  if (body && !(body instanceof FormData) && typeof body !== 'string') {
    headers['Content-Type'] = 'application/json';
    body = JSON.stringify(body);
  }
  const res = await fetch(path.startsWith('/') ? path : `/api/v1/${path}`, { ...opts, headers, body });
  if (res.status === 401 && !path.includes('auth/login')) {
    window.dispatchEvent(new Event('vegrisk:signedout'));
    throw new ApiError(401, 'Your session ended. Sign in again.');
  }
  const ct = res.headers.get('content-type') || '';
  const data = ct.includes('json') ? await res.json() : await res.blob();
  if (!res.ok) {
    let d = data && data.detail;
    if (Array.isArray(d)) d = d.map(x => x.msg).join('; ');
    throw new ApiError(res.status, d || `Request failed (${res.status})`);
  }
  return data;
}

/** URL with the token as a query parameter, for <img> sources and file downloads. */
export function authUrl(path) {
  const sep = path.includes('?') ? '&' : '?';
  return `${path}${sep}token=${encodeURIComponent(state.token)}`;
}

export const region = () => state.regions.find(r => r.id === state.regionId);
export const can = role => ['viewer', 'supervisor', 'planner', 'admin'].indexOf(state.user?.role) >=
  ['viewer', 'supervisor', 'planner', 'admin'].indexOf(role);

// ------------------------------------------------ formatting

export const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

export function fmtDate(iso, opts = { day: 'numeric', month: 'short', year: 'numeric' }) {
  if (!iso) return '–';
  const d = new Date(iso.length <= 10 ? iso + 'T00:00:00' : iso);
  return d.toLocaleDateString('en-GB', opts);
}

export function fmtNum(n, digits = 0) {
  if (n == null || Number.isNaN(n)) return '–';
  return Number(n).toLocaleString('en-IN', { minimumFractionDigits: digits, maximumFractionDigits: digits });
}

export function fmtMoney(n, currency = 'INR') {
  if (n == null) return '–';
  if (currency === 'INR') {
    if (n >= 1e7) return `₹${(n / 1e7).toFixed(2)} crore`;
    if (n >= 1e5) return `₹${(n / 1e5).toFixed(2)} lakh`;
    return `₹${fmtNum(n)}`;
  }
  return n.toLocaleString('en-US', { style: 'currency', currency, maximumFractionDigits: 0 });
}

export const pct = v => (v == null ? '–' : `${Math.round(v * 100)}%`);
export const bandLabel = b => (b ? b[0].toUpperCase() + b.slice(1) : 'Unknown');
export const bandHtml = b => `<span class="band band-${esc(b)}">${bandLabel(b)}</span>`;
export const statusLabel = s => ({ draft: 'Draft', issued: 'Issued', in_progress: 'In progress', done: 'Done', verified: 'Verified',
  complete: 'Complete', degraded: 'Degraded', failed: 'Failed', running: 'Running' }[s] || s);
export const pill = s => `<span class="pill pill-${esc(s)}">${esc(statusLabel(s))}</span>`;
export const vclassLabel = v => ({ distribution: 'Distribution (≤33 kV)', sub_transmission: 'Sub-transmission (66–132 kV)', transmission: 'Transmission (≥220 kV)' }[v] || v);

export const BAND_COLORS = { low: '#6B9E78', medium: '#D9B23A', high: '#E07A2E', critical: '#B3261E' };

// ------------------------------------------------ UI helpers

let toastTimer;
export function toast(msg, kind = '') {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.className = `toast show ${kind}`;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (el.className = 'toast'), kind === 'error' ? 5000 : 3000);
}

export function toastError(e) { toast(e.message || String(e), 'error'); }

/** Show a modal form. `fields` HTML goes inside the form; resolves with FormData or null. */
export function dialogForm({ title, body, submit = 'Save', danger = false }) {
  const dlg = document.getElementById('dialog');
  dlg.innerHTML = `<form method="dialog">
      <h2>${esc(title)}</h2>
      ${body}
      <p class="form-error" data-error></p>
      <div class="dialog-actions">
        <button class="btn" value="cancel" formnovalidate>Cancel</button>
        <button class="btn ${danger ? 'btn-danger' : 'btn-primary'}" value="ok">${esc(submit)}</button>
      </div></form>`;
  dlg.showModal();
  return new Promise(resolve => {
    const form = dlg.querySelector('form');
    form.addEventListener('submit', ev => {
      const ok = ev.submitter?.value === 'ok';
      if (ok && !form.checkValidity()) { ev.preventDefault(); form.reportValidity(); return; }
      resolve(ok ? new FormData(form) : null);
    });
    dlg.addEventListener('cancel', () => resolve(null), { once: true });
  });
}

export function download(path, filename) {
  const a = document.createElement('a');
  a.href = authUrl(path);
  a.download = filename || '';
  document.body.appendChild(a);
  a.click();
  a.remove();
}

export function debounce(fn, ms = 250) {
  let t;
  return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); };
}
