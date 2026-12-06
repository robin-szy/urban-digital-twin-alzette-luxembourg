# -*- coding: utf-8 -*-
"""
3D buildings for the Alzette, rendered by TerriaJS / Cesium as CZML.

Method
------
Building footprints (ACT 2023 national buildings, or OpenStreetMap)
    -> keep the footprints in the river corridor
    -> height of each building, from the first source that has it:
         1. INSPIRE Building 3D (ACT 2023, measured heightAboveGround), joined by building id
         2. OpenStreetMap "height" or "building:levels" tags, when the footprint data has them
         3. the average height BUILDING_HEIGHT_M (environment variable, default 10 m,
            or ?height_m= on the endpoint)
    -> ground height from the terrain DEM under each footprint
    -> CZML polygons extruded from the ground, with every attribute as
       properties (shown by Terria when a building is clicked).

Flood status, tested in 2D on the footprint base: orange when the footprint
touches or partly overlaps the water, red when it lies fully in it. The water is
the extent drawn on the map (eddie_water_level.flood_grid): for gauge levels (live,
manual, day replay) the water cells of the level shown, tested at points along the
footprint edge and inside it (FLOOD_SAMPLE_STEP_M apart); for the HQ10 / HQ100 /
HQextreme scenarios the scenario's water extent as polygons (flood_grid.water_extent:
computed over the DEM, the official extent beyond it). The colours follow the water over time.

Heights use the same vertical reference as the terrain and the water
surface: the DEM height plus water_surface.terrain_height_offset (the geoid undulation the terrain
tiles were built with, plus TERRAIN_HEIGHT_OFFSET).
"""

import bisect
import functools
import mmap
import os
import pathlib
import re

import geopandas as gpd
import numpy as np
import pandas as pd
import rasterio
from rasterio.transform import rowcol
from shapely import vectorized
from shapely.ops import transform
from shapely.prepared import prep

from eddie_water_level.flood_grid import dem_grid, wet_mask, water_extent
from eddie_water_level.water_surface import (
    SCENARIOS,
    TERRAIN_DEM,
    terrain_height_offset,
    water_cells,
)


# ============================================================
# CONFIGURATION
# ============================================================

# Average height in metres given to every building without height data.
BUILDING_HEIGHT_M = float(os.environ.get("BUILDING_HEIGHT_M", "10"))

# data.public.lu "Base de données nationale des bâtiments 3D 2023",
# ACT2023v2_Buildings3d_Footprints.gpkg (unzipped), mounted into the backend by
# docker-compose.override.yml. Reprojected below whatever its CRS.
BUILDINGS_GPKG = pathlib.Path(
    os.environ.get("BUILDINGS_GPKG", "/app/data/buildings/ACT2023v2_Buildings3d_Footprints.gpkg")
)
BUILDINGS_LAYER = os.environ.get("BUILDINGS_LAYER", "ACT2023v2_Buildings3d_Footprints")

# data.public.lu "INSPIRE - Annex III Theme Buildings - Building 3D", one
# bu.building3d-<commune>.gml per commune. Every .gml in this folder is read.
INSPIRE_BUILDING3D_DIR = pathlib.Path(
    os.environ.get("INSPIRE_BUILDING3D_DIR", "/app/data/buildings/inspire_building3d")
)

# Storey height for OpenStreetMap building:levels.
LEVEL_HEIGHT_M = 3.0

# Buildings within this distance of the Alzette (km 35-50), or inside its HQ100 extent, are shown.
BUILDINGS_CORRIDOR_M = 500.0

BUILDING_RGBA = [215, 210, 200, 255]
TOUCHED_RGBA = [255, 150, 30, 255]
FLOODED_RGBA = [220, 40, 40, 255]

# Flood status of a building: no water, footprint touched / partly in the water, fully in the water.
FLOOD_NONE, FLOOD_TOUCHED, FLOOD_FULL = 0, 1, 2
FLOOD_STATUS_TEXT = {FLOOD_NONE: "none", FLOOD_TOUCHED: "touched", FLOOD_FULL: "footprint fully covered"}
FLOOD_STATUS_RGBA = {FLOOD_NONE: BUILDING_RGBA, FLOOD_TOUCHED: TOUCHED_RGBA, FLOOD_FULL: FLOODED_RGBA}

# Water fees (2026-12-02, user request): the buildings coloured the way the flood status colours
# them, but green = cheapest to red = dearest, on the fee each one owes (eddie_water_fees' five
# scenarios summed, column building_population.water_fees_total_eur).
FEE_RGBA = [
    [26, 152, 80, 255],    # green: cheapest
    [145, 207, 96, 255],   # light green
    [254, 224, 139, 255],  # yellow
    [252, 141, 89, 255],   # orange
    [215, 48, 39, 255],    # red: dearest
]
FEE_NONE_RGBA = BUILDING_RGBA  # a building without a fee keeps the plain building colour
FEE_CLASS_TEXT = ("cheapest", "cheap", "middle", "expensive", "dearest")

# Spacing in metres of the test points along each footprint edge and inside it (the DEM is 0.5 m).
FLOOD_SAMPLE_STEP_M = 1.0

# Open ends of the colour intervals before the first and after the last water level.
_TIME_MIN = "0000-01-01T00:00:00Z"
_TIME_MAX = "9999-12-31T23:59:59Z"

HEIGHT_SOURCE_INSPIRE = "INSPIRE Building 3D 2023 (ACT, measured)"
HEIGHT_SOURCE_OSM_HEIGHT = "OpenStreetMap height tag"
HEIGHT_SOURCE_OSM_LEVELS = f"OpenStreetMap building:levels x {LEVEL_HEIGHT_M:g} m"
HEIGHT_SOURCE_AVERAGE = "Average height (BUILDING_HEIGHT_M)"

# Id of a building in the INSPIRE GML, e.g. Building3D_ACT_<uuid>, and its height value.
_GML_BUILDING = re.compile(rb'<bu-core3d:Building gml:id="Building3D_([^"]+)"')
_GML_HEIGHT = re.compile(rb'<bu-base:value uom="m">([^<]+)</bu-base:value>')


# ============================================================
# STUDY AREA
# ============================================================

# --- AOI change (Robin, 2026-11-25) -------------------------------------------------------
# The buildings used to come from one fixed area: the 500 m river corridor of the water grid
# (km 35-50), widened by HQ100. So with a smaller reach selected (e.g. km 43-46), buildings
# outside it were still drawn, and Pegah's / Devika's results (computed for the reach) did
# not line up with them. Now, when the AOI module is installed, the area is the CURRENT
# reach's 500 m corridor - the same band Pegah's and Devika's modules compute over - and
# every cache below is kept per reach, so each reach is built once and switching back to it
# is instant. Without the AOI module, everything behaves exactly as before.

AOI_DATASET = "buildings"  # its area is set in eddie_aoi.resolver.BINDINGS (watersheds since 2026-12-02)


def _reach_key():
    """The current reach id, or None when the AOI module is not installed (then: old area)."""
    try:
        from eddie_aoi.current import current_reach  # pylint: disable=import-outside-toplevel
        from eddie_aoi.db import get_engine  # pylint: disable=import-outside-toplevel
    except ImportError:
        return None
    with get_engine().connect() as conn:
        return current_reach(conn).reach_id


@functools.lru_cache(maxsize=8)
def _reach_area(reach_id: str):
    """The 3D-building area of a reach (EPSG:2169), from the AOI module's binding."""
    # pylint: disable=import-outside-toplevel
    from eddie_aoi.db import get_engine
    from eddie_base_data.query import resolve_aoi

    with get_engine().connect() as conn:
        return resolve_aoi(conn, AOI_DATASET, reach_id).geometry


def _area_for(reach_key):
    """AOI change: the reach's area, or the original river corridor without the AOI module."""
    return _reach_area(reach_key) if reach_key is not None else _river_corridor()


def study_area():
    """
    The area whose buildings are shown and counted in the flood reports.

    AOI change: the current reach's area (see _reach_key); the original river corridor
    (_river_corridor) without the AOI module.

    Returns
    -------
    Polygon | MultiPolygon
        EPSG:2169.
    """
    return _area_for(_reach_key())


def _river_corridor():
    """
    The original area (before the AOI change), unchanged.

    The river corridor (BUILDINGS_CORRIDOR_M), widened by the HQ100 extent near the river
    when the flood hazard map is available.

    Returns
    -------
    Polygon | MultiPolygon
        EPSG:2169.
    """
    try:
        cells = water_cells(BUILDINGS_CORRIDOR_M, "hq100")
    except FileNotFoundError:
        cells = water_cells(BUILDINGS_CORRIDOR_M)
    return cells.to_crs(2169).unary_union


# ============================================================
# HEIGHTS
# ============================================================

@functools.lru_cache(maxsize=1)
def inspire_heights() -> dict:
    """
    Measured building heights from the INSPIRE Building 3D GML files.

    Only the height and id of each building are read, by a text scan: the files are
    hundreds of MB of 3D geometry that is not needed here.

    Returns
    -------
    dict
        Building id (ACT_<uuid>, the buildingid of the ACT footprints) -> height above
        ground in metres (highest point minus lowest ground point). Empty without files.
    """
    heights = {}
    for path in sorted(INSPIRE_BUILDING3D_DIR.glob("*.gml")):
        with open(path, "rb") as file, mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as data:
            starts, ids = [], []
            for match in _GML_BUILDING.finditer(data):
                starts.append(match.start())
                ids.append(match.group(1).decode())
            for match in _GML_HEIGHT.finditer(data):
                # The height belongs to the building whose element starts last before it.
                index = bisect.bisect_right(starts, match.start()) - 1
                if index >= 0:
                    heights.setdefault(ids[index], float(match.group(1)))
    return heights


def _intersects(geometries: gpd.GeoSeries, other) -> pd.Series:
    """geometries.intersects(other), much faster for the detailed area and flood extents (prepared once)."""
    prepared = prep(other)
    return geometries.apply(prepared.intersects).astype(bool)


def _extent_status(geometries: gpd.GeoSeries, extent) -> pd.Series:
    """Flood status of each 2D footprint against a flood extent: none, touched or fully inside."""
    prepared = prep(extent)
    return geometries.apply(
        lambda geom: FLOOD_FULL if prepared.contains(geom) else FLOOD_TOUCHED if prepared.intersects(geom) else FLOOD_NONE
    )


def _osm_height(row: pd.Series) -> tuple:
    """Height from OpenStreetMap tags, when the footprint data has them: (height_m, source) or (None, None)."""
    for column, scale, source in (("height", 1.0, HEIGHT_SOURCE_OSM_HEIGHT), ("building:levels", LEVEL_HEIGHT_M, HEIGHT_SOURCE_OSM_LEVELS)):
        value = row.get(column)
        if value is None or pd.isna(value):
            continue
        match = re.match(r"\s*([0-9]+(?:[.,][0-9]+)?)", str(value))
        if match:
            return float(match.group(1).replace(",", ".")) * scale, source
    return None, None


# ============================================================
# FOOTPRINTS
# ============================================================

def building_footprints() -> gpd.GeoDataFrame:
    """Footprints of the current reach (AOI change: cached per reach in _building_footprints)."""
    return _building_footprints(_reach_key())


# --- Per-reach disk cache (Robin, 2026-11-25) ----------------------------------------------
# Building a reach's footprints (heights, ground heights, flood status) takes ~8-15 s, and was
# repeated after every backend restart and on the first view of each reach. Each reach's result
# is now kept on disk, named after everything it depends on (the footprint and INSPIRE files,
# the DEM, the reach's area, the flood extents, this code): a change to any of them gives a new
# name and the reach is built again. When a reach becomes current, the AOI status route asks
# for it to be prepared in a separate process (prepare_in_background), so the map usually finds
# it ready. Delete the folder to force a rebuild.
BUILDINGS_CACHE_DIR = pathlib.Path(os.environ.get("BUILDINGS_3D_CACHE_DIR", "/stored_data/buildings_3d_cache"))


def _cache_file(reach_key) -> pathlib.Path:
    """The disk cache file of a reach's footprints (see above)."""
    # pylint: disable=import-outside-toplevel
    import hashlib

    from eddie_water_level.flood_grid import _extent_cache_file

    stamps = [str(reach_key), BUILDINGS_LAYER]
    for path in (BUILDINGS_GPKG, pathlib.Path(TERRAIN_DEM), pathlib.Path(__file__)):
        stat = path.stat() if path.exists() else None
        stamps.append(f"{path.name}:{stat.st_size}:{stat.st_mtime_ns}" if stat else f"{path.name}:missing")
    inspire = sorted(INSPIRE_BUILDING3D_DIR.glob("*")) if INSPIRE_BUILDING3D_DIR.is_dir() else []
    stamps.append(f"inspire:{len(inspire)}:{max((p.stat().st_mtime_ns for p in inspire), default=0)}")
    stamps.append(hashlib.md5(_reach_area(reach_key).wkb).hexdigest())
    stamps += [_extent_cache_file(scenario).name for scenario in SCENARIOS]
    digest = hashlib.md5("|".join(stamps).encode()).hexdigest()[:16]
    return BUILDINGS_CACHE_DIR / f"{reach_key}-{digest}.parquet"


def is_prepared(reach_key) -> bool:
    """True when the reach's footprints are on disk (its 3D buildings load in about a second)."""
    try:
        return _cache_file(reach_key).is_file()
    except Exception:  # pylint: disable=broad-except
        return False


def prepare_in_background(reach_key) -> bool:
    """Build the reach's footprints in a separate process, unless done or already running.

    A separate process, not a thread: the backend serves requests with gevent, which a ~10 s
    CPU-bound build would block. Returns True when a build is (now) running.
    """
    # pylint: disable=import-outside-toplevel
    import subprocess
    import sys
    import time

    if reach_key is None or not str(reach_key).replace("_", "").isalnum() or is_prepared(reach_key):
        return False
    lock = BUILDINGS_CACHE_DIR / f"{reach_key}.building"
    if lock.is_file() and time.time() - lock.stat().st_mtime < 600:
        return True  # started less than 10 minutes ago: still running
    BUILDINGS_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    lock.write_text(str(time.time()))
    code = ("import pathlib\nfrom eddie_buildings import buildings_3d as b\n"
            f"try:\n    b._building_footprints({str(reach_key)!r})\n"
            f"finally:\n    pathlib.Path({str(lock)!r}).unlink(missing_ok=True)\n")
    subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    return True


@functools.lru_cache(maxsize=4)  # AOI change: was maxsize=1 with no argument (one fixed area)
def _building_footprints(reach_key) -> gpd.GeoDataFrame:
    """Footprints of a reach: from the disk cache when there, else built and saved (see above)."""
    if reach_key is None:
        return _build_footprints(reach_key)
    cache = _cache_file(reach_key)
    if cache.is_file():
        try:
            return gpd.read_parquet(cache)
        except Exception:  # pylint: disable=broad-except  # unreadable (half written, old format): rebuild
            pass
    buildings = _build_footprints(reach_key)
    try:
        BUILDINGS_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        temporary = cache.with_suffix(".tmp")
        buildings.to_parquet(temporary)
        temporary.replace(cache)  # atomic: a parallel reader never sees half a file
    except Exception:  # pylint: disable=broad-except  # read-only or full disk: still correct, just slower
        pass
    return buildings


def _build_footprints(reach_key) -> gpd.GeoDataFrame:
    """
    Footprints in the study area, with their height, ground height and flood status.

    AOI change: reach_key is the reach whose area is read (None: the original corridor).

    Buildings outside the DEM have no ground height (NaN): they are counted in the flood
    reports but not drawn, as there is no terrain to stand them on.

    Returns
    -------
    gpd.GeoDataFrame
        Every column of the footprint data, plus measured_height_m and height_source
        (None / "average" when no height data), ground_min_m, ground_mean_m,
        flooded_hq10, flooded_hq100 and flooded_hqextreme (FLOOD_NONE / FLOOD_TOUCHED / FLOOD_FULL against the
        scenario's water extent, flood_grid.water_extent; None without the flood map), and geometry (EPSG:4326 polygons).
    """
    for path, name in [(BUILDINGS_GPKG, "Building footprint GeoPackage"), (TERRAIN_DEM, "Terrain DEM")]:
        if not path.is_file():
            raise FileNotFoundError(f"{name} not found: {path}")

    area = _area_for(reach_key)  # AOI change: was study_area()

    # Read only the area's bounding box, in the GeoPackage's own CRS.
    layer_crs = gpd.read_file(BUILDINGS_GPKG, layer=BUILDINGS_LAYER, rows=0).crs
    bbox = tuple(gpd.GeoSeries([area], crs=2169).to_crs(layer_crs).total_bounds)
    buildings = gpd.read_file(BUILDINGS_GPKG, layer=BUILDINGS_LAYER, bbox=bbox)
    buildings = buildings.to_crs(2169)
    buildings = buildings[_intersects(buildings.geometry, area)]
    buildings = buildings.explode(index_parts=False).reset_index(drop=True)
    buildings = buildings[buildings.geom_type == "Polygon"].reset_index(drop=True)
    # The ACT footprints are 3D (z = roof edge); only the outline is used.
    buildings["geometry"] = buildings.geometry.apply(lambda geom: transform(lambda x, y, z=None: (x, y), geom))

    # Measured heights, then OpenStreetMap tags.
    measured = inspire_heights()
    ids = buildings["buildingid"] if "buildingid" in buildings else pd.Series([None] * len(buildings))
    heights, sources = [], []
    for building_id, (_, row) in zip(ids, buildings.iterrows()):
        if building_id in measured:
            heights.append(measured[building_id])
            sources.append(HEIGHT_SOURCE_INSPIRE)
        else:
            height, source = _osm_height(row)
            heights.append(height)
            sources.append(source or HEIGHT_SOURCE_AVERAGE)
    buildings["measured_height_m"] = heights
    buildings["height_source"] = sources

    for scenario in SCENARIOS:
        try:
            buildings[f"flooded_{scenario}"] = _extent_status(buildings.geometry, water_extent(scenario))
        except FileNotFoundError:
            buildings[f"flooded_{scenario}"] = None

    with rasterio.open(TERRAIN_DEM) as dem:
        in_dem_crs = buildings.to_crs(dem.crs)
        nodata = dem.nodata
        ground_min, ground_mean = [], []
        for polygon in in_dem_crs.geometry:
            points = list(polygon.exterior.coords) + [polygon.centroid.coords[0]]
            heights = np.array([value[0] for value in dem.sample(points)], dtype="float64")
            if nodata is not None:
                heights[heights == nodata] = np.nan
            if np.isnan(heights).all():
                ground_min.append(np.nan)
                ground_mean.append(np.nan)
            else:
                ground_min.append(float(np.nanmin(heights)))
                ground_mean.append(float(np.nanmean(heights)))

    buildings["ground_min_m"] = ground_min
    buildings["ground_mean_m"] = ground_mean
    return buildings.to_crs(4326)


# ============================================================
# FLOOD STATUS FOR A WATER LEVEL
# ============================================================

def _footprint_points(polygon, step: float) -> np.ndarray:
    """2D test points of a footprint base: its vertices, its edges every `step` m, and a `step` m grid inside."""
    points = []
    for ring in [polygon.exterior, *polygon.interiors]:
        coords = np.asarray(ring.coords)[:, :2]
        for start, end in zip(coords[:-1], coords[1:]):
            count = max(int(np.ceil(np.hypot(*(end - start)) / step)), 1)
            fractions = np.arange(count)[:, None] / count
            points.append(start + fractions * (end - start))
    min_x, min_y, max_x, max_y = polygon.bounds
    grid_x, grid_y = np.meshgrid(np.arange(min_x + step / 2, max_x, step), np.arange(min_y + step / 2, max_y, step))
    grid_x, grid_y = grid_x.ravel(), grid_y.ravel()
    inside = vectorized.contains(polygon, grid_x, grid_y)
    points.append(np.column_stack([grid_x[inside], grid_y[inside]]))
    return np.concatenate(points)


def _flood_samples() -> tuple:
    """Test points of the current reach's footprints (AOI change: cached per reach)."""
    return _flood_samples_for(_reach_key())


@functools.lru_cache(maxsize=4)  # AOI change: was maxsize=1 with no argument
def _flood_samples_for(reach_key) -> tuple:
    """
    Test points of every drawn footprint, computed once (per reach, AOI change).

    Returns
    -------
    tuple
        (owner, cell): for each point, the row of building_footprints() it belongs to, and the
        flat index of the flood_grid cell holding it (-1 outside the grid, where the water is
        not computed).
    """
    buildings = _building_footprints(reach_key).to_crs(2169)  # AOI change: the given reach
    drawn = buildings[buildings["ground_min_m"].notna()]

    owner, points = [], []
    for index, polygon in drawn.geometry.items():
        footprint = _footprint_points(polygon, FLOOD_SAMPLE_STEP_M)
        points.append(footprint)
        owner.append(np.full(len(footprint), index))
    owner = np.concatenate(owner) if owner else np.zeros(0, dtype=int)
    xy = np.concatenate(points) if points else np.zeros((0, 2))

    grid = dem_grid()
    sample_xy = gpd.GeoSeries(gpd.points_from_xy(xy[:, 0], xy[:, 1]), crs=2169).to_crs(grid["crs"])
    rows, cols = rowcol(grid["transform"], sample_xy.x.to_numpy(), sample_xy.y.to_numpy())
    rows, cols = np.asarray(rows), np.asarray(cols)
    valid = (rows >= 0) & (rows < grid["shape"][0]) & (cols >= 0) & (cols < grid["shape"][1])
    # Integer type also when empty (2026-12-02): a reach outside the DEM (e.g. km 60-67) has no
    # building with a ground height, so no samples; an empty float array then crashed
    # level_status ("arrays used as indices must be of integer type").
    cell = np.where(valid, rows * grid["shape"][1] + cols, -1).astype(np.int64)
    return owner.astype(np.int64), cell


def level_status(key) -> np.ndarray:
    """
    Flood status of every building for one water level.

    A test point is under water when its grid cell holds water in the level drawn on the map
    (flood_grid.wet_mask): the 2D flooded area the water surface shows.

    Parameters
    ----------
    key
        The water level (flood_grid.level_key).

    Returns
    -------
    np.ndarray
        FLOOD_NONE / FLOOD_TOUCHED / FLOOD_FULL per row of building_footprints().
    """
    # AOI change: one reach lookup for both, so they always describe the same reach.
    reach_key = _reach_key()
    owner, cell = _flood_samples_for(reach_key)
    count = len(_building_footprints(reach_key))
    wet = np.append(wet_mask(key).ravel(), False)[cell]  # cell -1 picks the trailing False: never wet
    points = np.bincount(owner, minlength=count)
    wet_points = np.bincount(owner, weights=wet, minlength=count)
    status = np.full(count, FLOOD_NONE)
    status[wet_points > 0] = FLOOD_TOUCHED
    status[(points > 0) & (wet_points == points)] = FLOOD_FULL
    return status


# ============================================================
# CZML
# ============================================================

def _degrees(ring) -> list:
    positions = []
    for lon, lat in ring.coords[:-1]:
        positions += [round(lon, 7), round(lat, 7), 0]
    return positions


def _json_value(value):
    """Footprint attribute as a JSON value (numpy and missing values included)."""
    if value is None or (not isinstance(value, str) and pd.isna(value)):
        return None
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _flood_text(value) -> str:
    if value is None or pd.isna(value):
        return "no flood map"
    return FLOOD_STATUS_TEXT[int(value)]


def _iso(timestamp) -> str:
    return pd.Timestamp(timestamp).strftime("%Y-%m-%dT%H:%M:%SZ")


def keyframe_status(levels: dict) -> np.ndarray:
    """
    Flood status of every building at each water-level keyframe.

    Parameters
    ----------
    levels : dict
        times, keyframe_scenarios (scenario name or None per keyframe) and keyframe_levels (the
        level drawn at each keyframe), as from eddie_water_level.blueprint.water_levels.

    Returns
    -------
    np.ndarray
        Shape (keyframes, buildings): FLOOD_NONE / FLOOD_TOUCHED / FLOOD_FULL.
    """
    buildings = building_footprints()
    statuses = []
    for index, scenario in enumerate(levels["keyframe_scenarios"]):
        if scenario is not None:
            # The scenario's water extent, as in the flood report.
            statuses.append(buildings[f"flooded_{scenario}"].fillna(FLOOD_NONE).to_numpy(dtype=int))
        else:
            statuses.append(level_status(levels["keyframe_levels"][index]))
    return np.array(statuses)


def _intervals(times: list, values: list, key: str, convert) -> list | dict:
    """CZML value that changes at the keyframe times; a plain value when it never changes."""
    if all(value == values[0] for value in values):
        return {key: convert(values[0])}
    intervals, start = [], _TIME_MIN
    for index, value in enumerate(values):
        if index + 1 < len(values) and values[index + 1] == value:
            continue
        end = _iso(times[index + 1]) if index + 1 < len(values) else _TIME_MAX
        intervals.append({"interval": f"{start}/{end}", key: convert(value)})
        start = end
    return intervals


def fee_totals(reach_key=None) -> dict:
    """
    {building id: total water fee in EUR} of the reach's water-fee result.

    2026-12-02 (user request): the fees themselves, for colouring the buildings. Empty when the
    fee model has not run for the reach (or its column is not in the table yet), so the
    buildings then keep their plain colour.

    The rows are keyed both ways, because the two ids differ: the table's ``gml_id`` is
    ``Building2D.ACT_<uuid>``, the CZML packet's ``buildingid`` is ``ACT_<uuid>``.
    """
    # pylint: disable=import-outside-toplevel
    import sqlalchemy as sa

    from eddie.digitaltwin import setup_environment

    reach = reach_key if reach_key is not None else _reach_key()
    if reach is None:
        return {}
    try:
        with setup_environment.get_database().connect() as conn:
            rows = conn.execute(
                sa.text(
                    "SELECT DISTINCT ON (gml_id) gml_id, water_fees_total_eur "
                    'FROM "building_population" '
                    "WHERE reach_id = :reach AND water_fees_total_eur IS NOT NULL "
                    "ORDER BY gml_id, water_fees_computed_utc DESC NULLS LAST"
                ),
                {"reach": reach},
            ).all()
    except Exception:  # pylint: disable=broad-except  # no table/column yet, or no database
        return {}
    totals: dict = {}
    for building, total in rows:
        if total is None:
            continue
        key = str(building)
        totals[key] = float(total)
        totals.setdefault(key.replace("Building2D.", "", 1), float(total))  # the CZML buildingid
    return totals


def fee_breaks(totals: dict) -> list:
    """The four quantile breaks (20/40/60/80 %) of the positive fees, green to red."""
    values = sorted({value for value in totals.values() if value and value > 0})
    breaks: list = []
    if not values:
        return breaks
    for share in (0.2, 0.4, 0.6, 0.8):
        value = round(values[min(len(values) - 1, int(round(share * (len(values) - 1))))], 2)
        if not breaks or value > breaks[-1]:  # ties collapse into the class below
            breaks.append(value)
    return breaks


def fee_rgba(total, breaks) -> list:
    """A building's colour: green for the cheapest fee, red for the dearest, plain for none."""
    if total is None or not breaks:
        return FEE_NONE_RGBA
    for index, upper in enumerate(breaks):
        if total <= upper:
            return FEE_RGBA[min(index, len(FEE_RGBA) - 1)]
    return FEE_RGBA[min(len(breaks), len(FEE_RGBA) - 1)]


def fee_class_text(total, breaks) -> str:
    """The class of a building's fee, for the click card and the legend."""
    if total is None:
        return "no fee (not computed for this building)"
    if not breaks:
        return "fee"
    for index, upper in enumerate(breaks):
        if total <= upper:
            return f"{FEE_CLASS_TEXT[min(index, len(FEE_CLASS_TEXT) - 1)]} (class {index + 1} of {len(breaks) + 1})"
    return f"dearest (class {len(breaks) + 1} of {len(breaks) + 1})"


def build_czml(height_m: float = BUILDING_HEIGHT_M, levels: dict | None = None,
               fees: dict | None = None) -> list:
    """
    Build the CZML document of the extruded buildings.

    Parameters
    ----------
    height_m : float
        Height in metres of the buildings without height data, above the mean ground height under them.
    levels : dict | None
        Water levels to colour the buildings by (see keyframe_status). Each building turns orange
        when the water touches its footprint and red when its footprint is fully in the water,
        changing at the keyframe times. Without levels, no building is coloured.
    fees : dict | None
        {"totals": fee_totals(), "breaks": fee_breaks(totals)} to colour the buildings by the
        water fee instead: green for the cheapest, red for the dearest, constant in time.

    Returns
    -------
    list
        CZML packets, ready for json serialisation.
    """
    reach_key = _reach_key()  # AOI change: the same reach for the footprints and the packets
    buildings = _building_footprints(reach_key)
    if levels is not None:
        times = levels["times"]
        status = keyframe_status(levels)
    else:
        times, status = [None], np.full((1, len(buildings)), FLOOD_NONE)

    czml = [{
        "id": "document",
        "name": "Alzette 3D buildings",
        "version": "1.0",
    }]
    fee_totals_by_building = (fees or {}).get("totals") or {}
    fee_class_breaks = (fees or {}).get("breaks") or []
    # Only the colours and the statuses depend on the water (or on the fees); the rest is built
    # once per height.
    for index, packet in _static_packets(height_m, reach_key):
        building_status = status[:, index].tolist()
        flood_status = _intervals(times, building_status, "string", FLOOD_STATUS_TEXT.get)
        properties = {
            **packet["properties"],
            # Flood status at the water level shown (changes with the timeline).
            "flood_status": flood_status["string"] if isinstance(flood_status, dict) else flood_status,
        }
        if fees is not None:
            # Water-fee view (2026-12-02, user request): a static colour per building, green for
            # the cheapest fee and red for the dearest, on the same material the flood status
            # uses. A building the fee model does not cover keeps the plain building colour.
            building_id = str(packet["properties"].get("buildingid") or "")
            total = fee_totals_by_building.get(building_id)
            properties["water_fee_eur"] = round(total, 2) if total is not None else None
            properties["water_fee_class"] = fee_class_text(total, fee_class_breaks)
            material = {"solidColor": {"color": {"rgba": fee_rgba(total, fee_class_breaks)}}}
        else:
            material = {"solidColor": {"color": _intervals(times, building_status, "rgba", FLOOD_STATUS_RGBA.get)}}
        czml.append({
            **packet,
            # No empty values: Cesium's CZML reader fails on a null property value (it reads its
            # type with null.hasOwnProperty) and then drops the WHOLE layer, so one building with
            # an empty attribute (e.g. INSPIRE modelmodificationdate) hid every building.
            "properties": {key: value for key, value in properties.items() if value is not None},
            "polygon": {**packet["polygon"], "material": material},
        })
    return czml


def building_pois(buildings: gpd.GeoDataFrame, reach_key=None) -> dict:
    """
    The points of interest of each building (place_names.building_pois): those inside its 2D
    footprint, and those up to place_names.BUILDING_POI_EDGE_M outside it (mapped on the wall),
    each given to the nearest building only. Both joins use geopandas' spatial index, once per
    reach (the result is part of the cached packets).

    Returns
    -------
    dict
        Building index -> {"count": n, "items": [{name, category, colour, kind}, ...]}, only for
        buildings with POIs. One item per name and category (OSM often maps a feature twice: as a
        point and as an area), sorted by category then name. Empty when the OSM extract is missing.
    """
    from eddie_buildings import place_names  # pylint: disable=import-outside-toplevel  # it imports this module

    try:
        pois = place_names.building_pois(_area_for(reach_key))
    except FileNotFoundError:
        return {}
    if pois.empty or buildings.empty:
        return {}
    footprints = gpd.GeoDataFrame(geometry=buildings.to_crs(2169).geometry.values, index=buildings.index, crs=2169)
    inside = gpd.sjoin(pois, footprints, how="inner", predicate="within")
    rest = pois.loc[~pois.index.isin(inside.index)]
    matched = inside
    if not rest.empty:
        near = gpd.sjoin_nearest(rest, footprints, how="inner", max_distance=place_names.BUILDING_POI_EDGE_M)
        matched = pd.concat([inside, near])
    matched = matched[~matched.index.duplicated(keep="first")]  # a point between two buildings: the first

    order = list(place_names.CATEGORY_RGBA)
    result = {}
    for building, group in matched.groupby("index_right"):
        items = {}
        for _, poi in group.iterrows():
            items.setdefault((poi["category"], poi["name"]), {
                "name": poi["name"],
                "category": place_names.CATEGORY_LABELS[poi["category"]],
                "colour": place_names.css_colour(poi["category"]),
                "kind": str(poi["kind"]).replace("_", " "),
            })
        listed = [items[key] for key in sorted(items, key=lambda key: (order.index(key[0]), key[1]))]
        result[building] = {"count": len(listed), "items": listed}
    return result


@functools.lru_cache(maxsize=8)  # AOI change: was 4, now keyed by height AND reach
def _static_packets(height_m: float, reach_key=None) -> tuple:
    """
    The parts of every drawn building's CZML packet that do not depend on the water.

    AOI change: reach_key selects the reach's footprints (None: the original corridor).

    Returns
    -------
    tuple
        (row of building_footprints(), packet) pairs; packets without material and flood_status.
    """
    buildings = _building_footprints(reach_key)
    attributes = [column for column in buildings.columns if column not in (
        "geometry", "measured_height_m", "height_source", "ground_min_m", "ground_mean_m",
    ) and not column.startswith("flooded_")]
    footprint_area = buildings.to_crs(2169).geometry.area
    # The terrain tiles hold ellipsoid heights (DEM + geoid): the buildings stand on them with the same offset.
    centres = buildings.to_crs(2169).geometry.centroid
    height_offset = pd.Series(terrain_height_offset(centres.x.to_numpy(), centres.y.to_numpy()), index=buildings.index)
    # POIs inside each footprint, shown in the building's description (flood-cost-popup.js).
    pois = building_pois(buildings, reach_key)

    packets = []
    for index, building in buildings.iterrows():
        if pd.isna(building["ground_min_m"]):
            # Outside the DEM.
            continue
        if pd.notna(building["measured_height_m"]):
            height = float(building["measured_height_m"])
            # Measured heights run from the lowest ground point to the highest point.
            top = building["ground_min_m"] + height
            source = building["height_source"]
        else:
            # Without height data, the average height sits on the mean ground height.
            height = height_m
            top = building["ground_mean_m"] + height_m
            source = HEIGHT_SOURCE_AVERAGE

        polygon = {
            "positions": {"cartographicDegrees": _degrees(building.geometry.exterior)},
            # The base sits at the lowest ground point so a building on a slope does not float.
            "height": round(building["ground_min_m"] + height_offset[index], 2),
            "extrudedHeight": round(top + height_offset[index], 2),
            "outline": False,
        }
        if building.geometry.interiors:
            polygon["holes"] = {"cartographicDegrees": [_degrees(ring) for ring in building.geometry.interiors]}

        properties = {column: _json_value(building[column]) for column in attributes}
        properties.update({
            "height_m": round(height, 2),
            "height_source": source,
            "ground_height_m": round(building["ground_min_m"], 2),
            "footprint_area_m2": round(float(footprint_area[index]), 1),
            "HQ10": _flood_text(building["flooded_hq10"]),
            "HQ100": _flood_text(building["flooded_hq100"]),
            "HQextreme": _flood_text(building["flooded_hqextreme"]),
        })
        if index in pois:
            # An object, not a list: CZML reads a list as time intervals of one value.
            properties["pois_inside"] = pois[index]

        packets.append((index, {
            "id": f"building-{index}",
            "name": f"Building {properties.get('buildingid') or properties.get('osm_id') or index}",
            "properties": properties,
            "polygon": polygon,
        }))
    return tuple(packets)
