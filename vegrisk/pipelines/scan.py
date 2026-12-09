"""P2 - Vegetation scan (spec F2).

For a scan window: build a cloud-free NDVI composite over the corridor
envelope, compute per-segment zonal statistics in the core corridor, compare
with the previous scan and the same month last year, apply the quality gate,
auto-verify completed work orders, then score (P3).
"""
from __future__ import annotations

import logging
import time
from datetime import date, datetime, timedelta

import numpy as np

from ..config import region_data_dir
from ..db import finish_run, now_iso, one, start_run, tx
from ..geo import loads_wkb
from ..raster import zonal_stats
from ..sources import imagery_source
from .network import corridor_envelope, load_corridors

log = logging.getLogger(__name__)


def _d(s: str | None) -> date | None:
    if not s:
        return None
    return datetime.fromisoformat(s[:19]).date() if "T" in s else date.fromisoformat(s[:10])


def completed_clearings(con, region_id: str, upto: date) -> list:
    """Core corridors of work orders done before `upto` (used by the demo imagery model)."""
    rows = con.execute("""
        SELECT c.geom_utm, w.done_at FROM work_orders w
        JOIN work_order_segments ws ON ws.work_order_id = w.id
        JOIN corridors c ON c.segment_id = ws.segment_id AND c.kind = 'core'
        WHERE w.region_id=? AND w.status IN ('done','verified') AND w.done_at IS NOT NULL""", (region_id,)).fetchall()
    out = []
    for g, done in rows:
        d = _d(done)
        if d and d <= upto:
            out.append((loads_wkb(g), d))
    return out


def run_scan(con, cfg: dict, window_end: date | None = None, score: bool = True) -> dict:
    region_id, epsg = cfg["id"], cfg["_epsg"]
    sc = cfg["scan"]
    window_end = window_end or date.today()
    window_start = window_end - timedelta(days=sc["window_days"])
    run_id = start_run(con, region_id, "scan")
    t0 = time.time()
    cur = con.execute("""INSERT INTO scans(region_id, window_start, window_end, status, started_at)
                         VALUES (?,?,?,?,?)""", (region_id, window_start.isoformat(), window_end.isoformat(),
                                                  "running", now_iso()))
    scan_id = cur.lastrowid
    con.commit()
    try:
        env = corridor_envelope(con, region_id)
        out_dir = region_data_dir(region_id) / "scans"
        comp = imagery_source(cfg)(cfg, epsg, env, 10.0, window_start, window_end, out_dir,
                                   clearings=completed_clearings(con, region_id, window_end))

        ids, polys = load_corridors(con, region_id, "core")
        st = zonal_stats(comp["ndvi_path"], polys, threshold=sc["dense_ndvi"])
        valid_pct = np.where(st["total"] > 0, 100.0 * st["valid"] / np.maximum(st["total"], 1), 0.0)

        prev = one(con, """SELECT id FROM scans WHERE region_id=? AND status IN ('complete','degraded')
                           AND window_end < ? ORDER BY window_end DESC LIMIT 1""", (region_id, window_end.isoformat()))
        ly = window_end - timedelta(days=365)
        yoy = one(con, """SELECT id FROM scans WHERE region_id=? AND status IN ('complete','degraded')
                          AND window_end BETWEEN ? AND ? ORDER BY ABS(julianday(window_end) - julianday(?)) LIMIT 1""",
                  (region_id, (ly - timedelta(days=20)).isoformat(), (ly + timedelta(days=20)).isoformat(), ly.isoformat()))

        thr = sc["low_confidence_valid_pct"]

        def prior(scan):
            if not scan:
                return {}
            return {r[0]: r[1] for r in con.execute(
                "SELECT segment_id, ndvi_mean FROM segment_metrics WHERE scan_id=? AND valid_pct >= ?",
                (scan["id"], thr))}

        def latest_confident_before(end: date):
            """Per segment, NDVI from the most recent earlier scan where it was cloud-free enough.
            Comparing against a cloudy scan would fake growth or decline."""
            out = {}
            for sid_, nd in con.execute("""
                    SELECT m.segment_id, m.ndvi_mean FROM segment_metrics m JOIN scans s ON s.id=m.scan_id
                    WHERE s.region_id=? AND s.status IN ('complete','degraded') AND s.window_end < ?
                      AND m.valid_pct >= ? AND m.ndvi_mean IS NOT NULL
                    ORDER BY s.window_end""", (region_id, end.isoformat(), thr)):
                out[sid_] = nd
            return out

        prev_ndvi, yoy_ndvi = latest_confident_before(window_end), prior(yoy)
        static = {r[0]: (r[1], r[2]) for r in con.execute(
            "SELECT s.segment_id, h_p90, h_max FROM segment_static s JOIN segments g USING(segment_id) WHERE g.region_id=?",
            (region_id,))}

        rows = []
        low_conf = 0
        for i, sid in enumerate(ids):
            m = st["mean"][i]
            m = None if np.isnan(m) else float(m)
            f = st["frac"][i]
            f = None if np.isnan(f) else float(f)
            vp = float(valid_pct[i])
            if vp < sc["low_confidence_valid_pct"]:
                low_conf += 1
            pv, yv = prev_ndvi.get(sid), yoy_ndvi.get(sid)
            h = static.get(sid, (None, None))
            rows.append((scan_id, sid, m, f, vp, h[0], h[1],
                         None if (m is None or pv is None) else m - pv,
                         None if (m is None or yv is None) else m - yv))

        share = low_conf / max(len(ids), 1)
        status = "degraded" if share > sc["degraded_low_conf_share"] else "complete"
        with tx(con):
            con.executemany("""INSERT OR REPLACE INTO segment_metrics(scan_id, segment_id, ndvi_mean, dense_pct, valid_pct,
                               h_p90, h_max, d_ndvi_prev, d_ndvi_yoy) VALUES (?,?,?,?,?,?,?,?,?)""", rows)
            con.execute("""UPDATE scans SET status=?, scene_count=?, cloud_pct=?, ndvi_path=?, rgb_path=?,
                           window_start=?, low_conf_share=?, finished_at=?, runtime_s=? WHERE id=?""",
                        (status, comp["scene_count"], comp["cloud_pct"], comp["ndvi_path"], comp["rgb_path"],
                         comp["window_start"].isoformat(), share, now_iso(), round(time.time() - t0, 1), scan_id))

        verified = auto_verify_work_orders(con, cfg, scan_id, window_end)
        summary = {"scan_id": scan_id, "status": status, "segments": len(ids), "low_conf_share": round(share, 3),
                   "scenes": comp["scene_count"], "verified_work_orders": verified}
        if score:
            from .score import score_scan
            summary["scoring"] = score_scan(con, cfg, scan_id)
        summary["runtime_s"] = round(time.time() - t0, 1)
        finish_run(con, run_id, "complete" if status == "complete" else "degraded", str(summary))
        return summary
    except Exception as e:
        con.execute("UPDATE scans SET status='failed', error=?, finished_at=? WHERE id=?", (repr(e), now_iso(), scan_id))
        con.commit()
        finish_run(con, run_id, "failed", repr(e))
        raise


def auto_verify_work_orders(con, cfg: dict, scan_id: int, scan_end: date) -> int:
    """'done' work orders become 'verified' when this scan shows the corridor was cleared:
    dense-vegetation share fell by at least `verify_density_drop` versus the baseline."""
    drop_needed = cfg["work_orders"]["verify_density_drop"]
    n = 0
    for wo in con.execute("SELECT * FROM work_orders WHERE region_id=? AND status='done'", (cfg["id"],)).fetchall():
        done = _d(wo["done_at"])
        if not done or done > scan_end:
            continue
        pairs = con.execute("""SELECT ws.baseline_dense_pct b, m.dense_pct a FROM work_order_segments ws
                               JOIN segment_metrics m ON m.segment_id=ws.segment_id AND m.scan_id=?
                               WHERE ws.work_order_id=?""", (scan_id, wo["id"])).fetchall()
        drops = [p["b"] - p["a"] for p in pairs if p["b"] is not None and p["a"] is not None]
        eligible = [p for p in pairs if p["b"] is not None and p["b"] >= drop_needed]
        if not eligible or not drops:
            continue
        cleared = sum(1 for p in eligible if p["a"] is not None and p["b"] - p["a"] >= drop_needed)
        if cleared / len(eligible) >= 0.6:
            con.execute("UPDATE work_orders SET status='verified', verified_at=?, verified_by='scan' WHERE id=?",
                        (scan_end.isoformat(), wo["id"]))
            n += 1
    con.commit()
    return n
