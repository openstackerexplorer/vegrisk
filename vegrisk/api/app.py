"""VegRisk REST API (spec 7.2) and the web app's static files.

Run:  python -m vegrisk.cli serve   (or: uvicorn vegrisk.api.app:app)
Docs: /docs (OpenAPI)
"""
from __future__ import annotations

import json
import os
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Literal, Optional

from fastapi import Depends, FastAPI, File, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .. import __version__
from ..auth import ROLES, can, can_see_region, create_user, login, logout, user_for_token
from ..config import ROOT, list_region_configs, region_data_dir, save_overrides
from ..db import audit, get_con, one, rows, scored_scan, tx
from ..geo import loads_wkb
from ..pipelines.score import COLS, explain, summary_sentence
from ..pipelines.workorders import (STATUSES, TRANSITIONS, create_work_order, export_csv, export_pdf,
                                    set_status, work_order_rows)
from ..raster import EMPTY_TILE, render_chip, render_tile
from ..regions import ensure_region, get_region_cfg
from . import jobs

from contextlib import asynccontextmanager


@asynccontextmanager
async def lifespan(_app):
    con = get_con()
    for rid in list_region_configs():
        try:
            ensure_region(con, rid)
        except Exception as e:  # a broken config should not stop the API
            print(f"region {rid}: {e}")
    yield


app = FastAPI(title="VegRisk API", version=__version__, lifespan=lifespan,
              description="Vegetation risk scoring along power-line corridors (MVP).")
API = "/api/v1"
BAND_ORDER = {"low": 0, "medium": 1, "high": 2, "critical": 3}


# ---------------------------------------------------------------- auth

def current_user(authorization: Optional[str] = Header(None), token: Optional[str] = Query(None)) -> dict:
    t = None
    if authorization and authorization.lower().startswith("bearer "):
        t = authorization[7:]
    t = t or token
    if not t:
        raise HTTPException(401, "not signed in")
    u = user_for_token(get_con(), t)
    if not u:
        raise HTTPException(401, "session expired")
    return u


def need(user: dict, role: str):
    if not can(user, role):
        raise HTTPException(403, f"requires role '{role}' or higher")


def region_cfg(region_id: str, user: dict) -> dict:
    if not can_see_region(user, region_id):
        raise HTTPException(403, "no access to this region")
    con = get_con()
    if not one(con, "SELECT id FROM regions WHERE id=?", (region_id,)):
        raise HTTPException(404, "region not found")
    return get_region_cfg(con, region_id)


def seg_region(segment_id: str, user: dict) -> tuple[dict, dict]:
    s = one(get_con(), "SELECT * FROM segments WHERE segment_id=?", (segment_id,))
    if not s:
        raise HTTPException(404, "segment not found")
    return s, region_cfg(s["region_id"], user)


class LoginIn(BaseModel):
    email: str
    password: str


@app.post(f"{API}/auth/login")
def api_login(body: LoginIn):
    con = get_con()
    tok = login(con, body.email, body.password)
    if not tok:
        raise HTTPException(401, "wrong email or password")
    return {"token": tok, "user": user_for_token(con, tok)}


@app.get(f"{API}/auth/me")
def api_me(user=Depends(current_user)):
    return user


@app.post(f"{API}/auth/logout")
def api_logout(authorization: Optional[str] = Header(None)):
    if authorization and authorization.lower().startswith("bearer "):
        logout(get_con(), authorization[7:])
    return {"ok": True}


@app.get(f"{API}/health")
def health():
    return {"ok": True, "version": __version__}


# ---------------------------------------------------------------- regions

def _public_cfg(cfg: dict) -> dict:
    c = json.loads(json.dumps(cfg))
    c.get("weather", {}).pop("open_meteo_api_key", None)
    if c.get("notifications", {}).get("smtp"):
        c["notifications"]["smtp"] = {"configured": True}
    return c


@app.get(f"{API}/regions")
def api_regions(user=Depends(current_user)):
    con = get_con()
    out = []
    for r in con.execute("SELECT id, name, crs_epsg, bbox_json, config_json FROM regions ORDER BY name"):
        if not can_see_region(user, r["id"]):
            continue
        cfg = json.loads(r["config_json"])
        s = scored_scan(con, r["id"])
        n = one(con, "SELECT COUNT(*) n, SUM(length_m) m FROM segments WHERE region_id=?", (r["id"],))
        out.append({"id": r["id"], "name": r["name"], "mode": cfg["mode"], "bbox": json.loads(r["bbox_json"]),
                    "crs_epsg": r["crs_epsg"], "currency": cfg.get("currency"), "segments": n["n"],
                    "km": round((n["m"] or 0) / 1000, 1), "latest_scan": s})
    return out


@app.get(f"{API}/regions/{{region_id}}")
def api_region(region_id: str, user=Depends(current_user)):
    cfg = region_cfg(region_id, user)
    return {"config": _public_cfg(cfg), "job": jobs.status(region_id)}


@app.put(f"{API}/regions/{{region_id}}/config")
def api_region_config(region_id: str, changes: dict, rescore: bool = True, user=Depends(current_user)):
    need(user, "admin")
    region_cfg(region_id, user)
    try:
        saved = save_overrides(region_id, changes)
    except ValueError as e:
        raise HTTPException(422, str(e))
    con = get_con()
    cfg = ensure_region(con, region_id)
    audit(con, user["email"], "config.update", "region", region_id, changes)
    con.commit()
    started = jobs.submit(region_id, "score") if rescore else False
    return {"overrides": saved, "config": _public_cfg(cfg), "rescoring": started}


@app.get(f"{API}/regions/{{region_id}}/feeders")
def api_feeders(region_id: str, user=Depends(current_user)):
    region_cfg(region_id, user)
    return rows(get_con().execute("""SELECT feeder_id, MAX(voltage_kv) voltage_kv, COUNT(*) segments,
                                     ROUND(SUM(length_m)/1000.0, 2) km FROM segments WHERE region_id=?
                                     GROUP BY feeder_id ORDER BY feeder_id""", (region_id,)))


# ---------------------------------------------------------------- segments

def _prev_scan_id(con, region_id: str, scan: dict) -> int | None:
    r = one(con, """SELECT s.id FROM scans s WHERE s.region_id=? AND s.window_end < ?
                    AND EXISTS (SELECT 1 FROM segment_risk r WHERE r.scan_id=s.id)
                    ORDER BY s.window_end DESC LIMIT 1""", (region_id, scan["window_end"]))
    return r["id"] if r else None


def _segment_query(con, region_id: str, scan: dict, bbox: str | None, band: str | None, feeder: str | None,
                   vclass: str | None, confidence: str | None, changed: bool, q: str | None,
                   min_score: float | None):
    prev = _prev_scan_id(con, region_id, scan)
    sql = """FROM segments s
             JOIN segment_risk r ON r.segment_id=s.segment_id AND r.scan_id=:scan
             LEFT JOIN segment_metrics m ON m.segment_id=s.segment_id AND m.scan_id=:scan
             LEFT JOIN segment_risk p ON p.segment_id=s.segment_id AND p.scan_id=:prev
             WHERE s.region_id=:region"""
    params = {"scan": scan["id"], "prev": prev or -1, "region": region_id}
    if bbox:
        try:
            x0, y0, x1, y1 = (float(v) for v in bbox.split(","))
        except ValueError:
            raise HTTPException(422, "bbox must be lon_min,lat_min,lon_max,lat_max")
        sql += " AND s.maxx >= :x0 AND s.minx <= :x1 AND s.maxy >= :y0 AND s.miny <= :y1"
        params.update(x0=x0, y0=y0, x1=x1, y1=y1)
    if band:
        bands = [b for b in band.split(",") if b in BAND_ORDER]
        if bands:
            sql += f" AND COALESCE(r.override_band, r.band) IN ({','.join(':b%d' % i for i in range(len(bands)))})"
            params.update({f"b{i}": b for i, b in enumerate(bands)})
    if feeder:
        sql += " AND s.feeder_id = :feeder"
        params["feeder"] = feeder
    if vclass:
        sql += " AND s.vclass = :vclass"
        params["vclass"] = vclass
    if confidence:
        sql += " AND r.confidence = :conf"
        params["conf"] = confidence
    if changed:
        sql += " AND p.segment_id IS NOT NULL AND COALESCE(p.override_band, p.band) != COALESCE(r.override_band, r.band)"
    if q:
        sql += " AND (s.segment_id LIKE :q OR s.feeder_id LIKE :q)"
        params["q"] = f"%{q}%"
    if min_score is not None:
        sql += " AND r.score >= :min_score"
        params["min_score"] = min_score
    return sql, params


SEG_COLS = """s.segment_id, s.feeder_id, s.vclass, s.voltage_kv, s.length_m, s.cx, s.cy, s.in_fire_zone,
              r.score, COALESCE(r.override_band, r.band) AS band, r.band AS model_band, r.override_band,
              r.confidence, m.ndvi_mean, m.dense_pct, m.h_p90, m.d_ndvi_prev,
              p.score AS prev_score, COALESCE(p.override_band, p.band) AS prev_band"""


def _scan_or_404(con, region_id: str, scan_id: int | None) -> dict:
    scan = one(con, "SELECT * FROM scans WHERE id=? AND region_id=?", (scan_id, region_id)) if scan_id \
        else scored_scan(con, region_id)
    if not scan:
        raise HTTPException(404, "no scored scan yet - run a scan first")
    return scan


@app.get(f"{API}/regions/{{region_id}}/segments")
def api_segments(region_id: str, bbox: Optional[str] = None, band: Optional[str] = None,
                 feeder: Optional[str] = None, vclass: Optional[str] = None, confidence: Optional[str] = None,
                 changed: bool = False, q: Optional[str] = None, min_score: Optional[float] = None,
                 sort: Literal["risk", "-risk", "feeder", "change"] = "risk", limit: int = Query(100, le=5000),
                 offset: int = 0, scan_id: Optional[int] = None, user=Depends(current_user)):
    region_cfg(region_id, user)
    con = get_con()
    scan = _scan_or_404(con, region_id, scan_id)
    base, params = _segment_query(con, region_id, scan, bbox, band, feeder, vclass, confidence, changed, q, min_score)
    order = {"risk": "r.score DESC", "-risk": "r.score ASC", "feeder": "s.feeder_id, s.segment_id",
             "change": "(r.score - COALESCE(p.score, r.score)) DESC"}[sort]
    total = con.execute(f"SELECT COUNT(*) {base}", params).fetchone()[0]
    km = con.execute(f"SELECT COALESCE(SUM(s.length_m),0) {base}", params).fetchone()[0] / 1000
    items = rows(con.execute(f"SELECT {SEG_COLS} {base} ORDER BY {order} LIMIT :lim OFFSET :off",
                             {**params, "lim": limit, "off": offset}))
    return {"scan": scan, "total": total, "km": round(km, 2), "items": items}


@app.get(f"{API}/regions/{{region_id}}/segments.geojson")
def api_segments_geojson(region_id: str, bbox: Optional[str] = None, band: Optional[str] = None,
                         feeder: Optional[str] = None, vclass: Optional[str] = None,
                         confidence: Optional[str] = None, changed: bool = False, q: Optional[str] = None,
                         scan_id: Optional[int] = None, user=Depends(current_user)):
    """Segments as GeoJSON for the map. (At larger scale this is replaced by Martin vector tiles.)"""
    region_cfg(region_id, user)
    con = get_con()
    scan = _scan_or_404(con, region_id, scan_id)
    base, params = _segment_query(con, region_id, scan, bbox, band, feeder, vclass, confidence, changed, q, None)
    parts = []
    for r in con.execute(f"""SELECT s.segment_id, s.geojson, r.score, COALESCE(r.override_band, r.band) band,
                              r.confidence, s.feeder_id, s.vclass, COALESCE(p.override_band, p.band) pband {base}""",
                         params):
        props = json.dumps({"id": r[0], "score": r[2], "band": r[3], "rank": BAND_ORDER[r[3]],
                            "confidence": r[4], "feeder": r[5], "vclass": r[6],
                            "chg": int(r[7] is not None and r[7] != r[3]),
                            "up": int(r[7] is not None and BAND_ORDER[r[3]] > BAND_ORDER[r[7]])},
                           separators=(",", ":"))
        parts.append(f'{{"type":"Feature","id":{len(parts)},"geometry":{r[1]},"properties":{props}}}')
    body = '{"type":"FeatureCollection","features":[' + ",".join(parts) + "]}"
    return Response(body, media_type="application/geo+json")


def _last_trim(con, segment_id: str, upto: str) -> dict | None:
    return one(con, """SELECT w.id, w.title, w.done_at, w.status FROM work_orders w
                       JOIN work_order_segments ws ON ws.work_order_id=w.id
                       WHERE ws.segment_id=? AND w.status IN ('done','verified') AND w.done_at <= ?
                       ORDER BY w.done_at DESC LIMIT 1""", (segment_id, upto + "T23:59:59"))


@app.get(f"{API}/segments/{{segment_id}}")
def api_segment(segment_id: str, scan_id: Optional[int] = None, user=Depends(current_user)):
    s, cfg = seg_region(segment_id, user)
    con = get_con()
    scan = _scan_or_404(con, s["region_id"], scan_id)
    risk = one(con, "SELECT * FROM segment_risk WHERE scan_id=? AND segment_id=?", (scan["id"], segment_id)) or {}
    met = one(con, "SELECT * FROM segment_metrics WHERE scan_id=? AND segment_id=?", (scan["id"], segment_id)) or {}
    trim = _last_trim(con, segment_id, scan["window_end"][:10])
    contrib, sentence = [], None
    if risk:
        risk["_last_trim"] = trim["done_at"][:10] if trim else None
        risk["_fire"] = bool(s["in_fire_zone"])
        contrib = explain(risk, met, cfg)
        sentence = summary_sentence(risk, contrib)
    corr = one(con, "SELECT area_m2, width_m FROM corridors WHERE segment_id=? AND kind='core'", (segment_id,))
    wos = rows(con.execute("""SELECT w.id, w.title, w.status, w.done_at FROM work_orders w
                              JOIN work_order_segments ws ON ws.work_order_id=w.id WHERE ws.segment_id=?
                              ORDER BY w.created_at DESC""", (segment_id,)))
    nearby = rows(con.execute("""SELECT s.segment_id, s.feeder_id, r.score, COALESCE(r.override_band, r.band) band
                                 FROM segments s JOIN segment_risk r ON r.segment_id=s.segment_id AND r.scan_id=?
                                 WHERE s.region_id=? AND s.segment_id != ?
                                 ORDER BY (s.cx-?)*(s.cx-?)+(s.cy-?)*(s.cy-?) LIMIT 6""",
                              (scan["id"], s["region_id"], segment_id, s["cx"], s["cx"], s["cy"], s["cy"])))
    prev_id = _prev_scan_id(con, s["region_id"], scan)
    prev_scan = one(con, "SELECT id, window_end, status FROM scans WHERE id=?", (prev_id,)) if prev_id else None
    seg = {k: v for k, v in s.items() if k not in ("geom_utm",)}
    seg["geojson"] = json.loads(seg["geojson"])
    risk.pop("_last_trim", None)
    risk.pop("_fire", None)
    return {"segment": seg, "scan": scan, "previous_scan": prev_scan, "risk": risk, "metrics": met,
            "factors": contrib, "explanation": sentence, "last_trim": trim, "corridor": corr,
            "work_orders": wos, "nearby": nearby}


@app.get(f"{API}/segments/{{segment_id}}/history")
def api_segment_history(segment_id: str, user=Depends(current_user)):
    s, _ = seg_region(segment_id, user)
    return rows(get_con().execute("""
        SELECT sc.id scan_id, sc.window_end, sc.status scan_status, r.score, COALESCE(r.override_band, r.band) band,
               r.confidence, m.ndvi_mean, m.dense_pct, m.valid_pct, m.d_ndvi_prev
        FROM scans sc LEFT JOIN segment_risk r ON r.scan_id=sc.id AND r.segment_id=:sid
        LEFT JOIN segment_metrics m ON m.scan_id=sc.id AND m.segment_id=:sid
        WHERE sc.region_id=:rid AND sc.status IN ('complete','degraded') ORDER BY sc.window_end""",
        {"sid": segment_id, "rid": s["region_id"]}))


@app.get(f"{API}/segments/{{segment_id}}/chip")
def api_segment_chip(segment_id: str, scan_id: Optional[int] = None, layer: Literal["ndvi", "rgb"] = "rgb",
                     user=Depends(current_user)):
    s, _ = seg_region(segment_id, user)
    con = get_con()
    scan = _scan_or_404(con, s["region_id"], scan_id)
    path = scan["rgb_path"] if layer == "rgb" else scan["ndvi_path"]
    if not path or not Path(path).exists():
        raise HTTPException(404, "imagery not available for this scan")
    png = render_chip(path, loads_wkb(s["geom_utm"]), cmap=None if layer == "rgb" else "ndvi")
    return Response(png, media_type="image/png", headers={"Cache-Control": "private, max-age=3600"})


class OverrideIn(BaseModel):
    band: Literal["low", "medium", "high", "critical"]
    reason: str = Field(min_length=3, max_length=500)


@app.post(f"{API}/segments/{{segment_id}}/override")
def api_override(segment_id: str, body: OverrideIn, user=Depends(current_user)):
    need(user, "planner")
    s, _ = seg_region(segment_id, user)
    con = get_con()
    scan = _scan_or_404(con, s["region_id"], None)
    with tx(con):
        con.execute("""UPDATE segment_risk SET override_band=?, override_reason=?, override_by=?, override_at=?
                       WHERE scan_id=? AND segment_id=?""",
                    (body.band, body.reason, user["email"], datetime.now(timezone.utc).isoformat(timespec="seconds"),
                     scan["id"], segment_id))
        audit(con, user["email"], "segment.override", "segment", segment_id, body.model_dump())
    return {"ok": True, "expires": "at the next scan"}


@app.delete(f"{API}/segments/{{segment_id}}/override")
def api_override_clear(segment_id: str, user=Depends(current_user)):
    need(user, "planner")
    s, _ = seg_region(segment_id, user)
    con = get_con()
    scan = _scan_or_404(con, s["region_id"], None)
    with tx(con):
        con.execute("""UPDATE segment_risk SET override_band=NULL, override_reason=NULL, override_by=NULL,
                       override_at=NULL WHERE scan_id=? AND segment_id=?""", (scan["id"], segment_id))
        audit(con, user["email"], "segment.override_clear", "segment", segment_id)
    return {"ok": True}


# ---------------------------------------------------------------- dashboard

@app.get(f"{API}/regions/{{region_id}}/dashboard")
def api_dashboard(region_id: str, user=Depends(current_user)):
    cfg = region_cfg(region_id, user)
    con = get_con()
    scan = scored_scan(con, region_id)
    if not scan:
        raise HTTPException(404, "no scored scan yet")
    hc = "COALESCE(r.override_band, r.band) IN ('high','critical')"

    def hc_km(scan_id):
        return con.execute(f"""SELECT COALESCE(SUM(s.length_m),0)/1000.0 FROM segment_risk r JOIN segments s USING(segment_id)
                               WHERE r.scan_id=? AND {hc}""", (scan_id,)).fetchone()[0]

    trend = []
    for sc in con.execute("""SELECT * FROM scans WHERE region_id=? AND status IN ('complete','degraded')
                             ORDER BY window_end""", (region_id,)).fetchall():
        bands = {b: 0.0 for b in BAND_ORDER}
        for b, km in con.execute("""SELECT COALESCE(r.override_band, r.band), SUM(s.length_m)/1000.0
                                    FROM segment_risk r JOIN segments s USING(segment_id) WHERE r.scan_id=?
                                    GROUP BY 1""", (sc["id"],)):
            bands[b] = round(km, 2)
        trend.append({"scan_id": sc["id"], "window_end": sc["window_end"], "status": sc["status"],
                      "high_critical_km": round(bands["high"] + bands["critical"], 2), "bands_km": bands,
                      "low_conf_share": sc["low_conf_share"], "cloud_pct": sc["cloud_pct"]})
    prev = _prev_scan_id(con, region_id, scan)
    prev_complete = one(con, """SELECT id FROM scans WHERE region_id=? AND status='complete' AND window_end < ?
                                AND EXISTS (SELECT 1 FROM segment_risk r WHERE r.scan_id=scans.id)
                                ORDER BY window_end DESC LIMIT 1""", (region_id, scan["window_end"]))
    now_km = hc_km(scan["id"])
    total = one(con, "SELECT COUNT(*) n, SUM(length_m)/1000.0 km FROM segments WHERE region_id=?", (region_id,))
    conf = one(con, "SELECT SUM(confidence='ok')*1.0/COUNT(*) c FROM segment_risk WHERE scan_id=?", (scan["id"],))
    open_wo = rows(con.execute("""SELECT status, COUNT(*) n, COALESCE(SUM(length_m),0)/1000.0 km FROM work_orders
                                  WHERE region_id=? AND status IN ('draft','issued','in_progress','done')
                                  GROUP BY status""", (region_id,)))
    from ..pipelines.workorders import estimate
    est = 0.0
    for area, dense in con.execute(f"""
            SELECT c.area_m2, m.dense_pct FROM segment_risk r JOIN corridors c ON c.segment_id=r.segment_id AND c.kind='core'
            LEFT JOIN segment_metrics m ON m.segment_id=r.segment_id AND m.scan_id=r.scan_id
            WHERE r.scan_id=? AND {hc} AND r.segment_id NOT IN (
                SELECT ws.segment_id FROM work_order_segments ws JOIN work_orders w ON w.id=ws.work_order_id
                WHERE w.status IN ('draft','issued','in_progress'))""", (scan["id"],)):
        est += estimate(area, dense, cfg)["cost"]
    since = (date.fromisoformat(scan["window_end"][:10]) - timedelta(days=90)).isoformat()
    verified = one(con, """SELECT COUNT(*) n, COALESCE(SUM(length_m),0)/1000.0 km FROM work_orders
                           WHERE region_id=? AND status='verified' AND verified_at >= ? AND created_by != 'import'""",
                   (region_id, since))
    by_feeder = rows(con.execute(f"""
        SELECT s.feeder_id, MAX(s.voltage_kv) voltage_kv,
               ROUND(SUM(CASE WHEN {hc} THEN s.length_m ELSE 0 END)/1000.0, 2) high_critical_km,
               ROUND(SUM(CASE WHEN COALESCE(r.override_band, r.band)='critical' THEN s.length_m ELSE 0 END)/1000.0, 2) critical_km,
               ROUND(SUM(s.length_m)/1000.0, 2) km, ROUND(AVG(r.score), 1) avg_score
        FROM segment_risk r JOIN segments s USING(segment_id) WHERE r.scan_id=?
        GROUP BY s.feeder_id HAVING high_critical_km > 0 ORDER BY high_critical_km DESC LIMIT 12""", (scan["id"],)))
    alerts = one(con, "SELECT COUNT(*) n FROM weather_alerts WHERE region_id=? AND status='active'", (region_id,))
    scans = rows(con.execute("""SELECT id, window_start, window_end, status, scene_count, cloud_pct, low_conf_share,
                                runtime_s FROM scans WHERE region_id=? ORDER BY window_end DESC LIMIT 8""", (region_id,)))
    prev_km = hc_km(prev_complete["id"]) if prev_complete else None
    return {
        "scan": scan,
        "kpis": {
            "high_critical_km": round(now_km, 2),
            "change_km": None if prev_km is None else round(now_km - prev_km, 2),
            "compared_to_scan": prev_complete["id"] if prev_complete else None,
            "network_km": round(total["km"] or 0, 1),
            "segments": total["n"],
            "coverage_pct": round(100 * (conf["c"] or 0), 1),
            "open_work_orders": open_wo,
            "estimated_clearing_cost": round(est),
            "currency": cfg.get("currency", "INR"),
            "verified_90d": verified,
            "active_alerts": alerts["n"],
        },
        "trend": trend,
        "by_feeder": by_feeder,
        "scans": scans,
        "previous_scan_id": prev,
    }


# ---------------------------------------------------------------- work orders

class WorkOrderIn(BaseModel):
    segment_ids: list[str] = Field(min_length=1, max_length=2000)
    title: Optional[str] = None
    notes: Optional[str] = None


class WorkOrderPatch(BaseModel):
    status: Optional[Literal["draft", "issued", "in_progress", "done", "verified"]] = None
    notes: Optional[str] = None
    at: Optional[str] = None


STATUS_ROLE = {"draft": "planner", "issued": "planner", "in_progress": "supervisor", "done": "supervisor",
               "verified": "supervisor"}


@app.get(f"{API}/regions/{{region_id}}/work-orders")
def api_work_orders(region_id: str, status: Optional[str] = None, include_imported: bool = False,
                    user=Depends(current_user)):
    region_cfg(region_id, user)
    sql = """SELECT w.*, (SELECT COUNT(*) FROM work_order_segments ws WHERE ws.work_order_id=w.id) segments,
                    (SELECT COUNT(DISTINCT job_no) FROM work_order_segments ws WHERE ws.work_order_id=w.id) jobs
             FROM work_orders w WHERE w.region_id=?"""
    params: list = [region_id]
    if status:
        sql += f" AND w.status IN ({','.join('?' * len(status.split(',')))})"
        params += status.split(",")
    if not include_imported:
        sql += " AND COALESCE(w.created_by,'') != 'import'"
    sql += " ORDER BY w.created_at DESC"
    out = rows(get_con().execute(sql, params))
    for w in out:
        w["next_statuses"] = sorted(TRANSITIONS[w["status"]], key=STATUSES.index)
    return out


@app.post(f"{API}/regions/{{region_id}}/work-orders", status_code=201)
def api_create_work_order(region_id: str, body: WorkOrderIn, user=Depends(current_user)):
    need(user, "planner")
    cfg = region_cfg(region_id, user)
    try:
        wo_id = create_work_order(get_con(), cfg, body.segment_ids, body.title, user["email"], body.notes)
    except ValueError as e:
        raise HTTPException(422, str(e))
    return api_work_order(wo_id, user)


@app.get(f"{API}/work-orders/{{wo_id}}")
def api_work_order(wo_id: int, user=Depends(current_user)):
    con = get_con()
    wo = one(con, "SELECT * FROM work_orders WHERE id=?", (wo_id,))
    if not wo:
        raise HTTPException(404, "work order not found")
    cfg = region_cfg(wo["region_id"], user)
    segs = work_order_rows(con, cfg, wo_id)
    feats = []
    for r in segs:
        g = one(con, "SELECT geojson FROM segments WHERE segment_id=?", (r["segment_id"],))
        feats.append({"type": "Feature", "geometry": json.loads(g["geojson"]),
                      "properties": {"id": r["segment_id"], "job": r["job_no"], "band": r["band"]}})
        r.pop("geom_utm", None)
    jobs_ = {}
    for r in segs:
        j = jobs_.setdefault(r["job_no"], {"job_no": r["job_no"], "feeder_id": r["feeder_id"], "segments": 0,
                                           "length_m": 0.0, "est_hours": 0.0, "est_cost": 0.0})
        j["segments"] += 1
        j["length_m"] += r["length_m"]
        j["est_hours"] += r["est_hours"]
        j["est_cost"] += r["est_cost"]
    wo["next_statuses"] = sorted(TRANSITIONS[wo["status"]], key=STATUSES.index)
    return {"work_order": wo, "jobs": list(jobs_.values()), "segments": segs,
            "geojson": {"type": "FeatureCollection", "features": feats}}


@app.patch(f"{API}/work-orders/{{wo_id}}")
def api_patch_work_order(wo_id: int, body: WorkOrderPatch, user=Depends(current_user)):
    con = get_con()
    wo = one(con, "SELECT * FROM work_orders WHERE id=?", (wo_id,))
    if not wo:
        raise HTTPException(404, "work order not found")
    region_cfg(wo["region_id"], user)
    status = body.status or wo["status"]
    need(user, STATUS_ROLE[status] if body.status else "supervisor")
    try:
        set_status(con, wo_id, status, user["email"], body.at, notes=body.notes)
    except ValueError as e:
        raise HTTPException(409, str(e))
    return api_work_order(wo_id, user)


@app.post(f"{API}/work-orders/{{wo_id}}/photo")
async def api_work_order_photo(wo_id: int, file: UploadFile = File(...), user=Depends(current_user)):
    need(user, "supervisor")
    con = get_con()
    wo = one(con, "SELECT * FROM work_orders WHERE id=?", (wo_id,))
    if not wo:
        raise HTTPException(404, "work order not found")
    region_cfg(wo["region_id"], user)
    ext = Path(file.filename or "photo.jpg").suffix.lower()
    if ext not in (".jpg", ".jpeg", ".png", ".webp"):
        raise HTTPException(422, "photo must be jpg, png or webp")
    data = await file.read()
    if len(data) > 10 * 1024 * 1024:
        raise HTTPException(413, "photo larger than 10 MB")
    d = region_data_dir(wo["region_id"]) / "photos"
    d.mkdir(exist_ok=True)
    p = d / f"wo{wo_id}_{int(datetime.now().timestamp())}{ext}"
    p.write_bytes(data)
    with tx(con):
        con.execute("UPDATE work_orders SET completion_photo=? WHERE id=?", (p.name, wo_id))
        audit(con, user["email"], "work_order.photo", "work_order", wo_id, {"file": p.name})
    return {"ok": True, "photo": p.name}


@app.get(f"{API}/work-orders/{{wo_id}}/photo")
def api_work_order_photo_get(wo_id: int, user=Depends(current_user)):
    wo = one(get_con(), "SELECT * FROM work_orders WHERE id=?", (wo_id,))
    if not wo or not wo["completion_photo"]:
        raise HTTPException(404, "no photo")
    region_cfg(wo["region_id"], user)
    return FileResponse(region_data_dir(wo["region_id"]) / "photos" / wo["completion_photo"])


@app.get(f"{API}/work-orders/{{wo_id}}/export")
def api_work_order_export(wo_id: int, format: Literal["pdf", "csv"] = "pdf", user=Depends(current_user)):
    con = get_con()
    wo = one(con, "SELECT * FROM work_orders WHERE id=?", (wo_id,))
    if not wo:
        raise HTTPException(404, "work order not found")
    cfg = region_cfg(wo["region_id"], user)
    if format == "csv":
        return Response(export_csv(con, cfg, wo_id), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="work_order_{wo_id}.csv"'})
    return Response(export_pdf(con, cfg, wo_id), media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="work_order_{wo_id}.pdf"'})


# ---------------------------------------------------------------- alerts

@app.get(f"{API}/regions/{{region_id}}/alerts")
def api_alerts(region_id: str, active: bool = True, user=Depends(current_user)):
    region_cfg(region_id, user)
    con = get_con()
    sql = "SELECT * FROM weather_alerts WHERE region_id=?"
    if active:
        sql += " AND status='active'"
    out = rows(con.execute(sql + " ORDER BY severity DESC, issued_at DESC LIMIT 200", (region_id,)))
    for a in out:
        ids = json.loads(a.pop("segment_ids"))
        a["segment_ids"] = ids
        a["segment_count"] = len(ids)
    return out


@app.get(f"{API}/regions/{{region_id}}/alerts.geojson")
def api_alerts_geojson(region_id: str, user=Depends(current_user)):
    region_cfg(region_id, user)
    con = get_con()
    feats = []
    for a in con.execute("SELECT * FROM weather_alerts WHERE region_id=? AND status='active'", (region_id,)):
        for sid in json.loads(a["segment_ids"]):
            g = one(con, "SELECT geojson FROM segments WHERE segment_id=?", (sid,))
            if g:
                feats.append({"type": "Feature", "geometry": json.loads(g["geojson"]),
                              "properties": {"alert": a["id"], "severity": a["severity"], "feeder": a["feeder_id"]}})
    return {"type": "FeatureCollection", "features": feats}


# ---------------------------------------------------------------- scans, runs, admin

@app.get(f"{API}/regions/{{region_id}}/scans")
def api_scans(region_id: str, user=Depends(current_user)):
    region_cfg(region_id, user)
    return rows(get_con().execute("SELECT * FROM scans WHERE region_id=? ORDER BY window_end DESC", (region_id,)))


class RunIn(BaseModel):
    date: Optional[str] = None


@app.post(f"{API}/regions/{{region_id}}/runs/{{pipeline}}", status_code=202)
def api_run(region_id: str, pipeline: Literal["network", "scan", "score", "weather"], body: RunIn = RunIn(),
            user=Depends(current_user)):
    need(user, "admin")
    region_cfg(region_id, user)
    if body.date:
        try:
            date.fromisoformat(body.date)
        except ValueError:
            raise HTTPException(422, "date must be YYYY-MM-DD")
    if not jobs.submit(region_id, pipeline, date=body.date):
        raise HTTPException(409, "another pipeline is already running for this region")
    audit(get_con(), user["email"], f"run.{pipeline}", "region", region_id, body.model_dump())
    get_con().commit()
    return {"started": pipeline}


@app.post(f"{API}/scans", status_code=202)
def api_trigger_scan(region_id: str, body: RunIn = RunIn(), user=Depends(current_user)):
    """Spec alias: trigger a manual scan."""
    return api_run(region_id, "scan", body, user)


@app.get(f"{API}/regions/{{region_id}}/runs")
def api_runs(region_id: str, limit: int = 30, user=Depends(current_user)):
    region_cfg(region_id, user)
    return {"job": jobs.status(region_id),
            "runs": rows(get_con().execute("SELECT * FROM runs WHERE region_id=? ORDER BY id DESC LIMIT ?",
                                           (region_id, limit)))}


@app.post(f"{API}/regions/{{region_id}}/lines", status_code=202)
async def api_upload_lines(region_id: str, file: UploadFile = File(...), rebuild: bool = True,
                           user=Depends(current_user)):
    """Upload customer lines (GeoJSON, KML or zipped shapefile). They replace OSM/demo lines in their area."""
    need(user, "admin")
    cfg = region_cfg(region_id, user)
    from ..config import voltage_class
    from ..geo import dumps_wkb, to_utm
    from ..sources.upload import parse_upload
    raw = await file.read()
    try:
        lines = parse_upload(file.filename or "", raw)
    except Exception as e:
        raise HTTPException(422, f"could not read file: {e}")
    if not lines:
        raise HTTPException(422, "no line features found")
    con = get_con()
    with tx(con):
        for ln in lines:
            con.execute("""INSERT INTO lines(region_id, source, ext_id, voltage_kv, vclass, feeder_id, name, geom_utm)
                           VALUES (?,?,?,?,?,?,?,?)""",
                        (region_id, "customer", ln["ext_id"], ln["voltage_kv"], voltage_class(ln["voltage_kv"]),
                         ln["feeder_id"], ln["name"], dumps_wkb(to_utm(ln["geometry"], cfg["_epsg"]))))
        audit(con, user["email"], "lines.upload", "region", region_id, {"file": file.filename, "lines": len(lines)})
    started = jobs.submit(region_id, "network") if rebuild else False
    return {"lines": len(lines), "rebuilding": started}


@app.get(f"{API}/users")
def api_users(user=Depends(current_user)):
    need(user, "admin")
    return rows(get_con().execute("SELECT id, email, name, role, region_ids FROM users ORDER BY role DESC, email"))


class UserIn(BaseModel):
    email: str
    password: str = Field(min_length=8)
    role: Literal["viewer", "supervisor", "planner", "admin"]
    region_ids: list[str] = ["*"]
    name: Optional[str] = None


@app.post(f"{API}/users", status_code=201)
def api_create_user(body: UserIn, user=Depends(current_user)):
    need(user, "admin")
    con = get_con()
    uid = create_user(con, body.email, body.password, body.role, body.region_ids, body.name)
    audit(con, user["email"], "user.create", "user", uid, {"email": body.email, "role": body.role})
    con.commit()
    return {"id": uid}


@app.get(f"{API}/regions/{{region_id}}/audit")
def api_audit(region_id: str, limit: int = 50, user=Depends(current_user)):
    need(user, "admin")
    region_cfg(region_id, user)
    return rows(get_con().execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)))


# ---------------------------------------------------------------- raster tiles

_tile_cache: OrderedDict = OrderedDict()
_TILE_CACHE_MAX = 2000


@app.get("/tiles/{region_id}/{layer}/{z}/{x}/{y}.png")
def tile(region_id: str, layer: Literal["ndvi", "rgb", "canopy"], z: int, x: int, y: int,
         scan_id: Optional[int] = None, user=Depends(current_user)):
    region_cfg(region_id, user)
    con = get_con()
    if layer == "canopy":
        path = str(region_data_dir(region_id) / "canopy.tif")
    else:
        scan = _scan_or_404(con, region_id, scan_id)
        path = scan["ndvi_path"] if layer == "ndvi" else scan["rgb_path"]
    if not path or not Path(path).exists():
        return Response(EMPTY_TILE, media_type="image/png")
    key = (path, z, x, y)
    png = _tile_cache.get(key)
    if png is None:
        cmap = {"ndvi": "ndvi", "canopy": "canopy", "rgb": None}[layer]
        png = render_tile(path, z, x, y, cmap, min_visible=2.0 if layer == "canopy" else None)
        _tile_cache[key] = png
        if len(_tile_cache) > _TILE_CACHE_MAX:
            _tile_cache.popitem(last=False)
    else:
        _tile_cache.move_to_end(key)
    return Response(png, media_type="image/png", headers={"Cache-Control": "private, max-age=86400"})


# ---------------------------------------------------------------- web app

WEB = Path(os.environ.get("VEGRISK_WEB_DIR", ROOT / "web"))
if WEB.exists():
    app.mount("/", StaticFiles(directory=WEB, html=True), name="web")


@app.exception_handler(ValueError)
def _value_error(request: Request, exc: ValueError):
    return JSONResponse({"detail": str(exc)}, status_code=422)
