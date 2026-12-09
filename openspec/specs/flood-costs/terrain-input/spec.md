# flood-costs/terrain-input Specification

## Purpose

TBD - created by archiving change flood-costs-5m-dem. Update Purpose after archive.

## Requirements

### Requirement: Flood costs are computed on a 5 m DEM derived from the master DEM

The flood-cost computation (`eddie_flood_costs`, `FLOOD_COSTS_INPUT_DEM`) SHALL read a DEM with 5 m pixels, derived from the master DEM `dem_merged.tif`. It covers the master DEM's whole extent, in EPSG:2169, with pixel edges on whole multiples of 5 m. The water surface, REM and 3D terrain SHALL keep reading the master DEM.

#### Scenario: Recompute for the full reach

- **WHEN** flood costs are recomputed for Alzette km 35–50 (`recompute_for_current_reach`)
- **THEN** the run completes and writes its depth reconstruction outputs, and its report shows a DEM with 5 m pixels and a window under the 20-million-pixel guard

#### Scenario: Reach anywhere in the master DEM

- **WHEN** a reach is selected anywhere the master DEM covers
- **THEN** the flood-cost DEM covers it too (no reach falls outside the 5 m file)

#### Scenario: Other modules unchanged

- **WHEN** the water surface, REM or 3D terrain read their DEM
- **THEN** they read `dem_merged.tif` (0.5 m) as before

### Requirement: Each 5 m pixel is derived from the master pixels in and around it

Each pixel of the flood-cost DEM SHALL be computed from the master DEM pixels in and around its 5 × 5 m square, by the resampling method chosen in the design. The comparison with the Dec 2 heights (task 1.1) chose GDAL's bilinear downsampling, the method `prepare_dem.py` used for the old 5 m file. Each pixel is then a weighted average of the master pixels within one 5 m pixel of its centre, with weights falling linearly with distance. Missing master pixels (NaN) SHALL be ignored: the weights are renormalised over the valid pixels. A 5 m pixel without any valid master pixel within the filter's reach SHALL be NaN. The result SHALL NOT depend on the block size the file is built in. The file SHALL be float32, NaN as nodata, tiled and compressed.

#### Scenario: Partly missing data

- **WHEN** some of the master pixels in reach of a 5 m pixel are NaN
- **THEN** the 5 m pixel is derived from the valid ones only, and it is NaN only when none in reach is valid

#### Scenario: Built in blocks

- **WHEN** the same source is built with different block sizes
- **THEN** the files are identical, pixel for pixel

#### Scenario: Grid alignment

- **WHEN** the master DEM's origin is not on a multiple of 5 m (the national DEM's is offset by 0.5 m and 4.0 m)
- **THEN** the 5 m pixel edges are still on whole multiples of 5 m, and each inner 5 m pixel covers exactly 10 × 10 master pixels

### Requirement: The flood-cost DEM matches the earlier 5 m results

Before it is used, the flood-cost DEM SHALL be compared with the ground heights the Dec 2 flood-cost runs saved per building sample point, at the same points. The median absolute difference SHALL be at most 0.05 m and the 90th percentile at most 0.25 m. The measured statistics SHALL be recorded.

#### Scenario: Comparison with the Dec 2 runs

- **WHEN** the 5 m DEM is sampled at the points of the Dec 2 runs for km 35–50 and km 43–46 (nearest pixel, as `WindowedDEM.values` samples)
- **THEN** the median absolute difference to their `ground_elevation_m` is at most 0.05 m and the 90th percentile at most 0.25 m

### Requirement: The flood-cost DEM is rebuilt when the master DEM changes

`start.sh` SHALL build the flood-cost DEM when it is missing, older than `dem_merged.tif`, or incomplete. Incomplete means its `.sources.json` (written last) is missing or older than the DEM. A file left by an interrupted build SHALL never be used.

#### Scenario: New master DEM

- **WHEN** `dem_merged.tif` is rebuilt and `start.sh` runs
- **THEN** the flood-cost DEM is rebuilt from it

#### Scenario: Up to date

- **WHEN** the flood-cost DEM and its `.sources.json` are newer than `dem_merged.tif`
- **THEN** `start.sh` does not rebuild it

#### Scenario: Interrupted build

- **WHEN** a build is interrupted
- **THEN** no file is left under the final name, or the next `start.sh` sees it as incomplete and rebuilds it
