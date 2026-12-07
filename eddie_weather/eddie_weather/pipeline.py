"""The work the scheduled tasks do, without Celery: set up, fill, keep up to date, model.

Every step reads what is already stored and continues from there, so a restart, a missed
night or a new deployment only makes the next run longer (catch-up), never wrong:

* :func:`setup_places` - sub-catchments from the gauge catchments, with their grid weights.
* :func:`backfill` - reanalysis (ERA5 rain, ERA5-Land temperature and soil moisture), one calendar year per chunk, logged, within the call budget.
* :func:`fill_soil` - soil moisture for the years fetched before it was added, newest first.
* :func:`catch_up` - reanalysis from the last final hour to the newest day of the archive.
* :func:`update_forecast` - ICON values for the last week and the coming one (provisional).
* :func:`rollup` - day, month, season and year values from the hourly ones.
* :func:`calibrate_gauge` and :func:`update_flow` - GR4J river flow, final then provisional.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
import shapely
import sqlalchemy as sa
from shapely.geometry import mapping, shape
from shapely.geometry.base import BaseGeometry
from sqlalchemy.engine import Connection

from eddie_weather import alzette, catchment, db, hydro, rating, sources, stations

log = logging.getLogger(__name__)

UNITS = {"rain": "mm", "temperature": "degC", "flow": "m3/s", "rain_measured": "mm", "rain_best": "mm",
         "station_coverage": "share", "soil_moisture": "mm", "snow_pack": "mm", "model_soil": "share",
         "river_level": "cm"}
HOW = {"rain": "sum", "temperature": "mean", "rain_measured": "sum", "rain_best": "sum", "station_coverage": "mean",
       "soil_moisture": "mean", "snow_pack": "mean", "model_soil": "mean", "river_level": "mean"}

# What each stored series is (the API and the map say it with every value):
#   rain           - model rain: ERA5 (final) or ICON (provisional); what the river model uses
#   rain_measured  - rain from the ASTA stations, IDW over each area (Lagloire's validated settings)
#   rain_best      - the twin's rain: measured where the stations cover the area, else rain
#   soil_moisture  - water in the top metre of soil (mm), ERA5-Land; no forecast, about 5 days old
BEST_SOURCES = {db.MEASURED: stations.SOURCE, db.FINAL: sources.ARCHIVE_SOURCES["rain"],
                db.PROVISIONAL: sources.FORECAST_SOURCE}


def _period_source(variable: str, quality: str) -> str:
    """Label of the source of a total (day to year) of ``variable`` with ``quality``."""
    if variable == "soil_moisture":  # ERA5-Land only, also for a period not complete yet
        return sources.ARCHIVE_SOURCES[variable]
    if variable in ("rain", "temperature"):
        return sources.ARCHIVE_SOURCES[variable] if quality == db.FINAL else f"{sources.ARCHIVE_SOURCES[variable]} and ICON"
    if variable in ("rain_measured", "station_coverage"):
        return stations.SOURCE
    return {db.MEASURED: stations.SOURCE, db.FINAL: f"{stations.SOURCE}, else {sources.ARCHIVE_SOURCES['rain']}"}.get(
        quality, f"{stations.SOURCE}, else {sources.ARCHIVE_SOURCES['rain']}, else ICON")
ROLLUP_LEVELS = ("day", "month", "season", "year")
KEEP_15MIN_DAYS = 7
FLOW_SOURCE = "GR4J (tuned on CAMELS-LUX) on ERA5 rain"
FLOW_SOURCE_PROVISIONAL = "GR4J on ICON forecast"
# 2026-12-07: the model's flow turned into a water level at the gauge's level station.
LEVEL_SOURCE = "river model flow through the rating curve (CAMELS-LUX flow x AGE levels)"
# 2026-12-06: with the snow (CemaNeige) the model's other daily outputs are kept too, per gauge
# catchment: the snow on the ground and how full the model's soil store is. Not shown on the map:
# they explain the flow and feed the "wetter / drier than usual" line.
SNOW_SOURCE = "CemaNeige (with GR4J, tuned on CAMELS-LUX)"
BACKFILL_JOB = "archive"
SOIL_JOB = "soil"
FAR_FUTURE = pd.Timestamp("2200-01-01", tz="UTC")


# --- places -------------------------------------------------------------------------------

def setup_places(conn: Connection, catchments_by_gauge: Mapping[int, BaseGeometry],
                 step_deg: float = catchment.ERA5_LAND_STEP_DEG) -> catchment.Places:
    """Store the sub-catchments (with grid weights) and the gauge catchments of the Alzette."""
    wholes = {g.place_id: catchments_by_gauge[g.camels_id] for g in alzette.GAUGES}
    upstream = {g.place_id: [alzette.BY_ID[u].place_id for u in g.upstream] for g in alzette.GAUGES}
    subs = catchment.sub_catchments(wholes, upstream)
    places = catchment.Places.build(subs, step_deg)
    rows = []
    for i, gauge in enumerate(alzette.GAUGES):
        rows.append({"place_id": gauge.place_id, "name": f"{gauge.name} (between gauges)", "kind": "sub_catchment",
                     "gauge_id": gauge.camels_id, "area_km2": float(places.area_km2[i]),
                     "geojson": mapping(subs[gauge.place_id]),
                     "weights": {"points": [list(p) for p in places.points], "weights": places.weights[i].tolist()}})
        rows.append({"place_id": gauge.catchment_id, "name": f"Alzette at {gauge.name}", "kind": "gauge_catchment",
                     "gauge_id": gauge.camels_id, "area_km2": catchment.area_km2(wholes[gauge.place_id]),
                     "geojson": mapping(wholes[gauge.place_id]), "weights": None})
    db.upsert_places(conn, rows)
    return places


def load_places(conn: Connection) -> catchment.Places:
    """The sub-catchments and their weights, as stored by :func:`setup_places`."""
    rows = db.read_places(conn, "sub_catchment")
    if not rows:
        raise LookupError("no places yet: run the setup with the catchment outlines first")
    points = [tuple(p) for p in rows[0]["weights"]["points"]]
    return catchment.Places(names=[r["place_id"] for r in rows],
                            area_km2=np.array([r["area_km2"] for r in rows]),
                            points=points, weights=np.array([r["weights"]["weights"] for r in rows]))


def _sub_ids_above(gauge: alzette.Gauge) -> List[str]:
    return [alzette.BY_ID[g].place_id for g in alzette.upstream_of(gauge.camels_id)]


# --- storing and rolling up ---------------------------------------------------------------

def store(conn: Connection, places: catchment.Places, by_point: Mapping[str, pd.DataFrame], level: str,
          quality: str, source) -> Dict[str, int]:
    """Values per grid point -> values per sub-catchment, stored at ``level``.

    ``source`` is one label, or a label per variable.
    """
    written = {}
    for variable, frame in by_point.items():
        if frame.empty:
            continue
        averaged = pd.DataFrame(places.average(frame.to_numpy()), index=frame.index, columns=places.names)
        label = source[variable] if isinstance(source, Mapping) else source
        written[variable] = db.write_values(conn, averaged, variable, level, UNITS[variable], quality, label)
    return written


def _local_year_bounds(start: pd.Timestamp, end: pd.Timestamp) -> Tuple[pd.Timestamp, pd.Timestamp]:
    """From the start of the (meteorological) year of ``start`` to the end of the year of ``end``.

    Winter starts on 1 December, so the window opens a month earlier than 1 January.
    """
    tz = catchment.LOCAL_TIME_ZONE
    first = pd.Timestamp(year=start.tz_convert(tz).year - 1, month=12, day=1).tz_localize(tz)
    last = pd.Timestamp(year=end.tz_convert(tz).year + 1, month=1, day=1).tz_localize(tz)
    return first.tz_convert("UTC"), last.tz_convert("UTC")


def rollup(conn: Connection, places: catchment.Places, variable: str, start, end) -> int:
    """Recompute day to year values of the periods touched by [start, end), from the hours.

    A period takes the lowest quality of its hours (measured > final > provisional), and is
    provisional while it is not complete. The gauge catchments get the area-weighted mean of
    the sub-catchments above them. Totals are recomputed whole, so they always match their hours.
    """
    first, last = _local_year_bounds(pd.Timestamp(start), pd.Timestamp(end))
    long = db.read_values(conn, places.names, variable, "hour", first, last)
    if long.empty:
        return 0
    values = db.wide(long, places.names)
    rank = long.assign(r=long["quality"].map(db.QUALITY_RANK).astype(float)) \
        .pivot(index="time_utc", columns="place_id", values="r").reindex(columns=places.names)
    series_by_place = {name: (values[name], rank[name]) for name in places.names}
    for gauge in alzette.GAUGES:
        subs = _sub_ids_above(gauge)
        if all(s in values for s in subs):
            block = values[subs]
            combined = pd.Series(places.combine(subs, block.to_numpy()), index=block.index)
            combined[block.isna().any(axis=1)] = np.nan
            series_by_place[gauge.catchment_id] = (combined, rank[subs].min(axis=1))
    touched_from = pd.Timestamp(start).tz_convert("UTC") if pd.Timestamp(start).tzinfo else pd.Timestamp(start).tz_localize("UTC")
    written = 0
    for level in ROLLUP_LEVELS:
        table, quality, flags = {}, {}, {}
        for name, (series, ranks) in series_by_place.items():
            series = series.dropna()
            if series.empty:
                continue
            agg = catchment.aggregate(series, level, HOW[variable], step_minutes=60)
            low = catchment.aggregate(ranks.reindex(series.index), level, "min", step_minutes=60)["value"].to_numpy()
            complete = agg["complete"].to_numpy()
            period_rank = np.where(complete, low, np.minimum(low, db.QUALITY_RANK[db.PROVISIONAL]))
            ends = agg["start"].shift(-1).fillna(FAR_FUTURE)
            keep = (ends > touched_from).to_numpy()
            index = pd.DatetimeIndex(agg["start"][keep])
            table[name] = pd.Series(agg["value"].to_numpy()[keep], index=index)
            quality[name] = pd.Series([db.RANK_QUALITY[int(r)] for r in period_rank[keep]], index=index)
            flags[name] = pd.Series(complete[keep], index=index)
        frame = pd.DataFrame(table)
        if frame.empty:
            continue
        qualities = pd.DataFrame(quality).reindex(frame.index)
        labels = qualities.apply(lambda col: col.map(lambda q: _period_source(variable, q) if isinstance(q, str) else None))
        written += db.write_values(conn, frame, variable, level, UNITS[variable], qualities, labels,
                                   complete=pd.DataFrame(flags).reindex(frame.index).fillna(False), overwrite=True)
    return written


# --- archive ------------------------------------------------------------------------------

def _years_in_order(first_year: int, last_year: int, model_from: int = 2002) -> List[int]:
    """Years the model needs first (from ``model_from`` up), then the older ones backwards."""
    recent = list(range(max(first_year, model_from), last_year + 1))
    older = list(range(min(model_from, last_year + 1) - 1, first_year - 1, -1))
    return recent + older


def fetch_archive(conn: Connection, places: catchment.Places, start: dt.date, end: dt.date,
                  fetch=None, budget: Optional[sources.CallBudget] = None, today: Optional[dt.date] = None,
                  variables: Sequence[str] = sources.ARCHIVE_VARIABLES) -> int:
    frames = sources.archive_hourly(places.points, start, end, variables=variables, fetch=fetch,
                                    budget=budget, today=today)
    written = store(conn, places, frames, "hour", db.FINAL, sources.ARCHIVE_SOURCES)
    for variable, frame in frames.items():
        if not frame.empty:
            rollup(conn, places, variable, frame.index.min(), frame.index.max() + pd.Timedelta(hours=1))
    rain = frames.get("rain")
    if rain is not None and not rain.empty:
        update_best(conn, places, rain.index.min(), rain.index.max() + pd.Timedelta(hours=1))
    return sum(written.values())


def _save(checkpoint: Optional[Callable[[], None]]) -> None:
    if checkpoint is not None:
        checkpoint()


def _fetch_by_month(conn: Connection, places: catchment.Places, start: dt.date, end: dt.date, fetch,
                    budget: Optional[sources.CallBudget], today: Optional[dt.date],
                    checkpoint: Optional[Callable[[], None]],
                    variables: Sequence[str] = sources.ARCHIVE_VARIABLES) -> int:
    """Fetch and store month by month, saving after each: a dropped connection loses one month only."""
    rows = 0
    for first, last in sources.split_months(start, end):
        rows += fetch_archive(conn, places, first, last, fetch, budget, today, variables)
        _save(checkpoint)
    return rows


def backfill(conn: Connection, places: catchment.Places, first_year: int = 1950, fetch=None,
             budget: Optional[sources.CallBudget] = None, max_chunks: Optional[int] = None,
             today: Optional[dt.date] = None, checkpoint: Optional[Callable[[], None]] = None) -> dict:
    """Fill the archive one calendar year at a time; stops cleanly when the day's budget is spent.

    The current year is logged as done up to the newest day of the archive; the days that
    follow are the catch-up's job. ``checkpoint`` (for example the connection's commit) is
    called after each month, so the months already fetched are kept if a later one fails.
    """
    today = today or dt.datetime.now(dt.timezone.utc).date()
    latest = today - dt.timedelta(days=sources.ARCHIVE_LAG_DAYS)
    done = db.done_chunks(conn, BACKFILL_JOB)
    report = {"done": [], "failed": [], "stopped": None}
    for year in _years_in_order(first_year, latest.year):
        if str(year) in done:
            continue
        if max_chunks is not None and len(report["done"]) + len(report["failed"]) >= max_chunks:
            report["stopped"] = "chunk limit"
            break
        start, end = dt.date(year, 1, 1), min(dt.date(year, 12, 31), latest)
        db.mark_job(conn, BACKFILL_JOB, str(year), "running")
        _save(checkpoint)
        try:
            rows = _fetch_by_month(conn, places, start, end, fetch, budget, today, checkpoint)
        except sources.SourceError as error:
            db.mark_job(conn, BACKFILL_JOB, str(year), "failed", message=str(error))
            _save(checkpoint)
            if "budget" in str(error):
                report["stopped"] = "budget"
                break
            report["failed"].append(year)
            continue
        db.mark_job(conn, BACKFILL_JOB, str(year), "done", rows=rows, message=f"{start} to {end}")
        if "soil_moisture" in sources.ARCHIVE_VARIABLES:  # fetched with the year: nothing left to fill
            db.mark_job(conn, SOIL_JOB, str(year), "done", message=f"{start} to {end}, with the archive")
        _save(checkpoint)
        report["done"].append(year)
    return report


def fill_soil(conn: Connection, places: catchment.Places, fetch=None, budget: Optional[sources.CallBudget] = None,
              max_chunks: Optional[int] = 1, today: Optional[dt.date] = None,
              checkpoint: Optional[Callable[[], None]] = None) -> dict:
    """Soil moisture for the years the archive fetched before it was added, newest year first.

    Only ERA5-Land is asked for (the soil layers alone), so a year costs about three quarters
    of a full archive year. A year the backfill has not reached yet is left to the backfill,
    which fetches soil moisture with the rest. Stops cleanly when the day's budget is spent.
    """
    today = today or dt.datetime.now(dt.timezone.utc).date()
    latest = today - dt.timedelta(days=sources.ARCHIVE_LAG_DAYS)
    fetched = db.done_chunks(conn, BACKFILL_JOB)
    filled = db.done_chunks(conn, SOIL_JOB)
    waiting = sorted((int(y) for y in fetched - filled if y.isdigit()), reverse=True)
    report = {"done": [], "stopped": None, "waiting": len(waiting)}
    for year in waiting:
        if max_chunks is not None and len(report["done"]) >= max_chunks:
            report["stopped"] = "chunk limit"
            break
        start, end = dt.date(year, 1, 1), min(dt.date(year, 12, 31), latest)
        db.mark_job(conn, SOIL_JOB, str(year), "running")
        _save(checkpoint)
        try:
            rows = _fetch_by_month(conn, places, start, end, fetch, budget, today, checkpoint, ("soil_moisture",))
        except sources.SourceError as error:
            db.mark_job(conn, SOIL_JOB, str(year), "failed", message=str(error))
            _save(checkpoint)
            report["stopped"] = "budget" if "budget" in str(error) else str(error)
            break
        db.mark_job(conn, SOIL_JOB, str(year), "done", rows=rows, message=f"{start} to {end}")
        _save(checkpoint)
        report["done"].append(year)
    report["waiting"] -= len(report["done"])
    return report


def catch_up(conn: Connection, places: catchment.Places, fetch=None, budget: Optional[sources.CallBudget] = None,
             today: Optional[dt.date] = None, max_days: int = 366,
             checkpoint: Optional[Callable[[], None]] = None) -> dict:
    """Reanalysis from the day of the last final hour to the newest day of the archive.

    Runs after every restart and once a day; the day of the last final hour is fetched again
    in case it was partial. With nothing stored yet, only the last ``max_days`` are fetched
    (the older years are the backfill's job).
    """
    today = today or dt.datetime.now(dt.timezone.utc).date()
    latest = today - dt.timedelta(days=sources.ARCHIVE_LAG_DAYS)
    last = db.last_time(conn, "rain", "hour", db.FINAL)
    start = last.date() if last is not None else latest - dt.timedelta(days=max_days - 1)
    start = max(start, latest - dt.timedelta(days=max_days - 1))
    if start > latest:
        return {"from": None, "to": None, "rows": 0}
    rows = _fetch_by_month(conn, places, start, latest, fetch, budget, today, checkpoint)
    return {"from": start.isoformat(), "to": latest.isoformat(), "rows": rows}


# --- forecast -----------------------------------------------------------------------------

def update_forecast(conn: Connection, places: catchment.Places, fetch=None,
                    budget: Optional[sources.CallBudget] = None, now: Optional[pd.Timestamp] = None,
                    past_days: int = 7, forecast_days: int = 7) -> dict:
    """ICON values from a week ago to a week ahead, provisional (final values are kept).

    The week back covers the days the reanalysis has not reached yet, even after a restart.
    """
    now = now or pd.Timestamp.now(tz="UTC")
    answer = sources.forecast(places.points, past_days, forecast_days, fetch=fetch, budget=budget)
    rows = store(conn, places, answer["15min"], "15min", db.PROVISIONAL, sources.FORECAST_SOURCE)
    hourly = store(conn, places, answer["hour"], "hour", db.PROVISIONAL, sources.FORECAST_SOURCE)
    for variable, frame in answer["hour"].items():
        if not frame.empty:
            rollup(conn, places, variable, frame.index.min(), frame.index.max() + pd.Timedelta(hours=1))
    rain = answer["hour"].get("rain")
    if rain is not None and not rain.empty:
        update_best(conn, places, rain.index.min(), rain.index.max() + pd.Timedelta(hours=1))
    dropped = db.delete_values(conn, "15min", now - pd.Timedelta(days=KEEP_15MIN_DAYS))
    return {"15min": rows, "hour": hourly, "dropped_15min": dropped}


# --- measured rain and the twin's rain ------------------------------------------------------

def place_geometries(conn: Connection, kind: str = "sub_catchment") -> Dict[str, BaseGeometry]:
    return {r["place_id"]: shape(r["geojson"]) for r in db.read_places(conn, kind)}


def _basin_bounds(geometries: Mapping[str, BaseGeometry]) -> Tuple[float, float, float, float]:
    bounds = np.array([g.bounds for g in geometries.values()])
    return float(bounds[:, 0].min()), float(bounds[:, 1].min()), float(bounds[:, 2].max()), float(bounds[:, 3].max())


def store_stations(conn: Connection, parsed: stations.Parsed, geometries: Mapping[str, BaseGeometry]) -> dict:
    """Keep the stations that can serve the basin (within 15 km of it) and their hourly rain."""
    sites = stations.near(parsed.stations, _basin_bounds(geometries))
    db.upsert_station_sites(conn, sites, "ASTA")
    kept = parsed.values[parsed.values["station_id"].isin(set(sites["station_id"]))]
    rows = db.write_station_values(conn, kept, "rain", stations.SOURCE)
    span = (kept["start_utc"].min(), kept["start_utc"].max() + pd.Timedelta(hours=1)) if len(kept) else (None, None)
    return {"stations": len(sites), "values": rows, "anomalies": parsed.anomalies, "from": span[0], "to": span[1]}


def update_measured(conn: Connection, places: catchment.Places, start, end,
                    geometries: Optional[Mapping[str, BaseGeometry]] = None) -> int:
    """Rain of each sub-catchment from the stations (IDW, the mean of its 1 km points), and its coverage.

    The measured values of these hours are replaced whole: an hour that no longer has a value
    (a station corrected or removed) does not keep an old one.
    """
    geometries = geometries or place_geometries(conn)
    sites = db.read_station_sites(conn)
    values = db.read_station_values(conn, "rain", start, end, list(sites["station_id"]))
    if sites.empty or values.empty:
        return 0
    areas = catchment.StationAreas.build({n: geometries[n] for n in places.names}, sites)
    rain, coverage = areas.average(values)
    span_end = values.index.max() + pd.Timedelta(hours=1)
    for variable in ("rain_measured", "station_coverage"):
        db.delete_variable(conn, variable, "hour", values.index.min(), span_end)
    written = db.write_values(conn, rain, "rain_measured", "hour", "mm", db.MEASURED, stations.SOURCE, overwrite=True)
    db.write_values(conn, coverage, "station_coverage", "hour", "share", db.MEASURED, stations.SOURCE, overwrite=True)
    rollup(conn, places, "rain_measured", values.index.min(), values.index.max() + pd.Timedelta(hours=1))
    return written


def update_best(conn: Connection, places: catchment.Places, start, end) -> int:
    """The twin's rain: measured where the stations cover the area, else the model (final, else forecast)."""
    model = db.read_values(conn, places.names, "rain", "hour", start, end)
    measured = db.read_values(conn, places.names, "rain_measured", "hour", start, end)
    if model.empty and measured.empty:
        return 0
    m_values, m_quality = db.wide(model, places.names), _wide_text(model, "quality", places.names)
    s_values = db.wide(measured, places.names)
    index = m_values.index.union(s_values.index)
    m_values, m_quality, s_values = m_values.reindex(index), m_quality.reindex(index), s_values.reindex(index)
    use_station = s_values.notna()
    best = s_values.where(use_station, m_values)
    quality = m_quality.where(~use_station, db.MEASURED)
    labels = quality.apply(lambda col: col.map(lambda q: BEST_SOURCES.get(q) if isinstance(q, str) else None))
    written = db.write_values(conn, best, "rain_best", "hour", "mm", quality, labels, overwrite=True)
    rollup(conn, places, "rain_best", index.min(), index.max() + pd.Timedelta(hours=1))
    return written


BEST_JOB = "best"
METHOD_JOB = "measured_method"


def ensure_measured_method(conn: Connection, places: catchment.Places) -> Optional[dict]:
    """If the stored measured rain was made by another method, recompute it all from the stored
    station values (no download), then the twin's rain of those hours. Nothing to do otherwise."""
    current = catchment.MEASURED_METHOD
    stored = {j["chunk"]: j for j in db.read_jobs(conn) if j["job"] == METHOD_JOB}.get("current")
    if stored and stored.get("message") == current:
        return None
    first, last = db.station_span(conn)
    report = {"method": current, "previous": stored.get("message") if stored else None, "hours": 0}
    if first is not None:
        end = last + pd.Timedelta(hours=1)
        for variable in ("rain_measured", "station_coverage"):
            db.delete_variable(conn, variable)  # every level: no total of the old method survives
        report["hours"] = update_measured(conn, places, first, end)
        update_best(conn, places, first, end)
    db.mark_job(conn, METHOD_JOB, "current", "done", rows=report["hours"], message=current)
    return report


def rebuild_best(conn: Connection, places: catchment.Places, checkpoint: Optional[Callable[[], None]] = None,
                 max_years: Optional[int] = None) -> dict:
    """Compute the twin's rain for every calendar year of model rain already stored, once.

    New hours get their twin's rain as they arrive; this fills the years stored before the
    twin's rain existed. Logged per year (job "best"), so it resumes after a stop. A year
    without model rain yet is left for the backfill, which computes it when it fetches it.
    """
    first = db.last_time(conn, "rain", "hour", first=True)
    last = db.last_time(conn, "rain", "hour")
    report = {"done": [], "empty": []}
    if first is None:
        return report
    done = db.done_chunks(conn, BEST_JOB)
    tz = catchment.LOCAL_TIME_ZONE
    for year in range(first.tz_convert(tz).year, last.tz_convert(tz).year + 1):
        if str(year) in done:
            continue
        if max_years is not None and len(report["done"]) >= max_years:
            break
        start = pd.Timestamp(year=year, month=1, day=1).tz_localize(tz).tz_convert("UTC")
        end = pd.Timestamp(year=year + 1, month=1, day=1).tz_localize(tz).tz_convert("UTC")
        rows = update_best(conn, places, start, end)
        if rows:
            db.mark_job(conn, BEST_JOB, str(year), "done", rows=rows)
            report["done"].append(year)
        else:
            report["empty"].append(year)
        _save(checkpoint)
    return report


def _wide_text(frame: pd.DataFrame, column: str, places: Sequence[str]) -> pd.DataFrame:
    if frame.empty:
        return pd.DataFrame(index=pd.DatetimeIndex([], tz="UTC"), columns=list(places), dtype=object)
    return frame.pivot(index="time_utc", columns="place_id", values=column).reindex(columns=list(places))


def update_stations(conn: Connection, places: catchment.Places, mode: str = "live", days: int = 3,
                    fetch=None, now: Optional[pd.Timestamp] = None) -> dict:
    """Fetch the stations (``live``: latest hours; ``recent``: last ``days``; ``backfill``: the year
    the service keeps), store them, then recompute the measured and the twin's rain of those hours."""
    now = (now or pd.Timestamp.now(tz="UTC")).to_pydatetime()
    geometries = place_geometries(conn)
    if mode == "live":
        parsed = stations.fetch_live(fetch=fetch)
    else:
        span = stations.HORIZON_DAYS if mode == "backfill" else days
        parsed = stations.fetch_hourly(now - dt.timedelta(days=span), now, fetch=fetch)
    report = store_stations(conn, parsed, geometries)
    if report["from"] is not None:
        report["measured"] = update_measured(conn, places, report["from"], report["to"], geometries)
        report["best"] = update_best(conn, places, report["from"], report["to"])
        # The map of measured rain is kept for the recent days only (older days on request).
        recent = max(pd.Timestamp(report["from"]), pd.Timestamp(now) - pd.Timedelta(days=GRID_RECENT_DAYS))
        if recent < pd.Timestamp(report["to"]):
            report["map"] = update_grid(conn, places, recent, report["to"], geometries)["values"]
        report["map_trimmed"] = trim_grid(conn, pd.Timestamp(now))
        report["from"], report["to"] = report["from"].isoformat(), report["to"].isoformat()
    return report


# --- the map of measured rain ----------------------------------------------------------------
#
# The same IDW, on the same fixed 1 km cells, as the measured rain of the areas: an area's
# value is the mean of the map's cells inside it. Kept for the last GRID_RECENT_DAYS days
# (updated with the stations) and for the days someone asked for (GRID_KEEP_ASKED_DAYS); any
# other day of the stations' year is drawn in about a second when asked for.

GRID_RECENT_DAYS = 7
GRID_KEEP_ASKED_DAYS = 60
GRID_JOB = "map_day"


def _station_areas(conn: Connection, places: catchment.Places,
                   geometries: Optional[Mapping[str, BaseGeometry]] = None) -> Tuple[catchment.StationAreas, pd.DataFrame]:
    geometries = geometries or place_geometries(conn)
    sites = db.read_station_sites(conn)
    return catchment.StationAreas.build({n: geometries[n] for n in places.names}, sites), sites


def update_grid(conn: Connection, places: catchment.Places, start, end,
                geometries: Optional[Mapping[str, BaseGeometry]] = None) -> dict:
    """Draw the map of measured rain for the hours [start, end) from the stored station values."""
    areas, sites = _station_areas(conn, places, geometries)
    values = db.read_station_values(conn, "rain", start, end, list(sites["station_id"]))
    if sites.empty or values.empty:
        return {"hours": 0, "cells": len(areas.cells), "values": 0}
    if db.grid_cell_ids(conn) != sorted(areas.cells["cell_id"]):
        db.replace_grid_cells(conn, areas.cells)
    rain, used = areas.cell_values(values)
    return {"hours": len(rain), "cells": len(areas.cells), "values": db.write_grid_values(conn, rain, used)}


def local_day(day) -> Tuple[pd.Timestamp, pd.Timestamp]:
    """A Luxembourg calendar day as UTC [start, end): 23, 24 or 25 hours."""
    first = pd.Timestamp(pd.Timestamp(day).date()).tz_localize(catchment.LOCAL_TIME_ZONE)
    following = (first + pd.Timedelta(days=1, hours=3)).normalize()
    return first.tz_convert("UTC"), following.tz_convert("UTC")


def prepare_grid_day(conn: Connection, places: catchment.Places, day) -> dict:
    """Make sure the map of measured rain has a (Luxembourg) day; draws it if it is missing.

    ``status``: ``cached`` (it was there), ``ready`` (drawn now) or ``no_data`` (no station
    measured that day: the stations' service keeps 366 days, and older days have the
    sub-catchments' values only).
    """
    start, end = local_day(day)
    return prepare_grid_period(conn, places, start, end, pd.Timestamp(day).date().isoformat())


def prepare_grid_period(conn: Connection, places: catchment.Places, start, end, date: str) -> dict:
    """Make sure the map of measured rain has the hours [start, end) (UTC); draws the missing ones.

    ``date`` is the calendar day the period belongs to: the map keeps it GRID_KEEP_ASKED_DAYS
    days. Same answers as :func:`prepare_grid_day`.
    """
    start, end = pd.Timestamp(start), pd.Timestamp(end)
    start = start.tz_localize("UTC") if start.tzinfo is None else start.tz_convert("UTC")
    end = end.tz_localize("UTC") if end.tzinfo is None else end.tz_convert("UTC")
    sites = db.read_station_sites(conn)
    values = db.read_station_values(conn, "rain", start, end, list(sites["station_id"]))
    hours = int(values.notna().any(axis=1).sum()) if not values.empty else 0
    answer = {"date": date, "start": start.isoformat(), "end": end.isoformat(), "layer": db.RAIN_MAP_VIEW}
    if hours == 0:
        return dict(answer, status="no_data", timestamps=0,
                    message=f"No station measured rain on {date}: the map of measured rain covers the "
                            "stations' last 366 days; the sub-catchments have values for every day.")
    if db.grid_hours(conn, start, end) >= hours:
        status = "cached"
    else:
        update_grid(conn, places, start, end)
        status = "ready"
    db.mark_job(conn, GRID_JOB, date, "done", rows=hours, message=f"{start.isoformat()} to {end.isoformat()}")
    return dict(answer, status=status, timestamps=db.grid_hours(conn, start, end))


def aoi_rain(conn: Connection, places: catchment.Places, area: BaseGeometry, hour=None) -> dict:
    """The latest measured rain over an area (lon/lat), from the map's 1 km cells reaching into it
    (the mean weighted by each cell's part inside the area).

    What Robin's AOI asks of its precipitation follower: the rain of the newest station hour
    over the current reach's watersheds. The hour is drawn on the map if it is not there yet.
    ``hour`` (start of the hour, UTC) picks another hour; by default the newest one measured.
    """
    hour = pd.Timestamp(hour) if hour is not None else db.last_station_time(conn)
    if hour is None:
        return {"status": "no_data", "timestamp": None, "cells": 0, "cells_with_value": 0,
                "message": "no station measurement stored yet"}
    hour = hour.tz_localize("UTC") if hour.tzinfo is None else hour.tz_convert("UTC")
    following = hour + pd.Timedelta(hours=1)
    if db.grid_hours(conn, hour, following) == 0:
        update_grid(conn, places, hour, following)
    # The cells reaching into the area, each weighted by its part inside it (2026-12-02: the AOI is
    # now the official watersheds + a 500 m band, narrower than a cell in places).
    parts = [p for p in area_parts(conn, area, simplify_deg=0.0)["parts"] if p["kind"] == "cell"]
    share = {p["part_id"]: p["share"] for p in parts}
    values = db.read_grid_values(conn, hour, following)
    mine = values[values["cell_id"].isin(set(share))] if not values.empty else values
    rain = mine["rain_mm"] if not mine.empty else pd.Series(dtype=float)
    weights = mine["cell_id"].map(share) if not mine.empty else pd.Series(dtype=float)
    return {
        "status": "success",
        "timestamp": hour.isoformat(),
        "cells": int(len(share)),
        "cells_with_value": int(len(mine)),
        "mean_mm": round(float((rain * weights).sum() / weights.sum()), 2) if len(rain) and weights.sum() else None,
        "max_mm": round(float(rain.max()), 2) if len(rain) else None,
        "method": catchment.MEASURED_METHOD,
        "layer": f"weather:{db.RAIN_MAP_VIEW}",
    }


RAIN_CELLS_MAX_HOURS = 72
RAIN_CELLS_MIN_MM = 0.1  # the legend's "dry" limit: a cell under it gets no drops


MODEL_RAIN_LABEL = "model rain (ERA5, about 28 km), one value per sub-catchment: not measured"


def _cells_with_places(conn: Connection) -> pd.DataFrame:
    """The 1 km cells (cell_id, place_id, lon, lat), drawn from the sub-catchments if not stored yet."""
    t = db.grid_cells_table
    cells = pd.DataFrame(conn.execute(sa.select(t.c.cell_id, t.c.place_id, t.c.lon, t.c.lat)
                                      .order_by(t.c.cell_id)).mappings().all(),
                         columns=["cell_id", "place_id", "lon", "lat"])
    if cells.empty:
        drawn = catchment.basin_grid(place_geometries(conn))
        db.replace_grid_cells(conn, drawn)
        cells = drawn[["cell_id", "place_id", "lon", "lat"]].sort_values("cell_id").reset_index(drop=True)
    return cells


def rain_cells(conn: Connection, places: catchment.Places, start=None, end=None, latest: Optional[int] = None,
               area: Optional[pd.DataFrame] = None, now: Optional[pd.Timestamp] = None) -> dict:
    """The rain of each 1 km cell per hour as compact numbers, for the twin's falling rain (weather-rain3d.js).

    Either the hours [start, end) (UTC, at most RAIN_CELLS_MAX_HOURS) or the ``latest`` n hours the
    stations measured. Every 1 km cell is listed once (centre lon / lat); each hour lists only its
    wet cells (index into the cells, mm) and says where its numbers come from:

    * ``source: "stations"``: the map of measured rain (30 ASTA stations, IDW), drawn if missing;
      the stations' service keeps their last 366 days;
    * ``source: "model"``: an hour the stations do not cover (older, or a gap): each cell takes the
      twin's rain of its sub-catchment (``rain_best``: ERA5, or the forecast for the coming days),
      so the cells of one sub-catchment share a value. ``quality`` says final or provisional;
    * ``source: null``: no value at all (not stored yet): nothing to show, not "dry".

    A model hour that has not happened yet (from ``now``, default the current time) has
    ``forecast: true`` (2026-12-03): the forecast (DWD ICON via Open-Meteo), stored up to about
    7 days ahead, shown as forecast, not measured.

    ``area`` (the cells' parts of an area, :func:`area_parts` / ``db.read_area_parts``: part_id
    = cell_id, share, geojson) keeps only the cells that reach into it, and gives each its
    ``share`` inside the area and, for a cell only partly inside, its part's outline (``parts``:
    cell index -> polygons of rings of [lon, lat]), so the drops fall inside the area only.
    None keeps the whole basin.
    """
    if latest is not None:
        newest = db.last_station_time(conn)
        if newest is None:
            return {"status": "no_data", "message": "no station measurement stored yet", "cells": None, "hours": []}
        newest = newest.tz_localize("UTC") if newest.tzinfo is None else newest.tz_convert("UTC")
        end = newest + pd.Timedelta(hours=1)
        start = end - pd.Timedelta(hours=max(1, min(int(latest), RAIN_CELLS_MAX_HOURS)))
        if db.grid_hours(conn, start, end) < int((end - start) / pd.Timedelta(hours=1)):
            update_grid(conn, places, start, end)
        status = "ready"
    else:
        start, end = pd.Timestamp(start), pd.Timestamp(end)
        start = (start.tz_localize("UTC") if start.tzinfo is None else start.tz_convert("UTC")).floor("h")
        end = (end.tz_localize("UTC") if end.tzinfo is None else end.tz_convert("UTC")).ceil("h")
        if not start < end <= start + pd.Timedelta(hours=RAIN_CELLS_MAX_HOURS):
            raise ValueError(f"end must follow start, within {RAIN_CELLS_MAX_HOURS} hours")
        date = start.tz_convert(catchment.LOCAL_TIME_ZONE).date().isoformat()
        status = prepare_grid_period(conn, places, start, end, date)["status"]
    answer = {"start": start.isoformat(), "end": end.isoformat(),
              "spacing_km": catchment.GRID_SPACING_KM, "min_mm": RAIN_CELLS_MIN_MM,
              "method": catchment.MEASURED_METHOD, "model": MODEL_RAIN_LABEL,
              "layer": f"weather:{db.RAIN_MAP_VIEW}", "model_layer": f"weather:{db.RAIN_AREAS_VIEW}"}
    times = pd.date_range(start, end, freq="h", inclusive="left")
    values = db.read_grid_values(conn, start, end) if status != "no_data" else pd.DataFrame()
    by_hour = {time: group for time, group in values.groupby("time_utc")} if not values.empty else {}
    missing = [time for time in times if time not in by_hour]
    model = model_quality = pd.DataFrame()
    if missing:
        frame = db.read_values(conn, places.names, "rain_best", "hour", missing[0], missing[-1] + pd.Timedelta(hours=1))
        if not frame.empty:
            model, model_quality = db.wide(frame, places.names), _wide_text(frame, "quality", places.names)
    if not by_hour and model.empty:
        return dict(answer, status="no_data", cells=None, hours=[],
                    message="No rain stored for these hours yet: the stations cover their last 366 days, "
                            "the model rain the years the backfill has reached.")
    cells = _cells_with_places(conn)
    shares, parts = None, {}
    if area is not None:
        by_cell = area.set_index("part_id")
        cells = cells[cells["cell_id"].isin(set(by_cell.index))].reset_index(drop=True)
        shares = [round(float(by_cell.at[c, "share"]), 3) for c in cells["cell_id"]]
        for i, cell_id in enumerate(cells["cell_id"]):
            if shares[i] < FULL_SHARE:
                parts[str(i)] = _rings(by_cell.at[cell_id, "geojson"])
    index = {cell: i for i, cell in enumerate(cells["cell_id"])}
    members = {place: [index[c] for c in group["cell_id"]] for place, group in cells.groupby("place_id")}
    hours, counts = [], {"stations": 0, "model": 0, "none": 0, "forecast": 0}
    now = pd.Timestamp.now(tz="UTC") if now is None else pd.Timestamp(now)
    now = (now.tz_localize("UTC") if now.tzinfo is None else now.tz_convert("UTC")).floor("h")
    for time in times:
        group = by_hour.get(time)
        if group is not None:
            wet = group[(group["rain_mm"] >= RAIN_CELLS_MIN_MM) & group["cell_id"].isin(index)]
            hours.append({"time": time.isoformat(), "measured": True, "source": "stations",
                          "i": [index[c] for c in wet["cell_id"]],
                          "mm": [round(float(v), 1) for v in wet["rain_mm"]]})
            counts["stations"] += 1
            continue
        row = model.loc[time] if not model.empty and time in model.index else None
        if row is None or row.isna().all():
            hours.append({"time": time.isoformat(), "measured": False, "source": None, "i": [], "mm": []})
            counts["none"] += 1
            continue
        qualities = {q for q in model_quality.loc[time].dropna()}
        hour = {"time": time.isoformat(), "measured": False, "source": "model",
                "quality": db.PROVISIONAL if db.PROVISIONAL in qualities else db.FINAL, "i": [], "mm": []}
        if time >= now:
            hour["forecast"] = True
            counts["forecast"] += 1
        for place, value in row.items():
            if pd.notna(value) and value >= RAIN_CELLS_MIN_MM:
                cell_ids = members.get(place, [])
                hour["i"].extend(cell_ids)
                hour["mm"].extend([round(float(value), 1)] * len(cell_ids))
        hours.append(hour)
        counts["model"] += 1
    status = "ready" if counts["model"] == 0 else ("model" if counts["stations"] == 0 else "mixed")
    listed = {"lon": [round(float(v), 5) for v in cells["lon"]], "lat": [round(float(v), 5) for v in cells["lat"]]}
    if shares is not None:
        listed.update(share=shares, parts=parts)
    return dict(answer, status=status, hours_by_source=counts, cells=listed, hours=hours)


FULL_SHARE = 0.999  # a cell this much inside an area counts as whole: no outline sent


def _rings(geojson: dict) -> List[List[List[List[float]]]]:
    """A (multi)polygon as polygons of rings of [lon, lat], rounded to about a metre."""
    geometry = shape(geojson)
    polygons = list(geometry.geoms) if hasattr(geometry, "geoms") else [geometry]
    out = []
    for polygon in polygons:
        if polygon.is_empty or polygon.geom_type != "Polygon":
            continue
        rings = [polygon.exterior] + list(polygon.interiors)
        out.append([[[round(x, 5), round(y, 5)] for x, y in ring.coords] for ring in rings])
    return out


def area_parts(conn: Connection, area: BaseGeometry, simplify_deg: float = 0.0001) -> dict:
    """An area of interest (lon/lat) cut into the parts the rain is stored on (2026-12-02).

    * ``cells``: every 1 km cell that reaches into the area, with its part inside the area and
      ``share`` (that part / the cell; a cell's rain is the same all over it, so the part simply
      keeps the cell's value);
    * ``places``: every sub-catchment that reaches into the area, cut to it (the model rain of the
      days the stations do not cover is one value per sub-catchment).

    The outline is simplified to about 10 m (``simplify_deg``), far below the cells' 1 km. Areas
    and shares are measured in km² (equal-area projection).
    """
    area = catchment._clean(area)  # pylint: disable=protected-access
    if simplify_deg:
        area = catchment._clean(area.simplify(simplify_deg, preserve_topology=True))  # pylint: disable=protected-access
    cells = _cells_with_places(conn)
    bounds = pd.DataFrame(conn.execute(sa.select(db.grid_cells_table.c.cell_id, db.grid_cells_table.c.west,
                                                 db.grid_cells_table.c.south, db.grid_cells_table.c.east,
                                                 db.grid_cells_table.c.north)).mappings().all(),
                          columns=["cell_id", "west", "south", "east", "north"])
    cells = cells.merge(bounds, on="cell_id")
    minx, miny, maxx, maxy = area.bounds
    near = cells[(cells["east"] > minx) & (cells["west"] < maxx) & (cells["north"] > miny) & (cells["south"] < maxy)]
    boxes = shapely.box(near["west"].to_numpy(), near["south"].to_numpy(), near["east"].to_numpy(),
                        near["north"].to_numpy())
    rows = []
    for (_, cell), square in zip(near.iterrows(), boxes):
        part = square.intersection(area)
        if part.is_empty or part.area <= 0:
            continue
        part = _polygons(part)
        if part is None:
            continue
        share = min(1.0, part.area / square.area)
        rows.append({"kind": "cell", "part_id": cell["cell_id"], "place_id": cell["place_id"],
                     "share": share, "area_km2": catchment.area_km2(part), "geojson": mapping(part)})
    for place, geometry in place_geometries(conn).items():
        geometry = catchment._clean(geometry)  # pylint: disable=protected-access
        if not geometry.intersects(area):
            continue
        part = _polygons(geometry.intersection(area))
        if part is None:
            continue
        rows.append({"kind": "place", "part_id": place, "place_id": place,
                     "share": min(1.0, part.area / geometry.area) if geometry.area else 0.0,
                     "area_km2": catchment.area_km2(part), "geojson": mapping(part)})
    return {"area": area, "area_km2": catchment.area_km2(area), "parts": rows,
            "cells": sum(1 for r in rows if r["kind"] == "cell")}


def _polygons(geometry: BaseGeometry) -> Optional[BaseGeometry]:
    """Only the polygons of an intersection (no lines or points where outlines touch)."""
    if geometry.geom_type in ("Polygon", "MultiPolygon"):
        return geometry
    pieces = [g for g in getattr(geometry, "geoms", []) if g.geom_type in ("Polygon", "MultiPolygon")]
    if not pieces:
        return None
    return shapely.union_all(pieces)


def section_and_upstream(conn: Connection, section: BaseGeometry) -> Tuple[List[str], List[str]]:
    """The sub-catchments of an AOI section, and those plus every sub-catchment upstream of them.

    Not used for the map since 2026-12-02 (the rain is shown only inside the AOI, as the teacher
    asked: upstream reaches into France, where no station measures); kept for the river model,
    whose water at a section is the rain of everything upstream.

    ``section`` is the section's precipitation area from Robin's AOI module (lon / lat): the whole
    sub-catchments its reach crosses (the "watersheds" variant, read from the twin's own outlines,
    see :func:`export_watersheds`). A sub-catchment belongs to it when the area covers most of it,
    so a neighbour that only touches it at the edge does not. The water in the river at the section
    is the rain of the section and of everything upstream: its catchment.
    """
    geometries = place_geometries(conn)
    section = catchment._clean(section)  # pylint: disable=protected-access
    members = [place for place, geometry in geometries.items()
               if geometry.area > 0 and geometry.intersection(section).area > 0.5 * geometry.area]
    by_place = {g.place_id: g for g in alzette.GAUGES}
    wanted = set()
    for place in members:
        if place in by_place:
            wanted.update(alzette.BY_ID[g].place_id for g in alzette.upstream_of(by_place[place].camels_id))
        else:
            wanted.add(place)
    order = [g.place_id for g in alzette.GAUGES]
    ordered = sorted(wanted, key=lambda p: order.index(p) if p in order else len(order))
    return sorted(members, key=lambda p: order.index(p) if p in order else len(order)), ordered


def trim_grid(conn: Connection, now: Optional[pd.Timestamp] = None) -> int:
    """Remove the map's hours older than the recent days, except the days asked for lately."""
    now = now or pd.Timestamp.now(tz="UTC")
    asked = db.recent_chunks(conn, GRID_JOB, now - pd.Timedelta(days=GRID_KEEP_ASKED_DAYS))
    # A day asked for is kept with two hours on each side: it may have been asked as the UTC day.
    margin = pd.Timedelta(hours=2)
    keep = [(first - margin, last + margin) for first, last in (local_day(d) for d in asked)]
    return db.delete_grid_hours(conn, now - pd.Timedelta(days=GRID_RECENT_DAYS), keep)


def quality_report(conn: Connection, places: catchment.Places, start, end, wet_mm: float = 0.5) -> dict:
    """How far the model rain is from the measured rain, per sub-catchment.

    Hours where both exist; days are local days with all 24 (or 23/25) hours in both. ``bias``
    is (model - measured) / measured over the period; ``agreement`` the share of days on which
    both say wet (at least ``wet_mm``) or both say dry.
    """
    model = db.wide(db.read_values(conn, places.names, "rain", "hour", start, end), places.names)
    measured = db.wide(db.read_values(conn, places.names, "rain_measured", "hour", start, end), places.names)
    out = {}
    for name in places.names:
        both = pd.concat([model.get(name, pd.Series(dtype=float)).rename("model"),
                          measured.get(name, pd.Series(dtype=float)).rename("measured")], axis=1).dropna()
        entry = {"hours": int(len(both))}
        if len(both) >= 24:
            daily_m = catchment.aggregate(both["model"], "day", "sum", step_minutes=60)
            daily_s = catchment.aggregate(both["measured"], "day", "sum", step_minutes=60)
            days = daily_m[daily_m["complete"].to_numpy() & daily_s["complete"].to_numpy()]
            dm, ds = days["value"].to_numpy(), daily_s.loc[days.index, "value"].to_numpy()
            total_m, total_s = float(both["model"].sum()), float(both["measured"].sum())
            entry.update({
                "days": int(len(days)), "model_mm": round(total_m, 1), "measured_mm": round(total_s, 1),
                "bias": round((total_m - total_s) / total_s, 3) if total_s > 0 else None,
                "r_hourly": _corr(both["model"].to_numpy(), both["measured"].to_numpy()),
                "r_daily": _corr(dm, ds),
                "agreement": round(float(np.mean((dm >= wet_mm) == (ds >= wet_mm))), 3) if len(days) else None,
            })
        out[name] = entry
    return {"start": str(start), "end": str(end), "wet_mm": wet_mm, "places": out}


def _corr(a: np.ndarray, b: np.ndarray) -> Optional[float]:
    if len(a) < 3 or np.std(a) == 0 or np.std(b) == 0:
        return None
    return round(float(np.corrcoef(a, b)[0, 1]), 3)


# --- the area of interest (Robin's AOI module) ----------------------------------------------

def reach_watersheds(centerline: BaseGeometry, geometries: Mapping[str, BaseGeometry]) -> dict:
    """The sub-catchments a reach (a line, lon/lat) runs through, and all those upstream of it.

    The rain that reaches the river along the reach falls on the first; the rain that flows
    past it falls on the second. A sub-catchment is whole: the twin has no finer division.
    """
    by_gauge = {g.place_id: g for g in alzette.GAUGES}
    local = [pid for pid in by_gauge if pid in geometries and geometries[pid].intersects(centerline)]
    if not local:
        return {"local": [], "upstream": [], "gauge": None}
    lowest = max((by_gauge[pid] for pid in local), key=lambda g: len(alzette.upstream_of(g.camels_id)))
    upstream = [alzette.BY_ID[gid].place_id for gid in alzette.upstream_of(lowest.camels_id)]
    return {"local": local, "upstream": upstream, "gauge": lowest.camels_id, "catchment": lowest.catchment_id}


def current_reach(conn: Connection) -> Optional[dict]:
    """The reach the twin shows (Robin's AOI tables, read only): id, km, centerline (lon/lat).

    ``None`` when the AOI module is not installed. Needs PostGIS.
    """
    import sqlalchemy as sa  # pylint: disable=import-outside-toplevel
    import json  # pylint: disable=import-outside-toplevel

    try:
        row = conn.execute(sa.text(
            "SELECT r.reach_id, r.river, r.km_start, r.km_end, "
            "ST_AsGeoJSON(ST_Transform(r.centerline, 4326)) AS line, (c.reach_id IS NULL) AS is_fallback "
            "FROM reach_cache r LEFT JOIN aoi_current c ON c.reach_id = r.reach_id "
            "WHERE r.status = 'ready' AND r.centerline IS NOT NULL AND "
            "(r.reach_id = (SELECT reach_id FROM aoi_current WHERE id = 1) OR "
            " (NOT EXISTS (SELECT 1 FROM aoi_current) AND r.pinned)) "
            "ORDER BY r.built_at DESC NULLS LAST LIMIT 1")).mappings().first()
    except Exception:  # pylint: disable=broad-except  # tables absent: no AOI module here
        return None
    if row is None:
        return None
    return {"reach_id": row["reach_id"], "river": row["river"], "km_start": float(row["km_start"]),
            "km_end": float(row["km_end"]), "is_fallback": bool(row["is_fallback"]),
            "centerline": shape(json.loads(row["line"]))}


def export_watersheds(conn: Connection, path: str) -> int:
    """Write the sub-catchments as the watershed layer of Robin's AOI (EPSG:2169, its rule).

    ``AOI_WATERSHEDS_PATH`` pointing at this file makes the AOI's "watersheds" area real
    instead of its 5 km stand-in. One feature per sub-catchment.
    """
    import geopandas as gpd  # pylint: disable=import-outside-toplevel

    rows = db.read_places(conn, "sub_catchment")
    if not rows:
        raise LookupError("no sub-catchments yet: run the setup first")
    frame = gpd.GeoDataFrame(
        {"place_id": [r["place_id"] for r in rows], "name": [r["name"] for r in rows],
         "gauge_id": [r["gauge_id"] for r in rows], "area_km2": [round(r["area_km2"], 2) for r in rows],
         "source": ["eddie_weather: CAMELS-LUX catchments minus the catchment upstream"] * len(rows)},
        geometry=[shape(r["geojson"]) for r in rows], crs="EPSG:4326").to_crs(2169)
    frame.to_file(path, driver="GPKG", layer="watersheds")
    return len(frame)


# --- river flow ---------------------------------------------------------------------------

def model_inputs(conn: Connection, places: catchment.Places, gauge: alzette.Gauge, start, end,
                 soil: bool = False) -> pd.DataFrame:
    """Daily rain, temperature, evaporation (mm) and the share of final hours over a gauge's catchment.

    Days run on UTC+1 all year, like the CAMELS-LUX flow the model is tuned on. With ``soil``,
    also the ERA5-Land soil moisture (mm, top metre), to check the model's soil store against.
    """
    subs = _sub_ids_above(gauge)
    columns = {}
    final_share = None
    for variable in ("rain", "temperature"):
        long = db.read_values(conn, subs, variable, "hour", start, end)
        if long.empty:
            return pd.DataFrame(columns=["rain", "temperature", "pet", "final"])
        block = db.wide(long, subs)
        combined = pd.Series(places.combine(subs, block.to_numpy()), index=block.index)
        combined[block.isna().any(axis=1)] = np.nan
        columns[variable] = catchment.daily_for_model(combined, HOW[variable])
        if variable == "rain":
            flag = long.assign(f=(long["quality"] == db.FINAL).astype(float)) \
                .pivot(index="time_utc", columns="place_id", values="f").min(axis=1)
            final_share = catchment.daily_for_model(flag, "mean")
    frame = pd.DataFrame(columns)
    frame["final"] = final_share.reindex(frame.index)
    if soil:
        long = db.read_values(conn, subs, "soil_moisture", "hour", start, end)
        if long.empty:
            frame["soil_moisture"] = np.nan
        else:
            block = db.wide(long, subs)
            combined = pd.Series(places.combine(subs, block.to_numpy()), index=block.index)
            frame["soil_moisture"] = catchment.daily_for_model(combined, "mean").reindex(frame.index)
    doy = frame.index.dayofyear.to_numpy()
    frame["pet"] = hydro.oudin_pet(frame["temperature"].to_numpy(), doy, alzette.LATITUDE_DEG)
    return frame


def calibration_gaps(conn: Connection, places: catchment.Places, gauge: alzette.Gauge) -> List[str]:
    """The hydrological years of the calibration window still missing rain or temperature."""
    warm, val = alzette.WARMUP, alzette.VALIDATION
    start = pd.Timestamp(warm[0]).tz_localize("UTC") - pd.Timedelta(hours=1)
    end = pd.Timestamp(val[1]).tz_localize("UTC") + pd.Timedelta(hours=23)
    days = pd.date_range(warm[0], val[1], freq="D")
    inputs = model_inputs(conn, places, gauge, start, end).reindex(days)
    missing = inputs[["rain", "pet"]].isna().any(axis=1)
    return sorted({str(d.year) for d in days[missing.to_numpy()]})


def _tuning_inputs(conn: Connection, places: catchment.Places, gauge_id: int, observed_m3s: pd.Series) -> dict:
    """The daily inputs, observed flow (mm/day) and periods a tuning of one gauge works on."""
    gauge = alzette.BY_ID[gauge_id]
    warm, cal, val = alzette.WARMUP, alzette.CALIBRATION, alzette.VALIDATION
    start = pd.Timestamp(warm[0]).tz_localize("UTC") - pd.Timedelta(hours=1)
    end = pd.Timestamp(val[1]).tz_localize("UTC") + pd.Timedelta(hours=23)
    inputs = model_inputs(conn, places, gauge, start, end, soil=True)
    days = pd.date_range(warm[0], val[1], freq="D")
    inputs = inputs.reindex(days)
    if inputs[["rain", "pet"]].isna().any().any():
        missing = int(inputs[["rain", "pet"]].isna().any(axis=1).sum())
        raise ValueError(f"{missing} days without rain or temperature for {gauge.name}: finish the backfill first")
    observed = hydro.m3s_to_mm_per_day(observed_m3s.reindex(days).to_numpy(dtype=float), gauge.area_km2)
    position = {d: i for i, d in enumerate(days)}
    return {"gauge": gauge, "days": days, "inputs": inputs, "observed": observed,
            "cal_days": slice(position[pd.Timestamp(cal[0])], position[pd.Timestamp(cal[1])] + 1),
            "val_days": slice(position[pd.Timestamp(val[0])], position[pd.Timestamp(val[1])] + 1),
            "periods": {"warmup": warm, "calibration": cal, "validation": val}}


def _simulate(params: dict, t: dict, snow: bool = True):
    """The model run of ``params`` over a tuning's days: (flow mm/day, fill of the soil store)."""
    rain, pet = t["inputs"]["rain"].to_numpy(), t["inputs"]["pet"].to_numpy()
    if snow:
        run = hydro.gr4j_snow([params[n] for n in hydro.SNOW_GR4J_NAMES], rain, t["inputs"]["temperature"].to_numpy(),
                              pet, params["melt_threshold_mm"])
        return run.flow, run.river.production_store / params["x1"]
    run = hydro.gr4j([params[n] for n in hydro.PARAMETER_NAMES], rain, pet)
    return run.flow, run.production_store / params["x1"]


def _tune(t: dict, snow: bool, iterations: int, seed: int, objective: str) -> Tuple[hydro.Calibration, dict]:
    """Tune on a tuning's inputs; the result and the scores stored with it."""
    inputs = t["inputs"]
    if snow:
        result = hydro.calibrate_gr4j_snow(inputs["rain"].to_numpy(), inputs["temperature"].to_numpy(),
                                           inputs["pet"].to_numpy(), t["observed"], t["cal_days"], t["val_days"],
                                           warmup_days=t["cal_days"].start, iterations=iterations, seed=seed,
                                           objective=objective)
    else:
        result = hydro.calibrate_gr4j(inputs["rain"].to_numpy(), inputs["pet"].to_numpy(), t["observed"],
                                      t["cal_days"], t["val_days"], warmup_days=t["cal_days"].start,
                                      iterations=iterations, seed=seed, objective=objective)
    flow, fill = _simulate(result.params, t, snow)
    scores = {"model": "CemaNeigeGR4J" if snow else "GR4J", "objective": objective,
              "calibration": result.calibration, "validation": result.validation,
              "nse": {"calibration": result.nse_calibration, "validation": result.nse_validation},
              "high_flow_nse": {"calibration": result.high_flow_nse_calibration,
                                "validation": result.high_flow_nse_validation},
              "soil_check": _soil_check(fill, inputs["soil_moisture"].to_numpy(), t["cal_days"].start),
              "floods": flood_check(t, flow),
              "periods": t["periods"], "at_bound": result.at_bound}
    return result, scores


def calibrate_gauge(conn: Connection, places: catchment.Places, gauge_id: int, observed_m3s: pd.Series,
                    iterations: int = 1500, seed: int = 1, snow: bool = True, objective: str = "kge") -> dict:
    """Tune the river model for one gauge on CAMELS-LUX flow and the twin's own rain and
    temperature, and store it.

    2026-12-06: with the snow (CemaNeige, six parameters) unless ``snow`` is False. The scores
    also hold a check of the model's soil store against the ERA5-Land soil moisture of the same
    catchment (correlation of the daily values): the store is the model's own idea of how wet the
    ground is, and should rise and fall with the measured-from-satellite reanalysis.
    2026-12-07: ``objective`` (hydro.OBJECTIVES), and the flood check of the validation years.

    ``observed_m3s``: daily flow in m3/s, indexed by day (UTC+1 days, as CAMELS-LUX).
    """
    t = _tuning_inputs(conn, places, gauge_id, observed_m3s)
    result, scores = _tune(t, snow, iterations, seed, objective)
    db.save_model(conn, gauge_id, result.params, scores)
    return {"gauge": t["gauge"].name, "params": result.params, **scores}


FLOOD_WINDOW = ("2021-07-13", "2021-07-18")


def flood_check(t: dict, flow_mm) -> dict:
    """How the model does on the floods of the validation years (never used for tuning), in m3/s:
    the high-flow NSE, each hydrological year's highest flow (Nov-Oct) against the measured one,
    the July 2021 flood, and the summer low flows (Jul-Sep) - the price a flood tuning may pay."""
    gauge, days, val = t["gauge"], t["days"], t["val_days"]
    sim = pd.Series(hydro.mm_per_day_to_m3s(np.asarray(flow_mm, dtype=float), gauge.area_km2), index=days)[val]
    obs = pd.Series(hydro.mm_per_day_to_m3s(np.asarray(t["observed"], dtype=float), gauge.area_km2), index=days)[val]
    ok = obs.notna() & sim.notna()
    sim, obs = sim[ok], obs[ok]
    out = {"nse": round(hydro.nse(sim, obs), 3), "kge": round(hydro.kge(sim, obs)["kge"], 3),
           "high_flow_nse": round(hydro.high_flow_nse(sim, obs), 3)}
    year = (obs.index + pd.DateOffset(months=2)).year       # November starts the next hydrological year
    peaks = []
    for y in sorted(set(year)):
        o, m = obs[year == y], sim[year == y]
        if len(o) >= 300:
            peaks.append({"year": int(y), "measured_m3s": round(float(o.max()), 1), "model_m3s": round(float(m.max()), 1)})
    if peaks:
        out["yearly_peaks"] = peaks
        out["yearly_peak_ratio_median"] = round(float(np.median([p["model_m3s"] / p["measured_m3s"] for p in peaks])), 3)
    o, m = obs.loc[FLOOD_WINDOW[0]:FLOOD_WINDOW[1]], sim.loc[FLOOD_WINDOW[0]:FLOOD_WINDOW[1]]
    if len(o):
        out["july_2021"] = {"measured_peak_m3s": round(float(o.max()), 1), "measured_day": f"{o.idxmax():%Y-%m-%d}",
                            "model_peak_m3s": round(float(m.max()), 1), "model_day": f"{m.idxmax():%Y-%m-%d}",
                            "ratio": round(float(m.max() / o.max()), 3)}
    summer = obs.index.month.isin([7, 8, 9])
    if summer.sum() > 30 and obs[summer].median() > 0:
        out["summer_low_flow_ratio"] = round(float(sim[summer].median() / obs[summer].median()), 3)
    return out


def _verdict(in_use: dict, trial: dict) -> str:
    """Whether the trial is the better model for a flood twin, in one sentence."""
    def off(check, key):
        value = check.get(key)
        return abs(value - 1.0) if value is not None else None

    peaks_better = (off(trial, "yearly_peak_ratio_median") or 9) < (off(in_use, "yearly_peak_ratio_median") or 9)
    july_now, july_trial = (in_use.get("july_2021") or {}).get("ratio"), (trial.get("july_2021") or {}).get("ratio")
    july_better = july_now is None or (july_trial is not None and abs(july_trial - 1) <= abs(july_now - 1))
    ordinary_kept = trial["nse"] >= in_use["nse"] - 0.03 and trial["kge"] >= in_use["kge"] - 0.05
    if peaks_better and july_better and ordinary_kept:
        return "better for floods, ordinary days kept: worth using"
    if (peaks_better or july_better) and not ordinary_kept:
        return "better for floods, but ordinary days get worse (NSE or KGE of the test years drop): a trade-off"
    return "not better for floods: keep the model in use"


def try_flood_tuning(conn: Connection, places: catchment.Places, gauge_id: int, observed_m3s: pd.Series,
                     iterations: int = 1500, seed: int = 1) -> dict:
    """Tune the gauge again with the floods weighing more (objective "floods"), and keep it as a
    trial next to the model in use, with both checked on the same test years. Nothing in use
    changes: :func:`use_trial` switches to it."""
    models = db.read_models(conn)
    if gauge_id not in models:
        raise ValueError(f"gauge {gauge_id} is not tuned yet: tune it first")
    t = _tuning_inputs(conn, places, gauge_id, observed_m3s)
    current = models[gauge_id]
    snow = "ctg" in current["params"]
    in_use = flood_check(t, _simulate(current["params"], t, snow)[0])
    result, scores = _tune(t, snow, iterations, seed, "floods")
    trial = scores["floods"]
    comparison = {"gauge": t["gauge"].name, "in_use": {"objective": current["scores"].get("objective", "kge"), **in_use},
                  "trial": {"objective": "floods", **trial}, "verdict": _verdict(in_use, trial)}
    db.save_trial(conn, gauge_id, "floods", result.params, scores, comparison)
    return comparison


def use_trial(conn: Connection, gauge_id: int) -> str:
    """Make the gauge's trial the model in use (its flow is then run again from the start)."""
    trial = db.read_trials(conn).get(gauge_id)
    if trial is None:
        return "no trial"
    db.save_model(conn, gauge_id, trial["params"], trial["scores"])
    db.delete_trial(conn, gauge_id)
    return f"now uses the {trial['objective']} tuning"


def _soil_check(model_fill, era5_soil, first: int) -> dict:
    """How well the model's soil store follows the ERA5-Land soil moisture (after the warm-up)."""
    a, b = np.asarray(model_fill, dtype=float)[first:], np.asarray(era5_soil, dtype=float)[first:]
    ok = np.isfinite(a) & np.isfinite(b)
    if ok.sum() < 365:
        return {"days": int(ok.sum()), "correlation": None, "note": "not enough ERA5-Land soil moisture stored"}
    return {"days": int(ok.sum()), "correlation": round(float(np.corrcoef(a[ok], b[ok])[0, 1]), 3)}


def camels_flow_file(directory: str, gauge_id: int) -> str:
    """The CAMELS-LUX daily file of a gauge (timeseries/daily, as the dataset is laid out)."""
    import os  # pylint: disable=import-outside-toplevel

    name = f"CAMELS_LUX_hydromet_timeseries__daily_ID_{gauge_id:02d}.csv"
    for candidate in (os.path.join(directory, name), os.path.join(directory, "timeseries", "daily", name)):
        if os.path.isfile(candidate):
            return candidate
    raise FileNotFoundError(f"no {name} under {directory}")


# --- the water level (Lagloire, 2026-12-07) ------------------------------------------------

def level_readings(conn: Connection, station_id: int, start=None, end=None) -> pd.Series:
    """Measured water levels (cm) of an AGE station from ``water_level_history`` (the gauge
    collector's table, read only), indexed by the station clock (UTC+1, stored with a UTC label:
    the label is dropped, the clock kept). Empty if the table is not there."""
    empty = pd.Series(dtype=float, index=pd.DatetimeIndex([]), name="level_cm")
    if not sa.inspect(conn).has_table("water_level_history"):
        return empty
    query = "SELECT datetime, water_level_cm FROM water_level_history WHERE station_id = :s"
    params = {"s": int(station_id)}
    if start is not None:
        query += " AND datetime >= :start"
        params["start"] = db._utc(start)  # pylint: disable=protected-access
    if end is not None:
        query += " AND datetime < :end"
        params["end"] = db._utc(end)  # pylint: disable=protected-access
    rows = conn.execute(sa.text(query + " ORDER BY datetime"), params).all()
    if not rows:
        return empty
    times = pd.to_datetime([r[0] for r in rows], utc=True).tz_localize(None)
    return pd.Series([float(r[1]) for r in rows], index=times, name="level_cm").sort_index()


def measured_daily_levels(readings_cm: pd.Series, min_readings: int = 90) -> pd.Series:
    """Daily mean level (cm) per station-clock day (UTC+1, like the model days), cleaned; days
    with fewer than ``min_readings`` of the 96 readings are left out."""
    kept = rating.clean_levels(readings_cm)
    if kept.empty:
        return pd.Series(dtype=float)
    grouped = kept.groupby(kept.index.normalize())
    mean, count = grouped.mean(), grouped.count()
    return mean[count >= min_readings]


def fit_ratings(conn: Connection, camels_dir: str, gauge_ids: Optional[Sequence[int]] = None,
                force: bool = False) -> dict:
    """Fit the rating curve of each gauge (15-minute CAMELS-LUX flow x AGE levels), store it, then
    turn the model's stored flow into levels and compare them with the measured ones."""
    stored = db.read_ratings(conn)
    report = {}
    for gauge_id in gauge_ids or list(rating.STATIONS):
        station = rating.STATIONS[gauge_id]
        if gauge_id in stored and not force:
            report[gauge_id] = "fitted already"
            continue
        levels = level_readings(conn, station.station_id, rating.FIT_START, rating.FIT_END)
        if levels.empty:
            report[gauge_id] = f"no water levels stored for {station.name}"
            continue
        try:
            flow = rating.read_camels_15min(rating.camels_15min_file(camels_dir, gauge_id))
            result = rating.fit(levels, flow, station.same_place)
        except (FileNotFoundError, ValueError) as error:
            report[gauge_id] = str(error)
            continue
        scores = {"kind": result["kind"], **result["scores"], "one_part": result["one_part_scores"]}
        db.save_rating(conn, gauge_id, station.station_id, station.name, result["curve"], scores, result["trust"])
        report[gauge_id] = {"station": station.name, "kind": result["kind"], "trust": result["trust"],
                            "july_2021_peak_error_cm": (result["scores"].get("july_2021_peak") or {}).get("error_cm")}
    rebuilt = rebuild_levels(conn, [g for g, r in report.items() if isinstance(r, dict)])
    return {"gauges": report, "levels": rebuilt}


def rebuild_levels(conn: Connection, gauge_ids: Sequence[int]) -> dict:
    """Turn all the stored model flow of these gauges into levels (after a new curve), then check
    them against the measured daily levels."""
    ratings = db.read_ratings(conn)
    report = {}
    for gauge_id in gauge_ids:
        row = ratings.get(gauge_id)
        if row is None:
            continue
        gauge = alzette.BY_ID[gauge_id]
        flow = db.read_values(conn, [gauge.catchment_id], "flow", "day",
                              pd.Timestamp("1900-01-01", tz="UTC"), pd.Timestamp("2100-01-01", tz="UTC"))
        written = 0
        for quality, part in flow.groupby("quality"):
            times = pd.DatetimeIndex(pd.to_datetime(part["time_utc"], utc=True))
            written += _write_level(conn, gauge, times, part["value"].to_numpy(dtype=float), row, quality)
        check = level_check(conn, gauge_id, row)
        db.update_rating_scores(conn, gauge_id, dict(row["scores"], model_vs_measured=check))
        report[gauge_id] = {"rows": written, "check": check}
    return report


def level_check(conn: Connection, gauge_id: int, rating_row: dict) -> dict:
    """The model's daily levels against the measured daily mean levels: all common days, and the
    July 2021 flood day by day. Two errors add up here: the river model's and the curve's."""
    gauge = alzette.BY_ID[gauge_id]
    model = db.read_values(conn, [gauge.catchment_id], "river_level", "day",
                           pd.Timestamp("2017-12-01", tz="UTC"), pd.Timestamp("2100-01-01", tz="UTC"))
    model = model[model["quality"] != db.PROVISIONAL]
    if model.empty:
        return {"days": 0, "note": "no model levels yet (the river model has not run over 2017 or later)"}
    # A model day starts at 23:00 UTC the day before (00:00 UTC+1): its station-clock day.
    days = (pd.to_datetime(model["time_utc"], utc=True) + pd.Timedelta(hours=1)).dt.tz_localize(None).dt.normalize()
    modelled = pd.Series(model["value"].to_numpy(dtype=float), index=pd.DatetimeIndex(days))
    measured = measured_daily_levels(level_readings(conn, rating_row["station_id"], "2017-12-01"))
    both = pd.concat([measured.rename("measured"), modelled.rename("model")], axis=1, join="inner").dropna()
    if len(both) < 30:
        return {"days": int(len(both)), "note": "too few days with both a measured and a model level"}
    err = both["model"] - both["measured"]
    nse = 1.0 - float(np.sum(err ** 2)) / float(np.sum((both["measured"] - both["measured"].mean()) ** 2))
    out = {"days": int(len(both)), "from": f"{both.index[0]:%Y-%m-%d}", "to": f"{both.index[-1]:%Y-%m-%d}",
           "median_abs_error_cm": round(float(np.median(np.abs(err))), 1),
           "median_bias_cm": round(float(np.median(err)), 1), "nse": round(nse, 3),
           "correlation": round(float(np.corrcoef(both["model"], both["measured"])[0, 1]), 3)}
    flood = both.loc[rating.FLOOD[0]:rating.FLOOD[1]]
    if not flood.empty:
        out["july_2021"] = [{"day": f"{d:%Y-%m-%d}", "measured_cm": round(float(r.measured)),
                             "model_cm": round(float(r.model))} for d, r in flood.iterrows()]
    return out


def river(conn: Connection, day: dt.date, horizon_days: int = 7) -> dict:
    """Per gauge with a rating curve: the measured and modelled level of ``day`` (station-clock
    day), the highest modelled level of the following days (forecast), the station's alert levels,
    and how far its curve can be trusted."""
    ratings = db.read_ratings(conn)
    gauges = []
    for gauge_id, row in sorted(ratings.items()):
        gauge = alzette.BY_ID[gauge_id]
        start = pd.Timestamp(day) - pd.Timedelta(hours=1)           # 00:00 UTC+1, in UTC
        end = start + pd.Timedelta(days=horizon_days + 1)
        stored = db.read_values(conn, [gauge.catchment_id], "river_level", "day",
                                start.tz_localize("UTC"), end.tz_localize("UTC"))
        values = {(pd.Timestamp(t).tz_convert("UTC") + pd.Timedelta(hours=1)).date(): (float(v), q)
                  for t, v, q in zip(stored["time_utc"], stored["value"], stored["quality"])}
        readings = level_readings(conn, row["station_id"], pd.Timestamp(day) - pd.Timedelta(days=1),
                                  pd.Timestamp(day) + pd.Timedelta(days=1))
        readings = readings[(readings.index >= pd.Timestamp(day)) & (readings.index < pd.Timestamp(day) + pd.Timedelta(days=1))]
        readings = rating.clean_levels(readings)
        entry = {"gauge_id": gauge_id, "gauge": gauge.name, "station": row["station_name"], "trust": row["trust"],
                 "measured_cm": round(float(readings.mean()), 1) if len(readings) else None,
                 "measured_readings": int(len(readings)),
                 "latest_reading": ({"time": f"{readings.index[-1]:%Y-%m-%d %H:%M}", "cm": round(float(readings.iloc[-1]), 1)}
                                    if len(readings) else None),
                 "model_cm": round(values[day][0], 1) if day in values else None,
                 "model_quality": values[day][1] if day in values else None}
        ahead = {d: v for d, (v, _) in values.items() if d > day}
        if ahead:
            top = max(ahead, key=ahead.get)
            entry["highest_ahead"] = {"day": top.isoformat(), "cm": round(ahead[top], 1)}
        entry["alert_levels_cm"] = _alert_levels(conn, row["station_id"])
        gauges.append(entry)
    return {"day": day.isoformat(), "gauges": gauges, "text": describe_river(gauges)}


def _alert_levels(conn: Connection, station_id: int) -> Optional[List[float]]:
    if not sa.inspect(conn).has_table("water_level_history"):
        return None
    row = conn.execute(sa.text(
        "SELECT alert_level_1_cm, alert_level_2_cm FROM water_level_history WHERE station_id = :s "
        "AND alert_level_1_cm IS NOT NULL ORDER BY datetime DESC LIMIT 1"), {"s": int(station_id)}).first()
    return [float(row[0]), float(row[1])] if row is not None and row[1] is not None else None


def describe_river(gauges: Sequence[dict]) -> str:
    """One line for the gauges whose curve is good: the day's measured and modelled level, where
    the model takes the river in the next days (rising to its highest, or falling), and the alert
    level reached (measured first, else modelled)."""
    parts = []
    for g in gauges:
        if g["trust"] != "good":
            continue
        bits = []
        if g["measured_cm"] is not None:
            bits.append(f"measured {g['measured_cm'] / 100:.2f} m")
        if g["model_cm"] is not None:
            bits.append(f"model {g['model_cm'] / 100:.2f} m")
        now = g["measured_cm"] if g["measured_cm"] is not None else g["model_cm"]
        reference = g["model_cm"] if g["model_cm"] is not None else g["measured_cm"]
        alert = g.get("alert_levels_cm")
        ahead = g.get("highest_ahead")
        if ahead and reference is not None:
            day = dt.date.fromisoformat(ahead["day"])
            if ahead["cm"] > reference + 5.0:
                rising = f"rising to {ahead['cm'] / 100:.2f} m by {day:%a %d/%m}"
                if alert and ahead["cm"] >= alert[0] and (now is None or now < alert[0]):
                    rising += " (" + _alert_name(ahead["cm"], alert) + ")"
                bits.append(rising)
            else:
                bits.append("falling or steady in the next days")
        if alert and now is not None and now >= alert[0]:
            bits.append(_alert_name(now, alert))
        if bits:
            parts.append(f"{g['station']}: " + ", ".join(bits))
    if not parts:
        return ""
    return "River (daily mean levels): " + "; ".join(parts) + "."


def _alert_name(cm: float, alert: Sequence[float]) -> str:
    return "above the second alert level" if cm >= alert[1] else "above the first alert level"


def update_flow(conn: Connection, places: catchment.Places, gauge_ids: Optional[Sequence[int]] = None,
                horizon_days: int = 7, today: Optional[dt.date] = None) -> dict:
    """Run each tuned gauge forward: final days from its saved state, then the provisional ones.

    The state is saved only at the end of the final days, so each provisional run starts
    again from measured-quality rain, and the forecast never drifts into the model's memory.
    """
    today = today or dt.datetime.now(dt.timezone.utc).date()
    models = db.read_models(conn)
    ratings = db.read_ratings(conn)
    report = {}
    for gauge_id in gauge_ids or [g.camels_id for g in alzette.GAUGES]:
        model = models.get(gauge_id)
        if model is None:
            report[gauge_id] = "not tuned yet"
            continue
        gauge = alzette.BY_ID[gauge_id]
        params = tuple(model["params"][k] for k in hydro.PARAMETER_NAMES)
        snow = "ctg" in model["params"]  # 2026-12-06: tuned with the snow (CemaNeigeGR4J)
        if snow:
            params = params + (model["params"]["ctg"], model["params"]["kf"])
            threshold = float(model["params"]["melt_threshold_mm"])
        if model["state_day"] is not None:
            saved = model["state"]
            state = hydro.GR4JState.from_dict(saved.get("gr4j", saved))
            snow_state = hydro.SnowState.from_dict(saved.get("snow"))
            first_day = pd.Timestamp(model["state_day"]) + pd.Timedelta(days=1)
        else:
            state, snow_state = None, None
            first_day = pd.Timestamp(alzette.WARMUP[0])
        last_day = pd.Timestamp(today + dt.timedelta(days=horizon_days))
        inputs = model_inputs(conn, places, gauge, first_day.tz_localize("UTC") - pd.Timedelta(hours=1),
                              last_day.tz_localize("UTC") + pd.Timedelta(hours=23))
        inputs = inputs.reindex(pd.date_range(first_day, last_day, freq="D"))
        usable = inputs[["rain", "pet"]].notna().all(axis=1)
        if not usable.any() or not usable.iloc[0]:
            report[gauge_id] = "no input yet"
            continue
        # Stop at the first gap: the model cannot jump over missing days.
        stop = int(np.argmin(usable.to_numpy())) if not usable.all() else len(usable)
        inputs = inputs.iloc[:stop]
        final = (inputs["final"] >= 1.0 - 1e-9).to_numpy()
        n_final = int(np.argmin(final)) if not final.all() else len(final)
        written = 0

        def run_model(part: pd.DataFrame, gr4j_state, snow_start):
            if not snow:
                return hydro.gr4j(params, part["rain"].to_numpy(), part["pet"].to_numpy(), gr4j_state), None
            both = hydro.gr4j_snow(params, part["rain"].to_numpy(), part["temperature"].to_numpy(),
                                   part["pet"].to_numpy(), threshold, gr4j_state, snow_start)
            return both.river, both.snow

        if n_final:
            part = inputs.iloc[:n_final]
            run, snow_run = run_model(part, state, snow_state)
            written += _write_flow(conn, gauge, part.index, run.flow, db.FINAL, ratings.get(gauge_id))
            written += _write_model_state(conn, gauge, part.index, run, snow_run, params[0], db.FINAL)
            saved = {"gr4j": run.state.to_dict()}
            if snow_run is not None:
                saved["snow"] = snow_run.state.to_dict()
                snow_state = snow_run.state
            db.save_state(conn, gauge_id, saved, inputs.index[n_final - 1].date())
            state = run.state
        if n_final < len(inputs):
            rest = inputs.iloc[n_final:]
            run, snow_run = run_model(rest, state, snow_state)
            written += _write_flow(conn, gauge, rest.index, run.flow, db.PROVISIONAL, ratings.get(gauge_id))
            written += _write_model_state(conn, gauge, rest.index, run, snow_run, params[0], db.PROVISIONAL)
        report[gauge_id] = {"final_days": n_final, "provisional_days": len(inputs) - n_final, "rows": written}
    return report


def _write_model_state(conn: Connection, gauge: alzette.Gauge, days: pd.DatetimeIndex, run, snow_run,
                       x1: float, quality: str) -> int:
    """The model's soil store (share of its capacity, 0-1) and, with the snow, the snow pack (mm)."""
    times = days.tz_localize("UTC") - pd.Timedelta(hours=1)
    written = db.write_values(conn, pd.DataFrame({gauge.catchment_id: run.production_store / x1}, index=times),
                              "model_soil", "day", UNITS["model_soil"], quality, SNOW_SOURCE)
    if snow_run is not None:
        written += db.write_values(conn, pd.DataFrame({gauge.catchment_id: snow_run.pack}, index=times),
                                   "snow_pack", "day", UNITS["snow_pack"], quality, SNOW_SOURCE)
    return written


def _write_flow(conn: Connection, gauge: alzette.Gauge, days: pd.DatetimeIndex, flow_mm, quality: str,
                rating_row: Optional[dict] = None) -> int:
    # A model day runs from 00:00 UTC+1, that is 23:00 UTC the day before.
    times = days.tz_localize("UTC") - pd.Timedelta(hours=1)
    m3s = hydro.mm_per_day_to_m3s(np.asarray(flow_mm), gauge.area_km2)
    frame = pd.DataFrame({gauge.catchment_id: m3s}, index=times)
    source = FLOW_SOURCE if quality == db.FINAL else FLOW_SOURCE_PROVISIONAL
    written = db.write_values(conn, frame, "flow", "day", UNITS["flow"], quality, source)
    if rating_row is not None:
        written += _write_level(conn, gauge, times, m3s, rating_row, quality)
    return written


def _write_level(conn: Connection, gauge: alzette.Gauge, times: pd.DatetimeIndex, m3s, rating_row: dict,
                 quality) -> int:
    """The model's daily level (cm) at the gauge's level station, from its daily flow."""
    level = 100.0 * rating.level_of_flow(rating_row["curve"], np.asarray(m3s, dtype=float))
    frame = pd.DataFrame({gauge.catchment_id: level}, index=times)
    return db.write_values(conn, frame, "river_level", "day", UNITS["river_level"], quality, LEVEL_SOURCE,
                           overwrite=True)


# --- reading for the map ------------------------------------------------------------------

LEVEL_FOR_SPAN = ((dt.timedelta(days=3), "15min"), (dt.timedelta(days=31), "hour"), (dt.timedelta(days=731), "day"),
                  (dt.timedelta(days=366 * 15), "month"))


def choose_level(start: pd.Timestamp, end: pd.Timestamp, kind: str = "sub_catchment", variable: str = "rain") -> str:
    """The finest level that keeps an answer small (a few thousand values at most)."""
    span = end - start
    for limit, level in LEVEL_FOR_SPAN:
        if span <= limit:
            if variable == "flow" or kind == "gauge_catchment":
                return "day" if level in ("15min", "hour") else level
            return level
    return "year"


def series(conn: Connection, place_ids: Sequence[str], variable: str, start, end, level: str = "auto",
           kind: str = "sub_catchment", area_by_place: Optional[Mapping[str, float]] = None) -> dict:
    """What the map asks for: values of some places between two times, at a fitting level.

    The 15-minute level holds only the recent week; older periods fall back to hours.
    Rain also comes with its volume (m3) when the areas are given.
    """
    tz = catchment.LOCAL_TIME_ZONE  # a time without a zone is Luxembourg time
    start, end = pd.Timestamp(start), pd.Timestamp(end)
    start = start.tz_localize(tz).tz_convert("UTC") if start.tzinfo is None else start.tz_convert("UTC")
    end = end.tz_localize(tz).tz_convert("UTC") if end.tzinfo is None else end.tz_convert("UTC")
    if end <= start:
        raise ValueError("end must be after start")
    if level == "auto":
        level = choose_level(start, end, kind, variable)
    long = db.read_values(conn, place_ids, variable, level, start, end)
    if level == "15min" and long.empty:
        level = "hour"
        long = db.read_values(conn, place_ids, variable, level, start, end)
    out = {"variable": variable, "level": level, "unit": UNITS.get(variable, ""), "start": start.isoformat(),
           "end": end.isoformat(), "places": {}}
    for place in place_ids:
        part = long[long["place_id"] == place]
        values = [None if pd.isna(v) else round(float(v), 3) for v in part["value"]]
        entry = {"times": [t.isoformat() for t in part["time_utc"]],
                 "times_local": [t.tz_convert(tz).isoformat() for t in part["time_utc"]], "values": values,
                 "quality": part["quality"].tolist(), "complete": [bool(c) for c in part["complete"]]}
        if variable in ("rain", "rain_best", "rain_measured") and area_by_place and place in area_by_place:
            entry["volume_m3"] = [None if v is None else round(v * area_by_place[place] * 1000.0) for v in values]
        out["places"][place] = entry
    return out
