"""
Turn the master LiDAR DEM into the input of the Cesium terrain: EPSG:4326 with ellipsoid heights.

Usage (inside the backend image, which has rasterio and pyproj; scripts/build_lidar_terrain.sh runs it):
    python lidar_terrain_input.py <dem.tif> <output_dir>

The DEM heights are NG95 (Luxembourg levelling, above sea level); Cesium expects heights above the
WGS84 ellipsoid. Every pixel gets the EGM2008 geoid undulation N at its position added
(h = H + N), computed with pyproj from the EGM2008 grid (us_nga_egm08_25, downloaded by PROJ from
cdn.proj.org; PROJ_NETWORK=ON). N is computed on a coarse grid and interpolated: it varies by a few
centimetres over the DEM. Gaps are filled with the lowest height, as scripts/prepare_dem.py does
(ctb-tile reads no-data as real heights).

Memory (2026-12-03): nothing is held as a whole raster. The DEM is copied to <output_dir> as one
sequential stream (it may sit on a slow Windows bind mount), reprojected by GDAL in its own chunks
straight into a temporary tiled file (the same call as before, so the same heights), then the lowest
height is found, N added and the gaps filled band by band. Memory stays at a few
hundred MB whatever the size of the DEM; progress is printed at least every PROGRESS_EVERY_S, and
the run stops with a clear message after TIMEOUT_MIN (environment TERRAIN_INPUT_TIMEOUT_MIN).

Writes to <output_dir>:
    dem_4326_ellipsoid.tif   the tiler input
    geoid_egm2008.tif        N (metres) over the DEM, in the DEM's CRS, for the backend to place
                             water and buildings on the same surface (TERRAIN_GEOID_GRID)
    terrain_input.json       what was done (source, geoid model, N range)

The DEM itself is only read.
"""
import json
import os
import pathlib
import resource
import sys
import threading
import time

import numpy as np
import rasterio
from pyproj import Transformer
from rasterio.crs import CRS
from rasterio.transform import from_origin
from rasterio.warp import Resampling, calculate_default_transform, reproject
from rasterio.windows import Window
from scipy.interpolate import RegularGridInterpolator

GEOID_MODEL = "EGM2008 (EPSG:3855, PROJ grid us_nga_egm08_25)"
# Spacing of the points where N is computed, in pixels of the reprojected DEM.
GEOID_STEP_PX = 50
# Spacing of the geoid grid written for the backend, in metres.
GEOID_GRID_M = 50.0

# Rows of the reprojected DEM handled at a time (a multiple of the 512 px output tiles) and GDAL's
# block cache (MB): with GDAL's own chunked warp, a few hundred MB whatever the size of the DEM.
BAND_ROWS = 512
GDAL_CACHE_MB = 128
PROGRESS_EVERY_S = 30
TIMEOUT_MIN = float(os.environ.get("TERRAIN_INPUT_TIMEOUT_MIN", "180"))
COPY_CHUNK = 16 * 1024 * 1024
TILED = {"driver": "GTiff", "dtype": "float32", "count": 1, "compress": "deflate", "tiled": True,
         "blockxsize": 512, "blockysize": 512, "BIGTIFF": "IF_SAFER"}

_progress = {"phase": "starting", "done": "", "started": time.monotonic()}


def _elapsed() -> str:
    seconds = int(time.monotonic() - _progress["started"])
    return f"{seconds // 60} min {seconds % 60:02d} s"


def _report(phase: str, done: str) -> None:
    _progress.update(phase=phase, done=done)


def start_heartbeat() -> None:
    """Print the progress every PROGRESS_EVERY_S, and stop the run after TIMEOUT_MIN, from a daemon thread."""
    def beat() -> None:
        while True:
            time.sleep(PROGRESS_EVERY_S)
            print(f"    ... {_progress['phase']}: {_progress['done']} ({_elapsed()} elapsed)", flush=True)
            if time.monotonic() - _progress["started"] > TIMEOUT_MIN * 60:
                print(f"Error: preparing the terrain input took more than {TIMEOUT_MIN:g} min (stopped while "
                      f"{_progress['phase']}). Check Docker's memory and disk space, or raise "
                      "TERRAIN_INPUT_TIMEOUT_MIN.", file=sys.stderr, flush=True)
                os._exit(124)  # pylint: disable=protected-access  # stop the stuck main thread too
    threading.Thread(target=beat, daemon=True).start()


def copy_with_progress(source: pathlib.Path, target: pathlib.Path) -> None:
    """Copy a file as one sequential stream (fast even on a bind mount), reporting the MB copied."""
    total = source.stat().st_size
    copied = 0
    with open(source, "rb") as src, open(target, "wb") as dst:
        while chunk := src.read(COPY_CHUNK):
            dst.write(chunk)
            copied += len(chunk)
            _report(f"copying {source.name}", f"{copied / 2**20:,.0f} of {total / 2**20:,.0f} MB")


def undulation(lon: np.ndarray, lat: np.ndarray) -> np.ndarray:
    """EGM2008 geoid undulation N (metres) at WGS84 longitudes / latitudes."""
    to_geoid = Transformer.from_crs("EPSG:4979", "EPSG:4326+3855", always_xy=True)
    _, _, geoid_height = to_geoid.transform(lon, lat, np.zeros_like(lon))
    # An ellipsoid height of 0 is -N above the geoid.
    result = -np.asarray(geoid_height, dtype="float64")
    if not np.isfinite(result).all() or np.abs(result).max() < 1.0:
        raise RuntimeError("EGM2008 grid not available to PROJ (set PROJ_NETWORK=ON or install us_nga_egm08_25.tif)")
    return result


def bands(height: int):
    """Full-width row bands of BAND_ROWS rows."""
    for row in range(0, height, BAND_ROWS):
        yield Window(0, row, None, min(BAND_ROWS, height - row))


def main(dem_path: str, output_dir: str) -> None:
    dem_path, out = pathlib.Path(dem_path), pathlib.Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    start_heartbeat()
    dst_crs = CRS.from_epsg(4326)
    print(f"    DEM {dem_path.name}: {dem_path.stat().st_size / 2**20:,.0f} MB", flush=True)
    local_dem = out / "dem_input.tif"
    copy_with_progress(dem_path, local_dem)

    with rasterio.Env(GDAL_CACHEMAX=GDAL_CACHE_MB), rasterio.open(local_dem) as src:
        # The same grid as before (rasterio.warp.reproject onto calculate_default_transform).
        transform, width, height = calculate_default_transform(src.crs, dst_crs, src.width, src.height, *src.bounds)
        src_crs, src_bounds = src.crs, src.bounds
        print(f"==> Reprojecting {src.width} x {src.height} px to {width} x {height} px in EPSG:4326", flush=True)

        # Pass 1: reproject into a tiled temporary file. The same call as before, with a file instead of
        # an array as the destination: GDAL warps it in the same chunks (its default warp memory), so
        # the heights are identical, and writes them as it goes.
        reprojected = out / "dem_4326.tmp.tif"
        _report("reprojecting", "GDAL warp running")
        with rasterio.open(reprojected, "w+", height=height, width=width, crs=dst_crs, transform=transform,
                           nodata=np.nan, **TILED) as tmp:
            reproject(rasterio.band(src, 1), rasterio.band(tmp, 1), src_nodata=np.nan, dst_transform=transform,
                      dst_crs=dst_crs, dst_nodata=np.nan, resampling=Resampling.bilinear)
    local_dem.unlink()
    # The lowest height (the gap fill), read back band by band.
    lowest = np.inf
    with rasterio.Env(GDAL_CACHEMAX=GDAL_CACHE_MB), rasterio.open(reprojected) as tmp:
        for window in bands(height):
            heights = tmp.read(1, window=Window(0, window.row_off, width, window.height))
            if np.isfinite(heights).any():
                lowest = min(lowest, float(np.nanmin(heights)))
            _report("finding the lowest height", f"{(window.row_off + window.height) / height:.0%}")
    if not np.isfinite(lowest):
        raise ValueError(f"{dem_path} holds no valid heights")

    # N on a coarse grid of pixel centres, interpolated to every pixel.
    rows = np.unique(np.append(np.arange(0, height, GEOID_STEP_PX), height - 1))
    cols = np.unique(np.append(np.arange(0, width, GEOID_STEP_PX), width - 1))
    lon = transform.c + (cols + 0.5) * transform.a
    lat = transform.f + (rows + 0.5) * transform.e
    lon_grid, lat_grid = np.meshgrid(lon, lat)
    coarse = undulation(lon_grid.ravel(), lat_grid.ravel()).reshape(lat_grid.shape)
    interpolate = RegularGridInterpolator((rows, cols), coarse)
    all_cols = np.arange(width)

    # Pass 2: add N, fill the gaps with the lowest height, write the tiler input.
    stats = {"n_min": np.inf, "n_max": -np.inf, "n_sum": 0.0, "h_min": np.inf, "h_max": -np.inf, "gaps": 0}
    with rasterio.Env(GDAL_CACHEMAX=GDAL_CACHE_MB), rasterio.open(reprojected) as tmp, \
            rasterio.open(out / "dem_4326_ellipsoid.tif", "w", height=height, width=width, crs=dst_crs,
                          transform=transform, **TILED) as dst:
        for window in bands(height):
            window = Window(0, window.row_off, width, window.height)
            heights = tmp.read(1, window=window)
            band_rows = np.arange(window.row_off, window.row_off + window.height)
            geoid = np.empty(heights.shape, dtype="float32")
            for index, row in enumerate(band_rows):
                geoid[index] = interpolate(np.column_stack([np.full(width, row), all_cols]))
            gaps = np.isnan(heights)
            heights[gaps] = lowest
            heights += geoid
            dst.write(heights, 1, window=window)
            stats.update(n_min=min(stats["n_min"], float(geoid.min())), n_max=max(stats["n_max"], float(geoid.max())),
                         n_sum=stats["n_sum"] + float(geoid.sum(dtype="float64")),
                         h_min=min(stats["h_min"], float(heights.min())), h_max=max(stats["h_max"], float(heights.max())),
                         gaps=stats["gaps"] + int(gaps.sum()))
            _report("adding the EGM2008 geoid", f"{(window.row_off + window.height) / height:.0%}")
    reprojected.unlink()

    # N over the DEM in its own CRS, for the backend (a coarse grid: small).
    left, bottom, right, top = src_bounds
    grid_cols = int(np.ceil((right - left) / GEOID_GRID_M)) + 1
    grid_rows = int(np.ceil((top - bottom) / GEOID_GRID_M)) + 1
    grid_transform = from_origin(left - GEOID_GRID_M / 2, top + GEOID_GRID_M / 2, GEOID_GRID_M, GEOID_GRID_M)
    xs = left + np.arange(grid_cols) * GEOID_GRID_M
    ys = top - np.arange(grid_rows) * GEOID_GRID_M
    x_grid, y_grid = np.meshgrid(xs, ys)
    to_wgs84 = Transformer.from_crs(src_crs, "EPSG:4326", always_xy=True)
    grid_lon, grid_lat = to_wgs84.transform(x_grid.ravel(), y_grid.ravel())
    grid_n = undulation(np.asarray(grid_lon), np.asarray(grid_lat)).reshape(x_grid.shape).astype("float32")
    with rasterio.open(out / "geoid_egm2008.tif", "w", driver="GTiff", dtype="float32", count=1,
                       height=grid_rows, width=grid_cols, crs=src_crs, transform=grid_transform) as dst:
        dst.write(grid_n, 1)

    report = {
        "source_dem": str(dem_path.name),
        "geoid_model": GEOID_MODEL,
        "geoid_undulation_m": {"min": round(stats["n_min"], 3), "mean": round(stats["n_sum"] / (width * height), 3),
                               "max": round(stats["n_max"], 3)},
        "size_px": [width, height],
        "ellipsoid_heights_m": [round(stats["h_min"], 2), round(stats["h_max"], 2)],
        "gap_pixels_filled": round(stats["gaps"] / (width * height), 4),
    }
    (out / "terrain_input.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report), flush=True)
    peak_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    print(f"==> Terrain input written ({_elapsed()}, peak memory {peak_mb:,.0f} MB)", flush=True)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2])
