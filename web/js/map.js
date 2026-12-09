// Risk map: the home screen. Map + filters + ranked list + segment detail.
import {
  api, authUrl, bandHtml, bandLabel, BAND_COLORS, can, debounce, dialogForm, esc, fmtDate, fmtNum, pct, region,
  state, toast, toastError, vclassLabel,
} from './core.js';

// OpenStreetMap's tile servers are fine for a pilot; use a commercial tile provider in production.
const BASEMAP = 'https://tile.openstreetmap.org/{z}/{x}/{y}.png';
const ALL_BANDS = ['critical', 'high', 'medium', 'low'];

let map = null, mapRegion = null, geo = null, idIndex = new Map(), hoverId = null, popup = null;
let currentDetail = null, imagery = 'none', showAlerts = true, listReq = 0;
let viewEl = null, building = null;

export function teardownMap() {
  if (map) { map.remove(); map = null; mapRegion = null; currentDetail = null; }
}

export async function renderMap(view, segmentId) {
  const r = region();
  if (!r.latest_scan) {
    view.innerHTML = `<div class="page"><div class="panel empty">There is no scored scan for this region yet.
      ${can('admin') ? 'Run the network build and a scan from the <a href="#/admin">Admin</a> screen.' : 'Ask an admin to run a scan.'}</div></div>`;
    return;
  }
  if (building && mapRegion === r.id) await building;
  if (!map || mapRegion !== r.id || !view.querySelector('.mapscreen')) {
    teardownMap();
    buildShell(view);
    building = buildMap(r);
    try { await building; }
    catch (e) { if (e.message === 'map-replaced') return; throw e; }
    finally { building = null; }
  }
  if (segmentId) await showDetail(segmentId);
  else { currentDetail = null; highlight(null); renderList(); }
}

// ------------------------------------------------------------------ shell

function buildShell(view) {
  viewEl = view;
  const f = state.filters;
  view.innerHTML = `
  <div class="mapscreen">
    <div class="mapwrap">
      <div id="map" role="region" aria-label="Map of line segments colored by risk"></div>
      <div class="filters">
        <div class="filter-group" role="group" aria-label="Risk bands">
          ${ALL_BANDS.map(b => `<button class="chip" style="--c:${BAND_COLORS[b]}" data-band="${b}" aria-pressed="${f.bands.includes(b)}">${bandLabel(b)}</button>`).join('')}
        </div>
        <select id="f-feeder" aria-label="Feeder"><option value="">All feeders</option></select>
        <select id="f-vclass" aria-label="Voltage class">
          <option value="">All voltages</option>
          <option value="transmission">≥220 kV</option>
          <option value="sub_transmission">66–132 kV</option>
          <option value="distribution">≤33 kV</option>
        </select>
        <div class="filter-group">
          <button class="chip plain" id="f-changed" aria-pressed="${f.changed}">Changed since last scan</button>
          <button class="chip plain" id="f-conf" aria-pressed="${f.confidence === 'ok'}">Confident only</button>
        </div>
        <input type="search" id="f-q" placeholder="Feeder or segment ID" value="${esc(f.q)}" aria-label="Search">
        <button class="btn btn-sm layers-toggle" id="layers-toggle">Layers</button>
      </div>
      <div class="layers" id="layers">
        <fieldset>
          <legend>Background imagery</legend>
          <label><input type="radio" name="img" value="none" checked> Street map</label>
          <label><input type="radio" name="img" value="rgb"> Satellite composite (true colour)</label>
          <label><input type="radio" name="img" value="ndvi"> Vegetation index (NDVI)</label>
          <label><input type="radio" name="img" value="canopy"> Canopy height</label>
        </fieldset>
        <div id="ramp-legend" hidden></div>
        <label><input type="checkbox" id="alerts-toggle" ${showAlerts ? 'checked' : ''}> Weather alerts <span id="alert-count" class="muted"></span></label>
        <div class="legend-row small">
          ${ALL_BANDS.slice().reverse().map(b => bandHtml(b)).join('')}
          <span class="band" style="--c:#9AA6A1">Low confidence (dashed)</span>
        </div>
      </div>
      <div class="select-hint">Shift-drag on the map to select segments</div>
    </div>
    <aside class="side" id="side" aria-label="Segments"></aside>
  </div>`;

  view.querySelectorAll('[data-band]').forEach(btn => btn.addEventListener('click', () => {
    const b = btn.dataset.band;
    f.bands = f.bands.includes(b) ? f.bands.filter(x => x !== b) : [...f.bands, b];
    btn.setAttribute('aria-pressed', f.bands.includes(b));
    applyFilters();
  }));
  view.querySelector('#f-vclass').value = f.vclass;
  view.querySelector('#f-vclass').addEventListener('change', e => { f.vclass = e.target.value; applyFilters(); });
  view.querySelector('#f-feeder').addEventListener('change', e => { f.feeder = e.target.value; applyFilters(true); });
  view.querySelector('#f-changed').addEventListener('click', e => {
    f.changed = !f.changed; e.target.setAttribute('aria-pressed', f.changed); applyFilters();
  });
  view.querySelector('#f-conf').addEventListener('click', e => {
    f.confidence = f.confidence === 'ok' ? '' : 'ok'; e.target.setAttribute('aria-pressed', f.confidence === 'ok'); applyFilters();
  });
  view.querySelector('#f-q').addEventListener('input', debounce(e => { f.q = e.target.value.trim(); applyFilters(); }, 300));
  view.querySelector('#layers-toggle').addEventListener('click', () => view.querySelector('#layers').classList.toggle('open'));
  view.querySelectorAll('input[name=img]').forEach(i => i.addEventListener('change', e => setImagery(e.target.value)));
  view.querySelector('#alerts-toggle').addEventListener('change', e => {
    showAlerts = e.target.checked;
    map?.setLayoutProperty('alerts', 'visibility', showAlerts ? 'visible' : 'none');
  });
}

// ------------------------------------------------------------------ map

async function buildMap(r) {
  mapRegion = r.id;
  const [w, s, e, n] = r.bbox;
  map = new maplibregl.Map({
    container: 'map',
    bounds: [[w, s], [e, n]],
    fitBoundsOptions: { padding: 40 },
    boxZoom: false,
    attributionControl: { compact: true },
    transformRequest: url => (url.includes('/tiles/') || url.includes('/api/v1/'))
      ? { url, headers: { Authorization: `Bearer ${state.token}` } } : { url },
    style: {
      version: 8,
      sources: {
        base: { type: 'raster', tiles: [BASEMAP], tileSize: 256, maxzoom: 19,
          attribution: '© OpenStreetMap contributors' },
      },
      layers: [
        { id: 'bg', type: 'background', paint: { 'background-color': '#E7ECE8' } },
        { id: 'base', type: 'raster', source: 'base', paint: { 'raster-saturation': -0.75, 'raster-opacity': 0.75 } },
      ],
    },
  });
  const my = map;
  const alive = () => { if (map !== my) throw new Error('map-replaced'); };
  map.addControl(new maplibregl.NavigationControl({ showCompass: false }), 'top-right');
  map.addControl(new maplibregl.ScaleControl({ unit: 'metric' }), 'bottom-right');
  await new Promise(res => map.on('load', res));
  alive();

  const scanId = r.latest_scan.id;
  map.addSource('imagery', { type: 'raster', tiles: [`${location.origin}/tiles/${r.id}/ndvi/{z}/{x}/{y}.png?scan_id=${scanId}`],
    tileSize: 256, minzoom: 8, maxzoom: 17,
    attribution: r.mode === 'demo' ? 'Synthetic demo imagery' : 'Contains modified Copernicus Sentinel data; canopy © WRI/Meta' });
  map.addLayer({ id: 'imagery', type: 'raster', source: 'imagery', layout: { visibility: 'none' }, paint: { 'raster-opacity': 0.9 } });

  geo = await api(`regions/${r.id}/segments.geojson`);
  alive();
  idIndex = new Map(geo.features.map(f => [f.properties.id, f.id]));
  map.addSource('segments', { type: 'geojson', data: geo, promoteId: undefined });
  const alerts = await api(`regions/${r.id}/alerts.geojson`);
  alive();
  map.addSource('alerts', { type: 'geojson', data: alerts });
  const nAlertFeeders = new Set(alerts.features.map(f => f.properties.feeder)).size;
  viewEl.querySelector('#alert-count').textContent = nAlertFeeders ? `(${nAlertFeeders} feeders)` : '(none active)';

  // Zoom expressions must stay top-level, so extra width is added to each stop.
  const widthPlus = (k = 0) => ['interpolate', ['linear'], ['zoom'], 10,
    ['match', ['get', 'vclass'], 'transmission', 2.4 + k, 'sub_transmission', 1.8 + k, 1.2 + k], 15,
    ['match', ['get', 'vclass'], 'transmission', 7 + k, 'sub_transmission', 5.5 + k, 4 + k]];
  const width = widthPlus(0);
  const color = ['match', ['get', 'band'], 'critical', BAND_COLORS.critical, 'high', BAND_COLORS.high,
    'medium', BAND_COLORS.medium, BAND_COLORS.low];

  map.addLayer({ id: 'alerts', type: 'line', source: 'alerts', layout: { 'line-cap': 'round', visibility: showAlerts ? 'visible' : 'none' },
    paint: { 'line-color': '#5B3FA0', 'line-opacity': 0.22, 'line-blur': 2,
      'line-width': ['interpolate', ['linear'], ['zoom'], 10, 8, 15, 22] } });
  map.addLayer({ id: 'seg-casing', type: 'line', source: 'segments', layout: { 'line-cap': 'round', 'line-join': 'round' },
    paint: { 'line-color': '#ffffff', 'line-width': widthPlus(2), 'line-opacity': 0.85 } });
  map.addLayer({ id: 'seg', type: 'line', source: 'segments', layout: { 'line-cap': 'round', 'line-join': 'round' },
    filter: ['==', ['get', 'confidence'], 'ok'],
    paint: { 'line-color': color, 'line-width': width } });
  map.addLayer({ id: 'seg-lowconf', type: 'line', source: 'segments',
    filter: ['==', ['get', 'confidence'], 'low'],
    paint: { 'line-color': '#9AA6A1', 'line-width': width, 'line-dasharray': [1.5, 1.2] } });
  map.addLayer({ id: 'seg-selected', type: 'line', source: 'segments', layout: { 'line-cap': 'round' },
    filter: ['in', ['get', 'id'], ['literal', []]],
    paint: { 'line-color': '#1F5FA8', 'line-width': widthPlus(5), 'line-opacity': 0.45 } }, 'seg-casing');
  map.addLayer({ id: 'seg-focus', type: 'line', source: 'segments', layout: { 'line-cap': 'round' },
    filter: ['==', ['get', 'id'], ''],
    paint: { 'line-color': '#1D2B27', 'line-width': widthPlus(7), 'line-opacity': 0.9 } }, 'seg-casing');

  popup = new maplibregl.Popup({ closeButton: false, closeOnClick: false, offset: 10 });
  for (const layer of ['seg', 'seg-lowconf']) {
    map.on('mousemove', layer, ev => {
      map.getCanvas().style.cursor = 'pointer';
      const p = ev.features[0].properties;
      if (hoverId === p.id) return;
      hoverId = p.id;
      popup.setLngLat(ev.lngLat).setHTML(`<b>${esc(p.id)}</b> ${bandHtml(p.band)} ${Math.floor(p.score)}<br>
        <span class="muted">${esc(p.feeder)}${p.confidence === 'low' ? ', low confidence (clouds)' : ''}</span>`).addTo(map);
      markListHover(p.id);
    });
    map.on('mouseleave', layer, () => { map.getCanvas().style.cursor = ''; hoverId = null; popup.remove(); markListHover(null); });
    map.on('click', layer, ev => { location.hash = `#/map/segment/${ev.features[0].properties.id}`; });
  }
  map.on('moveend', debounce(() => { if (!currentDetail) renderList(); }, 200));
  setupBoxSelect();
  fillFeeders();
  applyFilters(!!state.filters.feeder, false);
}

async function fillFeeders() {
  const feeders = await api(`regions/${mapRegion}/feeders`);
  const sel = viewEl.querySelector('#f-feeder');
  sel.innerHTML = '<option value="">All feeders</option>' + feeders.map(f =>
    `<option value="${esc(f.feeder_id)}">${esc(f.feeder_id)} (${f.km} km)</option>`).join('');
  sel.value = state.filters.feeder;
}

function mapFilter() {
  const f = state.filters;
  const conds = [['in', ['get', 'band'], ['literal', f.bands]]];
  if (f.feeder) conds.push(['==', ['get', 'feeder'], f.feeder]);
  if (f.vclass) conds.push(['==', ['get', 'vclass'], f.vclass]);
  if (f.changed) conds.push(['==', ['get', 'chg'], 1]);
  if (f.q) conds.push(['any', ['in', f.q.toUpperCase(), ['upcase', ['get', 'id']]], ['in', f.q.toUpperCase(), ['upcase', ['get', 'feeder']]]]);
  return conds;
}

function applyFilters(zoomToFeeder = false, reloadList = true) {
  if (!map) return;
  const base = mapFilter();
  const f = state.filters;
  map.setFilter('seg', ['all', ...base, ['==', ['get', 'confidence'], 'ok']]);
  map.setFilter('seg-lowconf', f.confidence === 'ok' ? ['==', 1, 0] : ['all', ...base, ['==', ['get', 'confidence'], 'low']]);
  map.setFilter('seg-casing', ['all', ...base, ...(f.confidence === 'ok' ? [['==', ['get', 'confidence'], 'ok']] : [])]);
  if (zoomToFeeder && f.feeder) {
    const fs = geo.features.filter(x => x.properties.feeder === f.feeder);
    if (fs.length) map.fitBounds(bboxOf(fs), { padding: 60, maxZoom: 15 });
  }
  if (reloadList && !currentDetail) renderList();
  if (!reloadList) renderList();
}

function bboxOf(features) {
  let x0 = 180, y0 = 90, x1 = -180, y1 = -90;
  for (const f of features) for (const [x, y] of f.geometry.coordinates) {
    x0 = Math.min(x0, x); y0 = Math.min(y0, y); x1 = Math.max(x1, x); y1 = Math.max(y1, y);
  }
  return [[x0, y0], [x1, y1]];
}

function setImagery(kind) {
  imagery = kind;
  const r = region();
  const leg = viewEl.querySelector('#ramp-legend');
  if (kind === 'none') {
    map.setLayoutProperty('imagery', 'visibility', 'none');
    leg.hidden = true;
    return;
  }
  map.getSource('imagery').setTiles([`${location.origin}/tiles/${r.id}/${kind}/{z}/{x}/{y}.png?scan_id=${r.latest_scan.id}`]);
  map.setLayoutProperty('imagery', 'visibility', 'visible');
  const ramps = {
    ndvi: ['linear-gradient(90deg,#A6611A,#DFC27D,#F5F5C8,#80CD78,#238B45,#00441B)', 'Bare (0)', 'Dense (0.9)'],
    canopy: ['linear-gradient(90deg,#F7FCF5,#C7E9C0,#74C476,#238B45,#003C1E)', '2 m', '30 m'],
  };
  if (ramps[kind]) {
    leg.hidden = false;
    leg.innerHTML = `<div class="legend-ramp" style="background:${ramps[kind][0]}"></div>
      <div class="legend-ramp-labels"><span>${ramps[kind][1]}</span><span>${ramps[kind][2]}</span></div>`;
  } else leg.hidden = true;
}

function highlight(segmentId) {
  if (!map) return;
  map.setFilter('seg-focus', ['==', ['get', 'id'], segmentId || '']);
}

function syncSelectionLayer() {
  map?.setFilter('seg-selected', ['in', ['get', 'id'], ['literal', [...state.selection]]]);
  const foot = viewEl.querySelector('#sel-foot');
  if (foot) foot.outerHTML = selectionFooter();
  bindFooter();
}

// Shift + drag draws a box; visible, filtered segments inside it are added to the selection.
function setupBoxSelect() {
  const canvas = map.getCanvasContainer();
  let start = null, box = null;
  const pos = e => { const r = canvas.getBoundingClientRect(); return new maplibregl.Point(e.clientX - r.left - canvas.clientLeft, e.clientY - r.top - canvas.clientTop); };
  canvas.addEventListener('mousedown', e => {
    if (!(e.shiftKey && e.button === 0)) return;
    map.dragPan.disable();
    start = pos(e);
    e.preventDefault();
    const move = ev => {
      const cur = pos(ev);
      if (!box) { box = document.createElement('div'); box.className = 'boxdraw'; canvas.appendChild(box); }
      const minX = Math.min(start.x, cur.x), minY = Math.min(start.y, cur.y);
      box.style.transform = `translate(${minX}px, ${minY}px)`;
      box.style.width = `${Math.abs(cur.x - start.x)}px`;
      box.style.height = `${Math.abs(cur.y - start.y)}px`;
      box.style.left = '0'; box.style.top = '0';
    };
    const up = ev => {
      document.removeEventListener('mousemove', move);
      document.removeEventListener('mouseup', up);
      map.dragPan.enable();
      if (box) { box.remove(); box = null; }
      const end = pos(ev);
      if (Math.abs(end.x - start.x) < 4 || Math.abs(end.y - start.y) < 4) return;
      const feats = map.queryRenderedFeatures([start, end], { layers: ['seg', 'seg-lowconf'] });
      feats.forEach(f => state.selection.add(f.properties.id));
      toast(`${new Set(feats.map(f => f.properties.id)).size} segments added to the selection`);
      syncSelectionLayer();
      if (!currentDetail) renderList();
    };
    document.addEventListener('mousemove', move);
    document.addEventListener('mouseup', up);
  });
}

// ------------------------------------------------------------------ list

function selectionFooter() {
  const n = state.selection.size;
  if (!n) return `<div class="side-foot" id="sel-foot"><span class="grow">Tick segments, or shift-drag on the map, to plan a work order.</span></div>`;
  return `<div class="side-foot" id="sel-foot">
    <span class="grow"><b>${n}</b> segment${n === 1 ? '' : 's'} selected</span>
    <button class="btn btn-sm btn-quiet" data-act="clear-sel">Clear</button>
    ${can('planner') ? '<button class="btn btn-sm btn-primary" data-act="create-wo">Create work order</button>' : ''}
  </div>`;
}

function bindFooter() {
  viewEl.querySelector('[data-act=clear-sel]')?.addEventListener('click', () => {
    state.selection.clear(); syncSelectionLayer(); if (!currentDetail) renderList();
  });
  viewEl.querySelector('[data-act=create-wo]')?.addEventListener('click', createWorkOrderFromSelection);
}

async function renderList() {
  const side = viewEl?.querySelector('#side');
  if (!side || !map) return;
  const f = state.filters;
  const b = map.getBounds();
  const params = new URLSearchParams({ bbox: [b.getWest(), b.getSouth(), b.getEast(), b.getNorth()].map(v => v.toFixed(5)).join(','),
    band: f.bands.join(','), limit: '150', sort: 'risk' });
  if (f.feeder) params.set('feeder', f.feeder);
  if (f.vclass) params.set('vclass', f.vclass);
  if (f.confidence) params.set('confidence', f.confidence);
  if (f.changed) params.set('changed', 'true');
  if (f.q) params.set('q', f.q);
  const req = ++listReq;
  if (!side.querySelector('.seglist')) side.innerHTML = '<div class="loading">Loading segments…</div>';
  let data;
  try { data = await api(`regions/${mapRegion}/segments?${params}`); } catch (e) { return toastError(e); }
  if (req !== listReq || currentDetail) return;
  const items = data.items;
  side.innerHTML = `
    <div class="side-head">
      <div class="row"><h2>Riskiest in view</h2><span class="muted small">${fmtNum(data.total)} segments, ${fmtNum(data.km, 1)} km</span></div>
      ${f.bands.length < 4 || f.feeder || f.vclass || f.changed || f.q || f.confidence ? '<span class="small muted">Filters applied. Pan or zoom the map to change the area.</span>' : '<span class="small muted">Sorted by risk score. Pan or zoom the map to change the area.</span>'}
    </div>
    <div class="side-body">
      ${items.length ? `<ul class="seglist">${items.map(listItem).join('')}</ul>
        ${data.total > items.length ? `<div class="empty small">Showing the top ${items.length}. Zoom in or filter to see the rest.</div>` : ''}`
        : '<div class="empty">No segments match these filters in this area. Zoom out or clear a filter.</div>'}
    </div>
    ${selectionFooter()}`;
  side.querySelectorAll('.seglist li').forEach(li => {
    const id = li.dataset.id;
    li.addEventListener('click', ev => {
      if (ev.target.matches('input[type=checkbox]')) return;
      location.hash = `#/map/segment/${id}`;
    });
    li.addEventListener('mouseenter', () => highlight(id));
    li.addEventListener('mouseleave', () => highlight(null));
    li.querySelector('input').addEventListener('change', e => {
      e.target.checked ? state.selection.add(id) : state.selection.delete(id);
      li.classList.toggle('selected', e.target.checked);
      syncSelectionLayer();
    });
  });
  bindFooter();
}

function listItem(s) {
  const d = s.prev_score == null ? null : s.score - s.prev_score;
  const delta = d == null || Math.abs(d) < 0.5 ? '' :
    `<small class="${d > 0 ? 'score-up' : 'score-down'}">${d > 0 ? '+' : ''}${d.toFixed(0)} since last</small>`;
  const sel = state.selection.has(s.segment_id);
  return `<li data-id="${esc(s.segment_id)}" class="${sel ? 'selected' : ''}">
    <input type="checkbox" aria-label="Select ${esc(s.segment_id)}" ${sel ? 'checked' : ''}>
    <div>
      <div class="sid">${esc(s.segment_id)} ${bandHtml(s.band)}${s.confidence === 'low' ? ' <span class="pill pill-low-conf">Low confidence</span>' : ''}</div>
      <div class="meta">${esc(s.feeder_id)}, ${s.voltage_kv ? fmtNum(s.voltage_kv) + ' kV' : '–'}${s.h_p90 != null ? `, trees ~${Math.round(s.h_p90)} m` : ''}${s.dense_pct != null ? `, ${pct(s.dense_pct)} dense` : ''}</div>
    </div>
    <div class="score">${Math.floor(s.score)}${delta}</div>
  </li>`;
}

function markListHover(id) {
  viewEl?.querySelectorAll('.seglist li').forEach(li => li.classList.toggle('hover', li.dataset.id === id));
}

async function createWorkOrderFromSelection() {
  const n = state.selection.size;
  const fd = await dialogForm({
    title: 'Create work order',
    body: `<p class="muted small" style="margin:0">${n} segments. Adjacent segments (within the region's grouping distance) become one job.</p>
      <label>Title<input name="title" placeholder="e.g. MNK feeders, December cycle" maxlength="120"></label>
      <label>Notes for the crew<textarea name="notes" placeholder="Access, permits, landowner contacts"></textarea></label>`,
    submit: 'Create work order',
  });
  if (!fd) return;
  try {
    const r = await api(`regions/${mapRegion}/work-orders`, { method: 'POST',
      body: { segment_ids: [...state.selection], title: fd.get('title') || null, notes: fd.get('notes') || null } });
    state.selection.clear();
    toast(`Work order #${r.work_order.id} created as a draft`);
    location.hash = `#/work-orders/${r.work_order.id}`;
  } catch (e) { toastError(e); }
}

// ------------------------------------------------------------------ detail

const FACTOR_NAMES = { height: 'Tree height', density: 'Vegetation density', growth: 'Regrowth', time_since_trim: 'Time since trim', criticality: 'Line criticality' };

async function showDetail(id) {
  const side = viewEl.querySelector('#side');
  currentDetail = id;
  side.innerHTML = '<div class="loading">Loading segment…</div>';
  let d, hist;
  try {
    [d, hist] = await Promise.all([api(`segments/${id}`), api(`segments/${id}/history`)]);
  } catch (e) { side.innerHTML = `<div class="empty">${esc(e.message)}</div>`; return; }
  if (currentDetail !== id) return;
  highlight(id);
  const coords = d.segment.geojson.coordinates;
  const mid = coords[Math.floor(coords.length / 2)];
  if (!map.getBounds().contains(mid) || map.getZoom() < 14) map.easeTo({ center: mid, zoom: Math.max(map.getZoom(), 15), duration: 600 });

  const r = d.risk, m = d.metrics, s = d.segment;
  const cfgBands = { medium: 40, high: 70, critical: 85 };
  const compose = d.factors.filter(c => c.points > 0).sort((a, b) => FACTOR_ORDER.indexOf(a.factor) - FACTOR_ORDER.indexOf(b.factor));
  const prevScan = d.previous_scan;
  side.innerHTML = `
  <div class="side-body">
    <div class="detail">
      <div class="detail-head">
        <a class="btn btn-quiet btn-sm back" href="#/map">Back to list</a>
        <h2>${esc(s.segment_id)}</h2>
        <div class="muted small">${esc(s.feeder_id)}, ${s.voltage_kv ? fmtNum(s.voltage_kv) + ' kV' : 'voltage unknown'}, ${fmtNum(s.length_m)} m${s.in_fire_zone ? ', in a fire zone' : ''}</div>
      </div>

      <div class="detail-score">
        <div class="big-score">${Math.floor(r.score)}</div>
        <div>
          <div>${bandHtml(r.override_band || r.band)}${r.confidence === 'low' ? ' <span class="pill pill-low-conf">Low confidence</span>' : ''}</div>
          <div class="muted small">Risk score out of 100, scan ending ${fmtDate(d.scan.window_end)}</div>
        </div>
      </div>
      ${r.override_band ? `<div class="override-note">Set to <b>${bandLabel(r.override_band)}</b> by ${esc(r.override_by)}: “${esc(r.override_reason)}”. The model said ${bandLabel(r.band)}. Overrides expire at the next scan.</div>` : ''}
      ${r.confidence === 'low' ? `<div class="override-note">Only ${Math.round(m.valid_pct)}% of this corridor was cloud-free in this scan, so treat the score with care.</div>` : ''}
      <p class="explain">${esc(d.explanation || '')}</p>

      <div class="compose">
        <div class="section-title">How the score is built</div>
        <div class="compose-track" role="img" aria-label="Score composition: ${compose.map(c => `${FACTOR_NAMES[c.factor]} ${c.points} points`).join(', ')}">
          ${compose.map(c => `<div class="compose-cell f-${c.factor}" style="width:${c.points}%" title="${FACTOR_NAMES[c.factor]}: ${c.points} points">${c.points >= 7 ? Math.round(c.points) : ''}</div>`).join('')}
        </div>
        <div class="compose-axis">
          <span style="left:${cfgBands.medium}%;--c:${BAND_COLORS.medium}">Medium 40</span>
          <span style="left:${cfgBands.high}%;--c:${BAND_COLORS.high}">High 70</span>
          <span style="left:${cfgBands.critical}%;--c:${BAND_COLORS.critical}">85</span>
        </div>
        <table class="factor-table">
          ${d.factors.map(c => `<tr><td><span class="factor-swatch f-${c.factor}"></span></td>
            <td><b>${FACTOR_NAMES[c.factor]}</b><br><span class="muted small">${esc(c.detail || '')}</span></td>
            <td class="pts">${c.points} <span class="muted small">/ ${Math.round(c.weight * 100)}</span></td></tr>`).join('')}
        </table>
      </div>

      <div>
        <div class="section-title">Score over time</div>
        ${historyChart(hist)}
      </div>

      <div>
        <div class="section-title">Corridor imagery</div>
        <div class="tabs-inline" role="tablist">
          <button role="tab" aria-selected="true" data-chip="rgb">True colour</button>
          <button role="tab" aria-selected="false" data-chip="ndvi">Vegetation index</button>
        </div>
        <div class="chips2" id="chips" style="margin-top:10px"></div>
      </div>

      <div class="seg-actions">
        ${can('planner') ? `<button class="btn btn-sm" data-act="toggle-sel">${state.selection.has(id) ? 'Remove from selection' : 'Add to work order selection'}</button>
        <button class="btn btn-sm" data-act="override">${r.override_band ? 'Change override' : 'Override band'}</button>
        ${r.override_band ? '<button class="btn btn-sm btn-quiet" data-act="clear-override">Remove override</button>' : ''}` : ''}
        <a class="btn btn-sm" target="_blank" rel="noopener" href="https://www.google.com/maps?q=${s.cy},${s.cx}">Open in Google Maps</a>
      </div>

      <dl class="kv">
        <dt>Last trimmed</dt><dd>${d.last_trim ? `${fmtDate(d.last_trim.done_at)} (<a href="#/work-orders/${d.last_trim.id}">work order #${d.last_trim.id}</a>)` : 'No record'}</dd>
        <dt>Corridor</dt><dd>${d.corridor ? `${fmtNum(d.corridor.width_m, 0)} m wide, ${fmtNum(d.corridor.area_m2)} m²` : '–'}</dd>
        <dt>Voltage class</dt><dd>${esc(vclassLabel(s.vclass))}</dd>
        <dt>Mean NDVI</dt><dd>${m.ndvi_mean != null ? m.ndvi_mean.toFixed(2) : '–'}${m.d_ndvi_prev != null ? ` (${m.d_ndvi_prev >= 0 ? '+' : ''}${m.d_ndvi_prev.toFixed(2)} vs last clear scan)` : ''}</dd>
        <dt>Cloud-free</dt><dd>${m.valid_pct != null ? Math.round(m.valid_pct) + '% of corridor' : '–'}</dd>
        <dt>Work orders</dt><dd>${d.work_orders.length ? d.work_orders.map(w => `<a href="#/work-orders/${w.id}">#${w.id}</a> ${esc(w.status.replace('_', ' '))}`).join(', ') : 'None'}</dd>
      </dl>

      <div>
        <div class="section-title">Nearby segments</div>
        <ul class="seglist">${d.nearby.map(n => `<li data-id="${esc(n.segment_id)}" style="grid-template-columns:1fr auto">
          <div><span class="sid">${esc(n.segment_id)}</span> ${bandHtml(n.band)}<div class="meta">${esc(n.feeder_id)}</div></div>
          <div class="score">${Math.floor(n.score)}</div></li>`).join('')}</ul>
      </div>
    </div>
  </div>
  ${selectionFooter()}`;

  const chips = side.querySelector('#chips');
  const showChips = layer => {
    side.querySelectorAll('[data-chip]').forEach(b => b.setAttribute('aria-selected', b.dataset.chip === layer));
    chips.innerHTML = `
      ${prevScan ? `<figure><img alt="Corridor in the previous scan" src="${authUrl(`/api/v1/segments/${id}/chip?layer=${layer}&scan_id=${prevScan.id}`)}"><figcaption>Previous scan, ${fmtDate(prevScan.window_end)}${prevScan.status === 'degraded' ? ' (cloudy)' : ''}</figcaption></figure>` : '<figure><div class="empty small">No earlier scan</div></figure>'}
      <figure><img alt="Corridor in the current scan" src="${authUrl(`/api/v1/segments/${id}/chip?layer=${layer}&scan_id=${d.scan.id}`)}"><figcaption>This scan, ${fmtDate(d.scan.window_end)}</figcaption></figure>`;
  };
  showChips('rgb');
  side.querySelectorAll('[data-chip]').forEach(b => b.addEventListener('click', () => showChips(b.dataset.chip)));
  side.querySelectorAll('.seglist li').forEach(li => li.addEventListener('click', () => (location.hash = `#/map/segment/${li.dataset.id}`)));
  side.querySelector('[data-act=toggle-sel]')?.addEventListener('click', ev => {
    state.selection.has(id) ? state.selection.delete(id) : state.selection.add(id);
    ev.target.textContent = state.selection.has(id) ? 'Remove from selection' : 'Add to work order selection';
    syncSelectionLayer();
  });
  side.querySelector('[data-act=override]')?.addEventListener('click', () => overrideDialog(id, r));
  side.querySelector('[data-act=clear-override]')?.addEventListener('click', async () => {
    try { await api(`segments/${id}/override`, { method: 'DELETE' }); toast('Override removed'); await reloadSegments(); showDetail(id); }
    catch (e) { toastError(e); }
  });
  bindFooter();
}

const FACTOR_ORDER = ['height', 'density', 'growth', 'time_since_trim', 'criticality'];

async function overrideDialog(id, r) {
  const fd = await dialogForm({
    title: `Override band for ${id}`,
    body: `<label>Band<select name="band">${ALL_BANDS.map(b => `<option value="${b}" ${b === (r.override_band || r.band) ? 'selected' : ''}>${bandLabel(b)}</option>`).join('')}</select></label>
      <label>Reason (kept in the audit log)<textarea name="reason" required minlength="3" placeholder="e.g. Field visit 4 Nov: bamboo within 1 m of conductor">${esc(r.override_reason || '')}</textarea></label>
      <p class="muted small" style="margin:0">The override lasts until the next scan.</p>`,
    submit: 'Save override',
  });
  if (!fd) return;
  try {
    await api(`segments/${id}/override`, { method: 'POST', body: { band: fd.get('band'), reason: fd.get('reason') } });
    toast('Override saved');
    await reloadSegments();
    showDetail(id);
  } catch (e) { toastError(e); }
}

async function reloadSegments() {
  geo = await api(`regions/${mapRegion}/segments.geojson`);
  map.getSource('segments').setData(geo);
}

function historyChart(hist) {
  const pts = hist.filter(h => h.score != null);
  if (pts.length < 2) return '<div class="muted small">History appears after two scans.</div>';
  const W = 360, H = 130, L = 26, R = 8, T = 8, B = 22;
  const x = i => L + (i * (W - L - R)) / (pts.length - 1);
  const y = v => T + (1 - v / 100) * (H - T - B);
  const zones = [[85, 100, BAND_COLORS.critical], [70, 85, BAND_COLORS.high], [40, 70, BAND_COLORS.medium], [0, 40, BAND_COLORS.low]];
  const path = pts.map((p, i) => `${i ? 'L' : 'M'}${x(i).toFixed(1)},${y(p.score).toFixed(1)}`).join('');
  return `<div class="chart"><svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Risk score by scan: ${pts.map(p => `${fmtDate(p.window_end, { month: 'short' })} ${Math.floor(p.score)}`).join(', ')}">
    ${zones.map(([a, b, c]) => `<rect x="${L}" y="${y(b)}" width="${W - L - R}" height="${y(a) - y(b)}" fill="${c}" opacity="0.10"/>`).join('')}
    ${[40, 70, 85].map(v => `<line x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}" stroke="#D6DDD8"/><text x="${L - 5}" y="${y(v) + 4}" text-anchor="end">${v}</text>`).join('')}
    <path d="${path}" fill="none" stroke="#1D2B27" stroke-width="1.8"/>
    ${pts.map((p, i) => `<circle cx="${x(i)}" cy="${y(p.score)}" r="3.6" fill="${p.confidence === 'low' ? '#fff' : BAND_COLORS[p.band]}" stroke="${p.confidence === 'low' ? '#9AA6A1' : '#1D2B27'}" stroke-width="1.2"><title>${fmtDate(p.window_end)}: ${Math.floor(p.score)} (${p.band}${p.confidence === 'low' ? ', cloudy' : ''})</title></circle>
      <text x="${x(i)}" y="${H - 5}" text-anchor="middle">${fmtDate(p.window_end, { month: 'short' })}</text>`).join('')}
  </svg></div><div class="muted small">Hollow points: scan was too cloudy over this corridor to be confident.</div>`;
}
