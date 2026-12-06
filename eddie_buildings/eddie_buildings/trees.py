# -*- coding: utf-8 -*-
"""
3D trees in the area of the 3D buildings, served as 3D Tiles (Cesium / TerriaJS "3d-tiles" item).

Source
------
ACT, data.public.lu "LiDAR 2024 - Arbres" (https://data.public.lu/fr/datasets/lidar-2024-arbres/,
licence CC0): the trees detected automatically in the point cloud of the LiDAR 2024 survey (the one
the twin's DEM comes from). File ACT2024_LiDAR_Trees_points.gpkg (24.9 million points, EPSG:2169,
every attribute stored as text), downloaded by start.sh into data/raw/Trees/ (see data/README.md).
Used per tree: luref_x / luref_y (centre of the detected crown), tree_height (m above ground),
crown_mean (mean crown width, m), terrain (ground height, m NG95: the same as the DEM, to a few cm)
and tree_type (conifer, deciduous_green, deciduous_red, other: an automatic classification from
aerial imagery, not a species). The ACT notes that individual detections can be wrong; heights and
positions are accurate.

Area (scope)
------------
"aoi" (default): the AOI the trees are bound to (eddie_aoi.resolver.BINDINGS["trees"]: the 3D
buildings' area, the reach's watersheds with a 500 m band along the river). A variant that is not a
watershed one is a narrow strip, so MARGIN_M is added around it. "all" (the map's "ignore the AOI"
button): every tree in the rectangle around that area, widened by MARGIN_M. Trees at least
MIN_HEIGHT_M tall. Read once per reach and scope through the GeoPackage's spatial index (about 20 s
and 290 000 trees for the 38 km2 of km 35-50; about a minute and a million trees with "all") and
kept on disk (TREES_CACHE_DIR).

Drawing
-------
A few hundred thousand trees are far too many for one map entity each, so they are 3D Tiles: a
quadtree (root, LEVEL1_M tiles, LEAF_M leaves) with additive refinement. Each tree belongs to one
level (a fixed pseudo-random draw: LEVEL_SHARES), so from afar a thinned-out forest is drawn and the
full density loads only near the camera. Each tile is a glTF with GPU instancing
(EXT_mesh_gpu_instancing): one small mesh per crown kind (a cone for conifers, a round crown for the
others) and one for the trunks, scaled per tree to its height and crown width, coloured by tree type
(TYPE_RGB). The trees carry their attributes (EXT_instance_features, EXT_structural_metadata), shown
when one is clicked.

Every position is converted exactly from LUREF + ground height + the geoid undulation of the terrain
tiles (water_surface.terrain_height_offset, as for the buildings) to the tileset's local frame (east,
north, up at the area's centre), so the trees stand on the 3D terrain across the whole area.
"""

import contextlib
import functools
import hashlib
import json
import os
import pathlib
import sqlite3
import struct
import subprocess
import sys

import numpy as np
import shapely
from pyproj import Transformer

from shapely.geometry import box

from eddie_buildings.buildings_3d import _area_for, _reach_key
from eddie_water_level.water_surface import TERRAIN_GEOID_GRID, terrain_height_offset


# ============================================================
# CONFIGURATION
# ============================================================

# ACT "LiDAR 2024 - Arbres", points (mounted into the backend by docker-compose.override.yml).
TREES_GPKG = pathlib.Path(os.environ.get("TREES_GPKG", "/app/data/trees/ACT2024_LiDAR_Trees_points.gpkg"))
TREES_TABLE = os.environ.get("TREES_TABLE", "act2024_lidar_trees_points")

# Added around the AOI (m) when it is not a watershed variant, and around the rectangle of "all".
MARGIN_M = float(os.environ.get("TREES_MARGIN_M", "1000"))
# "aoi": the AOI (see the docstring); "all": the rectangle around it ("ignore the AOI").
SCOPES = ("aoi", "all")

# Trees lower than this (m) are left out (shrubs, hedges the detection took for trees).
MIN_HEIGHT_M = float(os.environ.get("TREES_MIN_HEIGHT_M", "3"))

TREES_CACHE_DIR = pathlib.Path(os.environ.get("TREES_CACHE_DIR", "/stored_data/trees_cache"))

# Quadtree: leaves of LEAF_M, grouped LEVEL1_M at the middle level, under one root.
LEAF_M = 512.0
LEVEL1_M = 2048.0
# Share of the trees drawn at the root, the middle level and the leaves (additive refinement).
LEVEL_SHARES = (1 / 16, 3 / 16, 12 / 16)
# Geometric error (m) of the root and the middle level: Cesium refines a tile when this, seen from
# the camera, exceeds its maximum screen-space error (16 px): the middle level within about 10 km,
# the leaves within about 2 km.
ROOT_ERROR_M = 160.0
LEVEL1_ERROR_M = 36.0

TYPES = ("conifer", "deciduous_green", "deciduous_red", "other")
TYPE_LABELS = ("conifer", "deciduous", "deciduous, red foliage", "other")
# Crown colours (the legend in water-level-control.js uses the same) and the trunk colour.
TYPE_RGB = ((47, 93, 47), (79, 154, 58), (122, 59, 59), (138, 143, 74))
TRUNK_RGB = (92, 66, 45)

# Crown proportions: a conifer's cone starts at CONIFER_CROWN_BASE of its height; a round crown
# is ROUND_CROWN_DEPTH of the height deep. Crown width at least MIN_CROWN_M.
CONIFER_CROWN_BASE = 0.2
ROUND_CROWN_DEPTH = 0.6
MIN_CROWN_M = 1.5
# Trunk diameter (share of the height, at least MIN_TRUNK_M); trunks start TRUNK_SINK_M under the
# ground so that none floats on a slope.
TRUNK_SHARE = 0.025
MIN_TRUNK_M = 0.25
TRUNK_SINK_M = 0.5

SOURCE = "ACT, LiDAR 2024 - Arbres (data.public.lu, CC0)"

_TO_LONLAT = Transformer.from_crs(2169, 4326, always_xy=True)
_TO_ECEF = Transformer.from_crs(4979, 4978, always_xy=True)


def available() -> bool:
    """True when the data file is there (the map leaves the layer out otherwise)."""
    return TREES_GPKG.is_file()


# ============================================================
# TREES OF A REACH (cached on disk)
# ============================================================

def _stamp(path: pathlib.Path) -> str:
    stat = path.stat() if path.exists() else None
    return f"{path.name}:{stat.st_size}:{stat.st_mtime_ns}" if stat else f"{path.name}:missing"


@functools.lru_cache(maxsize=16)
def _aoi(reach_key) -> tuple:
    """(variant key, geometry) of the trees' AOI for a reach (without the AOI module: the buildings' area)."""
    if reach_key is None:
        return "corridor", _area_for(None)
    # pylint: disable=import-outside-toplevel
    from eddie_aoi.db import get_engine
    from eddie_base_data.query import resolve_aoi

    with get_engine().connect() as conn:
        scope = resolve_aoi(conn, "trees", reach_key)
    return scope.variant_key, scope.geometry


def area(reach_key, scope: str = "aoi"):
    """The area (EPSG:2169) whose trees are drawn, for a reach and a scope (see the docstring)."""
    variant, geometry = _aoi(reach_key)
    if scope == "all":
        min_x, min_y, max_x, max_y = geometry.bounds
        return box(min_x - MARGIN_M, min_y - MARGIN_M, max_x + MARGIN_M, max_y + MARGIN_M)
    if not str(variant).startswith("watersheds"):
        return geometry.buffer(MARGIN_M)
    return geometry


def cache_key(reach_key, scope: str = "aoi") -> str:
    """Names the trees of a reach after everything they depend on: a change gives a new key (and URL)."""
    parts = [str(reach_key), scope, _stamp(TREES_GPKG), _stamp(pathlib.Path(TERRAIN_GEOID_GRID)),
             _stamp(pathlib.Path(__file__)), f"{MIN_HEIGHT_M:g}", f"{MARGIN_M:g}",
             hashlib.md5(area(reach_key, scope).wkb).hexdigest()]
    return hashlib.md5("|".join(parts).encode()).hexdigest()[:12]


def _cache_file(reach_key, scope: str = "aoi") -> pathlib.Path:
    return TREES_CACHE_DIR / f"{reach_key}-{scope}-{cache_key(reach_key, scope)}.npz"


def is_prepared(reach_key, scope: str = "aoi") -> bool:
    try:
        return _cache_file(reach_key, scope).is_file()
    except Exception:  # pylint: disable=broad-except
        return False


def _read_trees(area) -> dict:
    """The trees in an area (EPSG:2169), as arrays, through the GeoPackage's R-tree index."""
    if not available():
        raise FileNotFoundError(
            f"Trees not found: {TREES_GPKG}. Run ./start.sh (it downloads ACT2024_LiDAR_Trees_points.gpkg "
            "from data.public.lu into data/raw/Trees/), see data/README.md."
        )
    min_x, min_y, max_x, max_y = area.bounds
    # immutable: read-only bind mount, no locking or journal (the file never changes in place).
    uri = TREES_GPKG.resolve().as_uri() + "?mode=ro&immutable=1"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as connection:
        rows = connection.execute(
            f'SELECT t.luref_x, t.luref_y, t.tree_height, t.crown_mean, t.terrain, t.tree_type, t.tree_uuid '
            f'FROM "{TREES_TABLE}" t JOIN "rtree_{TREES_TABLE}_geom" r ON t.id = r.id '
            "WHERE r.maxx >= ? AND r.minx <= ? AND r.maxy >= ? AND r.miny <= ?",
            (min_x, max_x, min_y, max_y),
        ).fetchall()
    if not rows:
        return {"x": np.zeros(0), "y": np.zeros(0), "height": np.zeros(0), "crown": np.zeros(0),
                "ground": np.zeros(0), "type": np.zeros(0, "uint8"), "uuid": np.zeros(0, "S36")}
    columns = list(zip(*rows))

    def numbers(values):
        return np.array([np.nan if value in (None, "") else float(value) for value in values], dtype="float64")

    x, y, height, crown, ground = (numbers(columns[index]) for index in range(5))
    kinds = {name: index for index, name in enumerate(TYPES)}
    tree_type = np.array([kinds.get(str(value).strip().lower(), TYPES.index("other")) for value in columns[5]], "uint8")
    uuid = np.array([str(value or "").encode() for value in columns[6]], dtype="S36")  # bytes: 4x smaller
    keep = np.isfinite(x) & np.isfinite(y) & np.isfinite(ground) & np.isfinite(height) & (height >= MIN_HEIGHT_M)
    keep[keep] = shapely.contains_xy(area, x[keep], y[keep])
    return {"x": x[keep], "y": y[keep], "height": height[keep], "crown": crown[keep], "ground": ground[keep],
            "type": tree_type[keep], "uuid": uuid[keep]}


def _build(reach_key, scope: str = "aoi") -> dict:
    """The trees of a reach with everything the tiles need (see the module docstring)."""
    shape = area(reach_key, scope)
    trees = _read_trees(shape)
    count = len(trees["x"])
    height = trees["height"]
    crown = np.where(np.isfinite(trees["crown"]), trees["crown"], 0.4 * height)
    crown = np.clip(crown, MIN_CROWN_M, np.maximum(MIN_CROWN_M, 1.2 * height))
    base = trees["ground"] + (terrain_height_offset(trees["x"], trees["y"]) if count else 0.0)
    # The tileset's frame: east, north, up at the centre of the area.
    min_x, min_y, max_x, max_y = shape.bounds
    centre_lon, centre_lat = _TO_LONLAT.transform((min_x + max_x) / 2, (min_y + max_y) / 2)
    frame = _enu_frame(centre_lon, centre_lat, 0.0)
    lon, lat = _TO_LONLAT.transform(trees["x"], trees["y"])
    ecef = np.column_stack(_TO_ECEF.transform(lon, lat, base)) if count else np.zeros((0, 3))
    local = (ecef - frame[:3, 3]) @ frame[:3, :3]  # rows: east, north, up
    # Level of each tree: a fixed draw from its id, so a tree never moves between levels.
    draw = np.array([int(hashlib.md5(bytes(u)).hexdigest()[:8], 16) / 2 ** 32 for u in trees["uuid"]]) if count \
        else np.zeros(0)
    level = np.where(draw < LEVEL_SHARES[0], 0, np.where(draw < LEVEL_SHARES[0] + LEVEL_SHARES[1], 1, 2)).astype("uint8")
    return {
        "x": trees["x"], "y": trees["y"], "local": local.astype("float64"), "base": base, "height": height,
        "crown": crown, "type": trees["type"], "uuid": trees["uuid"], "level": level, "frame": frame,
        "bounds": np.array([min_x, min_y, max_x, max_y]),
    }


@functools.lru_cache(maxsize=2)
def reach_trees(reach_key, scope: str = "aoi") -> dict:
    """The trees of a reach: from the disk cache when there, else built and saved."""
    cache = _cache_file(reach_key, scope)
    if cache.is_file():
        try:
            with np.load(cache, allow_pickle=False) as data:
                return {name: data[name] for name in data.files}
        except Exception:  # pylint: disable=broad-except  # unreadable (half written): rebuild
            pass
    trees = _build(reach_key, scope)
    try:
        TREES_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        temporary = cache.with_name(cache.stem + ".tmp.npz")
        np.savez(temporary, **trees)
        temporary.replace(cache)  # atomic: a parallel reader never sees half a file
    except Exception:  # pylint: disable=broad-except  # read-only or full disk: still correct, just slower
        pass
    return trees


def prepare(reach_key, scope: str = "aoi", wait: bool = False) -> bool:
    """
    Build the trees of a reach in a separate process (a ~20 s CPU-bound read would block the
    backend's gevent workers), unless done or running. With wait, until it is done (gevent-friendly).
    True when they are ready (or being prepared, without wait).
    """
    # pylint: disable=import-outside-toplevel
    import time

    if reach_key is None or not str(reach_key).replace("_", "").isalnum() or scope not in SCOPES:
        return False
    if is_prepared(reach_key, scope):
        return True
    if not available():
        return False
    lock = TREES_CACHE_DIR / f"{reach_key}-{scope}.building"
    running = lock.is_file() and time.time() - lock.stat().st_mtime < 600
    if not running:
        TREES_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        lock.write_text(str(time.time()))
        code = ("import pathlib\nfrom eddie_buildings import trees as t\n"
                f"try:\n    t.reach_trees({str(reach_key)!r}, {scope!r})\n"
                f"finally:\n    pathlib.Path({str(lock)!r}).unlink(missing_ok=True)\n")
        process = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   start_new_session=True)
        if wait:
            while process.poll() is None:
                time.sleep(1)  # gevent-patched: other requests go on
            return is_prepared(reach_key, scope)
        return True
    if wait:
        while lock.is_file() and not is_prepared(reach_key, scope):
            time.sleep(1)  # gevent-patched: other requests go on
        return is_prepared(reach_key, scope)
    return True


# ============================================================
# TILESET
# ============================================================

def _enu_frame(lon: float, lat: float, height: float) -> np.ndarray:
    """4x4 matrix from east-north-up at a point to ECEF (columns: east, north, up, origin)."""
    lam, phi = np.radians(lon), np.radians(lat)
    east = np.array([-np.sin(lam), np.cos(lam), 0.0])
    north = np.array([-np.sin(phi) * np.cos(lam), -np.sin(phi) * np.sin(lam), np.cos(phi)])
    up = np.array([np.cos(phi) * np.cos(lam), np.cos(phi) * np.sin(lam), np.sin(phi)])
    origin = np.array(_TO_ECEF.transform(lon, lat, height))
    frame = np.eye(4)
    frame[:3, 0], frame[:3, 1], frame[:3, 2], frame[:3, 3] = east, north, up, origin
    return frame


def _tops(trees: dict) -> np.ndarray:
    return trees["base"] + trees["height"]


def _tile_index(trees: dict, size: float) -> tuple:
    """Column and row (from the area's south-west corner) of each tree in a grid of `size` m."""
    min_x, min_y = trees["bounds"][0], trees["bounds"][1]
    return np.floor((trees["x"] - min_x) / size).astype(int), np.floor((trees["y"] - min_y) / size).astype(int)


def _region(trees: dict, selected: np.ndarray, x0: float, y0: float, x1: float, y1: float) -> list:
    """3D Tiles region [west, south, east, north, min height, max height] (radians, m) of a tile."""
    corners_x = [x0, x1, x0, x1, (x0 + x1) / 2, (x0 + x1) / 2]
    corners_y = [y0, y0, y1, y1, y0, y1]
    lon, lat = _TO_LONLAT.transform(corners_x, corners_y)
    pad = 1e-6
    low = float(trees["base"][selected].min()) - TRUNK_SINK_M - 1.0 if selected.any() else 0.0
    high = float(_tops(trees)[selected].max()) + 1.0 if selected.any() else 1.0
    return [float(np.radians(min(lon)) - pad), float(np.radians(min(lat)) - pad),
            float(np.radians(max(lon)) + pad), float(np.radians(max(lat)) + pad), low, high]


def tileset(reach_key, scope: str = "aoi") -> dict:
    """The tileset.json of a reach: root, LEVEL1_M tiles, LEAF_M leaves; content URIs level/col/row.glb."""
    trees = reach_trees(reach_key, scope)
    min_x, min_y, max_x, max_y = (float(value) for value in trees["bounds"])
    every = np.ones(len(trees["x"]), dtype=bool)
    col1, row1 = _tile_index(trees, LEVEL1_M)
    col2, row2 = _tile_index(trees, LEAF_M)
    children = []
    for c1, r1 in sorted(set(zip(col1.tolist(), row1.tolist()))):
        in_tile = (col1 == c1) & (row1 == r1)
        leaves = []
        for c2, r2 in sorted(set(zip(col2[in_tile].tolist(), row2[in_tile].tolist()))):
            in_leaf = (col2 == c2) & (row2 == r2)
            if not (in_leaf & (trees["level"] == 2)).any():
                continue
            x0, y0 = min_x + c2 * LEAF_M, min_y + r2 * LEAF_M
            leaves.append({
                "boundingVolume": {"region": _region(trees, in_leaf, x0, y0, x0 + LEAF_M, y0 + LEAF_M)},
                "geometricError": 0.0,
                "content": {"uri": f"2/{c2}/{r2}.glb"},
            })
        x0, y0 = min_x + c1 * LEVEL1_M, min_y + r1 * LEVEL1_M
        tile = {
            "boundingVolume": {"region": _region(trees, in_tile, x0, y0, x0 + LEVEL1_M, y0 + LEVEL1_M)},
            "geometricError": LEVEL1_ERROR_M,
            "refine": "ADD",
            "children": leaves,
        }
        if (in_tile & (trees["level"] == 1)).any():
            tile["content"] = {"uri": f"1/{c1}/{r1}.glb"}
        children.append(tile)
    root = {
        "boundingVolume": {"region": _region(trees, every, min_x, min_y, max_x, max_y)},
        "geometricError": ROOT_ERROR_M,
        "refine": "ADD",
        # Region bounding volumes are not transformed; the transform places the content (glTF, y-up).
        "transform": [float(value) for value in trees["frame"].T.ravel()],
        "children": children,
    }
    if (trees["level"] == 0).any():
        root["content"] = {"uri": "0/0/0.glb"}
    return {
        "asset": {"version": "1.1", "tilesetVersion": cache_key(reach_key, scope),
                  "extras": {"source": SOURCE, "trees": int(len(trees["x"]))}},
        "geometricError": 4 * ROOT_ERROR_M,
        "root": root,
    }


def tile_trees(trees: dict, level: int, col: int, row: int) -> np.ndarray:
    """Indexes of the trees a tile draws (its own level only: refinement is additive)."""
    if level == 0:
        return np.flatnonzero(trees["level"] == 0)
    size = LEVEL1_M if level == 1 else LEAF_M
    cols, rows = _tile_index(trees, size)
    return np.flatnonzero((trees["level"] == level) & (cols == col) & (rows == row))


# ============================================================
# GLB (glTF 2.0 with GPU instancing)
# ============================================================

def _ring(segments: int, radius: float, y: float, phase: float = 0.0) -> np.ndarray:
    angles = phase + 2 * np.pi * np.arange(segments) / segments
    return np.column_stack([radius * np.cos(angles), np.full(segments, y), radius * np.sin(angles)])


def _round_crown(segments: int = 7, rings: int = 4) -> tuple:
    """A low-poly sphere of diameter 1 centred at the origin (y up): positions, normals, indices."""
    positions = [[0.0, 0.5, 0.0]]
    for ring in range(1, rings):
        phi = np.pi * ring / rings
        positions += _ring(segments, 0.5 * np.sin(phi), 0.5 * np.cos(phi), phase=0.5 * ring).tolist()
    positions.append([0.0, -0.5, 0.0])
    positions = np.array(positions)
    indices = []
    for k in range(segments):  # top cap
        indices += [0, 1 + (k + 1) % segments, 1 + k]
    for ring in range(rings - 2):
        a, b = 1 + ring * segments, 1 + (ring + 1) * segments
        for k in range(segments):
            k1 = (k + 1) % segments
            indices += [a + k, a + k1, b + k, a + k1, b + k1, b + k]
    bottom, last = len(positions) - 1, 1 + (rings - 2) * segments
    for k in range(segments):
        indices += [bottom, last + k, last + (k + 1) % segments]
    normals = positions / np.maximum(np.linalg.norm(positions, axis=1, keepdims=True), 1e-9)
    return positions, normals, np.array(indices)


def _cone(segments: int = 7) -> tuple:
    """A cone of base diameter 1 at y = 0 and apex at y = 1, with its base: positions, normals, indices."""
    base = _ring(segments, 0.5, 0.0)
    radial = base[:, [0, 2]] / 0.5
    side_normals = np.column_stack([radial[:, 0], np.full(segments, 0.5), radial[:, 1]])
    side_normals /= np.linalg.norm(side_normals, axis=1, keepdims=True)
    apex = np.repeat([[0.0, 1.0, 0.0]], segments, axis=0)  # one apex per side, for its own normal
    positions = np.vstack([base, apex, base, [[0.0, 0.0, 0.0]]])
    normals = np.vstack([side_normals, side_normals, np.repeat([[0.0, -1.0, 0.0]], segments + 1, axis=0)])
    indices = []
    for k in range(segments):
        k1 = (k + 1) % segments
        indices += [k, segments + k, k1]
    centre = 3 * segments
    for k in range(segments):
        indices += [centre, 2 * segments + k, 2 * segments + (k + 1) % segments]
    return positions, normals, np.array(indices)


def _trunk(segments: int = 5) -> tuple:
    """An open cylinder of diameter 1 from y = 0 to y = 1: positions, normals, indices."""
    bottom, top = _ring(segments, 0.5, 0.0), _ring(segments, 0.5, 1.0)
    positions = np.vstack([bottom, top])
    normals = np.vstack([bottom, bottom]) * np.array([2.0, 0.0, 2.0])
    indices = []
    for k in range(segments):
        k1 = (k + 1) % segments
        indices += [k, segments + k, k1, k1, segments + k, segments + k1]
    return positions, normals, np.array(indices)


@functools.lru_cache(maxsize=1)
def _meshes() -> dict:
    return {"cone": _cone(), "round": _round_crown(), "trunk": _trunk()}


class _Buffer:
    """The binary chunk of a GLB and its buffer views / accessors."""

    def __init__(self):
        self.data = bytearray()
        self.views, self.accessors = [], []

    def view(self, raw: bytes, target: int | None = None) -> int:
        while len(self.data) % 8:
            self.data.append(0)
        view = {"buffer": 0, "byteOffset": len(self.data), "byteLength": len(raw)}
        if target is not None:
            view["target"] = target
        self.data += raw
        self.views.append(view)
        return len(self.views) - 1

    def accessor(self, array: np.ndarray, kind: str, target: int | None = None, bounds: bool = False) -> int:
        component = {np.dtype("float32"): 5126, np.dtype("uint16"): 5123, np.dtype("uint32"): 5125}[array.dtype]
        accessor = {"bufferView": self.view(np.ascontiguousarray(array).tobytes(), target),
                    "componentType": component, "count": int(len(array)), "type": kind}
        if bounds:
            values = array.reshape(len(array), -1)
            accessor["min"] = values.min(axis=0).tolist()
            accessor["max"] = values.max(axis=0).tolist()
        self.accessors.append(accessor)
        return len(self.accessors) - 1


def _strings(buffer: _Buffer, values) -> tuple:
    """A STRING property: (values view, offsets view) of EXT_structural_metadata (UINT32 offsets)."""
    encoded = [str(value).encode() for value in values]
    offsets = np.zeros(len(encoded) + 1, dtype="uint32")
    offsets[1:] = np.cumsum([len(value) for value in encoded])
    return buffer.view(b"".join(encoded)), buffer.view(offsets.tobytes())


def tile_glb(trees: dict, indexes: np.ndarray) -> bytes:
    """
    The GLB of a tile: per crown kind and for the trunks, one instanced mesh (EXT_mesh_gpu_instancing).

    glTF is y-up (3D Tiles turns it to z-up): a tree at (east, north, up) of the tileset's frame is
    at (east, up, -north) here. Each tree is feature i of the tile's property table (its click card).
    """
    buffer = _Buffer()
    local = trees["local"][indexes]
    height = trees["height"][indexes].astype("float64")
    crown = trees["crown"][indexes].astype("float64")
    kind = trees["type"][indexes]
    count = len(indexes)
    to_gltf = lambda enu: np.column_stack([enu[:, 0], enu[:, 2], -enu[:, 1]]).astype("float32")  # noqa: E731
    feature = np.arange(count, dtype="float32")

    materials = [{"pbrMetallicRoughness": {"baseColorFactor": [c / 255 for c in rgb] + [1.0], "metallicFactor": 0.0,
                                           "roughnessFactor": 0.95}, "doubleSided": True} for rgb in (*TYPE_RGB, TRUNK_RGB)]
    meshes, nodes = [], []
    mesh_ids = {}
    for name, (positions, normals, indices) in _meshes().items():
        primitive_materials = range(len(TYPE_RGB)) if name == "round" else [0] if name == "cone" else [len(TYPE_RGB)]
        position = buffer.accessor(positions.astype("float32"), "VEC3", 34962, bounds=True)
        normal = buffer.accessor(normals.astype("float32"), "VEC3", 34962)
        index = buffer.accessor(indices.astype("uint16"), "SCALAR", 34963)
        for material in primitive_materials:
            mesh_ids[(name, material)] = len(meshes)
            meshes.append({"primitives": [{"attributes": {"POSITION": position, "NORMAL": normal}, "indices": index,
                                           "material": material}]})

    def instanced(mesh: int, selected: np.ndarray, translation: np.ndarray, scale: np.ndarray):
        if not selected.any():
            return
        attributes = {
            "TRANSLATION": buffer.accessor(to_gltf(translation[selected]), "VEC3", bounds=True),
            "SCALE": buffer.accessor(scale[selected].astype("float32"), "VEC3"),
            "_FEATURE_ID_0": buffer.accessor(feature[selected], "SCALAR"),
        }
        nodes.append({"mesh": mesh, "extensions": {
            "EXT_mesh_gpu_instancing": {"attributes": attributes},
            "EXT_instance_features": {"featureIds": [{"featureCount": count, "attribute": 0, "propertyTable": 0}]},
        }})

    conifer = kind == TYPES.index("conifer")
    # Conifers: a cone from CONIFER_CROWN_BASE of the height to the top.
    cone_base = local + np.column_stack([np.zeros(count), np.zeros(count), CONIFER_CROWN_BASE * height])
    cone_scale = np.column_stack([crown, (1 - CONIFER_CROWN_BASE) * height, crown])
    instanced(mesh_ids[("cone", 0)], conifer, cone_base, cone_scale)
    # The others: a round crown ROUND_CROWN_DEPTH of the height deep, ending at the top.
    depth = ROUND_CROWN_DEPTH * height
    round_centre = local + np.column_stack([np.zeros(count), np.zeros(count), height - depth / 2])
    round_scale = np.column_stack([crown, depth, crown])
    for material in range(1, len(TYPE_RGB)):
        instanced(mesh_ids[("round", material)], kind == material, round_centre, round_scale)
    # Trunks: into the crown (to its middle), from TRUNK_SINK_M under the ground.
    trunk_top = np.where(conifer, 0.5 * height, height - 0.5 * depth)
    trunk_base = local - np.column_stack([np.zeros(count), np.zeros(count), np.full(count, TRUNK_SINK_M)])
    trunk_width = np.maximum(MIN_TRUNK_M, TRUNK_SHARE * height)
    trunk_scale = np.column_stack([trunk_width, trunk_top + TRUNK_SINK_M, trunk_width])
    instanced(mesh_ids[("trunk", len(TYPE_RGB))], np.ones(count, dtype=bool), trunk_base, trunk_scale)

    # Click card: the tree's attributes (EXT_structural_metadata, one row per tree of the tile).
    height_view = buffer.view(trees["height"][indexes].astype("float32").tobytes())
    crown_view = buffer.view(trees["crown"][indexes].astype("float32").tobytes())
    ground_view = buffer.view(trees["base"][indexes].astype("float32").tobytes())
    type_values, type_offsets = _strings(buffer, [TYPE_LABELS[k] for k in kind])
    uuid_values, uuid_offsets = _strings(buffer, [bytes(value).decode() for value in trees["uuid"][indexes]])
    metadata = {
        "schema": {"id": "alzette_trees", "classes": {"tree": {"name": "Tree (LiDAR 2024)", "properties": {
            "tree_height_m": {"type": "SCALAR", "componentType": "FLOAT32", "name": "Height above ground (m)"},
            "crown_width_m": {"type": "SCALAR", "componentType": "FLOAT32", "name": "Crown width (m)"},
            "ground_height_m": {"type": "SCALAR", "componentType": "FLOAT32", "name": "Ground (m, ellipsoid)"},
            "tree_type": {"type": "STRING", "name": "Type (automatic, not a species)"},
            "tree_uuid": {"type": "STRING", "name": "ACT tree id"},
        }}}},
        "propertyTables": [{"class": "tree", "count": count, "properties": {
            "tree_height_m": {"values": height_view},
            "crown_width_m": {"values": crown_view},
            "ground_height_m": {"values": ground_view},
            "tree_type": {"values": type_values, "stringOffsets": type_offsets, "stringOffsetType": "UINT32"},
            "tree_uuid": {"values": uuid_values, "stringOffsets": uuid_offsets, "stringOffsetType": "UINT32"},
        }}],
    }
    while len(buffer.data) % 8:
        buffer.data.append(0)
    extensions = ["EXT_mesh_gpu_instancing", "EXT_instance_features", "EXT_structural_metadata"]
    gltf = {
        "asset": {"version": "2.0", "generator": "eddie_buildings.trees", "copyright": SOURCE},
        "extensionsUsed": extensions,
        "extensionsRequired": ["EXT_mesh_gpu_instancing"],
        "extensions": {"EXT_structural_metadata": metadata},
        "scene": 0,
        "scenes": [{"nodes": list(range(len(nodes)))}],
        "nodes": nodes,
        "meshes": meshes,
        "materials": materials,
        "buffers": [{"byteLength": len(buffer.data)}],
        "bufferViews": buffer.views,
        "accessors": buffer.accessors,
    }
    text = json.dumps(gltf, separators=(",", ":")).encode()
    text += b" " * ((4 - len(text) % 4) % 4)
    binary = bytes(buffer.data)
    total = 12 + 8 + len(text) + 8 + len(binary)
    return (struct.pack("<III", 0x46546C67, 2, total) + struct.pack("<II", len(text), 0x4E4F534A) + text
            + struct.pack("<II", len(binary), 0x004E4942) + binary)


@functools.lru_cache(maxsize=512)
def tile(reach_key, scope: str, version: str, level: int, col: int, row: int) -> bytes:
    """The GLB of one tile of a reach (version: cache_key, so a changed source is never mixed in)."""
    del version
    trees = reach_trees(reach_key, scope)
    return tile_glb(trees, tile_trees(trees, level, col, row))


def current(scope: str = "aoi") -> tuple:
    """(reach key, version) of the trees shown now: the current reach."""
    reach_key = _reach_key()
    return reach_key, cache_key(reach_key, scope)


__all__ = ["SCOPES", "area", "available", "current", "is_prepared", "prepare", "reach_trees", "tile", "tileset"]
