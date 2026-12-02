"""Tributaries of the reach from the official kilometre markers (change aoi-alzette-watersheds, 4.4).

The reach runs along y = 0 from x 0 to 15000. Markers every 100 m, km 0 at each stream's mouth.
"""
import geopandas as gpd
from shapely.geometry import LineString, Point

from eddie_aoi.constants import METRIC_CRS
from eddie_aoi.waterways import MAX_MARKER_GAP_M, stream_lines, tributaries

CENTERLINE = LineString([(0, 0), (15000, 0)])


def markers(rows):
    return gpd.GeoDataFrame(
        [{"TOPONYME": n, "KILO_KM": k, "geometry": Point(x, y)} for n, k, x, y in rows],
        crs=METRIC_CRS,
    )


def stream(name, x0, y0, dx, dy, count):
    """A straight stream starting (km 0) at (x0, y0), one marker every 100 m."""
    return [(name, i / 10, x0 + i * dx, y0 + i * dy) for i in range(count)]


def test_a_stream_with_its_mouth_on_the_reach_is_drawn_in_full():
    # Mouth 50 m from the river, 3 km long, running north far beyond any watershed.
    frame = tributaries(markers(stream("Peitruss", 5000, 50, 0, 100, 31)), CENTERLINE, "Alzette")

    assert list(frame["name"]) == ["Peitruss"]
    assert frame.iloc[0]["length_m"] == 3000
    assert frame.iloc[0]["km_to"] == 3.0


def test_a_stream_joining_elsewhere_is_not_drawn():
    # Its lower end is 2 km from the reach (it joins another river), though it passes near.
    rows = stream("Elsewhere", 7000, 2000, 0, -50, 39)
    rows = [(n, k, x, y) for n, k, x, y in rows]
    frame = tributaries(markers(rows), CENTERLINE, "Alzette")

    assert frame.empty


def test_the_reach_river_itself_is_not_drawn():
    rows = stream("Alzette", 0, 0, 100, 0, 151) + stream("Drosbech", 9000, -30, 0, -100, 10)
    frame = tributaries(markers(rows), CENTERLINE, "alzette")

    assert list(frame["name"]) == ["Drosbech"]


def test_a_gap_in_the_markers_is_not_bridged():
    points = [Point(0, y) for y in (0, 100, 200, 200 + MAX_MARKER_GAP_M + 1, 300 + MAX_MARKER_GAP_M + 1)]
    lines = stream_lines(points)

    assert len(lines) == 2
    assert lines[0].length == 200


def test_markers_are_joined_in_kilometre_order_not_file_order():
    rows = list(reversed(stream("Kiem", 3000, 20, 0, 100, 6)))
    frame = tributaries(markers(rows), CENTERLINE, "Alzette")

    assert frame.iloc[0]["length_m"] == 500
    assert frame.iloc[0]["mouth_distance_m"] == 20
