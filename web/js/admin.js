// Admin: run pipelines, tune scoring, upload lines, manage users.
import { api, dialogForm, esc, fmtDate, fmtNum, pill, region, toast, toastError } from './core.js';
import { refreshRegions } from './app.js';

let poll = null;
const PIPES = {
  network: ['Rebuild line network', 'Re-split lines into segments and recompute tree heights'],
  scan: ['Run a vegetation scan', 'Build a new cloud-free composite and score every segment'],
  score: ['Re-score latest scan', 'Apply the current weights and thresholds'],
  weather: ['Check weather now', 'Fetch the 72-hour forecast and raise alerts'],
};
const WEIGHT_NAMES = { height: 'Tree height', density: 'Density', growth: 'Regrowth', time_since_trim: 'Time since trim', criticality: 'Criticality' };

export async function renderAdmin(view) {
  clearInterval(poll);
  const r = region();
  view.innerHTML = '<div class="loading">Loading…</div>';
  const [{ config: cfg, job }, runs, users] = await Promise.all([api(`regions/${r.id}`), api(`regions/${r.id}/runs`), api('users')]);
  const sc = cfg.scoring, wo = cfg.work_orders, we = cfg.weather, scn = cfg.scan;

  view.innerHTML = `
  <div class="page">
    <div class="page-head">
      <div><h1>Admin</h1><p>${esc(cfg.name)}: ${cfg.mode === 'demo' ? 'synthetic demo data' : 'live data (OpenStreetMap, Sentinel-2, canopy height, Open-Meteo)'}. Map projection EPSG:${cfg._epsg}.</p></div>
    </div>

    <div class="admin-grid">
      <section class="panel">
        <div class="panel-head"><h2>Run pipelines</h2><span id="job-state" class="small"></span></div>
        <div class="run-buttons">
          ${Object.entries(PIPES).map(([k, [t, s]]) => `<button class="btn" data-run="${k}">${t}<small>${s}</small></button>`).join('')}
        </div>
        <div class="form-row" style="margin-top:12px">
          <label>Scan window ending<input type="date" id="scan-date" value="${new Date().toISOString().slice(0, 10)}"></label>
        </div>
        <p class="muted small">Scans run on a schedule every ${scn.window_days} days and weather every 6 hours when the scheduler is running. Use these buttons for a manual run.</p>
      </section>

      <section class="panel">
        <div class="panel-head"><h2>Upload line network</h2></div>
        <p class="small" style="margin-top:0">GeoJSON, KML or a zipped shapefile. Attributes used if present: <code>voltage_kv</code>, <code>feeder_id</code>, <code>name</code>. Your lines replace OpenStreetMap lines in the area they cover, and the network is rebuilt.</p>
        <form id="upload" class="form-row">
          <input type="file" name="file" accept=".geojson,.json,.kml,.zip" required>
          <button class="btn btn-primary">Upload and rebuild</button>
        </form>
      </section>
    </div>

    <section class="panel">
      <div class="panel-head"><h2>Scoring</h2><span class="muted small">Saving re-scores the latest scan</span></div>
      <form id="cfg" style="display:grid;gap:16px">
        <div>
          <div class="section-title">Factor weights <span class="muted small" id="wsum"></span></div>
          <div class="weights">
            ${Object.entries(sc.weights).map(([k, v]) => `<label>${WEIGHT_NAMES[k]}<input type="number" step="0.05" min="0" max="1" name="w.${k}" value="${v}"></label>`).join('')}
          </div>
        </div>
        <div class="weights">
          <label>Medium from<input type="number" name="b.medium" value="${sc.bands.medium}" min="1" max="99"></label>
          <label>High from<input type="number" name="b.high" value="${sc.bands.high}" min="1" max="99"></label>
          <label>Critical from<input type="number" name="b.critical" value="${sc.bands.critical}" min="1" max="100"></label>
          <label>Trim cycle (months)<input type="number" name="trim" value="${sc.trim_cycle_months}" min="1" max="120"></label>
          <label>Dense vegetation NDVI<input type="number" step="0.05" name="dense" value="${scn.dense_ndvi}" min="0" max="1"></label>
        </div>
        <div class="weights">
          ${Object.entries(sc.clearance_height_m).map(([k, v]) => `<label>Clearance height, ${k.replace('_', '-')} (m)<input type="number" name="h.${k}" value="${v}" min="1" max="60"></label>`).join('')}
          <label>Fire zone bonus<input type="number" step="0.05" name="fire" value="${sc.fire_zone_bonus}" min="0" max="1"></label>
          <label>Low confidence below (% cloud-free)<input type="number" name="lowconf" value="${scn.low_confidence_valid_pct}" min="0" max="100"></label>
        </div>
        <div class="weights">
          <label>Crew productivity (m²/hour)<input type="number" name="prod" value="${wo.productivity_m2_per_crew_hour}" min="1"></label>
          <label>Crew rate (${esc(cfg.currency)}/hour)<input type="number" name="rate" value="${wo.crew_rate_per_hour}" min="0"></label>
          <label>Group jobs within (m)<input type="number" name="gap" value="${wo.group_gap_m}" min="0"></label>
          <label>Alert gusts from (km/h)<input type="number" name="gust" value="${we.gust_kmh}" min="1"></label>
          <label>Alert rain from (mm/24 h)<input type="number" step="0.5" name="rain" value="${we.rain_mm_24h}" min="1"></label>
        </div>
        <div class="form-row"><button class="btn btn-primary">Save and re-score</button><span class="form-error" id="cfg-err"></span></div>
      </form>
    </section>

    <div class="admin-grid">
      <section class="panel">
        <div class="panel-head"><h2>Run history</h2></div>
        <div style="max-height:360px;overflow:auto"><table>
          <thead><tr><th>Pipeline</th><th>Status</th><th>Started</th><th>Result</th></tr></thead>
          <tbody>${runs.runs.map(x => `<tr><td>${esc(x.pipeline)}</td><td>${pill(x.status)}</td>
            <td class="small">${fmtDate(x.started_at, { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' })}</td>
            <td class="small muted" style="max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(x.message)}">${esc(x.message || '')}</td></tr>`).join('')}</tbody>
        </table></div>
      </section>
      <section class="panel">
        <div class="panel-head"><h2>Users</h2><button class="btn btn-sm" id="add-user">Add user</button></div>
        <table><thead><tr><th>Name</th><th>Email</th><th>Role</th></tr></thead>
          <tbody>${users.map(u => `<tr><td>${esc(u.name || '–')}</td><td>${esc(u.email)}</td><td>${esc(u.role)}</td></tr>`).join('')}</tbody></table>
      </section>
    </div>
  </div>`;

  const form = view.querySelector('#cfg');
  const sumEl = view.querySelector('#wsum');
  const checkSum = () => {
    const s = [...form.querySelectorAll('[name^="w."]')].reduce((a, i) => a + Number(i.value || 0), 0);
    sumEl.textContent = `(sum ${s.toFixed(2)}${Math.abs(s - 1) > 1e-6 ? ', must be 1.00' : ''})`;
    sumEl.style.color = Math.abs(s - 1) > 1e-6 ? 'var(--bad)' : '';
  };
  form.addEventListener('input', checkSum);
  checkSum();
  form.addEventListener('submit', async ev => {
    ev.preventDefault();
    const f = new FormData(form);
    const n = k => Number(f.get(k));
    const changes = {
      scoring: {
        weights: Object.fromEntries(Object.keys(sc.weights).map(k => [k, n(`w.${k}`)])),
        bands: { medium: n('b.medium'), high: n('b.high'), critical: n('b.critical') },
        trim_cycle_months: n('trim'),
        clearance_height_m: Object.fromEntries(Object.keys(sc.clearance_height_m).map(k => [k, n(`h.${k}`)])),
        fire_zone_bonus: n('fire'),
      },
      scan: { dense_ndvi: n('dense'), low_confidence_valid_pct: n('lowconf') },
      work_orders: { productivity_m2_per_crew_hour: n('prod'), crew_rate_per_hour: n('rate'), group_gap_m: n('gap') },
      weather: { gust_kmh: n('gust'), rain_mm_24h: n('rain') },
    };
    view.querySelector('#cfg-err').textContent = '';
    try {
      await api(`regions/${r.id}/config`, { method: 'PUT', body: changes });
      toast('Settings saved. Re-scoring the latest scan.');
      watchJob(view);
    } catch (e) { view.querySelector('#cfg-err').textContent = e.message; }
  });

  view.querySelectorAll('[data-run]').forEach(b => b.addEventListener('click', async () => {
    const p = b.dataset.run;
    try {
      await api(`regions/${r.id}/runs/${p}`, { method: 'POST', body: p === 'scan' ? { date: view.querySelector('#scan-date').value } : {} });
      toast(`${PIPES[p][0]}: started`);
      watchJob(view);
    } catch (e) { toastError(e); }
  }));

  view.querySelector('#upload').addEventListener('submit', async ev => {
    ev.preventDefault();
    try {
      const res = await api(`regions/${r.id}/lines`, { method: 'POST', body: new FormData(ev.target) });
      toast(`${res.lines} lines uploaded. Rebuilding the network.`);
      watchJob(view);
    } catch (e) { toastError(e); }
  });

  view.querySelector('#add-user').addEventListener('click', async () => {
    const fd = await dialogForm({
      title: 'Add user',
      body: `<label>Name<input name="name"></label><label>Email<input name="email" type="email" required></label>
        <label>Role<select name="role"><option value="viewer">Viewer (manager)</option><option value="supervisor">Field supervisor</option>
          <option value="planner" selected>Vegetation planner</option><option value="admin">Admin</option></select></label>
        <label>Temporary password<input name="password" type="text" minlength="8" required></label>`,
      submit: 'Add user',
    });
    if (!fd) return;
    try {
      await api('users', { method: 'POST', body: { name: fd.get('name'), email: fd.get('email'), role: fd.get('role'), password: fd.get('password'), region_ids: ['*'] } });
      toast('User added');
      renderAdmin(view);
    } catch (e) { toastError(e); }
  });

  if (job.running) watchJob(view);
}

function watchJob(view) {
  const r = region();
  const el = view.querySelector('#job-state');
  clearInterval(poll);
  const tick = async () => {
    if (!document.body.contains(el)) return clearInterval(poll);
    const { job } = await api(`regions/${r.id}/runs?limit=1`);
    if (job.running) { el.innerHTML = `${pill('running')} ${esc(job.pipeline)}`; return; }
    clearInterval(poll);
    if (job.error) { el.innerHTML = pill('failed'); toastError(new Error(`${job.pipeline} failed: ${job.error}`)); }
    else { el.innerHTML = pill('complete'); toast(`${job.pipeline} finished`); }
    await refreshRegions();
    renderAdmin(view);
  };
  poll = setInterval(tick, 1500);
  tick();
}
