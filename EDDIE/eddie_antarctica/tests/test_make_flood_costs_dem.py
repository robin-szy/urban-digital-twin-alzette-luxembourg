"""Tests for scripts/make_flood_costs_dem.py, on small synthetic DEMs in LUREF (EPSG:2169) with 0.5 m pixels.

The national master DEM has 0.5 m pixels whose origin is offset from the 5 m grid by (0.5 m, 4.0 m); the
synthetic sources use the same offset unless a test says otherwise.
"""
import importlib.util
import json
import os
import pathlib
import sys

import numpy as np
import pytest
import rasterio
from rasterio.enums import Resampling
from rasterio.io import MemoryFile
from rasterio.transform import from_origin

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "make_flood_costs_dem.py"
spec = importlib.util.spec_from_file_location("make_flood_costs_dem", SCRIPT)
make_dem = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = make_dem  # so worker processes can unpickle its functions
spec.loader.exec_module(make_dem)

PIXEL = 0.5
WEST, NORTH = 77000.5, 70004.0  # mod 5: (0.5, 4.0), like the national DEM


def write_source(path: pathlib.Path, values: np.ndarray, west: float = WEST, north: float = NORTH,
                 pixel: float = PIXEL) -> pathlib.Path:
    """Write a float32 DEM (NaN nodata) whose top-left corner is (west, north)."""
    with rasterio.open(path, "w", driver="GTiff", height=values.shape[0], width=values.shape[1], count=1,
                       dtype="float32", crs="EPSG:2169", transform=from_origin(west, north, pixel, pixel),
                       nodata=np.nan) as dst:
        dst.write(values.astype("float32"), 1)
    return path


def build(tmp_path: pathlib.Path, values: np.ndarray, name: str = "out", **kwargs):
    """Build the 5 m DEM of a synthetic source; return (heights, dataset profile and transform, output path)."""
    source = tmp_path / "source.tif"
    if not source.exists():
        write_source(source, values)
    output = tmp_path / f"{name}.tif"
    make_dem.build(source, output, **kwargs)
    with rasterio.open(output) as dst:
        return dst.read(1), dst, output


def plane(rows: int, cols: int) -> np.ndarray:
    """Heights of a tilted plane z = 300 + 0.3 x + 0.1 y (x, y in metres east and north of WEST, NORTH)."""
    y, x = np.mgrid[0:rows, 0:cols]
    return 300 + 0.3 * (x + 0.5) * PIXEL - 0.1 * (y + 0.5) * PIXEL


def smooth_terrain(rows: int, cols: int, seed: int = 1) -> np.ndarray:
    """Random but smooth terrain, so the filters' weights matter."""
    rng = np.random.default_rng(seed)
    coarse = rng.normal(0, 3, (rows // 7 + 2, cols // 7 + 2))
    return 280 + np.kron(coarse, np.ones((7, 7)))[:rows, :cols] + rng.normal(0, 0.2, (rows, cols))


# --------------------------------------------------------------------------------------------- grid


def test_grid_on_multiples_of_5_m_and_covers_the_source(tmp_path: pathlib.Path) -> None:
    """Origin offset (0.5, 4.0): the 5 m edges still fall on multiples of 5 m, and the extent covers the source."""
    heights, dst, _ = build(tmp_path, np.full((57, 63), 300.0))  # 28.5 m x 31.5 m

    assert dst.res == (5.0, 5.0)
    assert dst.crs.to_epsg() == 2169
    # Source: x 77000.5 .. 77032.0, y 69975.5 .. 70004.0 -> snapped outward to 5 m.
    assert tuple(dst.bounds) == (77000.0, 69975.0, 77035.0, 70005.0)
    assert heights.shape == (6, 7)


def test_inner_pixels_cover_exactly_10_by_10_source_pixels(tmp_path: pathlib.Path) -> None:
    """With the mean, each inner 5 m pixel is the mean of exactly the 10 x 10 source pixels inside it."""
    rows, cols = 58, 69  # rows 0..7 / cols 0..1 sit in the outer 5 m row / column (offset 4.0 m and 0.5 m)
    values = np.arange(rows * cols, dtype="float64").reshape(rows, cols)
    heights, _, _ = build(tmp_path, values, method="mean")

    # The 5 m row 1 starts 4.0 m (8 px) below the source top; the 5 m column 1 starts 4.5 m (9 px) right of it.
    for r in range(1, 5):
        for c in range(1, 6):
            block = values[8 + (r - 1) * 10: 8 + r * 10, 9 + (c - 1) * 10: 9 + c * 10]
            assert heights[r, c] == pytest.approx(block.mean(), abs=1e-3)


def test_rejects_a_source_whose_pixels_do_not_fit_the_5_m_grid(tmp_path: pathlib.Path) -> None:
    """0.3 m pixels do not divide 5 m: the build fails and leaves no output, temporary or final."""
    source = write_source(tmp_path / "source.tif", np.full((40, 40), 1.0), west=77000.0, north=70000.0, pixel=0.3)
    output = tmp_path / "out.tif"

    with pytest.raises(ValueError, match="5 m"):
        make_dem.build(source, output)

    assert sorted(p.name for p in tmp_path.iterdir()) == ["source.tif"]


def test_rejects_a_source_origin_off_its_own_pixel_grid(tmp_path: pathlib.Path) -> None:
    """An origin offset by a quarter pixel cannot map to whole source pixels per 5 m pixel."""
    source = write_source(tmp_path / "source.tif", np.full((40, 40), 1.0), west=77000.125, north=70000.0)

    with pytest.raises(ValueError, match="5 m"):
        make_dem.build(source, tmp_path / "out.tif")


# ------------------------------------------------------------------------------------------- mean


def test_mean_ignores_nan_and_is_nan_where_all_are_missing(tmp_path: pathlib.Path) -> None:
    values = np.full((58, 69), 10.0)
    values[8:18, 9:19] = 20.0  # 5 m pixel (1, 1)
    values[8:13, 9:19] = np.nan  # its top half missing -> mean of the other half
    values[18:28, 19:29] = np.nan  # 5 m pixel (2, 2): all missing
    heights, _, _ = build(tmp_path, values, method="mean")

    assert heights[1, 1] == 20.0
    assert np.isnan(heights[2, 2])
    assert heights[3, 3] == 10.0


# --------------------------------------------------------------------------------------- bilinear


def gdal_bilinear_of_whole(values: np.ndarray) -> np.ndarray:
    """What prepare_dem.py's merge(resampling=bilinear) did: one GDAL resampled read of the whole source.

    The source is first placed on the 5 m-aligned grid (NaN around it), as the script does, so both read the
    same pixels.
    """
    padded = np.full((60, 70), np.nan, dtype="float32")  # 5 m grid 77000..77035 x 69975..70005 at 0.5 m
    padded[2:2 + values.shape[0], 1:1 + values.shape[1]] = values  # (70005 - 70004) / 0.5 = 2; 0.5 / 0.5 = 1
    with MemoryFile() as memory, memory.open(driver="MEM", width=70, height=60, count=1, dtype="float32",
                                             crs="EPSG:2169", transform=from_origin(77000, 70005, 0.5, 0.5)) as ds:
        ds.write(padded, 1)
        return ds.read(1, out_shape=(6, 7), resampling=Resampling.bilinear)


def test_bilinear_is_gdal_bilinear_where_all_source_pixels_are_valid(tmp_path: pathlib.Path) -> None:
    """Without gaps, the result is what one GDAL bilinear read of the whole source gives (the old method)."""
    values = smooth_terrain(57, 64)  # reach of the inner pixels inside the source
    heights, _, _ = build(tmp_path, values)
    expected = gdal_bilinear_of_whole(values)

    # The outer ring of 5 m pixels reaches past the source (NaN): GDAL's own read blanks those.
    inner = (slice(1, -1), slice(1, -1))
    assert np.all(np.isfinite(heights))
    np.testing.assert_allclose(heights[inner], expected[inner], rtol=0, atol=1e-4)


def test_bilinear_of_a_plane_is_the_plane_at_the_pixel_centres(tmp_path: pathlib.Path) -> None:
    """The filter is symmetric: on a tilted plane, inner 5 m pixels get the plane's height at their centre."""
    heights, dst, _ = build(tmp_path, plane(57, 64))

    for r in range(1, heights.shape[0] - 1):
        for c in range(1, heights.shape[1] - 1):
            x, y = dst.xy(r, c)
            assert heights[r, c] == pytest.approx(300 + 0.3 * (x - WEST) - 0.1 * (NORTH - y), abs=1e-3)


def test_bilinear_ignores_nan(tmp_path: pathlib.Path) -> None:
    """A hole in a constant field does not spread: every 5 m pixel keeps the constant (GDAL alone gives NaN)."""
    values = np.full((58, 69), 7.0)
    values[18:28, 19:29] = np.nan  # a whole 5 m pixel's worth missing
    values[40, 40] = np.nan
    heights, _, _ = build(tmp_path, values)

    assert np.all(heights == pytest.approx(7.0, abs=1e-5))
    assert np.isnan(gdal_bilinear_of_whole(values)[1:4, 1:4]).any()  # what the normalisation avoids


def test_bilinear_keeps_isolated_data_and_is_nan_only_out_of_reach(tmp_path: pathlib.Path) -> None:
    """One valid 5 m square in a NaN field: its pixel gets its value, its neighbours too (in reach), far ones NaN."""
    values = np.full((58, 69), np.nan)
    values[18:28, 19:29] = 3.0  # 5 m pixel (2, 2)
    heights, _, _ = build(tmp_path, values)

    assert heights[2, 2] == pytest.approx(3.0)
    assert np.isnan(heights[0, 5]) and np.isnan(heights[5, 6])


def test_bilinear_same_file_for_any_block_size(tmp_path: pathlib.Path) -> None:
    """Built in 1 x 1, 2 x 2 or one block, the heights are identical, also next to gaps and the edge."""
    values = smooth_terrain(57, 63, seed=4)
    values[20:31, 10:25] = np.nan
    values[0:3, :] = np.nan
    results = [build(tmp_path, values, name=f"b{block}", block=block)[0] for block in (1, 2, 512)]

    for other in results[1:]:
        np.testing.assert_array_equal(results[0], other)


def test_mean_same_file_for_any_block_size(tmp_path: pathlib.Path) -> None:
    values = smooth_terrain(57, 63, seed=5)
    values[20:31, 10:25] = np.nan
    a = build(tmp_path, values, name="b1", method="mean", block=1)[0]
    b = build(tmp_path, values, name="b512", method="mean", block=512)[0]

    np.testing.assert_array_equal(a, b)


# ------------------------------------------------------------------------------------ file format


def test_file_format(tmp_path: pathlib.Path) -> None:
    """float32, NaN nodata, tiled 512 x 512, deflate with the floating-point predictor, area pixels."""
    _, dst, output = build(tmp_path, smooth_terrain(57, 63))

    with rasterio.open(output) as src:
        assert src.dtypes == ("float32",)
        assert np.isnan(src.nodata)
        assert src.profile["tiled"] is True
        assert src.block_shapes == [(512, 512)]
        assert src.compression.name.lower() == "deflate"
        assert src.tags(ns="IMAGE_STRUCTURE").get("PREDICTOR") == "3" or src.profile.get("predictor") == 3
        assert src.tags().get("AREA_OR_POINT") == "Area"


# ------------------------------------------------------------------------------ atomic + sources


def test_no_temporary_file_left_and_sources_written_last(tmp_path: pathlib.Path) -> None:
    source = write_source(tmp_path / "source.tif", smooth_terrain(57, 63))
    output = tmp_path / "dem_5m.tif"

    result = make_dem.build(source, output)

    sources_path = tmp_path / "dem_5m.sources.json"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["dem_5m.sources.json", "dem_5m.tif", "source.tif"]
    assert os.stat(sources_path).st_mtime_ns >= os.stat(output).st_mtime_ns
    sources = json.loads(sources_path.read_text())
    assert sources == result
    assert sources["source"]["size"] == os.stat(source).st_size
    assert sources["source"]["mtime_ns"] == os.stat(source).st_mtime_ns
    assert sources["method"] == "bilinear"
    assert sources["pixel_size_m"] == 5.0
    assert sources["shape"] == [6, 7]
    assert sources["bounds"] == [77000.0, 69975.0, 77035.0, 70005.0]
    assert sources["duration_s"] >= 0


def test_a_rebuild_replaces_the_file_and_its_sources(tmp_path: pathlib.Path) -> None:
    """A second build over an existing output replaces both files (the old sources file is removed first)."""
    source = write_source(tmp_path / "source.tif", np.full((57, 63), 1.0))
    output = tmp_path / "dem_5m.tif"
    make_dem.build(source, output)
    write_source(source, np.full((57, 63), 2.0))

    make_dem.build(source, output)

    with rasterio.open(output) as dst:
        assert np.nanmax(dst.read(1)) == pytest.approx(2.0)
    sources = json.loads((tmp_path / "dem_5m.sources.json").read_text())
    assert sources["source"]["mtime_ns"] == os.stat(source).st_mtime_ns


def test_command_line(tmp_path: pathlib.Path) -> None:
    source = write_source(tmp_path / "source.tif", smooth_terrain(57, 63))
    output = tmp_path / "out.tif"

    make_dem.main(["--source", str(source), "--output", str(output), "--method", "mean", "--block", "3"])

    assert json.loads((tmp_path / "out.sources.json").read_text())["method"] == "mean"


def test_parallel_jobs_give_the_same_file(tmp_path: pathlib.Path) -> None:
    values = smooth_terrain(57, 63, seed=6)
    values[20:31, 10:25] = np.nan
    serial = build(tmp_path, values, name="serial", block=2, jobs=1)[0]
    parallel = build(tmp_path, values, name="parallel", block=2, jobs=3)[0]

    np.testing.assert_array_equal(serial, parallel)
