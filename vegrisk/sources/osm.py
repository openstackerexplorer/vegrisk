"""OpenStreetMap power lines via the Overpass API (ODbL: attribute OpenStreetMap contributors)."""
from __future__ import annotations

import re

import requests
from shapely.geometry import LineString

USER_AGENT = "vegrisk-mvp/0.1 (vegetation risk research)"


def parse_voltage_kv(tag: str | None) -> float | None:
    """OSM voltage tags are in volts and may hold several circuits: '110000;33000' -> 110."""
    if not tag:
        return None
    vals = []
    for part in re.split(r"[;,]", tag):
        part = part.strip()
        try:
            vals.append(float(part))
        except ValueError:
            continue
    if not vals:
        return None
    v = max(vals)
    return v / 1000.0 if v > 1000 else v


def build_query(bbox: list[float], timeout: int = 180) -> str:
    w, s, e, n = bbox
    return (f'[out:json][timeout:{timeout}];'
            f'(way["power"~"^(line|minor_line)$"]({s},{w},{n},{e}););'
            f'out tags geom;')


def parse_overpass(data: dict) -> list[dict]:
    out = []
    for el in data.get("elements", []):
        if el.get("type") != "way" or "geometry" not in el:
            continue
        coords = [(p["lon"], p["lat"]) for p in el["geometry"]]
        if len(coords) < 2:
            continue
        tags = el.get("tags", {})
        kv = parse_voltage_kv(tags.get("voltage"))
        if kv is None and tags.get("power") == "minor_line":
            kv = 11.0  # minor_line is almost always LV/MV distribution
        out.append({
            "geometry": LineString(coords),
            "voltage_kv": kv,
            "ext_id": f"osm-way-{el['id']}",
            "name": tags.get("name"),
            "feeder_id": tags.get("ref") or tags.get("name") or f"OSM-{el['id']}",
            "source": "osm",
        })
    return out


def fetch_lines(cfg: dict) -> list[dict]:
    url = cfg["sources"]["overpass_url"]
    r = requests.post(url, data={"data": build_query(cfg["bbox"])},
                      headers={"User-Agent": USER_AGENT}, timeout=240)
    r.raise_for_status()
    return parse_overpass(r.json())
