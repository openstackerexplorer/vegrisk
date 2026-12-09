"""Live-source code paths, exercised offline with local files standing in for the remote ones."""
from datetime import date
from types import SimpleNamespace

import numpy as np
import rasterio
from affine import Affine

from vegrisk.config import DEFAULTS, deep_merge, validate
from vegrisk.raster import write_geotiff
from vegrisk.sources import canopy, sentinel2, weather

CFG = validate(deep_merge(DEFAULTS, {"id": "t", "name": "t", "bbox": [76.1, 10.45, 76.2, 10.55], "mode": "live"}))
EPSG = 32643
# A 2 km x 2 km area in UTM 43N near the demo region.
BOUNDS = (630000.0, 1160000.0, 632000.0, 1162000.0)


def _scene(tmp, i, cloudy_rows):
    """One fake Sentinel-2 L2A scene on a 20 m grid, as Collection-1 style DN with a -0.1 offset."""
    t = Affine(20, 0, BOUNDS[0] - 200, 0, -20, BOUNDS[3] + 200)
    shape = (120, 120)
    red = np.full(shape, 0.05, np.float32)
    nir = np.full(shape, 0.45, np.float32)       # NDVI = 0.8 (dense vegetation)
    nir[:, :60] = 0.10                           # west half: NDVI ~0.33
    dn = lambda refl: ((refl + 0.1) / 1e-4).astype(np.uint16)
    scl = np.full(shape, 4, np.uint8)            # 4 = vegetation
    scl[cloudy_rows] = 9                         # cloud
    assets = {}
    for name, arr in (("red", dn(red)), ("nir", dn(nir)), ("green", dn(red)), ("blue", dn(red)), ("scl", scl)):
        p = write_geotiff(tmp / f"s{i}_{name}.tif", arr, t, EPSG)
        extra = {} if name == "scl" else {"raster:bands": [{"scale": 1e-4, "offset": -0.1}]}
        assets[name] = SimpleNamespace(href=str(p), extra_fields=extra)
    return SimpleNamespace(id=f"scene{i}", assets=assets, properties={"eo:cloud_cover": 10.0 * i})


def test_sentinel2_composite_masks_clouds_and_applies_offset(tmp_path, monkeypatch):
    items = [_scene(tmp_path, 0, slice(0, 40)), _scene(tmp_path, 1, slice(40, 80)), _scene(tmp_path, 2, slice(0, 0))]
    monkeypatch.setattr(sentinel2, "search_items", lambda *a, **k: items)
    out = sentinel2.build_composite(CFG, EPSG, BOUNDS, 10.0, date(2026, 10, 1), date(2026, 10, 31), tmp_path)
    assert out["scene_count"] == 3
    with rasterio.open(out["ndvi_path"]) as src:
        nd = src.read(1)
        assert src.res == (10.0, 10.0) and src.crs.to_epsg() == EPSG
    east = nd[:, -50:]
    assert np.nanmean(east) > 0.75 and np.isfinite(east).mean() > 0.95   # clouds masked, median fills gaps
    assert np.nanmean(nd[:, :50]) < 0.45


def test_canopy_from_local_tiles(tmp_path, monkeypatch):
    t = Affine(1, 0, BOUNDS[0], 0, -1, BOUNDS[3])
    h = np.full((2000, 2000), 12.0, np.float32)
    (tmp_path / "chm").mkdir()
    write_geotiff(tmp_path / "chm" / "123.tif", h, t, EPSG, nodata=-1)
    monkeypatch.setattr(canopy, "tiles_for_bbox", lambda *a: ["123"])
    cfg = deep_merge(CFG, {"sources": {"canopy_tiles_base": str(tmp_path / "chm")}})
    p = canopy.build_canopy(cfg, EPSG, BOUNDS, tmp_path / "canopy.tif")
    with rasterio.open(p) as src:
        a = src.read(1)
    assert src.res == (2.0, 2.0) and np.nanmax(a) == 12.0


def test_open_meteo_summary():
    hours = [f"2026-11-05T{h:02d}:00" for h in range(24)] * 3
    gusts = [20] * 70 + [66, 70]
    rain = [0] * 48 + [3] * 24
    s = weather.summarize(hours, gusts, rain)
    assert s["max_gust_kmh"] == 70 and s["max_rain_24h_mm"] == 72
