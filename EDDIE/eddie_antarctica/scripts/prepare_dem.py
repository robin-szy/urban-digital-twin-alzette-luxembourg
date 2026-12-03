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
                   Defaults to the finest input. GDAL streams the merge (a few hundred MB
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
import json
import math
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import List, Sequence

import numpy as np
import rasterio
from rasterio.crs import CRS
from rasterio.vrt import WarpedVRT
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


# ---------------------------------------------------------------------------------------------------
# Memory-safe, I/O-friendly merge (2026-12-03). On a Windows computer the repository is bind-mounted
# into Docker through WSL2 (/mnt/c, 9p), where many small reads are very slow: the first in-memory
# merge (rasterio.merge) was killed for lack of memory (exit 137), and the windowed one that replaced
# it re-read the DEM's one-row strips for every window column and seemed to hang. Now each input is
# first copied as one sequential stream to the disk of the computer running the script (the
# container's own disk), GDAL warps them there into the output with bounded memory (GDAL_CACHE_MB,
# WARP_MEMORY_MB), and only the finished file is copied back. Progress is printed at least every
# PROGRESS_EVERY_S, and the run stops with a clear message after TIMEOUT_MIN.
# ---------------------------------------------------------------------------------------------------

# GDAL's block cache and warp buffer (MB): the merge needs about this much whatever the DEM's size.
GDAL_CACHE_MB = 128
WARP_MEMORY_MB = 128
# Progress lines at least this often (seconds).
PROGRESS_EVERY_S = 30
# The whole run fails with a clear message after this many minutes (environment PREPARE_DEM_TIMEOUT_MIN).
TIMEOUT_MIN = float(os.environ.get("PREPARE_DEM_TIMEOUT_MIN", "120"))
COPY_CHUNK = 16 * 1024 * 1024

_progress = {"phase": "starting", "done": "", "started": time.monotonic()}


def _elapsed() -> str:
    seconds = int(time.monotonic() - _progress["started"])
    return f"{seconds // 60} min {seconds % 60:02d} s"


def _report(phase: str, done: str) -> None:
    """Record the progress; the heartbeat prints it."""
    _progress.update(phase=phase, done=done)


def start_heartbeat() -> None:
    """Print the progress every PROGRESS_EVERY_S, and stop the run after TIMEOUT_MIN, from a daemon thread."""
    def beat() -> None:
        while True:
            time.sleep(PROGRESS_EVERY_S)
            print(f"    ... {_progress['phase']}: {_progress['done']} ({_elapsed()} elapsed)", flush=True)
            if time.monotonic() - _progress["started"] > TIMEOUT_MIN * 60:
                print(f"Error: preparing the master DEM took more than {TIMEOUT_MIN:g} min (stopped while "
                      f"{_progress['phase']}). Check that Docker has enough memory and disk space, or raise "
                      "PREPARE_DEM_TIMEOUT_MIN.", file=sys.stderr, flush=True)
                os._exit(124)  # pylint: disable=protected-access  # stop the stuck main thread too
    threading.Thread(target=beat, daemon=True).start()


def copy_with_progress(source: pathlib.Path, target: pathlib.Path, phase: str) -> None:
    """Copy a file as one sequential stream (fast even on a bind mount), reporting the MB copied."""
    total = source.stat().st_size
    copied = 0
    _report(phase, f"0 of {total / 2**20:,.0f} MB")
    with open(source, "rb") as src, open(target, "wb") as dst:
        while chunk := src.read(COPY_CHUNK):
            dst.write(chunk)
            copied += len(chunk)
            _report(phase, f"{copied / 2**20:,.0f} of {total / 2**20:,.0f} MB")


def _on_grid(ds, crs, res: float, west: float, north: float) -> bool:
    """True when a DEM's pixels are those of the output grid (same CRS and size, corners on the grid)."""
    if ds.crs != crs or not np.allclose(ds.res, (res, res)):
        return False
    col, row = (ds.transform.c - west) / res, (north - ds.transform.f) / res
    return abs(col - round(col)) < 1e-6 and abs(row - round(row)) < 1e-6


def merge_dems(new_files: Sequence[pathlib.Path], output: pathlib.Path,
               existing: pathlib.Path | None = None, resolution: float | None = None,
               work_dir: pathlib.Path | None = None) -> None:
    """
    Merge DEMs into one float32 GeoTIFF covering the union of their extents, without holding them in memory.

    The output grid is the one this script always used (rasterio.merge with target_aligned_pixels):
    the existing master's CRS (else the first file's), the finest input resolution, and the union of
    the extents snapped outwards to whole pixels. GDAL warps the inputs onto it in the order of
    precedence, the later over the earlier where they have data. Inputs already on the grid (a lone
    DEM, the usual case) are copied unchanged (nearest), their no-data turned into NaN; otherwise
    every input is resampled bilinearly.

    Parameters
    ----------
    new_files : Sequence[pathlib.Path]
        DEMs to merge. Where they overlap, later files take precedence over earlier ones.
    output : pathlib.Path
        Where to write the merged DEM (tiled, DEFLATE, BigTIFF when needed). Pixels no input covers are NaN.
    existing : pathlib.Path | None
        A previously merged DEM. It has the lowest precedence, and its CRS is kept.
    resolution : float | None
        Pixel size of the output, in the units of its CRS. Defaults to the finest input resolution.
    work_dir : pathlib.Path | None
        A folder on a fast local disk: the inputs are copied there first (default: output's folder).
    """
    from osgeo import gdal  # pylint: disable=import-outside-toplevel  # GDAL's own bindings, in the image

    gdal.UseExceptions()
    gdal.SetConfigOption("GDAL_CACHEMAX", str(GDAL_CACHE_MB))
    work_dir = work_dir or output.parent
    # Lowest precedence first: gdalwarp writes each source over the ones before it.
    ordered = ([existing] if existing else []) + list(new_files)
    with rasterio.open(existing or new_files[0]) as reference:
        target_crs = reference.crs

    # The grid, from the inputs' metadata only.
    extents, resolutions = [], []
    for path in ordered:
        with rasterio.open(path) as ds:
            print(f"    Input {path.name}: {path.stat().st_size / 2**20:,.0f} MB, {ds.width} x {ds.height} px, "
                  f"{ds.dtypes[0]}, no-data {ds.nodata}, {ds.crs}", flush=True)
            if ds.crs != target_crs:
                with WarpedVRT(ds, crs=target_crs) as vrt:
                    extents.append(tuple(vrt.bounds))
                    resolutions.append(min(vrt.res))
            else:
                extents.append(tuple(ds.bounds))
                resolutions.append(min(ds.res))
    res = resolution or min(resolutions)
    west = math.floor(min(e[0] for e in extents) / res) * res
    south = math.floor(min(e[1] for e in extents) / res) * res
    east = math.ceil(max(e[2] for e in extents) / res) * res
    north = math.ceil(max(e[3] for e in extents) / res) * res
    all_on_grid = True
    for path in ordered:
        with rasterio.open(path) as ds:
            all_on_grid = all_on_grid and _on_grid(ds, target_crs, res, west, north)

    # One sequential copy of each input to the local work folder (the inputs may be on a slow bind mount).
    local = []
    for index, path in enumerate(ordered):
        copy = work_dir / f"input_{index}{path.suffix}"
        print(f"==> Copying {path.name} to the local disk", flush=True)
        copy_with_progress(path, copy, f"copying {path.name}")
        local.append(copy)

    width, height = int(round((east - west) / res)), int(round((north - south) / res))
    print(f"==> Writing {width} x {height} px at {res:g} "
          f"({'copy, no resampling' if all_on_grid else 'bilinear resampling'})", flush=True)

    def progress(fraction, _message, _data):
        _report("writing the master DEM", f"{fraction:.0%}")
        return 1

    output.parent.mkdir(parents=True, exist_ok=True)
    _report("writing the master DEM", "0%")
    result = gdal.Warp(
        str(output), [str(path) for path in local],
        format="GTiff", dstSRS=target_crs.to_wkt(), outputBounds=(west, south, east, north),
        width=width, height=height, outputType=gdal.GDT_Float32, dstNodata="nan",
        resampleAlg="near" if all_on_grid else "bilinear", warpMemoryLimit=WARP_MEMORY_MB,
        multithread=False, callback=progress,  # one warp buffer (two with threads)
        creationOptions=["TILED=YES", "BLOCKXSIZE=512", "BLOCKYSIZE=512", "COMPRESS=DEFLATE", "BIGTIFF=IF_SAFER"],
    )
    if result is None:
        raise RuntimeError(f"GDAL could not write {output}")
    result = None  # closes (flushes) the output
    for path in local:
        path.unlink()


def install_master(merged: pathlib.Path, master: pathlib.Path) -> None:
    """
    Put a merged DEM in place as the master: copied next to it under a temporary name, then renamed,
    so an interrupted run never leaves a half-written master DEM. Its sources file is removed first
    and written only once the run is complete (main); start.sh rebuilds a master without one.
    """
    master.parent.mkdir(parents=True, exist_ok=True)
    partial = master.with_name(master.name + ".partial")
    print(f"==> Copying the master DEM to {master}", flush=True)
    copy_with_progress(merged, partial, "copying the master DEM back")
    sources_file(master).unlink(missing_ok=True)
    os.replace(partial, master)


def remove_stale(master: pathlib.Path) -> None:
    """Delete the temporary master a killed earlier run may have left."""
    partial = master.with_name(master.name + ".partial")
    if partial.exists():
        print(f"    Removing {partial.name}, left by an interrupted run", flush=True)
        partial.unlink()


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

    start_heartbeat()
    remove_stale(MASTER_DEM)
    # The work folder is on the local disk of the computer (or container) running this, not the
    # (possibly bind-mounted, slow) project folder.
    with tempfile.TemporaryDirectory() as work_dir:
        merged = pathlib.Path(work_dir) / "dem_merged.tif"
        print(f"==> Merging {len(new_files)} file(s)" + (f" into {existing}" if existing else " (new terrain)"),
              flush=True)
        merge_dems(new_files, merged, existing, args.resolution, work_dir=pathlib.Path(work_dir))
        MASTER_DEM.parent.mkdir(parents=True, exist_ok=True)
        if args.legacy_tiles:
            terrain_input = pathlib.Path(work_dir) / "dem_4326.tif"
            print("==> Reprojecting to EPSG:4326 and filling gaps")
            to_terrain_input(merged, terrain_input, args.height_offset)
            print("==> Tiling (legacy terrain)")
            subprocess.run([find_bash(), BUILD_TERRAIN.as_posix(), terrain_input.as_posix(), "--volume", args.volume],
                           check=True)
            install_master(merged, MASTER_DEM)
        else:
            # build_lidar_terrain.sh reads the master DEM: put the new one in place, and the previous
            # one back if tiling fails.
            backup = pathlib.Path(work_dir) / "previous_master.tif"
            if MASTER_DEM.is_file() and not args.no_tiles:
                shutil.copy2(MASTER_DEM, backup)
            install_master(merged, MASTER_DEM)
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
    print(f"==> Master DEM saved to {MASTER_DEM} ({MASTER_DEM.stat().st_size / 2**20:,.0f} MB, {_elapsed()})")
    print(f"==> Home camera set to {camera} in {CATALOG}")
    print("    Rebuild the map to pick it up: docker compose up -d --build terria_map "
          "(with docker-compose-dev.yml a hard refresh is enough)")
    if args.no_tiles:
        print("    Build the 3D terrain tiles next: bash scripts/build_lidar_terrain.sh --force")


if __name__ == "__main__":
    main()
