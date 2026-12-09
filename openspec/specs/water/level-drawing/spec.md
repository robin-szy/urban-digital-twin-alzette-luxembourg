# water/level-drawing Specification

## Purpose

TBD - created by archiving change speed-up-water-level-drawing. Update Purpose after archive.

## Requirements

### Requirement: Faster drawing does not change the drawn water

A level's drawing (`/water-surface-level/<key>.json`, for gauge keys and the flood scenarios `hq10`, `hq100`, `hqextreme`) SHALL be byte-identical to the drawing the code produced before this change, for the same data and settings. This covers every layer (cells, heights, flow, depth, km, river), every arrow at every level of detail, and the stats.

#### Scenario: Reference levels unchanged

- **WHEN** the reference levels recorded before the change are drawn again after it
- **THEN** each drawing's canonical JSON has the same SHA-256 as its reference

#### Scenario: A level without water

- **WHEN** a level leaves every cell dry
- **THEN** the drawing has empty layers and no arrows, as before, and no error is raised

### Requirement: Terrain offsets of arrows are looked up together

The terrain height offsets of a level's flow arrows SHALL be obtained with one lookup for all arrows of the level. The lookup SHALL return, for every point, exactly the value (`==`, not approximately) that a lookup of that point on its own returns.

#### Scenario: Small samples, batch against one by one

- **WHEN** `terrain_height_offset` is called once on a sample of points (1, 2, 5 and 50 points, including duplicates, points on geoid cell centres and edges, and points outside the geoid grid), and separately once per point
- **THEN** both give exactly the same float64 values, point for point, in the same order

#### Scenario: Arrows of a small synthetic level

- **WHEN** the arrows of a small synthetic level (a few rivers, partly wet) are placed by the batched code and by the previous one-call-per-arrow code
- **THEN** both give the same list of arrows, in the same order, with the same rounded columns, rows, heights and angles

#### Scenario: Without the geoid grid

- **WHEN** `TERRAIN_GEOID_GRID` does not exist
- **THEN** every arrow gets `TERRAIN_HEIGHT_OFFSET_M` as before

### Requirement: Drawing cost follows the water, not the grid

Per level, node values (heights, depths, speeds) SHALL be computed only for the mesh nodes drawn in that level, from the computation cells of the mesh cells around them. No per-level array of node values SHALL be computed over the whole mesh grid.

#### Scenario: Time of a large level

- **WHEN** the level `g340_250_260` is drawn on the 2026-12 data (1 m grid, 56 M cells) with its arrows
- **THEN** the drawing (`_mesh`) takes at most a third of its previous 16 s, measured in the backend container

### Requirement: Drawn levels are saved and reused

A drawn level SHALL be saved to disk the first time it is drawn, and served from disk afterwards, including after a backend restart. A saved level SHALL be written atomically, so a crash never leaves a partial file that is later served.

#### Scenario: After a restart

- **WHEN** a level was drawn, the backend is restarted, and the same level is requested
- **THEN** it is served from disk in under a second, and its JSON equals the drawn one

#### Scenario: Interrupted write

- **WHEN** the backend stops while a level is being saved
- **THEN** the next request finds no saved file for that level (or the complete one) and draws it again

### Requirement: Saved levels are invalidated only by what changes them

The validity of saved levels SHALL depend on the inputs of the drawing: the terrain DEM, the REM stamp (`rem.json`), the geoid grid, the river kilometre source, the flood hazard files of the scenarios, the water settings (environment variables of the water method, grid, mesh, REM and terrain offset), and an explicit `LEVEL_MESH_VERSION` constant raised when the drawing code changes its output. It SHALL NOT depend on the modification time of Python source files. When the inputs change, saved levels of the previous inputs SHALL be removed.

#### Scenario: Code edit that does not change the drawing

- **WHEN** a Python file of the plugin is edited without raising `LEVEL_MESH_VERSION`
- **THEN** the saved levels are still used

#### Scenario: New DEM

- **WHEN** `dem_merged.tif` changes size or modification time
- **THEN** no level saved for the previous DEM is served, and those files are deleted

#### Scenario: Changed water setting

- **WHEN** `WATER_MESH_M` or `LIVE_WATER_METHOD` changes
- **THEN** levels are drawn again under the new setting
