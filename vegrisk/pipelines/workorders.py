"""Work orders and crew planning, lite (spec F5).

Selected segments -> jobs (adjacent segments within `group_gap_m` share a job)
-> effort and cost estimates -> status workflow -> CSV and PDF job packs.
"""
from __future__ import annotations

import csv
import io
from datetime import date

from ..db import audit, now_iso, one, scored_scan, tx
from ..geo import gmaps_link, loads_wkb

STATUSES = ("draft", "issued", "in_progress", "done", "verified")
TRANSITIONS = {
    "draft": {"issued"},
    "issued": {"in_progress", "done", "draft"},
    "in_progress": {"done"},
    "done": {"verified", "in_progress"},
    "verified": set(),
}
TS_FIELD = {"issued": "issued_at", "in_progress": "started_at", "done": "done_at", "verified": "verified_at"}


def group_jobs(geoms: dict[str, object], gap_m: float) -> dict[str, int]:
    """Union-find: segments closer than `gap_m` end up in the same job. Returns segment -> job_no (1-based)."""
    ids = list(geoms)
    parent = {s: s for s in ids}

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    from shapely.strtree import STRtree
    gl = [geoms[s] for s in ids]
    tree = STRtree(gl)
    for i, s in enumerate(ids):
        for j in tree.query(gl[i].buffer(gap_m)):
            t = ids[int(j)]
            if t != s and gl[i].distance(gl[int(j)]) < gap_m:
                parent[find(s)] = find(t)
    roots = {}
    out = {}
    # Number jobs west -> east so the PDF reads in a sensible order.
    for s in sorted(ids, key=lambda k: geoms[k].centroid.x):
        r = find(s)
        roots.setdefault(r, len(roots) + 1)
        out[s] = roots[r]
    return out


def estimate(core_area_m2: float, dense_pct: float | None, cfg: dict) -> dict:
    wo = cfg["work_orders"]
    veg = core_area_m2 * (0.5 if dense_pct is None else max(dense_pct, 0.05))
    hours = veg / wo["productivity_m2_per_crew_hour"]
    return {"area_m2": veg, "hours": hours, "cost": hours * wo["crew_rate_per_hour"]}


def create_work_order(con, cfg: dict, segment_ids: list[str], title: str | None, user: str | None,
                      notes: str | None = None) -> int:
    region_id = cfg["id"]
    segment_ids = list(dict.fromkeys(segment_ids))
    if not segment_ids:
        raise ValueError("select at least one segment")
    q = ",".join("?" * len(segment_ids))
    segs = {r["segment_id"]: dict(r) for r in con.execute(
        f"""SELECT s.segment_id, s.geom_utm, s.length_m, c.area_m2 FROM segments s
            JOIN corridors c ON c.segment_id=s.segment_id AND c.kind='core'
            WHERE s.region_id=? AND s.segment_id IN ({q})""", (region_id, *segment_ids))}
    missing = set(segment_ids) - set(segs)
    if missing:
        raise ValueError(f"unknown segments: {sorted(missing)[:5]}")
    scan = scored_scan(con, region_id)
    dense = {}
    if scan:
        dense = {r[0]: r[1] for r in con.execute(
            f"SELECT segment_id, dense_pct FROM segment_metrics WHERE scan_id=? AND segment_id IN ({q})",
            (scan["id"], *segment_ids))}
    jobs = group_jobs({s: loads_wkb(v["geom_utm"]) for s, v in segs.items()}, cfg["work_orders"]["group_gap_m"])
    tot = {"area_m2": 0.0, "hours": 0.0, "cost": 0.0}
    for s, v in segs.items():
        e = estimate(v["area_m2"], dense.get(s), cfg)
        for k in tot:
            tot[k] += e[k]
    length = sum(v["length_m"] for v in segs.values())
    title = title or f"Trim {len(segs)} segments ({length / 1000:.1f} km)"
    with tx(con):
        cur = con.execute("""INSERT INTO work_orders(region_id, title, status, created_by, created_at, est_hours,
                             est_cost, area_m2, length_m, notes) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                          (region_id, title, "draft", user, now_iso(), round(tot["hours"], 1),
                           round(tot["cost"], 0), round(tot["area_m2"], 0), round(length, 0), notes))
        wo_id = cur.lastrowid
        con.executemany("INSERT INTO work_order_segments(work_order_id, segment_id, job_no, baseline_dense_pct) VALUES (?,?,?,?)",
                        [(wo_id, s, jobs[s], dense.get(s)) for s in segs])
        audit(con, user, "work_order.create", "work_order", wo_id, {"segments": len(segs)})
    return wo_id


def set_status(con, wo_id: int, status: str, user: str | None, at: str | None = None,
               photo: str | None = None, notes: str | None = None) -> dict:
    wo = one(con, "SELECT * FROM work_orders WHERE id=?", (wo_id,))
    if not wo:
        raise LookupError("work order not found")
    if status not in STATUSES:
        raise ValueError(f"unknown status '{status}'")
    if status != wo["status"] and status not in TRANSITIONS[wo["status"]]:
        raise ValueError(f"cannot move from {wo['status']} to {status}")
    ts = at or now_iso()
    sets, vals = ["status=?"], [status]
    if status in TS_FIELD:
        sets.append(f"{TS_FIELD[status]}=?")
        vals.append(ts)
    if status == "verified":
        sets.append("verified_by=?")
        vals.append("manual")
    if photo:
        sets.append("completion_photo=?")
        vals.append(photo)
    if notes is not None:
        sets.append("notes=?")
        vals.append(notes)
    with tx(con):
        con.execute(f"UPDATE work_orders SET {', '.join(sets)} WHERE id=?", (*vals, wo_id))
        audit(con, user, "work_order.status", "work_order", wo_id, {"from": wo["status"], "to": status, "at": ts})
    return one(con, "SELECT * FROM work_orders WHERE id=?", (wo_id,))


def work_order_rows(con, cfg: dict, wo_id: int) -> list[dict]:
    scan = scored_scan(con, cfg["id"])
    sid = scan["id"] if scan else -1
    rows = []
    for r in con.execute("""
            SELECT ws.job_no, s.segment_id, s.feeder_id, s.voltage_kv, s.vclass, s.length_m, s.cx, s.cy,
                   c.area_m2, m.dense_pct, r.score, COALESCE(r.override_band, r.band) AS band, s.geom_utm
            FROM work_order_segments ws
            JOIN segments s USING(segment_id)
            JOIN corridors c ON c.segment_id=s.segment_id AND c.kind='core'
            LEFT JOIN segment_metrics m ON m.segment_id=s.segment_id AND m.scan_id=?
            LEFT JOIN segment_risk r ON r.segment_id=s.segment_id AND r.scan_id=?
            WHERE ws.work_order_id=? ORDER BY ws.job_no, s.feeder_id, s.segment_id""", (sid, sid, wo_id)):
        d = dict(r)
        e = estimate(d["area_m2"], d["dense_pct"], cfg)
        d.update(est_area_m2=round(e["area_m2"]), est_hours=round(e["hours"], 2), est_cost=round(e["cost"]),
                 gmaps=gmaps_link(d["cx"], d["cy"]))
        rows.append(d)
    return rows


def export_csv(con, cfg: dict, wo_id: int) -> bytes:
    rows = work_order_rows(con, cfg, wo_id)
    buf = io.StringIO()
    w = csv.writer(buf)
    cur = cfg.get("currency", "INR")
    w.writerow(["work_order_id", "job_no", "segment_id", "feeder_id", "voltage_kv", "lat", "lon", "google_maps",
                "risk_score", "risk_band", "length_m", "est_area_m2", "est_crew_hours", f"est_cost_{cur}"])
    for r in rows:
        w.writerow([wo_id, r["job_no"], r["segment_id"], r["feeder_id"], r["voltage_kv"], f"{r['cy']:.6f}",
                    f"{r['cx']:.6f}", r["gmaps"], r["score"], r["band"], round(r["length_m"]), r["est_area_m2"],
                    r["est_hours"], r["est_cost"]])
    return buf.getvalue().encode("utf-8")


BAND_RGB = {"critical": (0.80, 0.12, 0.12), "high": (0.92, 0.45, 0.10), "medium": (0.85, 0.68, 0.10),
            "low": (0.20, 0.60, 0.30), None: (0.5, 0.5, 0.5)}


def export_pdf(con, cfg: dict, wo_id: int) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import (Flowable, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table,
                                    TableStyle)

    wo = one(con, "SELECT * FROM work_orders WHERE id=?", (wo_id,))
    if not wo:
        raise LookupError("work order not found")
    rows = work_order_rows(con, cfg, wo_id)
    cur = cfg.get("currency", "INR")
    styles = getSampleStyleSheet()
    small = styles["BodyText"].clone("small", fontSize=8, leading=10)

    class JobMap(Flowable):
        """A small schematic map of the job's segments, colored by band, with a scale bar."""

        def __init__(self, segs, w=170 * mm, h=45 * mm):
            super().__init__()
            self.segs, self.width, self.height = segs, w, h

        def draw(self):
            c = self.canv
            geoms = [loads_wkb(s["geom_utm"]) for s in self.segs]
            xs = [x for g in geoms for x, _ in g.coords]
            ys = [y for g in geoms for _, y in g.coords]
            minx, maxx, miny, maxy = min(xs), max(xs), min(ys), max(ys)
            span = max(maxx - minx, maxy - miny, 200) * 1.15
            cx, cy = (minx + maxx) / 2, (miny + maxy) / 2
            k = min(self.width, self.height) / span
            ox, oy = self.width / 2 - cx * k, self.height / 2 - cy * k
            c.setStrokeColor(colors.HexColor("#cccccc"))
            c.rect(0, 0, self.width, self.height)
            for s, g in zip(self.segs, geoms):
                c.setStrokeColorRGB(*BAND_RGB.get(s["band"], BAND_RGB[None]))
                c.setLineWidth(2.2)
                pts = [(x * k + ox, y * k + oy) for x, y in g.coords]
                p = c.beginPath()
                p.moveTo(*pts[0])
                for q in pts[1:]:
                    p.lineTo(*q)
                c.drawPath(p)
            bar_m = 100 if span < 1500 else 500 if span < 6000 else 1000
            c.setStrokeColor(colors.black)
            c.setLineWidth(1)
            c.line(6, 6, 6 + bar_m * k, 6)
            c.setFont("Helvetica", 7)
            c.drawString(8 + bar_m * k, 4, f"{bar_m} m")

    story = [
        Paragraph(f"Work order #{wo['id']}: {wo['title']}", styles["Title"]),
        Paragraph(f"Region: {cfg['name']} &nbsp;|&nbsp; Status: {wo['status'].replace('_', ' ').capitalize()} &nbsp;|&nbsp; "
                  f"Created {wo['created_at'][:10]} by {wo['created_by'] or '-'}", styles["BodyText"]),
        Spacer(1, 4),
        Paragraph(f"<b>{len(rows)}</b> segments, <b>{(wo['length_m'] or 0) / 1000:.1f} km</b> of line, "
                  f"<b>{len({r['job_no'] for r in rows})}</b> jobs. Estimated <b>{wo['est_hours']:.0f}</b> crew-hours, "
                  f"<b>{cur} {wo['est_cost']:,.0f}</b>.", styles["BodyText"]),
        Paragraph("Estimates assume vegetated corridor area / crew productivity; confirm on site.", small),
        Spacer(1, 8),
    ]
    jobs: dict[int, list] = {}
    for r in rows:
        jobs.setdefault(r["job_no"], []).append(r)
    for i, (job_no, segs) in enumerate(sorted(jobs.items())):
        if i and i % 3 == 0:
            story.append(PageBreak())
        hrs = sum(s["est_hours"] for s in segs)
        story.append(Paragraph(f"Job {job_no} &mdash; feeder {segs[0]['feeder_id']} &mdash; {len(segs)} segment{'s' if len(segs) != 1 else ''}, "
                               f"{sum(s['length_m'] for s in segs) / 1000:.2f} km, ~{hrs:.1f} crew-hours", styles["Heading3"]))
        story.append(JobMap(segs))
        story.append(Spacer(1, 4))
        data = [["Segment", "Feeder", "kV", "Risk", "Lat, Lon", "Hours", f"Cost ({cur})"]]
        for s in segs:
            data.append([s["segment_id"], s["feeder_id"], f"{s['voltage_kv']:.0f}" if s["voltage_kv"] else "-",
                         f"{s['score']:.0f} {s['band'] or ''}" if s["score"] is not None else "-",
                         f"{s['cy']:.5f}, {s['cx']:.5f}", f"{s['est_hours']:.1f}", f"{s['est_cost']:,}"])
        t = Table(data, repeatRows=1, colWidths=[28 * mm, 26 * mm, 10 * mm, 24 * mm, 38 * mm, 14 * mm, 24 * mm])
        t.setStyle(TableStyle([
            ("FONT", (0, 0), (-1, -1), "Helvetica", 7.5),
            ("FONT", (0, 0), (-1, 0), "Helvetica-Bold", 7.5),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eef2ee")),
            ("LINEBELOW", (0, 0), (-1, -1), 0.25, colors.HexColor("#dddddd")),
            ("ALIGN", (5, 1), (-1, -1), "RIGHT"),
        ]))
        story.append(t)
        story.append(Spacer(1, 10))
    if cfg.get("mode") == "demo":
        story.append(Paragraph("Demo region: all lines, imagery and canopy data are synthetic.", small))
    else:
        story.append(Paragraph("Map data: OpenStreetMap contributors (ODbL) where lines come from OSM. "
                               "Imagery: Copernicus Sentinel-2. Canopy: WRI and Meta (CC BY 4.0).", small))
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=14 * mm, rightMargin=14 * mm, topMargin=14 * mm,
                            bottomMargin=14 * mm, title=f"Work order {wo_id}")
    doc.build(story)
    return buf.getvalue()
