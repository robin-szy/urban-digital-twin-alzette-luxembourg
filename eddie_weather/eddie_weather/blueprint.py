"""Data API of the weather module, for the map (weather-control.js) and the other modules.

GET  /weather/places                 sub-catchments and gauge catchments (GeoJSON)
GET  /weather/series                 values of places between two times, level chosen to fit
GET  /weather/at                     one value per place at one time (to colour the map)
GET  /weather/aoi                    the watersheds of the reach chosen in the AOI module, and their rain
GET  /weather/stations               the measuring stations and their latest values
GET  /weather/quality                model rain against measured rain, per sub-catchment
GET  /weather/status                 what is stored, the backfill log, the model scores
POST /weather/map/day                draw the map of measured rain of a day ({"date": "YYYY-MM-DD"}, Luxembourg day)
GET  /weather/rain-area.json            where the rain is shown: AOI section and upstream, or the basin (POST {"mode"})
GET  /weather/map/cells.json?start=&end=  that map as numbers (1 km cells, wet cells' mm per hour), or ?latest=3
GET  /weather/terria/rain/<date>.json a Terria init file showing that day's rain (the map and the sub-catchments)
GET  /weather/wms/<date>/capabilities.xml  GeoServer's capabilities of the weather layers, time narrowed to that day
GET  /weather/wms/period/capabilities.xml?start=&end=  the same, narrowed to the hours [start, end) (UTC)
GET  /weather/wms/latest/capabilities.xml  the same without time: the layers as they are now (newest hour)
POST /weather/run/<step>             start a step now (setup, backfill, catch_up, forecast, stations, flow, calibrate, publish)

The variables: ``rain_best`` is the twin's rain (measured where the stations cover an area,
else ERA5, else the forecast; every value says which), the default. ``rain`` is the model rain
alone (what the river model uses), ``rain_measured`` the stations alone, ``station_coverage``
the share of each area the stations cover, ``temperature``, ``soil_moisture`` (water in the
top metre of soil, mm, ERA5-Land, about 5 days behind) and ``flow``.

Answers are small (a few thousand values at most) and carry cache headers: values of the
last days change, older final values do not.
"""

from __future__ import annotations

from http.client import ACCEPTED, BAD_REQUEST, NOT_FOUND

import pandas as pd
from flask import Blueprint, jsonify, request

blueprint = Blueprint("eddie_weather", __name__)

VARIABLES = ("rain_best", "rain", "rain_measured", "station_coverage", "temperature", "soil_moisture", "flow")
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


def _capabilities(narrow):
    """GeoServer's capabilities of the weather workspace, rewritten by ``narrow(xml, internal, public)``."""
    import requests  # pylint: disable=import-outside-toplevel
    from flask import Response  # pylint: disable=import-outside-toplevel

    from eddie_weather import geoserver  # pylint: disable=import-outside-toplevel

    internal = _geoserver_url(internal=True)
    try:
        answer = requests.get(f"{internal}/{geoserver.WORKSPACE}/wms", timeout=30,
                              params={"service": "WMS", "version": "1.3.0", "request": "GetCapabilities"})
    except requests.RequestException as error:
        return jsonify({"status": "error", "message": f"GeoServer not reachable: {error}"}), 502
    if answer.status_code != 200:
        return jsonify({"status": "error", "message": f"GeoServer answered HTTP {answer.status_code}"}), 502
    response = Response(narrow(answer.text, internal, _geoserver_url()), mimetype="text/xml")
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
    """Where the twin's rain is shown (2026-11-30): the current AOI section and everything upstream
    of it (``mode`` "upstream", the default: the rain that can reach the river at the section), or
    the whole basin ("basin"). Shared by the 2D layers (eddie_water_level's init, a CQL filter on
    the sub-catchments) and the falling rain (``/weather/map/cells.json``).

    ``places`` is None for the whole basin. Without an AOI section (module missing, no reach) the
    whole basin is shown and ``note`` says why. ``key`` changes with the area, for map item ids.
    """
    import hashlib  # pylint: disable=import-outside-toplevel
    import time  # pylint: disable=import-outside-toplevel

    from eddie_weather import db, pipeline  # pylint: disable=import-outside-toplevel

    def answer(connection):
        db.ensure_tables(connection)
        mode = db.read_setting(connection, pipeline.RAIN_AREA_SETTING, "upstream")
        mode = mode if mode in pipeline.RAIN_AREA_MODES else "upstream"
        basin = {"mode": mode, "places": None, "section": None, "reach_id": None, "label": "whole basin",
                 "key": "basin", "cql": None, "note": None}
        if mode == "basin":
            return basin
        try:
            from eddie_weather.tasks import _aoi_area_lonlat  # pylint: disable=import-outside-toplevel

            area, scope = _aoi_area_lonlat()  # the CURRENT section: read every time, it may have changed
            cache_key = (scope.reach_id, getattr(scope, "variant_key", None))
            cached = _AREA_CACHE.get(cache_key)
            if cached and time.monotonic() - cached[0] < AREA_CACHE_S:
                return cached[1]
            section, places = pipeline.section_and_upstream(connection, area)
        except Exception as error:  # pylint: disable=broad-except  # no AOI: the whole basin, said so
            return dict(basin, note=f"No AOI section available ({error}): the whole basin is shown.")
        if not places:
            return dict(basin, note="The AOI section lies outside the Alzette sub-catchments: the whole basin is shown.")
        label = f"{_reach_label(scope.reach_id)} and upstream"
        result = {"mode": mode, "places": places, "section": section, "reach_id": scope.reach_id, "label": label,
                  "key": "up-" + hashlib.md5(",".join(places).encode()).hexdigest()[:8],
                  "cql": "place_id IN (" + ",".join(f"'{p}'" for p in places) + ")",
                  "area_km2": round(sum(r["area_km2"] for r in db.read_places(connection, "sub_catchment")
                                        if r["place_id"] in places), 1),
                  "degraded": bool(getattr(scope, "degraded", False)), "note": None}
        _AREA_CACHE[cache_key] = (time.monotonic(), result)
        return result

    if conn is not None:
        return answer(conn)
    with _transaction(_engine()) as connection:
        result = answer(connection)
        connection.commit()
    return result


@blueprint.route("/weather/rain-area.json", methods=["GET", "POST"])
def rain_area_route():
    """GET: where the rain is shown (see :func:`rain_area`). POST {"mode": "upstream" | "basin"}:
    choose it, for every viewer of the twin."""
    from eddie_weather import db, pipeline  # pylint: disable=import-outside-toplevel

    if request.method == "POST":
        mode = (request.get_json(silent=True) or {}).get("mode")
        if mode not in pipeline.RAIN_AREA_MODES:
            return _error(f"mode must be one of {', '.join(pipeline.RAIN_AREA_MODES)}")
        with _transaction(_engine()) as conn:
            db.ensure_tables(conn)
            db.write_setting(conn, pipeline.RAIN_AREA_SETTING, mode)
            conn.commit()
        _AREA_CACHE.clear()
    response = jsonify(rain_area())
    response.headers["Cache-Control"] = "no-store"
    return response


@blueprint.route("/weather/map/cells.json", methods=["GET"])
def map_cells():
    """The rain of each 1 km cell per hour as numbers, for the falling rain:
    ``?start=&end=`` (UTC, at most 72 h; drawn if missing) or ``?latest=3`` (the newest hours).
    Only the cells of the area the rain is shown for (:func:`rain_area`); ``area=<key>`` in the
    query only keeps the browser from mixing up the answers of two areas."""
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
            report = pipeline.rain_cells(conn, pipeline.load_places(conn), start, end, latest, area=area["places"])
            conn.commit()
    except ValueError as error:
        return _error(str(error))
    report["area"] = {k: area[k] for k in ("mode", "label", "key", "places", "note")}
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
    rain per sub-catchment), ``hours`` (all hours of the period).
    """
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
        conn.commit()
    return {"station_days": station_days, "model_days": model_days, "hours": int((end - start) / pd.Timedelta(hours=1)),
            "start": start.isoformat(), "end": end.isoformat()}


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
        "stations": lambda: tasks.update_stations.delay(payload.get("mode", "auto")),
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
