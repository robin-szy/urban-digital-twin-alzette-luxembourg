"""Measured rain: the ASTA stations, their clock, the rain per area, the twin's rain and its quality."""

import datetime as dt

import numpy as np
import pandas as pd
import pytest
import sqlalchemy as sa
from shapely.geometry import LineString, box

from eddie_weather import alzette, catchment, db, pipeline, stations
from weather_fakes import FAKE_STATIONS, NETWORK, FakeAsta, FakeOpenMeteo, TODAY, asta_feature, nested_catchments


# --- the stations' clock --------------------------------------------------------------------

def test_the_label_is_local_winter_time_and_the_value_the_hour_before_it():
    # A real feature: 01:00 on the stations' clock (UTC+1) is 00:00 UTC.
    props = {"datetime": "2026-09-25T01:00:00Z", "day": "2026-09-25", "time": "01:00:00+01:00"}
    label = stations.label_instant(props)
    assert label == pd.Timestamp("2026-09-25 00:00", tz="UTC")
    assert stations.to_start(label, "end") == pd.Timestamp("2026-09-24 23:00", tz="UTC")
    assert stations.to_start(label, "start") == label
    with pytest.raises(ValueError):
        stations.to_start(label, "middle")


def test_a_feature_whose_two_clocks_disagree_is_not_trusted():
    props = {"datetime": "2026-09-25T03:00:00Z", "day": "2026-09-25", "time": "01:00:00+01:00"}
    assert stations.label_instant(props) is None
    assert stations.label_instant({"day": "2026-09-25"}) is None


def test_parse_keeps_missing_values_missing_and_refuses_negative_ones():
    label = pd.Timestamp("2026-07-14 12:00", tz="UTC")
    answer = {"features": [asta_feature(FAKE_STATIONS[0], label, 2.5), asta_feature(FAKE_STATIONS[1], label, None),
                           asta_feature(FAKE_STATIONS[2], label, -9.0),
                           {"properties": {"datetime": "x", "day": "2026-07-14", "time": "bad",
                                           "featureofinterest_xlink_href": "a/AGM_007"}, "geometry": None}]}
    parsed = stations.parse(answer, "end")
    assert parsed.anomalies == 1
    assert list(parsed.stations["station_id"]) == ["AGM_001", "AGM_002", "AGM_003"]
    by_id = parsed.values.set_index("station_id")
    assert by_id.loc["AGM_001", "value"] == 2.5 and by_id.loc["AGM_001", "start_utc"] == label - pd.Timedelta(hours=1)
    assert by_id["value"].isna().sum() == 2


def test_the_hourly_request_filters_on_the_stations_clock():
    url = stations.hourly_url(dt.datetime(2026, 7, 14, 0, tzinfo=dt.timezone.utc), dt.datetime(2026, 7, 15, 0, tzinfo=dt.timezone.utc))
    assert "datetime+AFTER+2026-07-14T01%3A00%3A00Z" in url and "BEFORE+2026-07-15T01%3A00%3A00Z" in url


def test_stations_near_the_basin_only():
    sites = pd.DataFrame(FAKE_STATIONS, columns=["station_id", "name", "lon", "lat"])
    kept = stations.near(sites, (5.95, 49.45, 6.45, 49.75), margin_km=15)
    assert "AGM_099" not in set(kept["station_id"]) and len(kept) == 20


def test_the_timing_check_finds_the_shift():
    hours = pd.date_range("2026-06-01", periods=24 * 40, freq="h", tz="UTC")
    rng = np.random.default_rng(4)
    model = pd.Series(np.where(rng.random(len(hours)) < 0.15, rng.gamma(1.0, 2.0, len(hours)), 0.0), index=hours)
    # The station reports the hour [t, t+1) under the label t+1: labels are hour ends.
    station = pd.Series(model.to_numpy() * 1.2, index=hours + pd.Timedelta(hours=1))
    result = stations.best_lag(station, model)
    assert result["best"] == -1 and result["convention"] == "end"
    assert result["lags"][-1]["r"] > 0.99 > result["lags"][0]["r"]


# --- rain per area from the stations: IDW --------------------------------------------------

def sites(*ids):
    rows = [s for s in FAKE_STATIONS if s[0] in ids]
    return pd.DataFrame(rows, columns=["station_id", "name", "lon", "lat"])


def lagloire_idw(distances_km, values, power=1.0, max_stations=5, radius_km=15.0, min_stations=3):
    """The rule of eddie_precip_interpolation.interpolate.idw_grid for one point, written plainly."""
    pairs = sorted((d, v) for d, v in zip(distances_km, values) if not np.isnan(v) and d <= radius_km)[:max_stations]
    if len(pairs) < min_stations:
        return np.nan
    for d, v in pairs:
        if d == 0:
            return v
    w = [1 / d ** power for d, _ in pairs]
    return sum(wi * v for wi, (_, v) in zip(w, pairs)) / sum(w)


def test_point_weights_follow_lagloires_idw_rules():
    rng = np.random.default_rng(8)
    for _ in range(200):
        d = rng.uniform(0, 25, size=(1, 8))
        if rng.random() < 0.1:
            d[0, rng.integers(8)] = 0.0  # a point on a station
        values = rng.gamma(1.0, 2.0, 8)
        values[rng.random(8) < 0.25] = np.nan  # silent stations
        w = catchment.idw_point_weights(d, ~np.isnan(values))[0]
        expected = lagloire_idw(d[0], values)
        if np.isnan(expected):
            assert w.sum() == 0
        else:
            assert w.sum() == pytest.approx(1.0)
            assert (w @ np.nan_to_num(values)) == pytest.approx(expected)
            assert (w > 0).sum() <= 5 and (w[d[0] > 15] == 0).all()


def test_the_area_rain_is_the_mean_of_its_points():
    areas = {"a": box(6.0, 49.5, 6.2, 49.65)}
    stations = sites(*[s[0] for s in NETWORK])
    built = catchment.StationAreas.build(areas, stations)
    values = pd.DataFrame([np.arange(1.0, 21.0)], columns=stations["station_id"],
                          index=pd.DatetimeIndex([pd.Timestamp("2026-07-14 12:00", tz="UTC")]))
    rain, cover = built.average(values)
    # Brute force: the IDW value of every point, then their mean.
    cells = catchment.basin_grid(areas)
    points = cells[["lon", "lat"]].to_numpy()  # the centres of the fixed 1 km cells
    d = catchment._distance_km(points, stations["lon"].to_numpy(), stations["lat"].to_numpy())
    each = [lagloire_idw(row, values.iloc[0].to_numpy()) for row in d]
    assert cover["a"].iloc[0] == pytest.approx(np.mean(~np.isnan(each)))
    assert rain["a"].iloc[0] == pytest.approx(np.nanmean(each))


def test_fewer_than_three_stations_give_no_measured_value():
    areas = {"a": box(6.0, 49.5, 6.1, 49.55)}
    two = sites(NETWORK[5][0], NETWORK[6][0])  # only two stations
    built = catchment.StationAreas.build(areas, two)
    values = pd.DataFrame({NETWORK[5][0]: [2.0], NETWORK[6][0]: [4.0]},
                          index=pd.DatetimeIndex([pd.Timestamp("2026-07-14 12:00", tz="UTC")]))
    rain, cover = built.average(values)
    assert np.isnan(rain["a"].iloc[0]) and cover["a"].iloc[0] == 0.0


def test_a_silent_station_is_left_out_and_the_others_reweighted():
    areas = {"a": box(6.05, 49.5, 6.15, 49.6)}
    stations = sites(*[s[0] for s in NETWORK])
    built = catchment.StationAreas.build(areas, stations)
    index = pd.DatetimeIndex([pd.Timestamp("2026-07-14 12:00", tz="UTC")])
    all_working = pd.DataFrame([np.full(20, 3.0)], columns=stations["station_id"], index=index)
    one_silent = all_working.copy()
    one_silent.iloc[0, 3] = np.nan
    assert built.average(all_working)[0]["a"].iloc[0] == pytest.approx(3.0)  # uniform rain stays uniform
    assert built.average(one_silent)[0]["a"].iloc[0] == pytest.approx(3.0)


def test_a_far_area_is_not_measured():
    built = catchment.StationAreas.build({"far": box(8.8, 49.5, 8.9, 49.6)}, sites(*[s[0] for s in FAKE_STATIONS]))
    values = pd.DataFrame([np.ones(len(FAKE_STATIONS))], columns=[s[0] for s in FAKE_STATIONS],
                          index=pd.DatetimeIndex([pd.Timestamp("2026-07-14 12:00", tz="UTC")]))
    rain, cover = built.average(values)
    assert np.isnan(rain["far"].iloc[0]) and cover["far"].iloc[0] == 0.0


# --- in the pipeline ------------------------------------------------------------------------------

@pytest.fixture
def conn():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        db.ensure_tables(connection)
        yield connection


@pytest.fixture
def places(conn):
    return pipeline.setup_places(conn, nested_catchments())


def test_ranks_measured_over_final_over_provisional(conn):
    t = pd.DatetimeIndex([pd.Timestamp("2026-07-14 12:00", tz="UTC")])
    write = lambda v, q, **k: db.write_values(conn, pd.DataFrame({"p": [v]}, index=t), "rain", "hour", "mm", q, "x", **k)
    write(1.0, db.MEASURED)
    write(2.0, db.FINAL)
    write(3.0, db.PROVISIONAL)
    assert db.read_values(conn, ["p"], "rain", "hour")["value"].iloc[0] == 1.0
    write(4.0, db.MEASURED)
    assert db.read_values(conn, ["p"], "rain", "hour")["value"].iloc[0] == 4.0
    write(5.0, db.PROVISIONAL, overwrite=True)
    assert db.read_values(conn, ["p"], "rain", "hour")["quality"].iloc[0] == db.PROVISIONAL


def test_stations_give_measured_rain_and_the_twins_rain_prefers_it(conn, places):
    now = pd.Timestamp("2026-11-20 10:00", tz="UTC")
    pipeline.fetch_archive(conn, places, dt.date(2026, 11, 10), dt.date(2026, 11, 15), fetch=FakeOpenMeteo(), today=TODAY)
    report = pipeline.update_stations(conn, places, mode="recent", days=12, fetch=FakeAsta(now=now), now=now)
    assert report["stations"] == 20 and report["values"] > 0 and report["anomalies"] == 0
    assert "AGM_099" not in set(db.read_station_sites(conn)["station_id"])  # the far one is left out
    measured = db.wide(db.read_values(conn, places.names, "rain_measured", "hour"), places.names)
    assert len(measured) > 200 and measured.notna().any().all()
    # Hour 2026-11-14 12:00 (start): the twin's rain is the measured one, labelled measured.
    hour = pd.Timestamp("2026-11-14 12:00", tz="UTC")
    best = db.read_values(conn, [places.names[0]], "rain_best", "hour", hour, hour + pd.Timedelta(hours=1)).iloc[0]
    m = db.read_values(conn, [places.names[0]], "rain_measured", "hour", hour, hour + pd.Timedelta(hours=1)).iloc[0]
    assert best["quality"] == db.MEASURED and best["value"] == pytest.approx(m["value"])
    assert best["source"] == stations.SOURCE
    # The values of the station are stored on the twin's clock: start of the hour, in UTC.
    raw = db.read_station_values(conn, "rain", hour, hour + pd.Timedelta(hours=1))
    from weather_fakes import station_rain
    assert raw.loc[hour, "AGM_001"] == pytest.approx(station_rain(hour + pd.Timedelta(hours=1), FAKE_STATIONS[0]))
    # A day fully measured is measured; its total is the sum of its hours.
    day = db.read_values(conn, [places.names[0]], "rain_best", "day", "2026-11-13T23:00Z", "2026-11-14T23:00Z").iloc[0]
    hours = db.read_values(conn, [places.names[0]], "rain_best", "hour", "2026-11-13T23:00Z", "2026-11-14T23:00Z")
    assert day["quality"] == db.MEASURED and day["value"] == pytest.approx(hours["value"].sum())


def test_without_stations_the_twins_rain_is_the_model(conn, places):
    pipeline.fetch_archive(conn, places, dt.date(2026, 11, 10), dt.date(2026, 11, 12), fetch=FakeOpenMeteo(), today=TODAY)
    best = db.read_values(conn, places.names, "rain_best", "hour")
    model = db.read_values(conn, places.names, "rain", "hour")
    assert len(best) == len(model) and (best["quality"] == db.FINAL).all()
    assert np.allclose(best["value"].to_numpy(), model["value"].to_numpy())


def test_silent_stations_leave_the_model_in_place(conn, places):
    now = pd.Timestamp("2026-11-20 10:00", tz="UTC")
    pipeline.fetch_archive(conn, places, dt.date(2026, 11, 10), dt.date(2026, 11, 15), fetch=FakeOpenMeteo(), today=TODAY)
    pipeline.update_stations(conn, places, mode="recent", days=12, fetch=FakeAsta(now=now, missing={s[0] for s in FAKE_STATIONS}), now=now)
    assert db.read_values(conn, places.names, "rain_measured", "hour").empty
    assert set(db.read_values(conn, places.names, "rain_best", "hour")["quality"]) == {db.FINAL}


def test_quality_report_compares_model_and_measured(conn, places):
    now = pd.Timestamp("2026-11-20 10:00", tz="UTC")
    pipeline.fetch_archive(conn, places, dt.date(2026, 11, 1), dt.date(2026, 11, 15), fetch=FakeOpenMeteo(), today=TODAY)
    pipeline.update_stations(conn, places, mode="recent", days=20, fetch=FakeAsta(now=now), now=now)
    report = pipeline.quality_report(conn, places, "2026-11-01T00:00Z", "2026-11-16T00:00Z")
    first = report["places"][places.names[0]]
    assert first["hours"] > 300 and first["days"] >= 13
    assert first["bias"] is not None and first["r_daily"] is not None and 0 <= first["agreement"] <= 1


def test_live_updates_the_last_hours(conn, places):
    now = pd.Timestamp("2026-11-20 10:20", tz="UTC")
    report = pipeline.update_stations(conn, places, mode="live", fetch=FakeAsta(now=now), now=now)
    assert report["values"] == 20 * 6
    assert db.last_station_time(conn) == pd.Timestamp("2026-11-20 09:00", tz="UTC")  # the hour 09-10 UTC


# --- the area of interest -------------------------------------------------------------------------

def test_a_reach_gets_its_local_and_upstream_watersheds(conn, places):
    geometries = pipeline.place_geometries(conn)
    # The nested boxes stack west to east; a reach crossing the third strip only.
    line = LineString([(6.16, 49.5), (6.19, 49.7)])
    result = pipeline.reach_watersheds(line, geometries)
    assert result["local"] == [alzette.BY_ID[3].place_id]
    assert result["upstream"] == [alzette.BY_ID[g].place_id for g in (1, 2, 3)]
    assert result["gauge"] == 3 and result["catchment"] == alzette.BY_ID[3].catchment_id
    across = pipeline.reach_watersheds(LineString([(6.0, 49.6), (6.3, 49.6)]), geometries)
    assert across["gauge"] == 5 and len(across["local"]) == 5
    assert pipeline.reach_watersheds(LineString([(8, 50), (8.1, 50)]), geometries)["local"] == []


def test_the_watershed_layer_for_the_aoi_is_in_luref(conn, places, tmp_path):
    gpd = pytest.importorskip("geopandas")
    path = tmp_path / "watersheds.gpkg"
    assert pipeline.export_watersheds(conn, str(path)) == 6
    frame = gpd.read_file(path)
    assert frame.crs.to_epsg() == 2169 and list(frame["gauge_id"]) == [1, 2, 3, 4, 5, 6]
    assert frame.geometry.area.sum() / 1e6 == pytest.approx(sum(r["area_km2"] for r in db.read_places(conn, "sub_catchment")), rel=0.01)


def test_the_timing_check_on_the_twins_data_finds_the_end_convention(conn, places):
    from eddie_weather import check_timing
    now = pd.Timestamp("2026-11-20 10:00", tz="UTC")
    pipeline.fetch_archive(conn, places, dt.date(2026, 10, 20), dt.date(2026, 11, 15), fetch=FakeOpenMeteo(), today=TODAY)
    report = check_timing.run(conn, days=30, fetch=FakeAsta(now=now), now=now)
    assert report["convention"] == "end" and report["pooled_best_lag"] == -1
    assert len(report["stations"]) == 20 and report["votes"] == {-1: 20}
    check_timing._print(report)


def test_the_timing_check_also_recognises_the_start_convention(conn, places):
    from eddie_weather import check_timing
    now = pd.Timestamp("2026-11-20 10:00", tz="UTC")
    pipeline.fetch_archive(conn, places, dt.date(2026, 10, 20), dt.date(2026, 11, 15), fetch=FakeOpenMeteo(), today=TODAY)
    report = check_timing.run(conn, days=30, fetch=FakeAsta(now=now, label="start"), now=now)
    assert report["convention"] == "start" and report["pooled_best_lag"] == 0


def test_the_twins_rain_is_rebuilt_for_years_stored_before_it(conn, places):
    pipeline.fetch_archive(conn, places, dt.date(2024, 12, 20), dt.date(2025, 1, 10), fetch=FakeOpenMeteo(), today=TODAY)
    conn.execute(sa.delete(db.values_table).where(db.values_table.c.variable == "rain_best"))  # as stored by the old version
    report = pipeline.rebuild_best(conn, places)
    assert report["done"] == [2024, 2025]
    best = db.read_values(conn, places.names, "rain_best", "hour")
    model = db.read_values(conn, places.names, "rain", "hour")
    assert len(best) == len(model)
    assert pipeline.rebuild_best(conn, places)["done"] == []  # once only
    days = db.read_values(conn, [places.names[0]], "rain_best", "day")
    assert len(days) >= 20


def test_a_change_of_method_recomputes_the_measured_rain_from_the_stored_stations(conn, places):
    now = pd.Timestamp("2026-11-20 10:00", tz="UTC")
    fake = FakeAsta(now=now)
    pipeline.fetch_archive(conn, places, dt.date(2026, 11, 10), dt.date(2026, 11, 15), fetch=FakeOpenMeteo(), today=TODAY)
    pipeline.update_stations(conn, places, mode="recent", days=8, fetch=fake, now=now)
    first = pipeline.ensure_measured_method(conn, places)  # nothing recorded yet: recorded now
    assert first["method"] == catchment.MEASURED_METHOD
    assert pipeline.ensure_measured_method(conn, places) is None  # same method: nothing to do
    # Pretend the stored values came from an older method, with a stale value left in a total.
    db.mark_job(conn, pipeline.METHOD_JOB, "current", "done", message="thiessen")
    stale = pd.DataFrame({places.names[0]: [999.0]}, index=pd.DatetimeIndex([pd.Timestamp("2026-11-13 23:00", tz="UTC")]))
    db.write_values(conn, stale, "rain_measured", "day", "mm", db.MEASURED, "old", overwrite=True)
    calls = len(fake.calls)
    report = pipeline.ensure_measured_method(conn, places)
    assert report["previous"] == "thiessen" and report["hours"] > 0
    assert len(fake.calls) == calls, "recomputed from the stored values, nothing downloaded"
    day = db.read_values(conn, [places.names[0]], "rain_measured", "day", "2026-11-13T23:00Z", "2026-11-14T23:00Z")
    assert day["value"].iloc[0] != 999.0
