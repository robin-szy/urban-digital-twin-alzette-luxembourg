"""Rating curves (flow <-> water level) and the model's water level (Lagloire, 2026-12-07)."""

import datetime as dt

import numpy as np
import pandas as pd
import pytest
import sqlalchemy as sa

from eddie_weather import alzette, db, pipeline, rating

TRUE = {"a": 14.0, "b": 1.77, "h0": -0.1, "hb": 1.5, "b2": 1.2}


def _levels_m(times: pd.DatetimeIndex) -> np.ndarray:
    """Ordinary days around 0.3-0.9 m, two floods (one in July 2021, 4.5 m at its peak)."""
    n = np.arange(len(times)) / 96.0
    flood = 4.0 * np.exp(-((times - pd.Timestamp("2021-07-15 02:00")) / pd.Timedelta(hours=10)) ** 2)
    other = 2.0 * np.exp(-((times - pd.Timestamp("2021-02-02 12:00")) / pd.Timedelta(hours=14)) ** 2)
    return 0.3 + 0.6 * np.sin(n / 30.0) ** 2 + np.asarray(flood) + np.asarray(other)


def test_the_curve_backwards_gives_the_level_back():
    h = np.array([0.2, 1.0, 1.5, 2.3, 4.4])
    assert np.allclose(rating.level_of_flow(TRUE, rating.flow_of_level(TRUE, h)), h)
    one = dict(TRUE, hb=None, b2=None)
    assert np.allclose(rating.level_of_flow(one, rating.flow_of_level(one, h)), h)


def test_cleaning_drops_impossible_readings():
    times = pd.date_range("2026-06-15", periods=200, freq="15min")
    level = pd.Series(60.0 + np.sin(np.arange(200) / 10.0), index=times)
    level.iloc[50] = 6551.8        # the Pfaffenthal reading of 2026-06-15
    level.iloc[80] = -3.0
    level.iloc[120] = level.iloc[120] - 281.0   # a Livange-like spike, straight back
    kept = rating.clean_levels(level)
    assert len(kept) == 197 and kept.max() < 100 and kept.min() > 0


def test_the_two_part_curve_is_found_and_kept_for_the_floods():
    times = pd.date_range("2021-01-01", "2021-10-31 23:45", freq="15min")
    h = _levels_m(times)
    noise = np.exp(np.random.default_rng(3).normal(0.0, 0.02, len(h)))
    q = pd.Series(rating.flow_of_level(TRUE, h) * noise, index=times)
    result = rating.fit(pd.Series(h * 100.0, index=times), q)
    assert result["kind"] == "two parts"
    assert abs(result["curve"]["b2"] - TRUE["b2"]) < 0.15
    peak = result["scores"]["july_2021_peak"]
    assert abs(peak["error_cm"]) < abs(result["one_part_scores"]["july_2021_peak"]["error_cm"])
    assert abs(peak["error_cm"]) < 25 and result["trust"] == "good"
    assert result["scores"]["level_error_median_abs_cm"] < 2


def test_trust_says_how_far_a_curve_can_be_used():
    good = {"level_error_top1pct_median_cm": 1.0, "july_2021_peak": {"error_cm": 6.0}}
    assert rating.trust(good, True) == "good"
    assert rating.trust(good, False) == "approximate"                       # Steinsel for Hunsdorf
    assert rating.trust(dict(good, july_2021_peak={"error_cm": 53.0}), True) == "good"
    assert rating.trust(dict(good, july_2021_peak={"error_cm": -79.0}), True) == "approximate"
    assert rating.trust(dict(good, july_2021_peak={"error_cm": 255.0}), True) == "not for floods"   # Livange


def test_too_few_pairs_is_an_error():
    times = pd.date_range("2021-01-01", periods=100, freq="15min")
    with pytest.raises(ValueError):
        rating.fit(pd.Series(50.0, index=times), pd.Series(2.0, index=times))


def test_camels_15min_keeps_the_good_readings(tmp_path):
    path = tmp_path / "CAMELS_LUX_hydromet_timeseries_15min_ID_03.csv"
    pd.DataFrame({"Date": ["2021-07-15 02:00:00", "2021-07-15 02:15:00", "2021-07-15 02:30:00"],
                  "Q": [140.0, 141.0, np.nan], "Qflag": [0, 2, 0], "RR_rad": [1, 2, 3]}).to_csv(path, index=False)
    flow = rating.read_camels_15min(rating.camels_15min_file(str(tmp_path), 3))
    assert list(flow) == [140.0] and flow.index[0] == pd.Timestamp("2021-07-15 02:00")


# --- the whole chain on a small database ---------------------------------------------------

@pytest.fixture
def conn():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as c:
        db.ensure_tables(c)
        c.execute(sa.text("CREATE TABLE water_level_history (station_id INTEGER, datetime TIMESTAMP, "
                          "water_level_cm FLOAT, alert_level_1_cm FLOAT, alert_level_2_cm FLOAT)"))
        yield c


def _store_levels(conn, station_id, times, level_cm):
    # The gauge collector's way: the station clock (UTC+1) stored with a UTC label.
    rows = [{"s": station_id, "t": t.tz_localize("UTC").to_pydatetime(), "v": float(v)}
            for t, v in zip(times, level_cm)]
    conn.execute(sa.text("INSERT INTO water_level_history VALUES (:s, :t, :v, 220.0, 270.0)"), rows)


def _store_model_flow(conn, gauge, days, m3s, quality):
    times = pd.DatetimeIndex(days).tz_localize("UTC") - pd.Timedelta(hours=1)
    db.write_values(conn, pd.DataFrame({gauge.catchment_id: m3s}, index=times), "flow", "day", "m3/s", quality, "test")


def test_fit_turns_the_model_flow_into_levels_and_checks_them(conn, tmp_path):
    gauge = alzette.BY_ID[3]
    times = pd.date_range("2021-01-01", "2021-10-31 23:45", freq="15min")
    h = _levels_m(times)
    _store_levels(conn, 33, times, h * 100.0)
    q = rating.flow_of_level(TRUE, h)
    pd.DataFrame({"Date": times.strftime("%Y-%m-%d %H:%M:%S"), "Q": q, "Qflag": 0}).to_csv(
        tmp_path / "CAMELS_LUX_hydromet_timeseries_15min_ID_03.csv", index=False)
    # The "model" flow: the measured daily mean flow (so only the curve's own error is left).
    daily = pd.Series(q, index=times).groupby(times.normalize()).mean()
    _store_model_flow(conn, gauge, daily.index, daily.to_numpy(), db.FINAL)

    report = pipeline.fit_ratings(conn, str(tmp_path), gauge_ids=[3])
    assert report["gauges"][3]["kind"] == "two parts" and report["gauges"][3]["trust"] == "good"
    stored = db.read_ratings(conn)[3]
    assert stored["station_name"] == "Pfaffenthal" and stored["curve"]["hb"] is not None
    check = stored["scores"]["model_vs_measured"]
    assert check["days"] > 250 and check["median_abs_error_cm"] < 3 and check["nse"] > 0.95
    july = {d["day"]: d for d in check["july_2021"]}
    assert july["2021-07-15"]["measured_cm"] > 150
    levels = db.read_values(conn, [gauge.catchment_id], "river_level", "day")
    assert len(levels) == len(daily) and set(levels["unit"]) == {"cm"}

    # Once fitted, the daily run only says so.
    assert pipeline.fit_ratings(conn, str(tmp_path), gauge_ids=[3])["gauges"][3] == "fitted already"


def test_the_flow_run_writes_the_level_and_the_river_line_reads_it(conn):
    gauge = alzette.BY_ID[3]
    db.save_rating(conn, 3, 33, "Pfaffenthal", TRUE, {"kind": "two parts"}, "good")
    db.save_rating(conn, 1, 35, "Livange", TRUE, {"kind": "two parts"}, "not for floods")
    day = dt.date(2026, 12, 7)
    days = pd.date_range("2026-12-07", periods=8, freq="D")
    flows = np.array([20.0, 25.0, 60.0, 140.0, 90.0, 40.0, 25.0, 20.0])
    times = days.tz_localize("UTC") - pd.Timedelta(hours=1)
    written = pipeline._write_flow(conn, gauge, days, flows / hydro_factor(gauge), db.PROVISIONAL,  # pylint: disable=protected-access
                                   db.read_ratings(conn)[3])
    assert written == 16
    stored = db.read_values(conn, [gauge.catchment_id], "river_level", "day")
    assert np.allclose(stored["value"], 100 * rating.level_of_flow(TRUE, flows), atol=0.5)
    assert list(pd.DatetimeIndex(stored["time_utc"])) == list(times)
    readings = pd.date_range("2026-12-07 00:00", "2026-12-07 09:45", freq="15min")
    _store_levels(conn, 33, readings, np.full(len(readings), 95.0))

    answer = pipeline.river(conn, day)
    pfaffenthal = next(g for g in answer["gauges"] if g["station"] == "Pfaffenthal")
    assert pfaffenthal["measured_cm"] == 95.0 and pfaffenthal["measured_readings"] == 40
    assert pfaffenthal["latest_reading"] == {"time": "2026-12-07 09:45", "cm": 95.0}
    assert pfaffenthal["highest_ahead"]["day"] == "2026-12-10"
    assert pfaffenthal["alert_levels_cm"] == [220.0, 270.0]
    text = answer["text"]
    assert text.startswith("River (daily mean levels): Pfaffenthal: measured 0.95 m, model ")
    # 140 m3/s on Thursday is far above the alert levels (220 / 270 cm); today is not.
    assert "rising to" in text and "by Thu 10/12 (above the second alert level)" in text
    assert text.count("alert level") == 1
    assert "Livange" not in text        # its curve is not for floods: not in the line


def test_the_river_line_says_falling_and_the_alert_reached():
    gauge = {"trust": "good", "station": "Pfaffenthal", "measured_cm": 398.0, "model_cm": 270.0,
             "highest_ahead": {"day": "2021-07-16", "cm": 111.0}, "alert_levels_cm": [220.0, 270.0]}
    line = pipeline.describe_river([gauge])
    assert line == ("River (daily mean levels): Pfaffenthal: measured 3.98 m, model 2.70 m, "
                    "falling or steady in the next days, above the second alert level.")
    quiet = dict(gauge, measured_cm=11.0, model_cm=None, highest_ahead=None)
    assert pipeline.describe_river([quiet]) == "River (daily mean levels): Pfaffenthal: measured 0.11 m."
    assert pipeline.describe_river([dict(gauge, trust="approximate")]) == ""


def hydro_factor(gauge):
    """m3/s per mm/day for this gauge (the flow run gets mm/day)."""
    from eddie_weather import hydro  # pylint: disable=import-outside-toplevel
    return float(hydro.mm_per_day_to_m3s(np.array([1.0]), gauge.area_km2)[0])
