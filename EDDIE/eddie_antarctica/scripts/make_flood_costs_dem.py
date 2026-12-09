"""
Make the 5 m DEM the flood costs are computed on, from the master DEM.

Usage: python scripts/make_flood_costs_dem.py [--source dem_merged.tif] [--output dem_flood_costs_5m.tif]
                                              [--method bilinear|mean] [--block PX] [--jobs N] [--record-as PATH]

start.sh runs this in the backend image whenever the master DEM (data/terrain/dem_merged.tif) is newer
than the 5 m file, or the 5 m file is missing or incomplete.

Why: the flood costs (eddie_flood_costs, FLOOD_COSTS_INPUT_DEM) read the whole DEM window around a reach
into memory and stop above 20 million pixels. Until 2026-12-02 the master DEM had 5 m pixels; the national
0.5 m DEM has 100x more, so the flood costs failed. Their model was validated on 5 m terrain.

  --source     The master DEM. Default: data/terrain/dem_merged.tif next to this script's folder.
  --output     Default: data/terrain/dem_flood_costs_5m.tif. Written as <output>.part, renamed when complete;
               <output stem>.sources.json is written last and marks the file as complete.
  --method     bilinear (default): GDAL's bilinear downsampling (a triangle filter reaching one 5 m pixel
               from each pixel's centre), the method scripts/prepare_dem.py used for the earlier 5 m master
               DEM; it reproduced the heights the flood costs saved on 2026-12-02 best (p90 10-12 cm against
               18-21 cm for the mean). mean: the mean of the 10 x 10 source pixels inside each 5 m pixel.
               Both ignore missing (NaN) source pixels; a 5 m pixel is NaN only where no valid source pixel is
               in reach.
  --block      Output pixels per side of a processing block (default 512, the file's tile size).
  --jobs       Blocks processed in parallel (default 4; each needs about 0.5 GB with --block 512).
  --record-as  Source path recorded in the sources file instead of --source, e.g. the host path.

The output covers the source's extent snapped outward to multiples of 5 m (EPSG:2169 / LUREF), so its
pixel edges fall on multiples of 5 m like the earlier file, and each inner 5 m pixel is exactly 10 x 10
source pixels of the national 0.5 m DEM. Float32, NaN nodata, tiled 512 x 512, deflate.
"""
import argparse
import concurrent.futures
import json
import math
import os
import pathlib
import time
import warnings
from typing import List

import numpy as np
import rasterio
from rasterio.enums import Resampling
from rasterio.io import MemoryFile
from rasterio.transform import from_origin
from rasterio.windows import Window

TERRAIN_DIR = pathlib.Path(__file__).resolve().parent.parent / "data" / "terrain"
DEFAULT_SOURCE = TERRAIN_DIR / "dem_merged.tif"
DEFAULT_OUTPUT = TERRAIN_DIR / "dem_flood_costs_5m.tif"
PIXEL_M = 5.0
TILE = 512
PAD = 2  # output pixels read around each block: more than the bilinear filter's reach of one pixel
METHODS = ("bilinear", "mean")


def sources_file(output: pathlib.Path) -> pathlib.Path:
    """The file that records how <output> was made; written last, so it also marks <output> complete."""
    return output.with_suffix(".sources.json")


def grid(src) -> dict:
    """The 5 m grid covering a source, and how source pixels map onto it. ValueError if they do not fit."""
    res_x, res_y = src.res
    factor = PIXEL_M / res_x
    t = src.transform
    if (res_x != res_y or t.b or t.d or abs(factor - round(factor)) > 1e-9 or round(factor) < 1):
        raise ValueError(f"{src.name}: {res_x} x {res_y} pixels do not divide the 5 m grid into whole source pixels")
    factor = int(round(factor))
    west = math.floor(round(src.bounds.left / PIXEL_M, 9)) * PIXEL_M
    north = math.ceil(round(src.bounds.top / PIXEL_M, 9)) * PIXEL_M
    east = math.ceil(round(src.bounds.right / PIXEL_M, 9)) * PIXEL_M
    south = math.floor(round(src.bounds.bottom / PIXEL_M, 9)) * PIXEL_M
    # Source pixel of the 5 m grid's top-left corner (zero or negative: the grid starts at or before the source).
    col_shift, row_shift = (west - t.c) / res_x, (t.f - north) / res_y
    if abs(col_shift - round(col_shift)) > 1e-6 or abs(row_shift - round(row_shift)) > 1e-6:
        raise ValueError(f"{src.name}: its origin ({t.c}, {t.f}) is off its own pixel grid relative to the 5 m grid")
    return {"west": west, "north": north, "width": int(round((east - west) / PIXEL_M)),
            "height": int(round((north - south) / PIXEL_M)), "factor": factor,
            "col_shift": int(round(col_shift)), "row_shift": int(round(row_shift)), "crs": src.crs}


def source_pixels(src, g: dict, row0: int, col0: int, rows: int, cols: int) -> np.ndarray:
    """The source pixels under output pixels [row0, row0 + rows) x [col0, col0 + cols), NaN outside the source."""
    f = g["factor"]
    top, left = g["row_shift"] + row0 * f, g["col_shift"] + col0 * f
    out = np.full((rows * f, cols * f), np.nan, dtype="float32")
    r0, r1 = max(top, 0), min(top + rows * f, src.height)
    c0, c1 = max(left, 0), min(left + cols * f, src.width)
    if r0 < r1 and c0 < c1:
        data = src.read(1, window=Window(c0, r0, c1 - c0, r1 - r0)).astype("float32", copy=False)
        if src.nodata is not None and not np.isnan(src.nodata):
            data = np.where(data == src.nodata, np.float32(np.nan), data)
        out[r0 - top:r1 - top, c0 - left:c1 - left] = data
    return out


def bilinear(pixels: np.ndarray, factor: int) -> np.ndarray:
    """GDAL's bilinear downsampling by <factor>, ignoring NaN: resample heights (NaN as 0) and the valid-mask
    with the same filter and divide, so the weights are renormalised over the valid pixels (GDAL's own read
    turns every output pixel with a NaN in reach into NaN)."""
    valid = np.isfinite(pixels)
    rows, cols = pixels.shape[0] // factor, pixels.shape[1] // factor
    with MemoryFile() as memory, memory.open(driver="MEM", width=pixels.shape[1], height=pixels.shape[0], count=2,
                                             dtype="float32", transform=from_origin(0, 0, 0.5, 0.5)) as ds:  # any non-identity transform
        ds.write(np.where(valid, pixels, np.float32(0)), 1)
        ds.write(valid.astype("float32"), 2)
        del valid
        total, weight = ds.read(out_shape=(2, rows, cols), resampling=Resampling.bilinear)
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(weight > 0, total / weight, np.float32(np.nan)).astype("float32")


def mean(pixels: np.ndarray, factor: int) -> np.ndarray:
    """Mean of the valid source pixels in each <factor> x <factor> square; NaN where none is valid."""
    rows, cols = pixels.shape[0] // factor, pixels.shape[1] // factor
    # Each square's values along one contiguous axis, summed in float64: the same order (and result) for a
    # pixel whatever the block it is computed in.
    squares = pixels.reshape(rows, factor, cols, factor).transpose(0, 2, 1, 3).reshape(rows, cols, factor * factor)
    squares = np.ascontiguousarray(squares, dtype="float64")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)  # all-NaN squares
        return np.nanmean(squares, axis=2).astype("float32")


_worker = {}  # the source, opened once per process (worker processes; build() reopens it for each build)


def _open_worker(source: str | None) -> None:
    if _worker.get("src") is not None:
        _worker.pop("src").close()
    if source is not None:
        _worker["src"] = rasterio.open(source)


def compute_block(source: str, g: dict, method: str, row0: int, col0: int, rows: int, cols: int):
    """Heights of the output block [row0, row0 + rows) x [col0, col0 + cols)."""
    src = _worker["src"]
    if method == "mean":
        return row0, col0, mean(source_pixels(src, g, row0, col0, rows, cols), g["factor"])
    padded = bilinear(source_pixels(src, g, row0 - PAD, col0 - PAD, rows + 2 * PAD, cols + 2 * PAD), g["factor"])
    return row0, col0, padded[PAD:PAD + rows, PAD:PAD + cols]


def build(source: pathlib.Path, output: pathlib.Path, method: str = "bilinear", block: int = TILE, jobs: int = 1,
          record_as: str | None = None, log=None) -> dict:
    """Make the 5 m DEM <output> from <source>; return what was written to its sources file."""
    if method not in METHODS:
        raise ValueError(f"method must be one of {METHODS}, not {method!r}")
    log = log or (lambda message: None)
    started = time.monotonic()
    source, output = pathlib.Path(source), pathlib.Path(output)
    partial, record = output.with_name(output.name + ".part"), sources_file(output)
    stat = source.stat()
    with rasterio.open(source) as src:
        g = grid(src)
        source_info = {"path": record_as or str(source), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
                       "shape": [src.height, src.width], "pixel_size_m": list(src.res)}
    blocks = [(r, c, min(block, g["height"] - r), min(block, g["width"] - c))
              for r in range(0, g["height"], block) for c in range(0, g["width"], block)]
    log(f"==> {source.name} ({source_info['shape'][1]} x {source_info['shape'][0]} px at {source_info['pixel_size_m'][0]:g} m)"
        f" -> {output.name}: {g['width']} x {g['height']} px at 5 m, {method}, {len(blocks)} blocks, {jobs} job(s)")

    record.unlink(missing_ok=True)  # until the new file is complete, it must not look complete
    partial.unlink(missing_ok=True)
    profile = {"driver": "GTiff", "width": g["width"], "height": g["height"], "count": 1, "dtype": "float32",
               "crs": g["crs"], "transform": from_origin(g["west"], g["north"], PIXEL_M, PIXEL_M), "nodata": np.nan,
               "tiled": True, "blockxsize": TILE, "blockysize": TILE, "compress": "deflate", "predictor": 3,
               "BIGTIFF": "IF_SAFER"}
    try:
        with rasterio.open(partial, "w", **profile) as dst:
            dst.update_tags(AREA_OR_POINT="Area")
            work = [(str(source), g, method, *b) for b in blocks]
            step, reported = max(1, len(blocks) // 20), time.monotonic()

            def write(done: int, result) -> None:
                nonlocal reported
                row0, col0, heights = result
                dst.write(heights, 1, window=Window(col0, row0, heights.shape[1], heights.shape[0]))
                if done % step == 0 or time.monotonic() - reported > 60:
                    reported = time.monotonic()
                    elapsed = reported - started
                    log(f"    {done}/{len(blocks)} blocks, {elapsed:.0f} s, about {elapsed / done * (len(blocks) - done):.0f} s left")

            if jobs <= 1 or len(blocks) == 1:
                _open_worker(str(source))
                try:
                    for done, item in enumerate(work, 1):
                        write(done, compute_block(*item))
                finally:
                    _open_worker(None)
            else:
                with concurrent.futures.ProcessPoolExecutor(min(jobs, len(blocks)), initializer=_open_worker,
                                                            initargs=(str(source),)) as pool:
                    for done, result in enumerate(pool.map(compute_block, *zip(*work)), 1):
                        write(done, result)
        os.replace(partial, output)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise

    info = {"source": source_info, "method": method, "pixel_size_m": PIXEL_M, "crs": "EPSG:2169" if g["crs"].to_epsg() == 2169
            else g["crs"].to_wkt(), "shape": [g["height"], g["width"]],
            "bounds": [g["west"], g["north"] - g["height"] * PIXEL_M, g["west"] + g["width"] * PIXEL_M, g["north"]],
            "built_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "duration_s": round(time.monotonic() - started, 1),
            "script": "EDDIE/eddie_antarctica/scripts/make_flood_costs_dem.py"}
    record.write_text(json.dumps(info, indent=2) + "\n")
    log(f"==> {output} written ({output.stat().st_size / 2**20:,.0f} MB, {info['duration_s']:.0f} s)")
    return info


def main(argv: List[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[1].strip())
    parser.add_argument("--source", type=pathlib.Path, default=DEFAULT_SOURCE)
    parser.add_argument("--output", type=pathlib.Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--method", choices=METHODS, default="bilinear")
    parser.add_argument("--block", type=int, default=TILE)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--record-as", help="source path recorded in the sources file")
    args = parser.parse_args(argv)
    build(args.source, args.output, args.method, args.block, args.jobs, args.record_as,
          log=lambda message: print(message, flush=True))


if __name__ == "__main__":
    main()
