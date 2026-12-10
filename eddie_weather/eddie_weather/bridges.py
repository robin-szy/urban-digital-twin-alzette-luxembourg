"""
The bridges over the Alzette in 3D (Lagloire, 2026-12-10).

The twin's terrain is bare earth: the laser survey removes bridges, and it must, since the
water flows under them (a bridge in the terrain would be a dam for the flood). So a bridge
was only the aerial photo of its deck lying on the valley floor. This module makes the
bridges a separate 3D layer, drawn by the map on top of the terrain; nothing in the terrain
or the water changes.

Where the data comes from
  - Which bridges: OpenStreetMap roads and railways marked "bridge" (OSM_GPKG, the file the
    twin already uses) that cross the OSM Alzette line, followed through the bridge pieces joined
    to them end to end (OSM cuts a bridge into pieces over the river, the banks, roads, railways).
  - River km: the official km markers (0 at Ettelbrueck, growing upstream).
  - Deck height: the terrain just beyond both ends of the bridge, where the road is back on
    the ground; the deck runs straight between the two ends, never under the ground, and a
    railway never steeper than RAIL_MAX_GRADE (else level, at its higher end).
  - The parts of one bridge (carriageways, tram, footways side by side) are merged into one
    deck as wide as they are together.
  - Piers: under decks higher than PIER_MIN_CLEAR_M, spans of 20-60 m (more for higher
    decks), none in the river channel. They are a likeness, not surveyed: the laser sees the
    top of a bridge, not its piers.
  - The Grand Duchess Charlotte Bridge (Red Bridge) has its own shape, after its published
    figures: a red steel deck 25.07 m wide on two box girders, carried by eight inclined legs
    (a two-hinged rigid frame with inclined legs, "pont a bequilles"), 234.1 m apart at their
    feet ("the clear span between the pillars"), 40.6 m long on the Limpertsberg side and
    38.7 m on the Kirchberg side (structurae.net, Wikipedia, luxembourg-city.com, Paperjam).
    The legs rise from their feet towards the middle of the bridge, as in a strut frame; the
    girders' depth and the legs' exact angles are not published, so this is a likeness.
  - Heights for the map: terrain (NG95) + eddie_water_level.water_surface.terrain_height_offset,
    the same as the water, so the bridges sit on the same 3D terrain.

Run (in the backend container, which has the data; read-only, writes to the folder given):
  python -m eddie_weather.bridges /tmp/bridges
Writes bridges_alzette.csv (one line per bridge, for checking), bridge_parts.geojson (the OSM
parts) and bridges_3d.json (what the map draws; copy it next to this file to publish it).
"""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import pathlib
import sys
import time

import numpy as np
import pandas as pd

OSM_GPKG = pathlib.Path(os.environ.get("OSM_GPKG", "/app/data/buildings/luxembourg.gpkg"))
KM_GPKG = pathlib.Path(os.environ.get(
    "RIVER_KILOMETRAGE_GPKG", "/app/data/river_kilometers/kilometrage-des-cours-deau.gpkg"))
KM_LAYER = "Kilometrierung primäre Gewässer"
DEM = pathlib.Path(os.environ.get("TERRAIN_DEM", "/app/data/terrain/dem_merged.tif"))
ROADS_LAYER = "gis_osm_roads_free"
RAILWAYS_LAYER = "gis_osm_railways_free"
WATERWAYS_LAYER = "gis_osm_waterways_free"
RIVER = "Alzette"
RIVER_NAMES = ("alzette", "uelzecht")
DEMO_KM = (35.0, 50.0)          # the stretch where the twin draws the water (Pfaffenthal - Hesperange)
CRS = 2169

DATA_FILE = pathlib.Path(__file__).with_name("bridges_3d.json")

SEARCH_M = 1500.0               # roads and railways read this far around the river
CROSS_M = 3.0                   # a bridge crosses if it comes this close to the river line
CHAIN_MAX_M = 3000.0            # a bridge followed piece by piece up to this length
GROUP_M = 40.0                  # parts whose crossings are this close, at similar heights, are one bridge
GROUP_DECK_M = 5.0
BEYOND_M = (2.0, 8.0)           # the approach road this far beyond an end gives the deck height there
STEP_M = 1.0                    # terrain sampled every metre along a bridge
DRAW_STEP_M = 5.0               # deck vertices for the map every 5 m
MIN_ABOVE_RIVER_M = 0.5         # lower: a culvert or a ford, not drawn
RAIL_MAX_GRADE = 0.04
ROAD_MAX_GRADE = 0.12
MERGE_ANGLE_DEG = 20.0
MERGE_GAP_M = 3.0
DECK_ABOVE_GROUND_M = 0.3
RAILING_M = 1.1
PIER_MIN_CLEAR_M = 3.0
PIER_RIVER_GAP_M = 8.0
LEG_MIN_DEG = 35.0

RED_BRIDGE_NAME = "grande-duchesse charlotte"
RED_BRIDGE = {"lon": 6.131408, "lat": 49.617742, "width_m": 25.07, "main_span_m": 234.1,
              "leg_west_m": 40.6, "leg_east_m": 38.7, "slab_m": 0.6,
              # two box girders, each 6 m wide, under the slab; their depth is not published (a likeness)
              "girder_offset_m": 6.5, "girder_width_m": 6.0, "girder_depth_m": 4.0,
              # eight legs: two under each girder, on each side
              "leg_offsets_m": (-8.1, -4.9, 4.9, 8.1), "leg_size_m": 2.0}

WIDTH_M = {
    "motorway": 11, "motorway_link": 7, "trunk": 10, "trunk_link": 7, "primary": 10, "primary_link": 7,
    "secondary": 9, "secondary_link": 7, "tertiary": 8, "tertiary_link": 7, "residential": 7,
    "unclassified": 7, "living_street": 6, "service": 5, "track": 4, "pedestrian": 6,
    "footway": 3, "path": 3, "cycleway": 3, "steps": 3, "bridleway": 3,
    "rail": 5, "light_rail": 5, "tram": 6, "subway": 5, "narrow_gauge": 4,
}
FOOT_CLASSES = {"footway", "path", "cycleway", "steps", "bridleway", "pedestrian"}


def say(text: str) -> None:
    print(text, flush=True)


def is_true(value) -> bool:
    return str(value).strip().lower() in ("t", "true", "yes", "1", "viaduct", "aqueduct", "movable", "covered")


def kind_of(source: str, fclass: str) -> str:
    if source == "rail":
        return "rail"
    return "foot" if fclass in FOOT_CLASSES else "road"


# =============================================================================================
# River and km
# =============================================================================================

class KmLine:
    """River km of any point: projected onto the line through the official km markers."""

    def __init__(self, markers):
        from shapely.geometry import LineString  # pylint: disable=import-outside-toplevel

        self.line = LineString(list(markers.geometry))
        self.along = np.array([self.line.project(p) for p in markers.geometry])
        self.kms = markers["KILO_KM"].to_numpy(dtype=float)

    def km(self, point) -> float:
        return float(np.interp(self.line.project(point), self.along, self.kms))

    def distance(self, point) -> float:
        return float(self.line.distance(point))


def river_markers():
    import geopandas as gpd  # pylint: disable=import-outside-toplevel

    markers = gpd.read_file(KM_GPKG, layer=KM_LAYER).to_crs(CRS)
    markers = markers[markers["TOPONYME"] == RIVER].sort_values("KILO_KM").reset_index(drop=True)
    if len(markers) < 2:
        raise ValueError(f"Fewer than 2 {RIVER} km markers in {KM_GPKG} ({KM_LAYER}).")
    return markers


def river_line(area):
    """The OSM Alzette (river lines named Alzette or Uelzecht) inside the area, EPSG:2169, or None."""
    import geopandas as gpd  # pylint: disable=import-outside-toplevel
    from shapely.ops import unary_union  # pylint: disable=import-outside-toplevel

    ways = gpd.read_file(OSM_GPKG, layer=WATERWAYS_LAYER, bbox=area).to_crs(CRS)
    names = ways["name"].fillna("").astype(str).str.lower() if "name" in ways else pd.Series("", index=ways.index)
    keep = names.apply(lambda n: any(n == r or n.startswith(r + " ") or n.startswith(r + "/") for r in RIVER_NAMES))
    river = ways[keep]
    if "fclass" in river:
        river = river[river["fclass"].isin(["river", "canal", "stream"])]
    return unary_union(list(river.geometry)) if len(river) else None


def osm_bridges(area):
    """OSM roads and railways marked bridge (not tunnel) inside the area, one LineString each, EPSG:2169."""
    import geopandas as gpd  # pylint: disable=import-outside-toplevel

    frames = []
    for layer, source in ((ROADS_LAYER, "road"), (RAILWAYS_LAYER, "rail")):
        ways = gpd.read_file(OSM_GPKG, layer=layer, bbox=area)
        if "bridge" not in ways.columns:
            raise ValueError(f"No 'bridge' column in {layer}; columns: {list(ways.columns)}")
        # Masks as numpy booleans: an empty pandas mask of dtype object would drop the geometry.
        ways = ways[ways["bridge"].map(is_true).to_numpy(dtype=bool)]
        if "tunnel" in ways.columns:
            ways = ways[~ways["tunnel"].map(is_true).to_numpy(dtype=bool)]
        ways = ways.to_crs(CRS)
        ways["source"] = source
        frames.append(ways)
    ways = pd.concat(frames, ignore_index=True)
    ways = ways.explode(index_parts=False).reset_index(drop=True)
    return ways[ways.geom_type == "LineString"].reset_index(drop=True)


# =============================================================================================
# Terrain
# =============================================================================================

class Terrain:
    """Heights of the bare-earth terrain (NG95 m) at points in EPSG:2169."""

    def __init__(self, path):
        import rasterio  # pylint: disable=import-outside-toplevel

        self.ds = rasterio.open(path)
        self.nodata = self.ds.nodata
        self.to_dem = None
        if self.ds.crs and self.ds.crs.to_epsg() != CRS:
            from pyproj import Transformer  # pylint: disable=import-outside-toplevel

            self.to_dem = Transformer.from_crs(CRS, self.ds.crs, always_xy=True)

    def heights(self, xs, ys) -> np.ndarray:
        xs, ys = np.asarray(xs, dtype=float), np.asarray(ys, dtype=float)
        if self.to_dem is not None:
            xs, ys = self.to_dem.transform(xs, ys)
        for attempt in range(5):
            try:
                values = np.array([v[0] for v in self.ds.sample(zip(xs, ys))], dtype=float)
                break
            except Exception as exc:  # pylint: disable=broad-except
                # Short reads through the Windows bind mount of the DEM: try again.
                if attempt == 4:
                    raise
                say(f"  (terrain read failed, retrying: {exc})")
                time.sleep(1 + attempt)
        if self.nodata is not None:
            values[values == self.nodata] = np.nan
        values[values < -1000] = np.nan
        return values


def _unit(v) -> np.ndarray:
    v = np.asarray(v, dtype=float)
    n = float(np.hypot(v[0], v[1]))
    return v / n if n > 0 else np.array([0.0, 0.0])


def _end_out(line, at_start: bool) -> np.ndarray:
    """Unit vector pointing out of the line at one end."""
    end = np.asarray(line.coords[0 if at_start else -1][:2])
    inner = line.interpolate(min(1.0, line.length / 2) if at_start else max(line.length - 1.0, line.length / 2))
    return _unit(end - np.asarray(inner.coords[0][:2]))


def end_heights(line, terrain) -> list:
    """Deck height at both ends: the median terrain of the approach road just beyond each end."""
    ends = []
    for at_start in (True, False):
        end = np.asarray(line.coords[0 if at_start else -1][:2])
        out = _end_out(line, at_start)
        d = np.arange(BEYOND_M[0], BEYOND_M[1] + 0.01, 1.0)
        beyond = terrain.heights(end[0] + out[0] * d, end[1] + out[1] * d)
        at_end = terrain.heights([end[0]], [end[1]])[0]
        ends.append(float(np.nanmedian(beyond)) if np.isfinite(beyond).any() else float(at_end))
    return ends


def profile(line, terrain, step=STEP_M):
    """Distances along the line every `step` m (ends included), their points and the terrain there."""
    n = max(2, int(math.ceil(line.length / step)) + 1)
    t = np.linspace(0.0, line.length, n)
    pts = [line.interpolate(x) for x in t]
    xs = np.array([p.x for p in pts])
    ys = np.array([p.y for p in pts])
    return t, xs, ys, terrain.heights(xs, ys)


def angle_deg(line, point, river) -> float:
    """Angle between the bridge and the river where they cross (90 = straight across)."""
    t = line.project(point)
    p0, p1 = line.interpolate(max(t - 2, 0)), line.interpolate(min(t + 2, line.length))
    parts = list(getattr(river, "geoms", [river]))
    r_line = min(parts, key=lambda g: g.distance(point))
    s = r_line.project(point)
    q0, q1 = r_line.interpolate(max(s - 5, 0)), r_line.interpolate(min(s + 5, r_line.length))
    u = np.array([p1.x - p0.x, p1.y - p0.y])
    v = np.array([q1.x - q0.x, q1.y - q0.y])
    if not np.hypot(*u) or not np.hypot(*v):
        return float("nan")
    c = abs(float(np.dot(u, v) / (np.hypot(*u) * np.hypot(*v))))
    return math.degrees(math.acos(min(1.0, c)))


# =============================================================================================
# Step 1: the bridges and their parts
# =============================================================================================

def whole_bridges(crossing, every):
    """
    Each crossing part followed through the bridge pieces joined to it end to end (OSM often cuts a
    bridge into pieces: over the river, over a bank, a road, a railway), so a deck runs the bridge's
    whole length. Pieces of the same kind (road, rail) meeting at an end are joined; at a fork the
    line through the crossing part is kept. Two crossing parts of one bridge give it once.

    `crossing` keeps the index of `every`. Returns a GeoDataFrame (index reset) like `crossing`, the
    geometry the whole bridge, osm_id the pieces' ids, and the number of pieces.
    """
    import geopandas as gpd  # pylint: disable=import-outside-toplevel
    from shapely.ops import linemerge  # pylint: disable=import-outside-toplevel

    def node(xy):
        return round(xy[0], 2), round(xy[1], 2)

    at_node = {}
    for j, g in every.geometry.items():
        for xy in (g.coords[0], g.coords[-1]):
            at_node.setdefault((every.at[j, "source"], node(xy)), []).append(j)
    rows, seen = [], set()
    for i, part in crossing.iterrows():
        group, todo, total = {i}, [i], part.geometry.length
        while todo:
            g = every.geometry[todo.pop()]
            for xy in (g.coords[0], g.coords[-1]):
                for k in at_node.get((part["source"], node(xy)), []):
                    if k not in group and total + every.geometry[k].length <= CHAIN_MAX_M:
                        group.add(k)
                        total += every.geometry[k].length
                        todo.append(k)
        merged = linemerge([every.geometry[k] for k in sorted(group)])
        if merged.geom_type != "LineString":
            own = part.geometry
            merged = max(merged.geoms, key=lambda m: m.buffer(0.01).intersection(own).length)
        used = sorted(k for k in group if merged.buffer(0.01).contains(every.geometry[k]))
        key = tuple(used)
        if key in seen:
            continue
        seen.add(key)
        row = part.copy()
        row["geometry"] = merged
        row["osm_id"] = "+".join(str(every.at[k, "osm_id"]) for k in used)
        row["pieces"] = len(used)
        row["own"] = part.geometry
        row["own_osm_id"] = str(part.get("osm_id", ""))
        rows.append(row)
    return gpd.GeoDataFrame(rows, geometry="geometry", crs=every.crs).reset_index(drop=True)


def find(terrain) -> tuple:
    """
    The OSM bridge parts crossing the Alzette, grouped into bridges.

    Returns (parts, groups, river, km_line): parts a GeoDataFrame (EPSG:2169) with one row per
    OSM part (km, heights, flags, bridge number), groups a DataFrame with one row per bridge.
    """
    import geopandas as gpd  # pylint: disable=import-outside-toplevel
    from shapely.ops import nearest_points  # pylint: disable=import-outside-toplevel

    say(f"Reading the {RIVER} km markers ...")
    markers = river_markers()
    km_line = KmLine(markers)
    say(f"  {len(markers)} markers, km {markers['KILO_KM'].min():.2f} to {markers['KILO_KM'].max():.2f}")
    area = gpd.GeoSeries([km_line.line.buffer(SEARCH_M)], crs=CRS)

    say("Reading the OSM river line ...")
    river = river_line(area)
    if river is None:
        say("  no OSM Alzette line found: using the km marker line instead")
        river = km_line.line
    say(f"  river line: {river.length / 1000:.1f} km")

    say("Reading the OSM bridges (roads, railways) ...")
    every = osm_bridges(area)
    say(f"  {len(every)} bridge parts within {SEARCH_M:.0f} m of the river")
    crossing = every[every.intersects(river.buffer(CROSS_M))]
    say(f"  {len(crossing)} of them cross the {RIVER}")
    if crossing.empty:
        raise ValueError("No bridge crosses the river: check the OSM file and its layer names.")
    parts = whole_bridges(crossing, every)
    pieces = int(parts["pieces"].sum())
    say(f"  followed piece by piece: {len(parts)} bridge lines from {pieces} OSM pieces "
        f"({pieces - len(crossing)} pieces over the banks, roads or railways added)")

    say("Reading the terrain under and around each bridge ...")

    def measure(line):
        hit = line.intersection(river)
        if hit.is_empty:
            cross = nearest_points(line, river)[0]
        elif hit.geom_type == "Point":
            cross = hit
        elif hit.geom_type == "MultiPoint":
            cross = list(hit.geoms)[0]
        else:
            cross = hit.representative_point()
        ends = end_heights(line, terrain)
        t, _, _, ground = profile(line, terrain)
        deck = ends[0] + (ends[1] - ends[0]) * t / max(line.length, 1e-9)
        tc = line.project(cross)
        window = np.abs(t - tc) <= 5.0
        river_ground = float(np.nanmin(ground[window])) if np.isfinite(ground[window]).any() else float("nan")
        deck_at_cross = float(np.interp(tc, t, deck))
        inner = (t > 0.15 * line.length) & (t < 0.85 * line.length)
        clear = deck - ground
        min_clear = float(np.nanmin(clear[inner])) if inner.any() and np.isfinite(clear[inner]).any() else float("nan")
        return cross, ends, deck_at_cross, river_ground, min_clear

    rows, geometries = [], []
    for i, part in parts.iterrows():
        line, osm_id = part.geometry, str(part.get("osm_id", ""))
        cross, ends, deck_at_cross, river_ground, min_clear = measure(line)
        # A piece followed onto a low walkway over the floodplain can bring the deck down to the
        # water: then the crossing piece alone, as OSM draws it.
        if part.get("pieces", 1) > 1 and not deck_at_cross - river_ground >= MIN_ABOVE_RIVER_M:
            line, osm_id = part["own"], str(part["own_osm_id"])
            cross, ends, deck_at_cross, river_ground, min_clear = measure(line)
        geometries.append(line)
        fclass = str(part.get("fclass", "") or "")
        rows.append({
            "part": i, "osm_id": osm_id, "name": str(part.get("name", "") or ""),
            "source": part["source"], "fclass": fclass, "kind": kind_of(part["source"], fclass),
            "length_m": round(line.length, 1), "width_m": WIDTH_M.get(fclass, 6),
            "km": round(km_line.km(cross), 3), "km_line_dist_m": round(km_line.distance(cross), 1),
            "cross_x": cross.x, "cross_y": cross.y, "angle_deg": round(angle_deg(line, cross, river), 0),
            "deck_start_m": round(ends[0], 2), "deck_end_m": round(ends[1], 2),
            "deck_at_river_m": round(deck_at_cross, 2), "river_ground_m": round(river_ground, 2),
            "above_river_m": round(deck_at_cross - river_ground, 1), "min_clearance_m": round(min_clear, 1),
        })
    table = pd.DataFrame(rows)
    table["flags"] = table.apply(_flags, axis=1)
    table["bridge"] = _group(table)

    crosses = gpd.GeoSeries(gpd.points_from_xy(table["cross_x"], table["cross_y"]), crs=CRS).to_crs(4326)
    table["lon"], table["lat"] = crosses.x.round(6), crosses.y.round(6)
    parts = gpd.GeoDataFrame(table, geometry=geometries, crs=CRS)

    groups = []
    for bridge, g in table.groupby("bridge"):
        names = sorted({n for n in g["name"] if n and n != "None"})
        groups.append({
            "bridge": bridge, "km": round(g["km"].mean(), 2),
            "in_demo": bool(DEMO_KM[0] <= g["km"].mean() <= DEMO_KM[1]),
            "name": " / ".join(names) or "(no name in OSM)",
            "kinds": ", ".join(sorted(set(g["kind"]))), "parts": len(g),
            "length_m": round(g["length_m"].max(), 0),
            "deck_m": round(g["deck_at_river_m"].mean(), 1), "river_ground_m": round(g["river_ground_m"].min(), 1),
            "above_river_m": round(g["above_river_m"].max(), 1),
            "lon": round(g["lon"].mean(), 6), "lat": round(g["lat"].mean(), 6),
            "flags": "; ".join(sorted({f for fl in g["flags"] for f in fl.split("; ") if f})),
            "osm_ids": " ".join(g["osm_id"]),
        })
    groups = pd.DataFrame(groups).sort_values("km").reset_index(drop=True)
    return parts, groups, river, km_line


def _flags(r) -> str:
    """What to check by eye."""
    f = []
    if r["angle_deg"] < 30:
        f.append("runs along the river?")
    if not r["above_river_m"] >= 1.5:
        f.append("very low (ford, weir or culvert?)")
    if r["min_clearance_m"] < -1.0:
        f.append("deck under the ground somewhere")
    if r["length_m"] < 4:
        f.append("very short")
    if r["km_line_dist_m"] > 200:
        f.append("far from the km line")
    if not (np.isfinite(r["deck_start_m"]) and np.isfinite(r["deck_end_m"])):
        f.append("no terrain at an end")
    return "; ".join(f)


def _group(table) -> list:
    """Bridge numbers (from 1, in km order): parts crossing close together at similar heights."""
    parent = list(range(len(table)))

    def root(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    xy = table[["cross_x", "cross_y"]].to_numpy()
    deck = table["deck_at_river_m"].to_numpy()
    for a in range(len(table)):
        for b in range(a + 1, len(table)):
            if np.hypot(*(xy[a] - xy[b])) <= GROUP_M and abs(deck[a] - deck[b]) <= GROUP_DECK_M:
                parent[root(a)] = root(b)
    roots = [root(a) for a in range(len(table))]
    km_of = {r: table["km"][[i for i, x in enumerate(roots) if x == r]].mean() for r in set(roots)}
    order = {r: k for k, r in enumerate(sorted(km_of, key=km_of.get))}
    return [order[r] + 1 for r in roots]


# =============================================================================================
# Step 2: the 3D bridges for the map
# =============================================================================================

def _tangent(line, s) -> np.ndarray:
    a = line.interpolate(max(s - 1.0, 0.0))
    b = line.interpolate(min(s + 1.0, line.length))
    return _unit([b.x - a.x, b.y - a.y])


def _side(line, point) -> float:
    """Signed distance of a point from a line: positive on its left."""
    s = line.project(point)
    q = line.interpolate(s)
    tx, ty = _tangent(line, s)
    cross = tx * (point.y - q.y) - ty * (point.x - q.x)
    return math.copysign(line.distance(point), cross) if cross else 0.0


def _offset(line, distance):
    """The line moved sideways (positive: to its left), keeping its direction."""
    if abs(distance) < 0.01:
        return line
    if hasattr(line, "offset_curve"):
        moved = line.offset_curve(distance)
    else:  # shapely < 2
        moved = line.parallel_offset(abs(distance), "left" if distance > 0 else "right")
        if distance < 0:
            moved = type(moved)(list(moved.coords)[::-1])
    if moved.geom_type != "LineString" or moved.is_empty:
        return line
    # Keep the original direction (some versions reverse it).
    if np.hypot(*(np.asarray(moved.coords[0][:2]) - np.asarray(line.coords[0][:2]))) > \
            np.hypot(*(np.asarray(moved.coords[-1][:2]) - np.asarray(line.coords[0][:2]))):
        moved = type(moved)(list(moved.coords)[::-1])
    return moved


def _direction_deg(a, b) -> float:
    """Direction from a to b, degrees, 0..180 (a line has no way)."""
    return math.degrees(math.atan2(b[1] - a[1], b[0] - a[0])) % 180.0


def decks_of(group_parts, merge_all=False) -> list:
    """
    The decks of one bridge: its parts side by side (about parallel and as long) merged into one,
    the others (ramps, crossing paths) each a deck of their own. Each deck: line, width, kind,
    names, OSM parts. merge_all: every parallel part in the one deck, touching or not (the Red Bridge,
    whose real width is known).
    """
    group_parts = group_parts.copy()
    weight = group_parts["length_m"] * group_parts["kind"].map({"road": 2.0, "rail": 2.0, "foot": 1.0})
    order = list(weight.sort_values(ascending=False).index)
    decks = []
    left = set(order)
    while left:
        axis_i = next(i for i in order if i in left)
        axis = group_parts.at[axis_i, "geometry"]
        a_dir = _direction_deg(axis.coords[0], axis.coords[-1])
        # Candidates: about parallel, about as long, close; then taken from the axis outwards while
        # they touch the deck so far (a gap of at most MERGE_GAP_M): two footbridges side by side
        # stay two.
        candidates = []
        for i in order:
            if i not in left or i == axis_i:
                continue
            g = group_parts.at[i, "geometry"]
            diff = abs(_direction_deg(g.coords[0], g.coords[-1]) - a_dir)
            diff = min(diff, 180.0 - diff)
            if diff <= MERGE_ANGLE_DEG and g.length >= 0.6 * axis.length and axis.distance(g) <= 30.0:
                candidates.append((_side(axis, g.interpolate(0.5, normalized=True)), i))
        half = group_parts.at[axis_i, "width_m"] / 2.0
        lo, hi = [-half], [half]
        members = [axis_i]
        for off, i in sorted(candidates, key=lambda c: abs(c[0])):
            half = group_parts.at[i, "width_m"] / 2.0
            if merge_all or (off - half <= max(hi) + MERGE_GAP_M and off + half >= min(lo) - MERGE_GAP_M):
                members.append(i)
                lo.append(off - half)
                hi.append(off + half)
        centre = (min(lo) + max(hi)) / 2.0
        kinds = set(group_parts.loc[members, "kind"])
        decks.append({
            "line": _offset(axis, centre),
            "width": float(max(hi) - min(lo)),
            "kind": "rail" if kinds == {"rail"} else "road" if kinds & {"road", "rail"} else "foot",
            "names": sorted({n for n in group_parts.loc[members, "name"] if n and n != "None"}),
            "osm_ids": list(group_parts.loc[members, "osm_id"]),
        })
        left -= set(members)
    return decks


def deck_profile(line, kind, terrain):
    """
    Deck top (NG95 m) every DRAW_STEP_M along a deck, and the terrain under it: a straight line
    between the two ends, no steeper than a railway or road can be (else level at its higher end),
    and never under the ground.
    """
    ends = end_heights(line, terrain)
    if not all(np.isfinite(ends)):
        return None
    grade = abs(ends[1] - ends[0]) / max(line.length, 1e-9)
    if grade > (RAIL_MAX_GRADE if kind == "rail" else ROAD_MAX_GRADE):
        ends = [max(ends)] * 2
    t, xs, ys, ground = profile(line, terrain, step=min(DRAW_STEP_M, max(line.length / 2.0, 0.5)))
    deck = ends[0] + (ends[1] - ends[0]) * t / max(line.length, 1e-9)
    deck = np.where(np.isfinite(ground), np.maximum(deck, ground + DECK_ABOVE_GROUND_M), deck)
    return t, xs, ys, ground, deck


def thickness(kind, length, red=False) -> float:
    if red:
        return RED_BRIDGE["slab_m"]
    if kind == "rail":
        return 1.8
    if kind == "foot":
        return float(np.clip(0.5 + length / 150.0, 0.5, 1.2))
    return float(np.clip(0.6 + length / 80.0, 0.8, 2.5))


def piers(line, t, xs, ys, ground, deck, depth, width, river) -> list:
    """Pier positions (x, y, top, bottom NG95 m, along, across m, heading deg from north)."""
    if line.length < 30.0:
        return []
    clear = deck - depth - ground
    top_clear = float(np.nanmax(clear)) if np.isfinite(clear).any() else 0.0
    if top_clear < PIER_MIN_CLEAR_M:
        return []
    span = float(np.clip(0.5 * top_clear + 18.0, 20.0, 60.0))
    n = int(math.ceil(line.length / span))
    out = []
    for k in range(1, n):
        s = k * line.length / n
        x, y = float(np.interp(s, t, xs)), float(np.interp(s, t, ys))
        g, d = float(np.interp(s, t, ground)), float(np.interp(s, t, deck))
        from shapely.geometry import Point  # pylint: disable=import-outside-toplevel

        if not np.isfinite(g) or d - depth - g < PIER_MIN_CLEAR_M or river.distance(Point(x, y)) < PIER_RIVER_GAP_M:
            continue
        tx, ty = _tangent(line, s)
        out.append({"x": x, "y": y, "top": d - depth, "bottom": g - 1.0,
                    "along": float(np.clip(1.2 + top_clear / 25.0, 1.2, 4.0)), "across": 0.85 * width,
                    "heading": math.degrees(math.atan2(tx, ty)) % 360.0})
    return out


def _beside(line, t, xs, ys, s, off):
    """The point `off` m to the left of the line at distance s along it."""
    tx, ty = _tangent(line, s)
    return float(np.interp(s, t, xs)) - ty * off, float(np.interp(s, t, ys)) + tx * off


def red_bridge_legs(line, t, xs, ys, ground, deck) -> list:
    """
    The Red Bridge's eight inclined legs: their feet MAIN_SPAN apart, centred on the bridge, on the
    valley sides (lower down if the ground there leaves no room for a leg LEG_MIN_DEG steep); each
    rises towards the middle of the bridge to the underside of its girder, as long as the real ones.
    Returns (top x, y, z, foot x, y, z) NG95 m.
    """
    bottom = deck - RED_BRIDGE["slab_m"] - RED_BRIDGE["girder_depth_m"]
    span = min(RED_BRIDGE["main_span_m"], 0.9 * line.length)
    legs = []
    west_first = xs[0] < xs[-1]
    for at_start in (True, False):
        s_foot = (line.length - span) / 2.0 if at_start else (line.length + span) / 2.0
        is_west = at_start == west_first
        length = RED_BRIDGE["leg_west_m"] if is_west else RED_BRIDGE["leg_east_m"]
        inward = 0.5 if at_start else -0.5
        # A leg is a steep strut: if the ground there is too high for one at least LEG_MIN_DEG
        # steep, its foot moves down the valley side (towards the middle) until it is.
        for s in np.arange(s_foot, line.length / 2.0, inward):
            g = float(np.interp(s, t, ground))
            if np.isfinite(g) and float(np.interp(s, t, bottom)) - g >= length * math.sin(math.radians(LEG_MIN_DEG)):
                s_foot = float(s)
                break
        g = float(np.interp(s_foot, t, ground))
        if not np.isfinite(g):
            continue
        s_top = s_foot
        for s in np.arange(s_foot, line.length / 2.0, inward):
            if math.hypot(s - s_foot, float(np.interp(s, t, bottom)) - g) >= length:
                s_top = float(s)
                break
        z_top = float(np.interp(s_top, t, bottom))
        for off in RED_BRIDGE["leg_offsets_m"]:
            x0, y0 = _beside(line, t, xs, ys, s_top, off)
            x1, y1 = _beside(line, t, xs, ys, s_foot, off)
            legs.append((x0, y0, z_top, x1, y1, g - 1.0))
    return legs


def red_bridge_girders(line, t, xs, ys, deck) -> list:
    """The two box girders under the slab: (x, y, top NG95 m) along each."""
    girders = []
    for side in (-1.0, 1.0):
        pts = [_beside(line, t, xs, ys, s, side * RED_BRIDGE["girder_offset_m"]) for s in t]
        girders.append((np.array([p[0] for p in pts]), np.array([p[1] for p in pts]), deck - RED_BRIDGE["slab_m"]))
    return girders


def build(parts, groups, river, terrain, offset) -> dict:
    """
    The 3D bridges for the map: decks (line of lon, lat, top height; width; thickness), piers and
    the Red Bridge's legs; heights on the twin's 3D terrain (NG95 + offset(x, y)).
    """
    from pyproj import Transformer  # pylint: disable=import-outside-toplevel

    to_lonlat = Transformer.from_crs(CRS, 4326, always_xy=True)

    def lonlat(x, y):
        lon, lat = to_lonlat.transform(np.asarray(x, dtype=float), np.asarray(y, dtype=float))
        return np.round(lon, 7), np.round(lat, 7)

    out = {"made": dt.date.today().isoformat(), "river": RIVER, "demo_km": list(DEMO_KM),
           "source": "OpenStreetMap bridges crossing the Alzette; deck heights from the twin's terrain "
                     "at the bridge ends; piers a likeness (not surveyed); Red Bridge after its published "
                     "dimensions (structurae.net, Wikipedia).",
           "bridges": [], "decks": [], "piers": [], "legs": []}
    dropped = []
    for _, group in groups.iterrows():
        if not group["above_river_m"] >= MIN_ABOVE_RIVER_M:
            dropped.append(f"bridge {group['bridge']} km {group['km']} ({group['name']}): "
                           f"{group['above_river_m']} m above the river")
            continue
        members = parts[parts["bridge"] == group["bridge"]]
        red = RED_BRIDGE_NAME in str(group["name"]).lower()
        info = {"id": int(group["bridge"]), "name": group["name"], "km": float(group["km"]),
                "demo": bool(group["in_demo"]), "red": red, "above_river_m": float(group["above_river_m"])}
        out["bridges"].append(info)
        for deck in decks_of(members, merge_all=red):
            line = deck["line"]
            kind = deck["kind"]
            width = RED_BRIDGE["width_m"] if red else deck["width"]
            got = deck_profile(line, kind, terrain)
            if got is None:
                continue
            t, xs, ys, ground, top = got
            depth = thickness(kind, line.length, red)
            lon, lat = lonlat(xs, ys)
            h = np.round(top + offset(xs, ys), 2)
            out["decks"].append({"b": info["id"], "kind": "red" if red else kind, "w": round(width, 1),
                                 "t": round(depth, 1), "rail": RAILING_M,
                                 "line": [v for trio in zip(lon.tolist(), lat.tolist(), h.tolist()) for v in trio]})
            if red:
                for gx, gy, gtop in red_bridge_girders(line, t, xs, ys, top):
                    glon, glat = lonlat(gx, gy)
                    gh = np.round(gtop + offset(gx, gy), 2)
                    out["decks"].append({"b": info["id"], "kind": "red", "w": RED_BRIDGE["girder_width_m"],
                                         "t": RED_BRIDGE["girder_depth_m"], "rail": 0.0,
                                         "line": [v for trio in zip(glon.tolist(), glat.tolist(), gh.tolist()) for v in trio]})
                for x0, y0, z0, x1, y1, z1 in red_bridge_legs(line, t, xs, ys, ground, top):
                    (lo0, lo1), (la0, la1) = lonlat([x0, x1], [y0, y1])
                    o0, o1 = offset(np.array([x0, x1]), np.array([y0, y1]))
                    out["legs"].append({"b": info["id"], "a": [float(lo0), float(la0), round(z0 + o0, 2)],
                                        "z": [float(lo1), float(la1), round(z1 + o1, 2)],
                                        "size": RED_BRIDGE["leg_size_m"]})
                continue
            for p in piers(line, t, xs, ys, ground, top, depth, width, river):
                (plon,), (plat,) = lonlat([p["x"]], [p["y"]])
                (o,) = offset(np.array([p["x"]]), np.array([p["y"]]))
                out["piers"].append({"b": info["id"], "lon": float(plon), "lat": float(plat),
                                     "top": round(p["top"] + o, 2), "bottom": round(p["bottom"] + o, 2),
                                     "along": round(p["along"], 1), "across": round(p["across"], 1),
                                     "heading": round(p["heading"], 1)})
    out["dropped"] = dropped
    return out


def terrain_offset():
    """Metres to add to NG95 heights to sit on the twin's 3D terrain (the same as the water)."""
    try:
        from eddie_water_level import water_surface  # pylint: disable=import-outside-toplevel

        return water_surface.terrain_height_offset
    except ImportError:  # outside the twin: the terrain tiles' default
        return lambda x, y: np.zeros(np.shape(x))


# =============================================================================================
# Command line
# =============================================================================================

def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    out_dir = pathlib.Path(argv[0]) if argv else pathlib.Path("/tmp/bridges")
    out_dir.mkdir(parents=True, exist_ok=True)
    for path in (OSM_GPKG, KM_GPKG, DEM):
        if not path.is_file():
            say(f"Missing file: {path}")
            return 1
    t0 = time.time()
    terrain = Terrain(DEM)
    parts, groups, river, _ = find(terrain)
    groups.to_csv(out_dir / "bridges_alzette.csv", index=False)
    parts.drop(columns=["cross_x", "cross_y"]).to_crs(4326).to_file(out_dir / "bridge_parts.geojson", driver="GeoJSON")

    say("Building the 3D bridges ...")
    data = build(parts, groups, river, terrain, terrain_offset())
    with open(out_dir / "bridges_3d.json", "w", encoding="utf-8") as f:
        json.dump(data, f, separators=(",", ":"), ensure_ascii=False)

    demo = groups[groups["in_demo"]]
    say("")
    say("=" * 100)
    say(f"Bridges over the {RIVER}: {len(groups)} on the whole river ({len(parts)} OSM parts), "
        f"{len(demo)} between km {DEMO_KM[0]:.0f} and {DEMO_KM[1]:.0f}")
    say(f"3D: {len(data['bridges'])} bridges, {len(data['decks'])} decks, {len(data['piers'])} piers, "
        f"{len(data['legs'])} legs; not drawn: {len(data['dropped'])}")
    for line in data["dropped"]:
        say(f"  not drawn: {line}")
    say("=" * 100)
    red = [b for b in data["bridges"] if b["red"]]
    if red:
        decks = [d for d in data["decks"] if d["b"] == red[0]["id"]]
        line = decks[0]["line"]
        say(f"Red Bridge: deck from {line[2]:.1f} to {line[-1]:.1f} m (map heights), {len(decks)} deck part(s), "
            f"{sum(1 for g in data['legs'] if g['b'] == red[0]['id'])} legs, {red[0]['above_river_m']} m above the river")
        from pyproj import Transformer  # pylint: disable=import-outside-toplevel

        to_luref = Transformer.from_crs(4326, CRS, always_xy=True)
        for g in [g for g in data["legs"] if g["b"] == red[0]["id"]][::4]:
            (ax, ay), (zx, zy) = to_luref.transform(*g["a"][:2]), to_luref.transform(*g["z"][:2])
            run, drop = math.hypot(ax - zx, ay - zy), g["a"][2] - g["z"][2]
            say(f"  legs: {math.hypot(run, drop):.1f} m long, {drop:.1f} m high, {run:.1f} m across, "
                f"{math.degrees(math.atan2(drop, run)):.0f} degrees steep")
    size = (out_dir / "bridges_3d.json").stat().st_size
    say(f"Files in {out_dir}: bridges_alzette.csv, bridge_parts.geojson, bridges_3d.json ({size / 1024:.0f} KB)"
        f"  ({time.time() - t0:.0f} s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
