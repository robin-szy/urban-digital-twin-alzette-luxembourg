"""
Fix 1: the terrain offsets of a level's arrows are looked up in one batch.

The batch must give exactly (==, not approximately) the value each point gets on its own, and the
arrows built from it must be the arrows of the previous code, one lookup per arrow. Small samples:
a synthetic geoid grid, 1 to 50 points, and a small synthetic level.
"""
import numpy as np
import pandas as pd
import pytest
import rasterio
from affine import Affine
from pyproj import Transformer

from eddie_water_level import flood_grid, water_surface
from eddie_water_level.water_surface import terrain_height_offset

# A small geoid grid over Luxembourg, EPSG:4326, 6 x 5 cells of 0.2 x 0.2 degrees, non-linear values.
GEOID_WEST, GEOID_NORTH, GEOID_STEP = 5.6, 50.3, 0.2
GEOID_ROWS, GEOID_COLS = 5, 6


@pytest.fixture
def geoid_grid(tmp_path, monkeypatch):
    """A synthetic geoid GeoTIFF in place of TERRAIN_GEOID_GRID."""
    rows, cols = np.mgrid[0:GEOID_ROWS, 0:GEOID_COLS]
    values = (47.0 + 0.37 * cols - 0.21 * rows + 0.05 * np.sin(1.3 * cols * rows) + 0.013 * cols ** 2).astype("float32")
    path = tmp_path / "geoid.tif"
    with rasterio.open(path, "w", driver="GTiff", width=GEOID_COLS, height=GEOID_ROWS, count=1, dtype="float32",
                       crs="EPSG:4326", transform=Affine(GEOID_STEP, 0, GEOID_WEST, 0, -GEOID_STEP, GEOID_NORTH)) as out:
        out.write(values, 1)
    monkeypatch.setattr(water_surface, "TERRAIN_GEOID_GRID", path)
    water_surface._geoid_grid.cache_clear()  # pylint: disable=protected-access
    yield path
    water_surface._geoid_grid.cache_clear()  # pylint: disable=protected-access


def _one_by_one(x, y, crs):
    return np.array([terrain_height_offset(np.array([xi]), np.array([yi]), crs)[0] for xi, yi in zip(x, y)])


def _assert_batch_equals_one_by_one(x, y, crs):
    x, y = np.asarray(x, dtype="float64"), np.asarray(y, dtype="float64")
    batch = terrain_height_offset(x, y, crs)
    single = _one_by_one(x, y, crs)
    assert batch.dtype == single.dtype == np.float64
    assert batch.shape == x.shape
    assert np.array_equal(batch, single), np.flatnonzero(batch != single)


def _luxembourg_points(count, seed):
    """Random points in EPSG:2169 over the synthetic grid (and a little beyond it)."""
    rng = np.random.default_rng(seed)
    return rng.uniform(45_000, 110_000, count), rng.uniform(55_000, 140_000, count)


@pytest.mark.parametrize("count", [1, 2, 5, 50])
def test_random_points_batch_equals_one_by_one(geoid_grid, count):  # pylint: disable=unused-argument
    x, y = _luxembourg_points(count, seed=count)
    _assert_batch_equals_one_by_one(x, y, 2169)


def test_duplicates(geoid_grid):  # pylint: disable=unused-argument
    x, y = _luxembourg_points(5, seed=7)
    x, y = np.concatenate([x, x[:3], x[:1]]), np.concatenate([y, y[:3], y[:1]])
    _assert_batch_equals_one_by_one(x, y, 2169)
    batch = terrain_height_offset(x, y, 2169)
    assert np.array_equal(batch[5:8], batch[:3]) and batch[8] == batch[0]


def test_cell_centres_and_edges(geoid_grid):  # pylint: disable=unused-argument
    """Exactly on the grid's cell centres and cell edges (given in the grid's own CRS)."""
    centre_x = GEOID_WEST + (np.arange(GEOID_COLS) + 0.5) * GEOID_STEP
    centre_y = GEOID_NORTH - (np.arange(GEOID_ROWS) + 0.5) * GEOID_STEP
    cx, cy = np.meshgrid(centre_x, centre_y)
    _assert_batch_equals_one_by_one(cx.ravel(), cy.ravel(), 4326)
    edge_x = GEOID_WEST + np.arange(GEOID_COLS + 1) * GEOID_STEP
    edge_y = GEOID_NORTH - np.arange(GEOID_ROWS + 1) * GEOID_STEP
    ex, ey = np.meshgrid(edge_x, edge_y)
    _assert_batch_equals_one_by_one(ex.ravel(), ey.ravel(), 4326)


def test_points_outside_the_grid(geoid_grid):  # pylint: disable=unused-argument
    """Outside the grid the interpolator extrapolates (fill_value=None): the same either way."""
    x = np.array([4.9, 7.2, 6.0, 6.0, 4.0, 8.0])
    y = np.array([49.8, 49.8, 51.0, 49.0, 48.0, 52.0])
    _assert_batch_equals_one_by_one(x, y, 4326)


def test_mixed_sample_in_lambert(geoid_grid):  # pylint: disable=unused-argument
    """Centres, edges and outside points mixed in one batch, converted from EPSG:2169."""
    to_2169 = Transformer.from_crs(4326, 2169, always_xy=True)
    lon = np.array([5.7, 5.8, 6.0, 6.3, 6.5, 4.9, 7.3, 6.1, 6.1, 5.8])
    lat = np.array([50.2, 50.1, 49.9, 49.7, 49.5, 49.8, 49.8, 50.25, 49.35, 50.1])
    x, y = to_2169.transform(lon, lat)
    _assert_batch_equals_one_by_one(x, y, 2169)


def test_real_geoid_grid():
    """The same on the twin's geoid grid (skipped without it): 20 points over the reach box."""
    if not water_surface.TERRAIN_GEOID_GRID.is_file():
        pytest.skip(f"No geoid grid at {water_surface.TERRAIN_GEOID_GRID}")
    water_surface._geoid_grid.cache_clear()  # pylint: disable=protected-access
    rng = np.random.default_rng(20)
    x, y = rng.uniform(73_000, 80_000, 20), rng.uniform(63_000, 76_000, 20)
    _assert_batch_equals_one_by_one(x, y, 2169)


def test_without_geoid_grid(tmp_path, monkeypatch):
    monkeypatch.setattr(water_surface, "TERRAIN_GEOID_GRID", tmp_path / "missing.tif")
    water_surface._geoid_grid.cache_clear()  # pylint: disable=protected-access
    try:
        x, y = _luxembourg_points(5, seed=3)
        offsets = terrain_height_offset(x, y, 2169)
        assert np.array_equal(offsets, np.full(5, water_surface.TERRAIN_HEIGHT_OFFSET_M))
        _assert_batch_equals_one_by_one(x, y, 2169)
    finally:
        water_surface._geoid_grid.cache_clear()  # pylint: disable=protected-access


# ============================================================
# ARROWS OF A SMALL SYNTHETIC LEVEL
# ============================================================

def _reference_arrows(points, rivers, arrow_cells, wet_rule, surface, grid, cell):
    """
    The arrow loop as it was before fix 1 (flood_grid._mesh, 2026-12-09, lines 646-669), one offset
    lookup per arrow. wet_rule: "grid" (flat_wet[flat]) or "sections" (np.isfinite(surface[flat])).
    """
    arrows = []
    flat_surface = surface["surface"].ravel()
    flat_wet = surface["wet"].ravel()
    transform = grid["transform"]
    for spacing in flood_grid.ARROW_SPACING_M:
        level_arrows = []
        for river in rivers:
            rows_r = np.flatnonzero((points["river"] == river).to_numpy())
            s = points["s_m"].to_numpy()[rows_r]
            for target in np.arange(spacing / 2.0, s[-1], spacing):
                index = rows_r[int(np.argmin(np.abs(s - target)))]
                flat = arrow_cells[index]
                if wet_rule == "grid":
                    if flat < 0 or not flat_wet[flat]:
                        continue
                elif flat < 0 or not np.isfinite(flat_surface[flat]):
                    continue
                r, c = divmod(int(flat), grid["shape"][1])
                x = transform.c + (c + 0.5) * transform.a
                y = transform.f + (r + 0.5) * transform.e
                level_arrows.append([
                    round((x - transform.c) / cell, 3), round((transform.f - y) / cell, 3),
                    round(float(flat_surface[flat]) + float(terrain_height_offset(np.array([x]), np.array([y]), grid["crs"])[0]), 3),
                    round(float(np.arctan2(points["dy"].iat[index], points["dx"].iat[index])), 4),
                ])
        arrows.append(level_arrows)
    return arrows


ROWS, COLS, CELL_M = 40, 60, 10.0


def _synthetic_level(seed, rivers=("Alzette", "Pétrusse", "Drosbach"), wet_share=0.6):
    """A 40 x 60 grid of 10 m cells near Luxembourg City, short winding rivers, a partly wet mask."""
    rng = np.random.default_rng(seed)
    grid = {"transform": Affine(CELL_M, 0, 76_000.0, 0, -CELL_M, 75_000.0), "shape": (ROWS, COLS), "crs": "EPSG:2169"}
    frames = []
    for i, river in enumerate(rivers):
        count = 40 + 15 * i
        s = np.cumsum(rng.uniform(8.0, 16.0, count))
        angle = np.cumsum(rng.normal(0.0, 0.2, count))
        frames.append(pd.DataFrame({"river": river, "s_m": s, "dx": np.cos(angle), "dy": np.sin(angle)}))
    points = pd.concat(frames, ignore_index=True)
    arrow_cells = rng.integers(0, ROWS * COLS, len(points))
    arrow_cells[rng.random(len(points)) < 0.15] = -1
    wet = rng.random((ROWS, COLS)) < wet_share
    surface = np.where(wet, rng.uniform(260.0, 300.0, (ROWS, COLS)), np.nan).astype("float32")
    # Some wet cells without a surface and dry cells with one, so the two wet rules differ.
    surface[rng.random((ROWS, COLS)) < 0.05] = 280.5
    return points, list(rivers), arrow_cells, {"wet": wet, "surface": surface}, grid


def _new_arrows(points, rivers, arrow_cells, wet_rule, computed, grid, cell):
    flat_surface = computed["surface"].ravel()
    if wet_rule == "grid":
        flat_wet = computed["wet"].ravel()
        is_wet = lambda flat: flat_wet[flat]  # noqa: E731
    else:
        is_wet = lambda flat: np.isfinite(flat_surface[flat])  # noqa: E731
    return flood_grid._place_arrows(points, rivers, arrow_cells, is_wet, flat_surface, grid, cell)  # pylint: disable=protected-access


@pytest.mark.parametrize("wet_rule", ["grid", "sections"])
@pytest.mark.parametrize("seed", [1, 2, 3])
def test_arrows_same_as_one_lookup_per_arrow(geoid_grid, seed, wet_rule):  # pylint: disable=unused-argument
    points, rivers, arrow_cells, computed, grid = _synthetic_level(seed)
    expected = _reference_arrows(points, rivers, arrow_cells, wet_rule, computed, grid, 2.0 * CELL_M)
    assert sum(len(level) for level in expected) > 5, "the sample should place some arrows"
    assert _new_arrows(points, rivers, arrow_cells, wet_rule, computed, grid, 2.0 * CELL_M) == expected


@pytest.mark.parametrize("wet_share, label", [(0.0, "no water"), (1.0, "all wet")])
def test_arrows_no_water_and_all_wet(geoid_grid, wet_share, label):  # pylint: disable=unused-argument
    points, rivers, arrow_cells, computed, grid = _synthetic_level(4, wet_share=wet_share)
    if wet_share == 0.0:
        computed["surface"][:] = np.nan
    expected = _reference_arrows(points, rivers, arrow_cells, "grid", computed, grid, 2.0 * CELL_M)
    assert _new_arrows(points, rivers, arrow_cells, "grid", computed, grid, 2.0 * CELL_M) == expected, label
    if wet_share == 0.0:
        assert expected == [[] for _ in flood_grid.ARROW_SPACING_M]


def test_arrows_one_river(geoid_grid):  # pylint: disable=unused-argument
    points, rivers, arrow_cells, computed, grid = _synthetic_level(5, rivers=("Alzette",))
    expected = _reference_arrows(points, rivers, arrow_cells, "grid", computed, grid, 2.0 * CELL_M)
    assert _new_arrows(points, rivers, arrow_cells, "grid", computed, grid, 2.0 * CELL_M) == expected


def test_arrows_small_spacings(geoid_grid, monkeypatch):  # pylint: disable=unused-argument
    """Many arrows per river (spacings of 5, 20 and 80 m)."""
    monkeypatch.setattr(flood_grid, "ARROW_SPACING_M", (5.0, 20.0, 80.0))
    points, rivers, arrow_cells, computed, grid = _synthetic_level(6)
    expected = _reference_arrows(points, rivers, arrow_cells, "grid", computed, grid, 2.0 * CELL_M)
    assert sum(len(level) for level in expected) > 100
    assert _new_arrows(points, rivers, arrow_cells, "grid", computed, grid, 2.0 * CELL_M) == expected


def test_arrows_without_geoid_grid(tmp_path, monkeypatch):
    monkeypatch.setattr(water_surface, "TERRAIN_GEOID_GRID", tmp_path / "missing.tif")
    water_surface._geoid_grid.cache_clear()  # pylint: disable=protected-access
    try:
        points, rivers, arrow_cells, computed, grid = _synthetic_level(8)
        expected = _reference_arrows(points, rivers, arrow_cells, "grid", computed, grid, 2.0 * CELL_M)
        assert sum(len(level) for level in expected) > 5
        assert _new_arrows(points, rivers, arrow_cells, "grid", computed, grid, 2.0 * CELL_M) == expected
    finally:
        water_surface._geoid_grid.cache_clear()  # pylint: disable=protected-access


# ============================================================
# THE COORDINATE CONVERSION ITSELF
# ============================================================

def _offset_via_geoseries(x, y, crs):
    """terrain_height_offset as it was before 2026-12-09: points converted through a GeoSeries."""
    import geopandas as gpd  # pylint: disable=import-outside-toplevel

    x, y = np.asarray(x, dtype="float64"), np.asarray(y, dtype="float64")
    interpolator, grid_crs = water_surface._geoid_grid()  # pylint: disable=protected-access
    points = gpd.GeoSeries(gpd.points_from_xy(x.ravel(), y.ravel()), crs=crs).to_crs(grid_crs)
    values = interpolator(np.column_stack([points.y.to_numpy(), points.x.to_numpy()]))
    return values.reshape(x.shape) + water_surface.TERRAIN_HEIGHT_OFFSET_M


@pytest.mark.parametrize("count", [1, 5, 50, 5000])
def test_same_as_geoseries_conversion(geoid_grid, count):  # pylint: disable=unused-argument
    x, y = _luxembourg_points(count, seed=100 + count)
    assert np.array_equal(terrain_height_offset(x, y, 2169), _offset_via_geoseries(x, y, 2169))
    assert np.array_equal(terrain_height_offset(x, y, "EPSG:2169"), _offset_via_geoseries(x, y, "EPSG:2169"))


def test_same_as_geoseries_conversion_real_grid():
    if not water_surface.TERRAIN_GEOID_GRID.is_file():
        pytest.skip(f"No geoid grid at {water_surface.TERRAIN_GEOID_GRID}")
    water_surface._geoid_grid.cache_clear()  # pylint: disable=protected-access
    rng = np.random.default_rng(21)
    x, y = rng.uniform(73_000, 80_000, 2000), rng.uniform(63_000, 76_000, 2000)
    assert np.array_equal(terrain_height_offset(x, y, 2169), _offset_via_geoseries(x, y, 2169))
    grid_x, grid_y = np.meshgrid(np.linspace(73_000, 80_000, 30), np.linspace(63_000, 76_000, 20))
    assert np.array_equal(terrain_height_offset(grid_x, grid_y, 2169), _offset_via_geoseries(grid_x, grid_y, 2169))


def test_same_as_geoseries_conversion_rasterio_crs(geoid_grid):  # pylint: disable=unused-argument
    """The callers pass the grid's CRS as a rasterio CRS object (dem.crs)."""
    from rasterio.crs import CRS as RasterioCRS  # pylint: disable=import-outside-toplevel

    x, y = _luxembourg_points(200, seed=31)
    for crs in (RasterioCRS.from_epsg(2169), RasterioCRS.from_wkt(RasterioCRS.from_epsg(2169).to_wkt())):
        assert np.array_equal(terrain_height_offset(x, y, crs), _offset_via_geoseries(x, y, crs))


def test_same_as_geoseries_conversion_dem_crs():
    """With the twin's own DEM CRS and geoid grid (skipped without them)."""
    if not (water_surface.TERRAIN_GEOID_GRID.is_file() and water_surface.TERRAIN_DEM.is_file()):
        pytest.skip("No twin DEM or geoid grid")
    with rasterio.open(water_surface.TERRAIN_DEM) as dem:
        crs = dem.crs
    water_surface._geoid_grid.cache_clear()  # pylint: disable=protected-access
    rng = np.random.default_rng(22)
    x, y = rng.uniform(73_000, 80_000, 1000), rng.uniform(63_000, 76_000, 1000)
    assert np.array_equal(terrain_height_offset(x, y, crs), _offset_via_geoseries(x, y, crs))
