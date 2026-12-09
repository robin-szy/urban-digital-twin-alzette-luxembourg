# Design

## Context

Facts checked on 2026-12-09, in the running twin:

- **Grid:** `flood_grid.dem_grid()` covers the bounding box of the river lines (Alzette km 35–50, tributaries up to km 2) plus `GRID_MARGIN_M` = 1,100 m: 9,915 × 5,682 cells at `WATER_GRID_M` = 1 m (56.3 M). The REM corridor (700 m) is 33% of it, and the water of a level is 0.4–2.4%. Mesh: `WATER_MESH_M` = 2 m, so factor 2 and ~14 M mesh cells.
- **Method:** `LIVE_WATER_METHOD=rem` (gauge keys go to `rem.level_mesh` → `rem._level` → `flood_grid._mesh(key, computed, rem._area())`). `WATER_SURFACE_METHOD=sections` (scenario keys go to `flood_sections.level_mesh`, which places its own arrows at `flood_sections.py:~505–530`).
- **Timings, `g340_250_260`:** `compute_level` 1.6 s, `_mesh` 16.2 s (json 9.1 MB). For `g100_110_120`: 1.5 s + 14.0 s (2.5 MB). Profile of `_mesh`: `_node_values` 6 calls, 10.7–11.4 s cumulative; `terrain_height_offset` 428 calls, 4.7 s (`pyproj.CRS.__init__` 856×, 3.7 s; `GeoSeries.to_crs` 428×, ~1.9 s).
- **Arrow loop** (`flood_grid.py:646–669`): for each spacing (50, 200, 800 m) × river × target along the centreline, the nearest centreline point's `arrow_cells` entry. It is skipped when dry, otherwise appended as `[col, row, surface + terrain_height_offset([x], [y]), angle]`, rounded to 3 / 3 / 3 / 4 decimals.
- **`terrain_height_offset`** (`water_surface.py:184`): `GeoSeries(points_from_xy(x, y), crs).to_crs(geoid_crs)`, then a `RegularGridInterpolator` (linear, `bounds_error=False`, `fill_value=None`, so it extrapolates) + `TERRAIN_HEIGHT_OFFSET_M`. Without the geoid file it returns the constant. The node heights (`flood_grid.py:632`) already use one call per layer.
- **Caches today:** `rem._level` / `flood_sections._level` are `lru_cache(LEVEL_CACHE_SIZE=64)` in memory. `/stored_data` is a Docker volume (ext4, fast, writable), where `water_extent_cache` and `buildings_3d_cache` already live.
- **Tests:** `eddie_water_level` has no tests yet. Other plugins use `pytest` with `tests/conftest.py` and an `integration` marker (`eddie_aoi/README.md:133`). `pytest` 9.0.2 is in the backend venv. The plugin is mounted read-only at `/venv/lib/python3.11/site-packages/eddie_water_level`, and its `tests/` folder is not mounted.
- **`WATER_GRID_M=2`** fails today in `rem.rem_grid` (`cannot reshape array of size 4250136 into shape (94,4,2841,4)`): `rem.tif` was cut to a window that is a whole number of 1 m cells, not 2 m. This is not addressed here.

## Goals / Non-Goals

**Goals**
- The same drawn water, byte for byte, proven by tests: small synthetic samples for the arrow batching, reference levels for everything.
- A drawing cost that follows the water area, not the box.
- Each level drawn at most once per set of inputs, across restarts.

**Non-Goals**
- Precomputing all levels, more workers, a coarser grid, speeding up `compute_level`.
- Changing the drawing format, the URL (`format=r1`) or the map client.

## Decisions

### D1. Arrows: collect, look up once, then build (fix 1)

The arrow loop is factored into one helper, used by `flood_grid._mesh` and `flood_sections`:

```python
def _place_arrows(points, rivers, arrow_cells, is_wet, surface_flat, grid, cell) -> list:
    candidates = []                                   # (spacing index, flat cell, centreline index)
    for i, spacing in enumerate(ARROW_SPACING_M):
        for river in rivers:
            ...same selection as today...
            if flat < 0 or not is_wet(flat):
                continue
            candidates.append((i, flat, index))
    # one lookup for all arrows
    r, c = np.divmod(flats, grid["shape"][1]); x = ...; y = ...
    offset = terrain_height_offset(x, y, grid["crs"]) if candidates else np.empty(0)
    arrows = [[] for _ in ARROW_SPACING_M]
    for k, (i, flat, index) in enumerate(candidates):
        arrows[i].append([round(...), round(...), round(float(surface_flat[flat]) + float(offset[k]), 3), round(angle, 4)])
    return arrows
```

- `is_wet` hides the one difference between the two callers: `flat_wet[flat]` in `flood_grid`, `np.isfinite(surface[flat])` in `flood_sections`.
- `x` and `y` are computed with the same float64 expressions as today (`transform.c + (c + 0.5) * transform.a`), so each arrow's input point is bit-identical.
- **Why the values are exactly equal:** `pyproj` transforms and the linear `RegularGridInterpolator` evaluate each point independently. A batch of 428 points gives the same float64 per point as 428 single calls. This is what the tests in D4 check, not just assume.
- Optional, in the same step: cache the `Transformer` from grid CRS to geoid CRS in `terrain_height_offset` (`functools.lru_cache` keyed by CRS) and use `transformer.transform` instead of building a GeoSeries. The D4 tests must then also compare against the GeoSeries path. If they don't match bit for bit, this optional part is dropped.

**Alternative rejected:** precomputing offsets for all `arrow_cells` once at startup. After batching it would only save hundredths of a second, for more code and more memory.

### D2. Node values only for drawn nodes (fix 2)

Today, per layer, `_node_values` builds full-grid arrays (`np.where(own, surface, nan)`, block reductions to 14 M mesh cells, padding, four shifted picks), and the result is then indexed at the used nodes. Instead:

1. As today, compute `cells` / `layer_cells` / `used` (mesh resolution, boolean). These stay full-grid; they are boolean and cheap compared to the float passes.
2. `needed` = mesh cells adjacent to a used node (the dilation of `layer_cells` by one cell, 8-neighbour; equivalently, the four cells around each used node). This is a list of `(row, col)`, typically 10⁴–10⁶ instead of 14 M.
3. For the needed cells only, gather the `factor × factor` computation cells of `surface`, `depth` and `speed` with the layer's `own` mask applied (fancy indexing into an `(n, factor, factor)` array). Reduce per cell with **the same NumPy operations in the same axis order** as `_node_values` (`np.fmax.reduce(np.fmax.reduce(b, axis=2), axis=1)` for max; `isfinite().sum` and `nansum` over `(1, 2)` for mean).
4. Scatter the per-cell values into a NaN-filled `(rows + 2, cols + 2)` float32 array, the padded layout `_node_values` uses (one allocation of ~56 MB, no computation). Then for the used nodes take the four picks `padded[r + dr, c + dc]` for `dr, dc ∈ {0, 1}` and combine them in the same order as today (fmax chain for max; `np.stack` + `nansum` / counts for mean).

- **Identity:** each node value depends only on its four surrounding mesh cells, which depend only on their own computation cells. The arithmetic per value is the same operations in the same order, so the results are bit-identical. The reference-level hashes (D4) are the acceptance test. If a reduction-order difference shows up (float32 sums of four values), the gather is reshaped until it reproduces the original reduction exactly. Tolerances are not accepted.
- **Expected gain:** the ~11 s of float passes become proportional to the used cells. What remains full-grid per level is about 1–2 s: the boolean block reductions, the dilation, the node owners, and `compute_level` itself.

**Alternatives rejected:**
- Crop to the bounding box of the water: the river winds through the whole box, so the bounding box is nearly the box.
- `WATER_GRID_M=2`: coarser shoreline, and it needs a REM fix (Context).

### D3. Saved levels on disk (fix 3)

- **Where:** in `flood_grid.level_mesh(key)`, the single entry point for both methods, around the existing dispatch. Order: memory (the existing `lru_cache`s stay) → disk → draw and save.
- **Folder:** `WATER_LEVEL_MESH_CACHE_DIR`, default `/stored_data/water_level_mesh_cache/<stamp>/<key_text>.json.gz`, with `key_text` as in the URL (`g340_250_260`, `hq100`).
- **Stamp:** an MD5 prefix of these inputs:
  - `LEVEL_MESH_VERSION` (new constant, starting at 1; raised by hand whenever the drawing's output changes) and `rem.REM_FORMAT`
  - size and mtime of `TERRAIN_DEM`, `TERRAIN_GEOID_GRID`, the river kilometre GeoPackage and the scenario flood-hazard files (as `_extent_cache_file` already lists them)
  - the content of `rem.json` (the REM stamp)
  - the environment variables that shape the drawing: names starting with `WATER_` or `REM_`, ending with `_METHOD`, plus `MANNING_N` and `TERRAIN_HEIGHT_OFFSET_M`

  **No `__file__` stamps.** That is the lesson from the buildings cache: four byte-identical files recomputed after code edits.
- **Writing:** `json.dumps` → gzip (level 1, fast) → write to `<name>.tmp-<pid>` → `os.replace`. A crash leaves only a `.tmp-*` file, which is ignored and cleaned up.
- **Cleaning:** the first time a stamp is used in a process, the other `<stamp>` subfolders are deleted (they can never match again), and so are stale `.tmp-*` files.
- **Reading:** `gzip` + `json.loads` → the same dict as drawn. The endpoint is unchanged (`jsonify(mesh)`). Serving the gzip bytes directly is a possible later optimisation.
- **Size:** 2–14 MB JSON per level. Base64 compresses moderately, so at most a few GB for all ~980 historical levels, and far less in normal use.
- **Concurrency:** one backend process draws (gevent, `_LOCK`). Two processes drawing the same level would both write complete files, and `os.replace` keeps one; that is harmless.
- **Turning it off:** `WATER_LEVEL_MESH_CACHE_DIR=` (empty) disables the disk cache.

### D4. Tests: small samples first, then reference levels

A new `eddie_water_level/tests/` with a `conftest.py`. Run inside the backend container: the folder is copied to `/tmp` (or mounted read-only) and run with `/venv/bin/python -m pytest`.

**a. Unit tests, fix 1** (`test_arrow_offsets.py`, no twin data needed):

- **Synthetic geoid grid:** a small GeoTIFF in `tmp_path` (e.g. 6 × 5 cells, EPSG:4326, non-linear values). `TERRAIN_GEOID_GRID` is monkeypatched and `_geoid_grid.cache_clear()` called. Samples of 1, 2, 5 and 50 points in EPSG:2169, generated with a fixed seed, covering: duplicates, points exactly on cell centres, on cell edges, and outside the grid (extrapolation). Assert `np.array_equal(batch, np.array([single(p) for p in points]))`, exact equality.
- **Real geoid grid:** the same comparison on the real `geoid_egm2008.tif` when present (skipped otherwise), 20 points spread over the reach box.
- **Arrows of a small synthetic level:**
  - a grid of about 40 × 60 cells, 2–3 short rivers as centrelines, `arrow_cells` pointing into the grid (some `-1`), and a partly wet mask
  - assert that `_place_arrows` equals a **reference copy of the current loop**, kept in the test file verbatim from `flood_grid.py:646–669`
  - variants: no water (no arrows), all wet, a single river, the `flood_sections` wet rule
- **No geoid file:** all arrow offsets equal `TERRAIN_HEIGHT_OFFSET_M`.

**b. Unit tests, fix 2** (`test_node_values.py`):

- random float32 grids with NaNs (seeded, small: 30 × 40 cells, factor 2 and 3), random `layer_cells`
- assert that the sparse node values at the used nodes equal the original `_node_values(...).ravel()[used]` bit for bit, for "max" and "mean"
- edge cases: an empty layer, used nodes on the grid border, a single cell

**c. Unit tests, fix 3** (`test_level_cache.py`):

- tmp folder; save then load returns an equal dict
- a stamp change misses and removes the old subfolder
- a leftover `.tmp-*` is never served
- touching a `.py` file does not change the stamp
- an empty `WATER_LEVEL_MESH_CACHE_DIR` disables the cache

**d. Reference levels** (`test_reference_levels.py`, marker `integration`, in the twin):

- **Before any code change:** draw a small set of real levels with the current code and record, per key, the SHA-256 of the canonical JSON (`json.dumps(mesh, sort_keys=True, separators=(",", ":"))`), the arrow lists and the stats. The keys:
  - `g100_110_120` (normal), `g340_250_260` (high)
  - one low level, chosen from the last 30 days
  - `hq10` (sections path, its own arrows)
- Store them in `eddie_water_level/tests/reference_levels.json`: hashes only, a few KB; the 2–14 MB drawings are not committed.
- **After each fix:** the same keys must give the same hashes. On a mismatch, the test prints the first differing layer and field.
- The reference is tied to the current data. The file records the stamp of D3. If the stamp changes (new DEM), the test skips with a message rather than failing.

### D5. Order of work

Fix 1, then fix 2, then fix 3, each followed by its tests and the reference-level check. Fix 3 comes last, so that the reference checks of 1 and 2 always draw fresh and never read a saved level.

## Risks / Trade-offs

- **[Bit-identity of the sparse reductions]:** NumPy may sum the four float32 values in a different order once the array layout changes. → Mitigation: tests b and d compare bit for bit, and the gather is shaped to reproduce the reduction order (D2). If identity can't be reached, stop and report back rather than accept a tolerance.
- **[Stale saved levels]:** a code change that alters the output but forgets to raise `LEVEL_MESH_VERSION` would keep serving old drawings. → Mitigation: a comment at the constant, a mention in the plugin README, and the reference-level test fails on such a change (it draws fresh), which reminds the developer to raise the version.
- **[Disk use in `stored_data`]:** a few GB at most. Older stamps are removed automatically.
- **[Reference tied to data]:** a new DEM makes the reference levels inapplicable. → The test skips with a clear message, and the references are re-recorded with the old code before the next change.

## Open Questions

- None blocking. Precomputing all historical levels in Celery is left for a follow-up once D3 is in place.
