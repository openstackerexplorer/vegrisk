import { api, can, esc, fmtDate, localStorageSet, region, state, toastError } from './core.js';
import { renderMap, teardownMap } from './map.js';
import { renderDashboard } from './dashboard.js';
import { renderWorkOrders, renderWorkOrder } from './workorders.js';
import { renderAdmin } from './admin.js';

const $ = s => document.querySelector(s);

async function boot() {
  window.addEventListener('vegrisk:signedout', signOut);
  $('#login-form').addEventListener('submit', onLogin);
  $('#logout').addEventListener('click', async () => { try { await api('auth/logout', { method: 'POST' }); } catch {} signOut(); });
  $('#region-select').addEventListener('change', e => {
    state.regionId = e.target.value;
    localStorageSet('vegrisk.region', state.regionId);
    state.selection.clear();
    updateContext();
    route();
  });
  window.addEventListener('hashchange', route);
  if (!state.token) return showLogin();
  try {
    state.user = await api('auth/me');
    await enterApp();
  } catch { showLogin(); }
}

function showLogin() {
  $('#app').hidden = true;
  $('#login').hidden = false;
}

function signOut() {
  state.token = null; state.user = null;
  localStorageSet('vegrisk.token', null);
  teardownMap();
  showLogin();
}

async function onLogin(ev) {
  ev.preventDefault();
  const f = new FormData(ev.target);
  $('#login-error').textContent = '';
  try {
    const r = await api('auth/login', { method: 'POST', body: { email: f.get('email'), password: f.get('password') } });
    state.token = r.token; state.user = r.user;
    localStorageSet('vegrisk.token', r.token);
    await enterApp();
  } catch (e) { $('#login-error').textContent = e.message; }
}

export async function refreshRegions() {
  state.regions = await api('regions');
  if (!region()) state.regionId = state.regions[0]?.id || null;
  const sel = $('#region-select');
  sel.innerHTML = state.regions.map(r => `<option value="${esc(r.id)}">${esc(r.name)}</option>`).join('');
  sel.value = state.regionId || '';
  updateContext();
}

async function enterApp() {
  $('#login').hidden = true;
  $('#app').hidden = false;
  $('#user-name').textContent = state.user.name || `${state.user.email} (${state.user.role})`;
  document.querySelectorAll('[data-min-role]').forEach(el => (el.hidden = !can(el.dataset.minRole)));
  await refreshRegions();
  if (!location.hash || location.hash === '#') location.hash = '#/map';  // fires hashchange -> route()
  else route();
}

export function updateContext() {
  const r = region();
  const el = $('#scan-context');
  $('#demo-banner').hidden = !(r && r.mode === 'demo');
  if (!r) { el.textContent = 'No regions configured'; return; }
  const s = r.latest_scan;
  el.innerHTML = s
    ? `Showing scan ending <b>${fmtDate(s.window_end)}</b>, ${s.scene_count ?? '?'} scenes, ${Math.round(r.km)} km of line`
    : 'No scan yet. An admin can run one from the Admin screen.';
}

function route() {
  if (!state.user) return;
  const parts = location.hash.replace(/^#\/?/, '').split('/');
  const tab = parts[0] || 'map';
  document.querySelectorAll('.tabs a').forEach(a => a.classList.toggle('active', a.dataset.tab === tab));
  const view = $('#view');
  if (tab !== 'map') teardownMap();
  if (!state.regionId) { view.innerHTML = '<div class="empty">No region available for your account.</div>'; return; }
  const go = {
    map: () => renderMap(view, parts[1] === 'segment' ? parts[2] : null),
    dashboard: () => renderDashboard(view),
    'work-orders': () => (parts[1] ? renderWorkOrder(view, parts[1]) : renderWorkOrders(view)),
    admin: () => (can('admin') ? renderAdmin(view) : (location.hash = '#/map')),
  }[tab];
  if (!go) { location.hash = '#/map'; return; }
  Promise.resolve(go()).catch(toastError);
}

boot();
