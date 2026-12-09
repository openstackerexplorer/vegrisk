"""P3 - Risk scoring (spec F3).

Risk = 100 * (wH*H + wD*D + wG*G + wT*T + wC*C), every factor normalised to 0..1.
Deterministic and explainable: each factor is stored, so the UI can say why a
segment scored high. Weights and thresholds come from the region config.
"""
from __future__ import annotations

import logging
from datetime import date, datetime

from shapely.geometry import shape

from ..db import finish_run, now_iso, one, start_run, tx

log = logging.getLogger(__name__)

FACTORS = ("height", "density", "growth", "time_since_trim", "criticality")
COLS = {"height": "f_height", "density": "f_density", "growth": "f_growth",
        "time_since_trim": "f_time", "criticality": "f_crit"}
BANDS = ("low", "medium", "high", "critical")


def band_for(score: float, bands: dict) -> str:
    if score >= bands["critical"]:
        return "critical"
    if score >= bands["high"]:
        return "high"
    if score >= bands["medium"]:
        return "medium"
    return "low"


def _months_between(a: date, b: date) -> float:
    return (b - a).days / 30.4


def factors_for(m: dict, seg: dict, last_trim: date | None, scan_end: date, cfg: dict) -> dict:
    sc = cfg["scoring"]
    vclass = seg["vclass"]
    h = m.get("h_p90")
    H = 0.0 if h is None else min(max(h, 0) / sc["clearance_height_m"][vclass], 1.0)
    d = m.get("dense_pct")
    D = 0.0 if d is None else min(max(d, 0.0), 1.0)
    g = m.get("d_ndvi_prev")
    cap = sc["growth_cap_ndvi"]
    G = 0.0 if g is None else min(max(g, 0.0), cap) / cap
    if last_trim is None:
        T = sc["unknown_trim_value"]
    else:
        T = min(max(_months_between(last_trim, scan_end), 0) / sc["trim_cycle_months"], 1.0)
    C = sc["criticality"][vclass] + (sc["fire_zone_bonus"] if seg.get("in_fire_zone") else 0.0)
    C = min(C, 1.0)
    return {"height": H, "density": D, "growth": G, "time_since_trim": T, "criticality": C}


def score_from_factors(f: dict, weights: dict) -> float:
    return round(100.0 * sum(weights[k] * f[k] for k in FACTORS), 1)


def last_trim_dates(con, region_id: str, upto: date) -> dict[str, date]:
    out: dict[str, date] = {}
    for sid, done in con.execute("""
            SELECT ws.segment_id, MAX(w.done_at) FROM work_orders w
            JOIN work_order_segments ws ON ws.work_order_id=w.id
            WHERE w.region_id=? AND w.status IN ('done','verified') AND w.done_at IS NOT NULL
            GROUP BY ws.segment_id""", (region_id,)):
        d = date.fromisoformat(done[:10])
        if d <= upto:
            out[sid] = d
    return out


def score_scan(con, cfg: dict, scan_id: int) -> dict:
    region_id = cfg["id"]
    run_id = start_run(con, region_id, "score")
    try:
        scan = one(con, "SELECT * FROM scans WHERE id=?", (scan_id,))
        if not scan:
            raise ValueError(f"scan {scan_id} not found")
        scan_end = date.fromisoformat(scan["window_end"][:10])
        sc = cfg["scoring"]
        low_thr = cfg["scan"]["low_confidence_valid_pct"]
        segs = {r["segment_id"]: dict(r) for r in con.execute(
            "SELECT segment_id, vclass, in_fire_zone FROM segments WHERE region_id=?", (region_id,))}
        trims = last_trim_dates(con, region_id, scan_end)
        # Re-scoring the same scan keeps manual overrides; a new scan starts without them.
        overrides = {r[0]: r[1:] for r in con.execute(
            """SELECT segment_id, override_band, override_reason, override_by, override_at FROM segment_risk
               WHERE scan_id=? AND override_band IS NOT NULL""", (scan_id,))}
        out_rows = []
        counts = {b: 0 for b in BANDS}
        for m in con.execute("SELECT * FROM segment_metrics WHERE scan_id=?", (scan_id,)):
            m = dict(m)
            seg = segs.get(m["segment_id"])
            if seg is None:
                continue
            f = factors_for(m, seg, trims.get(m["segment_id"]), scan_end, cfg)
            s = score_from_factors(f, sc["weights"])
            b = band_for(s, sc["bands"])
            conf = "low" if (m["valid_pct"] or 0) < low_thr else "ok"
            counts[b] += 1
            ov = overrides.get(m["segment_id"], (None, None, None, None))
            out_rows.append((scan_id, m["segment_id"], sc["version"], s, b, f["height"], f["density"], f["growth"],
                             f["time_since_trim"], f["criticality"], conf, *ov))
        with tx(con):
            con.execute("DELETE FROM segment_risk WHERE scan_id=?", (scan_id,))
            con.executemany("""INSERT INTO segment_risk(scan_id, segment_id, scoring_version, score, band, f_height,
                               f_density, f_growth, f_time, f_crit, confidence, override_band, override_reason,
                               override_by, override_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", out_rows)
        summary = {"scan_id": scan_id, "scored": len(out_rows), "bands": counts, "version": sc["version"]}
        finish_run(con, run_id, "complete", str(summary))
        return summary
    except Exception as e:
        finish_run(con, run_id, "failed", repr(e))
        raise


# ---------------------------------------------------------------- explanations

LABELS = {
    "height": "tall trees",
    "density": "dense vegetation",
    "growth": "fast regrowth",
    "time_since_trim": "time since last trim",
    "criticality": "line criticality",
}


def explain(risk: dict, metrics: dict, cfg: dict) -> list[dict]:
    """Top 3 contributing factors, in points of the 0-100 score, with plain-language detail."""
    w = cfg["scoring"]["weights"]
    contrib = []
    for k in FACTORS:
        v = risk.get(COLS[k]) or 0.0
        pts = round(100 * w[k] * v, 1)
        detail = ""
        if k == "height" and metrics.get("h_p90") is not None:
            detail = f"canopy ~{metrics['h_p90']:.0f} m (90th pct, corridor + fall-in)"
        elif k == "density" and metrics.get("dense_pct") is not None:
            detail = f"{100 * metrics['dense_pct']:.0f}% of corridor with NDVI > {cfg['scan']['dense_ndvi']}"
        elif k == "growth" and metrics.get("d_ndvi_prev") is not None:
            detail = f"NDVI {metrics['d_ndvi_prev']:+.2f} since previous scan"
        elif k == "time_since_trim":
            lt = risk.get("_last_trim")
            detail = f"last trimmed {lt}" if lt else "no trim on record (assumed mid-cycle)"
        elif k == "criticality":
            detail = "voltage class" + (" + fire zone" if risk.get("_fire") else "")
        contrib.append({"factor": k, "label": LABELS[k], "value": round(v, 3), "weight": w[k],
                        "points": pts, "detail": detail})
    contrib.sort(key=lambda c: -c["points"])
    return contrib


def summary_sentence(risk: dict, contrib: list[dict]) -> str:
    band = (risk.get("override_band") or risk["band"]).capitalize()
    top = [c for c in contrib if c["points"] > 0][:2]
    if not top:
        return f"{band} risk."
    parts = [f"{c['label']} ({c['detail']})" if c["detail"] else c["label"] for c in top]
    return f"{band} because of " + " and ".join(parts) + "."
