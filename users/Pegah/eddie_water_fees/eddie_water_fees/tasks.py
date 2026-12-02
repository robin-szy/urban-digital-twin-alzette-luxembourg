"""EDDIE Celery task: Pegah's 15-minute gauge tariff and seasonal-rain scenario 2.

building_population (PostGIS) -> the two models -> extra columns on the same rows
-> <table>_4326 view -> GeoServer -> the existing "Water fees (model result)" layer.

The values are written in place, so nothing new has to be added to the PostGIS schema
of the map: the fee of a building is a column of the row the map already draws.
A run recomputes the columns for one scope only (the newest in the table, or the
``reach_id`` / ``variant_key`` given), leaving the other scopes' rows untouched.

Re-running the population model replaces its scope's rows, which resets these
columns for that scope to NULL; run this task again afterwards.
"""
from __future__ import annotations

import geopandas as gpd
import numpy as np  # AOI change: typed NULL columns in not_computed_fee_table
import pandas as pd
import sqlalchemy as sa
from eddie.digitaltwin import setup_environment
from eddie.tasks import app
from eddie_base_data.ingest import transactional
from eddie_base_data.publish import publish_view

from .gauge_timeseries import (
    GAUGES,
    KM_START,  # AOI change: these three are only used as the fallback reach (see reach_extent)
    KM_END,
    RIVER_NAME,
    fee_table,
    load_readings,
    load_water_areas,
    markers_from_postgis,
    period,
    section_areas,
    volume_series,
)
from .map_style import apply as apply_fee_map_style
from .rain_fee import DEFAULT_RAINWATER_UNIT_PRICE, rain_table
from .scenarios import (
    DEFAULT_DISTANCE_THRESHOLD_M,
    DEFAULT_FLOOD_RISK_BASE_FEE,
    DEFAULT_M3_PER_PERSON,
    DEFAULT_QUALITY_UNIT_PRICE,
    DEFAULT_UNIT_PRICE_PER_M3,
    DEFAULT_USABLE_SPACE_PCT,
    consumption_table,
    flood_risk_table,
    water_quality_table,
)
from .seasonal_rain import SEASONS, normal_rain_mm, season_dates, seasonal_rain_mm

TABLE = "building_population"
PUBLISH_SRID = 4326
VIEW = f"{TABLE}_{PUBLISH_SRID}"

# Column added to building_population -> its SQL type. Kept in one place: the ALTER
# statements, the UPDATE and the summary route all read it.
COLUMNS: dict[str, str] = {
    # Scenario 1, 15-minute gauge readings.
    "water_area_share_15min": "double precision",
    "allocated_water_volume_15min_m3": "double precision",
    "water_fee_15min_mean_eur": "double precision",
    "water_fee_15min_min_eur": "double precision",
    "water_fee_15min_max_eur": "double precision",
    "tariff_mean_eur_15min": "double precision",
    "tariff_intervals_15min": "integer",
    "gauge_quality_15min": "text",
    "gauge_window_start_utc": "timestamp",
    "gauge_window_end_utc": "timestamp",
    # AOI change (Robin, 2026-11-25): why scenario 1 is missing or only partial for this
    # reach (the three gauges cover Alzette km 35.0-54.34 only). NULL when fully computed.
    "tariff_note_15min": "text",
    # Scenario 1, the same gauge series charged once on the season's mean level: what the
    # building owes for the season, the mean standing volume, and the pool it implies.
    "water_fee_season_eur": "double precision",
    "allocated_water_volume_season_m3": "double precision",
    "tariff_total_eur_season": "double precision",
    "water_volume_season_m3": "double precision",
    # Scenario 2, seasonal rain on the roofs.
    "rainwater_area_share": "double precision",
    "allocated_rainwater_volume_m3": "double precision",
    "rainwater_cost_eur": "double precision",
    "rain_mm_season": "double precision",
    "rain_volume_m3": "double precision",
    "rainwater_unit_price_eur_per_m3": "double precision",
    "rain_season": "text",
    "rain_source": "text",
    # Scenario 3, flood-risk proximity levy.
    "distance_to_river_m": "double precision",
    "flood_risk_fee_eur": "double precision",
    # Scenario 4, water-quality surcharge.
    "pollution_multiplier": "double precision",
    "water_quality_charge_eur": "double precision",
    # Scenario 5, water consumption by population.
    "water_consumption_m3": "double precision",
    "water_consumption_cost_eur": "double precision",
    # Per season and for the year (2026-12-03, user request): one run covers all four seasons
    # of the chosen year, so the card can show both and the panel only asks for the year.
    # Scenario 1 uses each season's own gauge window, scenario 2 each season's own rain,
    # scenario 5 its own number of days (the 160 l per person is a daily figure).
    "water_fee_winter_eur": "double precision",
    "water_fee_spring_eur": "double precision",
    "water_fee_summer_eur": "double precision",
    "water_fee_autumn_eur": "double precision",
    "water_fee_year_eur": "double precision",
    "rainwater_winter_eur": "double precision",
    "rainwater_spring_eur": "double precision",
    "rainwater_summer_eur": "double precision",
    "rainwater_autumn_eur": "double precision",
    "rainwater_year_eur": "double precision",
    "rain_mm_winter": "double precision",
    "rain_mm_spring": "double precision",
    "rain_mm_summer": "double precision",
    "rain_mm_autumn": "double precision",
    "water_consumption_winter_eur": "double precision",
    "water_consumption_spring_eur": "double precision",
    "water_consumption_summer_eur": "double precision",
    "water_consumption_autumn_eur": "double precision",
    "water_consumption_year_eur": "double precision",
    # Scenarios 3 and 4 are yearly figures in their source modules (a yearly levy, a yearly
    # charge per m²), so they have no season of their own: 2026-12-03 (user request) the year
    # figure is apportioned over the four seasons by their length in days, and these columns
    # hold the shares (whole cents, largest remainder last, so they add up to the year).
    "flood_risk_winter_eur": "double precision",
    "flood_risk_spring_eur": "double precision",
    "flood_risk_summer_eur": "double precision",
    "flood_risk_autumn_eur": "double precision",
    "water_quality_winter_eur": "double precision",
    "water_quality_spring_eur": "double precision",
    "water_quality_summer_eur": "double precision",
    "water_quality_autumn_eur": "double precision",
    # All five scenarios summed for one season (3 and 4 by their day share) and for the year.
    "water_fees_total_winter_eur": "double precision",
    "water_fees_total_spring_eur": "double precision",
    "water_fees_total_summer_eur": "double precision",
    "water_fees_total_autumn_eur": "double precision",
    # The five scenarios summed on this building for the year (2026-12-02, user request): the
    # one number the map layer and the 3D buildings are coloured by (map_style.py).
    "water_fees_total_eur": "double precision",
    # The year all the figures above belong to (2026-12-03, user request: the panel asks for
    # the year only), so the card can say it without parsing a date.
    "water_fees_year": "integer",
}
# Stamped by the UPDATE itself, not carried by the staging table.
COMPUTED_COLUMN = "water_fees_computed_utc"

# Row identity for the UPDATE. ctid is used first: a scope can hold the same gml_id twice
# (the 14,684-row km 35-50 scope has one duplicate), and a fee must land on one row.
BUILDING_ID_COLUMNS = ("row_id", "gml_id", "buildingid", "localid")


def resolve_scope(conn: sa.Connection, reach_id: str | None, variant_key: str | None) -> tuple[str, str]:
    """The scope the columns are written for.

    The newest computed scope by default: that is what the map panel summarises.
    """
    if reach_id and variant_key:
        return reach_id, variant_key
    row = conn.execute(
        sa.text(
            f'SELECT reach_id, variant_key FROM "{TABLE}" '
            "WHERE reach_id IS NOT NULL ORDER BY computed_utc DESC NULLS LAST LIMIT 1"
        )
    ).one_or_none()
    if row is None:
        raise RuntimeError(f'"{TABLE}" is empty: run the population model first (Water-fee model panel).')
    return str(row[0]), str(row[1])


# ============================================================
# AOI change (Robin, 2026-11-25)
# ============================================================
# Before: the buildings already followed the selected reach (resolve_scope), but the river
# markers were always Alzette km 35-50. So for another reach, scenario 1 charged the whole
# km 35-50 river volume to that reach's buildings, and scenario 3 measured distances to a
# river that might not be in the reach at all (every building 0 EUR, which reads as
# "no flood risk" when it really means "not computed").
#
# Now the markers are the reach's own:
#   * scenario 3 uses all markers of the reach (it only needs the river line);
#   * scenario 1 uses the part of the reach the gauges cover. Outside it there is no stage to
#     multiply, so the columns are left NULL with the reason in tariff_note_15min - shown
#     as "not computed", never as 0 EUR. Partly covered: computed for the covered km only,
#     and the note says which km are missing.
# Scenarios 2, 4 and 5 depend on the buildings only, so they are unchanged.

# Lower bound: your original KM_START (Pfaffenthal at km 35.04 covers down to it).
# Upper bound: the Livange gauge, the most upstream of the three.
GAUGE_COVERAGE_KM = (KM_START, max(gauge.km for gauge in GAUGES))


def reach_extent(conn: sa.Connection, reach_id: str) -> tuple[str, float, float]:
    """(river, km_start, km_end) of a reach, from the AOI module's reach cache.

    Falls back to your original Alzette km 35-50 when the AOI module is not installed or
    does not know the reach (e.g. an old scope written before the AOI module existed).
    """
    try:
        from eddie_aoi.store import read_cached  # pylint: disable=import-outside-toplevel
    except ImportError:
        return RIVER_NAME, KM_START, KM_END
    cached = read_cached(conn, reach_id)
    if cached is None:
        return RIVER_NAME, KM_START, KM_END
    return cached.river, float(cached.km_start), float(cached.km_end)


def gauge_covered_part(river: str, km_start: float, km_end: float) -> tuple[tuple[float, float] | None, str | None]:
    """The km range of the reach the gauges cover, and a note on what is missing.

    Returns ((start, end), None) when fully covered, ((start, end), note) when partly
    covered, and (None, note) when not covered at all.
    """
    low, high = GAUGE_COVERAGE_KM
    if river != RIVER_NAME:
        return None, f"not computed: the gauges are on the {RIVER_NAME}, this reach is on the {river}"
    start, end = max(km_start, low), min(km_end, high)
    if start >= end:
        return None, (f"not computed: reach km {km_start:g}-{km_end:g} is outside the gauge coverage "
                      f"(km {low:g}-{high:g})")
    missing = [f"km {a:g}-{b:g}" for a, b in ((km_start, start), (end, km_end)) if a < b]
    if missing:
        return (start, end), ("partial: river volume only for km " f"{start:g}-{end:g}; "
                              + ", ".join(missing) + " not covered by the gauges")
    return (start, end), None


def not_computed_fee_table(buildings: gpd.GeoDataFrame, note: str) -> pd.DataFrame:
    """Scenario 1 columns for a reach the gauges do not cover: all NULL, with the reason.

    Same columns and building_id as gauge_timeseries.fee_table. The NULLs are typed
    (float NaN, NaT) so the staging table in write_columns gets the right SQL types.
    """
    id_column = next(name for name in BUILDING_ID_COLUMNS if name in buildings.columns)
    count = len(buildings)
    table = pd.DataFrame({"building_id": buildings[id_column].to_numpy()})
    for name in ("water_area_share_15min", "allocated_water_volume_15min_m3", "water_fee_15min_mean_eur",
                 "water_fee_15min_min_eur", "water_fee_15min_max_eur", "tariff_mean_eur_15min",
                 "tariff_intervals_15min", "water_fee_season_eur", "allocated_water_volume_season_m3",
                 "tariff_total_eur_season", "water_volume_season_m3"):
        table[name] = np.full(count, np.nan)
    table["gauge_quality_15min"] = "not computed"
    table["gauge_window_start_utc"] = pd.NaT
    table["gauge_window_end_utc"] = pd.NaT
    table["tariff_note_15min"] = note
    return table


def read_buildings(conn: sa.Connection, reach_id: str, variant_key: str) -> gpd.GeoDataFrame:
    """The rows of one scope, with the columns both models need."""
    return gpd.read_postgis(
        sa.text(f'SELECT ctid::text AS row_id, * FROM "{TABLE}" WHERE reach_id = :reach AND variant_key = :variant'),
        conn,
        geom_col="geometry",
        params={"reach": reach_id, "variant": variant_key},
    )


def _id_column(buildings) -> str:
    """The row key to match the staging table on: the first complete, unique id."""
    for name in BUILDING_ID_COLUMNS:
        if name not in buildings.columns:
            continue
        values = buildings[name]
        if values.isna().any() or values.duplicated().any():
            continue
        return name
    raise KeyError(f"No unique, complete id column among {BUILDING_ID_COLUMNS} in the result rows.")


def recreate_view(conn: sa.Connection, variant_key: str) -> None:
    """Rebuild <table>_4326 with the table's current columns.

    ``eddie_base_data.publish.write_derived`` creates this view when it writes results;
    ``publish_view`` only registers it in GeoServer. Adding columns therefore needs the
    view rebuilt here, or the new columns never reach the map.

    AOI change (Robin, 2026-11-25): the view used to be rebuilt WITHOUT a filter, so the
    map drew building_population of every reach ever computed at once (e.g. km 35-50
    buildings while km 43-46 was selected). The view write_derived creates shows only the
    CURRENT reach; this keeps that filter, using the same helper. variant_key is the
    scope just written (the building_population binding, watersheds since 2026-12-02).
    """
    # pylint: disable=import-outside-toplevel
    from eddie_base_data.publish import current_scope_filter
    from eddie_base_data.publish import recreate_view as rebuild

    rebuild(conn, TABLE, current_scope_filter(conn, variant_key))


def _match(on: str) -> str:
    """The UPDATE join condition for the chosen row key; ctid needs a cast from text."""
    if on == "row_id":
        return 'b.ctid = s."row_id"::tid'
    return f'b."{on}" = s."{on}"'


def write_columns(engine: sa.Engine, values: pd.DataFrame, id_column: str, reach_id: str, variant_key: str) -> None:
    """Add the columns if needed, then set them on the scope's rows, atomically."""
    columns = [name for name in COLUMNS if name in values.columns]
    staged = values[["building_id", *columns]].rename(columns={"building_id": id_column})
    assignments = ", ".join(f'"{name}" = s."{name}"' for name in columns)
    with transactional(engine).begin() as conn:
        existing = {column["name"] for column in sa.inspect(conn).get_columns(TABLE)}
        for name in columns:
            if name not in existing:
                conn.execute(sa.text(f'ALTER TABLE "{TABLE}" ADD COLUMN "{name}" {COLUMNS[name]}'))
        if COMPUTED_COLUMN not in existing:
            conn.execute(sa.text(f'ALTER TABLE "{TABLE}" ADD COLUMN "{COMPUTED_COLUMN}" timestamp with time zone'))
        conn.execute(sa.text('DROP TABLE IF EXISTS "_water_fees_stage"'))
        staged.to_sql("_water_fees_stage", conn, if_exists="replace", index=False)
        result = conn.execute(
            sa.text(
                f'UPDATE "{TABLE}" AS b SET {assignments}, "{COMPUTED_COLUMN}" = now() '
                'FROM "_water_fees_stage" AS s '
                f'WHERE {_match(on=id_column)} AND b.reach_id = :reach AND b.variant_key = :variant'
            ),
            {"reach": reach_id, "variant": variant_key},
        )
        conn.execute(sa.text('DROP TABLE "_water_fees_stage"'))
        if result.rowcount != len(staged):
            raise RuntimeError(
                f"Updated {result.rowcount} rows for {reach_id}/{variant_key}, expected {len(staged)}."
            )
        recreate_view(conn, variant_key)  # AOI change: keeps the current-reach filter


def season_rain(season: str, season_year: int, use_normals: bool) -> tuple[float, str]:
    """The season's rain in mm and where it came from, falling back to the normals."""
    key = season.strip().lower()
    if key not in SEASONS:
        raise ValueError(f"unknown season {season!r}: use one of {', '.join(SEASONS)}")
    if use_normals:
        return normal_rain_mm(key), "normals 1991-2020, Findel"
    try:
        answer = seasonal_rain_mm(season_year, key)
    except (OSError, ValueError) as error:
        return normal_rain_mm(key), f"normals 1991-2020 (archive unavailable: {error})"
    return answer["rain_mm"], (
        f"reanalysis {answer['start']} to {answer['end']} "
        f"({answer['missing_days']} day(s) without data)"
    )


@app.task(name="eddie_water_fees.tasks.compute_water_fees")
def compute_water_fees(
    percentage: float = 0.07,  # 2026-12-03 (user request): the extra share defaults to 7 %
    unit_price: float = 7.0,
    gauge_start: str | None = None,
    gauge_end: str | None = None,
    readings_json: str | None = None,
    season: str = "summer",
    season_year: int = 2024,
    use_normals: bool = False,
    tariff_period: str = "season",
    rainwater_unit_price: float = DEFAULT_RAINWATER_UNIT_PRICE,
    distance_threshold: float = DEFAULT_DISTANCE_THRESHOLD_M,
    flood_risk_base_fee: float = DEFAULT_FLOOD_RISK_BASE_FEE,
    quality_unit_price: float = DEFAULT_QUALITY_UNIT_PRICE,
    m3_per_person: float = DEFAULT_M3_PER_PERSON,
    unit_price_per_m3: float = DEFAULT_UNIT_PRICE_PER_M3,
    usable_space_pct: float = DEFAULT_USABLE_SPACE_PCT,
    reach_id: str | None = None,
    variant_key: str | None = None,
) -> dict:
    """Add the five water-fee scenarios to one scope's buildings."""
    tariff_period = str(tariff_period).strip().lower()
    if tariff_period not in ("season", "window"):
        raise ValueError('tariff_period must be "season" (the season dates) or "window".')

    engine = setup_environment.get_database()
    with engine.connect() as conn:
        reach, variant = resolve_scope(conn, reach_id, variant_key)
        # AOI change: the reach's own river markers instead of the fixed km 35-50 (see the
        # AOI block above reach_extent). `markers` = whole reach, for scenario 3;
        # `gauge_markers` = the part the gauges cover, for scenario 1 (None if no part).
        river, reach_start, reach_end = reach_extent(conn, reach)
        markers = markers_from_postgis(conn, reach_start, reach_end, river)
        covered, tariff_note = gauge_covered_part(river, reach_start, reach_end)
        gauge_markers = None
        if covered is not None:
            try:
                gauge_markers = markers_from_postgis(conn, covered[0], covered[1], river)
            except ValueError:  # fewer than 2 markers in a sliver of coverage: nothing to measure
                tariff_note = f"not computed: too short a stretch (km {covered[0]:g}-{covered[1]:g}) inside the gauge coverage"
        buildings = read_buildings(conn, reach, variant)
    if buildings.empty:
        raise RuntimeError(f'No rows in "{TABLE}" for {reach}/{variant}.')
    id_column = _id_column(buildings)

    print(f" -> Scope {reach}/{variant}: {len(buildings)} buildings, {river} km {reach_start:g}-{reach_end:g}")
    if tariff_note:
        print(f" -> Scenario 1: {tariff_note}")

    # 2026-12-03 (user request): one run covers the whole year - scenario 1 for each season's
    # own gauge window, scenario 2 with each season's own rain, scenario 5 the model's volume
    # (it carries no clock, so the year is four seasons of it). Scenarios 3 (flood levy) and 4
    # (quality surcharge) are yearly figures: they are apportioned over the seasons by their
    # length in days. The panel therefore only asks for the year.
    year = int(season_year)
    areas, series = {}, None
    season_fees: dict[str, pd.Series] = {}
    season_report: dict[str, dict] = {}
    if gauge_markers is not None:
        water = load_water_areas(gauge_markers)
        areas = section_areas(gauge_markers, water)
        print(" -> Section areas (m²): " + ", ".join(f"{name} {area:,.0f}" for name, area in areas.items()))
        if not any(areas.values()):
            raise ValueError("No mapped river surface in any section; check OSM_GPKG.")

        if tariff_period == "season":
            windows = {}
            for name in SEASONS:
                first_day, last_day = season_dates(year, name)
                windows[name] = period(str(first_day), f"{last_day} 23:59")
        else:
            # An explicit window is not split by season: it is the year's scenario-1 figure.
            windows = {"window": period(gauge_start, gauge_end)}

        for period_name, (start_ts, end_ts) in windows.items():
            readings = load_readings(readings_json, start_ts, end_ts)
            # A local readings file holds every timestamp: keep this period's only.
            readings = {station: frame[(frame["time"] >= start_ts) & (frame["time"] <= end_ts)]
                        for station, frame in readings.items()}
            period_series = volume_series(readings, areas=areas, percentage=percentage, unit_price=unit_price)
            period_table = fee_table(buildings, period_series)
            period_tariffs = period_series["tariff_eur"].dropna()
            print(f" -> Scenario 1 {period_name}: {start_ts} to {end_ts} UTC, {len(period_series)} intervals, "
                  f"mean tariff {period_tariffs.mean():,.2f} EUR, quality "
                  f"{period_series['quality'].value_counts().to_dict()}")
            season_fees[period_name] = period_table["water_fee_season_eur"]
            season_report[period_name] = {
                "tariff_eur": float(period_table["tariff_total_eur_season"].iloc[0]),
                "river_volume_m3": float(period_table["water_volume_season_m3"].iloc[0]),
                "intervals": int(period_table["tariff_intervals_15min"].iloc[0]),
                "priced_intervals": int(period_tariffs.size),
                "quality": str(period_table["gauge_quality_15min"].iloc[0]),
                "mean_tariff_eur": float(period_tariffs.mean()),
                "min_tariff_eur": float(period_tariffs.min()),
                "max_tariff_eur": float(period_tariffs.max()),
                "start": period_series["timestamp"].min(),
                "end": period_series["timestamp"].max(),
            }
            fees = period_table  # the shares, note and windows of the period computed last
            series = period_series
        season_fees["year"] = (sum(season_fees[name] for name in SEASONS)
                               if tariff_period == "season" else season_fees["window"])
        fees["tariff_note_15min"] = tariff_note  # None when fully covered, else the "partial: ..." note
    else:
        fees = not_computed_fee_table(buildings, tariff_note)
        for name in (*SEASONS, "year"):
            season_fees[name] = pd.Series(np.nan, index=fees.index)

    # Scenario 2: the season's own rain on the roofs; the year is the four seasons together.
    rain_cost: dict[str, pd.Series] = {}
    rain_mm_by_season: dict[str, float] = {}
    rain_source = ""
    for name in SEASONS:
        season_mm, season_source = season_rain(name, year, use_normals)
        rain_mm_by_season[name] = float(season_mm)
        rain_source = season_source
        rain_cost[name] = rain_table(buildings, season_mm, unit_price=rainwater_unit_price,
                                     season=name, source=season_source)["rainwater_cost_eur"]
    rain_mm = round(sum(rain_mm_by_season.values()), 1)
    rain = rain_table(buildings, rain_mm, unit_price=rainwater_unit_price,
                      season=f"year {year}", source=rain_source)
    rain_cost["year"] = rain["rainwater_cost_eur"]

    # Scenario 5: the model's volume is the season's (it carries no clock), so the year is the
    # four seasons of it - the one figure the model gives, not multiplied by a 160 l/day guess.
    consumption = consumption_table(buildings, m3_per_person=m3_per_person,
                                    unit_price_per_m3=unit_price_per_m3,
                                    usable_space_pct=usable_space_pct)
    consumption_cost: dict[str, pd.Series] = {name: consumption["water_consumption_cost_eur"]
                                             for name in SEASONS}
    consumption_m3: dict[str, pd.Series] = {name: consumption["water_consumption_m3"]
                                           for name in SEASONS}
    consumption_cost["year"] = consumption["water_consumption_cost_eur"] * len(SEASONS)
    consumption_m3["year"] = consumption["water_consumption_m3"] * len(SEASONS)

    flood = flood_risk_table(buildings, markers=markers, distance_threshold=distance_threshold,
                             base_fee=flood_risk_base_fee)
    quality = water_quality_table(buildings, unit_price=quality_unit_price)

    values = fees.merge(flood, on="building_id", how="inner", validate="one_to_one")
    values = values.merge(quality, on="building_id", how="inner", validate="one_to_one")
    values = values.merge(rain, on="building_id", how="inner", validate="one_to_one")
    for name in SEASONS:
        values[f"water_fee_{name}_eur"] = season_fees[name].to_numpy()
        values[f"rainwater_{name}_eur"] = rain_cost[name].to_numpy()
        values[f"rain_mm_{name}"] = rain_mm_by_season[name]
        values[f"water_consumption_{name}_eur"] = consumption_cost[name].to_numpy()
    # Scenarios 3 and 4: yearly figures apportioned over the seasons by their length in days
    # (2026-12-03, user request: the card shows a fee per season for all five). Whole cents,
    # floor for winter/spring/summer and the remainder for autumn, so the shares add up to the
    # year figure exactly.
    season_names = tuple(SEASONS)  # SEASONS is seasonal_rain's dict, so its keys, ordered
    season_days = {}
    for name in season_names:
        first_day, last_day = season_dates(year, name)
        season_days[name] = (last_day - first_day).days + 1
    year_days = sum(season_days.values())

    def apportion(amount: pd.Series) -> dict[str, pd.Series]:
        cents = amount.fillna(0.0).mul(100).round().astype("int64")
        shares, left = {}, None
        for name in season_names[:-1]:
            shares[name] = cents * season_days[name] // year_days
            left = cents - shares[name] if left is None else left - shares[name]
        shares[season_names[-1]] = left if left is not None else cents
        return {name: shares[name] / 100.0 for name in season_names}

    flood_by_season = apportion(values["flood_risk_fee_eur"])
    quality_by_season = apportion(values["water_quality_charge_eur"])
    for name in SEASONS:
        values[f"flood_risk_{name}_eur"] = flood_by_season[name].to_numpy()
        values[f"water_quality_{name}_eur"] = quality_by_season[name].to_numpy()

    values["water_fees_year"] = year
    values["water_fee_year_eur"] = season_fees["year"].to_numpy()
    values["rainwater_year_eur"] = rain_cost["year"].to_numpy()
    values["water_consumption_year_eur"] = consumption_cost["year"].to_numpy()
    if len(values) != len(buildings):
        raise RuntimeError(f"Matched {len(values)} of {len(buildings)} buildings; refusing to write a partial result.")

    # The old column names keep their old meaning where another module reads them, now for the
    # year: the card and the map read the per-season columns above.
    values["water_fee_season_eur"] = values["water_fee_year_eur"]
    values["rainwater_cost_eur"] = values["rainwater_year_eur"]
    values["water_consumption_cost_eur"] = values["water_consumption_year_eur"]
    values["water_consumption_m3"] = consumption_m3["year"].to_numpy()
    season_fee_columns = [f"water_fee_{name}_eur" for name in SEASONS]
    values["water_fee_15min_mean_eur"] = values[season_fee_columns].mean(axis=1)
    values["water_fee_15min_min_eur"] = values[season_fee_columns].min(axis=1)
    values["water_fee_15min_max_eur"] = values[season_fee_columns].max(axis=1)
    if season_report:
        reports = list(season_report.values())
        qualities = [report["quality"] for report in reports]
        values["gauge_quality_15min"] = next(
            (label for label in ("missing", "carried", "interpolated") if label in qualities),
            "observed")
        values["water_volume_season_m3"] = sum(report["river_volume_m3"] for report in reports) / len(reports)
        values["tariff_total_eur_season"] = sum(report["tariff_eur"] for report in reports)
        values["tariff_mean_eur_15min"] = sum(report["mean_tariff_eur"] for report in reports) / len(reports)
        values["tariff_intervals_15min"] = sum(report["intervals"] for report in reports)
        values["gauge_window_start_utc"] = min(report["start"] for report in reports)
        values["gauge_window_end_utc"] = max(report["end"] for report in reports)

    # Totals: all five scenarios for each season (3 and 4 by their day share of the year), and
    # the four seasons for the year - the number the map colours the buildings by.
    for name in SEASONS:
        values[f"water_fees_total_{name}_eur"] = (
            values[f"water_fee_{name}_eur"].fillna(0.0)
            + values[f"rainwater_{name}_eur"].fillna(0.0)
            + values[f"water_consumption_{name}_eur"].fillna(0.0)
            + values[f"flood_risk_{name}_eur"].fillna(0.0)
            + values[f"water_quality_{name}_eur"].fillna(0.0)).round(2)
    # Money keeps its cent (2026-12-03): the card adds the four season figures up on screen, so
    # they have to be whole cents, and the year total is the sum of those rounded figures.
    for column in [name for name in COLUMNS if name.endswith("_eur")]:
        if column in values:
            values[column] = values[column].round(2)
    values["water_fees_total_eur"] = values[
        [f"water_fees_total_{name}_eur" for name in SEASONS]].sum(axis=1).round(2)

    write_columns(engine, values, id_column, reach, variant)
    layer = publish_view(engine, TABLE)

    # Colour the map layer by the fee of each building (2026-12-02, user request). The layer is
    # a flat WMS raster under the 3D buildings, so it shows nothing unless it has a style of
    # its own; the run that wrote the values also chooses its class breaks.
    try:
        map_style = apply_fee_map_style(engine)
    except Exception as error:  # pylint: disable=broad-except  # the values are written already
        map_style = {"status": "error", "detail": str(error)}
    print(f" -> Map layer style: {map_style}")

    # AOI change: season_report is empty when scenario 1 was not computed for this reach; the
    # scenario-1 numbers in the result are then None (not 0) and the note says why.
    fee_buildings = int((values["water_area_share_15min"] > 0).sum())
    tariff_year = float(values["tariff_total_eur_season"].iloc[0]) if season_report else None
    if tariff_year is not None:
        print(f" -> Scenario 1 year tariff {tariff_year:,.2f} EUR shared by {fee_buildings} "
              f"non-residential buildings ("
              + ", ".join(f"{name} {report['tariff_eur']:,.2f}" for name, report in season_report.items())
              + " EUR per season)")
    print(f" -> {rain_mm} mm of rain in {year} ("
          + ", ".join(f"{name} {mm:g}" for name, mm in rain_mm_by_season.items())
          + f" mm) -> {values['rain_volume_m3'].iloc[0]:,.0f} m³, "
          f"{values['rainwater_cost_eur'].sum():,.2f} EUR at {rainwater_unit_price}/m³")
    in_zone = int((values["flood_risk_fee_eur"] > 0).sum())
    print(f" -> Flood-risk levy: {in_zone} buildings within {distance_threshold:g} m, "
          f"{values['flood_risk_fee_eur'].sum():,.2f} EUR at {flood_risk_base_fee:g} EUR")
    bands = values["pollution_multiplier"].value_counts().sort_index()
    print(f" -> Water-quality surcharge: {values['water_quality_charge_eur'].sum():,.2f} EUR "
          f"at {quality_unit_price}/m² per multiplier unit "
          f"({', '.join(f'{band:g}: {count} buildings' for band, count in bands.items())})")
    print(f" -> Water consumption: {values['water_consumption_m3'].sum():,.0f} m³ a year, "
          f"{values['water_consumption_cost_eur'].sum():,.2f} EUR at {unit_price_per_m3}/m\u00b3 "
          f"(" + ", ".join(f"{name} {values[f'water_consumption_{name}_eur'].sum():,.2f}"
                             for name in SEASONS) + " EUR per season)")
    print(f" -> Year total, all five scenarios: {values['water_fees_total_eur'].sum():,.2f} EUR")
    year_totals = {
        "river_tariff": round(float(values["water_fee_year_eur"].sum()), 2),
        "seasonal_rain": round(float(values["rainwater_year_eur"].sum()), 2),
        "flood_risk": round(float(values["flood_risk_fee_eur"].sum()), 2),
        "water_quality": round(float(values["water_quality_charge_eur"].sum()), 2),
        "consumption": round(float(values["water_consumption_year_eur"].sum()), 2),
    }
    season_totals = {
        name: round(float(values[f"water_fees_total_{name}_eur"].sum()), 2) for name in SEASONS
    }
    return {
        "table": TABLE,
        "layer": layer,
        "reach_id": reach,
        "variant_key": variant,
        "year": year,
        "season_days": season_days,
        # Scenarios 3 and 4 have no seasonal term in their sources: their per-season figures are
        # the year apportioned by days, and the card says so.
        "apportioned_scenarios": ["flood_risk", "water_quality"],
        "buildings": int(len(values)),
        # AOI change: the reach and what scenario 1 could cover of it.
        "reach_km": [reach_start, reach_end],
        "tariff_note": tariff_note,
        # 2026-12-03 (user request): every season of the year, plus the year figures below.
        "seasons": {name: {key: (str(value) if hasattr(value, "isoformat") else value)
                           for key, value in report.items()}
                    for name, report in season_report.items()},
        "season_totals_eur": season_totals,
        "year_totals_eur": year_totals,
        "intervals": int(values["tariff_intervals_15min"].iloc[0]) if season_report else None,
        "priced_intervals": (sum(report["priced_intervals"] for report in season_report.values())
                             if season_report else None),
        "gauge_quality": str(values["gauge_quality_15min"].iloc[0]),
        "gauge_window_start_utc": str(values["gauge_window_start_utc"].iloc[0]),
        "gauge_window_end_utc": str(values["gauge_window_end_utc"].iloc[0]),
        "section_areas_m2": {name: round(float(area), 1) for name, area in areas.items()},
        "tariff_period": tariff_period,
        "tariff_total_eur_year": round(tariff_year, 2) if tariff_year is not None else None,
        "tariff_total_eur_season": round(tariff_year, 2) if tariff_year is not None else None,
        "water_volume_season_m3": (round(float(values["water_volume_season_m3"].iloc[0]), 1)
                                   if season_report else None),
        "mean_tariff_eur": (round(sum(report["mean_tariff_eur"] for report in season_report.values())
                                  / len(season_report), 2) if season_report else None),
        "min_tariff_eur": (round(min(report["min_tariff_eur"] for report in season_report.values()), 2)
                           if season_report else None),
        "max_tariff_eur": (round(max(report["max_tariff_eur"] for report in season_report.values()), 2)
                           if season_report else None),
        "fee_buildings": fee_buildings,
        "rain_mm": float(rain_mm),
        "rain_mm_by_season": rain_mm_by_season,
        "rain_source": rain_source,
        "rain_volume_m3": round(float(values["rain_volume_m3"].iloc[0]), 1),
        "rainwater_cost_eur": year_totals["seasonal_rain"],
        "flood_risk_buildings": in_zone,
        "flood_risk_fee_eur": year_totals["flood_risk"],
        "water_quality_charge_eur": year_totals["water_quality"],
        "water_consumption_m3": round(float(values["water_consumption_m3"].sum()), 1),
        "water_consumption_cost_eur": year_totals["consumption"],
        "all_scenarios_eur": round(float(values["water_fees_total_eur"].sum()), 2),
        # AOI change: True when scenario 1 is missing or partial, i.e. the total above
        # leaves out (some of) the river tariff. tariff_note says which.
        "all_scenarios_partial": tariff_note is not None,
    }
