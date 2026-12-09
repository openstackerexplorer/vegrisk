"""Live Sentinel-2 L2A composites from a STAC API (default: Earth Search on AWS).

For each scan window: search scenes under the cloud limit, read only the
target grid (the corridor envelope) from each Cloud-Optimized GeoTIFF, mask
clouds/shadows with the SCL band, and take a per-pixel median. Processing is
done in row blocks so memory stays bounded for large regions.
"""
from __future__ import annotations

import logging
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import rasterio
from affine import Affine
from rasterio.enums import Resampling
from rasterio.vrt import WarpedVRT
from rasterio.windows import Window

from ..raster import write_geotiff

log = logging.getLogger(__name__)

# SCL classes to drop: 0 no data, 1 saturated, 3 cloud shadow, 8/9 cloud, 10 cirrus, 11 snow
BAD_SCL = np.array([0, 1, 3, 8, 9, 10, 11])
BLOCK_ROWS = 1024
GDAL_ENV = dict(AWS_NO_SIGN_REQUEST="YES", GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR",
                CPL_VSIL_CURL_ALLOWED_EXTENSIONS=".tif,.TIF,.tiff", GDAL_HTTP_MAX_RETRY="3",
                GDAL_HTTP_RETRY_DELAY="2", VSI_CACHE="TRUE")

ASSET_KEYS = {"red": ("red", "B04"), "nir": ("nir", "B08"), "green": ("green", "B03"),
              "blue": ("blue", "B02"), "scl": ("scl", "SCL")}


def search_items(cfg: dict, bbox: list[float], start: date, end: date) -> list:
    from pystac_client import Client

    client = Client.open(cfg["sources"]["stac_url"])
    search = client.search(
        collections=[cfg["sources"]["stac_collection"]],
        bbox=bbox,
        datetime=f"{start.isoformat()}/{end.isoformat()}",
        query={"eo:cloud_cover": {"lt": cfg["scan"]["max_cloud_pct"]}},
        max_items=200,
    )
    return list(search.items())


def _asset(item, band: str):
    for key in ASSET_KEYS[band]:
        if key in item.assets:
            return item.assets[key]
    raise KeyError(f"item {item.id} has no {band} asset")


def _scale_offset(asset) -> tuple[float, float]:
    """Reflectance = DN * scale + offset. Collection-1 / baseline >= 04.00 items carry an offset."""
    bands = asset.extra_fields.get("raster:bands") or []
    if bands:
        return float(bands[0].get("scale", 1e-4)), float(bands[0].get("offset", 0.0))
    return 1e-4, 0.0


def build_composite(cfg: dict, epsg: int, bounds_utm: tuple, res_m: float, window_start: date,
                    window_end: date, out_dir: Path, clearings=None) -> dict:
    from ..geo import project_point

    minx, miny, maxx, maxy = bounds_utm
    w = int(np.ceil((maxx - minx) / res_m))
    h = int(np.ceil((maxy - miny) / res_m))
    transform = Affine(res_m, 0, minx, 0, -res_m, maxy)
    lon0, lat0 = project_point(minx, miny, epsg, 4326)
    lon1, lat1 = project_point(maxx, maxy, epsg, 4326)
    bbox = [lon0, lat0, lon1, lat1]

    items = search_items(cfg, bbox, window_start, window_end)
    if len(items) < cfg["scan"]["min_scenes"]:
        fb = cfg["scan"]["fallback_window_days"]
        log.info("only %d scenes; widening window to %d days", len(items), fb)
        window_start = window_end - timedelta(days=fb)
        items = search_items(cfg, bbox, window_start, window_end)
    if not items:
        raise RuntimeError("no Sentinel-2 scenes found for the scan window")

    ndvi = np.full((h, w), np.nan, dtype=np.float32)
    rgb = np.zeros((3, h, w), dtype=np.uint8)
    clouds = []
    vrt_opts = dict(crs=f"EPSG:{epsg}", transform=transform, width=w, height=h)

    with rasterio.Env(**GDAL_ENV):
        handles = []
        for it in items:
            try:
                bands = {}
                for b in ("red", "nir", "green", "blue", "scl"):
                    a = _asset(it, b)
                    src = rasterio.open(a.href)
                    rs = Resampling.nearest if b == "scl" else Resampling.bilinear
                    bands[b] = (src, WarpedVRT(src, resampling=rs, **vrt_opts), _scale_offset(a))
                handles.append(bands)
                clouds.append(float(it.properties.get("eo:cloud_cover", 0)))
            except Exception as e:  # skip broken scenes, keep the rest
                log.warning("skipping %s: %s", it.id, e)
        if not handles:
            raise RuntimeError("could not open any Sentinel-2 scene")

        for r0 in range(0, h, BLOCK_ROWS):
            rows = min(BLOCK_ROWS, h - r0)
            win = Window(0, r0, w, rows)
            stack_ndvi, stack_r, stack_g, stack_b = [], [], [], []
            for bands in handles:
                def refl(b):
                    _, vrt, (sc, off) = bands[b]
                    return vrt.read(1, window=win).astype(np.float32) * sc + off
                scl = bands["scl"][1].read(1, window=win)
                bad = np.isin(scl, BAD_SCL)
                red, nir = refl("red"), refl("nir")
                with np.errstate(invalid="ignore", divide="ignore"):
                    nd = (nir - red) / (nir + red)
                nd[bad | ~np.isfinite(nd)] = np.nan
                stack_ndvi.append(nd)
                for lst, b in ((stack_r, "red"), (stack_g, "green"), (stack_b, "blue")):
                    v = red if b == "red" else refl(b)
                    v = v.copy()
                    v[bad] = np.nan
                    lst.append(v)
            with np.errstate(all="ignore"):
                import warnings
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", RuntimeWarning)
                    ndvi[r0:r0 + rows] = np.nanmedian(np.stack(stack_ndvi), axis=0)
                    for i, lst in enumerate((stack_r, stack_g, stack_b)):
                        m = np.nanmedian(np.stack(lst), axis=0)
                        rgb[i, r0:r0 + rows] = np.clip(np.nan_to_num(m / 0.3 * 255), 0, 255).astype(np.uint8)

        for bands in handles:
            for src, vrt, _ in bands.values():
                vrt.close()
                src.close()

    tag = window_end.isoformat()
    ndvi_path = write_geotiff(Path(out_dir) / f"ndvi_{tag}.tif", ndvi, transform, epsg, nodata=np.nan)
    rgb_path = write_geotiff(Path(out_dir) / f"rgb_{tag}.tif", rgb, transform, epsg, nodata=0)
    return {"ndvi_path": ndvi_path, "rgb_path": rgb_path, "scene_count": len(handles),
            "cloud_pct": float(np.mean(clouds)) if clouds else None,
            "window_start": window_start}
