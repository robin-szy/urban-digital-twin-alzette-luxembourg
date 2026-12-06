# -*- coding: utf-8 -*-
"""Flask blueprint for the EDDIE water-level plugin."""

import hashlib
from datetime import datetime
from http.client import ACCEPTED, BAD_REQUEST, NOT_FOUND

import numpy as np
import pandas as pd
from flask import Blueprint, current_app, g, jsonify, request, url_for
from flask.typing import ResponseReturnValue as ResponseValue


blueprint = Blueprint(
    "eddie_water_level",
    __name__,
)


# ============================================================
# 3D WATER SURFACE
# ============================================================

WATER_SURFACE_ITEM_ID = "alzette-3d-water-surface"

# Served by the eddie_buildings plugin.
BUILDINGS_ITEM_ID = "alzette-3d-buildings"

# Place name layers (eddie_buildings.place_names), added to any init file by prefixing its path
# with names/<streets,other>/ (see terria_water_init_with_names).
PLACE_NAME_LAYERS = {"streets": "Street names", "other": "Other names (rivers, places, landmarks)"}

# Shading of steep terrain (slope_shading), added to any init file by prefixing its path with slope/.
SLOPE_SHADING_ITEM_ID = "alzette-slope-shading"

# REM view (eddie_water_level.rem), added to any init file by prefixing its path with rem/.
REM_VIEW_ITEM_ID = "alzette-rem-view"

# Map layers added to any init file by prefixing its path with layers/<kinds>/ (see
# terria_water_init_with_layers): rain, the official flood zones (zones-hq10, ...) and the water fees.
# 2026-12-02 (user request): every flood zone is dark purple (was orange / red), as transparent as
# before so the orthophoto stays visible, with a darker outline. The only place the colour is set:
# the init files style the zones with it and /map-layers/status.json gives it to the map's legends.
FLOOD_ZONE_STYLE = {"fill": "#4b1d6e", "fill-opacity": 0.35, "stroke": "#2a0d40", "stroke-width": 1.5}
FLOOD_ZONE_STYLES = {name: FLOOD_ZONE_STYLE for name in ("hq10", "hq100", "hqextreme")}
MAP_LAYER_KINDS = {"rain", "fees"} | {f"zones-{name}" for name in FLOOD_ZONE_STYLES}
# 2026-12-02 (user request): the secondary rivers and streams (eddie_buildings.secondary_rivers),
# display only; left out of the init files while their data file is missing.
SECONDARY_RIVERS_KIND = "secondary-rivers"
MAP_LAYER_KINDS.add(SECONDARY_RIVERS_KIND)
# 2026-12-05 (user request): the trees of the 3D buildings' area (eddie_buildings.trees, ACT
# LiDAR 2024 trees as 3D Tiles), display only; left out while their data file is missing.
TREES_KIND = "trees"
MAP_LAYER_KINDS.add(TREES_KIND)
# AOI change (Robin, 2026-11-25): the current reach's centerline and area, toggled in the
# panel's "Area of interest" category (layer kind -> items of (suffix, variant_key, name, style);
# variant_key None = the area the modules compute over, "tributaries" = the tributaries layer).
# 2026-12-02 (change aoi-alzette-watersheds): the centerline comes with its tributaries in baby
# blue, and the area is the watersheds (the river's own sub-catchments) instead of the 500 m
# corridor. "aoi-corridor" stays as an alias until the Terria image (water-level-control.js) is
# rebuilt with the "aoi-watersheds" checkbox.
_AOI_AREA_ITEM = ("area", None, "Area of interest (watersheds)",
                  {"stroke": "#e8a33d", "stroke-width": 2, "fill": "#e8a33d", "fill-opacity": 0.08})
AOI_MAP_LAYERS = {
    "aoi-centerline": (
        ("line", "centerline", "River centerline (area of interest)", {"stroke": "#0b63ce", "stroke-width": 3}),
        ("tributaries", "tributaries", "Tributaries (area of interest)", {"stroke": "#89cff0", "stroke-width": 2}),
    ),
    "aoi-watersheds": (_AOI_AREA_ITEM,),
    "aoi-corridor": (_AOI_AREA_ITEM,),
}
MAP_LAYER_KINDS |= set(AOI_MAP_LAYERS)

# Gauges that can be left out of the water level ("without" argument), in key order.
GAUGE_NAMES = ("pfaffenthal", "hesperange", "livange")

# Default playback speed for historical data: 10 simulated minutes per second.
HISTORY_MULTIPLIER = 600.0

# Default duration of the animation between two manual water levels.
TRANSITION_S = 4.0

# The live level leaves out a Livange reading this much older than the Pfaffenthal / Hesperange
# ones (a stalled gauge), as a replay of that time leaves out a gauge without readings that day.
LIVE_MAX_LAG = pd.Timedelta(hours=3)

# A manual level stays on the timeline this long before Terria's clock loops back.
MANUAL_HOLD_S = 24 * 3600.0

# Most intermediate water levels drawn between two manual keyframes.
MAX_TRANSITION_STEPS = 40


def _number_list(value: str) -> list:
    """Parse '120' or '120,250,180' into a list of floats."""
    return [float(part) for part in value.split(",") if part.strip()]


# Flood scenarios that may replace a gauge stage in a keyframe list (see water_surface.SCENARIOS).
SCENARIO_KEYFRAMES = ("hq10", "hq100", "hqextreme")


def _keyframe_list(value: str) -> list:
    """Parse '120,hq100,x' into [120.0, 'hq100', None]: gauge stages, flood scenario names, or x for a gauge left out."""
    parts = [part.strip().lower() for part in value.split(",") if part.strip()]
    return [part if part in SCENARIO_KEYFRAMES else None if part == "x" else float(part) for part in parts]


def _without(args) -> set:
    """Indices (in GAUGE_NAMES) of the gauges left out with without=livange,pfaffenthal."""
    names = [name.strip().lower() for name in args.get("without", "").split(",") if name.strip()]
    unknown = set(names) - set(GAUGE_NAMES)
    if unknown:
        raise ValueError(f"Unknown gauge {', '.join(sorted(unknown))}; use {', '.join(GAUGE_NAMES)}.")
    if len(set(names)) == len(GAUGE_NAMES):
        raise ValueError("At least one gauge must stay enabled.")
    return {GAUGE_NAMES.index(name) for name in names}


def _scenario_of(keyframes: list) -> str | None:
    """The largest flood scenario among the keyframes, whose extent the water may fill."""
    for name in reversed(SCENARIO_KEYFRAMES):
        if name in keyframes:
            return name
    return None


def _check_keyframes(pfaffenthal: list, hesperange: list, livange: list | None = None) -> None:
    """All gauges need the same number of keyframes, with scenarios at the same positions."""
    if not pfaffenthal or len(pfaffenthal) != len(hesperange) or (livange is not None and len(livange) != len(pfaffenthal)):
        raise ValueError("pfaffenthal_cm, hesperange_cm (and livange_cm) need the same number of values.")
    for pf, he, li in zip(pfaffenthal, hesperange, livange or pfaffenthal):
        if any(isinstance(value, str) for value in (pf, he, li)) and not pf == he == li:
            raise ValueError("A flood scenario keyframe must name the same scenario for every gauge.")


class NoWaterData(LookupError):
    """No gauge readings stored for the requested period."""


# 2026-11-30 (Lagloire): a replay is one day ("2024-10-10") or a period of whole days
# ("2024-10-10_2024-10-16", at most 31 days), wherever a replay date is passed (init file, gauge
# stages): the map panel keeps its one "replay date" and its paths work for both.
MAX_REPLAY_DAYS = 31


def _replay_span(selected: str) -> dict:
    """The days of a replay date: first, last, days (YYYY-MM-DD) and the UTC times of the readings
    (start_iso, end_iso: from the first day 00:00Z to the last day 23:59:59Z, as a day replay)."""
    parts = selected.split("_")
    if len(parts) not in (1, 2):
        raise ValueError("Use YYYY-MM-DD, or YYYY-MM-DD_YYYY-MM-DD for a period.")
    try:
        first, last = (datetime.strptime(part, "%Y-%m-%d").date() for part in (parts[0], parts[-1]))
    except ValueError as exc:
        raise ValueError("Invalid date. Use YYYY-MM-DD, or YYYY-MM-DD_YYYY-MM-DD for a period.") from exc
    count = (last - first).days + 1
    if not 1 <= count <= MAX_REPLAY_DAYS:
        raise ValueError(f"A period goes forward and has at most {MAX_REPLAY_DAYS} days.")
    days = [(pd.Timestamp(first) + pd.Timedelta(days=i)).date().isoformat() for i in range(count)]
    return {"first": days[0], "last": days[-1], "days": days, "period": count > 1,
            "start_iso": f"{days[0]}T00:00:00Z", "end_iso": f"{days[-1]}T23:59:59Z"}


def _replay_query(span: dict) -> dict:
    """The water surface's query for a replay: the day as before, or the period's start and end."""
    if span["period"]:
        return {"start": span["start_iso"], "end": span["end_iso"]}
    return {"date": span["first"]}


def water_levels(args) -> dict:
    """
    Water levels requested by the query arguments of /water-surface.czml (see its docstring).

    Shared by the water surface and the 3D buildings, so both follow the same levels.

    Returns
    -------
    dict
        times (keyframe timestamps), wse (elevations per chainage and keyframe),
        keyframe_scenarios (scenario name or None per keyframe), keyframe_levels (the
        precomputed water level shown at each keyframe, see flood_grid.level_key), stages (the
        gauge stages, or scenario name, per keyframe), scenario (the largest one, whose extent
        the water may fill), corridor_m, multiplier and hold_s.

    Raises
    ------
    ValueError
        Invalid arguments.
    NoWaterData
        No gauge readings stored for the requested day or period.
    """
    # pylint: disable=import-outside-toplevel
    from eddie_water_level import flood_grid, water_surface

    corridor_m = float(args.get("corridor_m", water_surface.DEFAULT_CORRIDOR_M))

    if "date" in args or "start" in args:
        if "date" in args:
            datetime.strptime(args["date"], "%Y-%m-%d")
            start_iso = f"{args['date']}T00:00:00Z"
            end_iso = f"{args['date']}T23:59:59Z"
        else:
            start_iso = args["start"]
            end_iso = args.get("end", start_iso)
        times, wse = water_surface.wse_history(start_iso, end_iso)
        if not times:
            raise NoWaterData(f"No gauge readings stored for {args.get('date') or f'{start_iso} - {end_iso}'}.")
        _, by_station = water_surface.gauge_stages(start_iso, end_iso)
        stages = list(zip(*(by_station[station] for station in (
            water_surface.PFAFFENTHAL_ID, water_surface.HESPERANGE_ID, water_surface.LIVANGE_ID
        ))))
        # Gauges left out (without=...) are ignored: the level is interpolated from the others.
        without = _without(args)
        stages = [tuple(None if index in without else stage for index, stage in enumerate(keyframe)) for keyframe in stages]
        return {
            "times": times, "wse": wse, "keyframe_scenarios": [None] * len(times), "scenario": None,
            "keyframe_levels": [flood_grid.level_key(*stage) for stage in stages], "stages": stages,
            "corridor_m": corridor_m, "multiplier": float(args.get("multiplier", HISTORY_MULTIPLIER)), "hold_s": 0.0,
        }

    livange_cm = None
    if "stage_cm" in args:
        pfaffenthal_cm = hesperange_cm = livange_cm = _keyframe_list(args["stage_cm"])
    elif "pfaffenthal_cm" in args and "hesperange_cm" in args:
        pfaffenthal_cm = _keyframe_list(args["pfaffenthal_cm"])
        hesperange_cm = _keyframe_list(args["hesperange_cm"])
        if "livange_cm" in args:
            livange_cm = _keyframe_list(args["livange_cm"])
    else:
        raise ValueError("Provide stage_cm, pfaffenthal_cm and hesperange_cm, date, or start and end.")
    _check_keyframes(pfaffenthal_cm, hesperange_cm, livange_cm)
    scenario = _scenario_of(pfaffenthal_cm)

    transition_s = float(args.get("transition_s", TRANSITION_S))
    # The init file gives the water and the buildings the same start, so their keyframes line up.
    now = pd.Timestamp(args["epoch"]) if "epoch" in args else pd.Timestamp.now(tz="UTC").floor("s")
    if now.tzinfo is None:
        now = now.tz_localize("UTC")
    times = [now + pd.Timedelta(seconds=i * transition_s) for i in range(len(pfaffenthal_cm))]
    chainages = water_surface.water_cells(corridor_m, scenario)["chainage_m"].unique()
    stages = list(zip(pfaffenthal_cm, hesperange_cm, livange_cm or [None] * len(pfaffenthal_cm)))
    return {
        "times": times,
        "wse": water_surface.wse_for_levels(chainages, pfaffenthal_cm, hesperange_cm, livange_cm),
        "keyframe_scenarios": [pf if isinstance(pf, str) else None for pf in pfaffenthal_cm],
        "keyframe_levels": [flood_grid.level_key(*stage) for stage in stages],
        "stages": stages,
        "scenario": scenario,
        "corridor_m": corridor_m,
        "multiplier": float(args.get("multiplier", 1.0)),
        "hold_s": MANUAL_HOLD_S,
    }


def _geoserver_url() -> str:
    """Return GeoServer's URL as the browser reaches it (GEOSERVER_HOST:GEOSERVER_PORT), as in the Terria catalog."""
    # pylint: disable=import-outside-toplevel
    from eddie.config import EnvVariable

    return f"{EnvVariable.GEOSERVER_HOST}:{EnvVariable.GEOSERVER_PORT}/geoserver"


# GeoServer layers behind the rain and water-fee map layers (workspace, layer); each is published
# only once its data exists (live rainfall, an interpolated history, a water-fee model run).
# 2026-11-28 (Lagloire): rain comes from eddie_weather's 1 km map (30 ASTA stations, true UTC),
# workspace "weather". The old module's layers were ("input_layers", "precip_live_test") and
# ("input_layers", "precipitation_interpolated_history"); they still exist.
GEOSERVER_LAYERS = {
    "rain_live": ("weather", "weather_rain_map"),
    "rain_history": ("weather", "weather_rain_map"),
    "fees": ("input_layers", "building_population_4326"),
}
_published_cache: dict = {}
PUBLISHED_CACHE_S = 60.0


def _current_reach_id() -> str:
    """The twin's current reach (eddie_aoi), for map items that must change with it."""
    try:
        from eddie_aoi.current import current_reach  # pylint: disable=import-outside-toplevel
        from eddie_aoi.db import get_engine  # pylint: disable=import-outside-toplevel

        with get_engine().connect() as conn:
            return current_reach(conn).reach_id
    except Exception:  # pylint: disable=broad-except  # no AOI module: one fixed item, as before
        return "default"


def _published(key: str, fresh: bool = False) -> bool:
    """Tell whether GeoServer serves the layer behind a map layer (checked at most once a minute, unless fresh)."""
    # pylint: disable=import-outside-toplevel
    import time

    import requests
    from eddie.config import EnvVariable
    from eddie.geoserver.geoserver_common import get_geoserver_url

    cached = _published_cache.get(key)
    if cached and not fresh and time.monotonic() - cached[1] < PUBLISHED_CACHE_S:
        return cached[0]
    workspace, layer = GEOSERVER_LAYERS[key]
    try:
        response = requests.get(
            f"{get_geoserver_url()}/layers/{workspace}:{layer}.json",
            auth=(EnvVariable.GEOSERVER_ADMIN_NAME, EnvVariable.GEOSERVER_ADMIN_PASSWORD),
            timeout=5,
        )
        published = response.status_code == 200
    except requests.RequestException:
        published = False
    _published_cache[key] = (published, time.monotonic())
    return published


def _bad_request(message: str):
    return jsonify({"status": "error", "message": message}), BAD_REQUEST


@blueprint.route(
    "/water-surface.czml",
    methods=["GET"],
)
def water_surface_czml():
    """
    Animated 3D water surface of the Alzette (km 35-50), as CZML.

    Water height input, one of
    --------------------------
    Gauge stages in cm above gauge zero (as reported by heichwaasser.lu).
    Comma-separated values are keyframes; the surface animates between them:

        ?stage_cm=120,250                         same stage at every gauge
        ?pfaffenthal_cm=120&hesperange_cm=140     one stage per gauge
        &livange_cm=90                            optional; without it the Hesperange
                                                  stage is held upstream of Hesperange
        x as a stage leaves that gauge out of the level (pfaffenthal_cm=x&...)
        ?stage_cm=120,hq100                       rise to the HQ100 flood scenario

    A keyframe "hq10", "hq100" or "hqextreme" is that scenario's level, from the official
    flood extent (water_surface.scenario_wse), and lets the water fill that extent.

    Stored gauge readings from water_level_history (filled by the gauge_collector service):

        ?date=2026-10-05
        ?start=2026-10-05T00:00:00Z&end=2026-10-06T00:00:00Z
        &without=livange                          gauges left out of the level

    Optional
    --------
    epoch         Time of the first manual keyframe, ISO 8601 (default now).
    transition_s  Seconds between manual keyframes (default 4).
    multiplier    Timeline playback speed (default 1 for manual levels,
                  600 for historical data).
    corridor_m    Half-width of the band that may hold water (default 300).
    """
    # pylint: disable=import-outside-toplevel
    from eddie_water_level import water_surface

    try:
        levels = water_levels(request.args)
        czml = water_surface.build_czml(
            levels["times"], levels["wse"], levels["corridor_m"], levels["multiplier"], levels["hold_s"], levels["scenario"]
        )
    except NoWaterData as exc:
        return jsonify({"status": "no_data", "message": str(exc)}), NOT_FOUND
    except ValueError as exc:
        return _bad_request(str(exc))
    except FileNotFoundError as exc:
        return jsonify({"status": "error", "message": str(exc)}), NOT_FOUND

    response = jsonify(czml)
    response.mimetype = "application/json"
    return response


def _frames(levels: dict) -> list:
    """
    (time, level key) at which the map switches the water. Between two manual keyframes the
    gauge stages step through the precomputed levels (flood_grid.WATER_LEVEL_STEP_CM apart), so
    the water rises or falls gradually; a replay switches at each stored reading.
    """
    # pylint: disable=import-outside-toplevel
    from eddie_water_level import flood_grid

    times, keys, stages = levels["times"], levels["keyframe_levels"], levels["stages"]
    manual = levels["hold_s"] > 0
    frames = [(times[0], keys[0])]
    for index in range(1, len(times)):
        before, after = stages[index - 1], stages[index]
        if manual and not isinstance(before[0], str) and not isinstance(after[0], str):
            steps = max(
                (abs(b - a) for a, b in zip(before, after) if a is not None and b is not None), default=0.0
            ) / flood_grid.WATER_LEVEL_STEP_CM
            count = int(min(max(np.ceil(steps), 1), MAX_TRANSITION_STEPS))
            for step in range(1, count):
                fraction = step / count
                stage = [None if a is None or b is None else a + fraction * (b - a) for a, b in zip(before, after)]
                time = times[index - 1] + fraction * (times[index] - times[index - 1])
                frames.append((time, flood_grid.level_key(*stage)))
        frames.append((times[index], keys[index]))
    # Consecutive frames on the same level are one.
    merged = [frames[0]]
    for frame in frames[1:]:
        if frame[1] != merged[-1][1]:
            merged.append(frame)
    return merged


@blueprint.route(
    "/water-surface-mesh.json",
    methods=["GET"],
)
def water_surface_mesh():
    """
    The water levels behind /water-surface.czml (the same query arguments), for the map script
    that draws the water (terriajs/water-level-control.js).

    Returns the mesh grid (flood_grid.mesh_grid), the frames (time, level) at which the water
    changes, and the url of each level's mesh (/water-surface-level/<level>.json).
    """
    # pylint: disable=import-outside-toplevel
    from eddie_water_level import flood_grid

    try:
        levels = water_levels(request.args)
        frames = _frames(levels)
        grid = flood_grid.mesh_grid()
    except NoWaterData as exc:
        return jsonify({"status": "no_data", "message": str(exc)}), NOT_FOUND
    except ValueError as exc:
        return _bad_request(str(exc))
    except FileNotFoundError as exc:
        return jsonify({"status": "error", "message": str(exc)}), NOT_FOUND

    keys = list(dict.fromkeys(flood_grid.key_text(key) for _, key in frames))
    rem_keys = {flood_grid.key_text(key) for _, key in frames if flood_grid.uses_rem(key)}
    mesh_format = flood_grid.MESH_FORMAT
    geometry_url = None
    if flood_grid.WATER_SURFACE_METHOD == "sections":
        # pylint: disable=import-outside-toplevel
        from eddie_water_level import flood_sections

        mesh_format = flood_sections.SECTION_FORMAT
        # The section mesh, the same for every level: the levels only carry heights.
        geometry_url = url_for("eddie_water_level.water_surface_sections", format=mesh_format, _external=True)
    return jsonify({
        "status": "success",
        "grid": grid,
        "geometry": geometry_url,
        "frames": [
            {"time": pd.Timestamp(time).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z", "level": flood_grid.key_text(key)}
            for time, key in frames
        ],
        "levels": {
            # The REM levels have their own format: a browser must not reuse a sections mesh of the same key.
            key: url_for("eddie_water_level.water_surface_level", key=key,
                         format=_rem_format() if key in rem_keys else mesh_format, _external=True)
            for key in keys
        },
    })


def _rem_format() -> str:
    # pylint: disable=import-outside-toplevel
    from eddie_water_level import rem

    return rem.REM_FORMAT


@blueprint.route(
    "/water-surface-level/<key>.json",
    methods=["GET"],
)
def water_surface_level(key):
    """
    The drawn water of one precomputed level (flood_grid.level_mesh): 'g120_140_90' for gauge
    stages in cm at Pfaffenthal, Hesperange and Livange ('x' for none; rounded to
    flood_grid.WATER_LEVEL_STEP_CM), or 'hq10', 'hq100', 'hqextreme'.
    """
    # pylint: disable=import-outside-toplevel
    from eddie_water_level import flood_grid

    try:
        mesh = flood_grid.level_mesh(flood_grid.parse_key(key))
    except ValueError as exc:
        return _bad_request(str(exc))
    except FileNotFoundError as exc:
        return jsonify({"status": "error", "message": str(exc)}), NOT_FOUND
    response = jsonify(mesh)
    # A level never changes while the backend runs.
    response.headers["Cache-Control"] = "public, max-age=3600"
    return response


@blueprint.route(
    "/water-surface-sections.json",
    methods=["GET"],
)
def water_surface_sections():
    """
    The mesh of the water sections (flood_sections.geometry): vertices as mesh-grid columns / rows
    (float32 pairs) and triangles (uint32), shared by every level of /water-surface-level.
    """
    # pylint: disable=import-outside-toplevel
    from eddie_water_level import flood_sections

    try:
        response = jsonify(flood_sections.geometry())
    except FileNotFoundError as exc:
        return jsonify({"status": "error", "message": str(exc)}), NOT_FOUND
    response.headers["Cache-Control"] = "public, max-age=3600"
    return response


def _water_surface_init(
    czml_query: dict | None,
    buildings: bool = False,
    is_paused: bool = False,
    scenario: str | None = None,
    water: bool = True,
):
    """
    Terria init file that shows the water surface and enables terrain depth testing.

    Terria resets the workbench to the list in each init file it loads, so the 3D buildings,
    when shown, are listed here too; otherwise every water-level change would remove them.
    The buildings get the same water levels, and are coloured by their flood status over time
    (orange: touched by the water, red: fully in it).

    Each water view gets its own item id: Terria does not reload an item already on the map when
    only its url changes, so a reused id kept showing the first level. Listing the item in the
    timeline makes Terria's clock follow it and play the animation between levels.

    The place name layers chosen with the names/<kinds>/ prefix, the steep terrain shading chosen
    with the slope/ prefix and the REM view chosen with the rem/ prefix are listed too, for the same
    reason as the buildings; their ids stay the same, so Terria keeps them loaded across water changes.
    """
    catalog, workbench, timeline = [], [], []
    map_layers = g.get("map_layers", [])

    # Rainfall, with the layers/rain/ prefix: the latest interpolated rainfall for live and manual
    # levels (provisional live observation test), the day's interpolated history for a day replay
    # (loaded by POST /load-digital-twin-date; on the timeline so it follows Terria's clock).
    # 2026-11-28 (Lagloire): both rain items show eddie_weather's 1 km map of the 30 ASTA stations
    # (IDW, the same cells as its sub-catchment values; times in true UTC). The live item is
    # described without time, so GeoServer answers with the newest station hour; the day item is
    # drawn on request (eddie_weather.blueprint.prepare_map, about a second) and described with that
    # day's hours only (Terria keeps only the first 10,000 times of a layer). To go back to the
    # old module, restore this file from its backup.
    weather_extent = {"west": 5.5, "south": 49.2, "east": 6.7, "north": 50.3}
    # 2026-11-30 (Lagloire): the rain is shown for an area kept by eddie_weather; the layers get a
    # filter, and the area in their id and name, so Terria loads them again when the area changes.
    # 2026-12-02 (Lagloire): that area is now the current AOI itself (the official watersheds along
    # the section + 500 m along the river, as the buildings), nothing upstream: each rain layer is
    # swapped for its version cut to the area ("layers"), filtered on the area's key.
    rain_area = None
    if "rain" in map_layers:
        try:
            from eddie_weather.blueprint import rain_area as weather_rain_area  # pylint: disable=import-outside-toplevel

            rain_area = weather_rain_area()
        except Exception:  # pylint: disable=broad-except  # eddie_weather missing: the whole basin
            current_app.logger.exception("eddie_weather could not tell the rain area")

    def area_item(item: dict) -> dict:
        if rain_area and rain_area.get("cql"):
            item["layers"] = (rain_area.get("layers") or {}).get(item["layers"], item["layers"])
            item["id"] = f"{item['id']}-{rain_area['key']}"
            item["name"] = f"{item['name']} – {rain_area['label']}"
            item["parameters"] = {"CQL_FILTER": rain_area["cql"]}
            item["getFeatureInfoParameters"] = {"CQL_FILTER": rain_area["cql"]}
        return item
    if "rain" in map_layers and czml_query is not None and "pfaffenthal_cm" in czml_query and _published("rain_live"):
        rainfall_id = "alzette-latest-rainfall"

        live_item = area_item({
            "id": rainfall_id,
            "type": "wms",
            "name": "Latest rainfall (30 ASTA stations)",
            "url": f"{_geoserver_url()}/weather/wms",
            "layers": "weather_rain_map",
            "styles": "eddie_weather_rain_map",
            "getCapabilitiesUrl": url_for("eddie_weather.wms_latest_capabilities", _external=True),
            "show": True,
            "opacity": 0.65,
            "rectangle": weather_extent,
        })
        catalog.append(live_item)

        workbench.append(live_item["id"])
    # 2026-11-30 (Lagloire): the rain of a replayed day or period (up to 31 days). The 1 km map
    # where the stations measured (their last 366 days); for days older than that, the twin's rain
    # per sub-catchment (ERA5, weather_rain_areas), named "model" so nobody takes it for a
    # measurement. The first rain item is pinned to the replay and drives the clock, as before.
    replay_span = None
    if czml_query is not None and "date" in czml_query:
        replay_span = _replay_span(czml_query["date"])
    elif czml_query is not None and "start" in czml_query:
        replay_span = _replay_span(f"{czml_query['start'][:10]}_{czml_query['end'][:10]}")
    if "rain" in map_layers and replay_span is not None and _published("rain_history", fresh="rain_version" in g):
        try:
            from eddie_weather.blueprint import prepare_rain_period  # pylint: disable=import-outside-toplevel

            rain = prepare_rain_period(replay_span["days"])
        except Exception:  # pylint: disable=broad-except  # eddie_weather missing: no rain layer
            current_app.logger.exception("eddie_weather could not prepare the rain of %s", replay_span["days"])
            rain = {"station_days": [], "model_days": []}
        first, last = replay_span["first"], replay_span["last"]
        start_iso = f"{first}T00:00:00Z"
        end_iso = f"{(pd.Timestamp(last) + pd.Timedelta(days=1)).date().isoformat()}T00:00:00Z"
        label = first if not replay_span["period"] else f"{first} to {last}"
        key = first if not replay_span["period"] else f"{first}-{last}"
        version = g.get("rain_version", "0")
        rain_items = []
        if rain["station_days"]:
            # Own id per replay (and per refresh): Terria keeps the time steps of an item it already loaded.
            rain_items.append({
                "id": f"alzette-rainfall-day-{key}-{version}-w",
                "name": f"Rainfall {label} (30 ASTA stations)",
                "layers": "weather_rain_map",
                "styles": "eddie_weather_rain_map",
            })
        if rain["model_days"]:
            # 2026-12-03 (Lagloire): days still to come are the forecast (DWD ICON via
            # Open-Meteo), named so; past days without stations stay the model rain (ERA5).
            forecast = set(rain.get("forecast_days") or [])
            if forecast and forecast >= set(rain["model_days"]):
                kind, what = "forecast", "forecast DWD ICON, per sub-catchment, not measured"
            elif forecast:
                kind, what = "model", "model ERA5 and forecast DWD ICON, per sub-catchment, not measured"
            else:
                kind, what = "model", "model ERA5, per sub-catchment, not measured"
            rain_items.append({
                "id": f"alzette-rainfall-{kind}-{key}-{version}-w",
                "name": f"Rainfall {label} ({what})",
                "layers": "weather_rain_areas",
                "styles": "eddie_weather_rain_areas",
            })
        for index, item in enumerate(rain_items):
            item.update({
                "type": "wms",
                "url": f"{_geoserver_url()}/weather/wms?v={version}",
                "getCapabilitiesUrl": url_for("eddie_weather.wms_period_capabilities", start=start_iso, end=end_iso,
                                              _external=True),
                "fromContinuous": "nearest",
                "opacity": 0.65,
                "rectangle": weather_extent,
            })
            area_item(item)
            if index == 0:
                # Pinned to the replay (Robin, 2026-11-26): this item drives the clock.
                item.update({"startTime": start_iso, "stopTime": f"{last}T23:59:59Z", "currentTime": start_iso,
                             "initialTimeSource": "start"})
                timeline.append(item["id"])
            catalog.append(item)
            workbench.append(item["id"])
    for kind in map_layers:
        if kind.startswith("zones-") and kind[len("zones-"):] in FLOOD_ZONE_STYLES:
            scenario_name = kind[len("zones-"):]
            # AOI change (Robin, 2026-11-25): the zone is cut to the CURRENT reach (see
            # flood_zone_geojson); id and URL name the reach so Terria fetches it again after
            # a reach switch instead of keeping the old reach's zone.
            reach = _current_reach_id()
            zone_id = f"alzette-flood-zone-{scenario_name}-{reach}"
            catalog.append({
                "id": zone_id,
                "type": "geojson",
                "name": f"Flood zone {scenario_name.upper()} (official hazard map)",
                "url": url_for("eddie_water_level.flood_zone_geojson", scenario=scenario_name, aoi=reach,
                               _external=True),
                "clampToGround": True,
                "style": dict(FLOOD_ZONE_STYLES[scenario_name]),
            })
            workbench.append(zone_id)
    if SECONDARY_RIVERS_KIND in map_layers and _secondary_rivers_available():
        # Cut to the current reach, like the buildings: id and URL name it so a reach switch reloads it.
        reach = _current_reach_id()
        rivers_id = f"alzette-secondary-rivers-{reach}"
        catalog.append({
            "id": rivers_id,
            "type": "czml",
            "name": "Secondary rivers and streams (AGE, data.public.lu)",
            "url": url_for("eddie_buildings.secondary_rivers_czml", aoi=reach, _external=True),
        })
        workbench.append(rivers_id)
    if TREES_KIND in map_layers and _trees_available():
        # The current reach's trees; the tileset URL names the reach and the data's version.
        trees_url = _trees_tileset_url()
        if trees_url:
            trees_scope = getattr(g, "trees_scope", "aoi")
            trees_id = f"alzette-trees-{trees_scope}-{_current_reach_id()}"
            catalog.append({
                "id": trees_id,
                "type": "3d-tiles",
                "name": "Trees (LiDAR 2024, ACT, data.public.lu)" +
                        (", all around the area of interest" if trees_scope == "all" else ""),
                "url": trees_url,
                "shadows": "NONE",
                "description": "Trees detected in the LiDAR 2024 survey (ACT, CC0), in the same area as the "
                               "3D buildings: height and crown width measured, type classified automatically.",
            })
            workbench.append(trees_id)
    shown_aoi = set()
    for kind, items in AOI_MAP_LAYERS.items():
        if kind not in map_layers:
            continue
        # AOI change: always the CURRENT reach; id and URL name it, so a reach switch
        # (which reloads the init) draws the new reach's line / area.
        reach = _current_reach_id()
        for suffix, variant_key, layer_name, style in items:
            if suffix in shown_aoi:  # "aoi-corridor" and "aoi-watersheds" both asked for
                continue
            shown_aoi.add(suffix)
            layer_id = f"alzette-aoi-{suffix}-{reach}"
            if variant_key == "tributaries":
                url = url_for("eddie_aoi.reach_tributaries_geojson", reach_id=reach, _external=True)
            else:
                if variant_key is None:
                    from eddie_aoi.publish import shown_area_key  # pylint: disable=import-outside-toplevel
                    variant_key = shown_area_key()
                url = url_for("eddie_aoi.reach_variants_geojson", reach_id=reach, variant_key=variant_key,
                              _external=True)
            catalog.append({
                "id": layer_id,
                "type": "geojson",
                "name": layer_name,
                "url": url,
                "clampToGround": True,
                "style": style,
            })
            workbench.append(layer_id)
    # 2026-12-02 (user request): the water-fee result is no longer a separate WMS item. It drew
    # the same footprints as a flat raster *under* the 3D buildings, so the tick looked like it
    # did nothing; the tick now colours the buildings themselves (see the buildings item above).
    # The GeoServer layer and its gradient style stay published for Input Layers and the panel.

    query_id = ""
    if czml_query is not None and water:
        query = "&".join(f"{key}={value}" for key, value in sorted(czml_query.items()))
        query_id = hashlib.md5(query.encode()).hexdigest()[:10]
        item_id = f"{WATER_SURFACE_ITEM_ID}-{query_id}"
        catalog.append({
            "id": item_id,
            "type": "czml",
            "name": "Alzette 3D water surface",
            "url": url_for("eddie_water_level.water_surface_czml", _external=True, **czml_query),
            "isPaused": is_paused,
        })
        workbench.append(item_id)
        timeline.append(item_id)
    if buildings:
        # Own id per water view, for the same reason as the water item above.
        buildings_id = f"{BUILDINGS_ITEM_ID}-{query_id}" if query_id else BUILDINGS_ITEM_ID
        # AOI change (Robin, 2026-11-25): the buildings are those of the CURRENT reach
        # (eddie_buildings.buildings_3d). Terria caches a CZML item by id and URL, so both
        # name the reach; otherwise a reach switch would keep showing the old reach's buildings.
        reach = _current_reach_id()
        buildings_id = f"{buildings_id}-{reach}"
        # Without gauge readings (a rain-only replay) the buildings are shown uncoloured.
        url_query = {**(czml_query if water and czml_query else {}), "aoi": reach}  # the buildings endpoint ignores "aoi"
        name = "Alzette 3D buildings"
        if czml_query is not None and water:
            name += " (orange: touched by water, red: footprint fully covered)"
        if "fees" in map_layers:
            # 2026-12-02 (user request): the "Water fees (model result)" tick colours the 3D
            # buildings themselves - green for the cheapest fee, red for the dearest - the way
            # the flood status colours them orange/red. A new result gets a new id and URL, so
            # Terria does not keep the previous colouring.
            fee_version = g.get("fees_version") or reach
            url_query["fees"] = fee_version
            name += " (fees: green = cheapest, red = dearest)"
            buildings_id = f"{buildings_id}-fees-{fee_version}"
        catalog.append({
            "id": buildings_id,
            "type": "czml",
            "name": name if scenario is None else f"{name}, {scenario.upper()}",
            "url": url_for("eddie_buildings.buildings_3d_czml", _external=True, **url_query),  # AOI change
        })
        workbench.append(buildings_id)
    for kind in g.get("place_names", []):
        if kind in PLACE_NAME_LAYERS:
            catalog.append({
                "id": f"alzette-place-names-{kind}",
                "type": "czml",
                "name": PLACE_NAME_LAYERS[kind],
                "url": url_for("eddie_buildings.place_names_czml", kind=kind, _external=True),
            })
            workbench.append(f"alzette-place-names-{kind}")
    if g.get("rem_view"):
        # pylint: disable=import-outside-toplevel
        from eddie_water_level import rem

        # The default contour interval; the map's Terrain panel replaces it with the one chosen there.
        tile = url_for(
            "eddie_water_level.rem_view_tile", interval=f"{rem.DEFAULT_CONTOUR_M:g}", z=0, x=0, y=0, _external=True
        )
        west, south, east, north = rem.bounds_wgs84()
        catalog.append({
            "id": REM_VIEW_ITEM_ID,
            "type": "open-street-map",
            "name": "REM view (height above the river, contours)",
            "url": tile[: -len("0/0/0.png")],
            "fileExtension": "png",
            "subdomains": [],
            "rectangle": {"west": west, "south": south, "east": east, "north": north},
            "maximumLevel": 20,
            "opacity": 0.7,
        })
        # Above the slope shading, under the other layers.
        workbench.append(REM_VIEW_ITEM_ID)
    if g.get("slope_shading"):
        # pylint: disable=import-outside-toplevel
        from eddie_water_level import slope_shading

        # The default style; the map's Terrain panel replaces it with the one chosen there.
        tile = url_for(
            "eddie_water_level.slope_shading_style_tile", style=slope_shading.default_style(), z=0, x=0, y=0, _external=True
        )
        west, south, east, north = slope_shading.bounds_wgs84()
        catalog.append({
            "id": SLOPE_SHADING_ITEM_ID,
            # This Terria has no url-template layer; its OpenStreetMap layer loads <url>{z}/{x}/{y}.png.
            "type": "open-street-map",
            "name": "Steep terrain (slope shading)",
            "url": tile[: -len("0/0/0.png")],
            "fileExtension": "png",
            "subdomains": [],
            "rectangle": {"west": west, "south": south, "east": east, "north": north},
            "maximumLevel": 20,
            "opacity": 1.0,
        })
        # Last: drawn right above the base map, under the other layers.
        workbench.append(SLOPE_SHADING_ITEM_ID)

    return jsonify({
        "catalog": catalog,
        "workbench": workbench,
        "timeline": timeline,
        "settings": {
            # Without this, Cesium draws the water over hills instead of hiding it below the terrain.
            "depthTestAgainstTerrainEnabled": True,
        },
    })


@blueprint.route(
    "/terria-water-init/level/<pfaffenthal_cm>/<hesperange_cm>.json",
    methods=["GET"],
    defaults={"buildings": False, "livange_cm": None},
)
@blueprint.route(
    "/terria-water-init/buildings/level/<pfaffenthal_cm>/<hesperange_cm>.json",
    methods=["GET"],
    defaults={"buildings": True, "livange_cm": None},
)
@blueprint.route(
    "/terria-water-init/level/<pfaffenthal_cm>/<hesperange_cm>/<livange_cm>.json",
    methods=["GET"],
    defaults={"buildings": False},
)
@blueprint.route(
    "/terria-water-init/buildings/level/<pfaffenthal_cm>/<hesperange_cm>/<livange_cm>.json",
    methods=["GET"],
    defaults={"buildings": True},
)
def terria_water_init_level(pfaffenthal_cm, hesperange_cm, livange_cm, buildings):
    """
    Terria init file for a manual water level, loaded through the map URL hash.

    Example: /terria-water-init/level/120,250/140,270.json
    animates from (120 cm, 140 cm) to (250 cm, 270 cm) at (Pfaffenthal, Hesperange).
    A third segment gives Livange: /terria-water-init/level/120,250/140,270/90,200.json
    With /terria-water-init/buildings/level/... the 3D buildings are shown as well.
    /terria-water-init/level/120,hq100/140,hq100.json rises to the HQ100 flood scenario.
    """
    try:
        keyframes = _keyframe_list(pfaffenthal_cm)
        _check_keyframes(
            keyframes, _keyframe_list(hesperange_cm), None if livange_cm is None else _keyframe_list(livange_cm)
        )
    except ValueError:
        return _bad_request(
            "Use comma-separated numbers (x for a gauge left out) or hq10/hq100/hqextreme, "
            "the same count and scenarios for every gauge."
        )

    query = {"pfaffenthal_cm": pfaffenthal_cm, "hesperange_cm": hesperange_cm}
    if livange_cm is not None:
        query["livange_cm"] = livange_cm
    if buildings:
        # One start time for the water and the buildings, so the colours change with the water.
        query["epoch"] = pd.Timestamp.now(tz="UTC").floor("s").strftime("%Y-%m-%dT%H:%M:%SZ")
    last = keyframes[-1]
    return _water_surface_init(query, buildings, scenario=last if isinstance(last, str) else None)


@blueprint.route(
    "/terria-water-init/date/<selected_date>.json",
    methods=["GET"],
    defaults={"buildings": False, "without": None},
)
@blueprint.route(
    "/terria-water-init/buildings/date/<selected_date>.json",
    methods=["GET"],
    defaults={"buildings": True, "without": None},
)
@blueprint.route(
    "/terria-water-init/date/<selected_date>/without/<without>.json",
    methods=["GET"],
    defaults={"buildings": False},
)
@blueprint.route(
    "/terria-water-init/buildings/date/<selected_date>/without/<without>.json",
    methods=["GET"],
    defaults={"buildings": True},
)
def terria_water_init_date(selected_date, buildings, without):
    """
    Terria init file that replays one day of stored gauge readings, or a period of whole days.

    Example: /terria-water-init/date/2026-10-05.json
    A period (2026-11-30, Lagloire): /terria-water-init/date/2024-10-10_2024-10-16.json (at most 31 days).
    With /terria-water-init/buildings/date/... the 3D buildings are shown as well.
    /terria-water-init/date/2026-10-05/without/livange.json leaves gauges out of the level.
    Without gauge readings, the replay shows the rain only (eddie_weather: the stations' 1 km map,
    or the model rain per sub-catchment for older days); 404 when there is neither, so the map is
    not sent to a replay that cannot load.
    """
    # pylint: disable=import-outside-toplevel
    from eddie_water_level import water_surface

    try:
        span = _replay_span(selected_date)
    except ValueError as exc:
        return _bad_request(str(exc))
    query = _replay_query(span)
    if without:
        try:
            _without({"without": without})
        except ValueError as exc:
            return _bad_request(str(exc))
        query["without"] = without

    times, _ = water_surface.gauge_stages(span["start_iso"], span["end_iso"])
    if not times:
        rain = {}
        try:
            from eddie_weather.blueprint import prepare_rain_period

            rain = prepare_rain_period(span["days"])
            has_rain = bool(rain["station_days"] or rain["model_days"])
        except Exception:  # pylint: disable=broad-except  # eddie_weather missing: no rain either
            current_app.logger.exception("eddie_weather could not prepare the rain of %s", selected_date)
            has_rain = False
        what = span["first"] if not span["period"] else f"{span['first']} to {span['last']}"
        if not has_rain:
            message = f"No gauge readings and no rain stored for {what}."
            # 2026-12-03 (Lagloire): a day past the stored forecast says how far it reaches.
            until = rain.get("forecast_until")
            if until and span["first"] >= until[:10]:
                message = f"No forecast for {what}: the forecast reaches {until[:16].replace('T', ' ')} UTC."
            return jsonify({"status": "no_data", "message": message}), NOT_FOUND
        return _water_surface_init(query, buildings, water=False)

    return _water_surface_init(query, buildings)


@blueprint.route(
    "/terria-water-init/buildings.json",
    methods=["GET"],
)
def terria_water_init_buildings_only():
    """Terria init file that shows only the 3D buildings, before any water level is chosen."""
    return _water_surface_init(None, buildings=True)


@blueprint.route(
    "/terria-water-init/names.json",
    methods=["GET"],
)
def terria_water_init_names_only():
    """Terria init file that shows only the place names (with the names/<kinds>/ prefix), before any water level."""
    return _water_surface_init(None)


@blueprint.route(
    "/terria-water-init/names/<kinds>/<path:rest>",
    methods=["GET"],
)
def terria_water_init_with_names(kinds, rest):
    """
    Any Terria init file above, with the place name layers added.

    Example: /terria-water-init/names/streets,other/buildings/level/120/140/90.json is
    /terria-water-init/buildings/level/120/140/90.json plus the street and other names.
    Terria loads a URL in its hash only when it ends in .json, so the choice is in the path.
    """
    g.place_names = [kind for kind in kinds.split(",") if kind in PLACE_NAME_LAYERS]
    endpoint, args = current_app.url_map.bind_to_environ(request.environ).match(f"/terria-water-init/{rest}", method="GET")
    return current_app.view_functions[endpoint](**args)


@blueprint.route(
    "/terria-water-init/slope/<path:rest>",
    methods=["GET"],
)
def terria_water_init_with_slope(rest):
    """
    Any Terria init file above (also with names/<kinds>/), with the steep terrain shading added.

    Example: /terria-water-init/slope/names/streets/level/120/140/90.json
    """
    g.slope_shading = True
    endpoint, args = current_app.url_map.bind_to_environ(request.environ).match(f"/terria-water-init/{rest}", method="GET")
    return current_app.view_functions[endpoint](**args)


@blueprint.route(
    "/terria-water-init/rem/<path:rest>",
    methods=["GET"],
)
def terria_water_init_with_rem(rest):
    """
    Any Terria init file above (also with slope/ or names/<kinds>/), with the REM view added.

    Example: /terria-water-init/rem/slope/level/120/140/90.json
    """
    g.rem_view = True
    endpoint, args = current_app.url_map.bind_to_environ(request.environ).match(f"/terria-water-init/{rest}", method="GET")
    return current_app.view_functions[endpoint](**args)


@blueprint.route(
    "/terria-water-init/layers/<kinds>/<path:rest>",
    methods=["GET"],
)
def terria_water_init_with_layers(kinds: str, rest: str) -> ResponseValue:
    """
    Any Terria init file above (also with the other prefixes), with map layers added: rain,
    zones-hq10 / zones-hq100 / zones-hqextreme (official flood zones), fees (water-fee model) and
    secondary-rivers (secondary rivers and streams, display only) and trees (the trees of the area of
    interest, display only; "trees.all": all the trees in the rectangle around it).

    Example: /terria-water-init/layers/rain,zones-hq100/level/120/140/90.json
    "rain.<n>" is rain with a refresh number: a day replay's rainfall is loaded again under a new id
    once its interpolation has been computed.
    """
    g.map_layers = []
    for kind in kinds.split(","):
        name, _, version = kind.partition(".")
        if name in MAP_LAYER_KINDS:
            g.map_layers.append(name)
            if name == "rain" and version.isdigit():
                g.rain_version = version
            if name == "fees" and version.isalnum():  # AOI change: see _fees_version
                g.fees_version = version
            if name == TREES_KIND and version == "all":  # "trees.all": the AOI button "ignore the AOI"
                g.trees_scope = "all"
    adapter = current_app.url_map.bind_to_environ(request.environ)
    endpoint, args = adapter.match(f"/terria-water-init/{rest}", method="GET")
    return current_app.view_functions[endpoint](**args)


@blueprint.route(
    "/map-layers/status.json",
    methods=["GET"],
)
def map_layers_status() -> ResponseValue:
    """
    Tell which data-dependent map layers GeoServer serves now: rain_live (latest rainfall), rain_history
    (interpolated rainfall of past days) and fees (the water-fee model's result). A map layer whose
    data is missing is left out of the init files, so the map can say why instead of failing to load.
    """
    return jsonify({"status": "success", **{key: _published(key) for key in GEOSERVER_LAYERS},
                    "fees_version": _fees_version(),
                    # AOI change: the map moves its AOI layers to this reach (water-level-control.js).
                    "aoi_reach": _current_reach_id(),
                    # 2026-12-02: whether the secondary rivers' data file is there, and the flood
                    # zones' style (the map's legends take the colour from here).
                    "secondary_rivers": _secondary_rivers_available(),
                    # 2026-12-05: whether the trees' data file is there.
                    "trees": _trees_available(),
                    "flood_zone_style": FLOOD_ZONE_STYLE})


def _secondary_rivers_available() -> bool:
    """True when the secondary rivers' data file is there (eddie_buildings installed)."""
    try:
        from eddie_buildings import secondary_rivers  # pylint: disable=import-outside-toplevel
    except ImportError:
        return False
    return secondary_rivers.available()


def _trees_available() -> bool:
    """True when the trees' data file is there (eddie_buildings installed)."""
    try:
        from eddie_buildings import trees  # pylint: disable=import-outside-toplevel
    except ImportError:
        return False
    return trees.available()


def _trees_tileset_url() -> str | None:
    """URL of the current reach's trees tileset (built in the background the first time)."""
    try:
        from eddie_buildings import trees  # pylint: disable=import-outside-toplevel

        scope = getattr(g, "trees_scope", "aoi")
        reach, version = trees.current(scope)
        trees.prepare(reach, scope)
    except Exception:  # pylint: disable=broad-except  # no reach or no data: no layer
        current_app.logger.exception("Trees layer unavailable")
        return None
    return url_for("eddie_buildings.trees_tileset", reach=str(reach), scope=scope, version=version, _external=True)


def _fees_version() -> str | None:
    """AOI change (2026-11-20): identifies the water-fee result the map shows now.

    Changes when the current reach changes or the model writes a new result for it, so the map
    can notice (it polls this route) and load the layer again under a new id and URL.
    """
    try:
        import hashlib  # pylint: disable=import-outside-toplevel

        import sqlalchemy as sa  # pylint: disable=import-outside-toplevel
        from eddie.digitaltwin import setup_environment  # pylint: disable=import-outside-toplevel

        with setup_environment.get_database().connect() as conn:
            # 2026-12-02 (user request): the fee columns' timestamp is part of the version too.
            # It was the population run's `computed_utc` only, so re-running the water-fee
            # model alone left the version - and with it the item id, hence Terria's WMS tile
            # cache - unchanged: the map kept the old tiles (and the old colouring) until a
            # hard reload. The extra column is absent until the fee task has run once.
            has_fees = conn.execute(sa.text(
                "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
                "WHERE table_name = 'building_population' AND column_name = 'water_fees_computed_utc')"
            )).scalar()
            extra = ", MAX(water_fees_computed_utc)" if has_fees else ""
            row = conn.execute(sa.text(
                f"SELECT MAX(reach_id), MAX(computed_utc){extra} FROM building_population_4326")).one()
        return hashlib.md5("|".join(str(value) for value in row).encode()).hexdigest()[:10]
    except Exception:  # pylint: disable=broad-except  # not computed yet
        return None


@blueprint.route(
    "/flood-zones/<scenario>.geojson",
    methods=["GET"],
)
def flood_zone_geojson(scenario: str) -> ResponseValue:
    """
    Serve the official flood zone of a scenario (hq10, hq100, hqextreme) around the reach, as GeoJSON
    in WGS84, simplified to 1 m: the map's flood zone layers.
    """
    # pylint: disable=import-outside-toplevel
    import geopandas as gpd

    from eddie_water_level import water_surface

    try:
        extent = water_surface.flood_extent(scenario)
    except ValueError as exc:
        return _bad_request(str(exc))
    except FileNotFoundError as exc:
        return jsonify({"status": "error", "message": str(exc)}), NOT_FOUND
    # AOI change (Robin, 2026-11-25): only the part inside the current reach's area (binding
    # "flood_zones" in eddie_aoi.resolver: the 500 m corridor, like the buildings and results).
    # The reach is the one named by ?aoi= (the map's URL), else the current one.
    try:
        # pylint: disable=import-outside-toplevel
        from eddie_aoi.db import get_engine
        from eddie_base_data.query import resolve_aoi

        with get_engine().connect() as conn:
            reach = request.args.get("aoi", "")
            if not reach.replace("_", "").isalnum():  # only reach ids like alzette_037000_039000
                reach = _current_reach_id()
            try:
                area = resolve_aoi(conn, "flood_zones", reach).geometry
            except Exception:  # pylint: disable=broad-except  # not a built reach: the current one
                area = resolve_aoi(conn, "flood_zones", _current_reach_id()).geometry
            extent = extent.intersection(area)
    except ImportError:
        pass  # no AOI module: the whole zone, as before
    zone = gpd.GeoSeries([extent.simplify(1.0)], crs=2169).to_crs(4326)
    response = current_app.response_class(zone.to_json(), mimetype="application/geo+json")
    response.headers["Cache-Control"] = "public, max-age=86400"
    return response


@blueprint.route(
    "/rem-view/<interval>/<int:z>/<int:x>/<int:y>.png",
    methods=["GET"],
)
def rem_view_tile(interval, z, x, y):
    """
    The REM view (eddie_water_level.rem) as web map tiles (XYZ, EPSG:3857): height above the river
    surface as colour, with contour lines every <interval> m (1, 2, 5 or 10), precomputed once.
    """
    # pylint: disable=import-outside-toplevel
    from eddie_water_level import rem

    try:
        png = rem.tile_png(rem.parse_interval(interval), z, x, y)
    except ValueError as exc:
        return _bad_request(str(exc))
    except FileNotFoundError as exc:
        return jsonify({"status": "error", "message": str(exc)}), NOT_FOUND
    response = current_app.response_class(png, mimetype="image/png")
    response.headers["Cache-Control"] = "public, max-age=86400"
    return response


@blueprint.route(
    "/slope-shading/<int:z>/<int:x>/<int:y>.png",
    methods=["GET"],
)
def slope_shading_tile(z, x, y):
    """
    Shading of steep terrain from the LiDAR DEM (eddie_water_level.slope_shading), as web map tiles
    (XYZ, EPSG:3857), in the default style: transparent below 35°, full dark brown from 60°.
    """
    # pylint: disable=import-outside-toplevel
    from eddie_water_level import slope_shading

    try:
        png = slope_shading.tile_png(z, x, y)
    except FileNotFoundError as exc:
        return jsonify({"status": "error", "message": str(exc)}), NOT_FOUND
    response = current_app.response_class(png, mimetype="image/png")
    response.headers["Cache-Control"] = "public, max-age=86400"
    return response


@blueprint.route(
    "/slope-shading/<style>/<int:z>/<int:x>/<int:y>.png",
    methods=["GET"],
)
def slope_shading_style_tile(style, z, x, y):
    """
    The slope shading tiles in a style: start angle, full-colour angle and colour, e.g.
    /slope-shading/35-60-5a3a1e/{z}/{x}/{y}.png (see slope_shading.parse_style).
    """
    # pylint: disable=import-outside-toplevel
    from eddie_water_level import slope_shading

    try:
        png = slope_shading.tile_png(z, x, y, style)
    except ValueError as exc:
        return _bad_request(str(exc))
    except FileNotFoundError as exc:
        return jsonify({"status": "error", "message": str(exc)}), NOT_FOUND
    response = current_app.response_class(png, mimetype="image/png")
    response.headers["Cache-Control"] = "public, max-age=86400"
    return response


@blueprint.route(
    "/water-level/gauges.json",
    methods=["GET"],
)
def water_level_gauges():
    """
    Where the three gauges are, for the map to fly to them: name, river km, longitude / latitude
    on the river, the downstream direction there (degrees clockwise from north) and the height of
    the water at gauge zero as drawn on the 3D terrain (ellipsoid metres).
    """
    # pylint: disable=import-outside-toplevel
    from eddie_water_level import water_surface

    try:
        return jsonify({"status": "success", "gauges": water_surface.gauge_positions()})
    except FileNotFoundError as exc:
        return jsonify({"status": "error", "message": str(exc)}), NOT_FOUND


@blueprint.route(
    "/water-level/day/<selected_date>.json",
    methods=["GET"],
)
def water_level_day(selected_date):
    """
    The gauge stages behind a day replay, so the map panel can show them as the replay plays.

    Returns times (ISO 8601, UTC) and pfaffenthal_cm / hesperange_cm / livange_cm, one value
    per time (gaps interpolated in time; null throughout for a gauge without readings that day).
    404 when no reading is stored for that day.
    """
    # pylint: disable=import-outside-toplevel
    from eddie_water_level import water_surface
    from eddie_water_level.tasks import HESPERANGE_ID, PFAFFENTHAL_ID

    try:
        span = _replay_span(selected_date)  # a day, or a period (2026-11-30, Lagloire)
    except ValueError as exc:
        return _bad_request(str(exc))

    times, stages = water_surface.gauge_stages(span["start_iso"], span["end_iso"])
    if not times:
        what = span["first"] if not span["period"] else f"{span['first']} to {span['last']}"
        return jsonify({"status": "no_data", "message": f"No gauge readings stored for {what}."}), NOT_FOUND

    def rounded(values):
        return [None if value is None else round(value, 1) for value in values]

    return jsonify({
        "status": "success",
        "times": [time.strftime("%Y-%m-%dT%H:%M:%SZ") for time in times],
        "pfaffenthal_cm": rounded(stages[PFAFFENTHAL_ID]),
        "hesperange_cm": rounded(stages[HESPERANGE_ID]),
        "livange_cm": rounded(stages[water_surface.LIVANGE_ID]),
    })


@blueprint.route(
    "/water-level/load-period",
    methods=["POST"],
)
def water_level_load_period():
    """
    Load the gauge readings of a replay from heichwaasser.lu (tasks.load_water_level_period) in
    the background, for days the gauge collector did not record (2026-11-30, Lagloire).

    JSON: {"date": "2024-10-10"} or {"date": "2024-10-10_2024-10-16"} (at most 31 days).
    Follow the returned task_id on GET /digital-twin-task-status/<task_id>; the task's result
    says "no_data" when the service has no reading for those days.
    """
    # pylint: disable=import-outside-toplevel
    from eddie_water_level.tasks import load_water_level_period

    payload = request.get_json(silent=True) or {}
    try:
        span = _replay_span(str(payload.get("date", "")))
    except ValueError as exc:
        return _bad_request(str(exc))
    task = load_water_level_period.delay(span["start_iso"], span["end_iso"])
    return jsonify({"status": "processing", "task_id": task.id, "start": span["start_iso"],
                    "end": span["end_iso"]}), ACCEPTED


@blueprint.route(
    "/water-level/latest",
    methods=["GET"],
)
def water_level_latest():
    """
    Latest stored gauge readings, the twin's default (real-time) water level.

    Returns the latest reading of every gauge in water_level_history (filled by the
    gauge_collector service), and pfaffenthal_cm / hesperange_cm / livange_cm, the gauges the
    3D water surface is interpolated from (livange_cm is null without a Livange reading, or with
    one more than LIVE_MAX_LAG older than the other two).
    404 when nothing is stored yet.
    """
    # pylint: disable=import-outside-toplevel
    from eddie_water_level import water_surface
    from eddie_water_level.tasks import HESPERANGE_ID, PFAFFENTHAL_ID

    stations = water_surface.latest_gauge_levels()
    by_id = {station["station_id"]: station for station in stations}
    if PFAFFENTHAL_ID not in by_id or HESPERANGE_ID not in by_id:
        return jsonify({
            "status": "no_data",
            "message": "No Pfaffenthal and Hesperange readings stored yet. Run the gauge_collector service.",
            "stations": stations,
        }), NOT_FOUND

    # The older of the two readings: the level shown is at least this recent.
    reading_time = min(by_id[PFAFFENTHAL_ID]["datetime"], by_id[HESPERANGE_ID]["datetime"])
    livange = by_id.get(water_surface.LIVANGE_ID)
    if livange and pd.Timestamp(livange["datetime"]) < pd.Timestamp(reading_time) - LIVE_MAX_LAG:
        livange = None
    return jsonify({
        "status": "success",
        "pfaffenthal_cm": by_id[PFAFFENTHAL_ID]["water_level_cm"],
        "hesperange_cm": by_id[HESPERANGE_ID]["water_level_cm"],
        "livange_cm": livange["water_level_cm"] if livange else None,
        "datetime": reading_time,
        "stations": stations,
    })
