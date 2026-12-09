# Proposal

## Why

Flood costs have not been recomputed since the master DEM was rebuilt on Dec 3. Every run of `eddie_flood_costs.tasks.recompute_for_current_reach` since then has failed: 9 runs on Dec 5, 6 and 9, all with empty output folders. The last good run was Dec 2, 19:51. The twin shows the error "Scoped DEM window exceeds the 20-million-pixel guard", and the popup still shows the cached Dec 2 numbers.

Checked on 2026-12-09:

- **`FLOOD_COSTS_INPUT_DEM` has always pointed at `dem_merged.tif`.** Until Dec 2 that file had **5 m** pixels. The `dem` section of all 100 saved flood-cost reports shows 11,462 × 16,369 px (Nov 7–8) and 2,463 × 3,560 px (Nov 20 – Dec 2), both at 5 m. Since Dec 3 it is Luiz's national LiDAR DEM at 0.5 m, 100× more pixels for the same area.
- **The window for km 35–50 grew from 1.6 M to ~160 M pixels** (`depth_reconstruction.WindowedDEM` reads the whole rectangle around the study area), so the 20 M guard stops the run.
- **A 5 m average of the national DEM reproduces the old heights.** Averaging the national 0.5 m pixels inside each old 5 × 5 m pixel under the buildings of the Dec 2 runs gives: median difference −0.1 to −0.4 cm, half within 3–4 cm, 90% within 18–21 cm, 99% within 0.6–0.9 m, at most 3.6 m (km 35–50: 7,741 pixels; km 43–46: 1,771 pixels). This was computed in memory; nothing was written.
- How the old 5 m file was made is not recorded. `prepare_dem.py` had a `--resolution` option and resamples bilinearly, but the command that was used is unknown, and the file itself is gone.

Devika's model was built and validated on that 5 m DEM. A 5 m DEM made from the national one keeps her results comparable and needs no change in her module.

## What Changes

- **New derived DEM for flood costs:** `EDDIE/eddie_antarctica/data/terrain/dem_flood_costs_5m.tif`. It is made from `dem_merged.tif` (all of Luxembourg), with 5 m pixels on whole multiples of 5 m in EPSG:2169 (like the old file). Each pixel is the average of the 10 × 10 national pixels inside it, ignoring missing values. Unless the comparison in the tasks shows that bilinear sampling (the old `prepare_dem.py` method) reproduces the old heights better, averaging is used. The file is tiled, compressed and float32 with NaN as nodata, plus a small `.sources.json` describing how it was made.
- **A build script** in `EDDIE/eddie_antarctica/scripts/`, run in the backend image like `prepare_dem.py`.
- **Part of the start pipeline:** `start.ps1` / `start.sh` (`start.ps1` runs `start.sh`) build the file in their "Generating data derived from data/raw" step, after the master DEM. That happens on a fresh setup, when the file is missing, when it is older than `dem_merged.tif`, after an interrupted build, and with the force option. Nobody builds it by hand. It takes a few minutes, and only when needed.
- **`FLOOD_COSTS_INPUT_DEM`** in `docker-compose.override.yml` (Celery worker) points at the new file.
- **Checks:**
  - unit tests of the script on small synthetic DEMs
  - a comparison of the new file with the ground heights saved by the Dec 2 runs
  - one flood-cost recompute for km 35–50 that must complete, with its totals compared to the Dec 2 cached results

## Out of scope

- Any change to `eddie_flood_costs` (Devika's module). The 20 M guard stays as it is.
- Reading only the DEM blocks under the buildings, which flood costs would need for 0.5 m input. That is the alternative if Devika wants 0.5 m later.
- The water, REM and 3D terrain, which keep using the 0.5 m `dem_merged.tif`.

## Capabilities

### New Capabilities
- `flood-costs/terrain-input`: the terrain flood costs are computed on. Its resolution and grid, how it is derived from the master DEM, when it is rebuilt, and how it is checked against the earlier 5 m results.

### Modified Capabilities
<!-- None: no flood-costs spec exists yet. -->

## Impact

**Affected code and configuration**

- New `EDDIE/eddie_antarctica/scripts/make_flood_costs_dem.py` and its tests in `EDDIE/eddie_antarctica/tests/`.
- `start.sh`: a build step in `generate()`, after the master DEM.
- `EDDIE/eddie_antarctica/docker-compose.override.yml`: `FLOOD_COSTS_INPUT_DEM` of the `celery_worker` service.
- `data/README.md`: the new derived file.

**Who sees what**

- **Devika:** her flood costs compute again, on a 5 m DEM like before Dec 3. The numbers will be close to, but not exactly, the Dec 2 ones (the DEM is rebuilt, not the original). She should be told before the results are used.
- **Everyone:** a new ~300 MB file in `data/terrain/` (git-ignored like `dem_merged.tif`), built once in a few minutes by `start.sh`.
