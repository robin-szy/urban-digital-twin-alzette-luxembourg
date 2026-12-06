import pandas as pd

import eddie.geoserver as gs
from eddie.digitaltwin import setup_environment
from eddie.tasks import app

from eddie_precip_interpolation import aoi_scope, db
from eddie_precip_interpolation.interpolate import IDWConfig, idw_grid


# ============================================================
# EDDIE TABLES
# ============================================================

OBSERVATIONS_TABLE = "weather_observations"
STATIONS_TABLE = "weather_stations"
# AOI change (Robin, 2026-11-26): AOI_TABLE = "aoi_alzette_35_50_300m" is no longer read.
# The area is the current reach's "precipitation" binding from the AOI module (aoi_scope.py).

OUTPUT_TABLE = "precipitation_interpolated_latest"
# AOI change: the history of every area is stored here; the old name is now a view of the
# current area, which GeoServer publishes as before (aoi_scope.HISTORY_VIEW).
HISTORY_TABLE = aoi_scope.HISTORY_STORE


# ============================================================
# PRECIPITATION CONFIGURATION
# ============================================================

IDW_CONFIG = IDWConfig(
    resolution_m=100.0,
    power=1.0,
    max_stations=5,
    search_radius_m=15_000.0,
    min_stations=3,
    fallback_radius_m=None,
    metric_crs="EPSG:2169",
)

# AOI change (Robin, 2026-11-26): the AOI area is ~20x larger than the old band, so its grid uses
# 500 m cells; everything else is IDW_CONFIG unchanged (see aoi_scope.py).
AOI_IDW_CONFIG = aoi_scope.aoi_config(IDW_CONFIG)


def _latest_usable_timestamp(
    observations_df: pd.DataFrame,
    minimum_stations: int,
):
    """
    Find the newest timestamp having at least `minimum_stations`
    valid precipitation observations.
    """

    observations = observations_df.copy()

    observations["datetime"] = pd.to_datetime(
        observations["datetime"],
        utc=True,
        errors="coerce",
    )

    observations["value"] = pd.to_numeric(
        observations["value"],
        errors="coerce",
    )

    valid = observations.dropna(
        subset=["datetime", "value"]
    )

    if valid.empty:
        raise RuntimeError(
            "No valid precipitation observations are available."
        )

    counts = (
        valid.groupby("datetime")["station_id"]
        .nunique()
        .sort_index()
    )

    usable = counts[counts >= minimum_stations]

    if usable.empty:
        raise RuntimeError(
            f"No timestamp has at least "
            f"{minimum_stations} valid precipitation stations."
        )

    return usable.index.max()


@app.task(
    name="eddie_precip_interpolation.tasks.derive_precipitation"
)
def derive_precipitation(timestamp_iso=None) -> dict:
    """
    Produce an IDW precipitation surface for the requested timestamp.

    If timestamp_iso is None, use the latest timestamp having
    enough valid station observations.
    """

    engine = setup_environment.get_database()

    with engine.connect() as conn:

        # ----------------------------------------------------
        # 1. Read precipitation observations
        # ----------------------------------------------------

        observations_df = db.read_precipitation_observations(
            conn,
            OBSERVATIONS_TABLE,
        )

        # ----------------------------------------------------
        # 2. Determine timestamp
        # ----------------------------------------------------

        if timestamp_iso is None:
            timestamp = _latest_usable_timestamp(
                observations_df,
                IDW_CONFIG.min_stations,
            )

        else:
            timestamp = pd.Timestamp(timestamp_iso)

            if timestamp.tzinfo is None:
                timestamp = timestamp.tz_localize("UTC")
            else:
                timestamp = timestamp.tz_convert("UTC")

            check = observations_df.copy()

            check["datetime"] = pd.to_datetime(
                check["datetime"],
                utc=True,
                errors="coerce",
            )

            check["value"] = pd.to_numeric(
                check["value"],
                errors="coerce",
            )

            available = check[
                (check["datetime"] == timestamp)
                & check["value"].notna()
            ]["station_id"].nunique()

            if available < IDW_CONFIG.min_stations:
                raise RuntimeError(
                    f"Timestamp {timestamp.isoformat()} has only "
                    f"{available} valid stations; "
                    f"minimum required is "
                    f"{IDW_CONFIG.min_stations}."
                )

        # ----------------------------------------------------
        # 3. Read station geometries
        # ----------------------------------------------------

        stations_gdf = db.read_station_geometries(
            conn,
            STATIONS_TABLE,
        )

        # ----------------------------------------------------
        # 4. Read AOI
        # ----------------------------------------------------

        # AOI change: the current reach's area, was db.read_aoi(conn, AOI_TABLE).
        aoi_gdf, scope = aoi_scope.current_aoi(conn)

        # ----------------------------------------------------
        # 5. Run IDW precipitation + quality model
        # ----------------------------------------------------

        result_gdf = idw_grid(
            stations_gdf=stations_gdf,
            observations_df=observations_df,
            aoi_gdf=aoi_gdf,
            timestamp=timestamp,
            config=AOI_IDW_CONFIG,  # AOI change: 500 m cells
        )

        # ----------------------------------------------------
        # 6. Store latest interpolation
        # ----------------------------------------------------

        db.ensure_interpolated_latest_table(
            conn,
            OUTPUT_TABLE,
        )

        rows_written = db.replace_interpolated_latest(
            conn,
            result_gdf,
            OUTPUT_TABLE,
        )
        aoi_scope.stamp_latest(conn, OUTPUT_TABLE, scope)  # AOI change: which area it shows

        # ----------------------------------------------------
        # 7. Publish through GeoServer
        # ----------------------------------------------------

        workspace_name = (
            gs.Workspaces.INPUT_LAYERS_WORKSPACE
        )

        data_store = gs.create_main_db_store(
            workspace_name
        )

        gs.create_datastore_layer(
            conn,
            workspace_name,
            data_store,
            OUTPUT_TABLE,
        )

    # --------------------------------------------------------
    # 8. Task report
    # --------------------------------------------------------

    quality_counts = (
        result_gdf["quality_class"]
        .value_counts()
        .to_dict()
    )

    spatial_counts = (
        result_gdf["spatial_status"]
        .value_counts()
        .to_dict()
    )

    return {
        "timestamp": timestamp.isoformat(),
        "rows_written": rows_written,
        "reach_id": scope.reach_id,  # AOI change
        "variant_key": scope.variant_key,
        "degraded": scope.degraded,
        "layer": OUTPUT_TABLE,
        "quality": quality_counts,
        "spatial_status": spatial_counts,
    }


@app.task(
    name="eddie_precip_interpolation.tasks.derive_precipitation_history"
)
def derive_precipitation_history(start_iso=None, end_iso=None) -> dict:
    """
    Generate historical IDW precipitation surfaces.

    Reuse complete surfaces already stored in PostGIS.
    Compute only missing timestamps.
    Build the spatial grid only once per task.

    The cache assumes the AOI, grid resolution and IDW configuration
    have not changed since the stored surfaces were generated.
    """

    import sqlalchemy as sa
    from eddie_precip_interpolation.interpolate import (
        build_grid,
        _to_metric,
    )

    engine = setup_environment.get_database()

    with engine.connect() as conn:

        # 1. Read and validate observations.
        observations_df = db.read_precipitation_observations(
            conn, OBSERVATIONS_TABLE
        )

        observations = observations_df.copy()
        observations["datetime"] = pd.to_datetime(
            observations["datetime"], utc=True, errors="coerce"
        )
        observations["value"] = pd.to_numeric(
            observations["value"], errors="coerce"
        )

        valid = observations.dropna(subset=["datetime", "value"])

        counts = (
            valid.groupby("datetime")["station_id"]
            .nunique()
            .sort_index()
        )

        timestamps = counts[
            counts >= IDW_CONFIG.min_stations
        ].index

        if start_iso is not None:
            start_time = pd.to_datetime(start_iso, utc=True)
            timestamps = timestamps[timestamps >= start_time]

        if end_iso is not None:
            end_time = pd.to_datetime(end_iso, utc=True)
            timestamps = timestamps[timestamps <= end_time]

        if len(timestamps) == 0:
            raise RuntimeError(
                "No usable precipitation timestamps found "
                "for the requested period."
            )

        # 2. Load static spatial inputs and build the grid once.
        stations_gdf = db.read_station_geometries(
            conn, STATIONS_TABLE
        )
        # AOI change: the current reach's area, was db.read_aoi(conn, AOI_TABLE).
        aoi_gdf, scope = aoi_scope.current_aoi(conn)

        aoi_metric = _to_metric(aoi_gdf, AOI_IDW_CONFIG.metric_crs)

        grid_gdf = build_grid(
            aoi_metric,
            AOI_IDW_CONFIG.resolution_m,  # AOI change: 500 m cells
            AOI_IDW_CONFIG.metric_crs,
        )

        if grid_gdf.empty:
            raise RuntimeError("The AOI produced an empty grid.")

        expected_cells = len(grid_gdf)

        # 3. Ensure the history table exists.
        # AOI change: also migrates the old table once and refreshes the published view.
        aoi_scope.prepare_history(conn, db.ensure_interpolated_history_table)

        history_table = db._interpolated_history_table(
            HISTORY_TABLE
        )

        # 4. Find complete timestamps already in PostGIS.
        cache_query = (
            sa.select(
                history_table.c.datetime,
                sa.func.count().label("row_count"),
                sa.func.count(
                    sa.distinct(history_table.c.grid_id)
                ).label("unique_cells"),
            )
            .where(
                history_table.c.datetime >=
                timestamps.min().to_pydatetime(),
                history_table.c.datetime <=
                timestamps.max().to_pydatetime(),
                # AOI change: only surfaces of this very area count as already computed.
                aoi_scope.scope_where(history_table, scope),
            )
            .group_by(history_table.c.datetime)
        )

        cached_timestamps = set()

        for record in conn.execute(cache_query):
            dt, row_count, unique_cells = record

            if (
                row_count == expected_cells
                and unique_cells == expected_cells
            ):
                cached_timestamps.add(
                    pd.to_datetime(dt, utc=True)
                )

        missing_timestamps = [
            ts for ts in timestamps
            if ts not in cached_timestamps
        ]

        rows_written = 0

        # 5. Interpolate only missing timestamps.
        if missing_timestamps:

            # Retain invalid measurement values for those timestamps,
            # so existing missing-station quality metrics are preserved.
            observations_needed = observations_df.loc[
                observations["datetime"].isin(missing_timestamps)
            ].copy()

            for timestamp in missing_timestamps:

                result_gdf = idw_grid(
                    stations_gdf=stations_gdf,
                    observations_df=observations_needed,
                    aoi_gdf=aoi_metric,
                    timestamp=timestamp,
                    config=AOI_IDW_CONFIG,  # AOI change: 500 m cells
                    grid_gdf=grid_gdf,
                )

                rows_written += db.write_interpolated_history(
                    conn,
                    result_gdf,
                    HISTORY_TABLE,
                    scope,  # AOI change: stamped on every row
                )

            # Publish only when new surfaces were generated.
            workspace_name = (
                gs.Workspaces.INPUT_LAYERS_WORKSPACE
            )

            data_store = gs.create_main_db_store(
                workspace_name
            )

            gs.create_datastore_layer(
                conn,
                workspace_name,
                data_store,
                aoi_scope.HISTORY_VIEW,  # AOI change: the published name, now the view
            )

    return {
        # Total available surfaces, including cached ones.
        # This preserves the existing frontend availability check.
        "surface_count": len(timestamps),
        "computed_surface_count": len(missing_timestamps),
        "cached_surface_count": (
            len(timestamps) - len(missing_timestamps)
        ),
        "rows_written": rows_written,
        "first_timestamp": timestamps.min().isoformat(),
        "last_timestamp": timestamps.max().isoformat(),
        "layer": aoi_scope.HISTORY_VIEW,  # AOI change
        "reach_id": scope.reach_id,
        "variant_key": scope.variant_key,
    }

@app.task(
    name="eddie_precip_interpolation.tasks.derive_live_precipitation"
)
def derive_live_precipitation(dry_run=False):
    """Update the separate Present rainfall test layer from ASTA Live WFS."""
    import json
    from urllib.request import urlopen

    import sqlalchemy as sa

    url = (
        "https://wms.inspire.geoportail.lu/geoserver/ml/wfs"
        "?service=WFS&version=2.0.0&request=GetFeature"
        "&typeNames=MF.PointTimeSeriesObservation_Live_ASTA_sum_nn050"
        "&outputFormat=application/json&count=500"
    )

    station_ids = {
        "AGM_013", "AGM_015", "AGM_019", "AGM_028", "AGM_038"
    }

    with urlopen(url, timeout=30) as response:
        features = json.load(response).get("features", [])

    rows = []

    for feature in features:
        p = feature.get("properties") or {}
        station_id = str(
            p.get("featureofinterest_xlink_href") or ""
        ).split("/")[-1]

        if station_id not in station_ids:
            continue

        raw_time = pd.to_datetime(
            p.get("datetime"), utc=True, errors="coerce"
        )
        candidate_time = pd.to_datetime(
            f"{p.get('day')}T{p.get('time')}",
            utc=True,
            errors="coerce",
        )
        value = pd.to_numeric(
            p.get("sum_nn050"), errors="coerce"
        )

        if pd.isna(raw_time) or pd.isna(candidate_time):
            continue
        if pd.isna(value):
            continue

        # Temporary interpretation: ASTA's raw datetime is one
        # hour ahead of the timestamp derived from day + time.
        # Preserve both times until the source convention is confirmed.
        if raw_time != candidate_time + pd.Timedelta(hours=1):
            raise RuntimeError(
                f"Unexpected timestamp difference for {station_id}: "
                f"raw={raw_time}, candidate={candidate_time}"
            )

        rows.append({
            "station_id": station_id,
            "datetime": candidate_time,
            "source_datetime": raw_time,
            "value": float(value),
        })

    observations = pd.DataFrame(rows)

    if observations.empty:
        raise RuntimeError("No valid ASTA live observations found.")

    observations = observations.drop_duplicates(
        subset=["station_id", "datetime"], keep="last"
    )

    counts = observations.groupby("datetime")["station_id"].nunique()
    usable = counts[counts >= IDW_CONFIG.min_stations]

    if usable.empty:
        raise RuntimeError(
            "No synchronized timestamp has enough valid stations."
        )

    timestamp = usable.index.max()
    current = observations[
        observations["datetime"] == timestamp
    ].copy()

    engine = setup_environment.get_database()
    target_table = "precip_live_test"

    with engine.connect() as conn:
        has_stations = conn.execute(sa.text("SELECT to_regclass(:t)"), {"t": STATIONS_TABLE}).scalar() is not None
    if not has_stations:
        # The station positions come from eddie_alzette_ingest, which was only run by hand
        # (2026-12-05: until then every run failed with 'relation "weather_stations" does not exist').
        from eddie_alzette_ingest.tasks import fetch_precipitation  # pylint: disable=import-outside-toplevel
        fetch_precipitation("incremental")

    with engine.connect() as conn:
        # Created on the first run (2026-12-05: without it every run failed with 'relation
        # "precip_live_test" does not exist', so the table was never written).
        db.ensure_interpolated_latest_table(conn, target_table)
        conn.commit()
        stored = conn.execute(
            sa.text("SELECT MAX(datetime) FROM precip_live_test")
        ).scalar()

        # AOI change: the area of the current reach (was db.read_aoi(conn, AOI_TABLE) below).
        aoi_gdf, scope = aoi_scope.current_aoi(conn)
        # AOI change: a stored surface of ANOTHER area is replaced even without a newer reading.
        same_area = aoi_scope.latest_reach(conn, target_table) == scope.reach_id

        if stored is not None and same_area:
            previous = pd.to_datetime(stored, utc=True)
            if timestamp <= previous:
                return {
                    "status": "skipped",
                    "reason": "No newer observation",
                    "latest_stored": previous.isoformat(),
                }

        stations_gdf = db.read_station_geometries(
            conn, STATIONS_TABLE
        )
        result = idw_grid(
            stations_gdf=stations_gdf,
            observations_df=current,
            aoi_gdf=aoi_gdf,
            timestamp=timestamp,
            config=AOI_IDW_CONFIG,  # AOI change: 500 m cells
        )

        if result.empty:
            raise RuntimeError("Interpolation returned no grid cells.")

        report = {
            "status": "dry_run" if dry_run else "updated",
            "timestamp_provisional_utc": timestamp.isoformat(),
            "source_datetime_utc": current[
                "source_datetime"
            ].iloc[0].isoformat(),
            "stations_used": current["station_id"].nunique(),
            "grid_cells": len(result),
            "minimum_mm": float(result["precipitation_mm"].min()),
            "maximum_mm": float(result["precipitation_mm"].max()),
            "table": target_table,
        }

        if dry_run:
            return report

        db.replace_interpolated_latest(
            conn, result, target_table
        )
        aoi_scope.stamp_latest(conn, target_table, scope)  # AOI change

        return report

# ============================================================
# AUTOMATIC PRESENT PRECIPITATION UPDATE
# ============================================================

from celery.schedules import crontab

app.conf.beat_schedule.update({
    "alzette-live-precipitation-every-15-minutes": {
        "task": "eddie_precip_interpolation.tasks.derive_live_precipitation",
        "schedule": crontab(minute="*/15"),
        "kwargs": {"dry_run": False},
        "options": {"expires": 600},
    },
})
