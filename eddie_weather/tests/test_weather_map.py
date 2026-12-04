"""The map of measured rain: one fixed 1 km grid shared with the areas' values, and its GeoServer layers."""

import datetime as dt
import xml.etree.ElementTree as ET

import numpy as np
import pandas as pd
import pytest
import sqlalchemy as sa
from shapely.geometry import box

from eddie_weather import catchment, db, geoserver, pipeline
from weather_fakes import NETWORK, FakeAsta, nested_catchments


@pytest.fixture
def conn():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        db.ensure_tables(connection)
        yield connection


@pytest.fixture
def places(conn):
    return pipeline.setup_places(conn, nested_catchments())


def sites(*ids):
    rows = [s for s in NETWORK if s[0] in ids] if ids else NETWORK
    return pd.DataFrame({"station_id": [s[0] for s in rows], "name": [s[1] for s in rows],
                         "lon": [s[2] for s in rows], "lat": [s[3] for s in rows]})


def test_the_grid_is_fixed_and_its_cells_never_overlap():
    west, east = box(6.0, 49.5, 6.1, 49.6), box(6.1, 49.5, 6.25, 49.6)
    both = catchment.basin_grid({"w": west, "e": east})
    assert not both["cell_id"].duplicated().any()
    alone = catchment.basin_grid({"e": east})
    # The same cell has the same id and place whatever else is in the grid.
    shared = both[both["place_id"] == "e"].set_index("cell_id")
    assert set(shared.index) == set(alone["cell_id"])
    assert np.allclose(shared.loc[alone["cell_id"], ["west", "south"]].to_numpy(), alone[["west", "south"]].to_numpy())
    # Cells of about 1 km, edge to edge.
    dlon, dlat = catchment.grid_steps()
    assert dlat * 111.2 == pytest.approx(1.0) and dlon * 111.2 * np.cos(np.radians(49.65)) == pytest.approx(1.0)
    assert len(both) == pytest.approx(catchment.area_km2(box(6.0, 49.5, 6.25, 49.6)), rel=0.1)
    tiny = catchment.basin_grid({"t": box(6.0001, 49.5001, 6.0002, 49.5002)})
    assert len(tiny) == 1, "an area smaller than a cell still gets its cell"


def test_an_areas_value_is_the_mean_of_its_map_cells():
    areas = {"w": box(6.0, 49.5, 6.1, 49.6), "e": box(6.1, 49.5, 6.25, 49.6)}
    stations = sites()
    built = catchment.StationAreas.build(areas, stations)
    rng = np.random.default_rng(3)
    data = rng.gamma(0.7, 1.5, (6, len(stations)))
    data[rng.random(data.shape) < 0.3] = np.nan  # silent stations, a different set each hour
    values = pd.DataFrame(data, columns=stations["station_id"],
                          index=pd.date_range("2026-07-14", periods=6, freq="h", tz="UTC"))
    rain, cover = built.average(values, min_coverage=0.0)
    cells, used = built.cell_values(values)
    for name in areas:
        mine = list(built.cells.loc[built.cells["place_id"] == name, "cell_id"])
        expected = cells[mine].mean(axis=1, skipna=True)
        share = cells[mine].notna().mean(axis=1)
        assert np.allclose(rain[name].to_numpy(), expected.to_numpy(), equal_nan=True)
        assert np.allclose(cover[name].to_numpy(), share.to_numpy())
    assert (used.to_numpy() <= 5).all()
    assert ((used.to_numpy() == 0) == cells.isna().to_numpy()).all(), "no value exactly where under 3 stations"


def test_fewer_than_three_stations_draw_nothing():
    built = catchment.StationAreas.build({"a": box(6.0, 49.5, 6.1, 49.55)}, sites(NETWORK[5][0], NETWORK[6][0]))
    values = pd.DataFrame({NETWORK[5][0]: [2.0], NETWORK[6][0]: [4.0]},
                          index=pd.DatetimeIndex([pd.Timestamp("2026-07-14 12:00", tz="UTC")]))
    cells, used = built.cell_values(values)
    assert cells.isna().all().all() and (used.to_numpy() == 0).all()


def test_a_luxembourg_day_has_23_24_or_25_hours():
    for day, hours in (("2026-03-29", 23), ("2026-07-14", 24), ("2026-10-25", 25)):
        start, end = pipeline.local_day(day)
        assert (end - start) == pd.Timedelta(hours=hours)
    assert pipeline.local_day("2026-07-14")[0] == pd.Timestamp("2026-07-13 22:00", tz="UTC")


def _stations(conn, places, now):
    fake = FakeAsta(now=now)
    pipeline.update_stations(conn, places, mode="recent", days=12, fetch=fake, now=now)


def test_a_day_is_drawn_once_then_served_and_a_day_without_stations_says_so(conn, places):
    now = pd.Timestamp("2026-11-20 10:00", tz="UTC")
    _stations(conn, places, now)
    first = pipeline.prepare_grid_day(conn, places, "2026-11-10")
    assert first["status"] == "ready" and first["timestamps"] == 24
    assert first["start"] == "2026-11-09T23:00:00+00:00"
    again = pipeline.prepare_grid_day(conn, places, "2026-11-10")
    assert again["status"] == "cached" and again["timestamps"] == 24
    empty = pipeline.prepare_grid_day(conn, places, "2025-01-10")
    assert empty["status"] == "no_data" and "366 days" in empty["message"]
    # The map and the stored measured rain of the areas agree, cell mean = area value.
    start, end = pipeline.local_day("2026-11-10")
    grid = db.read_grid_values(conn, start, end)
    cells = pd.DataFrame(conn.execute(sa.select(db.grid_cells_table)).mappings().all())
    merged = grid.merge(cells[["cell_id", "place_id"]], on="cell_id")
    measured = db.read_values(conn, places.names, "rain_measured", "hour", start, end)
    checked = 0
    for (place, time), group in merged.groupby(["place_id", "time_utc"]):
        cover = len(group) / (cells["place_id"] == place).sum()
        row = measured[(measured["place_id"] == place) & (measured["time_utc"] == time)]
        if cover >= catchment.STATION_MIN_COVERAGE:
            assert row["value"].iloc[0] == pytest.approx(group["rain_mm"].mean(), abs=2e-3)
            checked += 1
    assert checked >= 24, "the areas the stations cover were compared"


def test_recent_days_follow_the_stations_and_old_ones_are_trimmed_unless_asked_for(conn, places):
    now = pd.Timestamp("2026-11-20 10:00", tz="UTC")
    _stations(conn, places, now)
    recent = db.read_grid_values(conn, now - pd.Timedelta(days=8), now + pd.Timedelta(hours=1))
    assert recent["time_utc"].min() >= now - pd.Timedelta(days=pipeline.GRID_RECENT_DAYS)
    pipeline.prepare_grid_day(conn, places, "2026-11-09")  # asked for: kept
    pipeline.prepare_grid_day(conn, places, "2026-11-10")
    db.mark_job(conn, pipeline.GRID_JOB, "2026-11-10", "done")
    conn.execute(db.jobs_table.update().where(db.jobs_table.c.chunk == "2026-11-10")
                 .values(updated_at=dt.datetime(2026, 8, 1, tzinfo=dt.timezone.utc)))  # asked long ago
    removed = pipeline.trim_grid(conn, now)
    assert removed > 0
    assert db.grid_hours(conn, *pipeline.local_day("2026-11-09")) == 24
    # The old day is gone, but for the two hours beside the kept day (its margin for a UTC day).
    assert db.grid_hours(conn, *pipeline.local_day("2026-11-10")) == 2


class FakeGeoServer:
    """Answers the REST calls like GeoServer: things exist once created."""

    def __init__(self, fail_on=None):
        self.things, self.calls, self.fail_on = set(), [], fail_on

    class Response:
        def __init__(self, code, text=""):
            self.status_code, self.text = code, text

    def _record(self, method, url, data=None):
        self.calls.append((method, url, data))
        if self.fail_on and self.fail_on in url and method != "GET":
            return self.Response(500, "boom")
        return None

    def get(self, url, auth=None):
        self._record("GET", url)
        return self.Response(200 if url.rsplit(".json", 1)[0] in self.things else 404)

    def post(self, url, auth=None, headers=None, data=None):
        failed = self._record("POST", url, data)
        if failed:
            return failed
        name = ET.fromstring(data).findtext("name")
        self.things.add(f"{url}/{name}")
        return self.Response(201)

    def put(self, url, auth=None, headers=None, data=None):
        return self._record("PUT", url, data) or self.Response(200)


def test_the_layers_are_published_with_a_time_dimension_and_colours_then_kept_up_to_date():
    fake = FakeGeoServer()
    first = geoserver.publish(fake, "http://gs/rest", ("admin", "pw"), "db PostGIS")
    assert first == {"eddie_weather_rain_map": "created", "eddie_weather_rain_areas": "created",
                     db.RAIN_MAP_VIEW: "created", db.RAIN_AREAS_VIEW: "created",
                     db.RAIN_MAP_AOI_VIEW: "created", db.RAIN_AREAS_AOI_VIEW: "created"}
    created = [data for method, url, data in fake.calls if method == "POST" and "featuretypes" in url]
    assert all("db%20PostGIS" in url for method, url, _ in fake.calls if "featuretypes" in url)
    for body in created:
        info = ET.fromstring(body).find("metadata/entry/dimensionInfo")
        assert info.findtext("attribute") == "time_utc" and info.findtext("presentation") == "DISCRETE_INTERVAL"
        assert info.findtext("resolution") == "3600000" and info.findtext("nearestMatchEnabled") == "true"
    styles = [data for method, url, data in fake.calls if method == "PUT" and url.startswith("http://gs/rest/layers/")]
    assert {ET.fromstring(d).findtext("defaultStyle/name") for d in styles} == set(geoserver.STYLES)
    again = geoserver.publish(fake, "http://gs/rest", ("admin", "pw"), "db PostGIS")
    assert set(again.values()) == {"updated"}


def test_the_styles_are_valid_sld_with_a_class_per_rain_band():
    for name, sld in geoserver.STYLES.items():
        root = ET.fromstring(sld.encode("utf-8"))
        rules = root.findall(".//{http://www.opengis.net/sld}Rule")
        assert len(rules) == len(geoserver.RAIN_CLASSES) + 1  # and the dry rule
        titles = [r.findtext("{http://www.opengis.net/sld}Title") for r in rules]
        assert titles[0].startswith("Dry") and titles[1].startswith("Very light") and titles[-1].startswith("Extreme")
        # Dry is painted, faintly: GeoServer answers a click only where its style paints.
        dry_opacity = rules[0].find(".//{http://www.opengis.net/sld}CssParameter[@name='fill-opacity']").text
        assert 0 < float(dry_opacity) < 0.1


def test_a_geoserver_error_says_what_failed():
    with pytest.raises(RuntimeError, match="the layer weather_rain_map"):
        geoserver.publish(FakeGeoServer(fail_on="featuretypes"), "http://gs/rest", ("a", "b"), "db PostGIS")


CAPS_130 = """<?xml version="1.0" encoding="UTF-8"?><WMS_Capabilities version="1.3.0" xmlns:xlink="http://www.w3.org/1999/xlink">
<Capability><Request><GetMap><DCPType><HTTP><Get><OnlineResource xlink:href="http://geoserver:8080/geoserver/weather/ows?SERVICE=WMS&amp;"/></Get></HTTP></DCPType></GetMap></Request>
<Layer><Layer queryable="1"><Name>weather_rain_areas</Name>
<Dimension name="time" default="2026-12-04T22:00:00.000Z" units="ISO8601" nearestValue="1">2001-12-31T23:00:00.000Z/2026-12-04T22:00:00.000Z/PT1H</Dimension>
<Style><LegendURL><OnlineResource xlink:href="http://geoserver:8080/geoserver/weather/ows?request=GetLegendGraphic"/></LegendURL></Style>
</Layer><Layer queryable="1"><Name>weather_rain_map</Name>
<Dimension name="elevation" units="EPSG:5030">0,100</Dimension>
<Dimension name="time" default="2026-11-28T05:00:00.000Z" units="ISO8601">2026-11-21T00:00:00.000Z/2026-11-28T05:00:00.000Z/PT1H</Dimension>
</Layer></Layer></Capability></WMS_Capabilities>"""

CAPS_111 = """<WMT_MS_Capabilities version="1.1.1"><Layer><Name>weather_rain_areas</Name>
<Dimension name="time" units="ISO8601"/>
<Extent name="time" default="2026-12-04T22:00:00.000Z">2001-12-31T23:00:00.000Z/2026-12-04T22:00:00.000Z/PT1H</Extent>
</Layer></WMT_MS_Capabilities>"""


def test_terria_gets_the_days_hours_only():
    start, end = pipeline.local_day("2026-11-26")
    out = geoserver.day_capabilities(CAPS_130, start, end, "http://geoserver:8080/geoserver",
                                     "http://localhost:8088/geoserver")
    root = ET.fromstring(out.encode("utf-8"))
    times = [d for d in root.iter("Dimension") if d.get("name") == "time"]
    assert len(times) == 2
    for d in times:
        assert d.text == "2026-11-25T23:00:00.000Z/2026-11-26T22:00:00.000Z/PT1H"
        assert d.get("default") == "2026-11-25T23:00:00.000Z"
    assert [d.text for d in root.iter("Dimension") if d.get("name") == "elevation"] == ["0,100"]
    assert "geoserver:8080" not in out and out.count("http://localhost:8088/geoserver/weather/ows") == 2
    # The day of a clock change has 25 hours; WMS 1.1.1's empty <Dimension/> is left alone.
    start, end = pipeline.local_day("2026-10-25")
    old = geoserver.day_capabilities(CAPS_111, start, end)
    assert '<Dimension name="time" units="ISO8601"/>' in old
    extent = ET.fromstring(old).find(".//Extent")
    assert extent.text == "2026-10-24T22:00:00.000Z/2026-10-25T22:00:00.000Z/PT1H"


def test_the_aoi_gets_the_latest_measured_rain_over_its_area(conn, places):
    now = pd.Timestamp("2026-11-20 10:00", tz="UTC")
    _stations(conn, places, now)
    area = box(6.0, 49.5, 6.15, 49.6)
    report = pipeline.aoi_rain(conn, places, area)
    latest = db.last_station_time(conn)
    assert report["status"] == "success" and report["timestamp"] == latest.isoformat()
    cells = pd.DataFrame(conn.execute(sa.select(db.grid_cells_table)).mappings().all())
    # Every cell reaching into the area, weighted by its part inside it (2026-12-02).
    inside = cells[(cells["east"] > 6.0) & (cells["west"] < 6.15) & (cells["north"] > 49.5) & (cells["south"] < 49.6)]
    assert report["cells"] == len(inside) > 0
    share = {r.cell_id: box(r.west, r.south, r.east, r.north).intersection(area).area
             / box(r.west, r.south, r.east, r.north).area for r in inside.itertuples()}
    values = db.read_grid_values(conn, latest, latest + pd.Timedelta(hours=1))
    mine = values[values["cell_id"].isin(set(inside["cell_id"]))]
    assert report["cells_with_value"] == len(mine)
    weights = mine["cell_id"].map(share)
    assert report["mean_mm"] == pytest.approx(round((mine["rain_mm"] * weights).sum() / weights.sum(), 2))
    # An older hour the map no longer holds is drawn on demand.
    old = latest - pd.Timedelta(days=10)
    db.delete_grid_hours(conn, latest)
    assert db.grid_hours(conn, old, old + pd.Timedelta(hours=1)) == 0
    again = pipeline.aoi_rain(conn, places, area, hour=old)
    assert again["timestamp"] == old.isoformat() and again["cells_with_value"] > 0


def test_the_aoi_without_stations_says_so(conn, places):
    report = pipeline.aoi_rain(conn, places, box(6.0, 49.5, 6.15, 49.6))
    assert report["status"] == "no_data" and report["cells"] == 0


def test_the_latest_description_has_no_time():
    out = geoserver.latest_capabilities(CAPS_130, "http://geoserver:8080/geoserver", "http://localhost:8088/geoserver")
    root = ET.fromstring(out.encode("utf-8"))
    assert [d.get("name") for d in root.iter("Dimension")] == ["elevation"]
    assert "geoserver:8080" not in out
    old = geoserver.latest_capabilities(CAPS_111)
    assert "time" not in old and "<Name>weather_rain_areas</Name>" in old


def test_a_utc_day_is_drawn_and_kept_like_a_local_one(conn, places):
    now = pd.Timestamp("2026-11-20 10:00", tz="UTC")
    _stations(conn, places, now)
    start, end = pd.Timestamp("2026-11-10 00:00", tz="UTC"), pd.Timestamp("2026-11-11 00:00", tz="UTC")
    report = pipeline.prepare_grid_period(conn, places, start, end, "2026-11-10")
    assert report["status"] == "ready" and report["timestamps"] == 24 and report["date"] == "2026-11-10"
    assert pipeline.prepare_grid_period(conn, places, start, end, "2026-11-10")["status"] == "cached"
    pipeline.trim_grid(conn, now)
    assert db.grid_hours(conn, start, end) == 24, "the UTC day of a day asked for is kept"


def test_the_falling_rain_gets_the_cells_once_and_only_the_wet_ones_per_hour(conn, places):
    now = pd.Timestamp("2026-11-20 10:00", tz="UTC")
    _stations(conn, places, now)
    start, end = pipeline.local_day("2026-11-10")
    report = pipeline.rain_cells(conn, places, start, end)
    assert report["status"] in ("ready", "cached") and len(report["hours"]) == 24
    cells = pd.DataFrame(conn.execute(sa.select(db.grid_cells_table).order_by(db.grid_cells_table.c.cell_id))
                         .mappings().all())
    assert len(report["cells"]["lon"]) == len(cells) == len(report["cells"]["lat"])
    grid = db.read_grid_values(conn, start, end)
    wet_total = 0
    for hour in report["hours"]:
        assert hour["measured"] and len(hour["i"]) == len(hour["mm"])
        assert all(v >= pipeline.RAIN_CELLS_MIN_MM for v in hour["mm"])
        stored = grid[(grid["time_utc"] == pd.Timestamp(hour["time"])) & (grid["rain_mm"] >= 0.1)]
        assert len(hour["i"]) == len(stored)
        for i, mm in zip(hour["i"][:5], hour["mm"][:5]):
            cell = cells["cell_id"].iloc[i]
            assert mm == pytest.approx(stored.set_index("cell_id").loc[cell, "rain_mm"], abs=0.05)
            assert report["cells"]["lon"][i] == pytest.approx(cells["lon"].iloc[i], abs=1e-5)
        wet_total += len(hour["i"])
    assert wet_total > 0, "the fake stations measured rain that day"
    # A day not drawn yet is drawn; a period too long or without stations says so.
    other = pipeline.rain_cells(conn, places, *pipeline.local_day("2026-11-11"))
    assert other["status"] == "ready" and len(other["hours"]) == 24
    with pytest.raises(ValueError):
        pipeline.rain_cells(conn, places, start, start + pd.Timedelta(days=4))
    empty = pipeline.rain_cells(conn, places, *pipeline.local_day("2025-01-10"))
    assert empty["status"] == "no_data" and empty["hours"] == [] and empty["cells"] is None


def test_the_live_falling_rain_gets_the_newest_hours(conn, places):
    assert pipeline.rain_cells(conn, places, latest=3)["status"] == "no_data"
    now = pd.Timestamp("2026-11-20 10:00", tz="UTC")
    _stations(conn, places, now)
    newest = db.last_station_time(conn)
    db.delete_grid_hours(conn, newest + pd.Timedelta(hours=1))  # the map lost them: drawn again
    report = pipeline.rain_cells(conn, places, latest=3)
    assert [h["time"] for h in report["hours"]] == [(newest - pd.Timedelta(hours=k)).isoformat() for k in (2, 1, 0)]
    assert all(h["measured"] for h in report["hours"])
    assert report["end"] == (newest + pd.Timedelta(hours=1)).isoformat()


def test_hours_the_stations_do_not_cover_fall_from_the_model_rain_of_each_sub_catchment(conn, places):
    from weather_fakes import TODAY, FakeOpenMeteo  # pylint: disable=import-outside-toplevel
    pipeline.fetch_archive(conn, places, dt.date(2024, 10, 9), dt.date(2024, 10, 11), fetch=FakeOpenMeteo(), today=TODAY)
    start, end = pipeline.local_day("2024-10-10")
    report = pipeline.rain_cells(conn, places, start, end)
    assert report["status"] == "model" and report["hours_by_source"] == {"stations": 0, "model": 24, "none": 0, "forecast": 0}
    assert report["cells"]["lon"], "the cells are drawn from the sub-catchments when none are stored"
    cells = pd.DataFrame(conn.execute(sa.select(db.grid_cells_table).order_by(db.grid_cells_table.c.cell_id))
                         .mappings().all())
    best = db.wide(db.read_values(conn, places.names, "rain_best", "hour", start, end), places.names)
    wet_hours = 0
    for hour in report["hours"]:
        assert hour["source"] == "model" and hour["quality"] == db.FINAL and not hour["measured"]
        time = pd.Timestamp(hour["time"])
        by_cell = dict(zip(hour["i"], hour["mm"]))
        for place in places.names:
            mine = [i for i, cell_place in enumerate(cells["place_id"]) if cell_place == place]
            value = best.loc[time, place]
            if value >= pipeline.RAIN_CELLS_MIN_MM:
                assert all(by_cell[i] == pytest.approx(value, abs=0.05) for i in mine), "one value per sub-catchment"
            else:
                assert not any(i in by_cell for i in mine), "a dry sub-catchment gets no drops"
        wet_hours += bool(hour["i"])
    assert wet_hours > 0


def test_a_period_crossing_the_stations_first_day_mixes_both_sources(conn, places):
    from weather_fakes import TODAY, FakeOpenMeteo  # pylint: disable=import-outside-toplevel
    now = pd.Timestamp("2026-11-20 10:00", tz="UTC")
    _stations(conn, places, now)
    first = pd.Timestamp(db.read_station_values(conn, "rain").index.min())
    pipeline.fetch_archive(conn, places, (first - pd.Timedelta(days=1)).date(), first.date(), fetch=FakeOpenMeteo(),
                           today=TODAY)
    report = pipeline.rain_cells(conn, places, first - pd.Timedelta(hours=6), first + pd.Timedelta(hours=6))
    sources = [h["source"] for h in report["hours"]]
    assert report["status"] == "mixed"
    assert sources[:6] == ["model"] * 6 and sources[6:] == ["stations"] * 6


def test_a_section_shows_its_sub_catchments_and_everything_upstream(conn, places):
    # The AOI's precipitation area for a reach crossing sub-catchments 3 and 4 (whole features).
    section = box(6.13, 49.45, 6.29, 49.75)
    members, area = pipeline.section_and_upstream(conn, section)
    assert members == ["alzette-sub-3", "alzette-sub-4"]
    assert area == ["alzette-sub-1", "alzette-sub-2", "alzette-sub-3", "alzette-sub-4"], "upstream first, then the section"
    # A neighbour that only touches the area at its edge is not part of it.
    members, area = pipeline.section_and_upstream(conn, box(6.0501, 49.45, 6.13, 49.75))
    assert members == ["alzette-sub-2"] and area == ["alzette-sub-1", "alzette-sub-2"]
    assert pipeline.section_and_upstream(conn, box(7.0, 49.0, 7.1, 49.1)) == ([], [])


def test_the_falling_rain_keeps_only_the_cells_of_the_area(conn, places):
    # 2026-12-02: the rain is shown only inside the AOI (official watersheds + 500 m along the river):
    # here a narrow band across the basin, which cuts most of its cells.
    from shapely.geometry import LineString  # pylint: disable=import-outside-toplevel
    from weather_fakes import TODAY, FakeOpenMeteo  # pylint: disable=import-outside-toplevel
    pipeline.fetch_archive(conn, places, dt.date(2024, 10, 9), dt.date(2024, 10, 11), fetch=FakeOpenMeteo(), today=TODAY)
    start, end = pipeline.local_day("2024-10-10")
    whole = pipeline.rain_cells(conn, places, start, end)
    band = LineString([(6.02, 49.50), (6.12, 49.62), (6.20, 49.70)]).buffer(0.006)
    cut = pipeline.area_parts(conn, band)
    cells = db.read_area_parts(conn, "none", "cell")
    assert cells.empty
    db.write_area(conn, {"area_key": "k1", "reach_id": "r", "variant_key": "watersheds_500",
                         "area_km2": cut["area_km2"], "geojson": {"type": "Point", "coordinates": [6, 49]}}, cut["parts"])
    assert db.has_area(conn, "k1") and not db.has_area(conn, "k2")
    parts = db.read_area_parts(conn, "k1", "cell")
    assert len(parts) == cut["cells"] > 0
    # The parts add up to the area (the cells cover the band; it lies inside the basin here).
    assert parts["area_km2"].sum() == pytest.approx(cut["area_km2"], rel=0.02)
    assert ((parts["share"] > 0) & (parts["share"] <= 1)).all() and (parts["share"] < 1).any()
    places_cut = db.read_area_parts(conn, "k1", "place")
    assert places_cut["area_km2"].sum() == pytest.approx(cut["area_km2"], rel=0.02)

    shown = pipeline.rain_cells(conn, places, start, end, area=parts)
    assert len(shown["cells"]["lon"]) == len(parts) < len(whole["cells"]["lon"])
    assert len(shown["cells"]["share"]) == len(parts)
    partial = [i for i, share in enumerate(shown["cells"]["share"]) if share < pipeline.FULL_SHARE]
    assert sorted(int(i) for i in shown["cells"]["parts"]) == partial
    ring = shown["cells"]["parts"][str(partial[0])][0][0]
    assert ring[0] == ring[-1] and len(ring) >= 4, "a closed ring of [lon, lat]"
    for hour in shown["hours"]:
        assert all(0 <= i < len(parts) for i in hour["i"])
    # Model hours: each cell keeps the rain of its own sub-catchment.
    by_cell = dict(zip(parts["part_id"], parts["place_id"]))
    assert set(by_cell.values()) <= set(places.names)


def test_an_area_outside_the_basin_has_no_parts(conn, places):
    assert pipeline.area_parts(conn, box(7.0, 49.0, 7.1, 49.1))["cells"] == 0



def test_hours_still_to_come_are_the_forecast(conn, places):
    # 2026-12-03: a date in the next days shows the stored forecast, labelled as such.
    from weather_fakes import FakeOpenMeteo  # pylint: disable=import-outside-toplevel
    now = pd.Timestamp("2026-11-20 10:00", tz="UTC")
    pipeline.update_forecast(conn, places, fetch=FakeOpenMeteo(now=now), now=now)
    start = pd.Timestamp("2026-11-20 00:00", tz="UTC")
    shown = pipeline.rain_cells(conn, places, start, start + pd.Timedelta(hours=24), now=now)
    model = [h for h in shown["hours"] if h["source"] == "model"]
    assert model, "the day has the forecast's rain per sub-catchment"
    assert all(h.get("forecast") is True for h in model if pd.Timestamp(h["time"]) >= now)
    assert not any(h.get("forecast") for h in model if pd.Timestamp(h["time"]) < now)
    assert shown["hours_by_source"]["forecast"] == 14
    later = pipeline.rain_cells(conn, places, start + pd.Timedelta(days=3), start + pd.Timedelta(days=4), now=now)
    assert later["status"] == "model" and all(h["forecast"] for h in later["hours"] if h["source"] == "model")
