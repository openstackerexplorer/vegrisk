// Dashboard: management summary of risk, trend, feeders, cost and scan health.
import { api, BAND_COLORS, esc, fmtDate, fmtMoney, fmtNum, pill, region, state } from './core.js';

export async function renderDashboard(view) {
  view.innerHTML = '<div class="loading">Loading dashboard…</div>';
  const r = region();
  let d;
  try { d = await api(`regions/${r.id}/dashboard`); }
  catch (e) { view.innerHTML = `<div class="page"><div class="panel empty">${esc(e.message)}</div></div>`; return; }
  const [alerts, wos] = await Promise.all([api(`regions/${r.id}/alerts`), api(`regions/${r.id}/work-orders`)]);
  const k = d.kpis;
  const delta = k.change_km;
  const openTotal = k.open_work_orders.reduce((a, w) => a + w.n, 0);
  const openKm = k.open_work_orders.reduce((a, w) => a + w.km, 0);
  const cmpScan = d.trend.find(t => t.scan_id === k.compared_to_scan);

  view.innerHTML = `
  <div class="page">
    <div class="page-head">
      <div>
        <h1>${esc(r.name)}</h1>
        <p>Scan ending ${fmtDate(d.scan.window_end)}. ${fmtNum(k.network_km, 0)} km of line in ${fmtNum(k.segments)} segments.</p>
      </div>
      <a class="btn" href="#/map">Open the risk map</a>
    </div>

    <section class="kpis" aria-label="Key figures">
      <div class="kpi kpi-lead">
        <span class="kpi-label">High and critical risk</span>
        <span class="kpi-value">${fmtNum(k.high_critical_km, 1)}<small>km</small></span>
        <span class="kpi-delta" style="color:${delta == null ? '#B9C6C0' : delta > 0 ? '#F2A27A' : '#9FD3B0'}">
          ${delta == null ? 'First complete scan' : `${delta > 0 ? 'Up' : 'Down'} ${fmtNum(Math.abs(delta), 1)} km since ${fmtDate(cmpScan?.window_end, { day: 'numeric', month: 'short' })}`}</span>
      </div>
      <div class="kpi">
        <span class="kpi-label">Estimated clearing cost</span>
        <span class="kpi-value">${fmtMoney(k.estimated_clearing_cost, k.currency).replace(/ (lakh|crore)/, '<small>$1</small>')}</span>
        <span class="kpi-delta muted">High and critical spans not yet in a work order</span>
      </div>
      <div class="kpi">
        <span class="kpi-label">Open work orders</span>
        <span class="kpi-value">${openTotal}</span>
        <span class="kpi-delta muted">${fmtNum(openKm, 1)} km of line</span>
      </div>
      <div class="kpi">
        <span class="kpi-label">Clearings verified, last 90 days</span>
        <span class="kpi-value">${k.verified_90d.n}</span>
        <span class="kpi-delta muted">${fmtNum(k.verified_90d.km, 1)} km confirmed by imagery or supervisor</span>
      </div>
      <div class="kpi">
        <span class="kpi-label">Coverage</span>
        <span class="kpi-value">${fmtNum(k.coverage_pct, 0)}<small>%</small></span>
        <span class="kpi-delta muted">Segments with a confident score</span>
      </div>
      <div class="kpi">
        <span class="kpi-label">Weather alerts</span>
        <span class="kpi-value" style="color:${k.active_alerts ? '#5B3FA0' : 'inherit'}">${k.active_alerts}</span>
        <span class="kpi-delta muted">Feeders with storms forecast in 72 h</span>
      </div>
    </section>

    <div class="grid-2">
      <section class="panel">
        <div class="panel-head"><h2>Risky line by scan</h2>
          <div class="legend-inline">${['critical', 'high', 'medium'].map(b => `<span class="band band-${b}">${b[0].toUpperCase() + b.slice(1)}</span>`).join('')}</div></div>
        ${trendChart(d.trend)}
        <p class="muted small" style="margin:8px 0 0">Kilometres of line in each band. Hatched scans were cloudy (monsoon), so more segments were scored with low confidence.</p>
      </section>
      <section class="panel">
        <div class="panel-head"><h2>Feeders with the most risky line</h2><span class="muted small">km high + critical</span></div>
        <div class="feeder-bars">${feederBars(d.by_feeder)}</div>
      </section>
    </div>

    <div class="grid-2e">
      <section class="panel">
        <div class="panel-head"><h2>Weather alerts</h2><span class="muted small">Next 72 hours</span></div>
        ${alerts.length ? `<table><thead><tr><th>Feeder</th><th>Level</th><th class="num">Segments</th><th class="num">Gusts</th><th class="num">Rain / 24 h</th></tr></thead><tbody>
          ${alerts.map(a => `<tr><td><a href="#/map" data-feeder="${esc(a.feeder_id)}">${esc(a.feeder_id)}</a></td>
            <td>${['', 'Watch', 'Warning', 'Severe'][a.severity]}</td><td class="num">${a.segment_count}</td>
            <td class="num">${fmtNum(a.gust_kmh)} km/h</td><td class="num">${fmtNum(a.rain_mm_24h)} mm</td></tr>`).join('')}</tbody></table>`
          : '<div class="empty">No feeders are under a weather alert.</div>'}
      </section>
      <section class="panel">
        <div class="panel-head"><h2>Work in progress</h2><a href="#/work-orders" class="small">All work orders</a></div>
        ${wos.length ? `<table><thead><tr><th>Work order</th><th>Status</th><th class="num">Line</th></tr></thead><tbody>
          ${wos.slice(0, 6).map(w => `<tr><td><a href="#/work-orders/${w.id}">#${w.id} ${esc(w.title)}</a></td><td>${pill(w.status)}</td>
            <td class="num">${fmtNum((w.length_m || 0) / 1000, 1)} km</td></tr>`).join('')}</tbody></table>`
          : '<div class="empty">No work orders yet. Select segments on the map to plan one.</div>'}
      </section>
    </div>

    <section class="panel">
      <div class="panel-head"><h2>Scan health</h2><span class="muted small">Sentinel-2 composites, newest first</span></div>
      <div style="overflow-x:auto"><table>
        <thead><tr><th>Window</th><th>Status</th><th class="num">Scenes</th><th class="num">Cloud cover</th><th class="num">Low-confidence segments</th><th class="num">Run time</th></tr></thead>
        <tbody>${d.scans.map(s => `<tr><td>${fmtDate(s.window_start)} to ${fmtDate(s.window_end)}</td><td>${pill(s.status)}</td>
          <td class="num">${s.scene_count ?? '–'}</td><td class="num">${s.cloud_pct != null ? fmtNum(s.cloud_pct, 0) + '%' : '–'}</td>
          <td class="num">${s.low_conf_share != null ? fmtNum(100 * s.low_conf_share, 0) + '%' : '–'}</td>
          <td class="num">${s.runtime_s != null ? fmtNum(s.runtime_s, 1) + ' s' : '–'}</td></tr>`).join('')}</tbody>
      </table></div>
      <p class="muted small" style="margin:8px 0 0">A scan is marked degraded when more than ${Math.round(100 * 0.2)}% of segments are under cloud. The map keeps showing the last complete scan until a better one arrives.</p>
    </section>
  </div>`;

  view.querySelectorAll('[data-feeder]').forEach(el => el.addEventListener('click', ev => {
    ev.preventDefault();
    state.filters.feeder = el.dataset.feeder;
    location.hash = '#/map';
  }));
}

function trendChart(trend) {
  if (!trend.length) return '<div class="empty">No scans yet.</div>';
  const W = 640, H = 240, L = 40, R = 10, T = 14, B = 30;
  const tot = t => t.bands_km.critical + t.bands_km.high + t.bands_km.medium;
  const max = Math.max(...trend.map(tot)) * 1.1 || 1;
  const step = (W - L - R) / trend.length;
  const bw = Math.min(56, step * 0.62);
  const y = v => T + (1 - v / max) * (H - T - B);
  const ticks = niceTicks(max);
  const bars = trend.map((t, i) => {
    const x = L + i * step + (step - bw) / 2;
    let acc = 0;
    const cells = ['medium', 'high', 'critical'].map(b => {
      const v = t.bands_km[b];
      const y0 = y(acc), y1 = y(acc + v);
      acc += v;
      return `<rect x="${x}" y="${y1}" width="${bw}" height="${Math.max(0, y0 - y1)}" fill="${t.status === 'degraded' ? `url(#hatch-${b})` : BAND_COLORS[b]}"><title>${b}: ${v.toFixed(1)} km</title></rect>`;
    }).join('');
    const hc = t.high_critical_km;
    return `${cells}
      <text x="${x + bw / 2}" y="${y(acc) - 5}" text-anchor="middle" style="fill:#1D2B27;font-weight:500">${hc.toFixed(0)}</text>
      <text x="${x + bw / 2}" y="${H - 10}" text-anchor="middle">${fmtDate(t.window_end, { month: 'short', year: '2-digit' })}</text>`;
  }).join('');
  const hatch = b => `<pattern id="hatch-${b}" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
      <rect width="6" height="6" fill="${BAND_COLORS[b]}" opacity="0.35"/><line x1="0" y1="0" x2="0" y2="6" stroke="${BAND_COLORS[b]}" stroke-width="3"/></pattern>`;
  return `<div class="chart"><svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Kilometres of medium, high and critical risk line for each scan">
    <defs>${['medium', 'high', 'critical'].map(hatch).join('')}</defs>
    ${ticks.map(v => `<line x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}" stroke="#E6EBE7"/><text x="${L - 6}" y="${y(v) + 4}" text-anchor="end">${v}</text>`).join('')}
    <text x="${L - 6}" y="${T - 2}" text-anchor="end">km</text>
    ${bars}
  </svg></div><p class="muted small" style="margin:4px 0 0">Number above each bar: km in high or critical.</p>`;
}

function niceTicks(max) {
  const raw = max / 4;
  const p = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 5, 10].map(m => m * p).find(s => s >= raw);
  const out = [];
  for (let v = 0; v <= max; v += step) out.push(Math.round(v));
  return out;
}

function feederBars(rows) {
  if (!rows.length) return '<div class="empty">No feeders have high or critical segments.</div>';
  const max = Math.max(...rows.map(r => r.km));
  return rows.map(r => `
    <div class="feeder-bar" data-feeder="${esc(r.feeder_id)}" role="link" tabindex="0" title="${esc(r.feeder_id)}: ${r.high_critical_km} of ${r.km} km high or critical">
      <span class="fb-name">${esc(r.feeder_id)}</span>
      <span class="fb-track" style="width:${(100 * r.km / max).toFixed(1)}%">
        <span class="fb-hc" style="width:${(100 * r.high_critical_km / r.km).toFixed(1)}%"></span>
        <span class="fb-c" style="width:${(100 * r.critical_km / r.km).toFixed(1)}%"></span>
      </span>
      <span class="num">${fmtNum(r.high_critical_km, 1)}</span>
    </div>`).join('') + `<p class="muted small" style="margin:6px 0 0">Bar length is the feeder's total length; the coloured part is high (orange) and critical (red). Click a feeder to see it on the map.</p>`;
}
