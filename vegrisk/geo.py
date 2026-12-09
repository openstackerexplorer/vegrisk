"""Coordinate helpers: WGS84 <-> region UTM, plus small geometry utilities."""
from __future__ import annotations

import json
import math
from functools import lru_cache

from pyproj import CRS, Transformer
from shapely import wkb
from shapely.geometry import mapping, shape
from shapely.geometry.base import BaseGeometry
import numpy as np
import shapely


def utm_epsg_for(lon: float, lat: float) -> int:
    """EPSG code of the UTM zone containing (lon, lat). e.g. most of western India -> 32643."""
    zone = int(math.floor((lon + 180) / 6) + 1)
    return (32600 if lat >= 0 else 32700) + zone


def region_epsg(bbox: list[float]) -> int:
    return utm_epsg_for((bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2)


@lru_cache(maxsize=32)
def _tf(src: int, dst: int) -> Transformer:
    return Transformer.from_crs(CRS.from_epsg(src), CRS.from_epsg(dst), always_xy=True)


def _reproject(geom: BaseGeometry, tf: Transformer) -> BaseGeometry:
    def f(c):
        x, y = tf.transform(c[:, 0], c[:, 1])
        return np.column_stack([x, y])
    return shapely.transform(geom, f)


def to_utm(geom: BaseGeometry, epsg: int) -> BaseGeometry:
    return _reproject(geom, _tf(4326, epsg))


def to_wgs(geom: BaseGeometry, epsg: int) -> BaseGeometry:
    return _reproject(geom, _tf(epsg, 4326))


def project_point(x: float, y: float, src: int, dst: int) -> tuple[float, float]:
    return _tf(src, dst).transform(x, y)


def dumps_wkb(geom: BaseGeometry) -> bytes:
    return wkb.dumps(geom)


def loads_wkb(b: bytes) -> BaseGeometry:
    return wkb.loads(b)


def geojson_str(geom: BaseGeometry, precision: int = 6) -> str:
    def rnd(o):
        if isinstance(o, float):
            return round(o, precision)
        if isinstance(o, (list, tuple)):
            return [rnd(x) for x in o]
        if isinstance(o, dict):
            return {k: rnd(v) for k, v in o.items()}
        return o
    return json.dumps(rnd(mapping(geom)), separators=(",", ":"))


def geom_from_geojson(obj) -> BaseGeometry:
    if isinstance(obj, str):
        obj = json.loads(obj)
    return shape(obj)


def gmaps_link(lon: float, lat: float) -> str:
    return f"https://www.google.com/maps?q={lat:.6f},{lon:.6f}"
