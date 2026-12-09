"""SYNTHETIC demo data with the same interface as the live sources.

Generates a believable but entirely made-up landscape: a line network
(220/110/11 kV) radiating from four substations, a canopy-height field with
forest patches and a town, monthly NDVI composites with monsoon seasonality,
patchy regrowth, cloud gaps and the effect of completed trimming, plus a storm
cell for weather alerts. Every field is a deterministic function of map
coordinates (and date), so re-running gives identical results.
"""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
from affine import Affine
from rasterio.features import rasterize
from shapely.geometry import LineString

from ..geo import project_point, region_epsg, to_wgs
from ..raster import write_geotiff

EPOCH = date(2026, 1, 1)


# ---------------------------------------------------------------- noise fields

def _hash(i: np.ndarray, j: np.ndarray, seed: float) -> np.ndarray:
    v = np.sin(i * 12.9898 + j * 78.233 + seed * 37.719) * 43758.5453
    return v - np.floor(v)


def value_noise(x: np.ndarray, y: np.ndarray, spacing: float, seed: float) -> np.ndarray:
    """Smooth 0..1 noise anchored to absolute map coordinates."""
    gx, gy = x / spacing, y / spacing
    i0, j0 = np.floor(gx), np.floor(gy)
    fx, fy = gx - i0, gy - j0
    fx = fx * fx * (3 - 2 * fx)
    fy = fy * fy * (3 - 2 * fy)
    a = _hash(i0, j0, seed)
    b = _hash(i0 + 1, j0, seed)
    c = _hash(i0, j0 + 1, seed)
    d = _hash(i0 + 1, j0 + 1, seed)
    return (a * (1 - fx) + b * fx) * (1 - fy) + (c * (1 - fx) + d * fx) * fy


def _smoothstep(e0, e1, x):
    t = np.clip((x - e0) / (e1 - e0), 0, 1)
    return t * t * (3 - 2 * t)


class Landscape:
    def __init__(self, bounds_utm: tuple):
        minx, miny, maxx, maxy = bounds_utm
        self.town = (minx + 0.45 * (maxx - minx), miny + 0.42 * (maxy - miny))

    def urban(self, x, y):
        d2 = (x - self.town[0]) ** 2 + (y - self.town[1]) ** 2
        return np.exp(-d2 / (2 * 1700.0 ** 2))

    def forest(self, x, y):
        base = (0.55 * value_noise(x, y, 2600, 1.0) + 0.30 * value_noise(x, y, 850, 2.0)
                + 0.15 * value_noise(x, y, 220, 3.0))
        return _smoothstep(0.40, 0.68, base) * (1 - 0.85 * self.urban(x, y))

    def canopy(self, x, y):
        f = self.forest(x, y)
        tall = f * (8 + 22 * value_noise(x, y, 320, 4.0))
        shrub = 3.0 * value_noise(x, y, 90, 5.0) * (1 - f)
        h = tall + shrub
        h[h < 1.0] = 0.0
        return h.astype(np.float32)

    def growth_rate(self, x, y):
        """0..1: how fast vegetation is coming back in a patch."""
        return _smoothstep(0.55, 0.85, value_noise(x, y, 1200, 6.0))

    def ndvi(self, x, y, d: date):
        f = self.forest(x, y)
        crops = value_noise(x, y, 500, 7.0)
        v = 0.12 + 0.58 * f + 0.28 * (1 - f) * crops
        doy = d.timetuple().tm_yday
        v += 0.07 * math.sin(2 * math.pi * (doy - 210) / 365.0)  # greening peaks after the monsoons
        months = (d - EPOCH).days / 30.4
        v += np.minimum(self.growth_rate(x, y) * 0.05 * months, 0.45)
        v *= (1 - 0.7 * self.urban(x, y))
        return v


def _grid(bounds_utm, res):
    minx, miny, maxx, maxy = bounds_utm
    w, h = int(np.ceil((maxx - minx) / res)), int(np.ceil((maxy - miny) / res))
    xs = minx + (np.arange(w) + 0.5) * res
    ys = maxy - (np.arange(h) + 0.5) * res
    X, Y = np.meshgrid(xs, ys)
    return X, Y, Affine(res, 0, minx, 0, -res, maxy), (h, w)


# ---------------------------------------------------------------- lines

def fetch_lines(cfg: dict) -> list[dict]:
    rng = np.random.default_rng(20261105)
    epsg = region_epsg(cfg["bbox"])
    x0, y0 = project_point(cfg["bbox"][0], cfg["bbox"][1], 4326, epsg)
    x1, y1 = project_point(cfg["bbox"][2], cfg["bbox"][3], 4326, epsg)
    m = 600.0
    lo_x, hi_x, lo_y, hi_y = x0 + m, x1 - m, y0 + m, y1 - m
    W, H = hi_x - lo_x, hi_y - lo_y

    def P(fx, fy):
        return (lo_x + fx * W, lo_y + fy * H)

    subs = {"MNK": P(0.22, 0.70), "PTR": P(0.52, 0.45), "KDL": P(0.80, 0.72), "VLR": P(0.70, 0.18)}
    out: list[dict] = []

    def wiggle(a, b, n=8, amp=250.0):
        pts = [a]
        for k in range(1, n):
            t = k / n
            px, py = a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t
            pts.append((px + rng.normal(0, amp), py + rng.normal(0, amp)))
        pts.append(b)
        return pts

    def add(pts, kv, feeder, name):
        g = to_wgs(LineString(pts), epsg)
        out.append({"geometry": g, "voltage_kv": kv, "feeder_id": feeder, "name": name,
                    "ext_id": f"demo-{len(out)}", "source": "demo"})

    # 220 kV corridor crossing the district west -> east
    add(wiggle((x0 + 50, lo_y + 0.62 * H), (x1 - 50, lo_y + 0.55 * H), 10, 180), 220, "TL-220-01", "220 kV Madakkathara line")
    # 110 kV ring between substations
    for a, b, fid in (("MNK", "PTR", "ST-110-01"), ("PTR", "KDL", "ST-110-02"), ("PTR", "VLR", "ST-110-03")):
        add(wiggle(subs[a], subs[b], 8, 220), 110, fid, f"110 kV {a}-{b}")

    def walk(start, heading, length, step=(160, 280), turn=0.35):
        pts = [start]
        x, y = start
        travelled = 0.0
        while travelled < length:
            s = rng.uniform(*step)
            heading += rng.normal(0, turn)
            nx, ny = x + s * math.cos(heading), y + s * math.sin(heading)
            if nx < lo_x or nx > hi_x:
                heading = math.pi - heading
                nx = x + s * math.cos(heading)
            if ny < lo_y or ny > hi_y:
                heading = -heading
                ny = y + s * math.sin(heading)
            x, y = nx, ny
            pts.append((x, y))
            travelled += s
        return pts, heading

    for code, start in subs.items():
        n_feeders = int(rng.integers(5, 8))
        for k in range(n_feeders):
            fid = f"{code}-11-F{k + 1:02d}"
            heading = 2 * math.pi * k / n_feeders + rng.normal(0, 0.3)
            pts, _ = walk(start, heading, rng.uniform(3500, 8500))
            add(pts, 11, fid, f"11 kV feeder {fid}")
            for _ in range(int(rng.integers(1, 4))):
                at = pts[int(rng.integers(2, len(pts) - 1))]
                bpts, _ = walk(at, heading + rng.choice([-1, 1]) * rng.uniform(0.9, 1.6),
                               rng.uniform(900, 2800))
                add(bpts, 11, fid, f"11 kV feeder {fid} (branch)")
    return out


# ---------------------------------------------------------------- canopy

def build_canopy(cfg: dict, epsg: int, bounds_utm: tuple, out_path: Path) -> str:
    X, Y, transform, _ = _grid(bounds_utm, 5.0)
    h = Landscape(_region_bounds(cfg, epsg)).canopy(X, Y)
    return write_geotiff(out_path, h, transform, epsg, nodata=-9999.0)


def _region_bounds(cfg, epsg):
    x0, y0 = project_point(cfg["bbox"][0], cfg["bbox"][1], 4326, epsg)
    x1, y1 = project_point(cfg["bbox"][2], cfg["bbox"][3], 4326, epsg)
    return (x0, y0, x1, y1)


# ---------------------------------------------------------------- imagery

def _cloud_share(d: date) -> float:
    return {6: 0.30, 7: 0.38, 8: 0.30, 9: 0.18, 10: 0.10}.get(d.month, 0.04)


def build_composite(cfg: dict, epsg: int, bounds_utm: tuple, res_m: float, window_start: date,
                    window_end: date, out_dir: Path, clearings=None) -> dict:
    X, Y, transform, shape = _grid(bounds_utm, res_m)
    land = Landscape(_region_bounds(cfg, epsg))
    mid = window_start + (window_end - window_start) / 2
    nd = land.ndvi(X, Y, mid)
    seed = float(window_end.toordinal() % 997)
    rng = np.random.default_rng(int(seed))
    nd = nd + rng.normal(0, 0.015, nd.shape)

    # Trimming done before this window lowers NDVI in the corridor, then it regrows over ~12 months.
    for poly, done in clearings or []:
        if done is None or done > window_end:
            continue
        age_m = max((window_end - done).days, 0) / 30.4
        drop = 0.38 * max(0.0, 1 - age_m / 12.0)
        if drop <= 0:
            continue
        mask = rasterize([(poly, 1)], out_shape=shape, transform=transform, all_touched=True, dtype="uint8")
        nd = np.where(mask > 0, nd - drop, nd)

    nd = np.clip(nd, -0.2, 0.95).astype(np.float32)

    # Cloud gaps that survive the median composite (worse in the monsoon).
    share = _cloud_share(mid)
    cloud = value_noise(X, Y, 2200, seed + 11.0) * 0.7 + value_noise(X, Y, 600, seed + 13.0) * 0.3
    thresh = np.quantile(cloud, 1 - share)
    nd_out = nd.copy()
    nd_out[cloud > thresh] = np.nan

    # True-colour approximation from NDVI and the town mask.
    t = np.clip((nd - 0.1) / 0.7, 0, 1)[..., None]
    soil = np.array([186, 164, 130], dtype=np.float32)
    veg = np.array([34, 96, 44], dtype=np.float32)
    city = np.array([150, 148, 145], dtype=np.float32)
    u = land.urban(X, Y)[..., None]
    rgb = (soil * (1 - t) + veg * t) * (1 - 0.8 * u) + city * 0.8 * u
    rgb += rng.normal(0, 4, rgb.shape)
    rgb = np.clip(rgb, 1, 255).astype(np.uint8)
    rgb[cloud > thresh] = 0
    rgb = np.moveaxis(rgb, -1, 0)

    tag = window_end.isoformat()
    ndvi_path = write_geotiff(Path(out_dir) / f"ndvi_{tag}.tif", nd_out, transform, epsg, nodata=np.nan)
    rgb_path = write_geotiff(Path(out_dir) / f"rgb_{tag}.tif", rgb, transform, epsg, nodata=0)
    n_scenes = 6 if share < 0.1 else (3 if share < 0.3 else 2)
    return {"ndvi_path": ndvi_path, "rgb_path": rgb_path, "scene_count": n_scenes,
            "cloud_pct": round(100 * share + 15, 1), "window_start": window_start}


# ---------------------------------------------------------------- weather

def fetch_forecast(cfg: dict, points: list[tuple[float, float]], when: datetime | None = None) -> list[dict]:
    when = when or datetime.now(timezone.utc)
    bucket = int(when.timestamp() // (6 * 3600))
    w, s, e, n = cfg["bbox"]
    # The storm cell sits over the north-west forest belt and drifts a little every 6 hours.
    clon = w + (e - w) * (0.22 + 0.10 * math.sin(bucket * 0.7))
    clat = s + (n - s) * (0.72 + 0.08 * math.cos(bucket * 0.9))
    sigma_km = 3.2
    out = []
    t0 = when.replace(minute=0, second=0, microsecond=0)
    for lon, lat in points:
        dx = (lon - clon) * 111.32 * math.cos(math.radians(lat))
        dy = (lat - clat) * 110.57
        k = math.exp(-(dx * dx + dy * dy) / (2 * sigma_km ** 2))
        out.append({
            "lon": lon, "lat": lat,
            "max_gust_kmh": round(24 + 58 * k, 1),
            "max_rain_24h_mm": round(12 + 82 * k, 1),
            "valid_from": t0.isoformat(),
            "valid_to": (t0 + timedelta(hours=cfg["weather"]["horizon_hours"])).isoformat(),
        })
    return out
