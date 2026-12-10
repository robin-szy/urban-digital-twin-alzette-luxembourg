"""Data API of the weather module, for the map (weather-control.js) and the other modules.

GET  /weather/places                 sub-catchments and gauge catchments (GeoJSON)
GET  /weather/series                 values of places between two times, level chosen to fit
GET  /weather/at                     one value per place at one time (to colour the map)
GET  /weather/aoi                    the watersheds of the reach chosen in the AOI module, and their rain
GET  /weather/stations               the measuring stations and their latest values
GET  /weather/quality                model rain against measured rain, per sub-catchment
GET  /weather/status                 what is stored, the backfill log, the model scores
POST /weather/map/day                draw the map of measured rain of a day ({"date": "YYYY-MM-DD"}, Luxembourg day)
GET  /weather/rain-area.json         where the rain is shown: the current area of interest (Robin's AOI)
GET  /weather/climate.json           the climate around 2050: change of rain, temperature, heavy days per season
GET  /weather/ground.json            the ground in one line: soil wetter/drier than usual, snow, air (?day=)
GET  /weather/river.json             water level per gauge: measured, river model, highest ahead (?day=)
GET  /weather/bridges.json           the bridges over the Alzette in 3D (decks, piers, the Red Bridge's legs)
GET  /weather/map/cells.json?start=&end=  that map as numbers (1 km cells, wet cells' mm per hour), or ?latest=3
GET  /weather/terria/rain/<date>.json a Terria init file showing that day's rain (the map and the sub-catchments)
GET  /weather/wms/<date>/capabilities.xml  GeoServer's capabilities of the weather layers, time narrowed to that day
GET  /weather/wms/period/capabilities.xml?start=&end=  the same, narrowed to the hours [start, end) (UTC)
GET  /weather/wms/latest/capabilities.xml  the same without time: the layers as they are now (newest hour)
POST /weather/run/<step>             start a step now (setup, backfill, catch_up, forecast, stations, flow, calibrate, ratings,
                                     flood_tuning, use_flood_tuning, publish)

The variables: ``rain_best`` is the twin's rain (measured where the stations cover an area,
else ERA5, else the forecast; every value says which), the default. ``rain`` is the model rain
alone (what the river model uses), ``rain_measured`` the stations alone, ``station_coverage``
the share of each area the stations cover, ``temperature``, ``soil_moisture`` (water in the
top metre of soil, mm, ERA5-Land, about 5 days behind), ``flow`` and ``river_level`` (the river
model's daily level at a gauge's level station, cm, through its rating curve).

Answers are small (a few thousand values at most) and carry cache headers: values of the
last days change, older final values do not.
"""

from __future__ import annotations

from http.client import ACCEPTED, BAD_REQUEST, NOT_FOUND

import pandas as pd
from flask import Blueprint, jsonify, request

blueprint = Blueprint("eddie_weather", __name__)

# 2026-12-08: a start and an end line for every backend request (all modules), to find what
# freezes the twin; see request_log.py. WEATHER_REQUEST_LOG=0 switches it off.
from eddie_weather import request_log  # noqa: E402  pylint: disable=wrong-import-position

request_log.install(blueprint)

VARIABLES = ("rain_best", "rain", "rain_measured", "station_coverage", "temperature", "soil_moisture", "flow",
             "river_level")
LEVELS = ("auto", "15min", "hour", "day", "month", "season", "year")


def _engine():
    from eddie.digitaltwin import setup_environment  # pylint: disable=import-outside-toplevel
    return setup_environment.get_database()


def _error(message: str, code: int = BAD_REQUEST):
    return jsonify({"status": "error", "message": message}), code


def _cached(response, recent: bool):
    response.headers["Cache-Control"] = "public, max-age=120" if recent else "public, max-age=86400"
    return response


def _time(name: str):
    value = request.args.get(name)
    if not value:
        raise ValueError(f"{name} is needed (a date or an ISO time, e.g. 2021-07-14 or 2021-07-14T12:00Z)")
    # A date or time without a zone is Luxembourg time, as people read it: 2025-12-01 is the
    # local midnight that starts winter, 2025-11-30T23:00Z.
    from eddie_weather.catchment import LOCAL_TIME_ZONE  # pylint: disable=import-outside-toplevel
    ts = pd.Timestamp(value)
    return ts.tz_localize(LOCAL_TIME_ZONE).tz_convert("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")


@blueprint.route("/weather/places", methods=["GET"])
def places():
    from eddie_weather import db  # pylint: disable=import-outside-toplevel

    kind = request.args.get("kind")
    with _engine().begin() as conn:
        db.ensure_tables(conn)
        rows = db.read_places(conn, kind)
    features = [{"type": "Feature", "id": r["place_id"], "geometry": r["geojson"],
                 "properties": {"id": r["place_id"], "name": r["name"], "kind": r["kind"],
                                "gauge_id": r["gauge_id"], "area_km2": round(r["area_km2"], 2)}} for r in rows]
    return _cached(jsonify({"type": "FeatureCollection", "features": features}), recent=False)


@blueprint.route("/weather/series", methods=["GET"])
def series():
    from eddie_weather import db, pipeline  # pylint: disable=import-outside-toplevel

    try:
        start, end = _time("start"), _time("end")
        variable = request.args.get("variable", "rain_best")
        level = request.args.get("level", "auto")
        if variable not in VARIABLES:
            raise ValueError(f"variable must be one of {', '.join(VARIABLES)}")
        if level not in LEVELS:
            raise ValueError(f"level must be one of {', '.join(LEVELS)}")
        wanted = [p for p in request.args.get("places", "").split(",") if p]
    except ValueError as error:
        return _error(str(error))
    with _engine().begin() as conn:
        rows = {r["place_id"]: r for r in db.read_places(conn)}
        wanted = wanted or [p for p, r in rows.items() if r["kind"] == "sub_catchment"]
        unknown = [p for p in wanted if p not in rows]
        if unknown:
            return _error(f"unknown places: {', '.join(unknown)}", NOT_FOUND)
        kind = "gauge_catchment" if any(rows[p]["kind"] == "gauge_catchment" for p in wanted) else "sub_catchment"
        try:
            answer = pipeline.series(conn, wanted, variable, start, end, level, kind,
                                     {p: rows[p]["area_km2"] for p in wanted})
        except ValueError as error:
            return _error(str(error))
    recent = end > pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=10)
    return _cached(jsonify(answer), recent)


@blueprint.route("/weather/at", methods=["GET"])
def at():
    """One value per place for the period holding ``time`` (default: the hour)."""
    from eddie_weather import db  # pylint: disable=import-outside-toplevel

    try:
        time = _time("time")
        variable = request.args.get("variable", "rain_best")
        level = request.args.get("level", "hour")
        if variable not in VARIABLES or level not in LEVELS[1:]:
            raise ValueError("unknown variable or level")
    except ValueError as error:
        return _error(str(error))
    span = {"15min": pd.Timedelta(minutes=15), "hour": pd.Timedelta(hours=1), "day": pd.Timedelta(days=1),
            "month": pd.Timedelta(days=31), "season": pd.Timedelta(days=92), "year": pd.Timedelta(days=366)}[level]
    with _engine().begin() as conn:
        ids = [r["place_id"] for r in db.read_places(conn)]
        long = db.read_values(conn, ids, variable, level, time - span + pd.Timedelta(seconds=1), time + pd.Timedelta(seconds=1))
    latest = long.sort_values("time_utc").groupby("place_id").tail(1)
    values = {r.place_id: {"value": round(float(r.value), 3), "time": r.time_utc.isoformat(), "quality": r.quality}
              for r in latest.itertuples()}
    recent = time > pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=10)
    return _cached(jsonify({"variable": variable, "level": level, "time": time.isoformat(), "places": values}), recent)


@blueprint.route("/weather/aoi", methods=["GET"])
def aoi():
    """The reach chosen in Robin's AOI module, the sub-catchments it runs through (``local``: the
    rain that reaches the river along it) and those upstream (``upstream``: all the rain that
    flows past it), with their rain over ``start``-``end`` if given (``variable``, default rain_best)."""
    from eddie_weather import db, pipeline  # pylint: disable=import-outside-toplevel

    with _engine().begin() as conn:
        reach = pipeline.current_reach(conn)
        if reach is None:
            return _error("No reach: the AOI module is not installed or has no built reach.", NOT_FOUND)
        geometries = pipeline.place_geometries(conn)
        found = pipeline.reach_watersheds(reach["centerline"], geometries)
        rows = {r["place_id"]: r for r in db.read_places(conn)}
        answer = {"reach": {k: v for k, v in reach.items() if k != "centerline"}, **found,
                  "areas_km2": {pid: round(rows[pid]["area_km2"], 2) for pid in found["upstream"]}}
        if found.get("catchment") and request.args.get("start") and request.args.get("end"):
            try:
                start, end = _time("start"), _time("end")
                variable = request.args.get("variable", "rain_best")
                if variable not in VARIABLES:
                    raise ValueError(f"variable must be one of {', '.join(VARIABLES)}")
                answer["series"] = pipeline.series(conn, found["local"] + [found["catchment"]], variable, start, end,
                                                   request.args.get("level", "auto"), "gauge_catchment",
                                                   {p: rows[p]["area_km2"] for p in found["local"] + [found["catchment"]]})
            except ValueError as error:
                return _error(str(error))
    response = jsonify(answer)
    response.headers["Cache-Control"] = "no-store"  # follows every switch of reach
    return response


@blueprint.route("/weather/stations", methods=["GET"])
def stations_route():
    from eddie_weather import db  # pylint: disable=import-outside-toplevel

    with _engine().begin() as conn:
        db.ensure_tables(conn)
        sites = db.read_station_sites(conn)
        since = pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=2)
        values = db.read_station_values(conn, "rain", since)
    features = []
    for site in sites.itertuples():
        column = values[site.station_id].dropna() if site.station_id in values else pd.Series(dtype=float)
        features.append({"type": "Feature", "id": site.station_id,
                         "geometry": {"type": "Point", "coordinates": [site.lon, site.lat]},
                         "properties": {"id": site.station_id, "name": site.name, "network": site.network,
                                        "last_hour_start": column.index[-1].isoformat() if len(column) else None,
                                        "last_value_mm": float(column.iloc[-1]) if len(column) else None,
                                        "rain_24h_mm": round(float(column.iloc[-24:].sum()), 2) if len(column) else None}})
    response = jsonify({"type": "FeatureCollection", "features": features})
    response.headers["Cache-Control"] = "public, max-age=300"
    return response


@blueprint.route("/weather/quality", methods=["GET"])
def quality():
    """How far the model rain is from the measured rain (default: the last 90 days)."""
    from eddie_weather import pipeline  # pylint: disable=import-outside-toplevel

    try:
        end = _time("end") if request.args.get("end") else pd.Timestamp.now(tz="UTC").floor("h")
        start = _time("start") if request.args.get("start") else end - pd.Timedelta(days=90)
    except ValueError as error:
        return _error(str(error))
    with _engine().begin() as conn:
        report = pipeline.quality_report(conn, pipeline.load_places(conn), start, end)
    return _cached(jsonify(report), recent=True)


def _day(value) -> str:
    if not value:
        raise ValueError("date is needed, as YYYY-MM-DD (a Luxembourg calendar day)")
    return pd.Timestamp(str(value)).date().isoformat()


def _transaction(engine):
    """A connection in a real transaction (EDDIE's engine autocommits every statement)."""
    conn = engine.connect()
    return conn.execution_options(isolation_level="READ COMMITTED") if engine.dialect.name == "postgresql" else conn


def _prepare_day(date: str) -> dict:
    from eddie_weather import db, pipeline  # pylint: disable=import-outside-toplevel

    with _transaction(_engine()) as conn:
        db.ensure_tables(conn)
        report = pipeline.prepare_grid_day(conn, pipeline.load_places(conn), date)
        conn.commit()
    return report


@blueprint.route("/weather/map/day", methods=["POST"])
def map_day():
    """Draw the map of measured rain of one Luxembourg day if it is missing (about a second)."""
    try:
        date = _day((request.get_json(silent=True) or {}).get("date"))
    except ValueError as error:
        return _error(str(error))
    report = _prepare_day(date)
    return jsonify(report), (NOT_FOUND if report["status"] == "no_data" else 200)


def _geoserver_url(internal: bool = False) -> str:
    """GeoServer as the browser reaches it, or (``internal``) as the backend reaches it."""
    host, port = ("GEOSERVER_INTERNAL_HOST", "GEOSERVER_INTERNAL_PORT") if internal else ("GEOSERVER_HOST", "GEOSERVER_PORT")
    try:
        from eddie.config import EnvVariable  # pylint: disable=import-outside-toplevel
        return f"{getattr(EnvVariable, host)}:{getattr(EnvVariable, port)}/geoserver"
    except Exception:  # pylint: disable=broad-except
        import os  # pylint: disable=import-outside-toplevel
        default_host, default_port = ("http://geoserver", "8080") if internal else ("http://localhost", "8088")
        return f"{os.environ.get(host, default_host)}:{os.environ.get(port, default_port)}/geoserver"


def terria_day(date: str, geoserver_url: str, has_map: bool, backend_url: str = "") -> dict:
    """A Terria init file with the rain of one Luxembourg day on the timeline: the sub-catchments
    (every day: measured, model or forecast) and, when the stations measured, the 1 km map.

    Terria reads the layers' times from ``getCapabilitiesUrl``: the backend's copy of GeoServer's
    capabilities, narrowed to that day (Terria keeps only the first 10,000 times of a layer)."""
    from eddie_weather import geoserver, pipeline  # pylint: disable=import-outside-toplevel

    start, end = pipeline.local_day(date)
    west, south, east, north = geoserver.BBOX
    common = {
        "type": "wms",
        "url": f"{geoserver_url}/{geoserver.WORKSPACE}/wms",
        "startTime": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "stopTime": (end - pd.Timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "currentTime": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "initialTimeSource": "start",
        "fromContinuous": "nearest",
        "rectangle": {"west": west, "south": south, "east": east, "north": north},
        "getCapabilitiesUrl": f"{backend_url.rstrip('/')}/weather/wms/{date}/capabilities.xml",
    }
    areas_id = f"eddie-weather-areas-{date}"
    items = [dict(common, id=areas_id, name=f"Precipitation per sub-catchment, {date} (eddie_weather)",
                  layers="weather_rain_areas", styles="eddie_weather_rain_areas", opacity=0.8,
                  description="Hourly precipitation (mm, rain and snow as water) of each sub-catchment: "
                              "measured where the ASTA stations cover it, else ERA5, else the ICON forecast. "
                              "Click an area to see which (quality).")]
    if has_map:
        items.append(dict(common, id=f"eddie-weather-map-{date}",
                          name=f"Measured precipitation 1 km, {date} (eddie_weather)",
                          layers="weather_rain_map", styles="eddie_weather_rain_map", opacity=0.7,
                          description="Hourly precipitation from the ASTA stations, IDW (p=1, up to 5 "
                                      "stations within 15 km, at least 3), on the 1 km cells the "
                                      "sub-catchment values are computed on."))
    ids = [item["id"] for item in items]
    return {"catalog": [{"type": "group", "name": "Weather (eddie_weather)", "isOpen": True, "members": items}],
            "workbench": ids, "timeline": [areas_id]}


@blueprint.route("/weather/terria/rain/<date>.json", methods=["GET"])
def terria_rain(date: str):
    """Open a day's rain in Terria: <twin>/#<backend>/weather/terria/rain/2026-11-20.json"""
    try:
        date = _day(date)
    except ValueError as error:
        return _error(str(error))
    report = _prepare_day(date)
    response = jsonify(terria_day(date, _geoserver_url(), report["status"] != "no_data", request.url_root))
    response.headers["Cache-Control"] = "no-store"
    return response


# GeoServer's capabilities, kept (2026-12-02): GeoServer works out the time range of every layer
# for them (seconds over 50 years of hourly rain: 4.3 s measured on the twin with the AOI layers),
# while every use here replaces those times (the replayed hours) or removes them (latest). Only
# the list of layers and their settings is used, which changes when the layers are published.
CAPABILITIES_KEEP_S = 3600.0
_CAPABILITIES: dict = {}


def _geoserver_capabilities(internal: str):
    """(xml, None) or (None, error response): from memory when fetched within the last hour."""
    import time  # pylint: disable=import-outside-toplevel

    import requests  # pylint: disable=import-outside-toplevel

    from eddie_weather import geoserver  # pylint: disable=import-outside-toplevel

    kept = _CAPABILITIES.get(internal)
    if kept and time.monotonic() - kept[0] < CAPABILITIES_KEEP_S:
        return kept[1], None
    try:
        answer = requests.get(f"{internal}/{geoserver.WORKSPACE}/wms", timeout=30,
                              params={"service": "WMS", "version": "1.3.0", "request": "GetCapabilities"})
    except requests.RequestException as error:
        if kept:  # GeoServer down for a moment: the last description still names the right layers
            return kept[1], None
        return None, (jsonify({"status": "error", "message": f"GeoServer not reachable: {error}"}), 502)
    if answer.status_code != 200:
        if kept:
            return kept[1], None
        return None, (jsonify({"status": "error", "message": f"GeoServer answered HTTP {answer.status_code}"}), 502)
    # Kept only once every weather layer is in it: a backend started before the worker published
    # the layers (both restart together) would otherwise hand out a description without them.
    if all(f"<Name>{layer}</Name>" in answer.text for layer in geoserver.LAYERS):
        _CAPABILITIES[internal] = (time.monotonic(), answer.text)
    return answer.text, None


def _warm_capabilities() -> None:
    """Fetch GeoServer's description in the background when it is not kept yet."""
    import threading  # pylint: disable=import-outside-toplevel
    import time  # pylint: disable=import-outside-toplevel

    internal = _geoserver_url(internal=True)
    kept = _CAPABILITIES.get(internal)
    if (kept and time.monotonic() - kept[0] < CAPABILITIES_KEEP_S - 300) or _WARMING:
        return
    _WARMING.append(True)

    def fetch():
        try:
            _geoserver_capabilities(internal)
        except Exception:  # pylint: disable=broad-except  # only a head start: a replay asks again
            pass
        finally:
            _WARMING.clear()
    threading.Thread(target=fetch, daemon=True).start()


_WARMING: list = []


def _capabilities(narrow):
    """GeoServer's capabilities of the weather workspace, rewritten by ``narrow(xml, internal, public)``."""
    from flask import Response  # pylint: disable=import-outside-toplevel

    internal = _geoserver_url(internal=True)
    xml, error = _geoserver_capabilities(internal)
    if error is not None:
        return error
    response = Response(narrow(xml, internal, _geoserver_url()), mimetype="text/xml")
    response.headers["Cache-Control"] = "no-store"
    return response


@blueprint.route("/weather/wms/latest/capabilities.xml", methods=["GET"])
def wms_latest_capabilities():
    """The weather layers as they are now: no time dimension, so the map shows the newest hour."""
    from eddie_weather import geoserver  # pylint: disable=import-outside-toplevel

    return _capabilities(geoserver.latest_capabilities)


@blueprint.route("/weather/wms/period/capabilities.xml", methods=["GET"])
def wms_period_capabilities():
    """The weather layers with their time narrowed to the hours [start, end) (UTC, query parameters)."""
    from eddie_weather import geoserver  # pylint: disable=import-outside-toplevel

    try:
        start, end = pd.Timestamp(request.args["start"]), pd.Timestamp(request.args["end"])
        start = start.tz_localize("UTC") if start.tzinfo is None else start.tz_convert("UTC")
        end = end.tz_localize("UTC") if end.tzinfo is None else end.tz_convert("UTC")
        if not start < end <= start + pd.Timedelta(days=31):
            raise ValueError("end must follow start, within 31 days")
    except (KeyError, ValueError) as error:
        return _error(f"start and end are needed, as ISO times (UTC): {error}")
    return _capabilities(lambda xml, internal, public: geoserver.day_capabilities(xml, start, end, internal, public))


@blueprint.route("/weather/wms/<date>/capabilities.xml", methods=["GET"])
def wms_day_capabilities(date: str):
    """GeoServer's description of the weather layers, with their time narrowed to one day."""
    from eddie_weather import geoserver, pipeline  # pylint: disable=import-outside-toplevel

    try:
        date = _day(date)
    except ValueError as error:
        return _error(str(error))
    start, end = pipeline.local_day(date)
    return _capabilities(lambda xml, internal, public: geoserver.day_capabilities(xml, start, end, internal, public))


_AREA_CACHE: dict = {}
AREA_CACHE_S = 20.0


def _reach_label(reach_id: str) -> str:
    """ "alzette_035000_050000" -> "Alzette km 35–50" (the AOI's reach ids name the river and metres)."""
    import re  # pylint: disable=import-outside-toplevel

    match = re.match(r"^([a-z]+)_(\d{6})_(\d{6})$", reach_id or "")
    if not match:
        return reach_id or "the section"
    return f"{match.group(1).capitalize()} km {int(match.group(2)) / 1000:g}–{int(match.group(3)) / 1000:g}"


def rain_area(conn=None) -> dict:
    """Where the twin's rain is shown (2026-12-02): only inside the current area of interest, the
    same area as the buildings and the other modules - Robin's AOI for the dataset
    "precipitation": the official watersheds (einzugsgebiete.gpkg) along the section, whole, plus
    500 m along the river. Nothing upstream and nothing of France: the teacher's point - an AOI is
    the area chosen, and upstream reaches into France, where no station measures. (Until
    2026-12-02 the section and everything upstream, or the whole basin, by choice.)

    Shared by the 2D layers (eddie_water_level's init: ``layers`` swaps a layer for its cut
    version, filtered by ``cql``) and the falling rain (``/weather/map/cells.json``). The area is
    cut once into the 1 km cells and sub-catchments it covers (stored under ``key``, which changes
    with the area, so map items are loaded again). Without an AOI (module missing, no reach) the
    whole basin is shown and ``note`` says why.
    """
    import hashlib  # pylint: disable=import-outside-toplevel
    import time  # pylint: disable=import-outside-toplevel

    from shapely.geometry import mapping  # pylint: disable=import-outside-toplevel

    from eddie_weather import db, pipeline  # pylint: disable=import-outside-toplevel

    basin = {"mode": "basin", "reach_id": None, "label": "whole basin", "key": "basin", "cql": None,
             "layers": None, "area_km2": None, "cells": None, "variant_key": None, "degraded": False, "note": None}

    def answer(connection):
        db.ensure_tables(connection)
        try:
            from eddie_weather.tasks import _aoi_area_lonlat  # pylint: disable=import-outside-toplevel

            area, scope = _aoi_area_lonlat()  # the CURRENT section: read every time, it may have changed
        except ImportError as error:  # no AOI module: the whole basin, said so
            return dict(basin, note=f"No area of interest available ({error}): the whole basin is shown.")
        except Exception as error:  # pylint: disable=broad-except
            # A new section still being built (its tables busy): the area shown until now, said
            # so, rather than making the map wait; the next request (15 s) tries again.
            if _LAST_AREA:
                return dict(_LAST_AREA[0], note="The new area of interest is still being prepared: "
                                                "the previous one is shown for now.")
            return dict(basin, note=f"No area of interest available yet ({str(error)[:200]}): the whole basin is shown.")
        variant = getattr(scope, "variant_key", None)
        cache_key = (scope.reach_id, variant)
        cached = _AREA_CACHE.get(cache_key)
        if cached and time.monotonic() - cached[0] < AREA_CACHE_S:
            return cached[1]
        key = "aoi-" + hashlib.md5(f"{AREA_VERSION}|{area.wkb_hex}".encode()).hexdigest()[:10]
        if not db.has_area(connection, key):
            cut = pipeline.area_parts(connection, area)
            if not cut["cells"]:
                return dict(basin, note="The area of interest lies outside the Alzette basin's cells: "
                                        "the whole basin is shown.")
            db.write_area(connection, {"area_key": key, "reach_id": scope.reach_id, "variant_key": variant,
                                       "area_km2": round(cut["area_km2"], 3), "geojson": mapping(cut["area"])},
                          cut["parts"])
        cells = db.read_area_parts(connection, key, "cell")
        import sqlalchemy as sa  # pylint: disable=import-outside-toplevel

        km2 = float(connection.execute(sa.select(db.areas_table.c.area_km2)
                                       .where(db.areas_table.c.area_key == key)).scalar() or 0.0)
        degraded = bool(getattr(scope, "degraded", False))
        result = {"mode": "aoi", "reach_id": scope.reach_id, "label": _reach_label(scope.reach_id), "key": key,
                  "cql": f"area_key = '{key}'",
                  "layers": {db.RAIN_MAP_VIEW: db.RAIN_MAP_AOI_VIEW, db.RAIN_AREAS_VIEW: db.RAIN_AREAS_AOI_VIEW},
                  "area_km2": round(km2, 1), "cells": int(len(cells)), "variant_key": variant,
                  "degraded": degraded,
                  "note": (f"The AOI module has no watersheds for this section ({getattr(scope, 'degraded_reason', '')}): "
                           "its stand-in area is shown.") if degraded else None}
        _AREA_CACHE[cache_key] = (time.monotonic(), result)
        _PARTS_CACHE[key] = cells
        _LAST_AREA[:] = [result]
        return result

    if conn is not None:
        return answer(conn)
    with _transaction(_engine()) as connection:
        result = answer(connection)
        connection.commit()
    return result


AREA_VERSION = 1  # raise when area_parts changes: the stored cut areas are made again
_PARTS_CACHE: dict = {}
_LAST_AREA: list = []  # the last area shown, for a moment when the new one cannot be read


def _area_cells(conn, area: dict):
    """The cells' parts of the area shown (None: the whole basin)."""
    from eddie_weather import db  # pylint: disable=import-outside-toplevel

    if area.get("mode") != "aoi":
        return None
    cells = _PARTS_CACHE.get(area["key"])
    if cells is None:
        cells = _PARTS_CACHE[area["key"]] = db.read_area_parts(conn, area["key"], "cell")
    return cells


@blueprint.route("/weather/rain-area.json", methods=["GET"])
def rain_area_route():
    """Where the rain is shown: the current area of interest (see :func:`rain_area`).

    The map asks it as soon as it opens (and every 15 s): GeoServer's description is fetched
    then, beside it, so the first replay does not wait for it (2026-12-02)."""
    _warm_capabilities()
    response = jsonify(rain_area())
    response.headers["Cache-Control"] = "no-store"
    return response


@blueprint.route("/weather/map/cells.json", methods=["GET"])
def map_cells():
    """The rain of each 1 km cell per hour as numbers, for the falling rain:
    ``?start=&end=`` (UTC, at most 72 h; drawn if missing) or ``?latest=3`` (the newest hours).
    Only the cells reaching into the area the rain is shown for (:func:`rain_area`), with their
    share inside it; ``area=<key>`` in the query only keeps the browser from mixing up the answers
    of two areas."""
    from eddie_weather import db, pipeline  # pylint: disable=import-outside-toplevel

    try:
        latest = request.args.get("latest")
        if latest is not None:
            latest, start, end = int(latest), None, None
        else:
            start, end = _time("start"), _time("end")
    except ValueError as error:
        return _error(f"{error} (or latest=<hours>)")
    try:
        with _transaction(_engine()) as conn:
            db.ensure_tables(conn)
            area = rain_area(conn)
            report = pipeline.rain_cells(conn, pipeline.load_places(conn), start, end, latest,
                                         area=_area_cells(conn, area))
            conn.commit()
    except LookupError as error:  # no places yet (the setup has not run): no data, not a server error
        return jsonify({"status": "no_data", "message": str(error)}), NOT_FOUND
    except ValueError as error:
        return _error(str(error))
    report["area"] = {k: area[k] for k in ("mode", "label", "key", "area_km2", "note")}
    response = jsonify(report)
    response.headers["Cache-Control"] = "public, max-age=120"
    return response, (NOT_FOUND if report["status"] == "no_data" else 200)


def prepare_map(start, end, date: str) -> dict:
    """Draw the map of measured rain for the hours [start, end) (UTC) if missing, for other modules
    (the twin's rain layer, eddie_water_level): ``status`` ready, cached or no_data."""
    from eddie_weather import db, pipeline  # pylint: disable=import-outside-toplevel

    with _transaction(_engine()) as conn:
        db.ensure_tables(conn)
        report = pipeline.prepare_grid_period(conn, pipeline.load_places(conn), start, end, date)
        conn.commit()
    return report


def prepare_rain_period(days) -> dict:
    """The rain of a replay of whole UTC days (``days``: "YYYY-MM-DD", in order), for
    eddie_water_level's replay of a day or a period (at most 31 days).

    Draws the map of measured rain for each day the stations cover (as :func:`prepare_map`) and
    counts the hours that have the twin's rain per sub-catchment (``rain_best``: measured, ERA5 or
    forecast), the only rain of the days older than the stations' 366 days. Answer:
    ``station_days`` (the days with the 1 km map), ``model_days`` (the days without it that have
    rain per sub-catchment), ``hours`` (all hours of the period), ``forecast_days`` (the model
    days that are still to come: forecast, 2026-12-03) and ``forecast_until`` (the end of the
    stored forecast, UTC ISO, or None).
    """
    import sqlalchemy as sa  # pylint: disable=import-outside-toplevel

    from eddie_weather import db, pipeline  # pylint: disable=import-outside-toplevel

    days = list(days)
    if not 1 <= len(days) <= 31:
        raise ValueError("a replay has 1 to 31 days")
    start = pd.Timestamp(f"{days[0]}T00:00:00Z")
    end = pd.Timestamp(f"{days[-1]}T00:00:00Z") + pd.Timedelta(days=1)
    with _transaction(_engine()) as conn:
        db.ensure_tables(conn)
        places = pipeline.load_places(conn)
        station_days, model_days = [], []
        best = db.read_values(conn, places.names, "rain_best", "hour", start, end)
        best_days = set(best["time_utc"].dt.strftime("%Y-%m-%d")) if not best.empty else set()
        for day in days:
            first = pd.Timestamp(f"{day}T00:00:00Z")
            report = pipeline.prepare_grid_period(conn, places, first, first + pd.Timedelta(days=1), day)
            if report["status"] != "no_data":
                station_days.append(day)
            elif day in best_days:
                model_days.append(day)
        until = conn.execute(sa.select(sa.func.max(db.values_table.c.time_utc)).where(
            db.values_table.c.variable == "rain_best", db.values_table.c.level == "hour")).scalar()
        conn.commit()
    today = pd.Timestamp.now(tz="UTC").date().isoformat()
    until = pd.Timestamp(until) if until is not None else None
    if until is not None:
        until = (until.tz_localize("UTC") if until.tzinfo is None else until.tz_convert("UTC")) + pd.Timedelta(hours=1)
    return {"station_days": station_days, "model_days": model_days, "hours": int((end - start) / pd.Timedelta(hours=1)),
            "start": start.isoformat(), "end": end.isoformat(),
            "forecast_days": [day for day in model_days if day > today],
            "forecast_until": until.isoformat() if until is not None else None}


@blueprint.route("/weather/ground.json", methods=["GET"])
def ground_route():
    """The ground in one line for the area the rain is shown for (2026-12-06, eddie_weather.ground):
    soil wetter or drier than usual for the time of year, snow, air temperature. ``day`` =
    YYYY-MM-DD in Luxembourg time (default today)."""
    import datetime as dt  # pylint: disable=import-outside-toplevel

    from eddie_weather import db, ground  # pylint: disable=import-outside-toplevel

    try:
        day = dt.date.fromisoformat(request.args.get("day") or pd.Timestamp.now(tz=ground.LOCAL).date().isoformat())
    except ValueError:
        return _error("day must be YYYY-MM-DD")
    with _engine().begin() as conn:
        db.ensure_tables(conn)
        area = rain_area(conn)
        answer = ground.ground(conn, ground.area_weights(conn, area), day)
    answer["area"] = area.get("label")
    response = jsonify(answer)
    response.headers["Cache-Control"] = "max-age=600"
    return response


@blueprint.route("/weather/river.json", methods=["GET"])
def river_route():
    """Water level per gauge (Lagloire, 2026-12-07): the measured daily mean level of ``day``
    (YYYY-MM-DD, Luxembourg day, default today; the AGE readings), the river model's daily level
    through the gauge's rating curve, the highest level the model expects in the following days,
    the alert levels and how far the curve can be trusted; and a one-line summary."""
    import datetime as dt  # pylint: disable=import-outside-toplevel

    from eddie_weather import db, ground, pipeline  # pylint: disable=import-outside-toplevel

    try:
        day = dt.date.fromisoformat(request.args.get("day") or pd.Timestamp.now(tz=ground.LOCAL).date().isoformat())
    except ValueError:
        return _error("day must be YYYY-MM-DD")
    with _engine().begin() as conn:
        db.ensure_tables(conn)
        answer = pipeline.river(conn, day)
    response = jsonify(answer)
    response.headers["Cache-Control"] = "max-age=300"
    return response


@blueprint.route("/weather/bridges.json", methods=["GET"])
def bridges_route():
    """The bridges over the Alzette in 3D (Lagloire, 2026-12-10, eddie_weather.bridges): decks with
    their heights on the 3D terrain, piers and the Red Bridge's legs, for the map to draw on top of
    the bare-earth terrain (the terrain and the water do not change). Made once from OSM and the
    terrain with ``python -m eddie_weather.bridges``; served as stored."""
    from flask import Response  # pylint: disable=import-outside-toplevel

    from eddie_weather import bridges  # pylint: disable=import-outside-toplevel

    if not bridges.DATA_FILE.is_file():
        return _error("the 3D bridges are not made yet (python -m eddie_weather.bridges)", NOT_FOUND)
    with open(bridges.DATA_FILE, encoding="utf-8") as f:
        response = Response(f.read(), mimetype="application/json")
    # Five minutes: a new bridges file reaches the browsers soon after it is published.
    response.headers["Cache-Control"] = "public, max-age=300"
    return response


@blueprint.route("/weather/climate.json", methods=["GET"])
def climate_route():
    """The climate around 2050 (2026-12-03): per season, the change of rain (%), temperature
    (degC) and heavy-rain days from 1991-2020 to 2021-2035 and 2036-2049, as the median of the
    climate models and their range; see eddie_weather.climate. Averages, not any day's weather."""
    from eddie_weather import climate, db  # pylint: disable=import-outside-toplevel

    with _engine().begin() as conn:
        db.ensure_tables(conn)
        answer = climate.report(conn)
    response = jsonify(answer)
    response.headers["Cache-Control"] = "max-age=600"
    return response


@blueprint.route("/weather/status", methods=["GET"])
def status():
    from eddie_weather import db  # pylint: disable=import-outside-toplevel

    with _engine().begin() as conn:
        db.ensure_tables(conn)
        models = db.read_models(conn)
        answer = {
            "places": len(db.read_places(conn)),
            "coverage": db.coverage(conn),
            "jobs": db.read_jobs(conn),
            "stations": {"count": int(len(db.read_station_sites(conn))),
                         "last_hour_start": str(db.last_station_time(conn))},
            "models": {str(k): {"params": m["params"], "scores": m["scores"],
                                "calibrated_at": str(m["calibrated_at"]), "state_day": str(m["state_day"])}
                       for k, m in models.items()},
            # 2026-12-07: the rating curves (flow <-> water level) and their checks.
            "ratings": {str(k): {"station": r["station_name"], "trust": r["trust"], "curve": r["curve"],
                                 "scores": r["scores"], "fitted_at": str(r["fitted_at"])}
                        for k, r in db.read_ratings(conn).items()},
            "trials": {str(k): {"comparison": t["comparison"], "created_at": str(t["created_at"])}
                       for k, t in db.read_trials(conn).items()},
        }
    response = jsonify(answer)
    response.headers["Cache-Control"] = "no-store"
    return response


@blueprint.route("/weather/run/<step>", methods=["POST"])
def run(step: str):
    from eddie_weather import tasks  # pylint: disable=import-outside-toplevel

    payload = request.get_json(silent=True) or {}
    starters = {
        "setup": lambda: tasks.setup_places.delay(payload["path"], payload.get("id_field")),
        "backfill": lambda: tasks.backfill.delay(int(payload.get("first_year", 1950)), int(payload.get("max_chunks", 1))),
        "catch_up": tasks.catch_up.delay,
        "forecast": tasks.update_forecast.delay,
        "flow": tasks.update_flow.delay,
        "rebuild_best": tasks.rebuild_best.delay,
        "publish": tasks.publish_layers.delay,
        "climate": tasks.update_climate.delay,
        "stations": lambda: tasks.update_stations.delay(payload.get("mode", "auto")),
        "ratings": lambda: tasks.fit_ratings.delay(bool(payload.get("force", False))),
        # 2026-12-07: the river model tuned with the floods weighing more, as a trial; then, by
        # choice, used ({"gauges": [3, 5]}).
        "flood_tuning": lambda: tasks.flood_tuning_all.delay(payload.get("gauges"),
                                                             int(payload.get("iterations", 1500))),
        "use_flood_tuning": lambda: tasks.use_flood_tuning.delay(list(payload.get("gauges") or [])),
        "calibrate_all": lambda: tasks.calibrate_all.delay(bool(payload.get("force", False)),
                                                           int(payload.get("iterations", 1500))),
        "calibrate": lambda: tasks.calibrate.delay(int(payload["gauge_id"]), payload["flow_csv"],
                                                   int(payload.get("iterations", 1500))),
    }
    if step not in starters:
        return _error(f"step must be one of {', '.join(starters)}", NOT_FOUND)
    try:
        task = starters[step]()
    except (KeyError, ValueError) as error:
        return _error(f"missing or wrong value: {error}")
    return jsonify({"status": "processing", "task_id": task.id, "step": step}), ACCEPTED
