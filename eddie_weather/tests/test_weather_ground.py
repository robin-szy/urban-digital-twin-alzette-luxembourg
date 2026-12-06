"""The ground in one line (2026-12-06): soil against the usual, snow, air."""

import datetime as dt

import numpy as np
import pandas as pd
import pytest
import sqlalchemy as sa

from eddie_weather import alzette, db, ground, pipeline
from weather_fakes import nested_catchments


@pytest.fixture
def conn():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        db.ensure_tables(connection)
        pipeline.setup_places(connection, nested_catchments())
        yield connection


def _daily(conn, places, first, last, value, variable="soil_moisture", unit="mm"):
    """Day values (local days, as the roll-ups store them) for every sub-catchment."""
    days = pd.date_range(first, last, freq="D").tz_localize(ground.LOCAL).tz_convert("UTC")
    values = value(days) if callable(value) else np.full(len(days), float(value))
    frame = pd.DataFrame({p: values for p in places}, index=days)
    db.write_values(conn, frame, variable, "day", unit, db.FINAL, "test")


def _hourly(conn, places, first, last, value, variable="temperature", unit="degC"):
    hours = pd.date_range(first, last, freq="h", tz="UTC")
    db.write_values(conn, pd.DataFrame({p: np.full(len(hours), value) for p in places}, index=hours),
                    variable, "hour", unit, db.FINAL, "test")


def test_percentiles_name_five_classes():
    assert [ground.soil_class(p) for p in (5, 20, 50, 80, 95, 100)] == [
        "much drier than usual", "drier than usual", "about as usual", "wetter than usual",
        "much wetter than usual", "much wetter than usual"]


def test_wetter_than_usual_against_the_same_time_of_year(conn):
    places = [g.place_id for g in alzette.GAUGES]
    weights = {p: 1.0 for p in places}
    # 1991-2020: 300 mm in December, rising by 1 mm a year (so the percentiles are spread).
    for year in range(1991, 2021):
        _daily(conn, places, f"{year}-11-15", f"{year}-12-31", 300.0 + (year - 1991))
        _daily(conn, places, f"{year}-06-01", f"{year}-06-30", 150.0)  # summer: dry, must not count
    _daily(conn, places, "2026-11-25", "2026-12-01", 326.5)  # ERA5-Land lags: nothing after 1 Dec
    soil = ground.soil_state(conn, weights, dt.date(2026, 12, 6))
    assert soil["status"] == "ok" and soil["as_of"] == "2026-12-01" and soil["reference_years"] == 30
    assert soil["percentile"] == 90 and soil["class"] == "much wetter than usual" and soil["extreme"] is None
    dry = ground.soil_state(conn, weights, dt.date(2026, 12, 1))
    assert dry["percentile"] == 90
    _daily(conn, places, "2026-12-02", "2026-12-02", 290.0)
    lowest = ground.soil_state(conn, weights, dt.date(2026, 12, 2))
    assert lowest["class"] == "much drier than usual" and lowest["extreme"] == "driest"


def test_until_the_history_is_back_the_line_says_so(conn):
    places = [g.place_id for g in alzette.GAUGES]
    weights = {p: 1.0 for p in places}
    assert ground.soil_state(conn, weights, dt.date(2026, 12, 6))["status"] == "no_data"
    for year in range(2002, 2011):  # what the twin has after the reset: 9 reference years
        _daily(conn, places, f"{year}-11-20", f"{year}-12-20", 300.0)
    _daily(conn, places, "2026-12-01", "2026-12-06", 310.0)
    soil = ground.soil_state(conn, weights, dt.date(2026, 12, 6))
    assert soil["status"] == "not_enough_history" and soil["reference_years"] == 9
    line = ground.describe(soil, {"status": "estimate", "mm": 0.0}, {"status": "no_data"})
    assert "9 of 30" in line and "No snow." in line


def test_snow_estimate_and_air(conn):
    places = [g.place_id for g in alzette.GAUGES]
    weights = {p: 1.0 for p in places}
    # A cold, snowy week before 10 January 2026.
    _daily(conn, places, "2025-09-01", "2026-01-10", lambda d: np.where(d >= pd.Timestamp("2026-01-03", tz="UTC"), 8.0, 0.5),
           variable="rain_best")
    _daily(conn, places, "2025-09-01", "2026-01-10", lambda d: np.where(d >= pd.Timestamp("2026-01-03", tz="UTC"), -5.0, 8.0),
           variable="temperature", unit="degC")
    snow = ground.snow_state(conn, weights, dt.date(2026, 1, 10))
    assert snow["status"] == "estimate" and snow["mm"] > 40
    _hourly(conn, places, "2026-01-09 23:00", "2026-01-10 22:00", -5.0)
    air = ground.air_state(conn, weights, dt.date(2026, 1, 10))
    assert air == {"status": "ok", "mean_c": -5.0, "min_c": -5.0, "max_c": -5.0}
    line = ground.ground(conn, weights, dt.date(2026, 1, 10))["text"]
    assert "Snow on the ground" in line and "estimated" in line and "Air -5 °C" in line and "((" not in line


def test_the_line_names_how_many_reference_years_it_used():
    soil = {"status": "ok", "class": "drier than usual", "mm": 318.0, "percentile": 16, "reference": "1991-2020",
            "reference_years": 11, "as_of": "2026-12-01", "as_of_day_shown": False}
    line = ground.describe(soil, {"status": "estimate", "mm": 0.6, "source": "x"}, {"status": "no_data"})
    assert "16th percentile of the 11 years of 1991-2020 stored so far, as of 2026-12-01" in line
    assert "No snow." in line, "under 1 mm of water is no snow"
    full = ground.describe(dict(soil, reference_years=30, as_of_day_shown=True), {"status": "ok", "mm": 12.0, "source": "y"},
                           {"status": "no_data"})
    assert "16th percentile of 1991-2020)." in full and "Snow on the ground: 12 mm of water (y)." in full


def test_the_river_models_snow_is_used_once_it_runs(conn):
    weights = {"alzette-sub-3": 30.0, "alzette-sub-2": 5.0}
    times = pd.DatetimeIndex([pd.Timestamp("2026-01-09 23:00", tz="UTC")])
    db.write_values(conn, pd.DataFrame({alzette.BY_ID[3].catchment_id: [12.0]}, index=times),
                    "snow_pack", "day", "mm", db.FINAL, "test")
    snow = ground.snow_state(conn, weights, dt.date(2026, 1, 10))
    assert snow == {"status": "ok", "mm": 12.0, "source": "river model (CemaNeige, tuned on Luxembourg-Pfaffenthal)"}


def test_the_area_weights_follow_the_aoi(conn):
    assert set(ground.area_weights(conn, None)) == {g.place_id for g in alzette.GAUGES}
    db.write_area(conn, {"area_key": "k", "reach_id": "r", "variant_key": "v", "area_km2": 10.0,
                         "geojson": {"type": "Point", "coordinates": [6, 49]}},
                  [{"kind": "place", "part_id": "alzette-sub-2", "place_id": "alzette-sub-2", "share": 0.1,
                    "area_km2": 6.0, "geojson": {"type": "Point", "coordinates": [6, 49]}},
                   {"kind": "place", "part_id": "alzette-sub-3", "place_id": "alzette-sub-3", "share": 0.05,
                    "area_km2": 4.0, "geojson": {"type": "Point", "coordinates": [6, 49]}}])
    assert ground.area_weights(conn, {"mode": "aoi", "key": "k"}) == {"alzette-sub-2": 6.0, "alzette-sub-3": 4.0}


def test_the_line_says_more_or_less_than_any_stored_year_at_the_extremes():
    soil = {"status": "ok", "class": "much wetter than usual", "mm": 390.0, "percentile": 100, "extreme": "wettest",
            "reference": "1991-2020", "reference_years": 11, "as_of": "2021-07-14", "as_of_day_shown": True}
    line = ground.describe(soil, {"status": "estimate", "mm": 0.0, "source": "x"}, {"status": "no_data"})
    assert "(soil water 390 mm, more than in any of the 11 stored years of 1991-2020 at this time of year)." in line
    assert "percentile" not in line
    dry = ground.describe(dict(soil, extreme="driest", percentile=0, reference_years=30, as_of_day_shown=False),
                          {"status": "no_data"}, {"status": "no_data"})
    assert "less than in any year of 1991-2020 at this time of year, as of 2021-07-14)." in dry
