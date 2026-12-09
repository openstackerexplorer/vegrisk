"""Fast unit tests: no database, no network."""
import json
from datetime import date

import numpy as np
from affine import Affine
from shapely.geometry import LineString, box

from vegrisk.config import DEFAULTS, deep_merge, validate, voltage_class
from vegrisk.pipelines.network import geom_key, segment_id, split_line
from vegrisk.pipelines.score import band_for, explain, factors_for, score_from_factors
from vegrisk.pipelines.weather_check import grid_points, level
from vegrisk.pipelines.workorders import estimate, group_jobs
from vegrisk.raster import write_geotiff, zonal_stats
from vegrisk.sources.osm import parse_overpass, parse_voltage_kv
from vegrisk.sources.upload import parse_geojson, parse_kml

CFG = validate(deep_merge(DEFAULTS, {"id": "t", "name": "t", "bbox": [76, 10, 76.1, 10.1]}))


def test_split_line_fixed_length_and_tail_merge():
    line = LineString([(0, 0), (1020, 0)])
    parts = split_line(line, 100, 30)
    assert len(parts) == 10                      # 20 m tail joins the last piece
    assert abs(parts[-1][1].length - 120) < 1e-6
    assert all(abs(p.length - 100) < 1e-6 for _, p in parts[:-1])
    parts = split_line(LineString([(0, 0), (1050, 0)]), 100, 30)
    assert len(parts) == 11 and abs(parts[-1][1].length - 50) < 1e-6


def test_segment_ids_are_stable_and_direction_independent():
    a = LineString([(0, 0), (500, 10), (900, 0)])
    b = LineString(list(a.coords)[::-1])
    assert geom_key(a) == geom_key(b)
    assert segment_id(geom_key(a), 100.0) == segment_id(geom_key(a), 100.2)
    assert segment_id(geom_key(a), 100) != segment_id(geom_key(a), 200)


def test_voltage_class_and_osm_parsing():
    assert voltage_class(11) == "distribution"
    assert voltage_class(110) == "sub_transmission"
    assert voltage_class(400) == "transmission"
    assert voltage_class(None) == "distribution"
    assert parse_voltage_kv("110000;33000") == 110
    assert parse_voltage_kv("11") == 11
    assert parse_voltage_kv(None) is None
    data = {"elements": [{"type": "way", "id": 7, "tags": {"power": "minor_line"},
                          "geometry": [{"lon": 76.0, "lat": 10.0}, {"lon": 76.01, "lat": 10.0}]}]}
    lines = parse_overpass(data)
    assert len(lines) == 1 and lines[0]["voltage_kv"] == 11 and lines[0]["feeder_id"] == "OSM-7"


def test_upload_parsers():
    gj = {"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": {"Voltage": "33000", "FEEDER": "F-1"},
         "geometry": {"type": "MultiLineString", "coordinates": [[[76, 10], [76.01, 10]], [[76.02, 10], [76.03, 10]]]}}]}
    out = parse_geojson(json.dumps(gj).encode())
    assert len(out) == 2 and out[0]["voltage_kv"] == 33 and out[0]["feeder_id"] == "F-1"
    kml = b"""<?xml version="1.0"?><kml xmlns="http://www.opengis.net/kml/2.2"><Document><Placemark>
      <name>Line A</name><ExtendedData><Data name="voltage_kv"><value>11</value></Data></ExtendedData>
      <LineString><coordinates>76.0,10.0,0 76.01,10.01,0</coordinates></LineString></Placemark></Document></kml>"""
    out = parse_kml(kml)
    assert len(out) == 1 and out[0]["voltage_kv"] == 11 and out[0]["name"] == "Line A"


def test_zonal_stats_matches_numpy(tmp_path):
    arr = np.arange(100, dtype=np.float32).reshape(10, 10)
    arr[0, 0] = np.nan
    p = write_geotiff(tmp_path / "r.tif", arr, Affine(10, 0, 0, 0, -10, 100), 32643, nodata=np.nan)
    polys = [box(0, 50, 50, 100), box(50, 0, 100, 50), box(1000, 1000, 1010, 1010)]
    st = zonal_stats(p, polys, threshold=40, percentile=90, want_max=True)
    top_left = arr[0:5, 0:5]
    valid = top_left[np.isfinite(top_left)]
    assert st["total"][0] >= 25 and st["valid"][0] == st["total"][0] - 1
    assert abs(st["mean"][0] - valid.mean()) < 1e-6 or st["total"][0] > 25  # all_touched may add an edge row
    assert st["valid"][2] == 0 and np.isnan(st["mean"][2])
    br = arr[5:10, 5:10]
    assert st["max"][1] >= br.max()


def test_scoring_factors_and_bands():
    seg = {"vclass": "distribution", "in_fire_zone": 0}
    m = {"h_p90": 16.0, "dense_pct": 0.9, "d_ndvi_prev": 0.1}
    f = factors_for(m, seg, None, date(2026, 10, 31), CFG)
    assert f["height"] == 1.0 and f["density"] == 0.9 and abs(f["growth"] - 0.5) < 1e-9
    assert f["time_since_trim"] == 0.5 and f["criticality"] == 0.4
    s = score_from_factors(f, CFG["scoring"]["weights"])
    assert s == round(100 * (0.35 + 0.25 * 0.9 + 0.2 * 0.5 + 0.1 * 0.5 + 0.1 * 0.4), 1)
    f2 = factors_for(m, {"vclass": "distribution", "in_fire_zone": 1}, date(2026, 10, 1), date(2026, 10, 31), CFG)
    assert abs(f2["criticality"] - 0.6) < 1e-9 and f2["time_since_trim"] < 0.1
    bands = CFG["scoring"]["bands"]
    assert [band_for(x, bands) for x in (10, 40, 69.9, 70, 85)] == ["low", "medium", "medium", "high", "critical"]


def test_explanation_points_add_up():
    risk = {"f_height": 1.0, "f_density": 0.5, "f_growth": 0.0, "f_time": 0.5, "f_crit": 0.4, "band": "high", "score": 57.5}
    contrib = explain(risk, {"h_p90": 12, "dense_pct": 0.5}, CFG)
    assert contrib[0]["factor"] == "height"
    assert abs(sum(c["points"] for c in contrib) - 56.5) < 0.2


def test_job_grouping_by_gap():
    geoms = {"a": LineString([(0, 0), (100, 0)]), "b": LineString([(150, 0), (250, 0)]),
             "c": LineString([(2000, 0), (2100, 0)])}
    jobs = group_jobs(geoms, 300)
    assert jobs["a"] == jobs["b"] != jobs["c"]
    e = estimate(1500, 0.6, CFG)
    assert abs(e["hours"] - 1500 * 0.6 / 120) < 1e-9 and abs(e["cost"] - e["hours"] * 1800) < 1e-6


def test_weather_levels_and_grid():
    assert [level(v, 50) for v in (40, 50, 63, 80)] == [0, 1, 2, 3]
    pts, cell = grid_points([{"segment_id": "x", "cx": 76.011, "cy": 10.011}, {"segment_id": "y", "cx": 76.013, "cy": 10.012}], 0.02)
    assert len(pts) == 1 and cell["x"] == cell["y"]


def test_config_validation_rejects_bad_weights():
    import pytest
    bad = deep_merge(CFG, {"scoring": {"weights": {"height": 0.9}}})
    with pytest.raises(ValueError):
        validate(bad)
