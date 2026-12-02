"""Tributaries of the reach, for the map (change aoi-alzette-watersheds, design D5).

Whenever the reach centerline is shown, the watercourses flowing into the river along the reach
are drawn in baby blue next to it. The river itself is left out - it is the centerline.

Source: the official river-kilometre markers the centerline is built from (national dataset,
one point every 100 m per watercourse, EPSG:2169), both layers - primary and secondary
watercourses. Each stream's markers are joined into a line in kilometre order.

A stream is a tributary of the reach when its MOUTH (its lowest-kilometre marker) lies within
``MOUTH_MAX_M`` of the reach centerline, and it is drawn over its full recorded length, also
beyond the watersheds. Its own catchment is not shown: this layer is display only and changes no
dataset's area (the full contributing area is the "watersheds_gauged" variant). Streams flowing
into a tributary are not shown.

Revised 2026-12-02: the first version clipped OpenStreetMap waterways to the watersheds, which
showed unconnected unnamed fragments far from the river (drainage near the airport, whose link
to the Alzette is culverted and not in OSM). Only officially recorded watercourses are shown now.

Not cached in the database: ~12,000 points, read once per process.
"""
from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path

import geopandas as gpd
import pandas as pd
from shapely.geometry import LineString, Point

from eddie_aoi.constants import METRIC_CRS, PUBLISH_CRS

#: Same configuration as the reach's marker source (eddie_aoi.tasks), read here without
#: importing that module (it imports Celery).
MARKERS_PATH_ENV = "AOI_MARKERS_PATH"
DEFAULT_MARKERS_PATH = "/app/src/static/geo/kilometrage-des-cours-deau.gpkg"
MARKER_LAYERS = ("Kilometrierung primäre Gewässer", "Kilometrierung sekundäre Gewässer")
NAME_FIELD = "TOPONYME"
KM_FIELD = "KILO_KM"

#: A stream joins the reach when its mouth marker is this close to the centerline. Same value
#: as TRIBUTARY_MOUTH_MAX_M in eddie_water_level.water_surface.
MOUTH_MAX_M = 400.0
#: Consecutive markers further apart than this are not joined (markers are 100 m apart).
MAX_MARKER_GAP_M = 300.0

#: Baby blue (simplestyle-spec, as TerriaJS applies to GeoJSON).
TRIBUTARY_STYLE = {"stroke": "#89cff0", "stroke-width": 2, "fill-opacity": 0}


def markers_path() -> Path:
    return Path(os.environ.get(MARKERS_PATH_ENV, DEFAULT_MARKERS_PATH))


@lru_cache(maxsize=2)
def _read_markers(path: str, mtime: float, size: int) -> gpd.GeoDataFrame:
    """Every watercourse's kilometre markers, both layers, in the metric CRS."""
    frames = []
    for layer in MARKER_LAYERS:
        frame = gpd.read_file(path, layer=layer)
        if frame.crs is None:
            raise ValueError(f"{path} layer {layer} declares no CRS; do not guess it.")
        frames.append(frame.to_crs(METRIC_CRS)[[NAME_FIELD, KM_FIELD, "geometry"]])
    markers = gpd.GeoDataFrame(pd.concat(frames, ignore_index=True), geometry="geometry", crs=METRIC_CRS)
    return markers[markers[NAME_FIELD].notna()].reset_index(drop=True)


def read_markers(path: Path | None = None) -> gpd.GeoDataFrame:
    resolved = Path(path) if path is not None else markers_path()
    stat = resolved.stat()
    return _read_markers(str(resolved), stat.st_mtime, stat.st_size)


def stream_lines(points: list[Point]) -> list[LineString]:
    """Markers in kilometre order joined into lines, split where a gap is too large."""
    lines, run = [], []
    for point in points:
        if run and point.distance(run[-1]) > MAX_MARKER_GAP_M:
            if len(run) > 1:
                lines.append(LineString(run))
            run = []
        run.append(point)
    if len(run) > 1:
        lines.append(LineString(run))
    return lines


def tributaries(markers: gpd.GeoDataFrame, centerline, river: str) -> gpd.GeoDataFrame:
    """The official watercourses whose mouth lies on the reach, each in full (metric CRS)."""
    river_key = river.strip().casefold()
    rows = []
    for name, stream in markers.groupby(NAME_FIELD):
        if str(name).strip().casefold() == river_key:
            continue
        stream = stream.sort_values(KM_FIELD)
        mouth = stream.geometry.iloc[0]
        distance = mouth.distance(centerline)
        if distance > MOUTH_MAX_M:
            continue
        for line in stream_lines(list(stream.geometry)):
            rows.append({
                "name": str(name),
                "km_from": round(float(stream[KM_FIELD].min()), 1),
                "km_to": round(float(stream[KM_FIELD].max()), 1),
                "mouth_distance_m": round(float(distance)),
                "length_m": round(line.length),
                "geometry": line,
            })
    return gpd.GeoDataFrame(rows, columns=["name", "km_from", "km_to", "mouth_distance_m",
                                           "length_m", "geometry"],
                            geometry="geometry", crs=METRIC_CRS)


def tributaries_geojson(conn, reach_id: str, path: Path | None = None) -> dict | None:
    """The reach's tributaries as a GeoJSON FeatureCollection in EPSG:4326 (None: unknown reach)."""
    from eddie_aoi.store import read_cached

    cached = read_cached(conn, reach_id)
    if cached is None or cached.reach is None:
        return None
    lines = tributaries(read_markers(path), cached.reach.centerline, cached.river)
    lines = lines.assign(reach_id=reach_id)
    collection = json.loads(lines.to_crs(PUBLISH_CRS).to_json(drop_id=True))
    collection["name"] = f"aoi_{reach_id}_tributaries"
    return collection
