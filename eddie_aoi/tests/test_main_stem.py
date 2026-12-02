"""The main-stem watershed selection (change aoi-alzette-watersheds, tasks 1.1-1.3).

Fixture network along the straight test river (x 0..15000 m, y = 0), downstream
to the east, each piece 5 km long:

    A (x 0-5000)  ->  B (x 5000-10000)  ->  C (x 10000-15000)  ->  D (x 15000-20000)
                      ^
    T (tributary, north of the river, its mouth piece reaching 5 m below y = 0)

FLAECHE_r is the cumulative upstream area: it grows downstream, and the
tributary's is small.
"""
import geopandas as gpd
import pytest
from shapely.geometry import box

from eddie_aoi.builder import build_reach_from_geometries
from eddie_aoi.constants import METRIC_CRS
from eddie_aoi.errors import PreparationError
from eddie_aoi.variants import (
    MODE_MAIN_STEM,
    WATERSHED_FALLBACK_BUFFER_M,
    LookupVariant,
    clear_source_cache,
    default_registry,
    main_stem_chain,
)

KMS = [35.0 + i for i in range(16)]


@pytest.fixture(autouse=True)
def _clear_cache():
    clear_source_cache()
    yield
    clear_source_cache()


@pytest.fixture
def reach(straight_river, straight_markers):
    return build_reach_from_geometries(
        "Alzette", 35.0, 50.0, straight_river, straight_markers, KMS,
        source_sha256="sha-one",
    )


def network(path, *, fields=True):
    rows = [
        # id, downstream, cumulative area, geometry
        (1, 2.0, 100.0, box(0, -2000, 5000, 2000)),        # A
        (2, 3.0, 160.0, box(5000, -2000, 10000, 2000)),    # B
        (3, 4.0, 170.0, box(10000, -2000, 15000, 2000)),   # C
        (4, 99.0, 180.0, box(15000, -2000, 20000, 2000)),  # D, outlet beyond the reach end
        (5, 2.0, 6.0, box(6000, -5, 7000, 3000)),           # T: grazed tributary into B
        (6, 5.0, 2.0, box(6000, 3000, 7000, 6000)),         # further up the tributary
    ]
    data = [
        {"EZGID": i, "UEZGID": d, "FLAECHE_r": a, "geometry": g} if fields
        else {"NAME": f"f{i}", "geometry": g}
        for i, d, a, g in rows
    ]
    gpd.GeoDataFrame(data, crs=METRIC_CRS).to_file(path, driver="GPKG")
    return path


def main_stem(path):
    return LookupVariant(
        name="watersheds", source_path=path, mode=MODE_MAIN_STEM,
        id_field="EZGID", downstream_field="UEZGID", accumulation_field="FLAECHE_r",
    )


# --- 1.1 declaration ---------------------------------------------------------


def test_main_stem_mode_needs_its_network_fields():
    with pytest.raises(PreparationError, match="id_field, downstream_field"):
        LookupVariant(name="watersheds", mode=MODE_MAIN_STEM)


# --- 1.2 the walk ------------------------------------------------------------


def test_chain_follows_the_bigger_branch_and_skips_the_tributary():
    ids, down, acc = [1, 2, 3, 4, 5, 6], [2, 3, 4, 99, 2, 5], [100, 160, 170, 180, 6, 2]
    assert main_stem_chain(ids, down, acc, {1, 2, 3, 5}) == [3, 2, 1]


def test_chain_stops_where_the_reach_stops():
    ids, down, acc = [1, 2, 3, 4], [2, 3, 4, 99], [100, 160, 170, 180]
    assert main_stem_chain(ids, down, acc, {2, 3}) == [3, 2]


def test_chain_matches_ids_stored_as_floats():
    # UEZGID is REAL in einzugsgebiete.gpkg, EZGID an integer.
    assert main_stem_chain([1, 2], [2.0, 9.0], [10.0, 20.0], {1, 2}) == [2, 1]


def test_grazed_tributary_is_excluded_and_cut_pieces_stay_whole(tmp_path, reach):
    frame = main_stem(network(tmp_path / "ezg.gpkg")).build(reach)
    geometry = frame.geometry.iloc[0]

    # A, B and C are taken whole, 2 km either side of the river, not cut to a band.
    assert geometry.covers(box(0, -2000, 15000, 2000))
    # The tributary's mouth piece is touched by the centerline but not taken,
    # and neither is the piece further up the tributary.
    assert not geometry.intersects(box(6100, 2100, 6900, 2900))
    assert not geometry.intersects(box(6100, 3100, 6900, 5900))


# --- 1.3 availability --------------------------------------------------------


def test_source_without_network_fields_is_unavailable_and_falls_back(tmp_path, reach):
    path = network(tmp_path / "plain.gpkg", fields=False)
    registry = default_registry(watersheds_path=path)

    state = registry.availability()["watersheds"]
    assert state.available is False
    assert "EZGID" in state.reason and "UEZGID" in state.reason and "FLAECHE_r" in state.reason

    resolution = registry.resolve_variant("watersheds", reach)
    assert resolution.degraded is True
    assert resolution.actual == "buffer"
    expected = reach.centerline.buffer(WATERSHED_FALLBACK_BUFFER_M).area
    assert resolution.frame.geometry.iloc[0].area == pytest.approx(expected, rel=1e-3)


def test_gauged_watersheds_are_a_separate_variant(tmp_path):
    path = network(tmp_path / "gauged.gpkg", fields=False)
    availability = default_registry(watersheds_gauged_path=path).availability()

    assert availability["watersheds_gauged"].available is True
    assert availability["watersheds"].available is False


# --- 1.5 band along the river ------------------------------------------------


def test_both_banks_are_in_where_a_tributary_holds_one(tmp_path, reach):
    # B holds only the south bank; a tributary's piece holds the north bank, 6 km deep.
    rows = [
        {"EZGID": 1, "UEZGID": 2.0, "FLAECHE_r": 100.0, "geometry": box(0, -2000, 5000, 2000)},
        {"EZGID": 2, "UEZGID": 3.0, "FLAECHE_r": 160.0, "geometry": box(5000, -2000, 10000, 0)},
        {"EZGID": 3, "UEZGID": 99.0, "FLAECHE_r": 170.0, "geometry": box(10000, -2000, 15000, 2000)},
        {"EZGID": 5, "UEZGID": 2.0, "FLAECHE_r": 30.0, "geometry": box(5000, 0, 10000, 6000)},
    ]
    path = tmp_path / "banks.gpkg"
    gpd.GeoDataFrame(rows, crs=METRIC_CRS).to_file(path, driver="GPKG")
    variant = main_stem(path)

    without = variant.build(reach).geometry.iloc[0]
    with_band = variant.build(reach, river_band_m=500.0).geometry.iloc[0]

    north_of_b = box(5100, 100, 9900, 400)
    assert not without.intersects(north_of_b), "main stem alone leaves the north bank out"
    assert with_band.covers(north_of_b), "the band puts it in"
    assert not with_band.intersects(box(5100, 600, 9900, 5900)), "nothing beyond the band"
    assert with_band.area == pytest.approx(without.area + 5000 * 500, rel=1e-3)


def test_band_is_flat_at_the_reach_ends(tmp_path, reach):
    # A single piece around the whole reach: the band adds nothing past x = 0 or x = 15000.
    path = tmp_path / "one.gpkg"
    gpd.GeoDataFrame(
        [{"EZGID": 1, "UEZGID": 99.0, "FLAECHE_r": 10.0, "geometry": box(0, -100, 15000, 100)}],
        crs=METRIC_CRS,
    ).to_file(path, driver="GPKG")
    geometry = main_stem(path).build(reach, river_band_m=500.0).geometry.iloc[0]

    minx, _, maxx, _ = geometry.bounds
    assert minx == pytest.approx(0, abs=1) and maxx == pytest.approx(15000, abs=1)


def test_band_width_is_part_of_the_key():
    # The cache is keyed on the requested name and parameters (variant_store), so another
    # width is another entry, never served from one built with 500 m.
    from eddie_aoi.variants import variant_key

    assert variant_key("watersheds", {"river_band_m": 500.0}) == "watersheds_500"
    assert variant_key("watersheds", {"river_band_m": 300.0}) == "watersheds_300"
