# Tasks

## 0. Baseline before any code change

- [x] 0.1 Create `eddie_water_level/tests/` with `__init__.py` and `conftest.py` (`integration` marker; a fixture that skips when `TERRAIN_DEM` or the REM cache is missing); document how to run it in the backend container (copy to `/tmp`, `/venv/bin/python -m pytest`) in `eddie_water_level/tests/README.md`
- [x] 0.2 Pick the low reference key from the last 30 days of `water_level_history` (rounded as `level_key` does)
- [x] 0.3 Record the reference levels with the **unchanged** code (design D4d): for `g100_110_120`, `g340_250_260`, the low key and `hq10`, store the canonical-JSON SHA-256, the arrow lists, the stats and the input stamp in `eddie_water_level/tests/reference_levels.json`; verify that two runs give identical hashes (the drawing is deterministic)
- [x] 0.4 Record the baseline times of `compute_level` and `_mesh` for `g340_250_260` and `g100_110_120` (expected ~1.6 s + 16.2 s and ~1.5 s + 14.0 s)

## 1. Arrow offsets in one lookup

- [x] 1.1 Write `tests/test_arrow_offsets.py` **first**, against the current code (design D4a): synthetic geoid GeoTIFF; samples of 1, 2, 5 and 50 points (seeded; duplicates, cell centres, cell edges, outside the grid); batch == one-by-one with `np.array_equal`; same on the real geoid grid (20 points, skipped without it); constant offset without the geoid file; verify all pass on the unchanged code
- [x] 1.2 Add the synthetic-level arrow tests: small grid (~40 × 60), 2–3 short rivers, `arrow_cells` with `-1` entries, partly wet; a reference copy of the current loop (`flood_grid.py:646–669`) in the test file; variants: no water, all wet, one river, the `flood_sections` wet rule (`isfinite(surface)`)
- [x] 1.3 Implement `_place_arrows` (design D1) in `flood_grid.py` and use it in `_mesh`; verify the 1.2 tests give identical arrow lists
- [x] 1.4 Use `_place_arrows` in `flood_sections.py` (replace the per-arrow loop around lines 505–530); verify the `flood_sections` variant of 1.2
- [x] 1.5 Optional (design D1): cached transformer in `terrain_height_offset`; keep it only if the 1.1 tests still pass bit for bit against the GeoSeries path, otherwise revert it
- [x] 1.6 Verify the reference levels (0.3) give the same hashes; measure `_mesh` for `g340_250_260` (expected ~4.5 s less) and confirm that `terrain_height_offset` is called at most 3 times per level (2 node layers + 1 arrow batch)

## 2. Node values only for drawn nodes

- [x] 2.1 Write `tests/test_node_values.py` (design D4b): seeded float32 grids with NaNs (30 × 40, factors 2 and 3), random layer cells; the original `_node_values(...).ravel()[used]` as the reference; "max" and "mean"; empty layer, border nodes, a single cell
- [x] 2.2 Implement the sparse node values (design D2) and use them in `_mesh` for height, depth and speed of both layers; no per-level full-grid float arrays left in `_mesh`; verify the 2.1 tests are bit-identical
- [x] 2.3 Verify the reference levels give the same hashes; if a float32 reduction-order difference appears, reshape the gather until identical (no tolerance), or stop and report
- [x] 2.4 Measure `_mesh` for `g340_250_260` and `g100_110_120` with fixes 1 + 2; the spec requires ≤ ⅓ of the baseline 16.2 s, and the target is ~2–3 s; record the new profile's top entries in the commit message

## 3. Saved levels on disk

- [x] 3.1 Write `tests/test_level_cache.py` (design D4c): save/load round trip equal; a stamp change misses and removes the old subfolder; `.tmp-*` never served; editing a `.py` file does not change the stamp; empty `WATER_LEVEL_MESH_CACHE_DIR` disables it
- [x] 3.2 Add `LEVEL_MESH_VERSION = 1` (with a comment on when to raise it), the stamp (design D3, no `__file__`), atomic gzip write, read, and cleanup of old stamps and stale `.tmp-*` files; wire them into `flood_grid.level_mesh`; verify the 3.1 tests
- [x] 3.3 Add `WATER_LEVEL_MESH_CACHE_DIR=/stored_data/water_level_mesh_cache` to the backend service in `EDDIE/eddie_antarctica/docker-compose.override.yml`
- [x] 3.4 Verify in the twin: draw `g340_250_260` (it gets saved), restart the backend, request it again: served from disk in < 1 s, and its canonical-JSON hash equals the reference
- [x] 3.5 Verify the reference-level test still draws fresh (bypasses the disk cache) so that it keeps catching output changes

## 4. Check in the twin and document

- [x] 4.1 Replay 14/07/2021 in the map: note the time to the last level and the slowest `status.json` in the request log, against 2026-12-09 (09:12–09:20: ~8½ min, status requests up to 38 s); replay it again and confirm the levels load from disk
- [ ] 4.2 Look at the water and the arrows of a high and a normal level in the map, against a screenshot taken before the change
- [x] 4.3 Document the disk cache, `LEVEL_MESH_VERSION` and the tests in the plugin docs (or the module docstring of `flood_grid.py` if the plugin has no README)
