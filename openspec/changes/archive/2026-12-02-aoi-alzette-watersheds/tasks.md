# Tasks

## 1. Main-stem watershed variant

- [x] 1.1 Add `MODE_MAIN_STEM` and the `id_field` / `downstream_field` / `accumulation_field` options to `LookupVariant` in `eddie_aoi/eddie_aoi/variants.py`; reject the mode at declaration when the field names are missing; verify a unit test for the declaration check
- [x] 1.2 Implement the main-stem walk (design D1) in `LookupVariant.build`; verify unit tests on a small fixture network: a grazed tributary piece is excluded, a reach ending inside a piece keeps it whole, the chain stops where the reach stops
- [x] 1.3 Report the variant unavailable when the source lacks the three fields, naming them; verify a test that the 5 km fallback then applies and the result is degraded
- [x] 1.4 Verify against the real `einzugsgebiete.gpkg` for Alzette km 35–50: the selected `EZGID`s equal the main-stem chain listed in design Context, no feature with `FLAECHE_r` < 100 is included, and the result is in EPSG:2169
- [x] 1.5 Band along the river (design D1): union the main-stem pieces with a 500 m band along the centerline (flat at the reach ends), parameter `river_band_m` (key `watersheds_500`); bind the building-level datasets to it; verify unit tests, and on km 35–50, 60–65 and 60–67 that no point 50/150/450 m beside the river is outside the area

## 2. Two watershed variants and configuration

- [x] 2.1 Register `watersheds` (main-stem, `AOI_WATERSHEDS_PATH`) and `watersheds_gauged` (features, new `AOI_WATERSHEDS_GAUGED_PATH`) in `configured_registry` / `eddie_aoi/tasks.py`, both with the 5 km buffer fallback; add `("watersheds_gauged", {})` to the variants built per reach; verify `/aoi/variants` lists both as available
- [x] 2.2 Update `EDDIE/eddie_antarctica/docker-compose.override.yml` (both services): `AOI_WATERSHEDS_PATH=/app/src/static/geo/einzugsgebiete.gpkg`, `AOI_WATERSHEDS_GAUGED_PATH` (old value), `AOI_HQ_EXTREME_PATH`, `AOI_WATERWAYS_PATH`; confirm `/app/data/flood_hazard` is mounted for the AOI worker; verify `hq_extreme` reports available
- [x] 2.3 Rebind `precipitation` to `watersheds_gauged` and update the docstring in `eddie_weather/eddie_weather/export_watersheds.py`; verify the area for km 35–50 equals the previous `watersheds` area (same geometry hash)

## 3. Keys from bindings

- [x] 3.1 Add the `water_clip` binding (corridor 500) with a comment naming `water-level-control.js` as its consumer; verify a freshly selected reach has `corridor_500` built
- [x] 3.2 Replace `MODULE_CORRIDOR_KEY` in `eddie_aoi/publish.py` with the key of the `buildings` binding and adapt the default-shown logic; verify the reach's AOI init shows the watersheds polygon by default
- [x] 3.3 Replace both `corridor_500` literals in `eddie_aoi/wps.py`; verify the Execute response layer URL uses the bound key
- [x] 3.4 Change `current_area_filter` in `eddie_base_data/publish.py` to take the dataset and resolve its key; update callers in `eddie_flood_costs/flood_costs/blueprint.py` and `tasks.py`; verify the published views still return rows for the current reach
- [x] 3.5 Replace the literal in `eddie_flood_costs/flood_costs/blueprint.py:67` with `binding_for("building_population").key`
- [x] 3.6 Verify a repo search finds `corridor_500` only in `resolver.py` (bindings) and `water-level-control.js` (water clip)

## 4. Tributaries layer

- [x] 4.1 Add a cached waterways reader (reprojects to EPSG:2169) and the tributaries builder in `eddie_aoi/publish.py` (classes river/stream/canal, reach river name excluded, clipped to the `watersheds` geometry, output EPSG:4326)
- [x] 4.2 Add `GET /aoi/reach/<reach_id>/tributaries.geojson` to `eddie_aoi/blueprint.py`; verify for km 35–50 that it returns lines, none named `Alzette`, all within the watersheds polygon
- [x] 4.4 Revised source (design D5): build the tributaries from the official river-kilometre markers instead of OSM — streams whose mouth is within 400 m of the reach, drawn in full, split at marker gaps > 300 m, reach river excluded; remove `AOI_WATERWAYS_PATH` from the compose file; verify a unit test on synthetic markers and, for km 35–50, that the Drosbech and Peitruss appear in full and none of the airport fragments
- [x] 4.3 In `eddie_water_level/blueprint.py` `AOI_MAP_LAYERS`: keep `aoi-centerline`, add `aoi-tributaries` (stroke `#89cff0`, width 2), replace `aoi-corridor` with `aoi-watersheds` (key from binding); verify in Terria that the three layers appear under "Area of interest" and follow a reach switch *(verified 2026-12-02: init files list centerline, tributaries and watersheds_500 and follow the current reach across km 60-65, 60-67 and 35-50; the layers were seen by Robin in Terria; panel checkbox renamed after a Terria image rebuild)*

## 5. Rebind building-level datasets

- [x] 5.1 Record before-values for km 35–50: building count in `building_population`, 3D building count and CZML size, population total, water-fee total
- [x] 5.2 Rebind `buildings`, `building_population`, `flood_zones`, `dem_publish`, `landcover`, `addresses` to `watersheds`; reselect km 35–50; verify FOLLOWERS and the water-fee chain complete and every building with a population value has a 3D footprint
- [x] 5.3 Record after-values (same as 5.1) and check the 3D view's frame rate with the frame counter; write the comparison for Pegah *(after-values recorded 2026-12-02 for km 35-50 on watersheds_500: 13,283 buildings, 65,838 inhabitants, seasonal fee EUR 41,065 (unchanged), flood-risk fee EUR 58,433, 13,290 3D buildings / 12.9 MB CZML, loads in 0.4 s from cache; frame rate NOT measured by Claude (needs the browser) - to be checked with the frame counter)*
- [x] 5.4 After Devika confirms: rebind `flood_costs` to `hq_extreme` (or her choice); verify the flood-cost run completes and reports its variant as the domain

## 6. Tests and overview

- [x] 6.1 Update `eddie_aoi` tests that assert the old bindings or `MODULE_CORRIDOR_KEY`; run `pytest eddie_aoi` and the affected module tests
- [x] 6.2 Add a third sheet "After watersheds change" to `outputs/aoi_overview.xlsx` with the bindings and map layers after this change
