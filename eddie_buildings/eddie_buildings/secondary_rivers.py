# -*- coding: utf-8 -*-
"""
Secondary rivers and streams along the Alzette, rendered by TerriaJS / Cesium as CZML: yellow lines
clamped to the terrain, with the river names as labels. Display only: no water is simulated on them.

Source: the official network of the Administration de la gestion de l'eau (AGE), data.public.lu
"Cours d'eau" (https://data.public.lu/fr/datasets/cours-deau/, licence CC0), file cours-deau.gpkg,
downloaded by start.sh into data/raw/Rivers/ (see data/README.md). Its layers "Primäre Gewässer"
and "Sekundäre Gewässer" are used (EPSG:2169, name in FIRST_TOPO); the intermittent streams
("Temporär fliessende Bäche", unnamed) are left out, as are the piped stretches (Tuyaux = 1, under
ground) and the main river the twin simulates (MAIN_RIVERS), by name and, for its unnamed pieces,
by lying along it.

Only the lines inside the study area of the 3D buildings (the current reach's area) are kept,
like the place names. The labels are placed every LABEL_STEP_M along each named river, at least
LABEL_SPACING_M apart, shown up to LABEL_SHOW_UP_TO_M from the camera and smaller further away.
"""

import contextlib
import functools
import html
import os
import pathlib
import sqlite3

import geopandas as gpd
import numpy as np
import pandas as pd
from shapely.geometry import MultiLineString
from shapely.ops import linemerge

from eddie_buildings.buildings_3d import _area_for, _reach_key
from eddie_water_level.water_surface import RIVER_NAME


# ============================================================
# CONFIGURATION
# ============================================================

# data.public.lu "Cours d'eau" (AGE), mounted into the backend by docker-compose.override.yml.
SECONDARY_RIVERS_GPKG = pathlib.Path(
    os.environ.get("SECONDARY_RIVERS_GPKG", "/app/data/rivers/cours-deau.gpkg")
)
# Layers used, by the start of their name (they are named in German, with umlauts).
LAYER_PREFIXES = ("prim", "sek")
NAME_COLUMN = "FIRST_TOPO"
PIPED_COLUMN = "Tuyaux"

# Rivers the twin simulates (drawn as 3D water): left out, so they are not drawn twice.
MAIN_RIVERS = (RIVER_NAME,)
# An unnamed line with at least this share of its length this close to a main river is a piece of it.
MAIN_RIVER_BUFFER_M = 20.0
MAIN_RIVER_SHARE = 0.5

# Yellow: visible over the orthophoto, distinct from the blue water and the light-blue tributaries.
LINE_RGBA = [255, 210, 0, 235]
LINE_WIDTH_PX = 3.0
LABEL_RGBA = [255, 236, 140, 255]
LABEL_OUTLINE_RGBA = [20, 20, 20, 255]
LABEL_FONT = "600 14px sans-serif"

LABEL_STEP_M = 800.0
LABEL_SPACING_M = 500.0
LABEL_SHOW_UP_TO_M = 6000.0
# Label scale at 300 m and at LABEL_SHOW_UP_TO_M from the camera.
LABEL_SCALE = [300.0, 1.0, LABEL_SHOW_UP_TO_M, 0.6]
# Lines are simplified to this many metres (the labels follow the simplified lines).
SIMPLIFY_M = 2.0


def available() -> bool:
    """True when the data file is there (the map leaves the layer out otherwise)."""
    return SECONDARY_RIVERS_GPKG.is_file()


# ============================================================
# LINES
# ============================================================

def _layers() -> list:
    """The used feature layers of the GeoPackage (read from its gpkg_contents table)."""
    with contextlib.closing(sqlite3.connect(SECONDARY_RIVERS_GPKG.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        names = [row[0] for row in connection.execute(
            "SELECT table_name FROM gpkg_contents WHERE data_type = 'features'")]
    return [name for name in names if name.casefold().startswith(LAYER_PREFIXES)]


def _name(value):
    if value is None or (not isinstance(value, str) and pd.isna(value)):
        return None
    value = str(value).strip()
    return value or None


@functools.lru_cache(maxsize=1)
def _network() -> gpd.GeoDataFrame:
    """Every non-piped line of the used layers, with its name (None when unnamed), EPSG:2169."""
    if not available():
        raise FileNotFoundError(
            f"Secondary rivers not found: {SECONDARY_RIVERS_GPKG}. Run ./start.sh (it downloads "
            "cours-deau.gpkg from data.public.lu into data/raw/Rivers/), see data/README.md."
        )
    frames = []
    for layer in _layers():
        frame = gpd.read_file(SECONDARY_RIVERS_GPKG, layer=layer)
        frame = frame.to_crs(2169) if frame.crs else frame.set_crs(2169)
        if PIPED_COLUMN in frame:
            frame = frame[frame[PIPED_COLUMN].astype(str).str.strip() != "1"]
        names = frame[NAME_COLUMN].map(_name) if NAME_COLUMN in frame else pd.Series(None, index=frame.index)
        frames.append(gpd.GeoDataFrame({"name": names}, geometry=frame.geometry, crs=2169))
    if not frames:
        raise FileNotFoundError(f"{SECONDARY_RIVERS_GPKG} has no primary or secondary river layer.")
    network = pd.concat(frames, ignore_index=True)
    network = network[network.geometry.notna() & ~network.geometry.is_empty]
    return gpd.GeoDataFrame(network, geometry="geometry", crs=2169)


@functools.lru_cache(maxsize=8)
def lines(reach_key=None) -> gpd.GeoDataFrame:
    """
    The secondary rivers in the study area of a reach (None: the original river corridor).

    Returns
    -------
    gpd.GeoDataFrame
        Columns name (None when unnamed) and geometry (EPSG:2169 lines).
    """
    network = _network()
    main_names = {name.casefold() for name in MAIN_RIVERS}
    is_main = network["name"].map(lambda name: name is not None and name.casefold() in main_names)
    main = network[is_main].geometry.unary_union
    network = network[~is_main]
    if main is not None and not main.is_empty:
        # Unnamed pieces of a main river (bridges, side arms recorded without a name).
        along = main.buffer(MAIN_RIVER_BUFFER_M)
        share = network.geometry.intersection(along).length / network.geometry.length.clip(lower=1e-9)
        network = network[~(network["name"].isna() & (share >= MAIN_RIVER_SHARE))]

    area = _area_for(reach_key)
    network = network[network.intersects(area)].copy()
    network["geometry"] = network.geometry.intersection(area).simplify(SIMPLIFY_M)
    network = network[~network.geometry.is_empty]
    return gpd.GeoDataFrame(network, geometry="geometry", crs=2169)


def _parts(geometry) -> list:
    """The LineStrings of a line geometry (merged where they touch)."""
    if isinstance(geometry, MultiLineString):
        geometry = linemerge(geometry)
    return [part for part in getattr(geometry, "geoms", [geometry]) if part.geom_type == "LineString" and part.length > 0]


def label_points(network: gpd.GeoDataFrame) -> list:
    """
    (name, point) of each label: every LABEL_STEP_M along each named river (the longest rivers
    first), leaving out any closer than LABEL_SPACING_M to a label already placed.
    """
    candidates = []
    for name, group in network[network["name"].notna()].groupby("name"):
        for part in _parts(group.geometry.unary_union):
            if part.length > LABEL_STEP_M:
                distances = np.arange(LABEL_STEP_M / 2, part.length, LABEL_STEP_M)
            else:
                distances = [part.length / 2]
            for distance in distances:
                candidates.append((-part.length, name, part.interpolate(distance)))
    kept, grid = [], {}
    for _, name, point in sorted(candidates, key=lambda item: item[0]):
        key = (int(point.x // LABEL_SPACING_M), int(point.y // LABEL_SPACING_M))
        neighbours = [grid.get((key[0] + dx, key[1] + dy), []) for dx in (-1, 0, 1) for dy in (-1, 0, 1)]
        if any(point.distance(other) < LABEL_SPACING_M for cell in neighbours for other in cell):
            continue
        grid.setdefault(key, []).append(point)
        kept.append((name, point))
    return kept


# ============================================================
# CZML
# ============================================================

def build_czml() -> list:
    """CZML document of the secondary rivers of the current reach: clamped lines and name labels."""
    network = lines(_reach_key())
    czml = [{"id": "document", "name": "Secondary rivers and streams", "version": "1.0"}]
    lines_4326 = network.to_crs(4326)
    for index, row in lines_4326.iterrows():
        for number, part in enumerate(_parts(row.geometry)):
            positions = []
            for lon, lat in part.coords:
                positions += [round(lon, 7), round(lat, 7), 0]
            name = row["name"] or "Unnamed stream"
            czml.append({
                "id": f"secondary-river-{index}-{number}",
                "name": name,
                "description": f"<b>{html.escape(name)}</b><br>Secondary river or stream (AGE, data.public.lu)",
                "properties": {"name": name, "source": "AGE, Cours d'eau (data.public.lu, CC0)"},
                "polyline": {
                    "positions": {"cartographicDegrees": positions},
                    "clampToGround": True,
                    "width": LINE_WIDTH_PX,
                    "material": {"solidColor": {"color": {"rgba": LINE_RGBA}}},
                },
            })
    placed = label_points(network)
    labels = gpd.GeoSeries([point for _, point in placed], crs=2169).to_crs(4326)
    for number, ((name, _), point) in enumerate(zip(placed, labels)):
        czml.append({
            "id": f"secondary-river-label-{number}",
            "name": name,
            "position": {"cartographicDegrees": [round(point.x, 7), round(point.y, 7), 0]},
            "label": {
                "text": name,
                "font": LABEL_FONT,
                "style": "FILL_AND_OUTLINE",
                "fillColor": {"rgba": LABEL_RGBA},
                "outlineColor": {"rgba": LABEL_OUTLINE_RGBA},
                "outlineWidth": 3,
                "heightReference": "CLAMP_TO_GROUND",
                "verticalOrigin": "BOTTOM",
                "pixelOffset": {"cartesian2": [0, -6]},
                "scaleByDistance": {"nearFarScalar": LABEL_SCALE},
                "distanceDisplayCondition": {"distanceDisplayCondition": [0.0, LABEL_SHOW_UP_TO_M]},
                # Not hidden by the 3D buildings or the terrain it is clamped to.
                "disableDepthTestDistance": 1.0e10,
            },
        })
    return czml
