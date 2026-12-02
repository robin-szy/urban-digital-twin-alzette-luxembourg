# Proposal

## Why

The `watersheds` variant today comes from Lagloire's `eddie_weather/aoi_watersheds.gpkg`: six gauge-to-gauge sections of 53–380 km² each, every one containing all tributaries up to their sources. Any reach, even 3 km long, pulls in a whole section (e.g. Mersch, 294 km²). That suits rain accounting (everything that ends up at a gauge), but it is far too large as the area for buildings, population and the map.

A finer national sub-catchment layer is now available, `EDDIE/eddie_antarctica/src/static/geo/einzugsgebiete.gpkg` (1,600 features, already EPSG:2169, 361 in the Alzette basin, polygons of roughly 0.5–7 km). It carries a downstream link (`EZGID` → `UEZGID`) and the cumulative upstream area (`FLAECHE_r`, km²), so the Alzette's own sub-catchments can be told apart from its tributaries'. The team wants the AOI for building-level datasets and the map to be **the Alzette's own sub-catchments along the reach**, kept whole where the reach ends inside one.

At the same time, the 500 m corridor is hardcoded as `corridor_500` in seven places outside the binding registry, so rebinding datasets would leave counts, map framing and the water clip silently disagreeing.

## What Changes

- **New `watersheds` variant from `einzugsgebiete.gpkg`, main stem only.** A new lookup selection mode follows the river downstream link and, at each confluence, the branch with the larger cumulative area. Only main-stem sub-catchments the reach runs through are kept, each whole. Tributary sub-catchments are never included, even where the marker-built centerline grazes them at a confluence.
- **Lagloire's layer kept as `watersheds_gauged`.** Same file, same `MODE_FEATURES` behaviour, its own env var. `precipitation` is rebound to it, so his rain is unchanged and he can switch to `watersheds` himself.
- **Rebind to `watersheds`:** `buildings`, `building_population`, `flood_zones`, `dem_publish`, `landcover`, `addresses`.
- **Rebind `flood_costs` to `hq_extreme`** (approved by Devika, 2026-12-02), and configure `AOI_HQ_EXTREME_PATH` so the variant is available. Damage can only occur where water can reach; HQ10 and HQ100 lie inside HQextreme.
- **Keep the 500 m corridor for the water clip.** The water surface stays as it is (300 m drawn, clipped to `corridor_500` in the client); a new `water_clip` binding keeps `corridor_500` built for every reach now that no other dataset needs it.
- **Map "Area of interest" group:** the centerline as before, the `watersheds` polygon instead of the 500 m corridor, and a new **tributaries** layer in baby blue — the official watercourses (river-kilometre dataset) whose mouth is on the reach, each in full, the reach's own river excluded (revised during apply from OSM clipped to the watersheds; see design D5).
- **Remove hardcoded `corridor_500`** from `eddie_aoi/publish.py`, `eddie_aoi/wps.py` (2×), `eddie_base_data/publish.py`, `eddie_flood_costs/flood_costs/blueprint.py` and `eddie_water_level/blueprint.py`; each reads the key from the binding of the dataset it describes. `water-level-control.js` keeps `corridor_500` on purpose (water clip).
- **Overview workbook:** add a third tab to `outputs/aoi_overview.xlsx` describing the bindings after this change.

## Capabilities

### New Capabilities
<!-- None. -->

### Modified Capabilities
- `aoi/variants`: a main-stem selection mode for network-structured watershed layers; two watershed variants side by side.
- `aoi/resolution`: consumers take a dataset's variant key from its binding instead of a hardcoded key; a variant needed by a client stays built through its own binding.
- `aoi/selection`: the displayed area of interest is the watersheds polygon, with tributaries shown inside it.

## Impact

**Affected code**

- `eddie_aoi/eddie_aoi/variants.py` — new main-stem selection mode; register `watersheds` (new source) and `watersheds_gauged` (old source), both with the 5 km buffer fallback.
- `eddie_aoi/eddie_aoi/tasks.py` — `AOI_WATERSHEDS_PATH` now points at `einzugsgebiete.gpkg`; new `AOI_WATERSHEDS_GAUGED_PATH`; `("watersheds_gauged", {})` added to the variants built per reach.
- `eddie_aoi/eddie_aoi/resolver.py` — bindings as above, new `water_clip` binding.
- `eddie_aoi/eddie_aoi/publish.py`, `wps.py`, `blueprint.py` — watersheds instead of corridor as the shown area; new tributaries GeoJSON endpoint.
- `eddie_water_level/eddie_water_level/blueprint.py` — `AOI_MAP_LAYERS`: centerline, watersheds, tributaries.
- `eddie_base_data/eddie_base_data/publish.py`, `eddie_flood_costs/flood_costs/blueprint.py` — key from binding.
- `EDDIE/eddie_antarctica/docker-compose.override.yml` (two services) — env vars.
- `eddie_weather/eddie_weather/export_watersheds.py` — docstring points at `AOI_WATERSHEDS_GAUGED_PATH`.

**Behaviour changes other owners will see**

- **Pegah (building_population, water fees):** different building set and totals — sub-catchments are larger than the 500 m band (rough estimate 2–3× for km 35–50, unmeasured). Old and new counts to be reported.
- **Devika (flood_costs):** assessed buildings become those touching HQextreme instead of the 500 m corridor; "excluded/unresolved in corridor" counts change meaning. Needs her confirmation before apply (see design, Open Questions).
- **Lagloire (precipitation):** no change in area; stored rows were tagged `variant_key = 'watersheds'`, so the first run after the change recomputes under `watersheds_gauged`.
- **3D buildings:** more buildings in the CZML for the same reach; frame rate to be checked.

**Out of scope**

- Water surface (300 m + HQ within 1 km), REM (700 m), flood-cost depth reconstruction, water-fee gauge sections (km 35–50), `/weather/aoi` — unchanged.
