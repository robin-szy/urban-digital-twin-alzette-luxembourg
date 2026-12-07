"""Celery tasks of the weather module and their schedule. The only file that imports ``eddie``.

Schedule (UTC):

* every hour at :10 - ASTA stations, latest hours (measured);
* every hour at :20 - ICON forecast, last week to a week ahead (provisional);
* every hour at :35 - river flow of the tuned gauges, and their water level where a rating curve exists;
* every hour at :45 - one year of the reanalysis backfill, then one year of soil moisture for
  the years fetched before it was added, while the daily budget allows;
* every day at 05:40 - rating curves (flow <-> water level) of the gauges without one (2026-12-07);
* every day at 06:50 - ASTA stations, last 3 days (corrections and gaps);
* every day at 07:10 - reanalysis catch-up (final values replace provisional ones);
* when a worker starts - catch-up, stations, the twin's rain of older years (once), forecast,
  then flow, so a restart fills its own gap; and, apart, the map layers in GeoServer.

All the tasks that write rain share one lock: they never write the twin's rain at the same time.

Each task holds a database lock while it runs, so a slow run is never doubled by the next
one; it then simply skips. Each has a time limit, so a stuck request cannot block a worker.
"""

from __future__ import annotations

import contextlib
import logging
import os
import zlib
from typing import Iterator, Optional

from celery import signals
from celery.schedules import crontab
import sqlalchemy as sa

from eddie.digitaltwin import setup_environment
from eddie.tasks import app

import pandas as pd

from eddie_weather import catchment, db, pipeline, sources, stations

log = logging.getLogger(__name__)

# One budget per worker process. It stays below the service's limits; if several workers
# run these tasks, the service's own limit (HTTP 429) stops the backfill cleanly as well.
BUDGET = sources.CallBudget()


@contextlib.contextmanager
def _locked(name: str) -> Iterator[Optional[sa.engine.Connection]]:
    """A connection holding a lock named ``name``; ``None`` if another run holds it.

    The connection works in transactions: the task's writes are saved when it ends without an
    error, or earlier where it calls ``conn.commit()`` (the archive saves after each month).
    The lock is a session lock, so it lasts across those saves until the task ends.
    """
    engine = setup_environment.get_database()
    with engine.begin() as conn:
        db.ensure_tables(conn)
    key = zlib.crc32(f"eddie_weather.{name}".encode()) & 0x7FFFFFFF
    # EDDIE's engine runs in AUTOCOMMIT (every statement saved at once); this connection is
    # switched back to transactions, so a failed step leaves nothing half-written.
    with engine.connect() as raw:
        conn = raw.execution_options(isolation_level="READ COMMITTED")
        got = conn.execute(sa.text("SELECT pg_try_advisory_lock(:k)"), {"k": key}).scalar()
        conn.commit()
        if not got:
            log.info("eddie_weather %s already running: skipped", name)
            yield None
            return
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            try:
                conn.execute(sa.text("SELECT pg_advisory_unlock(:k)"), {"k": key})
                conn.commit()
            except Exception:  # pylint: disable=broad-except
                pass  # a broken connection releases its session locks when it closes


def _skipped(name: str) -> dict:
    return {"status": "skipped", "reason": f"{name} already running"}


@app.task(name="eddie_weather.tasks.setup_places", soft_time_limit=600, time_limit=660)
def setup_places(path: str, id_field: Optional[str] = None, step_deg: float = catchment.ERA5_LAND_STEP_DEG) -> dict:
    """Read the gauge catchments (CAMELS-LUX shapefile or GeoJSON) and store the places.

    ``id_field`` is the column holding the CAMELS-LUX gauge number (``gauge_id``, ``ID``,
    ``ID_3``...); by default the first column whose name contains "id".
    """
    import re  # pylint: disable=import-outside-toplevel
    import geopandas as gpd  # pylint: disable=import-outside-toplevel

    frame = gpd.read_file(path)
    frame = frame.to_crs(4326) if frame.crs is not None else frame
    if id_field is None:
        id_field = next((c for c in frame.columns if "id" in c.lower() and c != "geometry"), None)
        if id_field is None:
            raise ValueError(f"no id column in {path}: give id_field (columns: {list(frame.columns)})")
    outlines = {}
    for _, row in frame.iterrows():
        digits = re.findall(r"\d+", str(row[id_field]))
        if digits:
            outlines[int(digits[-1])] = row.geometry
    with _locked("setup") as conn:
        if conn is None:
            return _skipped("setup")
        places = pipeline.setup_places(conn, outlines, step_deg)
        return {"status": "success", "places": places.names, "points": len(places.points)}


@app.task(name="eddie_weather.tasks.update_forecast", soft_time_limit=300, time_limit=360)
def update_forecast() -> dict:
    with _locked("rain") as conn:
        if conn is None:
            return _skipped("rain update")
        try:
            report = pipeline.update_forecast(conn, pipeline.load_places(conn), budget=BUDGET)
        except sources.SourceError as error:
            conn.rollback()
            log.warning("eddie_weather forecast stopped: %s", error)
            return {"status": "stopped", "reason": str(error)}
        return {"status": "success", **report}


@app.task(name="eddie_weather.tasks.catch_up", soft_time_limit=1800, time_limit=1900)
def catch_up() -> dict:
    with _locked("rain") as conn:
        if conn is None:
            return _skipped("rain update")
        try:
            report = pipeline.catch_up(conn, pipeline.load_places(conn), budget=BUDGET, checkpoint=conn.commit)
        except sources.SourceError as error:
            # The months already fetched are saved; the next run continues from them.
            conn.rollback()
            log.warning("eddie_weather catch-up stopped: %s", error)
            return {"status": "stopped", "reason": str(error)}
        return {"status": "success", **report}


@app.task(name="eddie_weather.tasks.backfill", soft_time_limit=1800, time_limit=1900)
def backfill(first_year: int = 1950, max_chunks: int = 1) -> dict:
    """One year of the archive, then one year of soil moisture for the years fetched before it existed."""
    with _locked("rain") as conn:
        if conn is None:
            return _skipped("rain update")
        places = pipeline.load_places(conn)
        report = pipeline.backfill(conn, places, first_year, budget=BUDGET, max_chunks=max_chunks,
                                   checkpoint=conn.commit)
        if report.get("stopped") != "budget":
            report["soil"] = pipeline.fill_soil(conn, places, budget=BUDGET, max_chunks=max_chunks,
                                                checkpoint=conn.commit)
        return {"status": "success", **report}


@app.task(name="eddie_weather.tasks.update_climate", soft_time_limit=3600, time_limit=3700)
def update_climate(max_chunks: Optional[int] = None) -> dict:
    """The climate around 2050 (2026-12-03, eddie_weather.climate): the parts not stored yet,
    once; afterwards a run only checks. Its own lock: the rain updates never wait for it."""
    from eddie_weather import climate  # pylint: disable=import-outside-toplevel

    with _locked("climate") as conn:
        if conn is None:
            return _skipped("climate update")
        return climate.update(conn, budget=BUDGET, checkpoint=conn.commit, max_chunks=max_chunks)


@app.task(name="eddie_weather.tasks.update_stations", soft_time_limit=1800, time_limit=1900)
def update_stations(mode: str = "live") -> dict:
    """Measured rain from the ASTA stations: ``live`` (latest hours), ``recent`` (3 days, for
    corrections), ``backfill`` (the year the service keeps) or ``auto`` (backfill when empty,
    else since the last stored hour)."""
    with _locked("rain") as conn:
        if conn is None:
            return _skipped("rain update")
        places = pipeline.load_places(conn)
        method = pipeline.ensure_measured_method(conn, places)  # recompute if the method changed
        days = 3
        if mode == "auto":
            last = db.last_station_time(conn)
            if last is None:
                mode = "backfill"
            else:
                mode = "recent"
                days = min(stations.HORIZON_DAYS, int((pd.Timestamp.now(tz="UTC") - last).days) + 2)
        try:
            report = pipeline.update_stations(conn, places, mode=mode, days=days)
        except stations.StationError as error:
            conn.rollback()
            log.warning("eddie_weather stations stopped: %s", error)
            return {"status": "stopped", "reason": str(error)}
        return {"status": "success", "mode": mode, "method_change": method, **{k: v for k, v in report.items()}}


@app.task(name="eddie_weather.tasks.rebuild_best", soft_time_limit=3600, time_limit=3700)
def rebuild_best() -> dict:
    """The twin's rain for the years stored before it existed (once; resumes after a stop)."""
    with _locked("rain") as conn:
        if conn is None:
            return _skipped("rain update")
        return {"status": "success", **pipeline.rebuild_best(conn, pipeline.load_places(conn), checkpoint=conn.commit)}


@app.task(name="eddie_weather.tasks.update_flow", soft_time_limit=600, time_limit=660)
def update_flow() -> dict:
    with _locked("flow") as conn:
        if conn is None:
            return _skipped("flow")
        report = pipeline.update_flow(conn, pipeline.load_places(conn))
        return {"status": "success", "gauges": {str(k): v for k, v in report.items()}}


@app.task(name="eddie_weather.tasks.calibrate", soft_time_limit=3600, time_limit=3700)
def calibrate(gauge_id: int, flow_csv: str, iterations: int = 1500) -> dict:
    """Tune the river model for one gauge on a CAMELS-LUX daily file (columns: date and Q in
    m3/s): GR4J with the snow (CemaNeige) since 2026-12-06; then the flow is run forward."""
    from eddie_weather import camels  # pylint: disable=import-outside-toplevel

    observed = camels.read_daily_flow(flow_csv)
    with _locked(f"calibrate-{gauge_id}") as conn:
        if conn is None:
            return _skipped("calibration")
        result = pipeline.calibrate_gauge(conn, pipeline.load_places(conn), gauge_id, observed, iterations=iterations)
    update_flow.delay()
    return {"status": "success", **result}


@app.task(name="eddie_weather.tasks.fit_ratings", soft_time_limit=900, time_limit=960)
def fit_ratings(force: bool = False) -> dict:
    """Fit the rating curves (flow <-> water level) of the gauges that have none yet (all with
    ``force``), turn the model's stored flow into levels and check them against the measured
    ones (Lagloire, 2026-12-07). Run daily: once fitted, it only says so."""
    # The flow's lock: both write the model's levels, never at the same time.
    with _locked("flow") as conn:
        if conn is None:
            return _skipped("flow")
        report = pipeline.fit_ratings(conn, CAMELS_FLOW_DIR, force=force)
        return {"status": "success", "gauges": {str(k): v for k, v in report["gauges"].items()},
                "levels": {str(k): v for k, v in report["levels"].items()}}


# 2026-12-06: the CAMELS-LUX daily files (observed river flow) the river model is tuned on, as
# docker-compose.override.yml mounts the dataset for the worker.
CAMELS_FLOW_DIR = os.environ.get("WEATHER_CAMELS_FLOW_DIR", "/app/data/camels_lux")


@app.task(name="eddie_weather.tasks.calibrate_all", soft_time_limit=600, time_limit=660)
def calibrate_all(force: bool = False, iterations: int = 1500) -> dict:
    """Tune the river model (GR4J with snow) of every gauge not tuned with snow yet, once the
    rain and temperature of 2002-11 to 2021-10 are stored; one task per gauge. Run daily: until
    the history is back it only reports the missing years (2026-12-06)."""
    from eddie_weather import alzette  # pylint: disable=import-outside-toplevel

    with _locked("calibrate-all") as conn:
        if conn is None:
            return _skipped("calibration")
        places = pipeline.load_places(conn)
        models = db.read_models(conn)
        report = {}
        for gauge in alzette.GAUGES:
            model = models.get(gauge.camels_id)
            if model is not None and "ctg" in model["params"] and not force:
                report[gauge.name] = "tuned"
                continue
            gaps = pipeline.calibration_gaps(conn, places, gauge)
            if gaps:
                report[gauge.name] = f"waiting for the rain and temperature of {', '.join(gaps)}"
                continue
            try:
                flow_csv = pipeline.camels_flow_file(CAMELS_FLOW_DIR, gauge.camels_id)
            except FileNotFoundError as error:
                report[gauge.name] = str(error)
                continue
            report[gauge.name] = f"tuning started ({calibrate.delay(gauge.camels_id, flow_csv, iterations).id})"
        return {"status": "success", "gauges": report}


@app.task(name="eddie_weather.tasks.flood_tuning", soft_time_limit=3600, time_limit=3700)
def flood_tuning(gauge_id: int, flow_csv: str, iterations: int = 1500) -> dict:
    """Tune one gauge again with the floods weighing more, as a trial next to the model in use,
    and compare both on the test years (Lagloire, 2026-12-07). Nothing in use changes."""
    from eddie_weather import camels  # pylint: disable=import-outside-toplevel

    observed = camels.read_daily_flow(flow_csv)
    with _locked(f"calibrate-{gauge_id}") as conn:
        if conn is None:
            return _skipped("calibration")
        comparison = pipeline.try_flood_tuning(conn, pipeline.load_places(conn), gauge_id, observed,
                                               iterations=iterations)
    return {"status": "success", **comparison}


@app.task(name="eddie_weather.tasks.flood_tuning_all", soft_time_limit=120, time_limit=180)
def flood_tuning_all(gauge_ids=None, iterations: int = 1500) -> dict:
    """Start the flood trial of every tuned gauge (or of ``gauge_ids``), one task per gauge."""
    from eddie_weather import alzette  # pylint: disable=import-outside-toplevel

    engine = setup_environment.get_database()
    with engine.begin() as conn:
        db.ensure_tables(conn)
        models = db.read_models(conn)
    report = {}
    for gauge in alzette.GAUGES:
        if gauge_ids and gauge.camels_id not in gauge_ids:
            continue
        if gauge.camels_id not in models:
            report[gauge.name] = "not tuned yet"
            continue
        try:
            flow_csv = pipeline.camels_flow_file(CAMELS_FLOW_DIR, gauge.camels_id)
        except FileNotFoundError as error:
            report[gauge.name] = str(error)
            continue
        report[gauge.name] = f"trial started ({flood_tuning.delay(gauge.camels_id, flow_csv, iterations).id})"
    return {"status": "success", "gauges": report}


@app.task(name="eddie_weather.tasks.use_flood_tuning", soft_time_limit=1800, time_limit=1900)
def use_flood_tuning(gauge_ids) -> dict:
    """Make the trials of these gauges the models in use, run their flow again from the start
    (and so their water level), and check the levels against the measured ones again."""
    if not gauge_ids:
        return {"status": "error", "message": 'name the gauges to switch, e.g. {"gauges": [3, 5]}'}
    with _locked("flow") as conn:
        if conn is None:
            return _skipped("flow")
        used = {str(g): pipeline.use_trial(conn, int(g)) for g in gauge_ids}
        flow = pipeline.update_flow(conn, pipeline.load_places(conn))
        levels = pipeline.rebuild_levels(conn, [int(g) for g, text in used.items() if text != "no trial"])
        return {"status": "success", "used": used, "flow": {str(k): v for k, v in flow.items()},
                "levels": {str(k): v["check"] for k, v in levels.items()}}


@app.task(name="eddie_weather.tasks.publish_layers", soft_time_limit=300, time_limit=360)
def publish_layers() -> dict:
    """The weather's map layers in GeoServer (workspace ``weather``): time dimension and colours
    set from the code, so a new installation has them too. Never raises: a GeoServer that is
    not reachable yet is reported, and the next start tries again."""
    try:
        from eddie import geoserver as gs  # pylint: disable=import-outside-toplevel
        from eddie.config import EnvVariable  # pylint: disable=import-outside-toplevel
        from eddie.geoserver.database_layers import MAIN_DB_STORE_NAME  # pylint: disable=import-outside-toplevel
        import requests  # pylint: disable=import-outside-toplevel

        from eddie_weather import geoserver  # pylint: disable=import-outside-toplevel

        engine = setup_environment.get_database()
        with engine.begin() as conn:
            db.ensure_tables(conn)  # the two views the layers are made of
        gs.create_workspace_if_not_exists(geoserver.WORKSPACE)
        gs.create_db_store_if_not_exists(EnvVariable.POSTGRES_DB, geoserver.WORKSPACE, MAIN_DB_STORE_NAME)
        auth = (EnvVariable.GEOSERVER_ADMIN_NAME, EnvVariable.GEOSERVER_ADMIN_PASSWORD)
        report = geoserver.publish(requests, gs.get_geoserver_url(), auth, MAIN_DB_STORE_NAME)
        return {"status": "success", "workspace": geoserver.WORKSPACE, **report}
    except Exception as error:  # pylint: disable=broad-except
        log.warning("eddie_weather: publishing the map layers failed: %s", error)
        return {"status": "failed", "message": str(error)}


AOI_DATASET = "precipitation"


def _to_lonlat(geometry):
    import numpy as np  # pylint: disable=import-outside-toplevel
    import shapely  # pylint: disable=import-outside-toplevel
    from pyproj import Transformer  # pylint: disable=import-outside-toplevel

    to_lonlat = Transformer.from_crs(2169, 4326, always_xy=True)
    return shapely.transform(geometry, lambda xy: np.column_stack(to_lonlat.transform(xy[:, 0], xy[:, 1])))


# Seconds a map request waits for a lock of the AOI module's tables before it gives up.
AOI_LOCK_TIMEOUT = "3s"


def _aoi_area_lonlat():
    """The current reach's precipitation area from Robin's AOI module, in lon/lat, with its scope.

    2026-12-02: read without writing when the area is already built. Resolving marks the area
    as used (an UPDATE of its row), and since precipitation shares its area with the buildings,
    a map request waited for the worker's recompute of a new reach to finish (5 to 9 minutes
    measured on the twin) before it could do so. A plain read never waits. Only an area not
    built yet is resolved (which builds it), and then without waiting more than a few seconds
    for a lock.
    """
    from eddie_aoi.db import get_engine as aoi_engine  # pylint: disable=import-outside-toplevel

    with aoi_engine().connect() as conn:
        scope = _read_built_area(conn)
        if scope is None:
            from eddie_base_data.query import resolve_aoi  # pylint: disable=import-outside-toplevel

            if conn.engine.dialect.name == "postgresql":
                conn.exec_driver_sql(f"SET lock_timeout = '{AOI_LOCK_TIMEOUT}'")
            try:
                scope = resolve_aoi(conn, AOI_DATASET)
                conn.commit()  # the area may just have been built and cached
            finally:
                if conn.engine.dialect.name == "postgresql":
                    conn.rollback()
                    conn.exec_driver_sql("SET lock_timeout = 0")
    return _to_lonlat(scope.geometry), scope


def _read_built_area(conn):
    """The current reach's precipitation area as the AOI module stored it, read only; None when
    it is not built yet (or the module's tables are not there)."""
    from types import SimpleNamespace  # pylint: disable=import-outside-toplevel

    try:
        from eddie_aoi.current import current_reach  # pylint: disable=import-outside-toplevel
        from eddie_aoi.resolver import binding_for  # pylint: disable=import-outside-toplevel
        from eddie_aoi.variant_store import read_variant  # pylint: disable=import-outside-toplevel

        reach_id = current_reach(conn).reach_id
        key = binding_for(AOI_DATASET).key
        cached = read_variant(conn, reach_id, key)
    except Exception as error:  # pylint: disable=broad-except  # resolve() says what is wrong
        log.debug("eddie_weather: no stored AOI area to read (%s)", error)
        conn.rollback()
        return None
    conn.rollback()  # nothing written: end the read
    if cached is None:
        return None
    return SimpleNamespace(reach_id=cached.reach_id, variant_key=cached.variant_key, geometry=cached.geometry,
                           degraded=bool(cached.degraded), degraded_reason=cached.degraded_reason)


@app.task(name="eddie_weather.tasks.derive_precipitation")
def derive_precipitation() -> dict:
    """Robin's AOI follower for precipitation: the latest measured rain over the current reach's
    watersheds, from the map of the 30 ASTA stations (IDW, 1 km cells).

    Answers with the fields his status panel reads: reach_id, variant_key, degraded (with its
    reason) and timestamp; plus the cells, their mean and maximum. Writes nothing but the map's
    newest hour when it is missing, so it may run at any time, next to the other jobs.
    """
    try:
        area, scope = _aoi_area_lonlat()
    except ImportError:
        return {"status": "skipped", "reason": "the AOI module is not installed"}
    engine = setup_environment.get_database()
    with engine.connect() as raw:
        conn = raw.execution_options(isolation_level="READ COMMITTED")
        db.ensure_tables(conn)
        report = pipeline.aoi_rain(conn, pipeline.load_places(conn), area)
        conn.commit()
    return {**report, "reach_id": scope.reach_id, "variant_key": scope.variant_key,
            "degraded": bool(scope.degraded), "degraded_reason": scope.degraded_reason,
            "area_km2": round(scope.geometry.area / 1e6, 1)}


def _has_places() -> bool:
    engine = setup_environment.get_database()
    with engine.begin() as conn:
        db.ensure_tables(conn)
        return bool(db.read_places(conn, "sub_catchment"))


# The CAMELS-LUX gauge catchments as docker-compose.override.yml mounts them for the worker: the
# setup runs from them on the first start (2026-12-05: until the manual POST /weather/run/setup, the
# weather map and series answered "no places yet").
CAMELS_CATCHMENTS = os.environ.get("WEATHER_CAMELS_CATCHMENTS", "/app/data/camels_lux/catchments_CAMELS-LUX.shp")


@signals.worker_ready.connect
def catch_up_on_startup(sender, **_kwargs) -> None:
    """A restarted worker first fills the gap it left: archive, stations, forecast, then flow.
    Without places, it first sets them up from CAMELS_CATCHMENTS when that file is there."""
    chain = catch_up.si() | update_stations.si("auto") | rebuild_best.si() | update_forecast.si() | update_flow.si()
    try:
        if not _has_places():
            if not os.path.isfile(CAMELS_CATCHMENTS):
                log.info("eddie_weather: no places yet and no %s, nothing to catch up", CAMELS_CATCHMENTS)
                return
            log.info("eddie_weather: no places yet: setting them up from %s", CAMELS_CATCHMENTS)
            chain = setup_places.si(CAMELS_CATCHMENTS, "gauge_id") | chain
    except Exception as error:  # pylint: disable=broad-except
        log.warning("eddie_weather: startup check failed: %s", error)
        return
    chain.apply_async()
    publish_layers.delay()  # on its own: a GeoServer not up yet must not stop the chain
    update_climate.apply_async(countdown=120)  # 2026-12-03: once, after the catch-up has its calls


app.conf.beat_schedule.update({
    # 2026-12-06: the river model with snow, tuned once the history 2002-2021 is back.
    "eddie-weather-calibrate-daily": {
        "task": "eddie_weather.tasks.calibrate_all",
        "schedule": crontab(hour=5, minute=10),
        "options": {"expires": 7200},
    },
    # 2026-12-03: the climate around 2050, fetched once; the daily run goes on where the call
    # budget stopped it, and only checks afterwards.
    "eddie-weather-climate-daily": {
        "task": "eddie_weather.tasks.update_climate",
        "schedule": crontab(hour=4, minute=25),
        "options": {"expires": 7200},
    },
    "eddie-weather-forecast-hourly": {
        "task": "eddie_weather.tasks.update_forecast",
        "schedule": crontab(minute=20),
        "options": {"expires": 1800},
    },
    "eddie-weather-ratings-daily": {
        "task": "eddie_weather.tasks.fit_ratings",
        "schedule": crontab(hour=5, minute=40),
        "options": {"expires": 3600},
    },
    "eddie-weather-flow-hourly": {
        "task": "eddie_weather.tasks.update_flow",
        "schedule": crontab(minute=35),
        "options": {"expires": 1800},
    },
    "eddie-weather-backfill-hourly": {
        "task": "eddie_weather.tasks.backfill",
        "schedule": crontab(minute=45),
        "kwargs": {"max_chunks": 1},
        "options": {"expires": 1800},
    },
    # 2026-12-02: every 15 minutes (was hourly at :10). The live service gives only the newest
    # hour and the hourly archive is about a day behind, so one missed request (a restart, the
    # service not answering) left an hour empty until the next morning; now the next request,
    # 15 minutes later, still gets it, and a new hour is shown soon after ASTA publishes it.
    # Each value is still one hour of rain: the stations give hourly totals.
    "eddie-weather-stations-live-15min": {
        "task": "eddie_weather.tasks.update_stations",
        "schedule": crontab(minute="5,20,35,50"),
        "kwargs": {"mode": "live"},
        "options": {"expires": 600},
    },
    "eddie-weather-stations-recent-daily": {
        "task": "eddie_weather.tasks.update_stations",
        "schedule": crontab(hour=6, minute=50),
        "kwargs": {"mode": "recent"},
        "options": {"expires": 3600 * 6},
    },
    "eddie-weather-catch-up-daily": {
        "task": "eddie_weather.tasks.catch_up",
        "schedule": crontab(hour=7, minute=10),
        "options": {"expires": 3600 * 6},
    },
})
