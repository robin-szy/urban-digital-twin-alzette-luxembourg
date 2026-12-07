"""The parts that need a real PostGIS: the tasks' transactions and lock, the AOI reach, the places'
geometry. Skipped unless TEST_WEATHER_POSTGIS_URL points at an empty PostGIS database, e.g.

    TEST_WEATHER_POSTGIS_URL=postgresql+psycopg2://postgres@localhost:5433/twin pytest eddie_weather/tests

The engine runs in AUTOCOMMIT, as EDDIE's does.
"""

import os
import sys
import types

import pandas as pd
import pytest
import sqlalchemy as sa

URL = os.environ.get("TEST_WEATHER_POSTGIS_URL")
pytestmark = pytest.mark.skipif(not URL, reason="needs TEST_WEATHER_POSTGIS_URL (a PostGIS database)")

from eddie_weather import alzette, db, pipeline, sources, stations  # noqa: E402
from weather_fakes import FakeAsta, FakeOpenMeteo, nested_catchments  # noqa: E402

NOW = pd.Timestamp.now(tz="UTC").floor("h")


@pytest.fixture(scope="module")
def engine():
    eng = sa.create_engine(URL, isolation_level="AUTOCOMMIT")
    with eng.connect() as conn:
        for table in ("weather_values", "weather_places", "weather_models", "weather_jobs",
                      "weather_station_values", "weather_station_sites", "weather_grid_values",
                      "weather_grid_cells", "weather_areas", "weather_area_parts", "weather_climate", "weather_ratings", "weather_model_trials",
                      "water_level_history", "aoi_current", "reach_cache"):
            conn.execute(sa.text(f"DROP TABLE IF EXISTS {table} CASCADE"))
    yield eng
    eng.dispose()


@pytest.fixture(scope="module")
def eddie(engine):
    """Just enough of ``eddie`` for tasks.py and blueprint.py, on the real database."""
    celery = pytest.importorskip("celery")
    app = celery.Celery("test")
    app.conf.task_always_eager = True
    mods = {name: types.ModuleType(name) for name in ("eddie", "eddie.digitaltwin", "eddie.digitaltwin.setup_environment", "eddie.tasks")}
    mods["eddie.digitaltwin.setup_environment"].get_database = lambda: engine
    mods["eddie.tasks"].app = app
    mods["eddie"].digitaltwin, mods["eddie"].tasks = mods["eddie.digitaltwin"], mods["eddie.tasks"]
    mods["eddie.digitaltwin"].setup_environment = mods["eddie.digitaltwin.setup_environment"]
    saved = {k: sys.modules.get(k) for k in mods}
    sys.modules.update(mods)
    _forget_tasks()  # another test may have imported it with its own stand-in database
    yield app
    for k, v in saved.items():
        sys.modules.pop(k, None) if v is None else sys.modules.__setitem__(k, v)
    _forget_tasks()


def _forget_tasks():
    import eddie_weather
    sys.modules.pop("eddie_weather.tasks", None)
    if hasattr(eddie_weather, "tasks"):
        delattr(eddie_weather, "tasks")


@pytest.fixture(scope="module")
def places(engine):
    with engine.begin() as conn:
        db.ensure_tables(conn)
        found = pipeline.setup_places(conn, nested_catchments())
        assert conn.execute(sa.text("SELECT count(*) FROM weather_places WHERE geometry IS NOT NULL")).scalar() == 12
    return found


def test_ranks_on_postgres(engine, places):
    t = pd.DatetimeIndex([pd.Timestamp("2026-07-14 12:00", tz="UTC")])
    with engine.begin() as conn:
        write = lambda v, q: db.write_values(conn, pd.DataFrame({"x": [v]}, index=t), "test", "hour", "mm", q, "s")
        write(1.0, db.MEASURED)
        write(2.0, db.FINAL)
        write(3.0, db.PROVISIONAL)
        assert db.read_values(conn, ["x"], "test", "hour")["value"].iloc[0] == 1.0


def test_tasks_use_real_transactions_and_one_lock(engine, eddie, places, monkeypatch):
    monkeypatch.setattr(sources, "_fetch_json", FakeOpenMeteo(now=NOW))
    monkeypatch.setattr(stations, "_fetch_json", FakeAsta(now=NOW))
    from eddie_weather import tasks
    # A failing run leaves nothing behind, even on an AUTOCOMMIT engine.
    with pytest.raises(RuntimeError):
        with tasks._locked("rain") as conn:
            db.mark_job(conn, "test", "x", "running")
            raise RuntimeError("stop")
    with engine.connect() as conn:
        assert "x" not in {j["chunk"] for j in db.read_jobs(conn)}
    # While one run holds the lock, another one skips.
    with tasks._locked("rain") as held:
        assert held is not None
        assert tasks.update_forecast()["status"] == "skipped"
    assert tasks.update_forecast()["status"] == "success"
    report = tasks.update_stations("auto")
    assert report["status"] == "success" and report["mode"] == "backfill" and report["stations"] == 20
    with engine.connect() as conn:
        best = db.read_values(conn, places.names, "rain_best", "hour")
        assert {db.MEASURED, db.PROVISIONAL} <= set(best["quality"])
        assert tasks.update_stations("auto")["mode"] == "recent"


def make_aoi_tables(conn, line_lonlat, pinned=True, current=False):
    conn.execute(sa.text(
        "CREATE TABLE IF NOT EXISTS reach_cache (reach_id text primary key, river text not null, km_start numeric not null, "
        "km_end numeric not null, centerline geometry(LINESTRING, 2169), status text not null, pinned boolean default false, "
        "built_at timestamptz)"))
    conn.execute(sa.text("CREATE TABLE IF NOT EXISTS aoi_current (id smallint primary key, reach_id text not null "
                         "references reach_cache(reach_id), selected_at timestamptz default now())"))
    conn.execute(sa.text("DELETE FROM aoi_current"))
    conn.execute(sa.text("DELETE FROM reach_cache"))
    wkt = "LINESTRING(" + ", ".join(f"{x} {y}" for x, y in line_lonlat) + ")"
    conn.execute(sa.text("INSERT INTO reach_cache VALUES ('alzette_test', 'Alzette', 35, 50, "
                         "ST_Transform(ST_GeomFromText(:wkt, 4326), 2169), 'ready', :pinned, now())"),
                 {"wkt": wkt, "pinned": pinned})
    if current:
        conn.execute(sa.text("INSERT INTO aoi_current (id, reach_id) VALUES (1, 'alzette_test')"))


def test_the_current_reach_from_the_aoi_tables(engine, places):
    with engine.connect() as conn:
        assert pipeline.current_reach(conn) is None  # no AOI module: no reach, no error
        make_aoi_tables(conn, [(6.16, 49.5), (6.19, 49.7)])
        fallback = pipeline.current_reach(conn)
        assert fallback["reach_id"] == "alzette_test" and fallback["is_fallback"]
        make_aoi_tables(conn, [(6.16, 49.5), (6.19, 49.7)], pinned=False, current=True)
        reach = pipeline.current_reach(conn)
        assert not reach["is_fallback"] and reach["km_start"] == 35.0
        found = pipeline.reach_watersheds(reach["centerline"], pipeline.place_geometries(conn))
        assert found["local"] == [alzette.BY_ID[3].place_id] and found["gauge"] == 3


def test_the_aoi_address(engine, eddie, places):
    flask = pytest.importorskip("flask")
    from eddie_weather.blueprint import blueprint
    app = flask.Flask("test")
    app.register_blueprint(blueprint)
    body = app.test_client().get("/weather/aoi?start=2026-11-01&end=2026-11-30").get_json()
    assert body["reach"]["reach_id"] == "alzette_test" and body["gauge"] == 3
    assert set(body["series"]["places"]) == {alzette.BY_ID[3].place_id, alzette.BY_ID[3].catchment_id}


def test_a_request_never_waits_behind_a_writing_worker(engine, places):
    """The table check must not touch the structure of existing tables: on PostgreSQL that waits
    for every transaction writing them (seen on the twin: requests hung during the backfill)."""
    import threading
    import time
    writer = sa.create_engine(URL).connect()
    tx = writer.begin()
    writer.execute(sa.text("INSERT INTO weather_values VALUES ('lockcheck','rain','hour', now(), 1, 'mm', 'final', "
                           "'x', true, now()) ON CONFLICT DO NOTHING"))
    writer.execute(sa.text("SELECT count(*) FROM weather_places"))  # the worker reads the places too
    result = {}

    def request():
        fresh = sa.create_engine(URL, isolation_level="AUTOCOMMIT")  # a new process: nothing cached yet
        with fresh.connect() as conn:
            conn.execute(sa.text("SET lock_timeout = '5s'"))
            started = time.time()
            db.ensure_tables(conn)
            db.coverage(conn)
            result["seconds"] = time.time() - started
        fresh.dispose()

    thread = threading.Thread(target=request)
    thread.start()
    thread.join(15)
    tx.rollback()
    writer.close()
    assert result.get("seconds", 99) < 2


def test_the_two_map_layers_are_real_geometries_with_utc_hours(engine):
    """What GeoServer publishes: the views of the 1 km map and of the sub-catchments."""
    now = pd.Timestamp("2026-11-20 10:00", tz="UTC")
    with engine.connect() as raw:
        conn = raw.execution_options(isolation_level="READ COMMITTED")
        db.ensure_tables(conn)
        # Station values left by the other tests of this module (their fake clock is not on the hour).
        conn.execute(db.station_values_table.delete())
        conn.execute(db.grid_values_table.delete())
        places = pipeline.setup_places(conn, nested_catchments())
        pipeline.fetch_archive(conn, places, pd.Timestamp("2026-11-05").date(), pd.Timestamp("2026-11-12").date(),
                               fetch=FakeOpenMeteo(), today=now.date())
        pipeline.update_stations(conn, places, mode="recent", days=12, fetch=FakeAsta(now=now), now=now)
        report = pipeline.prepare_grid_day(conn, places, "2026-11-10")
        conn.commit()
    assert report["status"] in ("ready", "cached") and report["timestamps"] == 24
    with engine.connect() as conn:
        cells = conn.execute(sa.text(
            f"SELECT count(*), min(ST_GeometryType(geometry)), min(ST_SRID(geometry)) FROM {db.RAIN_MAP_VIEW} "
            "WHERE time_utc = '2026-11-10 12:00+00'")).one()
        assert cells[0] > 0 and cells[1] == "ST_Polygon" and cells[2] == 4326
        hours = conn.execute(sa.text(
            f"SELECT count(DISTINCT time_utc) FROM {db.RAIN_MAP_VIEW} "
            "WHERE time_utc >= '2026-11-09 23:00+00' AND time_utc < '2026-11-10 23:00+00'")).scalar()
        assert hours == 24
        areas = conn.execute(sa.text(
            f"SELECT count(*), count(DISTINCT quality), min(ST_SRID(geometry)) FROM {db.RAIN_AREAS_VIEW} "
            "WHERE time_utc = '2026-11-10 12:00+00'")).one()
        assert areas[0] == 6 and areas[2] == 4326, "one row per sub-catchment and hour"
        # A cell is about 1 km by 1 km.
        size = conn.execute(sa.text(f"SELECT avg(ST_Area(geometry::geography)) / 1e6 FROM {db.GRID_CELLS}")).scalar()
        assert size == pytest.approx(1.0, rel=0.02)
    # 2026-12-02: the same rain cut to an area of interest, as GeoServer reads it (filter area_key).
    from shapely.geometry import LineString, mapping
    band = LineString([(6.02, 49.50), (6.12, 49.62), (6.20, 49.70)]).buffer(0.006)
    with engine.connect() as raw:
        conn = raw.execution_options(isolation_level="READ COMMITTED")
        cut = pipeline.area_parts(conn, band)
        db.write_area(conn, {"area_key": "aoi-test", "reach_id": "r", "variant_key": "watersheds_500",
                             "area_km2": cut["area_km2"], "geojson": mapping(cut["area"])}, cut["parts"])
        conn.commit()
    with engine.connect() as conn:
        shown = conn.execute(sa.text(
            f"SELECT count(*), min(ST_GeometryType(geometry)), min(ST_SRID(geometry)), "
            f"sum(ST_Area(geometry::geography)) / 1e6 FROM {db.RAIN_MAP_AOI_VIEW} "
            "WHERE area_key = 'aoi-test' AND time_utc = '2026-11-10 12:00+00'")).one()
        assert 0 < shown[0] <= cut["cells"] and shown[1] == "ST_MultiPolygon" and shown[2] == 4326
        assert shown[3] <= cut["area_km2"] * 1.02, "only the parts inside the area"
        model = conn.execute(sa.text(
            f"SELECT count(*), sum(ST_Area(geometry::geography)) / 1e6 FROM {db.RAIN_AREAS_AOI_VIEW} "
            "WHERE area_key = 'aoi-test' AND time_utc = '2026-11-10 12:00+00'")).one()
        assert 0 < model[0] <= 6 and model[1] == pytest.approx(cut["area_km2"], rel=0.02)


def test_the_aoi_follower_answers_like_the_old_one(engine, eddie, places, monkeypatch):
    """eddie_weather.tasks.derive_precipitation, as Robin's AOI sends it, on the real database."""
    from types import SimpleNamespace

    from shapely.geometry import box

    from eddie_weather import tasks
    now = pd.Timestamp("2026-11-20 10:00", tz="UTC")
    with engine.connect() as raw:
        conn = raw.execution_options(isolation_level="READ COMMITTED")
        pipeline.update_stations(conn, pipeline.load_places(conn), mode="recent", days=3, fetch=FakeAsta(now=now), now=now)
        conn.commit()
    scope = SimpleNamespace(reach_id="alzette_035000_050000", variant_key="watersheds", degraded=False,
                            degraded_reason=None, geometry=box(70_000, 70_000, 80_000, 80_000))
    monkeypatch.setattr(tasks, "_aoi_area_lonlat", lambda: (box(6.0, 49.5, 6.15, 49.6), scope))
    report = tasks.derive_precipitation()
    assert report["status"] == "success" and report["variant_key"] == "watersheds" and report["degraded"] is False
    assert report["reach_id"] == "alzette_035000_050000" and report["area_km2"] == 100.0
    assert report["timestamp"] and report["cells"] > 0
    # Without the AOI module: skipped, never an error.
    def missing():
        raise ImportError("no eddie_aoi")
    monkeypatch.setattr(tasks, "_aoi_area_lonlat", missing)
    assert tasks.derive_precipitation()["status"] == "skipped"


def test_the_climate_table_on_postgres(engine):
    # 2026-12-03: monthly climate sums, written twice (the second replaces the first).
    months = pd.DataFrame({"model": ["EC_Earth3P_HR"] * 2, "year": [2040, 2040], "month": [1, 2],
                           "rain_mm": [80.0, 60.0], "temp_c": [3.1, 4.2], "heavy_days": [1, 0], "days": [31, 29]})
    with engine.begin() as conn:
        db.ensure_tables(conn)
        assert db.write_climate(conn, months) == 2
        assert db.write_climate(conn, months.assign(rain_mm=[90.0, 61.0])) == 2
        stored = db.read_climate(conn)
    assert len(stored) == 2 and list(stored["rain_mm"]) == [90.0, 61.0]


def test_the_water_level_on_postgres(engine, tmp_path):
    # 2026-12-07: the gauge collector's table (station clock stored with a UTC label), the rating
    # curve fitted on it and on CAMELS-LUX, the model flow turned into levels, the river line.
    import datetime as dt
    import numpy as np
    from eddie_weather import alzette, rating

    curve = {"a": 14.0, "b": 1.77, "h0": -0.1, "hb": 1.5, "b2": 1.2}
    times = pd.date_range("2021-01-01", "2021-10-31 23:45", freq="15min")
    n = np.arange(len(times)) / 96.0
    flood = 4.0 * np.exp(-((times - pd.Timestamp("2021-07-15 02:00")) / pd.Timedelta(hours=10)) ** 2)
    h = 0.3 + 0.6 * np.sin(n / 30.0) ** 2 + np.asarray(flood)
    q = rating.flow_of_level(curve, h)
    pd.DataFrame({"Date": times.strftime("%Y-%m-%d %H:%M:%S"), "Q": q, "Qflag": 0}).to_csv(
        tmp_path / "CAMELS_LUX_hydromet_timeseries_15min_ID_03.csv", index=False)
    gauge = alzette.BY_ID[3]
    with engine.begin() as conn:
        db.ensure_tables(conn)
        conn.execute(sa.text(
            "CREATE TABLE water_level_history (station_id INTEGER NOT NULL, station_name TEXT, river_name TEXT, "
            "datetime TIMESTAMPTZ NOT NULL, water_level_cm DOUBLE PRECISION NOT NULL, alert_level_1_cm DOUBLE PRECISION, "
            "alert_level_2_cm DOUBLE PRECISION, PRIMARY KEY (station_id, datetime))"))
        rows = [{"t": t.tz_localize("UTC").to_pydatetime(), "v": float(v) * 100.0} for t, v in zip(times, h)]
        conn.execute(sa.text("INSERT INTO water_level_history (station_id, datetime, water_level_cm, alert_level_1_cm, "
                             "alert_level_2_cm) VALUES (33, :t, :v, 220, 270)"), rows)
        daily = pd.Series(q, index=times).groupby(times.normalize()).mean()
        stamps = pd.DatetimeIndex(daily.index).tz_localize("UTC") - pd.Timedelta(hours=1)
        db.write_values(conn, pd.DataFrame({gauge.catchment_id: daily.to_numpy()}, index=stamps),
                        "flow", "day", "m3/s", db.FINAL, "test")
        report = pipeline.fit_ratings(conn, str(tmp_path), gauge_ids=[3])
        check = db.read_ratings(conn)[3]["scores"]["model_vs_measured"]
        answer = pipeline.river(conn, dt.date(2021, 7, 15))
    assert report["gauges"][3]["trust"] == "good"
    assert check["days"] > 250 and check["median_abs_error_cm"] < 3
    pfaffenthal = answer["gauges"][0]
    assert pfaffenthal["measured_readings"] == 96 and pfaffenthal["measured_cm"] > 200
    assert abs(pfaffenthal["model_cm"] - pfaffenthal["measured_cm"]) < 40
    assert answer["text"].startswith("River (daily mean levels): Pfaffenthal: measured")
