"""Customer line uploads: GeoJSON, KML, or a zipped shapefile.

Recognised attribute names (case-insensitive):
  voltage_kv | voltage | kv     -> voltage in kV (values > 1000 are treated as volts)
  feeder_id | feeder | circuit  -> feeder / circuit ID
  name                          -> display name
"""
from __future__ import annotations

import io
import json
import re
import zipfile
import xml.etree.ElementTree as ET

from pyproj import CRS, Transformer
from shapely.geometry import LineString, MultiLineString, shape
import numpy as np
import shapely


def _props(p: dict) -> dict:
    low = {str(k).lower(): v for k, v in (p or {}).items()}
    kv = None
    for key in ("voltage_kv", "voltage", "kv"):
        if low.get(key) not in (None, ""):
            try:
                kv = float(str(low[key]).split(";")[0])
                kv = kv / 1000 if kv > 1000 else kv
            except ValueError:
                pass
            break
    feeder = next((str(low[k]) for k in ("feeder_id", "feeder", "circuit") if low.get(k)), None)
    return {"voltage_kv": kv, "feeder_id": feeder, "name": low.get("name")}


def _explode(geom):
    if isinstance(geom, LineString):
        yield geom
    elif isinstance(geom, MultiLineString):
        yield from geom.geoms


def parse_geojson(raw: bytes) -> list[dict]:
    data = json.loads(raw)
    feats = data["features"] if data.get("type") == "FeatureCollection" else [data]
    out = []
    for i, f in enumerate(feats):
        g = shape(f["geometry"])
        p = _props(f.get("properties", {}))
        for j, part in enumerate(_explode(g)):
            out.append({"geometry": part, "ext_id": f"upload-{i}-{j}", "source": "customer", **p})
    return out


def parse_kml(raw: bytes) -> list[dict]:
    root = ET.fromstring(raw)
    ns = {"k": re.match(r"\{(.*)\}", root.tag).group(1)} if root.tag.startswith("{") else {"k": ""}
    q = (lambda t: f"k:{t}") if ns["k"] else (lambda t: t)
    out = []
    for i, pm in enumerate(root.iter(f"{{{ns['k']}}}Placemark" if ns["k"] else "Placemark")):
        props = {}
        name = pm.find(q("name"), ns)
        if name is not None:
            props["name"] = name.text
        for d in pm.iter(f"{{{ns['k']}}}Data" if ns["k"] else "Data"):
            v = d.find(q("value"), ns)
            props[d.get("name")] = v.text if v is not None else None
        for sd in pm.iter(f"{{{ns['k']}}}SimpleData" if ns["k"] else "SimpleData"):
            props[sd.get("name")] = sd.text
        p = _props(props)
        for j, ls in enumerate(pm.iter(f"{{{ns['k']}}}LineString" if ns["k"] else "LineString")):
            c = ls.find(q("coordinates"), ns)
            if c is None or not c.text:
                continue
            pts = []
            for tok in c.text.split():
                parts = tok.split(",")
                pts.append((float(parts[0]), float(parts[1])))
            if len(pts) >= 2:
                out.append({"geometry": LineString(pts), "ext_id": f"kml-{i}-{j}", "source": "customer", **p})
    return out


def parse_shapefile_zip(raw: bytes) -> list[dict]:
    import shapefile  # pyshp

    zf = zipfile.ZipFile(io.BytesIO(raw))
    names = zf.namelist()
    base = next(n[:-4] for n in names if n.lower().endswith(".shp"))

    def get(ext):
        for n in names:
            if n.lower() == (base + ext).lower():
                return io.BytesIO(zf.read(n))
        return None

    reader = shapefile.Reader(shp=get(".shp"), shx=get(".shx"), dbf=get(".dbf"))
    prj = get(".prj")
    tf = None
    if prj is not None:
        crs = CRS.from_wkt(prj.read().decode("utf-8", "ignore"))
        if crs.to_epsg() != 4326:
            tf = Transformer.from_crs(crs, CRS.from_epsg(4326), always_xy=True).transform
    fields = [f[0] for f in reader.fields[1:]]
    out = []
    for i, sr in enumerate(reader.iterShapeRecords()):
        g = shape(sr.shape.__geo_interface__)
        if tf:
            g = shapely.transform(g, lambda c: np.column_stack(tf(c[:, 0], c[:, 1])))
        p = _props(dict(zip(fields, sr.record)))
        for j, part in enumerate(_explode(g)):
            out.append({"geometry": part, "ext_id": f"shp-{i}-{j}", "source": "customer", **p})
    return out


def parse_upload(filename: str, raw: bytes) -> list[dict]:
    fn = filename.lower()
    if fn.endswith((".geojson", ".json")):
        return parse_geojson(raw)
    if fn.endswith(".kml"):
        return parse_kml(raw)
    if fn.endswith(".zip"):
        return parse_shapefile_zip(raw)
    raise ValueError("unsupported file type: use .geojson, .kml or a zipped shapefile (.zip)")
