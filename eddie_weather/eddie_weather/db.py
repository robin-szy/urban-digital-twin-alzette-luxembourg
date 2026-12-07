"""Storage of the weather module: the tables in the twin's PostGIS database.

* ``weather_places``: the areas (sub-catchments and gauge catchments) with their outline.
* ``weather_values``: every value in one shape: place, variable, level, time (UTC, start of
  the period), value, unit, quality (measured, final or provisional), source, complete.
* ``weather_models``: the tuned GR4J of each gauge, its scores, and its saved state.
* ``weather_jobs``: what the backfill has done, chunk by chunk, so it resumes after a restart.
* ``weather_station_sites`` and ``weather_station_values``: the measuring stations and their
  hourly rain (UTC, start of hour), as received; the areas' measured rain is computed from them.
* ``weather_grid_cells`` and ``weather_grid_values``: the map of measured rain, on the fixed
  1 km grid the areas' rain is computed on (recent days, and the days asked for).

On PostGIS, four views are published by GeoServer as time layers (workspace ``weather``):
``weather_rain_map`` (the grid cells' rain per hour), ``weather_rain_areas`` (the
sub-catchments' rain of the twin per hour, with its quality), and the same two cut to an area,
``weather_rain_map_aoi`` and ``weather_rain_areas_aoi`` (``weather_areas`` and
``weather_area_parts``: the AOI areas the rain is shown for, since 2026-12-02).

Every value carries its quality, ranked: ``measured`` (stations) > ``final`` (reanalysis) >
``provisional`` (forecast, recent days, or a period not complete yet). A value is replaced
only by one of equal or better rank; values computed from others (totals) are recomputed whole.

No ``eddie`` import: the tests run on SQLite; only the map geometry column needs PostGIS.
"""

from __future__ import annotations

import datetime as dt
import json
import weakref
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
import sqlalchemy as sa
from sqlalchemy.engine import Connection

PLACES = "weather_places"
VALUES = "weather_values"
MODELS = "weather_models"
JOBS = "weather_jobs"

PROVISIONAL, FINAL, MEASURED = "provisional", "final", "measured"
QUALITY_RANK = {PROVISIONAL: 1, FINAL: 2, MEASURED: 3}
RANK_QUALITY = {rank: name for name, rank in QUALITY_RANK.items()}
STATION_SITES = "weather_station_sites"
STATION_VALUES = "weather_station_values"
GRID_CELLS = "weather_grid_cells"
GRID_VALUES = "weather_grid_values"
RAIN_MAP_VIEW = "weather_rain_map"
RAIN_AREAS_VIEW = "weather_rain_areas"
# 2026-12-02 (Lagloire): the rain shown only inside the current AOI (Robin's official watersheds
# along the section + 500 m along the river). An area's parts are stored once per area key: the
# 1 km cells and the sub-catchments cut to it. The two views below join them to the rain, so the
# map draws the rain in the AOI's own shape (CQL filter ``area_key``).
AREAS = "weather_areas"
AREA_PARTS = "weather_area_parts"
RAIN_MAP_AOI_VIEW = "weather_rain_map_aoi"
RAIN_AREAS_AOI_VIEW = "weather_rain_areas_aoi"

metadata = sa.MetaData()

places_table = sa.Table(
    PLACES, metadata,
    sa.Column("place_id", sa.Text, primary_key=True),
    sa.Column("name", sa.Text, nullable=False),
    sa.Column("kind", sa.Text, nullable=False),  # sub_catchment | gauge_catchment
    sa.Column("gauge_id", sa.Integer),
    sa.Column("area_km2", sa.Float, nullable=False),
    sa.Column("geojson", sa.Text, nullable=False),
    sa.Column("weights", sa.Text),  # JSON: {"points": [[lat, lon], ...], "weights": [...]}
)

values_table = sa.Table(
    VALUES, metadata,
    sa.Column("place_id", sa.Text, primary_key=True),
    sa.Column("variable", sa.Text, primary_key=True),
    sa.Column("level", sa.Text, primary_key=True),
    sa.Column("time_utc", sa.DateTime(timezone=True), primary_key=True),
    sa.Column("value", sa.Float),
    sa.Column("unit", sa.Text, nullable=False),
    sa.Column("quality", sa.Text, nullable=False),
    sa.Column("source", sa.Text, nullable=False),
    sa.Column("complete", sa.Boolean, nullable=False, default=True),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
)

models_table = sa.Table(
    MODELS, metadata,
    sa.Column("gauge_id", sa.Integer, primary_key=True),
    sa.Column("params", sa.Text, nullable=False),  # JSON {"x1":..}
    sa.Column("scores", sa.Text, nullable=False),  # JSON {"calibration": {...}, "validation": {...}}
    sa.Column("calibrated_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("state", sa.Text),  # JSON GR4JState at the end of state_day
    sa.Column("state_day", sa.Date),
)

station_sites_table = sa.Table(
    STATION_SITES, metadata,
    sa.Column("station_id", sa.Text, primary_key=True),
    sa.Column("name", sa.Text, nullable=False),
    sa.Column("lat", sa.Float, nullable=False),
    sa.Column("lon", sa.Float, nullable=False),
    sa.Column("network", sa.Text, nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
)

station_values_table = sa.Table(
    STATION_VALUES, metadata,
    sa.Column("station_id", sa.Text, primary_key=True),
    sa.Column("variable", sa.Text, primary_key=True),
    sa.Column("time_utc", sa.DateTime(timezone=True), primary_key=True),  # start of the hour
    sa.Column("value", sa.Float),  # NULL: the station sent no value for this hour
    sa.Column("label_utc", sa.DateTime(timezone=True), nullable=False),  # the source's own label
    sa.Column("source", sa.Text, nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
)

grid_cells_table = sa.Table(
    GRID_CELLS, metadata,
    sa.Column("cell_id", sa.Text, primary_key=True),
    sa.Column("place_id", sa.Text, nullable=False),
    sa.Column("lon", sa.Float, nullable=False),
    sa.Column("lat", sa.Float, nullable=False),
    sa.Column("west", sa.Float, nullable=False),
    sa.Column("south", sa.Float, nullable=False),
    sa.Column("east", sa.Float, nullable=False),
    sa.Column("north", sa.Float, nullable=False),
)

grid_values_table = sa.Table(
    GRID_VALUES, metadata,
    sa.Column("cell_id", sa.Text, primary_key=True),
    sa.Column("time_utc", sa.DateTime(timezone=True), primary_key=True),  # start of the hour
    sa.Column("rain_mm", sa.Float, nullable=False),
    sa.Column("stations_used", sa.Integer, nullable=False),
    sa.Index(f"{GRID_VALUES}_by_time", "time_utc"),
)

jobs_table = sa.Table(
    JOBS, metadata,
    sa.Column("job", sa.Text, primary_key=True),
    sa.Column("chunk", sa.Text, primary_key=True),
    sa.Column("status", sa.Text, nullable=False),  # running | done | failed
    sa.Column("rows", sa.Integer, default=0),
    sa.Column("message", sa.Text),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
)


areas_table = sa.Table(
    AREAS, metadata,
    sa.Column("area_key", sa.Text, primary_key=True),
    sa.Column("reach_id", sa.Text),
    sa.Column("variant_key", sa.Text),
    sa.Column("area_km2", sa.Float, nullable=False),
    sa.Column("geojson", sa.Text, nullable=False),  # the whole area, lon/lat
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
)

area_parts_table = sa.Table(
    AREA_PARTS, metadata,
    sa.Column("area_key", sa.Text, primary_key=True),
    sa.Column("kind", sa.Text, primary_key=True),  # cell | place
    sa.Column("part_id", sa.Text, primary_key=True),  # cell_id or place_id
    sa.Column("place_id", sa.Text, nullable=False),  # the sub-catchment (a cell's own)
    sa.Column("share", sa.Float, nullable=False),  # part of the cell / sub-catchment inside the area
    sa.Column("area_km2", sa.Float, nullable=False),
    sa.Column("geojson", sa.Text, nullable=False),  # the part inside the area, lon/lat
)

# Climate around 2050 (2026-12-03, eddie_weather.climate): monthly sums of each climate model at
# the basin's centre, 1991-2049.
CLIMATE = "weather_climate"
climate_table = sa.Table(
    CLIMATE, metadata,
    sa.Column("model", sa.Text, primary_key=True),
    sa.Column("year", sa.Integer, primary_key=True),
    sa.Column("month", sa.Integer, primary_key=True),
    sa.Column("rain_mm", sa.Float),
    sa.Column("temp_c", sa.Float),
    sa.Column("heavy_days", sa.Integer),
    sa.Column("days", sa.Integer, nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
)

# A trial tuning of the river model, kept next to the model in use until chosen (Lagloire,
# 2026-12-07: the tuning that weighs the floods more, compared before it replaces anything).
TRIALS = "weather_model_trials"
trials_table = sa.Table(
    TRIALS, metadata,
    sa.Column("gauge_id", sa.Integer, primary_key=True),
    sa.Column("objective", sa.Text, nullable=False),
    sa.Column("params", sa.Text, nullable=False),     # JSON, as weather_models.params
    sa.Column("scores", sa.Text, nullable=False),     # JSON, as weather_models.scores
    sa.Column("comparison", sa.Text, nullable=False), # JSON: the model in use and the trial, side by side
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
)

# Rating curves, flow <-> water level per gauge (Lagloire, 2026-12-07; eddie_weather.rating).
RATINGS = "weather_ratings"
ratings_table = sa.Table(
    RATINGS, metadata,
    sa.Column("gauge_id", sa.Integer, primary_key=True),
    sa.Column("station_id", sa.Integer, nullable=False),
    sa.Column("station_name", sa.Text, nullable=False),
    sa.Column("curve", sa.Text, nullable=False),    # JSON {"a", "b", "h0", "hb", "b2"} (m, m3/s)
    sa.Column("scores", sa.Text, nullable=False),   # JSON: fit scores, then the model's levels against the measured ones
    sa.Column("trust", sa.Text, nullable=False),    # good / approximate / not for floods
    sa.Column("fitted_at", sa.DateTime(timezone=True), nullable=False),
)

# Shared settings (2026-11-30, kept for later use; the "rain_area" choice is gone since 2026-12-02).
SETTINGS = "weather_settings"
settings_table = sa.Table(
    SETTINGS, metadata,
    sa.Column("key", sa.Text, primary_key=True),
    sa.Column("value", sa.Text, nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
)


def _insert(conn: Connection):
    if conn.engine.dialect.name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    else:
        from sqlalchemy.dialects.postgresql import insert
    return insert


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _utc(value) -> dt.datetime:
    ts = pd.Timestamp(value)
    ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
    return ts.to_pydatetime()


_READY = weakref.WeakSet()  # engines whose tables are known to be ready


def ensure_tables(conn: Connection) -> None:
    """Create what is missing, once per process and database.

    Changing a table's structure in PostgreSQL waits for every transaction using that table,
    even when nothing would change. So the structure is only touched when the catalogue says
    something is missing (the first start), never on an ordinary request: a request must not
    wait behind the worker writing a year of data.
    """
    if conn.engine in _READY:
        return
    metadata.create_all(conn, checkfirst=True)
    if conn.engine.dialect.name == "postgresql":
        has_geometry = conn.execute(sa.text(
            "SELECT 1 FROM information_schema.columns WHERE table_name = :t AND column_name = 'geometry'"),
            {"t": PLACES}).first()
        if not has_geometry:
            # The outline as a real geometry too, so GeoServer can publish the places as a layer.
            conn.execute(sa.text(f"ALTER TABLE {PLACES} ADD COLUMN IF NOT EXISTS geometry geometry(MultiPolygon, 4326)"))
        has_index = conn.execute(sa.text("SELECT 1 FROM pg_indexes WHERE indexname = :i"),
                                 {"i": f"{VALUES}_by_variable"}).first()
        if not has_index:
            conn.execute(sa.text(f"CREATE INDEX IF NOT EXISTS {VALUES}_by_variable ON {VALUES} (variable, level, time_utc)"))
        has_cell_geometry = conn.execute(sa.text(
            "SELECT 1 FROM information_schema.columns WHERE table_name = :t AND column_name = 'geometry'"),
            {"t": GRID_CELLS}).first()
        if not has_cell_geometry:
            conn.execute(sa.text(f"ALTER TABLE {GRID_CELLS} ADD COLUMN IF NOT EXISTS geometry geometry(Polygon, 4326)"))
        has_part_geometry = conn.execute(sa.text(
            "SELECT 1 FROM information_schema.columns WHERE table_name = :t AND column_name = 'geometry'"),
            {"t": AREA_PARTS}).first()
        if not has_part_geometry:
            conn.execute(sa.text(f"ALTER TABLE {AREA_PARTS} ADD COLUMN IF NOT EXISTS geometry geometry(MultiPolygon, 4326)"))
        views = {r[0] for r in conn.execute(sa.text(
            "SELECT viewname FROM pg_views WHERE viewname = ANY(:names)"), {"names": list(VIEW_SQL)})}
        for name, sql in VIEW_SQL.items():
            if name not in views:
                conn.execute(sa.text(sql))
    _READY.add(conn.engine)


# The two time layers GeoServer publishes. Times are UTC, each hour labelled by its start.
VIEW_SQL = {
    RAIN_MAP_VIEW: f"""
        CREATE OR REPLACE VIEW {RAIN_MAP_VIEW} AS
        SELECT v.cell_id, v.time_utc, v.rain_mm, v.stations_used, c.place_id, c.geometry
        FROM {GRID_VALUES} v JOIN {GRID_CELLS} c ON c.cell_id = v.cell_id""",
    RAIN_AREAS_VIEW: f"""
        CREATE OR REPLACE VIEW {RAIN_AREAS_VIEW} AS
        SELECT p.place_id, p.name, v.time_utc, v.value AS rain_mm, v.quality, v.source, p.geometry
        FROM {VALUES} v JOIN {PLACES} p ON p.place_id = v.place_id
        WHERE v.variable = 'rain_best' AND v.level = 'hour' AND p.kind = 'sub_catchment'""",
    # The same, cut to an area (filter on area_key): the cells' and sub-catchments' parts inside it.
    RAIN_MAP_AOI_VIEW: f"""
        CREATE OR REPLACE VIEW {RAIN_MAP_AOI_VIEW} AS
        SELECT a.area_key, v.cell_id, v.time_utc, v.rain_mm, v.stations_used, a.place_id, a.share, a.geometry
        FROM {GRID_VALUES} v JOIN {AREA_PARTS} a ON a.kind = 'cell' AND a.part_id = v.cell_id""",
    RAIN_AREAS_AOI_VIEW: f"""
        CREATE OR REPLACE VIEW {RAIN_AREAS_AOI_VIEW} AS
        SELECT a.area_key, a.place_id, p.name, v.time_utc, v.value AS rain_mm, v.quality, v.source, a.geometry
        FROM {VALUES} v JOIN {AREA_PARTS} a ON a.kind = 'place' AND a.part_id = v.place_id
        JOIN {PLACES} p ON p.place_id = a.place_id
        WHERE v.variable = 'rain_best' AND v.level = 'hour'""",
}


# --- places -------------------------------------------------------------------------------

def upsert_places(conn: Connection, rows: Sequence[dict]) -> int:
    """rows: place_id, name, kind, gauge_id, area_km2, geojson (dict), weights (dict or None)."""
    if not rows:
        return 0
    records = [dict(r, geojson=json.dumps(r["geojson"]),
                    weights=None if r.get("weights") is None else json.dumps(r["weights"])) for r in rows]
    stmt = _insert(conn)(places_table).values(records)
    stmt = stmt.on_conflict_do_update(index_elements=["place_id"], set_={
        c: getattr(stmt.excluded, c) for c in ("name", "kind", "gauge_id", "area_km2", "geojson", "weights")})
    conn.execute(stmt)
    if conn.engine.dialect.name == "postgresql":
        conn.execute(sa.text(
            f"UPDATE {PLACES} SET geometry = ST_Multi(ST_SetSRID(ST_GeomFromGeoJSON(geojson), 4326))"))
    return len(records)


def read_places(conn: Connection, kind: Optional[str] = None) -> List[dict]:
    query = sa.select(places_table).order_by(places_table.c.gauge_id, places_table.c.place_id)
    if kind:
        query = query.where(places_table.c.kind == kind)
    out = []
    for row in conn.execute(query).mappings():
        item = dict(row)
        item["geojson"] = json.loads(item["geojson"])
        item["weights"] = json.loads(item["weights"]) if item["weights"] else None
        out.append(item)
    return out


# --- values -------------------------------------------------------------------------------

def _rank_of(column):
    return sa.case({name: rank for name, rank in QUALITY_RANK.items()}, value=column, else_=0)


def write_values(conn: Connection, frame: pd.DataFrame, variable: str, level: str, unit: str,
                 quality, source, complete: Optional[pd.DataFrame] = None,
                 chunk_size: int = 5000, overwrite: bool = False) -> int:
    """Store a table of values (times UTC x places). NaN cells are not written.

    ``quality`` and ``source`` are one label, or a table of labels shaped like ``frame``.
    A value replaces a stored one of equal or lower rank (measured > final > provisional);
    with ``overwrite`` it always does (for totals, recomputed from their hours).
    """
    qualities = quality if isinstance(quality, pd.DataFrame) else None
    sources_ = source if isinstance(source, pd.DataFrame) else None
    if qualities is None and quality not in QUALITY_RANK:
        raise ValueError("quality must be provisional, final or measured")
    if frame.empty:
        return 0
    now = _now()
    records = []
    for place in frame.columns:
        column = frame[place]
        flags = complete[place] if complete is not None else None
        for time, value in column.items():
            if value is None or (isinstance(value, float) and np.isnan(value)):
                continue
            q = qualities[place].loc[time] if qualities is not None else quality
            if q not in QUALITY_RANK:
                raise ValueError(f"unknown quality {q!r}")
            records.append({
                "place_id": str(place), "variable": variable, "level": level, "time_utc": _utc(time),
                "value": float(value), "unit": unit, "quality": q,
                "source": sources_[place].loc[time] if sources_ is not None else source,
                "complete": True if flags is None else bool(flags.loc[time]), "updated_at": now,
            })
    stmt = _insert(conn)(values_table)
    replace = {c: getattr(stmt.excluded, c) for c in ("value", "unit", "quality", "source", "complete", "updated_at")}
    stmt = stmt.on_conflict_do_update(
        index_elements=["place_id", "variable", "level", "time_utc"], set_=replace,
        where=None if overwrite else _rank_of(stmt.excluded.quality) >= _rank_of(values_table.c.quality))
    for i in range(0, len(records), chunk_size):
        conn.execute(stmt, records[i:i + chunk_size])  # executemany: batched by the driver
    return len(records)


def read_values(conn: Connection, places: Sequence[str], variable: str, level: str,
                start=None, end=None, quality: Optional[str] = None) -> pd.DataFrame:
    """Long table: place_id, time_utc (UTC), value, unit, quality, source, complete.

    ``start`` included, ``end`` excluded.
    """
    t = values_table
    query = sa.select(t.c.place_id, t.c.time_utc, t.c.value, t.c.unit, t.c.quality, t.c.source, t.c.complete) \
        .where(t.c.place_id.in_(list(places)), t.c.variable == variable, t.c.level == level) \
        .order_by(t.c.place_id, t.c.time_utc)
    if start is not None:
        query = query.where(t.c.time_utc >= _utc(start))
    if end is not None:
        query = query.where(t.c.time_utc < _utc(end))
    if quality:
        query = query.where(t.c.quality == quality)
    frame = pd.DataFrame(conn.execute(query).mappings().all(),
                         columns=["place_id", "time_utc", "value", "unit", "quality", "source", "complete"])
    frame["time_utc"] = pd.to_datetime(frame["time_utc"], utc=True)
    return frame


def wide(frame: pd.DataFrame, places: Optional[Sequence[str]] = None) -> pd.DataFrame:
    """Long table from :func:`read_values` -> times x places."""
    table = frame.pivot(index="time_utc", columns="place_id", values="value") if not frame.empty \
        else pd.DataFrame(index=pd.DatetimeIndex([], tz="UTC"))
    return table.reindex(columns=list(places)) if places is not None else table


def last_time(conn: Connection, variable: str, level: str, quality: Optional[str] = None,
              place: Optional[str] = None, first: bool = False) -> Optional[pd.Timestamp]:
    """Newest (or, with ``first``, oldest) stored time of a variable at a level."""
    t = values_table
    query = sa.select((sa.func.min if first else sa.func.max)(t.c.time_utc)).where(t.c.variable == variable, t.c.level == level)
    if quality:
        query = query.where(t.c.quality == quality)
    if place:
        query = query.where(t.c.place_id == place)
    value = conn.execute(query).scalar()
    return None if value is None else pd.Timestamp(value).tz_localize("UTC") if pd.Timestamp(value).tzinfo is None \
        else pd.Timestamp(value).tz_convert("UTC")


def delete_variable(conn: Connection, variable: str, level: Optional[str] = None, start=None, end=None) -> int:
    """Drop the stored values of a variable (one level or all), optionally within [start, end)."""
    t = values_table
    stmt = sa.delete(t).where(t.c.variable == variable)
    if level:
        stmt = stmt.where(t.c.level == level)
    if start is not None:
        stmt = stmt.where(t.c.time_utc >= _utc(start))
    if end is not None:
        stmt = stmt.where(t.c.time_utc < _utc(end))
    return conn.execute(stmt).rowcount or 0


def station_span(conn: Connection, variable: str = "rain") -> Tuple[Optional[pd.Timestamp], Optional[pd.Timestamp]]:
    """First and last hour (start, UTC) with a station value."""
    t = station_values_table
    low, high = conn.execute(sa.select(sa.func.min(t.c.time_utc), sa.func.max(t.c.time_utc))
                             .where(t.c.variable == variable, t.c.value.isnot(None))).one()
    fix = lambda v: None if v is None else (pd.Timestamp(v).tz_localize("UTC") if pd.Timestamp(v).tzinfo is None
                                            else pd.Timestamp(v).tz_convert("UTC"))
    return fix(low), fix(high)


def delete_values(conn: Connection, level: str, before, quality: Optional[str] = None) -> int:
    """Drop old values of a level (the 15-minute values are kept for a week only)."""
    t = values_table
    stmt = sa.delete(t).where(t.c.level == level, t.c.time_utc < _utc(before))
    if quality:
        stmt = stmt.where(t.c.quality == quality)
    return conn.execute(stmt).rowcount or 0


def coverage(conn: Connection) -> List[dict]:
    """For the status page: first and last time, and rows, per variable, level and quality."""
    t = values_table
    query = sa.select(t.c.variable, t.c.level, t.c.quality, sa.func.min(t.c.time_utc), sa.func.max(t.c.time_utc),
                      sa.func.count()).group_by(t.c.variable, t.c.level, t.c.quality) \
        .order_by(t.c.variable, t.c.level, t.c.quality)
    return [{"variable": v, "level": lv, "quality": q, "first": str(a), "last": str(b), "rows": n}
            for v, lv, q, a, b, n in conn.execute(query)]


# --- stations -----------------------------------------------------------------------------

def upsert_station_sites(conn: Connection, sites: pd.DataFrame, network: str) -> int:
    if sites.empty:
        return 0
    now = _now()
    records = [{"station_id": r.station_id, "name": r.name, "lat": float(r.lat), "lon": float(r.lon),
                "network": network, "updated_at": now} for r in sites.itertuples()]
    stmt = _insert(conn)(station_sites_table)
    stmt = stmt.on_conflict_do_update(index_elements=["station_id"], set_={
        c: getattr(stmt.excluded, c) for c in ("name", "lat", "lon", "network", "updated_at")})
    conn.execute(stmt, records)
    return len(records)


def read_station_sites(conn: Connection) -> pd.DataFrame:
    rows = conn.execute(sa.select(station_sites_table).order_by(station_sites_table.c.station_id)).mappings().all()
    return pd.DataFrame(rows, columns=["station_id", "name", "lat", "lon", "network", "updated_at"])


def write_station_values(conn: Connection, values: pd.DataFrame, variable: str, source: str,
                         chunk_size: int = 5000) -> int:
    """values: station_id, start_utc, label_utc, value (None = no value). Newer answers replace older ones."""
    if values.empty:
        return 0
    now = _now()
    records = [{"station_id": r.station_id, "variable": variable, "time_utc": _utc(r.start_utc),
                "value": None if r.value is None or (isinstance(r.value, float) and np.isnan(r.value)) else float(r.value),
                "label_utc": _utc(r.label_utc), "source": source, "updated_at": now} for r in values.itertuples()]
    stmt = _insert(conn)(station_values_table)
    stmt = stmt.on_conflict_do_update(index_elements=["station_id", "variable", "time_utc"], set_={
        c: getattr(stmt.excluded, c) for c in ("value", "label_utc", "source", "updated_at")})
    for i in range(0, len(records), chunk_size):
        conn.execute(stmt, records[i:i + chunk_size])
    return len(records)


def read_station_values(conn: Connection, variable: str, start=None, end=None,
                        station_ids: Optional[Sequence[str]] = None) -> pd.DataFrame:
    """Hourly station values as a table: times (UTC, start of hour) x station ids; NaN = no value."""
    t = station_values_table
    query = sa.select(t.c.station_id, t.c.time_utc, t.c.value).where(t.c.variable == variable)
    if start is not None:
        query = query.where(t.c.time_utc >= _utc(start))
    if end is not None:
        query = query.where(t.c.time_utc < _utc(end))
    if station_ids is not None:
        query = query.where(t.c.station_id.in_(list(station_ids)))
    frame = pd.DataFrame(conn.execute(query).mappings().all(), columns=["station_id", "time_utc", "value"])
    if frame.empty:
        return pd.DataFrame(index=pd.DatetimeIndex([], tz="UTC"))
    frame["time_utc"] = pd.to_datetime(frame["time_utc"], utc=True)
    frame["value"] = pd.to_numeric(frame["value"], errors="coerce")
    return frame.pivot(index="time_utc", columns="station_id", values="value").sort_index()


def last_station_time(conn: Connection, variable: str = "rain") -> Optional[pd.Timestamp]:
    t = station_values_table
    value = conn.execute(sa.select(sa.func.max(t.c.time_utc)).where(t.c.variable == variable, t.c.value.isnot(None))).scalar()
    if value is None:
        return None
    ts = pd.Timestamp(value)
    return ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")


# --- models -------------------------------------------------------------------------------

def save_model(conn: Connection, gauge_id: int, params: Dict[str, float], scores: dict) -> None:
    stmt = _insert(conn)(models_table).values(gauge_id=gauge_id, params=json.dumps(params),
                                              scores=json.dumps(scores), calibrated_at=_now(),
                                              state=None, state_day=None)
    stmt = stmt.on_conflict_do_update(index_elements=["gauge_id"], set_={
        "params": stmt.excluded.params, "scores": stmt.excluded.scores,
        "calibrated_at": stmt.excluded.calibrated_at, "state": None, "state_day": None})
    conn.execute(stmt)


def save_state(conn: Connection, gauge_id: int, state: dict, day: dt.date) -> None:
    conn.execute(sa.update(models_table).where(models_table.c.gauge_id == gauge_id)
                 .values(state=json.dumps(state), state_day=day))


def read_models(conn: Connection) -> Dict[int, dict]:
    out = {}
    for row in conn.execute(sa.select(models_table)).mappings():
        item = dict(row)
        item["params"] = json.loads(item["params"])
        item["scores"] = json.loads(item["scores"])
        item["state"] = json.loads(item["state"]) if item["state"] else None
        out[item["gauge_id"]] = item
    return out


def save_trial(conn: Connection, gauge_id: int, objective: str, params: dict, scores: dict, comparison: dict) -> None:
    stmt = _insert(conn)(trials_table).values(gauge_id=gauge_id, objective=objective, params=json.dumps(params),
                                              scores=json.dumps(scores), comparison=json.dumps(comparison),
                                              created_at=_now())
    stmt = stmt.on_conflict_do_update(index_elements=["gauge_id"], set_={
        c: stmt.excluded[c] for c in ("objective", "params", "scores", "comparison", "created_at")})
    conn.execute(stmt)


def read_trials(conn: Connection) -> Dict[int, dict]:
    out = {}
    for row in conn.execute(sa.select(trials_table)).mappings():
        item = dict(row)
        for key in ("params", "scores", "comparison"):
            item[key] = json.loads(item[key])
        out[item["gauge_id"]] = item
    return out


def delete_trial(conn: Connection, gauge_id: int) -> None:
    conn.execute(sa.delete(trials_table).where(trials_table.c.gauge_id == gauge_id))


def save_rating(conn: Connection, gauge_id: int, station_id: int, station_name: str, curve: dict,
                scores: dict, trust: str) -> None:
    stmt = _insert(conn)(ratings_table).values(gauge_id=gauge_id, station_id=station_id, station_name=station_name,
                                               curve=json.dumps(curve), scores=json.dumps(scores), trust=trust,
                                               fitted_at=_now())
    stmt = stmt.on_conflict_do_update(index_elements=["gauge_id"], set_={
        c: stmt.excluded[c] for c in ("station_id", "station_name", "curve", "scores", "trust", "fitted_at")})
    conn.execute(stmt)


def update_rating_scores(conn: Connection, gauge_id: int, scores: dict) -> None:
    conn.execute(sa.update(ratings_table).where(ratings_table.c.gauge_id == gauge_id)
                 .values(scores=json.dumps(scores)))


def read_ratings(conn: Connection) -> Dict[int, dict]:
    out = {}
    for row in conn.execute(sa.select(ratings_table)).mappings():
        item = dict(row)
        item["curve"] = json.loads(item["curve"])
        item["scores"] = json.loads(item["scores"])
        out[item["gauge_id"]] = item
    return out


# --- the map of measured rain --------------------------------------------------------------

def grid_cell_ids(conn: Connection) -> List[str]:
    return [r[0] for r in conn.execute(sa.select(grid_cells_table.c.cell_id).order_by(grid_cells_table.c.cell_id))]


def replace_grid_cells(conn: Connection, cells: pd.DataFrame) -> int:
    """Store the cells (cell_id, place_id, lon, lat, west, south, east, north), replacing any
    other set: the values of cells no longer in the grid go with them."""
    keep = list(cells["cell_id"])
    conn.execute(grid_values_table.delete().where(grid_values_table.c.cell_id.notin_(keep)))
    conn.execute(grid_cells_table.delete().where(grid_cells_table.c.cell_id.notin_(keep)))
    columns = ["cell_id", "place_id", "lon", "lat", "west", "south", "east", "north"]
    records = cells[columns].to_dict("records")
    stmt = _insert(conn)(grid_cells_table)
    stmt = stmt.on_conflict_do_update(index_elements=["cell_id"], set_={
        c: getattr(stmt.excluded, c) for c in columns[1:]})
    for i in range(0, len(records), 2000):
        conn.execute(stmt, records[i:i + 2000])
    if conn.engine.dialect.name == "postgresql":
        conn.execute(sa.text(f"UPDATE {GRID_CELLS} SET geometry = ST_MakeEnvelope(west, south, east, north, 4326)"))
    return len(records)


def write_grid_values(conn: Connection, rain: pd.DataFrame, used: pd.DataFrame, chunk_size: int = 5000) -> int:
    """The map's hours (times x cell ids), replacing those hours whole; cells without value are
    not stored (nothing drawn there)."""
    if rain.empty:
        return 0
    times = [_utc(t) for t in rain.index]
    conn.execute(grid_values_table.delete().where(grid_values_table.c.time_utc.in_(times)))
    values = rain.to_numpy(dtype=float)
    counts = used.reindex(index=rain.index, columns=rain.columns).fillna(0).to_numpy(dtype=int)
    rows, cols = np.nonzero(~np.isnan(values))
    cell_ids = list(rain.columns)
    records = [{"cell_id": cell_ids[c], "time_utc": times[r], "rain_mm": round(float(values[r, c]), 3),
                "stations_used": int(counts[r, c])} for r, c in zip(rows, cols)]
    stmt = _insert(conn)(grid_values_table)
    stmt = stmt.on_conflict_do_update(index_elements=["cell_id", "time_utc"], set_={
        "rain_mm": stmt.excluded.rain_mm, "stations_used": stmt.excluded.stations_used})
    for i in range(0, len(records), chunk_size):
        conn.execute(stmt, records[i:i + chunk_size])
    return len(records)


def grid_hours(conn: Connection, start, end) -> int:
    """How many hours of [start, end) the map has."""
    t = grid_values_table
    return int(conn.execute(sa.select(sa.func.count(sa.distinct(t.c.time_utc)))
                            .where(t.c.time_utc >= _utc(start), t.c.time_utc < _utc(end))).scalar() or 0)


def read_grid_values(conn: Connection, start, end) -> pd.DataFrame:
    t = grid_values_table
    query = sa.select(t.c.cell_id, t.c.time_utc, t.c.rain_mm, t.c.stations_used) \
        .where(t.c.time_utc >= _utc(start), t.c.time_utc < _utc(end))
    frame = pd.DataFrame(conn.execute(query).mappings().all(),
                         columns=["cell_id", "time_utc", "rain_mm", "stations_used"])
    if not frame.empty:
        frame["time_utc"] = pd.to_datetime(frame["time_utc"], utc=True)
    return frame


def delete_grid_hours(conn: Connection, before, keep: Sequence[Tuple[object, object]] = ()) -> int:
    """Remove the map's hours before ``before``, except those inside the ``keep`` periods."""
    t = grid_values_table
    condition = t.c.time_utc < _utc(before)
    for start, end in keep:
        condition = condition & ~((t.c.time_utc >= _utc(start)) & (t.c.time_utc < _utc(end)))
    return conn.execute(t.delete().where(condition)).rowcount or 0


# --- the areas the rain is shown for ---------------------------------------------------------

def has_area(conn: Connection, key: str) -> bool:
    return conn.execute(sa.select(areas_table.c.area_key).where(areas_table.c.area_key == key)).first() is not None


def write_area(conn: Connection, area: dict, parts: Sequence[dict]) -> int:
    """Store an area (area_key, reach_id, variant_key, area_km2, geojson dict) and its parts
    (kind, part_id, place_id, share, area_km2, geojson dict). The key names the content, so a copy
    already there (another request stored it meanwhile) is kept as it is: no error, no duplicate."""
    key = area["area_key"]
    records = [dict(p, area_key=key, geojson=json.dumps(p["geojson"])) for p in parts]
    if records:
        conn.execute(_insert(conn)(area_parts_table).on_conflict_do_nothing(), records)
    conn.execute(_insert(conn)(areas_table).values(**dict(area, geojson=json.dumps(area["geojson"]), updated_at=_now()))
                 .on_conflict_do_nothing())
    if conn.engine.dialect.name == "postgresql":
        conn.execute(sa.text(
            f"UPDATE {AREA_PARTS} SET geometry = ST_Multi(ST_CollectionExtract("
            f"ST_SetSRID(ST_GeomFromGeoJSON(geojson), 4326), 3)) WHERE area_key = :k AND geometry IS NULL"), {"k": key})
    return len(records)


def read_area_parts(conn: Connection, key: str, kind: str = "cell") -> pd.DataFrame:
    """The parts of an area: part_id, place_id, share, area_km2, geojson (dict)."""
    t = area_parts_table
    query = sa.select(t.c.part_id, t.c.place_id, t.c.share, t.c.area_km2, t.c.geojson) \
        .where(t.c.area_key == key, t.c.kind == kind).order_by(t.c.part_id)
    frame = pd.DataFrame(conn.execute(query).mappings().all(),
                         columns=["part_id", "place_id", "share", "area_km2", "geojson"])
    if not frame.empty:
        frame["geojson"] = frame["geojson"].map(json.loads)
    return frame


# --- climate around 2050 -------------------------------------------------------------------

def write_climate(conn: Connection, months: pd.DataFrame) -> int:
    """Upsert monthly climate rows (model, year, month, rain_mm, temp_c, heavy_days, days)."""
    if months.empty:
        return 0
    now = _now()
    records = [{"model": str(r.model), "year": int(r.year), "month": int(r.month),
                "rain_mm": None if pd.isna(r.rain_mm) else float(r.rain_mm),
                "temp_c": None if pd.isna(r.temp_c) else float(r.temp_c),
                "heavy_days": int(r.heavy_days), "days": int(r.days), "updated_at": now}
               for r in months.itertuples(index=False)]
    stmt = _insert(conn)(climate_table)
    stmt = stmt.on_conflict_do_update(
        index_elements=["model", "year", "month"],
        set_={c: stmt.excluded[c] for c in ("rain_mm", "temp_c", "heavy_days", "days", "updated_at")})
    conn.execute(stmt, records)
    return len(records)


def read_climate(conn: Connection) -> pd.DataFrame:
    t = climate_table
    rows = conn.execute(sa.select(t.c.model, t.c.year, t.c.month, t.c.rain_mm, t.c.temp_c, t.c.heavy_days, t.c.days)
                        .order_by(t.c.model, t.c.year, t.c.month)).mappings().all()
    return pd.DataFrame(rows, columns=["model", "year", "month", "rain_mm", "temp_c", "heavy_days", "days"])


# --- jobs ---------------------------------------------------------------------------------

def mark_job(conn: Connection, job: str, chunk: str, status: str, rows: int = 0, message: str = "") -> None:
    stmt = _insert(conn)(jobs_table).values(job=job, chunk=chunk, status=status, rows=rows,
                                            message=message[:2000], updated_at=_now())
    stmt = stmt.on_conflict_do_update(index_elements=["job", "chunk"], set_={
        "status": stmt.excluded.status, "rows": stmt.excluded.rows,
        "message": stmt.excluded.message, "updated_at": stmt.excluded.updated_at})
    conn.execute(stmt)


def read_setting(conn: Connection, key: str, default: str) -> str:
    row = conn.execute(sa.select(settings_table.c.value).where(settings_table.c.key == key)).first()
    return row[0] if row else default


def write_setting(conn: Connection, key: str, value: str) -> None:
    stmt = _insert(conn)(settings_table).values(key=key, value=value, updated_at=_now())
    conn.execute(stmt.on_conflict_do_update(index_elements=["key"], set_={
        "value": stmt.excluded.value, "updated_at": stmt.excluded.updated_at}))


def done_chunks(conn: Connection, job: str) -> set:
    query = sa.select(jobs_table.c.chunk).where(jobs_table.c.job == job, jobs_table.c.status == "done")
    return {r[0] for r in conn.execute(query)}


def recent_chunks(conn: Connection, job: str, since) -> List[str]:
    """Chunks of ``job`` marked done since ``since``."""
    t = jobs_table
    query = sa.select(t.c.chunk).where(t.c.job == job, t.c.status == "done", t.c.updated_at >= _utc(since))
    return [r[0] for r in conn.execute(query)]


def read_jobs(conn: Connection) -> List[dict]:
    query = sa.select(jobs_table).order_by(jobs_table.c.job, jobs_table.c.chunk)
    return [dict(r, updated_at=str(r["updated_at"])) for r in conn.execute(query).mappings()]
