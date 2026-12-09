# Proposal

## Why

Since the national DEM replaced the 3 × 4 km Hesperange DEM (Dec 3), the water grid covers a 5.7 × 9.9 km box around the river (56 M cells at 1 m, before about 12 M). Drawing one gauge level (`/water-surface-level/<key>.json`) now takes 12–25 s. A flood-day replay asks for ~55 levels one after another. The backend is a single gevent worker, so every other request waits behind them: the request log of 2026-12-09 shows status requests taking 20–38 s while levels were drawn (09:12–09:20 and 10:43–10:48).

Measured in the backend on 2026-12-09 for `g340_250_260` (1 m grid): computing the water 1.6 s, drawing it 16.2 s. The profile of the drawing (`flood_grid._mesh`):

- **~4.7 s** in `terrain_height_offset`: called once per flow arrow (428 calls), each building a GeoSeries and two pyproj CRS objects (856 created) to convert a single point.
- **~11 s** in `_node_values`: node heights, depths and speeds computed over the whole 56 M-cell box, while water covers 0.24–1.35 km² of its 56 km² (0.4–2.4%).
- Each drawn level is kept only in memory (64 levels). A restart loses them, and the gauge history (2017–2026, rounded to 10 cm) has only ~980 distinct levels, so the same levels are drawn again and again.

## What Changes

1. **Arrow heights in one batch.** The flow arrows of a level (in `flood_grid._mesh` and in `flood_sections`) are collected first, and their terrain offsets are looked up with **one** `terrain_height_offset` call. Same arrows, same order, same values. Small-sample tests prove that the batched lookup gives exactly the same numbers as the per-arrow lookup.
2. **Drawing values only where there is water.** Node heights, depths and speeds are computed only for the mesh cells actually drawn (and their neighbours), not for every cell of the box. The drawn level stays byte-identical.
3. **Drawn levels saved to disk.** Each drawn level is stored under `/stored_data` (Docker volume) and reused after a restart. Saved levels are invalidated only by what changes the drawing: the DEM, the REM, the geoid grid, the river kilometres, the water settings, or an explicit `LEVEL_MESH_VERSION` in the code. Editing a Python file no longer invalidates them by itself.

Expected: one level ~17 s → ~2–3 s computed, well under a second when saved; a flood day ~15 min → ~2 min the first time, seconds afterwards. These are estimates to be measured in tasks.

## Out of scope

- Computing all ~980 historical levels ahead of time (Celery). This can follow once 3 exists.
- More gunicorn workers, coarser grids (`WATER_GRID_M=2` currently fails in `rem_grid`, see design), and the computation of the water itself (1.5 s).
- The buildings, flood-extent and trees caches. Their fingerprints also include source files, but changing them is a separate decision.

## Capabilities

### New Capabilities
- `water/level-drawing`: how a gauge or scenario level is drawn for the map: identical output, cost bounded by the water area, saved drawings and when they are invalidated.

### Modified Capabilities
<!-- None: no water-level spec exists yet. -->

## Impact

**Affected code**

- `eddie_water_level/eddie_water_level/flood_grid.py`: arrow placement factored into one helper with one offset call (lines 646–669); `_mesh` / `_node_values` computed on the drawn cells only; disk cache in `level_mesh`.
- `eddie_water_level/eddie_water_level/flood_sections.py`: the same arrow batching (lines ~505–530).
- `eddie_water_level/eddie_water_level/water_surface.py`: `terrain_height_offset` unchanged in behaviour, optionally with a cached transformer.
- New `eddie_water_level/tests/`: the first tests of this plugin (unit tests on small synthetic samples, plus integration checks against saved reference drawings).
- `EDDIE/eddie_antarctica/docker-compose.override.yml`: `WATER_LEVEL_MESH_CACHE_DIR` (default under `/stored_data`).

**Behaviour other people will see**

- The map draws the same water. Flood replays and the rest of the twin no longer freeze for minutes.
- A new folder in the `stored_data` volume. Its size is bounded by the distinct levels drawn: a few GB at most for every historical level, old versions removed automatically.
- Lagloire's Dec 8 change (`rem._wet` for the flood-day buildings) is not affected.
