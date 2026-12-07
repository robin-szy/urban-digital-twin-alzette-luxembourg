"""The pipeline end to end on SQLite, with a stand-in for the Open-Meteo service."""

import datetime as dt
import urllib.parse

import numpy as np
import pandas as pd
import pytest
import sqlalchemy as sa
import sqlalchemy.pool  # noqa: F401
from eddie_weather import alzette, db, hydro, pipeline, sources
from weather_fakes import TODAY, FakeOpenMeteo, nested_catchments, rain_at

@pytest.fixture
def conn():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        db.ensure_tables(connection)
        yield connection


@pytest.fixture
def places(conn):
    return pipeline.setup_places(conn, nested_catchments())


def test_setup_stores_sub_and_gauge_catchments(conn, places):
    stored = db.read_places(conn)
    assert len(stored) == 12
    subs = [r for r in stored if r["kind"] == "sub_catchment"]
    assert [r["gauge_id"] for r in subs] == [1, 2, 3, 4, 5, 6]
    loaded = pipeline.load_places(conn)
    assert loaded.names == places.names and loaded.points == places.points
    assert np.allclose(loaded.weights, places.weights)
    whole = {r["gauge_id"]: r["area_km2"] for r in stored if r["kind"] == "gauge_catchment"}
    assert whole[6] == pytest.approx(sum(r["area_km2"] for r in subs), rel=1e-6)


def test_archive_hours_are_averaged_stored_and_rolled_up(conn, places):
    fake = FakeOpenMeteo()
    pipeline.fetch_archive(conn, places, dt.date(2024, 7, 1), dt.date(2024, 7, 3), fetch=fake, today=TODAY)
    hours = db.wide(db.read_values(conn, places.names, "rain", "hour"), places.names)
    # 72 hours asked; labelled by their start, so the first one is 30 June 23:00 UTC.
    assert len(hours) == 72 and hours.index[0] == pd.Timestamp("2024-06-30 23:00", tz="UTC")
    times = hours.index
    cells, which = sources.snap_to_grid(places.points, 0.25)  # rain: the ERA5 cell of each point
    expected = places.average(np.column_stack([rain_at(times, *cells[w]) for w in which]))
    assert np.allclose(hours.to_numpy(), np.round(expected, 3), atol=2e-3)
    days = db.read_values(conn, [places.names[0]], "rain", "day")
    july2 = days[days["time_utc"] == pd.Timestamp("2024-07-01 22:00", tz="UTC")].iloc[0]  # local midnight
    local = hours[places.names[0]]
    local = local[(local.index >= "2024-07-01 22:00") & (local.index < "2024-07-02 22:00")]
    assert july2["value"] == pytest.approx(local.sum()) and july2["quality"] == db.FINAL and july2["complete"]
    # The gauge catchment gets days too, from the sub-catchments above it.
    gauge3 = db.read_values(conn, [alzette.BY_ID[3].catchment_id], "rain", "day")
    assert len(gauge3) >= 2


def test_forecast_is_provisional_and_never_overwrites_final(conn, places):
    pipeline.fetch_archive(conn, places, dt.date(2026, 11, 10), dt.date(2026, 11, 15), fetch=FakeOpenMeteo(), today=TODAY)
    final_before = db.read_values(conn, places.names, "rain", "hour", quality=db.FINAL)
    fake = FakeOpenMeteo(forecast_bias=3.0)  # the forecast says three times more rain
    pipeline.update_forecast(conn, places, fetch=fake, now=pd.Timestamp("2026-11-20 10:00", tz="UTC"))
    final_after = db.read_values(conn, places.names, "rain", "hour", quality=db.FINAL)
    pd.testing.assert_frame_equal(final_before.drop(columns="complete"), final_after.drop(columns="complete"))
    provisional = db.read_values(conn, places.names, "rain", "hour", quality=db.PROVISIONAL)
    assert provisional["time_utc"].min() > final_after["time_utc"].max()
    assert provisional["time_utc"].max() >= pd.Timestamp("2026-11-26", tz="UTC")
    quarter = db.read_values(conn, places.names, "rain", "15min")
    assert len(quarter) > 0 and (quarter["quality"] == db.PROVISIONAL).all()
    # A day half final, half provisional is provisional.
    days = db.read_values(conn, [places.names[0]], "rain", "day")
    nov16 = days[days["time_utc"] == pd.Timestamp("2026-11-15 23:00", tz="UTC")].iloc[0]
    assert nov16["quality"] == db.PROVISIONAL


def test_final_values_replace_provisional_ones_when_the_archive_arrives(conn, places):
    pipeline.update_forecast(conn, places, fetch=FakeOpenMeteo(forecast_bias=3.0),
                             now=pd.Timestamp("2026-11-20 10:00", tz="UTC"))
    hour = pd.Timestamp("2026-11-14 12:00", tz="UTC")
    before = db.read_values(conn, [places.names[0]], "rain", "hour", hour, hour + pd.Timedelta(hours=1))
    assert before["quality"].iloc[0] == db.PROVISIONAL
    later = dt.date(2026, 11, 22)  # the archive now reaches 17 November
    report = pipeline.catch_up(conn, places, fetch=FakeOpenMeteo(), today=later, max_days=10)
    assert report["to"] == "2026-11-17"
    after = db.read_values(conn, [places.names[0]], "rain", "hour", hour, hour + pd.Timedelta(hours=1))
    assert after["quality"].iloc[0] == db.FINAL
    # The final value is ERA5's (each point takes its ERA5 cell), not the forecast's.
    cells, which = sources.snap_to_grid(places.points, 0.25)
    era5 = places.average(np.column_stack([rain_at(pd.DatetimeIndex([hour]), *cells[w]) for w in which]))[0, 0]
    assert after["value"].iloc[0] == pytest.approx(era5, abs=2e-3)
    assert after["value"].iloc[0] != pytest.approx(before["value"].iloc[0], abs=1e-3)
    days = db.read_values(conn, [places.names[0]], "rain", "day", "2026-11-13", "2026-11-16")
    assert (days["quality"] == db.FINAL).all()


def test_old_quarter_hours_are_dropped(conn, places):
    fake = FakeOpenMeteo()
    pipeline.update_forecast(conn, places, fetch=fake, now=pd.Timestamp("2026-11-20 10:00", tz="UTC"))
    quarter = db.read_values(conn, places.names, "rain", "15min")
    assert quarter["time_utc"].min() >= pd.Timestamp("2026-11-13 10:00", tz="UTC")


def test_catch_up_starts_from_the_last_final_hour(conn, places):
    fake = FakeOpenMeteo()
    pipeline.fetch_archive(conn, places, dt.date(2026, 11, 1), dt.date(2026, 11, 10), fetch=fake, today=TODAY)
    fake.calls.clear()
    report = pipeline.catch_up(conn, places, fetch=fake, today=TODAY)
    assert report["from"] == "2026-11-10" and report["to"] == "2026-11-15"
    assert len(fake.calls) == 2  # one month: ERA5 for the rain, ERA5-Land for the temperature
    assert pipeline.catch_up(conn, places, fetch=fake, today=TODAY)["from"] == "2026-11-15"


def test_backfill_resumes_and_stops_when_the_budget_is_spent(conn, places):
    fake = FakeOpenMeteo()
    jan = dt.date(2026, 1, 12)  # 2026 has seven days in the archive
    report = pipeline.backfill(conn, places, first_year=2026, fetch=fake, today=jan)
    assert report["done"] == [2026]
    assert db.done_chunks(conn, pipeline.BACKFILL_JOB) == {"2026"}
    again = pipeline.backfill(conn, places, first_year=2026, fetch=fake, today=jan)
    assert again["done"] == [] and len(fake.calls) == 2  # the first run's two requests only
    broke = sources.CallBudget(per_day=1.0)
    stopped = pipeline.backfill(conn, places, first_year=2025, fetch=fake, budget=broke, today=jan)
    assert stopped["stopped"] == "budget" and stopped["done"] == []
    assert "2025" not in db.done_chunks(conn, pipeline.BACKFILL_JOB)


def test_the_order_of_the_backfill_years():
    assert pipeline._years_in_order(1999, 2004) == [2002, 2003, 2004, 2001, 2000, 1999]
    assert pipeline._years_in_order(2010, 2012) == [2010, 2011, 2012]


def test_call_budget_waits_per_minute_and_refuses_past_the_day():
    clock = {"t": 0.0}
    waits = []
    budget = sources.CallBudget(per_minute=10, per_hour=1000, per_day=25, clock=lambda: clock["t"],
                                sleep=lambda s: (waits.append(s), clock.__setitem__("t", clock["t"] + s)))
    assert budget.take(8) and budget.take(8)  # the second waits for the minute to pass
    assert waits and waits[0] >= 1
    assert budget.take(8)
    assert not budget.take(8)  # 32 > 25 a day
    assert sources.CallBudget.cost(30, 365, 2) == pytest.approx(30 * 365 / 14)
    assert sources.CallBudget.cost(30, 3, 2) == 30


def test_flow_runs_final_then_provisional_and_keeps_the_final_state(conn, places):
    pipeline.fetch_archive(conn, places, dt.date(2026, 9, 1), dt.date(2026, 11, 15), fetch=FakeOpenMeteo(), today=TODAY)
    pipeline.update_forecast(conn, places, fetch=FakeOpenMeteo(), now=pd.Timestamp("2026-11-20 10:00", tz="UTC"))
    params = {"x1": 350.0, "x2": -0.5, "x3": 90.0, "x4": 1.7}
    db.save_model(conn, 2, params, {"calibration": {}, "validation": {}})
    start = hydro.GR4JState.initial(tuple(params.values()))
    db.save_state(conn, 2, start.to_dict(), dt.date(2026, 9, 1))
    report = pipeline.update_flow(conn, places, [2], today=TODAY)[2]
    # The archive's hours of 15 November (UTC) are exactly the model day 15 November (UTC+1).
    assert report["final_days"] == (dt.date(2026, 11, 15) - dt.date(2026, 9, 2)).days + 1
    assert report["provisional_days"] >= 5
    model = db.read_models(conn)[2]
    assert model["state_day"] == dt.date(2026, 11, 15)
    flow = db.read_values(conn, [alzette.BY_ID[2].catchment_id], "flow", "day")
    assert (flow["value"] >= 0).all() and set(flow["quality"]) == {db.FINAL, db.PROVISIONAL}
    # Running again changes nothing final and starts from the saved state.
    again = pipeline.update_flow(conn, places, [2], today=TODAY)[2]
    assert again["final_days"] == 0 and again["provisional_days"] == report["provisional_days"]
    assert pipeline.update_flow(conn, places, [1], today=TODAY)[1] == "not tuned yet"


def test_calibration_on_the_twins_own_rain(conn, places, monkeypatch):
    monkeypatch.setattr(alzette, "WARMUP", ("2024-01-01", "2024-03-31"))
    monkeypatch.setattr(alzette, "CALIBRATION", ("2024-04-01", "2024-08-31"))
    monkeypatch.setattr(alzette, "VALIDATION", ("2024-09-01", "2024-10-31"))
    pipeline.fetch_archive(conn, places, dt.date(2023, 12, 31), dt.date(2024, 11, 1), fetch=FakeOpenMeteo(), today=TODAY)
    gauge = alzette.BY_ID[3]
    inputs = pipeline.model_inputs(conn, places, gauge, pd.Timestamp("2023-12-31 23:00", tz="UTC"),
                                   pd.Timestamp("2024-10-31 23:00", tz="UTC"))
    days = pd.date_range("2024-01-01", "2024-10-31", freq="D")
    inputs = inputs.reindex(days)
    truth = (300.0, -0.5, 70.0, 1.5)
    flow_mm = hydro.gr4j(truth, inputs["rain"].to_numpy(), inputs["pet"].to_numpy()).flow
    observed = pd.Series(hydro.mm_per_day_to_m3s(flow_mm, gauge.area_km2), index=days)
    result = pipeline.calibrate_gauge(conn, places, 3, observed, iterations=300)
    assert result["calibration"]["kge"] > 0.95 and result["validation"]["kge"] > 0.9
    assert db.read_models(conn)[3]["params"]["x4"] == pytest.approx(1.5, abs=0.5)


def test_series_picks_a_level_and_gives_volumes(conn, places):
    pipeline.fetch_archive(conn, places, dt.date(2026, 10, 1), dt.date(2026, 11, 15), fetch=FakeOpenMeteo(), today=TODAY)
    name = places.names[0]
    area = dict(zip(places.names, places.area_km2))
    week = pipeline.series(conn, [name], "rain", "2026-11-01", "2026-11-08", area_by_place=area)
    assert week["level"] == "hour" and len(week["places"][name]["values"]) == 7 * 24
    months = pipeline.series(conn, [name], "rain", "2026-10-01", "2026-11-14", area_by_place=area)
    assert months["level"] == "day"
    entry = months["places"][name]
    assert entry["volume_m3"][3] == pytest.approx(entry["values"][3] * area[name] * 1000.0, abs=1)
    recent = pipeline.series(conn, [name], "rain", "2026-11-14", "2026-11-15")
    assert recent["level"] == "hour"  # no 15-minute values stored yet: falls back to hours
    assert pipeline.choose_level(pd.Timestamp("2000-01-01"), pd.Timestamp("2026-01-01")) == "year"
    assert pipeline.choose_level(pd.Timestamp("2026-01-01"), pd.Timestamp("2026-01-02"), "gauge_catchment") == "day"
    with pytest.raises(ValueError):
        pipeline.series(conn, [name], "rain", "2026-11-02", "2026-11-01")


def test_a_year_of_archive_is_fetched_month_by_month_within_the_minute_limit(conn, places):
    fake = FakeOpenMeteo()
    clock = {"t": 0.0}
    budget = sources.CallBudget(per_minute=200, per_hour=4000, per_day=8000, clock=lambda: clock["t"],
                                sleep=lambda s: clock.__setitem__("t", clock["t"] + s))
    frames = sources.archive_hourly(places.points, dt.date(2024, 1, 1), dt.date(2024, 12, 31),
                                    fetch=fake, budget=budget, today=TODAY)
    assert len(fake.calls) == 24  # 12 months, for ERA5 (rain) and ERA5-Land (temperature)
    assert {"era5", "era5_land"} == {urllib.parse.parse_qs(urllib.parse.urlparse(u).query)["models"][0] for u in fake.calls}
    assert max(c for _, c in budget.spent) <= sources.MAX_REQUEST_COST
    assert clock["t"] > 0, "the budget made the requests wait for the minute to pass"
    rain = frames["rain"]
    assert len(rain) == 366 * 24 and list(rain.columns) == list(range(len(places.points)))
    assert rain.index.is_monotonic_increasing and not rain.index.has_duplicates
    cells, which = sources.snap_to_grid(places.points, 0.25)
    assert np.allclose(rain[0].to_numpy(), np.round(rain_at(rain.index, *cells[which[0]]), 3), atol=2e-3)
    assert not rain.isna().any().any(), "rain comes from ERA5, which has it"
    assert len(cells) < len(places.points), "each ERA5 cell is asked for once"
    with pytest.raises(ValueError):
        budget.take(500)


def test_months_of_a_period():
    assert sources.split_months(dt.date(2024, 11, 20), dt.date(2025, 2, 3)) == [
        (dt.date(2024, 11, 20), dt.date(2024, 11, 30)), (dt.date(2024, 12, 1), dt.date(2024, 12, 31)),
        (dt.date(2025, 1, 1), dt.date(2025, 1, 31)), (dt.date(2025, 2, 1), dt.date(2025, 2, 3))]


def test_points_snap_to_the_model_grid():
    cells, which = sources.snap_to_grid([(49.6, 6.1), (49.5, 6.0), (49.7, 6.2), (49.62, 6.08)], 0.25)
    assert cells == [(49.5, 6.0), (49.75, 6.25)]
    assert which == [0, 0, 1, 0]


class DropsAfter:
    """The fake service, but the connection drops for good after ``n`` requests."""

    def __init__(self, n):
        self.fake, self.n = FakeOpenMeteo(), n

    def __call__(self, url, timeout):
        if len(self.fake.calls) >= self.n:
            raise OSError("[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol")
        return self.fake(url, timeout)


def test_a_dropped_connection_keeps_the_months_already_saved(monkeypatch):
    monkeypatch.setattr(sources.time, "sleep", lambda s: None)
    engine = sa.create_engine("sqlite://", poolclass=sa.pool.StaticPool)
    conn = engine.connect()
    db.ensure_tables(conn)
    places = pipeline.setup_places(conn, nested_catchments())
    conn.commit()
    flaky = DropsAfter(4)  # two months (ERA5 and ERA5-Land each), then nothing
    with pytest.raises(sources.SourceError):
        pipeline.catch_up(conn, places, fetch=flaky, today=TODAY, max_days=100, checkpoint=conn.commit)
    conn.rollback()
    saved = db.read_values(conn, places.names, "rain", "hour", quality=db.FINAL)
    assert len(saved) > 0 and saved["time_utc"].max() < pd.Timestamp("2026-10-01", tz="UTC")
    # The next catch-up starts where the saved months end.
    again = pipeline.catch_up(conn, places, fetch=FakeOpenMeteo(), today=TODAY, max_days=100, checkpoint=conn.commit)
    assert again["from"] == saved["time_utc"].max().date().isoformat()
    conn.close()


def test_a_dropped_connection_is_retried(monkeypatch):
    pauses = []
    monkeypatch.setattr(sources.time, "sleep", pauses.append)
    tries = {"n": 0}
    fake = FakeOpenMeteo()

    def once_dropped(url, timeout):
        tries["n"] += 1
        if tries["n"] == 1:
            raise OSError("Connection was reset")
        return fake(url, timeout)

    frames = sources.archive_hourly([(49.6, 6.1)], dt.date(2024, 7, 1), dt.date(2024, 7, 2), variables=("rain",),
                                    fetch=once_dropped, today=TODAY)
    assert len(frames["rain"]) == 48 and pauses == [5.0]


def test_the_river_runs_with_snow_and_keeps_the_snow_and_the_soil_store(conn, places):
    # 2026-12-06: a model tuned with the snow (CemaNeige) also stores its snow pack and soil store.
    pipeline.fetch_archive(conn, places, dt.date(2026, 9, 1), dt.date(2026, 11, 15), fetch=FakeOpenMeteo(), today=TODAY)
    params = {"x1": 350.0, "x2": -0.5, "x3": 90.0, "x4": 1.7, "ctg": 0.25, "kf": 3.74, "melt_threshold_mm": 20.0}
    db.save_model(conn, 2, params, {"model": "CemaNeigeGR4J"})
    db.save_state(conn, 2, {"gr4j": hydro.GR4JState.initial((350.0, -0.5, 90.0, 1.7)).to_dict(),
                            "snow": {"pack": 15.0, "thermal": -2.0}}, dt.date(2026, 9, 1))
    report = pipeline.update_flow(conn, places, [2], today=TODAY)[2]
    assert report["final_days"] > 60
    catchment_id = alzette.BY_ID[2].catchment_id
    snow = db.read_values(conn, [catchment_id], "snow_pack", "day")
    soil = db.read_values(conn, [catchment_id], "model_soil", "day")
    assert len(snow) == len(soil) > 60 and (snow["value"] >= 0).all()
    assert snow["value"].iloc[0] <= 15.0, "the saved pack carried over (and melted in a mild September)"
    assert soil["value"].between(0, 1).all()
    saved = db.read_models(conn)[2]["state"]
    assert set(saved) == {"gr4j", "snow"} and saved["snow"]["thermal"] <= 0


def test_the_calibration_waits_for_its_years_and_finds_the_camels_file(conn, places, tmp_path):
    gauge = alzette.BY_ID[3]
    gaps = pipeline.calibration_gaps(conn, places, gauge)
    assert gaps[0] == "2002" and gaps[-1] == "2021" and len(gaps) == 20
    folder = tmp_path / "timeseries" / "daily"
    folder.mkdir(parents=True)
    (folder / "CAMELS_LUX_hydromet_timeseries__daily_ID_03.csv").write_text("Date,Q\n2004-11-01,1.2\n")
    assert pipeline.camels_flow_file(str(tmp_path), 3).endswith("ID_03.csv")
    with pytest.raises(FileNotFoundError):
        pipeline.camels_flow_file(str(tmp_path), 4)


def test_calibration_with_snow_checks_the_soil_store(conn, places, monkeypatch):
    monkeypatch.setattr(alzette, "WARMUP", ("2024-01-01", "2024-03-31"))
    monkeypatch.setattr(alzette, "CALIBRATION", ("2024-04-01", "2024-08-31"))
    monkeypatch.setattr(alzette, "VALIDATION", ("2024-09-01", "2024-10-31"))
    pipeline.fetch_archive(conn, places, dt.date(2023, 12, 31), dt.date(2024, 11, 1), fetch=FakeOpenMeteo(), today=TODAY)
    gauge = alzette.BY_ID[3]
    inputs = pipeline.model_inputs(conn, places, gauge, pd.Timestamp("2023-12-31 23:00", tz="UTC"),
                                   pd.Timestamp("2024-10-31 23:00", tz="UTC"), soil=True)
    days = pd.date_range("2024-01-01", "2024-10-31", freq="D")
    inputs = inputs.reindex(days)
    assert "soil_moisture" in inputs
    flow_mm = hydro.gr4j((300.0, -0.5, 70.0, 1.5), inputs["rain"].to_numpy(), inputs["pet"].to_numpy()).flow
    observed = pd.Series(hydro.mm_per_day_to_m3s(flow_mm, gauge.area_km2), index=days)
    result = pipeline.calibrate_gauge(conn, places, 3, observed, iterations=200)
    assert result["model"] == "CemaNeigeGR4J" and {"ctg", "kf", "melt_threshold_mm"} <= set(result["params"])
    assert result["calibration"]["kge"] > 0.9
    check = result["soil_check"]
    assert check["days"] > 0 and (check["correlation"] is None or -1 <= check["correlation"] <= 1)


# --- 2026-12-07: tuning with the floods weighing more, as a trial ---------------------------

def test_the_high_flow_score_punishes_low_floods():
    rng = np.random.default_rng(5)
    obs = np.exp(rng.normal(0.0, 1.0, 2000))
    assert hydro.high_flow_nse(obs, obs) == pytest.approx(1.0)
    low_peaks = np.where(obs > np.quantile(obs, 0.9), obs * 0.6, obs)
    near_peaks = np.where(obs > np.quantile(obs, 0.9), obs * 0.9, obs)
    assert hydro.high_flow_nse(low_peaks, obs) < hydro.high_flow_nse(near_peaks, obs) < 1.0
    assert hydro.objective_score(low_peaks, obs, "floods") == pytest.approx(
        0.5 * hydro.kge(low_peaks, obs)["kge"] + 0.5 * hydro.high_flow_nse(low_peaks, obs))
    assert hydro.objective_score(low_peaks, obs, "kge") == pytest.approx(hydro.kge(low_peaks, obs)["kge"])
    with pytest.raises(ValueError):
        hydro.objective_score(obs, obs, "peaks")


def _flood_years():
    gauge = alzette.BY_ID[3]
    days = pd.date_range("2015-11-01", "2021-10-31", freq="D")
    base = 1.0 + 0.5 * np.sin(np.arange(len(days)) / 58.0)
    obs = base.copy()
    for peak in ("2016-06-02", "2018-01-05", "2019-12-22", "2021-07-15"):
        obs[days.get_loc(pd.Timestamp(peak))] += 20.0
    t = {"gauge": gauge, "days": days, "observed": obs, "val_days": slice(0, len(days))}
    return t, base, obs


def test_the_flood_check_reads_the_peaks_july_2021_and_the_low_flows():
    t, base, obs = _flood_years()
    model = np.where(obs > base + 1, base + 0.5 * (obs - base), base * 1.2)   # floods at half, low flows +20 %
    check = pipeline.flood_check(t, model)
    july = check["july_2021"]
    assert july["measured_day"] == july["model_day"] == "2021-07-15"
    assert 0.5 < july["ratio"] < 0.6
    assert len(check["yearly_peaks"]) == 6 and 0.5 < check["yearly_peak_ratio_median"] < 0.95
    assert check["summer_low_flow_ratio"] == pytest.approx(1.2, abs=0.05)
    perfect = pipeline.flood_check(t, obs)
    assert perfect["nse"] == 1.0 and perfect["high_flow_nse"] == 1.0 and perfect["july_2021"]["ratio"] == 1.0


def test_the_verdict_weighs_floods_against_ordinary_days():
    in_use = {"nse": 0.75, "kge": 0.80, "yearly_peak_ratio_median": 0.70, "july_2021": {"ratio": 0.58}}
    better = {"nse": 0.74, "kge": 0.78, "yearly_peak_ratio_median": 0.85, "july_2021": {"ratio": 0.72}}
    assert pipeline._verdict(in_use, better).startswith("better for floods, ordinary days kept")  # pylint: disable=protected-access
    costly = dict(better, nse=0.65)
    assert "trade-off" in pipeline._verdict(in_use, costly)  # pylint: disable=protected-access
    worse = dict(in_use, yearly_peak_ratio_median=0.6, july_2021={"ratio": 0.5})
    assert pipeline._verdict(in_use, worse).startswith("not better")  # pylint: disable=protected-access


def test_a_flood_trial_changes_nothing_until_it_is_used(conn, places, monkeypatch):
    monkeypatch.setattr(alzette, "WARMUP", ("2024-01-01", "2024-03-31"))
    monkeypatch.setattr(alzette, "CALIBRATION", ("2024-04-01", "2024-08-31"))
    monkeypatch.setattr(alzette, "VALIDATION", ("2024-09-01", "2024-10-31"))
    pipeline.fetch_archive(conn, places, dt.date(2023, 12, 31), dt.date(2024, 11, 1), fetch=FakeOpenMeteo(), today=TODAY)
    gauge = alzette.BY_ID[3]
    inputs = pipeline.model_inputs(conn, places, gauge, pd.Timestamp("2023-12-31 23:00", tz="UTC"),
                                   pd.Timestamp("2024-10-31 23:00", tz="UTC"))
    days = pd.date_range("2024-01-01", "2024-10-31", freq="D")
    inputs = inputs.reindex(days)
    flow_mm = hydro.gr4j((300.0, -0.5, 70.0, 1.5), inputs["rain"].to_numpy(), inputs["pet"].to_numpy()).flow
    observed = pd.Series(hydro.mm_per_day_to_m3s(flow_mm, gauge.area_km2), index=days)
    with pytest.raises(ValueError):
        pipeline.try_flood_tuning(conn, places, 3, observed, iterations=50)   # nothing tuned yet
    tuned = pipeline.calibrate_gauge(conn, places, 3, observed, iterations=150)
    assert tuned["objective"] == "kge" and "floods" in tuned and "high_flow_nse" in tuned
    before = db.read_models(conn)[3]["params"]

    comparison = pipeline.try_flood_tuning(conn, places, 3, observed, iterations=150)
    assert comparison["in_use"]["objective"] == "kge" and comparison["trial"]["objective"] == "floods"
    assert comparison["verdict"].split(":")[0] in ("better for floods, ordinary days kept",
                                                   "better for floods, but ordinary days get worse (NSE or KGE of the test years drop)",
                                                   "not better for floods")
    assert db.read_models(conn)[3]["params"] == before          # the model in use is untouched
    trial = db.read_trials(conn)[3]
    assert trial["scores"]["objective"] == "floods" and trial["comparison"] == comparison

    assert pipeline.use_trial(conn, 3) == "now uses the floods tuning"
    model = db.read_models(conn)[3]
    assert model["params"] == trial["params"] and model["state"] is None   # its flow runs again from the start
    assert db.read_trials(conn) == {} and pipeline.use_trial(conn, 3) == "no trial"
