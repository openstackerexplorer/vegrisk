# VegRisk MVP

Vegetation risk scoring along power-line corridors. VegRisk splits a line network into 100 m segments, measures tree height, vegetation density and regrowth inside each segment's corridor from open satellite data, scores every segment 0–100, and turns the riskiest ones into work orders for trimming crews. Weather forecasts raise alerts on risky feeders before storms.

It is built from the *VegRisk MVP Product Specification* and runs end to end on a synthetic demo region with no setup beyond Python.

## Quick start

```bash
pip install -r requirements.txt
python -m vegrisk.cli demo      # builds the synthetic demo region (~30 s)
python -m vegrisk.cli serve     # http://localhost:8000  (API docs at /docs)
```

Or with Docker (builds the demo on first start, and runs the scheduler as a second service):

```bash
docker compose up --build       # http://localhost:8000
```

Demo accounts:

| Email | Password | Role |
| --- | --- | --- |
| planner@vegrisk.local | planner123 | Vegetation planner (primary user) |
| supervisor@vegrisk.local | supervisor123 | Field supervisor |
| manager@vegrisk.local | manager123 | Operations manager (view only) |
| admin@vegrisk.local | admin123 | Admin |

Change these before any real deployment (`python -m vegrisk.cli user <email> <role> <password>`).

## The demo region

`config/regions/demo.yaml` is a **synthetic** district in Kerala: 268 km of 220/110/11 kV line from four substations, a canopy-height field with forest patches and a town, six monthly Sentinel-2-style composites (May–Oct 2026) with monsoon cloud gaps and patchy regrowth, an imported trimming history, two trimming jobs that later scans detect and verify, and a storm cell over the north-west forest belt. Nothing in it is real utility data; the UI shows a banner saying so.

## Running on real data

Copy `config/regions/example-live.yaml`, set `id`, `name` and `bbox` (lon/lat), keep `mode: live`, then:

```bash
python -m vegrisk.cli network <region>   # lines from OpenStreetMap + canopy height
python -m vegrisk.cli scan <region>      # Sentinel-2 composite + scoring
python -m vegrisk.cli weather <region>   # Open-Meteo forecast + alerts
python -m vegrisk.cli scheduler          # keeps scans monthly and weather 6-hourly
```

Upload your own line GIS (GeoJSON, KML or zipped shapefile) on the Admin screen; it replaces OSM lines in the area it covers. Recognised attributes: `voltage_kv`, `feeder_id`, `name`.

| Source | Used for | Licence notes |
| --- | --- | --- |
| Sentinel-2 L2A via Earth Search STAC (`sentinel-2-c1-l2a`) | NDVI, density, regrowth, true colour | Copernicus open data; attribute |
| Meta/WRI 1 m canopy height (AWS Open Data) | Tree height | CC BY 4.0; attribute WRI and Meta |
| OpenStreetMap `power=line` / `minor_line` | Line network | ODbL; attribute OSM contributors |
| Open-Meteo forecast | Gusts and rain | Free tier is non-commercial; set `weather.open_meteo_api_key` for commercial use |
| OpenStreetMap tiles (web basemap) | Background map | Fine for a pilot; use a commercial tile provider in production (`BASEMAP` in `web/js/map.js`) |

**What has been verified:** the live Sentinel-2, canopy and weather code paths are covered by offline tests that feed them local files shaped like the real ones (cloud masking, the Collection-1 reflectance offset, resampling, rolling 24 h rain). They have **not** been run against the live services from the build environment, which had no outbound access. Before a pilot, run `network` and `scan` once on a small live region and check the output, in particular the canopy tile index path in `example-live.yaml`.

## Architecture, layer by layer

```
config/regions/*.yaml        region settings (buffers, weights, thresholds, currency)
vegrisk/
  config.py                  defaults + YAML + admin overrides, validation
  db.py                      storage layer (SQLite; schema = spec 4.4)
  geo.py, raster.py          CRS helpers, chunked zonal stats, tile + chip rendering
  sources/                   DATA: osm, upload, sentinel2, canopy, weather (live) + demo (synthetic)
  pipelines/                 PROCESSING
    network.py   P1          clean, merge, split into stable segments, corridors, canopy height
    scan.py      P2          composite, zonal stats, growth vs last clear scan, quality gate, auto-verify
    score.py     P3          rule-based 0-100 score, bands, explanations
    weather_check.py  P4     grid forecast, thresholds, per-feeder alerts, dedupe, email
    workorders.py F5         job grouping, estimates, status workflow, CSV + PDF job packs
  api/app.py                 API: REST v1, raster tiles, role-based auth
  cli.py                     pipelines, demo bootstrap, scheduler, user admin
web/                         VISUALIZATION: risk map, segment detail, dashboard, work orders, admin
tests/                       unit, live-source (offline) and end-to-end API tests
```

### Data layer
Every source has a live and a demo implementation with the same interface, chosen by the region's `mode`. Geometry is stored twice: in the region's UTM CRS for analysis and as WGS84 GeoJSON plus a bounding box for map queries. Raster outputs (NDVI, true colour, canopy) are tiled GeoTIFFs with overviews under `data/<region>/`.

### Processing layer
- **P1 network:** clips to the region, drops duplicates, snaps gaps under 5 m and merges per feeder, drops stubs, cuts 100 m segments (a short tail joins the previous one), and gives each a stable ID from its geometry, so rebuilding with unchanged input keeps every ID. Corridors use flat end caps so neighbouring segments don't overlap.
- **P2 scan:** zonal statistics are computed in 2048-pixel chunks and keep only corridor pixels, so memory scales with corridor area. Regrowth is measured against the most recent scan where that segment was cloud-free, so cloudy months don't fake growth. A scan with more than 20% low-confidence segments is marked degraded and the UI keeps showing the last complete scan.
- **P3 score:** `Risk = 100 × (0.35 H + 0.25 D + 0.20 G + 0.10 T + 0.10 C)`, all weights and thresholds in config, every factor stored for explanations. Manual band overrides survive re-scoring of the same scan and expire at the next scan.
- **P4 weather:** forecasts on a 0.05° grid (one call covers many segments), severity Watch / Warning / Severe, one alert per feeder, no repeat within 24 h unless severity rises.

### API layer
FastAPI, OpenAPI docs at `/docs`. Endpoints follow spec 7.2: regions, feeders, segments (list with filters, GeoJSON, detail, history, imagery chips, override), dashboard, work orders (create, status, photo, PDF/CSV export), alerts, scans and pipeline runs, line upload, users, audit log, and `/tiles/{region}/{ndvi|rgb|canopy}/{z}/{x}/{y}.png`. Roles: viewer < supervisor < planner < admin.

### Visualization layer
A no-build web app (MapLibre GL, vanilla JS modules). Risk map with band, feeder, voltage, change and confidence filters; ranked list of the riskiest segments in view; shift-drag box selection; segment detail with a score-composition bar against the band thresholds, factor explanations, score history and before/after imagery; dashboard; work-order workflow with job map and exports; admin for pipelines, scoring settings, line upload and users. Desktop-first; the work-order screens work on a phone.

## Where the MVP differs from the spec, and the upgrade path

| Spec | MVP | Why / upgrade |
| --- | --- | --- |
| PostgreSQL + PostGIS | SQLite + Shapely | Zero setup. `db.py` is the only module that touches SQL connections; bbox queries map directly to PostGIS `&&`. |
| Martin vector tiles | GeoJSON per region | Fine to ~20k segments. Swap `segments.geojson` for Martin MVT above that. |
| TiTiler raster tiles | Python renderer with an LRU cache | Same URL pattern; point the map at TiTiler later. |
| Prefect orchestration | `cli scheduler` loop + background jobs | Each pipeline is idempotent and keyed by scan, so moving to Prefect is wrapping, not rewriting. |
| React + Vite | Vanilla JS modules | No build step for the MVP. |

## Tests

```bash
python -m pytest -q        # 22 tests, ~45 s (builds the demo in a temp directory)
```
