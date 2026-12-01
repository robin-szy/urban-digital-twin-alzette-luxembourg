"""The data API and the task module, with a stand-in for EDDIE (SQLite database, eager Celery)."""

import datetime as dt
import sys
import types

import pandas as pd
import pytest
import sqlalchemy as sa
from sqlalchemy.pool import StaticPool

flask = pytest.importorskip("flask")
celery = pytest.importorskip("celery")

from eddie_weather import alzette, db, pipeline  # noqa: E402
from weather_fakes import TODAY, FakeOpenMeteo, nested_catchments  # noqa: E402

ENGINE = sa.create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})


@pytest.fixture(scope="module", autouse=True)
def fake_eddie():
    """Just enough of ``eddie`` for blueprint.py and tasks.py to import and run."""
    app = celery.Celery("test")
    app.conf.task_always_eager = True
    eddie = types.ModuleType("eddie")
    digitaltwin = types.ModuleType("eddie.digitaltwin")
    setup_environment = types.ModuleType("eddie.digitaltwin.setup_environment")
    setup_environment.get_database = lambda: ENGINE
    tasks = types.ModuleType("eddie.tasks")
    tasks.app = app
    digitaltwin.setup_environment = setup_environment
    eddie.digitaltwin, eddie.tasks = digitaltwin, tasks
    saved = {k: sys.modules.get(k) for k in ("eddie", "eddie.digitaltwin", "eddie.digitaltwin.setup_environment", "eddie.tasks")}
    sys.modules.update({"eddie": eddie, "eddie.digitaltwin": digitaltwin,
                        "eddie.digitaltwin.setup_environment": setup_environment, "eddie.tasks": tasks})
    with ENGINE.begin() as conn:
        db.ensure_tables(conn)
        places = pipeline.setup_places(conn, nested_catchments())
        pipeline.fetch_archive(conn, places, dt.date(2026, 10, 1), dt.date(2026, 11, 15), fetch=FakeOpenMeteo(), today=TODAY)
    yield app
    for k, v in saved.items():
        if v is None:
            sys.modules.pop(k, None)
        else:
            sys.modules[k] = v


@pytest.fixture
def client():
    from eddie_weather.blueprint import blueprint
    app = flask.Flask("test")
    app.register_blueprint(blueprint)
    return app.test_client()


def test_places_geojson(client):
    answer = client.get("/weather/places").get_json()
    assert len(answer["features"]) == 12
    subs = client.get("/weather/places?kind=sub_catchment").get_json()["features"]
    assert {f["properties"]["gauge_id"] for f in subs} == {1, 2, 3, 4, 5, 6}


def test_series_of_a_week_and_of_the_gauge_catchment(client):
    sub = alzette.BY_ID[1].place_id
    response = client.get(f"/weather/series?places={sub}&start=2026-11-01T00:00Z&end=2026-11-08T00:00Z")
    body = response.get_json()
    assert response.status_code == 200 and body["level"] == "hour"
    assert len(body["places"][sub]["values"]) == 168 and "volume_m3" in body["places"][sub]
    assert "max-age=86400" in response.headers["Cache-Control"]
    whole = alzette.BY_ID[6].catchment_id
    body = client.get(f"/weather/series?places={whole}&start=2026-11-01T00:00Z&end=2026-11-08T00:00Z").get_json()
    assert body["level"] == "day" and len(body["places"][whole]["values"]) == 7


def test_series_refuses_bad_requests(client):
    assert client.get("/weather/series?start=2026-11-01").status_code == 400
    assert client.get("/weather/series?start=2026-11-01&end=2026-11-02&variable=snow").status_code == 400
    assert client.get("/weather/series?places=nowhere&start=2026-11-01&end=2026-11-02").status_code == 404


def test_value_at_a_time_for_the_map(client):
    body = client.get("/weather/at?time=2026-11-03T12:30Z&level=hour").get_json()
    assert len(body["places"]) == 6  # hours exist for the sub-catchments only
    assert all(v["time"].startswith("2026-11-03T12:00") for v in body["places"].values())
    days = client.get("/weather/at?time=2026-11-03T12:30Z&level=day").get_json()
    assert len(days["places"]) == 12


def test_status(client):
    body = client.get("/weather/status").get_json()
    assert body["places"] == 12
    assert any(c["variable"] == "rain" and c["level"] == "hour" for c in body["coverage"])


def test_tasks_module_imports_and_schedules(fake_eddie):
    from eddie_weather import tasks
    names = {entry["task"] for entry in fake_eddie.conf.beat_schedule.values()}
    assert {"eddie_weather.tasks.update_forecast", "eddie_weather.tasks.update_flow",
            "eddie_weather.tasks.backfill", "eddie_weather.tasks.catch_up"} <= names
    assert tasks.BUDGET.per_day < 10000


def test_run_rejects_unknown_steps(client):
    assert client.post("/weather/run/everything").status_code == 404
    assert client.post("/weather/run/calibrate", json={}).status_code == 400


def test_dates_without_a_zone_are_luxembourg_days(client):
    """2025-12-01 to 2026-09-01 is winter, spring and summer: periods start at local midnight."""
    with ENGINE.begin() as conn:
        places = pipeline.load_places(conn)
        pipeline.fetch_archive(conn, places, dt.date(2025, 11, 25), dt.date(2026, 9, 5), fetch=FakeOpenMeteo(), today=TODAY)
    whole = alzette.BY_ID[6].catchment_id
    body = client.get(f"/weather/series?places={whole}&variable=rain&level=season&start=2025-12-01&end=2026-09-01").get_json()
    entry = body["places"][whole]
    assert [t[:10] for t in entry["times_local"]] == ["2025-12-01", "2026-03-01", "2026-06-01"]
    assert entry["times"][0] == "2025-11-30T23:00:00+00:00"
    assert entry["quality"] == ["final", "final", "final"]


def test_stations_quality_and_aoi_addresses(client):
    from weather_fakes import FakeAsta
    now = pd.Timestamp.now(tz="UTC").floor("h")
    with ENGINE.begin() as conn:
        places = pipeline.load_places(conn)
        pipeline.update_stations(conn, places, mode="recent", days=3, fetch=FakeAsta(now=now), now=now)
    stations = client.get("/weather/stations").get_json()["features"]
    assert len(stations) == 20 and all(f["properties"]["last_value_mm"] is not None for f in stations)
    report = client.get("/weather/quality?start=2026-10-01&end=2026-11-16").get_json()
    assert set(report["places"]) == {f"alzette-sub-{i}" for i in range(1, 7)}
    # No AOI module in this stand-in: a clear 404, not a crash.
    answer = client.get("/weather/aoi")
    assert answer.status_code == 404 and "AOI" in answer.get_json()["message"]
    assert client.get("/weather/status").get_json()["stations"]["count"] == 20
    default = client.get("/weather/series?start=2026-11-01&end=2026-11-02").get_json()
    assert default["variable"] == "rain_best"


def test_a_days_rain_opens_in_terria(client):
    from weather_fakes import FakeAsta  # pylint: disable=import-outside-toplevel
    now = pd.Timestamp("2026-11-20 10:00", tz="UTC")
    with ENGINE.begin() as conn:
        pipeline.update_stations(conn, pipeline.load_places(conn), mode="recent", days=12,
                                 fetch=FakeAsta(now=now), now=now)
    drawn = client.post("/weather/map/day", json={"date": "2026-11-12"})
    assert drawn.status_code == 200 and drawn.get_json()["status"] in ("ready", "cached")
    assert client.post("/weather/map/day", json={"date": "2026-11-12"}).get_json()["status"] == "cached"
    assert client.post("/weather/map/day", json={"date": "2024-01-01"}).status_code == 404
    assert client.post("/weather/map/day", json={}).status_code == 400
    init = client.get("/weather/terria/rain/2026-11-12.json").get_json()
    items = init["catalog"][0]["members"]
    assert [i["layers"] for i in items] == ["weather_rain_areas", "weather_rain_map"]
    assert items[0]["startTime"] == "2026-11-11T23:00:00Z" and items[0]["stopTime"] == "2026-11-12T22:59:59Z"
    assert items[0]["url"].endswith("/geoserver/weather/wms") and init["workbench"] == [i["id"] for i in items]
    assert items[0]["getCapabilitiesUrl"] == "http://localhost/weather/wms/2026-11-12/capabilities.xml"
    old = client.get("/weather/terria/rain/2024-01-01.json").get_json()
    assert [i["layers"] for i in old["catalog"][0]["members"]] == ["weather_rain_areas"], "no map without stations"


def test_the_days_capabilities_come_from_geoserver_narrowed(client, monkeypatch):
    import requests  # pylint: disable=import-outside-toplevel
    from test_weather_map import CAPS_130  # pylint: disable=import-outside-toplevel

    asked = []

    class Answer:
        status_code, text = 200, CAPS_130

    def fake_get(url, timeout=None, params=None):
        asked.append((url, params))
        return Answer()

    monkeypatch.setattr(requests, "get", fake_get)
    monkeypatch.setenv("GEOSERVER_INTERNAL_HOST", "http://geoserver")
    monkeypatch.setenv("GEOSERVER_INTERNAL_PORT", "8080")
    answer = client.get("/weather/wms/2026-11-26/capabilities.xml")
    assert answer.status_code == 200 and answer.mimetype == "text/xml"
    assert asked[0][0] == "http://geoserver:8080/geoserver/weather/wms" and asked[0][1]["request"] == "GetCapabilities"
    assert b"2026-11-25T23:00:00.000Z/2026-11-26T22:00:00.000Z/PT1H" in answer.data
    assert b"2001-12-31" not in answer.data
    assert client.get("/weather/wms/not-a-day/capabilities.xml").status_code == 400


def test_the_latest_and_period_descriptions(client, monkeypatch):
    import requests  # pylint: disable=import-outside-toplevel
    from test_weather_map import CAPS_130  # pylint: disable=import-outside-toplevel

    class Answer:
        status_code, text = 200, CAPS_130

    monkeypatch.setattr(requests, "get", lambda url, timeout=None, params=None: Answer())
    latest = client.get("/weather/wms/latest/capabilities.xml")
    assert latest.status_code == 200 and b'name="time"' not in latest.data
    period = client.get("/weather/wms/period/capabilities.xml?start=2026-11-26T00:00:00Z&end=2026-11-27T00:00:00Z")
    assert period.status_code == 200
    assert b"2026-11-26T00:00:00.000Z/2026-11-26T23:00:00.000Z/PT1H" in period.data
    assert client.get("/weather/wms/period/capabilities.xml?start=2026-11-26T00:00:00Z").status_code == 400
    assert client.get("/weather/wms/period/capabilities.xml?start=2026-11-26&end=2026-11-20").status_code == 400


def test_other_modules_can_prepare_the_map(client):
    from eddie_weather import blueprint as weather_blueprint  # pylint: disable=import-outside-toplevel
    from weather_fakes import FakeAsta  # pylint: disable=import-outside-toplevel
    now = pd.Timestamp("2026-11-20 10:00", tz="UTC")
    with ENGINE.begin() as conn:
        pipeline.update_stations(conn, pipeline.load_places(conn), mode="recent", days=12,
                                 fetch=FakeAsta(now=now), now=now)
    report = weather_blueprint.prepare_map("2026-11-13T00:00:00Z", "2026-11-14T00:00:00Z", "2026-11-13")
    assert report["status"] in ("ready", "cached") and report["timestamps"] == 24
    assert weather_blueprint.prepare_map("2024-01-01T00:00:00Z", "2024-01-02T00:00:00Z", "2024-01-01")["status"] == "no_data"


def test_the_falling_rain_numbers_come_from_the_map(client):
    from weather_fakes import FakeAsta  # pylint: disable=import-outside-toplevel
    now = pd.Timestamp("2026-11-20 10:00", tz="UTC")
    with ENGINE.begin() as conn:
        pipeline.update_stations(conn, pipeline.load_places(conn), mode="recent", days=12,
                                 fetch=FakeAsta(now=now), now=now)
    day = client.get("/weather/map/cells.json?start=2026-11-11T23:00Z&end=2026-11-12T23:00Z")
    body = day.get_json()
    assert day.status_code == 200 and len(body["hours"]) == 24 and body["cells"]["lon"]
    assert body["hours"][0]["time"] == "2026-11-11T23:00:00+00:00"
    live = client.get("/weather/map/cells.json?latest=2").get_json()
    assert len(live["hours"]) == 2 and live["status"] == "ready"
    assert client.get("/weather/map/cells.json?start=2024-01-01T00:00Z&end=2024-01-02T00:00Z").status_code == 404
    assert client.get("/weather/map/cells.json?start=2026-11-01T00:00Z&end=2026-11-09T00:00Z").status_code == 400
    assert client.get("/weather/map/cells.json").status_code == 400


def test_a_replay_gets_the_station_map_or_the_model_rain_day_by_day(client):
    from weather_fakes import TODAY, FakeAsta, FakeOpenMeteo  # pylint: disable=import-outside-toplevel
    from eddie_weather import blueprint as weather_blueprint  # pylint: disable=import-outside-toplevel
    now = pd.Timestamp("2026-11-20 10:00", tz="UTC")
    with ENGINE.begin() as conn:
        places = pipeline.load_places(conn)
        pipeline.update_stations(conn, places, mode="recent", days=12, fetch=FakeAsta(now=now), now=now)
        pipeline.fetch_archive(conn, places, dt.date(2024, 10, 9), dt.date(2024, 10, 12), fetch=FakeOpenMeteo(), today=TODAY)
    old = weather_blueprint.prepare_rain_period(["2024-10-10", "2024-10-11"])
    assert old["station_days"] == [] and old["model_days"] == ["2024-10-10", "2024-10-11"] and old["hours"] == 48
    recent = weather_blueprint.prepare_rain_period(["2026-11-13", "2026-11-14"])
    assert recent["station_days"] == ["2026-11-13", "2026-11-14"] and recent["model_days"] == []
    with ENGINE.connect() as conn:
        assert db.grid_hours(conn, pd.Timestamp("2026-11-13", tz="UTC"), pd.Timestamp("2026-11-15", tz="UTC")) == 48
    nothing = weather_blueprint.prepare_rain_period(["1990-01-01"])
    assert nothing["station_days"] == [] and nothing["model_days"] == []
    with pytest.raises(ValueError):
        weather_blueprint.prepare_rain_period([f"2024-10-{d:02d}" for d in range(1, 32)] + ["2024-11-01"])


def test_the_rain_is_shown_for_the_section_and_upstream_or_the_whole_basin(client, monkeypatch):
    from shapely.geometry import box  # pylint: disable=import-outside-toplevel
    from eddie_weather import blueprint as weather_blueprint, tasks  # pylint: disable=import-outside-toplevel
    from weather_fakes import TODAY  # pylint: disable=import-outside-toplevel
    scope = types.SimpleNamespace(reach_id="alzette_035000_050000", variant_key="watersheds", degraded=False)
    monkeypatch.setattr(tasks, "_aoi_area_lonlat", lambda: (box(6.13, 49.45, 6.29, 49.75), scope))
    weather_blueprint._AREA_CACHE.clear()
    with ENGINE.begin() as conn:
        places = pipeline.load_places(conn)
        pipeline.fetch_archive(conn, places, dt.date(2024, 10, 9), dt.date(2024, 10, 11), fetch=FakeOpenMeteo(), today=TODAY)

    area = client.get("/weather/rain-area.json").get_json()
    assert area["mode"] == "upstream" and area["label"] == "Alzette km 35–50 and upstream"
    assert area["section"] == ["alzette-sub-3", "alzette-sub-4"] and len(area["places"]) == 4
    assert area["cql"] == "place_id IN ('alzette-sub-1','alzette-sub-2','alzette-sub-3','alzette-sub-4')"
    day = "start=2024-10-09T22:00Z&end=2024-10-10T22:00Z"
    upstream = client.get(f"/weather/map/cells.json?{day}&area={area['key']}").get_json()
    assert upstream["area"]["key"] == area["key"]

    chosen = client.post("/weather/rain-area.json", json={"mode": "basin"}).get_json()
    assert chosen["mode"] == "basin" and chosen["places"] is None and chosen["cql"] is None
    whole = client.get(f"/weather/map/cells.json?{day}&area=basin").get_json()
    assert len(whole["cells"]["lon"]) > len(upstream["cells"]["lon"]) and whole["area"]["label"] == "whole basin"
    assert client.post("/weather/rain-area.json", json={"mode": "x"}).status_code == 400

    # Without the AOI module the whole basin is shown, and the answer says why.
    client.post("/weather/rain-area.json", json={"mode": "upstream"})
    def missing():
        raise ImportError("No module named 'eddie_aoi'")
    monkeypatch.setattr(tasks, "_aoi_area_lonlat", missing)
    weather_blueprint._AREA_CACHE.clear()
    fallback = client.get("/weather/rain-area.json").get_json()
    assert fallback["mode"] == "upstream" and fallback["places"] is None and "eddie_aoi" in fallback["note"]
