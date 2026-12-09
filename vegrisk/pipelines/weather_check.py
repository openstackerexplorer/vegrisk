"""P4 - Weather-linked alerts (spec F6).

Every 6 hours: fetch a 72-hour forecast on a grid over the region, check
High/Critical segments against gust and rain thresholds, group by feeder,
de-duplicate within 24 h unless severity rises, and notify.
"""
from __future__ import annotations

import json
import logging
import math
import smtplib
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

from ..db import finish_run, now_iso, scored_scan, start_run, tx
from ..sources import weather_source

log = logging.getLogger(__name__)


def level(value: float, threshold: float) -> int:
    if value >= 1.6 * threshold:
        return 3
    if value >= 1.25 * threshold:
        return 2
    if value >= threshold:
        return 1
    return 0


def grid_points(segments: list[dict], step_deg: float) -> tuple[list[tuple[float, float]], dict]:
    """Snap segment centroids to a grid so one forecast call covers many segments."""
    cells = {}
    seg_cell = {}
    for s in segments:
        key = (round(math.floor(s["cx"] / step_deg) * step_deg + step_deg / 2, 4),
               round(math.floor(s["cy"] / step_deg) * step_deg + step_deg / 2, 4))
        cells[key] = True
        seg_cell[s["segment_id"]] = key
    return list(cells.keys()), seg_cell


def run_weather_check(con, cfg: dict, when: datetime | None = None, notify: bool = True) -> dict:
    region_id = cfg["id"]
    w = cfg["weather"]
    when = when or datetime.now(timezone.utc)
    run_id = start_run(con, region_id, "weather")
    try:
        # Expire alerts that have run out.
        con.execute("UPDATE weather_alerts SET status='expired' WHERE region_id=? AND status='active' AND valid_to < ?",
                    (region_id, when.isoformat()))
        scan = scored_scan(con, region_id)
        if not scan:
            finish_run(con, run_id, "complete", "no scored scan yet")
            return {"alerts": 0, "reason": "no scored scan"}
        segs = [dict(r) for r in con.execute("""
            SELECT s.segment_id, s.feeder_id, s.cx, s.cy, COALESCE(r.override_band, r.band) AS band, r.score
            FROM segment_risk r JOIN segments s USING(segment_id)
            WHERE r.scan_id=? AND COALESCE(r.override_band, r.band) IN ('high','critical')""", (scan["id"],))]
        if not segs:
            finish_run(con, run_id, "complete", "no high-risk segments")
            return {"alerts": 0, "reason": "no high-risk segments"}

        step = w.get("grid_deg", 0.02 if w["provider"] == "demo" else 0.05)
        points, seg_cell = grid_points(segs, step)
        fc = weather_source(cfg)(cfg, points, when)
        by_cell = {(round(f["lon"], 4), round(f["lat"], 4)): f for f in fc}

        per_feeder: dict[str, list] = defaultdict(list)
        for s in segs:
            f = by_cell.get(seg_cell[s["segment_id"]])
            if not f:
                continue
            sev = max(level(f["max_gust_kmh"], w["gust_kmh"]), level(f["max_rain_24h_mm"], w["rain_mm_24h"]))
            if sev:
                per_feeder[s["feeder_id"] or "unassigned"].append((s, f, sev))

        created = []
        cutoff = (when - timedelta(hours=w["dedupe_hours"])).isoformat()
        with tx(con):
            for feeder, hits in per_feeder.items():
                sev = max(h[2] for h in hits)
                gust = max(h[1]["max_gust_kmh"] for h in hits)
                rain = max(h[1]["max_rain_24h_mm"] for h in hits)
                prev = con.execute("""SELECT id, severity FROM weather_alerts WHERE region_id=? AND feeder_id=?
                                      AND status='active' AND issued_at >= ? ORDER BY issued_at DESC LIMIT 1""",
                                   (region_id, feeder, cutoff)).fetchone()
                if prev and prev["severity"] >= sev:
                    continue  # already alerted at this severity within the dedupe window
                if prev:
                    con.execute("UPDATE weather_alerts SET status='superseded' WHERE id=?", (prev["id"],))
                ids = sorted({h[0]["segment_id"] for h in hits})
                cur = con.execute("""INSERT INTO weather_alerts(region_id, feeder_id, issued_at, valid_from, valid_to,
                                     gust_kmh, rain_mm_24h, severity, segment_ids, status) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                                  (region_id, feeder, when.isoformat(), hits[0][1]["valid_from"], hits[0][1]["valid_to"],
                                   gust, rain, sev, json.dumps(ids), "active"))
                created.append({"id": cur.lastrowid, "feeder_id": feeder, "severity": sev, "segments": len(ids),
                                "gust_kmh": gust, "rain_mm_24h": rain})
        if notify and created:
            send_notifications(cfg, created)
        summary = {"checked_segments": len(segs), "grid_points": len(points), "alerts": len(created),
                   "feeders": [c["feeder_id"] for c in created]}
        finish_run(con, run_id, "complete", str(summary))
        return summary
    except Exception as e:
        finish_run(con, run_id, "failed", repr(e))
        raise


SEVERITY = {1: "Watch", 2: "Warning", 3: "Severe"}


def send_notifications(cfg: dict, alerts: list[dict]) -> None:
    """In-app alerts are the table rows. Email goes out only if SMTP is configured."""
    n = cfg.get("notifications") or {}
    smtp, to = n.get("smtp"), n.get("email_to") or []
    lines = [f"[{SEVERITY[a['severity']]}] feeder {a['feeder_id']}: {a['segments']} high-risk segments, "
             f"gusts up to {a['gust_kmh']:.0f} km/h, rain up to {a['rain_mm_24h']:.0f} mm/24h" for a in alerts]
    if not smtp or not to:
        log.info("weather alerts (email not configured):\n%s", "\n".join(lines))
        return
    msg = EmailMessage()
    msg["Subject"] = f"VegRisk weather alert - {cfg['name']} - {len(alerts)} feeder(s)"
    msg["From"] = smtp.get("from", smtp.get("user"))
    msg["To"] = ", ".join(to)
    msg.set_content("\n".join(lines) + "\n\nOpen the VegRisk map for details.")
    with smtplib.SMTP(smtp["host"], int(smtp.get("port", 587)), timeout=30) as s:
        s.starttls()
        if smtp.get("user"):
            s.login(smtp["user"], smtp["password"])
        s.send_message(msg)
