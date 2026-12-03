"""
Merge DEM GeoTIFFs into the terrain's master DEM, then rebuild the Cesium terrain from it.

Usage: python scripts/prepare_dem.py <dem.tif> [<dem.tif> ...] [--new] [--resolution METRES]
                                     [--no-tiles | --legacy-tiles [--height-offset METRES] [--volume NAME]]

scripts/setup_terrain.sh runs this in Docker (no local Python packages needed) together with every
other step of a fresh setup.

  dem.tif          One or more DEMs. Where they overlap, later files win over earlier ones,
                   and all of them win over what is already in the master DEM.
  --new            Discard the master DEM and build the terrain from only these files.
  --resolution     Pixel size of the merged DEM, in the master's CRS units (metres for LUREF).
                   Defaults to the finest input. The merge works window by window (a few hundred MB
                   of memory whatever the size), so this only sets the output's detail and file size.
  --no-tiles       Only save the master DEM and home camera; build the 3D tiles afterwards with
                   scripts/build_lidar_terrain.sh.
  --legacy-tiles   Build the earlier terrain tiles instead (scripts/build_terrain.sh: a fixed height
                   offset, no geoid, into the stored_data Docker volume), which the map no longer shows.
  --height-offset  Legacy tiles only: added to every height. Default 0.
  --volume         Legacy tiles only: Docker volume mounted at /stored_data (passed to build_terrain.sh).
  --record-as      Path recorded as the source in dem_merged.sources.json instead of the (single)
                   input's own path, e.g. the host path when this runs in Docker.

Steps:
  1. Merge the inputs (and the existing master, unless --new) into one raster in the master's CRS,
     covering the union of all extents. Pixels no input covers are NaN.
  2. Save it as the master DEM (data/terrain/dem_merged.tif), the DEM the backend reads.
  3. Build the 3D terrain tiles the map shows from it with scripts/build_lidar_terrain.sh (Docker;
     ellipsoid heights with the EGM2008 geoid, into data/terrain/lidar_egm2008/). If that fails,
     the previous master DEM is put back, so it always describes the tiles that are served.
     With --legacy-tiles instead: reproject to EPSG:4326, apply the height offset, fill the NaN
     gaps with the lowest real height (ctb-tile reads no-data as real heights) and tile it with
     scripts/build_terrain.sh, then save the master.
  4. Record the sources and point the TerriaJS home camera (terriajs/catalog.json) at the terrain's
     extent.

The master DEM (data/terrain/dem_merged.tif) keeps the original heights, NaN gaps included, so the
offset and gap fill are re-applied from clean data on every run.
"""
import argparse
from contextlib import ExitStack
import json
import math
import os
import pathlib
import shutil
import subprocess
import tempfile
from typing import List, Sequence

import numpy as np
import rasterio
from affine import Affine
from rasterio.crs import CRS
from rasterio.vrt import WarpedVRT
from rasterio.windows import Window
from rasterio.warp import Resampling, calculate_default_transform, reproject, transform_bounds

PROJECT_DIR = pathlib.Path(__file__).resolve().parent.parent
MASTER_DEM = PROJECT_DIR / "data" / "terrain" / "dem_merged.tif"
CATALOG = PROJECT_DIR / "terriajs" / "catalog.json"
BUILD_TERRAIN = PROJECT_DIR / "scripts" / "build_terrain.sh"
BUILD_LIDAR_TERRAIN = PROJECT_DIR / "scripts" / "build_lidar_terrain.sh"
DEFAULT_VOLUME = "eddie_antarctica_antarctic_stored_data"

GEOTIFF_PROFILE = {"driver": "GTiff", "dtype": "float32", "count": 1, "nodata": np.nan,
                   "compress": "deflate", "tiled": True, "blockxsize": 512, "blockysize": 512}


def sources_file(master: pathlib.Path) -> pathlib.Path:
    """Return the JSON sidecar that records which files the master DEM was merged from."""
    return master.with_suffix(".sources.json")


def merge_dems(new_files: Sequence[pathlib.Path], output: pathlib.Path,
               existing: pathlib.Path | None = None, resolution: float | None = None) -> None:
    """
    Merge DEMs into one float32 GeoTIFF covering the union of their extents.

    Parameters
    ----------
    new_files : Sequence[pathlib.Path]
        DEMs to merge. Where they overlap, later files take precedence over earlier ones.
    output : pathlib.Path
        Where to write the merged DEM. Pixels no input covers are NaN.
    existing : pathlib.Path | None
        A previously merged DEM. It has the lowest precedence, and its CRS is kept.
    resolution : float | None
        Pixel size of the output, in the units of its CRS. Defaults to the finest input resolution.
    """
    # Never held in memory as a whole (2026-12-03: the remote computer's Docker killed the old in-memory
    # merge, exit 137): the output is written window by window (WINDOW_PX square), each input read
    # only over that window. The grid is the one rasterio.merge(..., target_aligned_pixels=True)
    # gave: the finest input resolution, the union of the extents snapped outwards to whole pixels.
    # Highest precedence first: the first valid value per pixel is kept ("first").
    paths = list(reversed(new_files)) + ([existing] if existing else [])
    with rasterio.open(existing or new_files[0]) as reference:
        target_crs = reference.crs
    with rasterio.Env(GDAL_CACHEMAX=GDAL_CACHE_MB), ExitStack() as stack:
        sources = []
        for path in paths:
            ds = stack.enter_context(rasterio.open(path))
            if ds.crs != target_crs:
                # Inputs in another CRS are reprojected on the fly (only the extent is read here).
                ds = stack.enter_context(WarpedVRT(ds, crs=target_crs, resampling=Resampling.bilinear,
                                                   dtype="float32", nodata=np.nan, warp_mem_limit=GDAL_CACHE_MB))
            sources.append(ds)
        res = resolution or min(min(ds.res) for ds in sources)
        west = math.floor(min(ds.bounds.left for ds in sources) / res) * res
        south = math.floor(min(ds.bounds.bottom for ds in sources) / res) * res
        east = math.ceil(max(ds.bounds.right for ds in sources) / res) * res
        north = math.ceil(max(ds.bounds.top for ds in sources) / res) * res
        width, height = int(round((east - west) / res)), int(round((north - south) / res))
        transform = Affine(res, 0.0, west, 0.0, -res, north)
        readers = [stack.enter_context(_GridReader(ds, target_crs, transform, width, height)) for ds in sources]

        output.parent.mkdir(parents=True, exist_ok=True)
        with rasterio.open(output, "w", height=height, width=width, crs=target_crs, transform=transform,
                           **GEOTIFF_PROFILE, BIGTIFF="IF_SAFER") as dst:
            for row in range(0, height, WINDOW_PX):
                for col in range(0, width, WINDOW_PX):
                    window = Window(col, row, min(WINDOW_PX, width - col), min(WINDOW_PX, height - row))
                    block = np.full((int(window.height), int(window.width)), np.nan, dtype="float32")
                    for reader in readers:
                        empty = np.isnan(block)
                        if not empty.any():
                            break
                        values = reader.read(window)
                        if values is not None:
                            block[empty] = values[empty]
                    dst.write(block, 1, window=window)


# Side of the square windows the merge works in (a multiple of the 512 px output tiles): about
# 16 MB per float32 array, so the merge needs a few hundred MB whatever the size of the DEM.
WINDOW_PX = 2048
# GDAL's block cache and warp memory, in MB.
GDAL_CACHE_MB = 256


class _GridReader:
    """
    Read a DEM over windows of the output grid, as float32 with NaN where it has no valid value.

    A DEM already on that grid (same CRS and pixel size, pixel corners on it: the usual single-file
    case) is read directly, values unchanged; any other through a WarpedVRT onto the grid (bilinear),
    which GDAL computes window by window within GDAL_CACHE_MB.
    """

    def __init__(self, ds, crs: CRS, transform: Affine, width: int, height: int):
        # An input in another CRS arrives as the WarpedVRT that gave its extent: warp its own dataset.
        warped = isinstance(ds, WarpedVRT)
        if warped:
            ds = ds.src_dataset
        self.ds = ds
        res = transform.a
        col = (ds.transform.c - transform.c) / res
        row = (transform.f - ds.transform.f) / res
        on_grid = (not warped and np.allclose(ds.res, (res, res))
                   and abs(col - round(col)) < 1e-6 and abs(row - round(row)) < 1e-6)
        self.offset = (int(round(row)), int(round(col))) if on_grid else None
        self.vrt = None if on_grid else WarpedVRT(ds, crs=crs, transform=transform, width=width,
                                                  height=height, resampling=Resampling.bilinear, dtype="float32",
                                                  nodata=np.nan, warp_mem_limit=GDAL_CACHE_MB)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if self.vrt is not None:
            self.vrt.close()

    def read(self, window: Window) -> np.ndarray | None:
        """The DEM over an output window (None when it does not reach it)."""
        if self.vrt is not None:
            data = self.vrt.read(1, window=window, masked=True)
        else:
            row0, col0 = int(window.row_off) - self.offset[0], int(window.col_off) - self.offset[1]
            rows, cols = int(window.height), int(window.width)
            top, left = max(row0, 0), max(col0, 0)
            bottom, right = min(row0 + rows, self.ds.height), min(col0 + cols, self.ds.width)
            if bottom <= top or right <= left:
                return None
            part = self.ds.read(1, window=Window(left, top, right - left, bottom - top), masked=True)
            data = np.ma.masked_all((rows, cols), dtype=part.dtype)
            data[top - row0:bottom - row0, left - col0:right - col0] = part
        values = data.astype("float32").filled(np.nan)
        values[~np.isfinite(values)] = np.nan
        return values


def to_terrain_input(merged: pathlib.Path, output: pathlib.Path, height_offset: float) -> None:
    """
    Turn the merged DEM into what ctb-tile needs: EPSG:4326, heights offset, and no no-data pixels.

    Parameters
    ----------
    merged : pathlib.Path
        The merged DEM, in any CRS, with NaN where there is no data.
    output : pathlib.Path
        Where to write the EPSG:4326 GeoTIFF.
    height_offset : float
        Metres added to every height.
    """
    dst_crs = CRS.from_epsg(4326)
    with rasterio.open(merged) as src:
        transform, width, height = calculate_default_transform(src.crs, dst_crs, src.width, src.height,
                                                               *src.bounds)
        heights = np.full((height, width), np.nan, dtype="float32")
        reproject(rasterio.band(src, 1), heights, src_nodata=np.nan, dst_transform=transform,
                  dst_crs=dst_crs, dst_nodata=np.nan, resampling=Resampling.bilinear)
    gaps = np.isnan(heights)
    if gaps.all():
        raise ValueError(f"{merged} holds no valid heights")
    heights[gaps] = np.nanmin(heights)
    heights += height_offset
    profile = {**GEOTIFF_PROFILE, "nodata": None}
    with rasterio.open(output, "w", height=height, width=width, crs=dst_crs, transform=transform,
                       **profile) as dst:
        dst.write(heights, 1)
    print(f"Terrain input: {width} x {height} px, heights {heights.min():.1f} to {heights.max():.1f} m, "
          f"{gaps.mean():.1%} gap pixels filled with the lowest height")


def set_home_camera(dem: pathlib.Path, catalog: pathlib.Path) -> dict:
    """
    Point the TerriaJS home camera at the DEM's extent, so the map opens centred on the terrain.

    Parameters
    ----------
    dem : pathlib.Path
        The DEM whose bounds become the home camera rectangle.
    catalog : pathlib.Path
        The TerriaJS catalog.json to update in place.

    Returns
    -------
    dict
        The new homeCamera rectangle, in degrees.
    """
    with rasterio.open(dem) as src:
        west, south, east, north = transform_bounds(src.crs, "EPSG:4326", *src.bounds)
    camera = {"west": round(west, 6), "south": round(south, 6), "east": round(east, 6), "north": round(north, 6)}
    content = json.loads(catalog.read_text(encoding="utf-8"))
    if content.get("homeCamera") == camera:
        # Unchanged: leave the file (and its line endings) as it is.
        return camera
    content["homeCamera"] = camera
    catalog.write_text(json.dumps(content, indent=2) + "\n", encoding="utf-8")
    return camera


def find_bash() -> str:
    """Return a bash executable, preferring Git Bash on Windows (WSL's bash cannot reach Docker Desktop paths)."""
    if os.name == "nt" and (git := shutil.which("git")):
        for parent in pathlib.Path(git).resolve().parents:
            if (candidate := parent / "bin" / "bash.exe").is_file():
                return str(candidate)
    if bash := shutil.which("bash"):
        return bash
    raise FileNotFoundError("bash not found; install Git for Windows or run scripts/build_terrain.sh yourself")


def main(argv: List[str] | None = None) -> None:
    """Parse the command line, merge, tile, then save the master DEM and home camera."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("dems", nargs="+", type=pathlib.Path)
    parser.add_argument("--new", action="store_true", help="ignore the current master DEM")
    parser.add_argument("--height-offset", type=float, default=0.0)
    parser.add_argument("--resolution", type=float)
    parser.add_argument("--volume", default=DEFAULT_VOLUME)
    tiles = parser.add_mutually_exclusive_group()
    tiles.add_argument("--no-tiles", action="store_true", help="only save the master DEM")
    tiles.add_argument("--legacy-tiles", action="store_true", help="build the earlier tiles (build_terrain.sh)")
    parser.add_argument("--record-as", help="source path recorded in dem_merged.sources.json")
    args = parser.parse_args(argv)
    if args.record_as and len(args.dems) != 1:
        parser.error("--record-as needs exactly one DEM")

    for dem in args.dems:
        if not dem.is_file():
            parser.error(f"DEM file not found: {dem}")
    new_files = [dem.resolve() for dem in args.dems]
    existing = None if args.new or not MASTER_DEM.is_file() else MASTER_DEM
    previous_sources = []
    if existing and sources_file(MASTER_DEM).is_file():
        previous_sources = json.loads(sources_file(MASTER_DEM).read_text(encoding="utf-8"))

    with tempfile.TemporaryDirectory() as work_dir:
        merged = pathlib.Path(work_dir) / "dem_merged.tif"
        print(f"==> Merging {len(new_files)} file(s)" + (f" into {existing}" if existing else " (new terrain)"))
        merge_dems(new_files, merged, existing, args.resolution)
        MASTER_DEM.parent.mkdir(parents=True, exist_ok=True)
        if args.legacy_tiles:
            terrain_input = pathlib.Path(work_dir) / "dem_4326.tif"
            print("==> Reprojecting to EPSG:4326 and filling gaps")
            to_terrain_input(merged, terrain_input, args.height_offset)
            print("==> Tiling (legacy terrain)")
            subprocess.run([find_bash(), BUILD_TERRAIN.as_posix(), terrain_input.as_posix(), "--volume", args.volume],
                           check=True)
            shutil.move(merged, MASTER_DEM)
        else:
            # build_lidar_terrain.sh reads the master DEM: put the new one in place, and the previous
            # one back if tiling fails.
            backup = pathlib.Path(work_dir) / "previous_master.tif"
            if MASTER_DEM.is_file():
                shutil.copy2(MASTER_DEM, backup)
            shutil.move(merged, MASTER_DEM)
            if not args.no_tiles:
                print("==> Tiling (3D terrain with the EGM2008 geoid)")
                try:
                    subprocess.run([find_bash(), BUILD_LIDAR_TERRAIN.as_posix(), "--force"], check=True)
                except (subprocess.CalledProcessError, OSError):
                    if backup.is_file():
                        shutil.move(backup, MASTER_DEM)
                    else:
                        MASTER_DEM.unlink()
                    raise

    # Newest first, matching precedence.
    recorded = [pathlib.Path(args.record_as)] if args.record_as else new_files
    sources = [str(path) for path in reversed(recorded)] + previous_sources
    sources_file(MASTER_DEM).write_text(json.dumps(sources, indent=2) + "\n", encoding="utf-8")
    camera = set_home_camera(MASTER_DEM, CATALOG)
    print(f"==> Master DEM saved to {MASTER_DEM}")
    print(f"==> Home camera set to {camera} in {CATALOG}")
    print("    Rebuild the map to pick it up: docker compose up -d --build terria_map "
          "(with docker-compose-dev.yml a hard refresh is enough)")
    if args.no_tiles:
        print("    Build the 3D terrain tiles next: bash scripts/build_lidar_terrain.sh --force")


if __name__ == "__main__":
    main()
