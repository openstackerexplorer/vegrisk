// Work orders: list, detail with job map, status workflow, exports and completion photo.
import {
  api, authUrl, bandHtml, BAND_COLORS, can, dialogForm, download, esc, fmtDate, fmtMoney, fmtNum, pill, region,
  statusLabel, toast, toastError,
} from './core.js';

const STEPS = ['draft', 'issued', 'in_progress', 'done', 'verified'];
const TS = { issued: 'issued_at', in_progress: 'started_at', done: 'done_at', verified: 'verified_at' };
let tab = 'open';
let woMap = null;

export async function renderWorkOrders(view) {
  if (woMap) { woMap.remove(); woMap = null; }
  const r = region();
  view.innerHTML = '<div class="loading">Loading work orders…</div>';
  const all = await api(`regions/${r.id}/work-orders?include_imported=true`);
  const groups = {
    open: all.filter(w => ['draft', 'issued', 'in_progress', 'done'].includes(w.status) && w.created_by !== 'import'),
    verified: all.filter(w => w.status === 'verified' && w.created_by !== 'import'),
    imported: all.filter(w => w.created_by === 'import'),
  };
  const draw = () => {
    const list = groups[tab];
    view.querySelector('#wo-body').innerHTML = list.length ? `
      <div style="overflow-x:auto"><table class="wo-table">
        <thead><tr><th>Work order</th><th>Status</th><th class="num">Segments</th><th class="num hide-sm">Jobs</th>
          <th class="num">Line</th><th class="num hide-sm">Crew-hours</th><th class="num">Estimate</th><th class="hide-sm">Updated</th></tr></thead>
        <tbody>${list.map(w => `<tr data-id="${w.id}" tabindex="0">
          <td><a href="#/work-orders/${w.id}">#${w.id}</a> ${esc(w.title)}</td><td>${pill(w.status)}</td>
          <td class="num">${w.segments}</td><td class="num hide-sm">${w.jobs}</td>
          <td class="num">${fmtNum((w.length_m || 0) / 1000, 1)} km</td><td class="num hide-sm">${fmtNum(w.est_hours)}</td>
          <td class="num">${fmtMoney(w.est_cost, r.currency)}</td>
          <td class="hide-sm">${fmtDate(w.verified_at || w.done_at || w.started_at || w.issued_at || w.created_at)}</td></tr>`).join('')}
        </tbody></table></div>`
      : `<div class="empty">${tab === 'open' ? 'No open work orders. Select segments on the <a href="#/map">risk map</a> to plan one.' : 'Nothing here yet.'}</div>`;
    view.querySelectorAll('tr[data-id]').forEach(tr => {
      const go = () => (location.hash = `#/work-orders/${tr.dataset.id}`);
      tr.addEventListener('click', go);
      tr.addEventListener('keydown', e => e.key === 'Enter' && go());
    });
    view.querySelectorAll('.tabs-inline button').forEach(b => b.setAttribute('aria-selected', b.dataset.tab === tab));
  };
  view.innerHTML = `
  <div class="page">
    <div class="page-head">
      <div><h1>Work orders</h1><p>Plan trimming from the risk map, issue it to crews, and confirm the clearing.</p></div>
      ${can('planner') ? '<a class="btn btn-primary" href="#/map">Plan from the map</a>' : ''}
    </div>
    <section class="panel">
      <div class="tabs-inline" role="tablist">
        <button role="tab" data-tab="open">Open (${groups.open.length})</button>
        <button role="tab" data-tab="verified">Verified (${groups.verified.length})</button>
        <button role="tab" data-tab="imported">Imported history (${groups.imported.length})</button>
      </div>
      <div id="wo-body" style="margin-top:12px"></div>
    </section>
  </div>`;
  view.querySelectorAll('.tabs-inline button').forEach(b => b.addEventListener('click', () => { tab = b.dataset.tab; draw(); }));
  draw();
}

export async function renderWorkOrder(view, id) {
  if (woMap) { woMap.remove(); woMap = null; }
  view.innerHTML = '<div class="loading">Loading work order…</div>';
  let d;
  try { d = await api(`work-orders/${id}`); }
  catch (e) { view.innerHTML = `<div class="page"><div class="panel empty">${esc(e.message)}</div></div>`; return; }
  const w = d.work_order, r = region();
  const cur = STEPS.indexOf(w.status);
  const actions = w.next_statuses.map(s => {
    const role = { draft: 'planner', issued: 'planner', in_progress: 'supervisor', done: 'supervisor', verified: 'supervisor' }[s];
    if (!can(role)) return '';
    const label = { draft: 'Move back to draft', issued: 'Issue to crew', in_progress: 'Mark in progress', done: 'Mark done', verified: 'Verify clearing' }[s];
    const primary = STEPS.indexOf(s) > cur;
    return `<button class="btn ${primary ? 'btn-primary' : ''}" data-status="${s}">${label}</button>`;
  }).join('');

  view.innerHTML = `
  <div class="page">
    <div class="page-head">
      <div>
        <a href="#/work-orders" class="small">All work orders</a>
        <h1>#${w.id} ${esc(w.title)}</h1>
        <p>${pill(w.status)} Created ${fmtDate(w.created_at)} by ${esc(w.created_by || '–')}${w.verified_by ? `, verified by ${w.verified_by === 'scan' ? 'satellite scan' : 'supervisor'}` : ''}</p>
      </div>
      <div class="wo-actions">
        <button class="btn" data-export="pdf">Download job pack (PDF)</button>
        <button class="btn" data-export="csv">Download CSV</button>
      </div>
    </div>

    <ol class="steps" aria-label="Progress">
      ${STEPS.map((s, i) => `<li class="${i < cur ? 'done' : i === cur ? 'current' : ''}">${statusLabel(s)}<small>${i === 0 ? fmtDate(w.created_at) : (w[TS[s]] ? fmtDate(w[TS[s]]) : '')}</small></li>`).join('')}
    </ol>

    <div class="grid-2">
      <section class="panel">
        <div id="wo-map" class="wo-map" aria-label="Map of this work order's segments"></div>
        <p class="muted small" style="margin:8px 0 0">Segments coloured by current risk band. Jobs group segments within ${fmtNum(300)} m of each other.</p>
      </section>
      <section class="panel" style="display:grid;gap:14px;align-content:start">
        <dl class="kv">
          <dt>Segments</dt><dd>${d.segments.length} in ${d.jobs.length} job${d.jobs.length === 1 ? '' : 's'}</dd>
          <dt>Line</dt><dd>${fmtNum((w.length_m || 0) / 1000, 2)} km</dd>
          <dt>Vegetated area</dt><dd>${fmtNum(w.area_m2)} m² (estimate)</dd>
          <dt>Crew-hours</dt><dd>${fmtNum(w.est_hours)}</dd>
          <dt>Estimated cost</dt><dd>${fmtMoney(w.est_cost, r.currency)}</dd>
        </dl>
        ${w.notes ? `<div><div class="section-title">Notes</div><p style="margin:0;white-space:pre-wrap">${esc(w.notes)}</p></div>` : ''}
        ${actions ? `<div class="wo-actions">${actions}</div>` : ''}
        ${w.status === 'done' ? '<p class="muted small" style="margin:0">The next satellite scan will verify this automatically if the corridor shows clearing. A supervisor can also verify it now.</p>' : ''}
        ${can('supervisor') && ['in_progress', 'done', 'verified'].includes(w.status) ? `
          <div><div class="section-title">Completion photo</div>
            ${w.completion_photo ? `<img src="${authUrl(`/api/v1/work-orders/${w.id}/photo`)}" alt="Completion photo" style="max-width:100%;border-radius:4px;border:1px solid var(--rule)">` : ''}
            <label class="small">${w.completion_photo ? 'Replace photo' : 'Add a photo of the cleared span'}<input type="file" accept="image/jpeg,image/png,image/webp" id="photo"></label>
          </div>` : ''}
      </section>
    </div>

    <section class="panel">
      <div class="panel-head"><h2>Jobs</h2></div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>Job</th><th>Feeder</th><th class="num">Segments</th><th class="num">Line</th><th class="num">Crew-hours</th><th class="num">Estimate</th></tr></thead>
        <tbody>${d.jobs.map(j => `<tr><td>${j.job_no}</td><td>${esc(j.feeder_id)}</td><td class="num">${j.segments}</td>
          <td class="num">${fmtNum(j.length_m)} m</td><td class="num">${fmtNum(j.est_hours, 1)}</td><td class="num">${fmtMoney(j.est_cost, r.currency)}</td></tr>`).join('')}</tbody>
      </table></div>
    </section>

    <section class="panel">
      <div class="panel-head"><h2>Segments</h2></div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>Job</th><th>Segment</th><th>Feeder</th><th>Risk now</th><th class="num">Score</th><th>Location</th><th class="num">Crew-hours</th></tr></thead>
        <tbody>${d.segments.map(s => `<tr><td>${s.job_no}</td><td><a href="#/map/segment/${esc(s.segment_id)}">${esc(s.segment_id)}</a></td>
          <td>${esc(s.feeder_id)}</td><td>${s.band ? bandHtml(s.band) : '–'}</td><td class="num">${s.score != null ? Math.floor(s.score) : '–'}</td>
          <td><a href="${esc(s.gmaps)}" target="_blank" rel="noopener">${s.cy.toFixed(5)}, ${s.cx.toFixed(5)}</a></td>
          <td class="num">${fmtNum(s.est_hours, 1)}</td></tr>`).join('')}</tbody>
      </table></div>
    </section>
  </div>`;

  view.querySelectorAll('[data-export]').forEach(b => b.addEventListener('click', () =>
    download(`/api/v1/work-orders/${w.id}/export?format=${b.dataset.export}`, `work_order_${w.id}.${b.dataset.export}`)));
  view.querySelectorAll('[data-status]').forEach(b => b.addEventListener('click', () => changeStatus(view, w, b.dataset.status)));
  view.querySelector('#photo')?.addEventListener('change', async e => {
    const f = e.target.files[0];
    if (!f) return;
    const fd = new FormData();
    fd.append('file', f);
    try { await api(`work-orders/${w.id}/photo`, { method: 'POST', body: fd }); toast('Photo saved'); renderWorkOrder(view, w.id); }
    catch (err) { toastError(err); }
  });
  drawMap(d.geojson);
}

async function changeStatus(view, w, status) {
  let body = { status };
  if (status === 'done' || status === 'verified') {
    const fd = await dialogForm({
      title: status === 'done' ? 'Mark work order done' : 'Verify clearing',
      body: `<label>Date${status === 'done' ? ' work finished' : ''}<input type="date" name="at" required value="${new Date().toISOString().slice(0, 10)}"></label>
        <label>Notes<textarea name="notes">${esc(w.notes || '')}</textarea></label>`,
      submit: status === 'done' ? 'Mark done' : 'Verify',
    });
    if (!fd) return;
    body = { status, at: `${fd.get('at')}T12:00:00+00:00`, notes: fd.get('notes') };
  }
  try {
    await api(`work-orders/${w.id}`, { method: 'PATCH', body });
    toast(`Work order #${w.id}: ${statusLabel(status)}`);
    renderWorkOrder(view, w.id);
  } catch (e) { toastError(e); }
}

function drawMap(fc) {
  if (!fc.features.length) return;
  let x0 = 180, y0 = 90, x1 = -180, y1 = -90;
  fc.features.forEach(f => f.geometry.coordinates.forEach(([x, y]) => { x0 = Math.min(x0, x); y0 = Math.min(y0, y); x1 = Math.max(x1, x); y1 = Math.max(y1, y); }));
  woMap = new maplibregl.Map({
    container: 'wo-map', bounds: [[x0, y0], [x1, y1]], fitBoundsOptions: { padding: 40, maxZoom: 16 }, attributionControl: { compact: true },
    style: { version: 8, sources: { base: { type: 'raster', tiles: ['https://tile.openstreetmap.org/{z}/{x}/{y}.png'], tileSize: 256, attribution: '© OpenStreetMap contributors' } },
      layers: [{ id: 'bg', type: 'background', paint: { 'background-color': '#E7ECE8' } },
        { id: 'base', type: 'raster', source: 'base', paint: { 'raster-saturation': -0.75, 'raster-opacity': 0.75 } }] },
  });
  woMap.addControl(new maplibregl.NavigationControl({ showCompass: false }), 'top-right');
  woMap.on('load', async () => {
    // The rest of the network, faintly, for context.
    try {
      const all = await api(`regions/${region().id}/segments.geojson`);
      woMap.addSource('net', { type: 'geojson', data: all });
      woMap.addLayer({ id: 'net', type: 'line', source: 'net', paint: { 'line-color': '#9AA6A1', 'line-width': 1.4, 'line-opacity': 0.6 } });
    } catch {}
    woMap.addSource('wo', { type: 'geojson', data: fc });
    woMap.addLayer({ id: 'wo-casing', type: 'line', source: 'wo', layout: { 'line-cap': 'round' }, paint: { 'line-color': '#fff', 'line-width': 7 } });
    woMap.addLayer({ id: 'wo', type: 'line', source: 'wo', layout: { 'line-cap': 'round' },
      paint: { 'line-width': 4.5, 'line-color': ['match', ['get', 'band'], 'critical', BAND_COLORS.critical, 'high', BAND_COLORS.high, 'medium', BAND_COLORS.medium, BAND_COLORS.low] } });
  });
}
