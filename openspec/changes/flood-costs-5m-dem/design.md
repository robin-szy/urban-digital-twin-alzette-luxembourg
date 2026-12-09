# Design

## Context

Checked on 2026-12-09:

- **Failures:** `eddie_flood_costs/flood_costs/depth_reconstruction.py`: `main()` builds a rectangle around the study area, the scenario water cells and the selected buildings (+5 m). `WindowedDEM(DEM_PATH, bounds)` then reads all of it into memory through GDAL (ctypes) and raises at more than 20,000,000 pixels (line 116). The Celery log of today has two failures: 12:04 (2.6 × 2.1 km, ~21.6 M px) and 12:49 (4.1 × 9.7 km, ~160 M px). The runs folder `/app/data/flood_costs/runs` shows 16 good runs on Dec 2 and 9 failed runs since Dec 5, all with an empty `depth_reconstruction/`.
- **DEM readers in flood costs:**
  - `WindowedDEM.values(xy)` (nearest pixel) at building footprint points (edges + 1 m grid, `_footprint_points`)
  - `_scenario_profile` (via the patched `rasterio.open`) at flood-extent edge points
  - `dem.metadata` / `window_pixels` in the report

  `DEM_PATH = paths.input_path('dem')` comes from `FLOOD_COSTS_INPUT_DEM`, which is set only on the `celery_worker` service (`docker-compose.override.yml:153`).
- **Old DEM:** the reports' `dem` section (from the file's header at run time) shows 11,462 × 16,369 px (Nov 7–8) and 2,463 × 3,560 px (Nov 20 – Dec 2), with 5 m pixels, edges on multiples of 5 m and `AREA_OR_POINT=Area`. The km 35–50 window was 832 × 1,945 px over 4,160 × 9,725 m.
- **Master DEM now:** `dem_merged.tif` is 114,617 × 163,687 px, 0.5 m, float32, NaN nodata, deflate, 512 × 512 tiles, no overviews. Its origin mod 5 m is (0.5, 4.0), so 5 m edges fall on master pixel edges. Read speed from the containers: 55–91 M px/s (two 4,096² windows), so the whole DEM takes ~3.5–6 min.
- **Comparison already made (in memory):** the mean of the 10 × 10 master pixels in each old 5 m pixel against the old `ground_elevation_m` gives:
  - median −0.1 to −0.4 cm
  - |diff| p50 3–4 cm, p90 18–21 cm, p99 0.64–0.93 m, max 3.6 m
  - no missing values
- **The build pattern to follow:** `start.sh` `build_master_dem()` runs `scripts/prepare_dem.py` with `docker run` in `$BACKEND_IMAGE`, with `EDDIE_DIR` mounted at `/project` (writable). `prepare_dem.py` writes `dem_merged.sources.json` last, as a completeness marker that `generate()` checks. Tests: `EDDIE/eddie_antarctica/tests/test_prepare_dem.py` uses small synthetic DEMs.

## Goals / Non-Goals

**Goals**
- Flood costs run again for any reach, on 5 m terrain comparable to the Dec 2 runs.
- No change to Devika's module.
- The file is derived and rebuilt automatically, like the other files derived from the master DEM.

**Non-Goals**
- Reproducing the lost original file exactly.
- 0.5 m flood costs (they would need block-wise reading in `WindowedDEM`).
- Changing the guard, the water, the REM or the terrain tiles.

## Decisions

### D1. A separate derived file, not a rebuilt master

`dem_flood_costs_5m.tif` lives next to `dem_merged.tif`. The master stays 0.5 m for the water, REM and terrain.
- Alternative rejected: going back to a 5 m master. That would undo the 0.5 m water, REM and terrain.

### D2. All of Luxembourg, on the 5 m grid of the old file

- **Extent:** the master DEM's bounds, snapped outward to multiples of 5 m. This gives about 11,462 × 16,369 px, the same size as the Nov 7 file. Every reach the master covers is covered.
- **Grid:** pixel edges on multiples of 5 m, matching the old file's grid. Every inner 5 m pixel is then exactly 10 × 10 master pixels. Edge pixels use the master pixels they contain.
- Alternative rejected: an Alzette-only cut. It saves a few minutes, and breaks the moment a reach outside it is chosen.

### D3. Mean of valid pixels; bilinear only if it matches the old heights better

- **Default:** the mean of the valid master pixels per 5 m square (`np.nanmean` per 10 × 10 block; NaN where none is valid).
- **Before building, a short comparison** (task 1.1): for the Dec 2 points, the mean against bilinear sampling at the 5 m pixel centre (what `prepare_dem.py`'s `merge(..., resampling=bilinear)` did) against the old heights. The method with the lower p90 is used, and the numbers are recorded in `.sources.json` and the commit.
- **Result (2026-12-09), |diff| to the old `ground_elevation_m` per old 5 m pixel:**

  | Run | Method | median | p50 | p90 | p99 | max |
  |---|---|---|---|---|---|---|
  | km 35–50 (7,741 px) | mean (numpy = GDAL average) | −0.1 cm | 0.031 | 0.177 | 0.637 | 3.60 m |
  | km 35–50 | GDAL bilinear | −0.1 cm | 0.018 | **0.102** | 0.354 | 1.71 m |
  | km 43–46 (1,771 px) | mean | −0.4 cm | 0.041 | 0.211 | 0.931 | 3.60 m |
  | km 43–46 | GDAL bilinear | −0.3 cm | 0.022 | **0.118** | 0.567 | 1.71 m |

  **Bilinear is used.** GDAL's bilinear *downsampling* is a triangle filter: a weighted average over the master pixels within one output pixel (5 m) of each 5 m pixel's centre.
- **GDAL's filter is not NaN-aware** (probed in the backend image, GDAL 3.7): one NaN master pixel makes the surrounding 3 × 3 output pixels NaN, and an isolated valid 5 m square comes out NaN. So the filter is applied in normalised form: the heights with NaN set to 0 and the valid-mask (1/0) are resampled with the same GDAL bilinear read, and each 5 m pixel is their quotient. Where all master pixels in reach are valid, this is GDAL's bilinear value (up to float rounding). Near gaps, it is the same weighted average over the valid pixels only. It is NaN only where no master pixel within the filter's reach is valid. The matches are not exact (2–5 % within 1 mm), so the old file was made from somewhat different source heights, as expected after Luiz's DEM was rebuilt.
- **Block independence:** each block is read with a margin of 2 output pixels (20 master pixels, more than the filter's reach of 10), copied into an in-memory dataset whose size is a multiple of 10 master pixels, resampled there, and cropped. So every 5 m pixel sees the same master pixels whatever the block size, and file edges see NaN outside the master.

### D4. Built block by block, written atomically

- **Blocks:** output in blocks of 512 × 512 px (5,120 × 5,120 master px, ~100 MB float32 per read), in the order of the master's tiles. Peak memory stays a few hundred MB, under the WSL limit and without stressing GDAL's cache (`GDAL_CACHEMAX=128` as for the REM).
- **File:** GTiff, float32, `nodata=NaN`, `TILED=YES`, 512 × 512 blocks, `COMPRESS=DEFLATE`, `PREDICTOR=3`, `BIGTIFF=IF_SAFER`, `AREA_OR_POINT=Area`. ~300 MB expected.
- **Atomic:** written to `dem_flood_costs_5m.tif.part`, renamed on success. Then `dem_flood_costs_5m.sources.json` is written last, with the source path, size and mtime of `dem_merged.tif`, the method, pixel size, grid origin, build time and duration, and the comparison statistics when known.
- **Where:** `EDDIE/eddie_antarctica/scripts/make_flood_costs_dem.py` (plain rasterio + numpy, both in the backend image), with arguments `--source`, `--output` and `--method {mean,bilinear}`.

### D5. Rebuilt by `start.ps1` / `start.sh`, like the master's other derivatives

`start.ps1` only runs `start.sh` through Git Bash, so the step goes in `start.sh` and both entry points get it.

- In `generate()`, `need_fc_dem=1` when `FORCE`, the master was rebuilt, or the 5 m file or its `.sources.json` is missing or older than `dem_merged.tif`.
- It runs with `docker run` in `$BACKEND_IMAGE` like `build_master_dem()`, mounting `/project` writable and the terrain folder through it.
- It is not fatal on failure: a warning that flood costs stay unavailable, as for the REM.

### D6. Configuration

`FLOOD_COSTS_INPUT_DEM=/app/data/terrain/dem_flood_costs_5m.tif` on `celery_worker`. `./data/terrain` is already mounted there read-only.

### D7. Checks

1. **Unit tests** (`tests/test_make_flood_costs_dem.py`, synthetic DEMs as in `test_prepare_dem.py`):
   - the mean of known 10 × 10 blocks
   - NaN ignored, and NaN where all are missing
   - an origin offset (0.5, 4.0) still gives edges on multiples of 5
   - the extent covers the source
   - tiled / compressed / nodata
   - the `.part` file is not left behind and `.sources.json` is written last
2. **Comparison with the Dec 2 heights**, run in the Celery container. The 5 m file is sampled by nearest pixel (as `WindowedDEM.values` does) at all saved points of `reach-20261202T110837Z` (km 35–50) and `reach-20261202T195147Z` (km 43–46). Acceptance: median |diff| ≤ 0.05 m and p90 ≤ 0.25 m. The full statistics are recorded.
3. **One real recompute** for km 35–50. It must finish with outputs. The report must show 5 m pixels and a window under 20 M px. Building count and damage totals are compared with the Dec 2 cached result, as a table for Devika rather than a pass/fail threshold.
4. **The existing `eddie_flood_costs` tests** still pass.

## Risks / Trade-offs

- **[Numbers differ from Dec 2]:** the rebuilt DEM isn't the original, and the top 1% of points differ by more than ~0.6 m. → Mitigation: the comparison table in check 3, and Devika informed before the results are used.
- **[Cold read slower than measured]:** a cold read of the 15 GB file through the Windows mount could be 2–3× slower than measured, which still means minutes. → Mitigation: block-wise processing with progress output, as `prepare_dem.py` prints.
- **[Wrong method choice]:** mean against bilinear is decided by the comparison in task 1.1, against measured old heights, not by assumption.
- **[Someone later points flood costs back at `dem_merged.tif`]:** the guard fails again. → Mitigation: a comment at `FLOOD_COSTS_INPUT_DEM` in the compose file, and a line in `data/README.md`.

## Open Questions

- Does anyone (Luiz, Devika) still have the original 5 m `dem_merged.tif`? If so, it could replace the rebuilt file and give exactly the Dec 2 numbers. This doesn't block the change.
- Does Devika want to stay on 5 m long term, or move to 0.5 m (block-wise reading in her module)? That would be a separate change.
