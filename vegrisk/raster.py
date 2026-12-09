"""Raster utilities: GeoTIFF I/O, chunked zonal statistics, and PNG rendering.

Zonal stats are computed chunk by chunk and only keep the pixels that fall
inside corridors, so memory scales with corridor area, not region area.
"""
from __future__ import annotations

import io
import math
from pathlib import Path

import numpy as np
import rasterio
from affine import Affine
from PIL import Image
from rasterio.enums import Resampling
from rasterio.features import rasterize
from rasterio.warp import reproject, transform_bounds
from rasterio.windows import Window
from shapely.geometry import box
from shapely.strtree import STRtree

CHUNK = 2048


# ---------------------------------------------------------------- I/O

def write_geotiff(path: Path | str, arr: np.ndarray, transform: Affine, epsg: int,
                  nodata: float | None = None) -> str:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if arr.ndim == 2:
        arr = arr[np.newaxis, ...]
    count, h, w = arr.shape
    profile = dict(driver="GTiff", width=w, height=h, count=count, dtype=str(arr.dtype),
                   crs=f"EPSG:{epsg}", transform=transform, compress="deflate",
                   tiled=True, blockxsize=256, blockysize=256)
    if nodata is not None:
        profile["nodata"] = nodata
    with rasterio.open(path, "w", **profile) as dst:
        dst.write(arr)
        # Overviews make tile rendering fast at low zoom (a COG-style layout).
        factors = [f for f in (2, 4, 8, 16, 32) if min(h, w) // f >= 64]
        if factors:
            dst.build_overviews(factors, Resampling.average)
    return str(path)


# ---------------------------------------------------------------- zonal stats

def zonal_stats(path: str, polys: list, threshold: float | None = None,
                percentile: float | None = None, want_max: bool = False) -> dict[str, np.ndarray]:
    """Per-polygon stats over band 1 of a raster. Polygons must be in the raster CRS.

    Returns arrays aligned with `polys`:
      total  - pixels touched by the polygon
      valid  - non-nodata pixels
      mean   - mean of valid pixels (nan if none)
      frac   - share of valid pixels > threshold (if threshold given)
      pct    - the given percentile of valid pixels (if percentile given)
      max    - max of valid pixels (if want_max)
    """
    n = len(polys)
    total = np.zeros(n, dtype=np.int64)
    valid = np.zeros(n, dtype=np.int64)
    ssum = np.zeros(n, dtype=np.float64)
    above = np.zeros(n, dtype=np.int64)
    keep_labels: list[np.ndarray] = []
    keep_values: list[np.ndarray] = []
    need_sorted = percentile is not None or want_max
    if n == 0:
        return {"total": total, "valid": valid, "mean": np.array([]), "frac": np.array([]),
                "pct": np.array([]), "max": np.array([])}

    tree = STRtree(polys)
    with rasterio.open(path) as src:
        nodata = src.nodata
        for row0 in range(0, src.height, CHUNK):
            for col0 in range(0, src.width, CHUNK):
                win = Window(col0, row0, min(CHUNK, src.width - col0), min(CHUNK, src.height - row0))
                wt = src.window_transform(win)
                wb = rasterio.windows.bounds(win, src.transform)
                idx = tree.query(box(*wb))
                if len(idx) == 0:
                    continue
                labels = rasterize(((polys[i], int(i) + 1) for i in idx),
                                   out_shape=(int(win.height), int(win.width)), transform=wt,
                                   fill=0, all_touched=True, dtype="int32")
                inside = labels > 0
                if not inside.any():
                    continue
                data = src.read(1, window=win, masked=False).astype(np.float64)
                lab = labels[inside] - 1
                val = data[inside]
                ok = np.isfinite(val)
                if nodata is not None and not (isinstance(nodata, float) and math.isnan(nodata)):
                    ok &= val != nodata
                total += np.bincount(lab, minlength=n)
                lv, vv = lab[ok], val[ok]
                valid += np.bincount(lv, minlength=n)
                ssum += np.bincount(lv, weights=vv, minlength=n)
                if threshold is not None:
                    above += np.bincount(lv[vv > threshold], minlength=n)
                if need_sorted:
                    keep_labels.append(lv)
                    keep_values.append(vv)

    with np.errstate(invalid="ignore", divide="ignore"):
        mean = np.where(valid > 0, ssum / np.maximum(valid, 1), np.nan)
        frac = np.where(valid > 0, above / np.maximum(valid, 1), np.nan)
    out = {"total": total, "valid": valid, "mean": mean, "frac": frac}

    if need_sorted:
        pct = np.full(n, np.nan)
        mx = np.full(n, np.nan)
        if keep_labels:
            L = np.concatenate(keep_labels)
            V = np.concatenate(keep_values)
            order = np.lexsort((V, L))
            L, V = L[order], V[order]
            starts = np.searchsorted(L, np.arange(n), side="left")
            ends = np.searchsorted(L, np.arange(n), side="right")
            has = ends > starts
            if percentile is not None:
                k = starts + np.floor((percentile / 100.0) * (ends - starts - 1)).astype(np.int64)
                pct[has] = V[k[has]]
            if want_max:
                mx[has] = V[ends[has] - 1]
        out["pct"] = pct
        out["max"] = mx
    return out


# ---------------------------------------------------------------- color

def _ramp(stops: list[tuple[float, tuple[int, int, int]]], n: int = 256) -> np.ndarray:
    xs = np.linspace(0, 1, n)
    lut = np.zeros((n, 3), dtype=np.uint8)
    pos = [s[0] for s in stops]
    for c in range(3):
        lut[:, c] = np.interp(xs, pos, [s[1][c] for s in stops]).astype(np.uint8)
    return lut


NDVI_LUT = _ramp([(0.0, (166, 97, 26)), (0.25, (223, 194, 125)), (0.45, (245, 245, 200)),
                  (0.6, (128, 205, 120)), (0.8, (35, 139, 69)), (1.0, (0, 68, 27))])
CANOPY_LUT = _ramp([(0.0, (247, 252, 245)), (0.2, (199, 233, 192)), (0.45, (116, 196, 118)),
                    (0.7, (35, 139, 69)), (1.0, (0, 60, 30))])

COLORMAPS = {
    "ndvi": (NDVI_LUT, -0.1, 0.9),
    "canopy": (CANOPY_LUT, 0.0, 30.0),
}


def colorize(arr: np.ndarray, cmap: str, nodata=None, min_visible: float | None = None) -> np.ndarray:
    lut, lo, hi = COLORMAPS[cmap]
    a = arr.astype(np.float64)
    valid = np.isfinite(a)
    if nodata is not None:
        valid &= a != nodata
    if min_visible is not None:
        valid &= a >= min_visible
    idx = np.clip((a - lo) / (hi - lo), 0, 1)
    idx = np.nan_to_num(idx, nan=0.0)
    idx = (idx * 255).astype(np.uint8)
    rgb = lut[idx]
    alpha = np.where(valid, 255, 0).astype(np.uint8)
    return np.dstack([rgb, alpha])


def png_bytes(rgba: np.ndarray) -> bytes:
    buf = io.BytesIO()
    Image.fromarray(rgba, mode="RGBA" if rgba.shape[2] == 4 else "RGB").save(buf, format="PNG", optimize=False)
    return buf.getvalue()


EMPTY_TILE = png_bytes(np.zeros((256, 256, 4), dtype=np.uint8))

# ---------------------------------------------------------------- tiles

ORIGIN = 20037508.342789244


def tile_bounds_3857(z: int, x: int, y: int) -> tuple[float, float, float, float]:
    size = 2 * ORIGIN / (2 ** z)
    minx = -ORIGIN + x * size
    maxy = ORIGIN - y * size
    return minx, maxy - size, minx + size, maxy


def render_tile(path: str, z: int, x: int, y: int, cmap: str | None, size: int = 256,
                min_visible: float | None = None) -> bytes:
    """Render one XYZ web-mercator tile from a GeoTIFF (single band + colormap, or 3-band RGB)."""
    b = tile_bounds_3857(z, x, y)
    with rasterio.open(path) as src:
        sb = transform_bounds(src.crs, "EPSG:3857", *src.bounds)
        if b[0] > sb[2] or b[2] < sb[0] or b[1] > sb[3] or b[3] < sb[1]:
            return EMPTY_TILE
        dst_t = Affine((b[2] - b[0]) / size, 0, b[0], 0, -(b[3] - b[1]) / size, b[3])
        if cmap is None:  # RGB uint8
            out = np.zeros((src.count, size, size), dtype=np.uint8)
            for i in range(src.count):
                reproject(rasterio.band(src, i + 1), out[i], dst_transform=dst_t, dst_crs="EPSG:3857",
                          resampling=Resampling.bilinear, dst_nodata=0)
            rgb = np.moveaxis(out[:3], 0, -1)
            alpha = np.where(rgb.sum(axis=2) > 0, 255, 0).astype(np.uint8)
            return png_bytes(np.dstack([rgb, alpha]))
        out = np.full((size, size), np.nan, dtype=np.float32)
        reproject(rasterio.band(src, 1), out, dst_transform=dst_t, dst_crs="EPSG:3857",
                  resampling=Resampling.bilinear if z >= 13 else Resampling.average,
                  src_nodata=src.nodata, dst_nodata=np.nan)
        return png_bytes(colorize(out, cmap, min_visible=min_visible))


def render_chip(path: str, geom_utm, pad_m: float = 120, cmap: str | None = "ndvi",
                scale: int = 4, line_rgba=(220, 38, 38, 255)) -> bytes:
    """A small image around a segment (raster CRS = region UTM) with the segment drawn on top."""
    with rasterio.open(path) as src:
        minx, miny, maxx, maxy = geom_utm.buffer(pad_m).bounds
        win = rasterio.windows.from_bounds(minx, miny, maxx, maxy, src.transform).round_offsets().round_lengths()
        win = win.intersection(Window(0, 0, src.width, src.height))
        wt = src.window_transform(win)
        h, w = int(win.height), int(win.width)
        if cmap is None:
            data = src.read(window=win)
            rgb = np.moveaxis(data[:3], 0, -1).astype(np.uint8)
            rgb[rgb.sum(axis=2) == 0] = (226, 232, 236)  # no cloud-free pixel: draw as pale cloud
            rgba = np.dstack([rgb, np.full((h, w), 255, np.uint8)])
        else:
            data = src.read(1, window=win)
            rgba = colorize(data, cmap, nodata=src.nodata)
            rgba[rgba[..., 3] == 0] = (226, 232, 236, 255)
    img = Image.fromarray(rgba, mode="RGBA").resize((w * scale, h * scale), Image.NEAREST)
    big = np.array(img)
    t2 = wt @ Affine.scale(1 / scale)
    mask = rasterize([(geom_utm, 1)], out_shape=(h * scale, w * scale), transform=t2, all_touched=True, dtype="uint8")
    mask = _dilate(mask, 1)
    big[mask > 0] = line_rgba
    return png_bytes(big)


def _dilate(mask: np.ndarray, r: int) -> np.ndarray:
    """Square dilation in plain numpy (avoids a scipy dependency)."""
    out = mask.copy()
    for dy in range(-r, r + 1):
        for dx in range(-r, r + 1):
            out |= np.roll(np.roll(mask, dy, axis=0), dx, axis=1)
    return out


def raster_meta(path: str) -> dict:
    with rasterio.open(path) as src:
        b = transform_bounds(src.crs, "EPSG:4326", *src.bounds)
        return {"bounds_wgs84": list(b), "width": src.width, "height": src.height,
                "res": src.res, "crs": str(src.crs), "count": src.count}
