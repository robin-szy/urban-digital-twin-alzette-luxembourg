"""The climate around 2050 (2026-12-03): the climate service's answer, its sums, the changes."""

import datetime as dt
import urllib.parse

import numpy as np
import pandas as pd
import pytest
import sqlalchemy as sa

from eddie_weather import climate, db, pipeline, sources
from weather_fakes import nested_catchments


class FakeClimate:
    """The climate API: every model's rain is 2 mm a day (winter 3), 10 % more in winter from
    2036 and 25 mm on the 15th of each July from 2036; the temperature 10 degC + 0.04 a year."""

    def __init__(self, models=climate.MODELS, error_from=None):
        self.urls = []
        self.models = models
        self.error_from = error_from

    def __call__(self, url, timeout):
        self.urls.append(url)
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))
        start, end = dt.date.fromisoformat(query["start_date"]), dt.date.fromisoformat(query["end_date"])
        if self.error_from and start.year >= self.error_from:
            return {"error": True, "reason": "Daily API request limit exceeded"}
        days = pd.date_range(start, end, freq="D")
        daily = {"time": [d.date().isoformat() for d in days]}
        winter = np.isin(days.month, (12, 1, 2))
        for k, model in enumerate(query["models"].split(",")):
            rain = np.where(winter, 3.0, 2.0) * np.where(winter & (days.year >= 2036), 1.1, 1.0)
            rain = np.where((days.month == 7) & (days.day == 15) & (days.year >= 2036), 25.0, rain)
            daily[f"precipitation_sum_{model}"] = list(rain + 0.01 * k)
            daily[f"temperature_2m_mean_{model}"] = list(10.0 + 0.04 * (days.year - 1991) + 0.1 * k)
        return {"latitude": float(query["latitude"]), "longitude": float(query["longitude"]), "daily": daily}


def budget(per_day=8000.0):
    """A call budget on a pretend clock: waiting for the minute's limit takes no real time."""
    now = [0.0]

    def sleep(seconds):
        now[0] += seconds
    return sources.CallBudget(per_day=per_day, clock=lambda: now[0], sleep=sleep)


@pytest.fixture
def conn():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        db.ensure_tables(connection)
        pipeline.setup_places(connection, nested_catchments())
        yield connection


def test_the_requests_stay_within_the_free_api():
    parts = climate.chunks()
    assert parts[0] == (dt.date(1991, 1, 1), dt.date(1992, 12, 31)) and parts[-1][1] == dt.date(2049, 12, 31)
    assert len(parts) == 30
    costs = [climate.request_cost(*part) for part in parts]
    assert max(costs) < sources.MAX_REQUEST_COST, "one request under the per-request ceiling"
    assert 2000 < sum(costs) < 2400, "about 2,200 weighted calls, once"


def test_one_answer_with_seven_models_becomes_rows():
    answer = FakeClimate()(climate.CLIMATE_URL + "?" + urllib.parse.urlencode({
        "latitude": "49.7", "longitude": "6.1", "start_date": "2020-01-01", "end_date": "2020-01-03",
        "models": ",".join(climate.MODELS)}), 1)
    rows = climate.parse_daily(answer)
    assert len(rows) == 3 * 7 and set(rows["model"]) == set(climate.MODELS)
    one = climate.parse_daily({"daily": {"time": ["2020-01-01"], "precipitation_sum": [1.5], "temperature_2m_mean": [3.0]}},
                              models=("EC_Earth3P_HR",))
    assert one.iloc[0]["rain_mm"] == 1.5 and one.iloc[0]["model"] == "EC_Earth3P_HR"
    with pytest.raises(sources.SourceError):
        climate.parse_daily({"daily": {"time": ["2020-01-01"]}})


def test_seasons_count_december_with_the_next_winter_and_only_whole_seasons():
    days = pd.date_range("1991-01-01", "1992-12-31", freq="D")
    daily = pd.DataFrame({"date": days, "model": "m", "rain_mm": 1.0, "temp_c": 5.0})
    seasons = climate.seasonal(climate.monthly(daily))
    winters = seasons[seasons["season"] == "winter"].set_index("year")
    # Winter 1991 lacks December 1990: not whole. Winter 1992 = Dec 1991 + Jan + Feb 1992 (leap year).
    assert list(winters.index) == [1992] and winters.at[1992, "rain_mm"] == 31 + 31 + 29
    assert set(seasons[seasons["season"] == "year"]["year"]) == {1991, 1992}


def test_the_climate_is_fetched_once_and_summed_up(conn):
    fake = FakeClimate()
    report = climate.update(conn, fetch=fake, budget=budget())
    assert report["status"] == "success" and len(report["fetched"]) == 30 and report["left"] == 0
    query = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(fake.urls[0]).query))
    assert query["models"].split(",") == list(climate.MODELS) and query["daily"] == "precipitation_sum,temperature_2m_mean"
    lat, lon = float(query["latitude"]), float(query["longitude"])
    assert 49.0 < lat < 50.5 and 5.5 < lon < 6.7, "the basin's centre"
    again = climate.update(conn, fetch=fake, budget=budget())
    assert again["fetched"] == [] and len(fake.urls) == 30, "nothing fetched twice"

    answer = climate.report(conn)
    assert answer["status"] == "ready" and len(answer["models"]) == 7 and answer["baseline"] == "1991-2020"
    seasons = {s["season"]: s for s in answer["seasons"]}
    assert list(seasons) == ["winter", "spring", "summer", "autumn", "year"]
    late = {w["window"]: w for w in seasons["winter"]["windows"]}["2036-2049"]
    assert late["models"] == 7 and late["rain_change_pct"]["median"] == pytest.approx(10, abs=1)
    early = {w["window"]: w for w in seasons["winter"]["windows"]}["2021-2035"]
    assert early["rain_change_pct"]["median"] == pytest.approx(0, abs=1)
    # Warming 0.04 degC a year: centre 2042.5 against 2005.5 = +1.5 degC (seasons shift it a little).
    assert late["temp_change_c"]["median"] == pytest.approx(1.5, abs=0.1)
    summer = {w["window"]: w for w in seasons["summer"]["windows"]}["2036-2049"]
    assert summer["heavy_days_change"]["median"] == pytest.approx(1.0), "one more day of 20 mm or more"
    assert seasons["summer"]["reference"]["heavy_days"]["median"] == 0
    assert [d["decade"] for d in answer["decades"]] == ["1990s", "2000s", "2010s", "2020s", "2030s", "2040s"]
    assert "CMIP6" in answer["attribution"] and "RCP8.5" in answer["scenario"]


def test_a_spent_budget_stops_and_the_next_run_goes_on(conn):
    stopped = climate.update(conn, fetch=FakeClimate(error_from=2001), budget=budget())
    assert stopped["status"] == "stopped" and stopped["fetched"] == ["1991-1992", "1993-1994", "1995-1996",
                                                                       "1997-1998", "1999-2000"]
    assert climate.report(conn)["status"] == "partial" and climate.report(conn)["loaded"] == "5 of 30 parts"
    small = budget(per_day=100.0)
    report = climate.update(conn, fetch=FakeClimate(), budget=small)
    assert report["status"] == "stopped" and len(report["fetched"]) == 1 and "budget" in report["reason"]
    rest = climate.update(conn, fetch=FakeClimate(), budget=budget())
    assert rest["left"] == 0 and climate.report(conn)["status"] == "ready"


def test_nothing_stored_says_so(conn):
    answer = climate.report(conn)
    assert answer["status"] == "not_loaded" and answer["seasons"] == [] and answer["loaded"] == "0 of 30 parts"
