"""The 3D bridges over the Alzette (eddie_weather.bridges), on invented data around the real Red Bridge."""

import json
import math

import numpy as np
import pytest

gpd = pytest.importorskip("geopandas")
rasterio = pytest.importorskip("rasterio")
pytest.importorskip("pyproj")

from pyproj import Transformer  # noqa: E402
from rasterio.transform import from_origin  # noqa: E402
from shapely.geometry import LineString, Point  # noqa: E402

from eddie_weather import bridges  # noqa: E402

TO_LUREF = Transformer.from_crs(4326, 2169, always_xy=True)
RB_X, RB_Y = TO_LUREF.transform(bridges.RED_BRIDGE["lon"], bridges.RED_BRIDGE["lat"])
X0 = round(RB_X)
KM_RB = 35.4
OFFSET_M = 47.0  # stands in for the geoid offset of the 3D terrain


def y_of_km(km):
    return RB_Y - (km - KM_RB) * 1000.0  # km grows upstream (south)


def river_x(y):
    return X0 + 15.0 * np.sin(y / 400.0)


def ground(x, y):
    """A valley: 74 m deep at the Red Bridge, 42 m at km 46.3, flat at km 48 (a culvert), 4 m elsewhere."""
    y = np.asarray(y, dtype=float)
    x = np.asarray(x, dtype=float)
    base = 200.0 + 0.5 * (RB_Y - y) / 1000.0
    deep = np.where(np.abs(y - y_of_km(KM_RB)) < 800, 74.0,
                    np.where(np.abs(y - y_of_km(46.3)) < 400, 42.0, 4.0))
    flat = np.abs(y - y_of_km(48.0)) < 150
    dx = np.abs(x - river_x(y))
    bank = np.where(flat, 0.0, np.minimum(dx, 5.0) / 5.0)
    deep = np.where(flat, 0.0, deep)
    return base + bank + deep * (1.0 - np.exp(-(np.maximum(dx - 5.0, 0.0) / 80.0) ** 2))


def road(name, fclass, x0, x1, y, osm, bridge="T", tunnel="F"):
    return dict(osm_id=osm, code=5113, fclass=fclass, name=name, ref=None, oneway="B", maxspeed=0,
                layer="1", bridge=bridge, tunnel=tunnel, geometry=LineString([(x0, y), (x1, y)]))


@pytest.fixture(scope="module")
def data(tmp_path_factory):
    folder = tmp_path_factory.mktemp("bridges")
    kms = np.round(np.arange(30.0, 50.001, 0.1), 1)
    markers = gpd.GeoDataFrame({"TOPONYME": "Alzette", "KILO_KM": kms},
                               geometry=[Point(X0, y_of_km(k)) for k in kms], crs=2169)
    markers.to_file(folder / "km.gpkg", layer=bridges.KM_LAYER, driver="GPKG")
    ys = np.linspace(y_of_km(50), y_of_km(30), 2000)
    river = LineString([(river_x(y), y) for y in ys])
    gpd.GeoDataFrame({"osm_id": ["1"], "code": [8101], "fclass": ["river"], "width": [0], "name": ["Alzette"]},
                     geometry=[river], crs=2169).to_crs(4326).to_file(folder / "osm.gpkg", layer=bridges.WATERWAYS_LAYER)
    ya, ym, yl, yc = y_of_km(KM_RB), y_of_km(46.3), y_of_km(45.0), y_of_km(48.0)
    roads = [
        # The Red Bridge: two carriageways, a footway and a cycleway side by side (and the tram below)
        road("Pont Grande-Duchesse Charlotte", "primary", X0 - 178, X0 + 178, ya + 5, "10"),
        road("Pont Grande-Duchesse Charlotte", "primary", X0 + 178, X0 - 178, ya - 5, "11"),
        road("Pont Grande-Duchesse Charlotte", "footway", X0 - 178, X0 + 178, ya + 11, "12"),
        road("Pont Grande-Duchesse Charlotte", "cycleway", X0 - 178, X0 + 178, ya - 11, "13"),
        # A long bridge cut into three OSM pieces: over the west bank, the river, the east bank.
        road("Autoroute de Trèves", "motorway", river_x(ym) - 140, river_x(ym) - 40, ym, "20"),
        road("Autoroute de Trèves", "motorway", river_x(ym) - 40, river_x(ym) + 40, ym, "21"),
        road("Autoroute de Trèves", "motorway", river_x(ym) + 40, river_x(ym) + 140, ym, "22"),
        road("Autoroute de Trèves", "motorway", river_x(ym) + 140, river_x(ym) + 400, ym, "23", bridge="F"),
        road("Rue basse", "residential", river_x(yl) - 15, river_x(yl) + 15, yl, "30"),
        road("Culvert", "track", river_x(yc) - 6, river_x(yc) + 6, yc, "40"),
        road("Not a bridge", "residential", river_x(yl + 300) - 20, river_x(yl + 300) + 20, yl + 300, "50", bridge="F"),
        road("Tunnel", "primary", X0 - 30, X0 + 30, y_of_km(47.0), "60", tunnel="T"),
    ]
    gpd.GeoDataFrame(roads, crs=2169).to_crs(4326).to_file(folder / "osm.gpkg", layer=bridges.ROADS_LAYER)
    rails = [dict(osm_id="70", code=6103, fclass="tram", name="Pont Grande-Duchesse Charlotte", layer="1",
                  bridge="T", tunnel="F", geometry=LineString([(X0 - 178, ya), (X0 + 178, ya)]))]
    gpd.GeoDataFrame(rails, crs=2169).to_crs(4326).to_file(folder / "osm.gpkg", layer=bridges.RAILWAYS_LAYER)
    res = 5.0
    xmin, ymax = X0 - 1200.0, y_of_km(30) + 300
    nx, ny = int(2400 / res), int((y_of_km(30) - y_of_km(50) + 600) / res)
    yy = ymax - (np.arange(ny) + 0.5) * res
    xx = xmin + (np.arange(nx) + 0.5) * res
    grid = ground(xx[None, :], yy[:, None]).astype("float32")
    with rasterio.open(folder / "dem.tif", "w", driver="GTiff", width=nx, height=ny, count=1, dtype="float32",
                       crs="EPSG:2169", transform=from_origin(xmin, ymax, res, res), nodata=-9999) as dem:
        dem.write(grid, 1)
    return folder


@pytest.fixture(scope="module")
def made(data, tmp_path_factory):
    out = tmp_path_factory.mktemp("out")
    saved = (bridges.OSM_GPKG, bridges.KM_GPKG, bridges.DEM, bridges.terrain_offset)
    bridges.OSM_GPKG, bridges.KM_GPKG, bridges.DEM = data / "osm.gpkg", data / "km.gpkg", data / "dem.tif"
    bridges.terrain_offset = lambda: (lambda x, y: np.full(np.shape(x), OFFSET_M))
    try:
        assert bridges.main([str(out)]) == 0
    finally:
        bridges.OSM_GPKG, bridges.KM_GPKG, bridges.DEM, bridges.terrain_offset = saved
    with open(out / "bridges_3d.json", encoding="utf-8") as f:
        return out, json.load(f)


def by_name(result, text):
    return [b for b in result["bridges"] if text in b["name"]]


def test_only_bridges_crossing_the_river_are_found(made):
    out, result = made
    names = " | ".join(b["name"] for b in result["bridges"])
    assert "Not a bridge" not in names and "Tunnel" not in names
    assert (out / "bridges_alzette.csv").is_file() and (out / "bridge_parts.geojson").is_file()


def test_the_red_bridge_is_a_red_deck_74_m_up_on_girders_and_eight_legs(made):
    _, result = made
    (red,) = by_name(result, "Grande-Duchesse")
    assert red["red"] and red["demo"]
    assert 72.0 <= red["above_river_m"] <= 77.0
    decks = [d for d in result["decks"] if d["b"] == red["id"]]
    slab = [d for d in decks if d["rail"] > 0]
    girders = [d for d in decks if d["rail"] == 0]
    assert len(slab) == 1 and slab[0]["kind"] == "red" and slab[0]["w"] == pytest.approx(25.1, abs=0.1)
    assert len(girders) == 2 and all(g["w"] == 6.0 and g["kind"] == "red" for g in girders)
    # The girders hang under the slab.
    assert girders[0]["line"][2] == pytest.approx(slab[0]["line"][2] - bridges.RED_BRIDGE["slab_m"], abs=0.5)
    legs = [g for g in result["legs"] if g["b"] == red["id"]]
    assert len(legs) == 8
    feet = []
    for g in legs:
        (ax, ay), (zx, zy) = TO_LUREF.transform(g["a"][0], g["a"][1]), TO_LUREF.transform(g["z"][0], g["z"][1])
        assert g["z"][2] < g["a"][2]
        # As long as the real ones (40.6 m and 38.7 m), the foot 1 m into the ground.
        assert 38.0 <= math.dist((ax, ay, g["a"][2]), (zx, zy, g["z"][2])) <= 42.5
        # Rising towards the middle of the bridge: the top nearer the river than the foot.
        assert abs(ax - X0) < abs(zx - X0)
        feet.append(zx)
        drop = g["a"][2] - g["z"][2]
        assert math.degrees(math.atan2(drop, math.dist((ax, ay), (zx, zy)))) >= bridges.LEG_MIN_DEG - 2
    # The feet at most 234.1 m apart ("the clear span between the pillars"), closer only to make room.
    assert max(feet) - min(feet) <= bridges.RED_BRIDGE["main_span_m"] + 2.0
    assert not [p for p in result["piers"] if p["b"] == red["id"]]


def test_heights_sit_on_the_3d_terrain(made):
    _, result = made
    (red,) = by_name(result, "Grande-Duchesse")
    line = [d for d in result["decks"] if d["b"] == red["id"] and d["rail"] > 0][0]["line"]
    lon, lat, h = line[0::3], line[1::3], line[2::3]
    x, y = TO_LUREF.transform(lon[0], lat[0])
    # The deck's end: on the approach road, plus the terrain offset.
    assert h[0] == pytest.approx(float(ground(x, y)) + OFFSET_M, abs=1.0)


def test_high_bridges_get_piers_out_of_the_river_low_ones_none(made, data):
    _, result = made
    (motorway,) = by_name(result, "Autoroute")
    piers = [p for p in result["piers"] if p["b"] == motorway["id"]]
    assert piers
    river = gpd.read_file(data / "osm.gpkg", layer=bridges.WATERWAYS_LAYER).to_crs(2169).geometry[0]
    for p in piers:
        x, y = TO_LUREF.transform(p["lon"], p["lat"])
        assert river.distance(Point(x, y)) >= bridges.PIER_RIVER_GAP_M
        assert p["bottom"] < p["top"]
    (low,) = by_name(result, "Rue basse")
    assert not [p for p in result["piers"] if p["b"] == low["id"]]


def test_culverts_are_not_drawn(made):
    _, result = made
    assert not by_name(result, "Culvert")
    assert any("Culvert" in line for line in result["dropped"])


class SlopeTerrain:
    """Terrain rising from 243 m at x = 0 to 272 m at x = 375, and a hump of 260 m at x = 100."""

    def __init__(self, hump=False):
        self.hump = hump

    def heights(self, xs, ys):
        xs = np.asarray(xs, dtype=float)
        h = np.where(xs <= 0, 243.0, np.where(xs >= 375, 272.0, 200.0))
        if self.hump:
            h = np.where(np.abs(xs - 100) < 10, 260.0, h)
        return h


def test_a_railway_too_steep_is_level_at_its_higher_end_a_road_not():
    line = LineString([(0, 0), (375, 0)])
    *_, rail = bridges.deck_profile(line, "rail", SlopeTerrain())
    # (at the ends the deck stays DECK_ABOVE_GROUND_M over the approach road)
    assert np.allclose(rail, 272.0, atol=bridges.DECK_ABOVE_GROUND_M + 1e-9)
    *_, road = bridges.deck_profile(line, "road", SlopeTerrain())  # 7.7 %: a road can
    assert road[0] == pytest.approx(243.3) and road[-1] == pytest.approx(272.3)


def test_a_deck_never_goes_under_the_ground():
    line = LineString([(0, 0), (375, 0)])
    t, _, _, ground_h, deck = bridges.deck_profile(line, "road", SlopeTerrain(hump=True))
    assert np.all(deck >= ground_h + bridges.DECK_ABOVE_GROUND_M - 1e-9)


def test_parts_side_by_side_make_one_deck_a_crossing_path_its_own():
    parts = gpd.GeoDataFrame({
        "kind": ["road", "foot", "foot"], "length_m": [100.0, 100.0, 30.0], "width_m": [10, 3, 3],
        "name": ["A", "A", "B"], "osm_id": ["1", "2", "3"]},
        geometry=[LineString([(0, 0), (100, 0)]), LineString([(0, 8), (100, 8)]), LineString([(50, -15), (50, 15)])],
        crs=2169)
    decks = bridges.decks_of(parts)
    assert len(decks) == 2
    main = max(decks, key=lambda d: d["width"])
    # From 5 m right of the road's centre line to 1.5 m left of the footway's: 14.5 m, centred at y = 2.25.
    assert main["width"] == pytest.approx(14.5) and main["osm_ids"] == ["1", "2"]
    assert main["line"].coords[0][1] == pytest.approx(2.25)
    assert main["line"].coords[0][0] < main["line"].coords[-1][0]  # direction kept


def test_two_footbridges_side_by_side_stay_two():
    parts = gpd.GeoDataFrame({
        "kind": ["foot", "foot"], "length_m": [30.0, 30.0], "width_m": [3, 3], "name": ["", ""], "osm_id": ["1", "2"]},
        geometry=[LineString([(0, 0), (30, 0)]), LineString([(0, 9), (30, 9)])], crs=2169)
    assert len(bridges.decks_of(parts)) == 2
    assert len(bridges.decks_of(parts, merge_all=True)) == 1


def test_a_bridge_cut_into_pieces_is_followed_to_its_ends(made):
    out, result = made
    (motorway,) = by_name(result, "Autoroute")
    decks = [d for d in result["decks"] if d["b"] == motorway["id"]]
    assert len(decks) == 1
    line = decks[0]["line"]
    (x0, y0), (x1, y1) = TO_LUREF.transform(line[0], line[1]), TO_LUREF.transform(line[-3], line[-2])
    # The three bridge pieces (280 m), not the road beyond them, nor only the piece over the river.
    assert math.dist((x0, y0), (x1, y1)) == pytest.approx(280.0, abs=1.0)
    parts = gpd.read_file(out / "bridge_parts.geojson")
    assert parts.loc[parts["name"] == "Autoroute de Trèves", "osm_id"].tolist() == ["20+21+22"]


def test_a_bridge_followed_onto_a_low_walkway_keeps_its_own_piece(tmp_path, monkeypatch):
    """A footbridge 3 m above the water, joined to boardwalks marked bridge over a floodplain at
    water level: followed whole, its deck would sink to the water; it keeps the crossing piece."""
    x0, y0 = 70000.0, 80000.0
    markers = gpd.GeoDataFrame({"TOPONYME": "Alzette", "KILO_KM": [40.0, 41.0]},
                               geometry=[Point(x0, y0 + 500), Point(x0, y0 - 500)], crs=2169)
    markers.to_file(tmp_path / "km.gpkg", layer=bridges.KM_LAYER, driver="GPKG")
    gpd.GeoDataFrame({"osm_id": ["1"], "code": [8101], "fclass": ["river"], "width": [0], "name": ["Alzette"]},
                     geometry=[LineString([(x0, y0 + 500), (x0, y0 - 500)])], crs=2169).to_crs(4326).to_file(
        tmp_path / "osm.gpkg", layer=bridges.WATERWAYS_LAYER)
    roads = [road("", "footway", x0 - 300, x0 - 15, y0, "1"), road("Footbridge", "footway", x0 - 15, x0 + 15, y0, "2"),
             road("", "footway", x0 + 15, x0 + 300, y0, "3")]
    gpd.GeoDataFrame(roads, crs=2169).to_crs(4326).to_file(tmp_path / "osm.gpkg", layer=bridges.ROADS_LAYER)
    rails = [dict(osm_id="9", code=6101, fclass="rail", name="", layer="0", bridge="F", tunnel="F",
                  geometry=LineString([(x0 + 900, y0), (x0 + 950, y0)]))]
    gpd.GeoDataFrame(rails, crs=2169).to_crs(4326).to_file(tmp_path / "osm.gpkg", layer=bridges.RAILWAYS_LAYER)
    xx = x0 - 600 + np.arange(1200) + 0.5
    dx = np.abs(xx - x0)
    row = np.where(dx < 5, 100.0, np.where(dx <= 40, 103.0, 100.2))  # river, banks, floodplain at water level
    with rasterio.open(tmp_path / "dem.tif", "w", driver="GTiff", width=1200, height=1200, count=1, dtype="float32",
                       crs="EPSG:2169", transform=from_origin(x0 - 600, y0 + 600, 1.0, 1.0), nodata=-9999) as dem:
        dem.write(np.tile(row, (1200, 1)).astype("float32"), 1)
    monkeypatch.setattr(bridges, "OSM_GPKG", tmp_path / "osm.gpkg")
    monkeypatch.setattr(bridges, "KM_GPKG", tmp_path / "km.gpkg")
    parts, groups, _, _ = bridges.find(bridges.Terrain(tmp_path / "dem.tif"))
    assert parts["osm_id"].tolist() == ["2"]
    assert groups.at[0, "above_river_m"] == pytest.approx(3.0, abs=0.2)
