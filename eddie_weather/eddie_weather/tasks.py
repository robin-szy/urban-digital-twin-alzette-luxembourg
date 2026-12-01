"""Celery tasks of the weather module and their schedule. The only file that imports ``eddie``.

Schedule (UTC):

* every hour at :10 - ASTA stations, latest hours (measured);
* every hour at :20 - ICON forecast, last week to a week ahead (provisional);
* every hour at :35 - river flow of the tuned gauges;
* every hour at :45 - one year of the reanalysis backfill, then one year of soil moisture for
  the years fetched before it was added, while the daily budget allows;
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
    """Tune GR4J for one gauge on a CAMELS-LUX daily file (columns: date and Q in m3/s)."""
    from eddie_weather import camels  # pylint: disable=import-outside-toplevel

    observed = camels.read_daily_flow(flow_csv)
    with _locked(f"calibrate-{gauge_id}") as conn:
        if conn is None:
            return _skipped("calibration")
        return {"status": "success", **pipeline.calibrate_gauge(conn, pipeline.load_places(conn), gauge_id,
                                                                observed, iterations=iterations)}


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


def _aoi_area_lonlat():
    """The current reach's precipitation area from Robin's AOI module, in lon/lat, with its scope."""
    from eddie_aoi.db import get_engine as aoi_engine  # pylint: disable=import-outside-toplevel
    from eddie_base_data.query import resolve_aoi  # pylint: disable=import-outside-toplevel
    import numpy as np  # pylint: disable=import-outside-toplevel
    import shapely  # pylint: disable=import-outside-toplevel
    from pyproj import Transformer  # pylint: disable=import-outside-toplevel

    with aoi_engine().connect() as conn:
        scope = resolve_aoi(conn, AOI_DATASET)
        conn.commit()  # the area may just have been built and cached
    to_lonlat = Transformer.from_crs(2169, 4326, always_xy=True)
    return shapely.transform(scope.geometry, lambda xy: np.column_stack(to_lonlat.transform(xy[:, 0], xy[:, 1]))), scope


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


@signals.worker_ready.connect
def catch_up_on_startup(sender, **_kwargs) -> None:
    """A restarted worker first fills the gap it left: archive, stations, forecast, then flow."""
    try:
        if not _has_places():
            log.info("eddie_weather: no places yet, nothing to catch up")
            return
    except Exception as error:  # pylint: disable=broad-except
        log.warning("eddie_weather: startup check failed: %s", error)
        return
    (catch_up.si() | update_stations.si("auto") | rebuild_best.si() | update_forecast.si() | update_flow.si()).apply_async()
    publish_layers.delay()  # on its own: a GeoServer not up yet must not stop the chain


app.conf.beat_schedule.update({
    "eddie-weather-forecast-hourly": {
        "task": "eddie_weather.tasks.update_forecast",
        "schedule": crontab(minute=20),
        "options": {"expires": 1800},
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
    "eddie-weather-stations-live-hourly": {
        "task": "eddie_weather.tasks.update_stations",
        "schedule": crontab(minute=10),
        "kwargs": {"mode": "live"},
        "options": {"expires": 1800},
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
