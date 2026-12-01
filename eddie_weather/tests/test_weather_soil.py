"""Soil moisture: water in the top metre of soil, from the three ERA5-Land layers."""

import datetime as dt
import urllib.parse

import numpy as np
import pandas as pd
import pytest
import sqlalchemy as sa
from eddie_weather import db, pipeline, sources
from weather_fakes import TODAY, FakeOpenMeteo, nested_catchments, soil_mm_at


@pytest.fixture
def conn():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        db.ensure_tables(connection)
        yield connection


@pytest.fixture
def places(conn):
    return pipeline.setup_places(conn, nested_catchments())


def _query(url):
    return {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(url).query).items()}


def test_the_three_layers_make_the_water_of_the_top_metre_in_mm():
    fake = FakeOpenMeteo()
    frames = sources.archive_hourly([(49.6, 6.1)], dt.date(2025, 1, 15), dt.date(2025, 1, 15),
                                    variables=("soil_moisture",), fetch=fake, today=TODAY)
    soil = frames["soil_moisture"][0]
    assert len(soil) == 24
    # Instant values keep their time label (no shift, unlike the rain).
    assert soil.index[0] == pd.Timestamp("2025-01-15 00:00", tz="UTC")
    assert np.allclose(soil.to_numpy(), soil_mm_at(soil.index))
    # About 300 mm: a third of the top metre is water, as on the twin's test of 28 November.
    assert 250 < soil.mean() < 350
    asked = _query(fake.calls[0])
    assert asked["models"] == "era5_land"
    assert asked["hourly"].split(",") == ["soil_moisture_0_to_7cm", "soil_moisture_7_to_28cm",
                                          "soil_moisture_28_to_100cm"]


def test_soil_moisture_rides_on_the_temperature_requests_at_no_extra_cost():
    fake = FakeOpenMeteo()
    budget = sources.CallBudget()
    sources.archive_hourly([(49.6, 6.1), (49.7, 6.2)], dt.date(2025, 3, 1), dt.date(2025, 3, 31),
                           fetch=fake, budget=budget, today=TODAY)
    models = [_query(u)["models"] for u in fake.calls]
    assert sorted(models) == ["era5", "era5_land"], "still one request per model"
    land = _query(fake.calls[models.index("era5_land")])
    assert land["hourly"].split(",") == ["temperature_2m", "soil_moisture_0_to_7cm", "soil_moisture_7_to_28cm",
                                         "soil_moisture_28_to_100cm"]
    alone = sources.CallBudget.cost(2, 31, 1)
    assert budget.spent[models.index("era5_land")][1] == pytest.approx(alone), "4 variables cost what 1 does"


def test_a_missing_layer_makes_the_value_missing_not_smaller():
    def fetch(url, timeout):
        answer = FakeOpenMeteo()(url, timeout)
        answer["hourly"]["soil_moisture_28_to_100cm"][3] = None
        return answer

    frames = sources.archive_hourly([(49.6, 6.1)], dt.date(2025, 1, 15), dt.date(2025, 1, 15),
                                    variables=("soil_moisture",), fetch=fetch, today=TODAY)
    soil = frames["soil_moisture"][0]
    assert np.isnan(soil.iloc[3]) and soil.drop(soil.index[3]).notna().all()


def test_soil_moisture_is_stored_rolled_up_and_labelled_era5_land(conn, places):
    pipeline.fetch_archive(conn, places, dt.date(2024, 7, 1), dt.date(2024, 7, 3), fetch=FakeOpenMeteo(), today=TODAY)
    hours = db.read_values(conn, places.names, "soil_moisture", "hour")
    assert len(hours) == 72 * len(places.names)
    assert set(hours["quality"]) == {db.FINAL} and set(hours["unit"]) == {"mm"}
    days = db.read_values(conn, [places.names[0]], "soil_moisture", "day")
    local = hours[hours["place_id"] == places.names[0]].set_index("time_utc")["value"]
    day = days[days["time_utc"] == pd.Timestamp("2024-07-01 22:00", tz="UTC")].iloc[0]
    one_day = local[(local.index >= "2024-07-01 22:00") & (local.index < "2024-07-02 22:00")]
    assert day["value"] == pytest.approx(one_day.mean()), "a state is averaged, not summed"
    # The month is not complete, so it is provisional, but its source is still ERA5-Land only.
    month = db.read_values(conn, [places.names[0]], "soil_moisture", "month").iloc[0]
    assert month["quality"] == db.PROVISIONAL and month["source"] == "ERA5-Land (Open-Meteo archive)"


def test_the_forecast_never_asks_for_soil_moisture(conn, places):
    fake = FakeOpenMeteo()
    pipeline.update_forecast(conn, places, fetch=fake)
    assert all("soil" not in u for u in fake.calls)
    assert db.read_values(conn, places.names, "soil_moisture", "hour").empty


def test_years_fetched_by_the_backfill_need_no_soil_filling(conn, places):
    jan = dt.date(2026, 1, 12)
    pipeline.backfill(conn, places, first_year=2026, fetch=FakeOpenMeteo(), today=jan)
    assert db.done_chunks(conn, pipeline.SOIL_JOB) == {"2026"}
    fake = FakeOpenMeteo()
    report = pipeline.fill_soil(conn, places, fetch=fake, today=jan)
    assert report["done"] == [] and fake.calls == []


def test_years_fetched_before_soil_moisture_existed_are_filled_newest_first(conn, places):
    today = dt.date(2026, 1, 20)
    for year in ("2023", "2025", "2024"):  # done by the archive before this version
        db.mark_job(conn, pipeline.BACKFILL_JOB, year, "done")
    fake = FakeOpenMeteo()
    first = pipeline.fill_soil(conn, places, fetch=fake, today=today)
    assert first["done"] == [2025] and first["waiting"] == 2 and first["stopped"] == "chunk limit"
    assert {_query(u)["models"] for u in fake.calls} == {"era5_land"}, "only ERA5-Land, no rain asked again"
    assert all("temperature" not in _query(u)["hourly"] for u in fake.calls)
    assert len(fake.calls) == 12, "a year, month by month"
    soil = db.read_values(conn, places.names, "soil_moisture", "hour")
    assert soil["time_utc"].min() == pd.Timestamp("2025-01-01", tz="UTC")
    rest = pipeline.fill_soil(conn, places, fetch=fake, today=today, max_chunks=None)
    assert rest["done"] == [2024, 2023] and rest["waiting"] == 0
    assert db.done_chunks(conn, pipeline.SOIL_JOB) == {"2023", "2024", "2025"}
    assert db.read_values(conn, places.names, "rain", "hour").empty, "the rain is not touched"


def test_soil_filling_stops_cleanly_when_the_budget_is_spent(conn, places):
    db.mark_job(conn, pipeline.BACKFILL_JOB, "2024", "done")
    report = pipeline.fill_soil(conn, places, fetch=FakeOpenMeteo(), budget=sources.CallBudget(per_day=1.0),
                                today=TODAY)
    assert report["stopped"] == "budget" and report["done"] == []
    assert "2024" not in db.done_chunks(conn, pipeline.SOIL_JOB), "tried again on the next run"
