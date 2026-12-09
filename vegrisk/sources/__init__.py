"""Data sources. Each source has a live implementation and a demo (synthetic) one
with the same interface, selected by the region's `mode`."""
from __future__ import annotations


def lines_source(cfg: dict):
    if cfg["mode"] == "demo":
        from . import demo
        return demo.fetch_lines
    from . import osm
    return osm.fetch_lines


def imagery_source(cfg: dict):
    if cfg["mode"] == "demo":
        from . import demo
        return demo.build_composite
    from . import sentinel2
    return sentinel2.build_composite


def canopy_source(cfg: dict):
    if cfg["mode"] == "demo":
        from . import demo
        return demo.build_canopy
    from . import canopy
    return canopy.build_canopy


def weather_source(cfg: dict):
    if cfg["weather"]["provider"] == "demo":
        from . import demo
        return demo.fetch_forecast
    from . import weather
    return weather.fetch_forecast
