"""Live canopy height from the Meta/WRI 1 m Global Canopy Height Map (CC BY 4.0).

The dataset is published on the AWS Open Data Registry as GeoTIFF tiles named
by Bing-style QuadKey, with a tiles.geojson index. We read the tiles that
intersect the region, resample them onto the region's UTM grid (default 2 m),
and keep the max where tiles overlap.

Attribution: "High Resolution Canopy Height Maps by WRI and Meta. Source
imagery for CHM (c) 2016 Maxar."
"""
from __future__ import annotations

import logging
from pathlib import Path

import numpy as np
import rasterio
import requests
from affine import Affine
from rasterio.enums import Resampling
from rasterio.vrt import WarpedVRT
from shapely.geometry import box, shape

from ..raster import write_geotiff
from .sentinel2 import GDAL_ENV

log = logging.getLogger(__name__)


def tiles_for_bbox(index_url: str, bbox: list[float]) -> list[str]:
    r = requests.get(index_url, timeout=120)
    r.raise_for_status()
    area = box(*bbox)
    keys = []
    for f in r.json()["features"]:
        if shape(f["geometry"]).intersects(area):
            p = f.get("properties", {})
            keys.append(str(p.get("tile") or p.get("quadkey") or p.get("id")))
    return keys


def build_canopy(cfg: dict, epsg: int, bounds_utm: tuple, out_path: Path) -> str:
    from ..geo import project_point

    res = float(cfg["sources"].get("canopy_resolution_m", 2))
    minx, miny, maxx, maxy = bounds_utm
    w, h = int(np.ceil((maxx - minx) / res)), int(np.ceil((maxy - miny) / res))
    transform = Affine(res, 0, minx, 0, -res, maxy)
    lon0, lat0 = project_point(minx, miny, epsg, 4326)
    lon1, lat1 = project_point(maxx, maxy, epsg, 4326)

    keys = tiles_for_bbox(cfg["sources"]["canopy_tiles_index"], [lon0, lat0, lon1, lat1])
    if not keys:
        raise RuntimeError("no canopy-height tiles cover this region")
    out = np.full((h, w), np.nan, dtype=np.float32)
    base = cfg["sources"]["canopy_tiles_base"].rstrip("/")
    with rasterio.Env(**GDAL_ENV):
        for k in keys:
            url = f"/vsicurl/{base}/{k}.tif" if base.startswith("http") else f"{base}/{k}.tif"
            try:
                with rasterio.open(url) as src, WarpedVRT(
                        src, crs=f"EPSG:{epsg}", transform=transform, width=w, height=h,
                        resampling=Resampling.max, nodata=np.nan) as vrt:
                    a = vrt.read(1).astype(np.float32)
                    if src.nodata is not None:
                        a[a == src.nodata] = np.nan
                    out = np.fmax(out, a)
            except Exception as e:
                log.warning("canopy tile %s failed: %s", k, e)
    return write_geotiff(out_path, out, transform, epsg, nodata=np.nan)
