"""P1 - Network build (spec F1).

lines in (OSM / demo / customer upload) -> clean -> split into fixed-length
segments with stable IDs -> core and fall-in corridor polygons -> canopy
height per segment (pre-computed once, since the canopy map is static).
"""
from __future__ import annotations

import hashlib
import logging
import time
from collections import defaultdict

import numpy as np
from shapely import snap
from shapely.geometry import LineString, MultiLineString, box, shape
from shapely.ops import linemerge, substring, unary_union

from ..config import region_data_dir, voltage_class
from ..db import finish_run, now_iso, start_run, tx
from ..geo import dumps_wkb, geojson_str, loads_wkb, to_utm, to_wgs
from ..raster import zonal_stats
from ..sources import canopy_source, lines_source

log = logging.getLogger(__name__)


# ---------------------------------------------------------------- helpers

def _parts(g):
    if g.is_empty:
        return []
    if isinstance(g, LineString):
        return [g]
    if isinstance(g, MultiLineString):
        return list(g.geoms)
    if hasattr(g, "geoms"):
        return [p for sub in g.geoms for p in _parts(sub)]
    return []


def geom_key(g: LineString) -> str:
    """Stable key for a line: its coordinates rounded to 1 m."""
    coords = np.round(np.asarray(g.coords), 0)
    # Direction-independent: always start from the lexicographically smaller end.
    if tuple(coords[-1]) < tuple(coords[0]):
        coords = coords[::-1]
    return hashlib.sha1(coords.tobytes()).hexdigest()


def segment_id(line_key: str, start_m: float) -> str:
    return "S" + hashlib.sha1(f"{line_key}:{int(round(start_m))}".encode()).hexdigest()[:11].upper()


def split_line(g: LineString, seg_len: float, tail_merge: float) -> list[tuple[float, LineString]]:
    """Cut a line into pieces of `seg_len`; a last piece shorter than `tail_merge` joins the previous one."""
    L = g.length
    if L <= seg_len + tail_merge:
        return [(0.0, g)]
    cuts = list(np.arange(0, L, seg_len))
    if L - cuts[-1] < tail_merge:
        cuts.pop()
    cuts.append(L)
    return [(a, substring(g, a, b)) for a, b in zip(cuts[:-1], cuts[1:])]


def clean_lines(raw: list[dict], cfg: dict, epsg: int) -> list[dict]:
    """Clip to region, reproject, drop duplicates, snap small gaps, merge per feeder, drop stubs."""
    net = cfg["network"]
    w, s, e, n = cfg["bbox"]
    clip = to_utm(box(w, s, e, n), epsg)

    # Customer lines override other sources inside their coverage area.
    customer = [r for r in raw if r.get("source") == "customer"]
    coverage = None
    if customer:
        coverage = unary_union([to_utm(r["geometry"], epsg) for r in customer]).buffer(200).convex_hull

    groups: dict[tuple, list] = defaultdict(list)
    seen = set()
    for r in raw:
        g = to_utm(r["geometry"], epsg).intersection(clip)
        for p in _parts(g):
            if coverage is not None and r.get("source") != "customer":
                if p.length > 0 and p.intersection(coverage).length / p.length > 0.5:
                    continue
            k = geom_key(p)
            if k in seen:
                continue
            seen.add(k)
            key = (r.get("feeder_id"), r.get("voltage_kv"), r.get("source"))
            groups[key].append((p, r))

    out = []
    tol = net["snap_tolerance_m"]
    for (feeder, kv, src), items in groups.items():
        geoms = [g for g, _ in items]
        if len(geoms) > 1:
            ref = unary_union(geoms)
            geoms = [snap(g, ref, tol) for g in geoms]
            merged = _parts(linemerge(unary_union(geoms)))
        else:
            merged = geoms
        first = items[0][1]
        for g in merged:
            if g.length < net["min_line_length_m"]:
                continue
            out.append({"geom": g, "voltage_kv": kv, "feeder_id": feeder, "source": src,
                        "name": first.get("name"), "ext_id": first.get("ext_id")})
    return out


def _in_fire_zone(pt_wgs, zones) -> bool:
    return any(shape(z).contains(pt_wgs) for z in zones)


# ---------------------------------------------------------------- main

def build_network(con, cfg: dict, raw_lines: list[dict] | None = None, compute_canopy: bool = True) -> dict:
    """Run P1 for a region. If `raw_lines` is None, lines come from the region's source
    (OSM or demo) plus any customer lines already uploaded."""
    t0 = time.time()
    region_id, epsg = cfg["id"], cfg["_epsg"]
    run_id = start_run(con, region_id, "network")
    try:
        if raw_lines is None:
            raw_lines = lines_source(cfg)(cfg)
        # Keep previously uploaded customer lines in the build.
        for r in con.execute("SELECT * FROM lines WHERE region_id=? AND source='customer'", (region_id,)):
            raw_lines.append({"geometry": to_wgs(loads_wkb(r["geom_utm"]), epsg), "voltage_kv": r["voltage_kv"],
                              "feeder_id": r["feeder_id"], "name": r["name"], "ext_id": r["ext_id"],
                              "source": "customer"})
        lines = clean_lines(raw_lines, cfg, epsg)
        net = cfg["network"]
        zones = cfg.get("fire_zones") or []

        seg_rows, cor_rows = [], []
        line_rows = []
        for li, ln in enumerate(lines):
            vclass = voltage_class(ln["voltage_kv"])
            half = net["corridor_half_width_m"][vclass]
            lkey = geom_key(ln["geom"])
            line_rows.append(ln | {"vclass": vclass, "lkey": lkey})
            for seq, (start, sg) in enumerate(split_line(ln["geom"], net["segment_length_m"], net["merge_tail_under_m"])):
                sid = segment_id(lkey, start)
                wgs = to_wgs(sg, epsg)
                c = wgs.interpolate(0.5, normalized=True)
                minx, miny, maxx, maxy = wgs.bounds
                seg_rows.append((sid, region_id, li, seq, sg.length, vclass, ln["voltage_kv"], ln["feeder_id"],
                                 int(_in_fire_zone(c, zones)) if zones else 0,
                                 dumps_wkb(sg), geojson_str(wgs), minx, miny, maxx, maxy, c.x, c.y))
                core = sg.buffer(half, cap_style="flat")
                fall = sg.buffer(half + net["fall_in_extra_m"], cap_style="flat")
                cor_rows.append((sid, "core", 2 * half, core.area, dumps_wkb(core)))
                cor_rows.append((sid, "fall_in", 2 * (half + net["fall_in_extra_m"]), fall.area, dumps_wkb(fall)))

        if not seg_rows:
            raise RuntimeError("no lines found in the region")

        with tx(con):
            old_ids = {r[0] for r in con.execute("SELECT segment_id FROM segments WHERE region_id=?", (region_id,))}
            new_ids = {r[0] for r in seg_rows}
            con.execute("DELETE FROM lines WHERE region_id=? AND source != 'customer'", (region_id,))
            con.execute("DELETE FROM lines WHERE region_id=? AND source = 'customer'", (region_id,))
            line_ids = []
            for ln in line_rows:
                cur = con.execute(
                    "INSERT INTO lines(region_id, source, ext_id, voltage_kv, vclass, feeder_id, name, geom_utm) VALUES (?,?,?,?,?,?,?,?)",
                    (region_id, ln["source"], ln["ext_id"], ln["voltage_kv"], ln["vclass"], ln["feeder_id"],
                     ln["name"], dumps_wkb(ln["geom"])))
                line_ids.append(cur.lastrowid)
            seg_rows = [(r[0], r[1], line_ids[r[2]], *r[3:]) for r in seg_rows]
            con.execute("DELETE FROM segments WHERE region_id=?", (region_id,))
            con.executemany("""INSERT INTO segments(segment_id, region_id, line_id, seq, length_m, vclass, voltage_kv,
                               feeder_id, in_fire_zone, geom_utm, geojson, minx, miny, maxx, maxy, cx, cy)
                               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", seg_rows)
            con.executemany("INSERT INTO corridors(segment_id, kind, width_m, area_m2, geom_utm) VALUES (?,?,?,?,?)", cor_rows)
            removed = old_ids - new_ids
            if removed:
                con.executemany("DELETE FROM segment_static WHERE segment_id=?", [(s,) for s in removed])

        summary = {"lines": len(lines), "segments": len(seg_rows),
                   "km": round(sum(r[4] for r in seg_rows) / 1000, 1),
                   "kept_ids": len(old_ids & new_ids), "new_ids": len(new_ids - old_ids),
                   "removed_ids": len(old_ids - new_ids)}
        if compute_canopy:
            summary["canopy"] = compute_canopy_heights(con, cfg)
        summary["runtime_s"] = round(time.time() - t0, 1)
        finish_run(con, run_id, "complete", str(summary))
        return summary
    except Exception as e:
        finish_run(con, run_id, "failed", repr(e))
        raise


def corridor_envelope(con, region_id: str, pad: float = 60.0) -> tuple:
    r = con.execute("""SELECT c.geom_utm FROM corridors c JOIN segments s USING(segment_id)
                       WHERE s.region_id=? AND c.kind='fall_in'""", (region_id,)).fetchall()
    xs0, ys0, xs1, ys1 = [], [], [], []
    for (b,) in r:
        x0, y0, x1, y1 = loads_wkb(b).bounds
        xs0.append(x0); ys0.append(y0); xs1.append(x1); ys1.append(y1)
    return (min(xs0) - pad, min(ys0) - pad, max(xs1) + pad, max(ys1) + pad)


def load_corridors(con, region_id: str, kind: str) -> tuple[list[str], list]:
    rows = con.execute("""SELECT c.segment_id, c.geom_utm FROM corridors c JOIN segments s USING(segment_id)
                          WHERE s.region_id=? AND c.kind=? ORDER BY c.segment_id""", (region_id, kind)).fetchall()
    return [r[0] for r in rows], [loads_wkb(r[1]) for r in rows]


def compute_canopy_heights(con, cfg: dict) -> dict:
    """H inputs: 90th-percentile and max canopy height inside core + fall-in corridor."""
    region_id, epsg = cfg["id"], cfg["_epsg"]
    env = corridor_envelope(con, region_id)
    path = region_data_dir(region_id) / "canopy.tif"
    canopy_source(cfg)(cfg, epsg, env, path)
    ids, polys = load_corridors(con, region_id, "fall_in")
    st = zonal_stats(str(path), polys, percentile=90, want_max=True)
    src = "demo-synthetic" if cfg["mode"] == "demo" else "meta-wri-chm"
    ts = now_iso()
    with tx(con):
        con.executemany(
            "INSERT OR REPLACE INTO segment_static(segment_id, h_p90, h_max, h_source, computed_at) VALUES (?,?,?,?,?)",
            [(sid, None if np.isnan(p) else float(p), None if np.isnan(m) else float(m), src, ts)
             for sid, p, m in zip(ids, st["pct"], st["max"])])
    return {"path": str(path), "segments": len(ids)}
