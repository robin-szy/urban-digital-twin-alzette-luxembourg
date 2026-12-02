# Design

## Context

`eddie_aoi` resolves every dataset's area through `resolver.BINDINGS`. The `watersheds` lookup variant (`MODE_FEATURES`: whole source features intersecting the centerline) reads `AOI_WATERSHEDS_PATH`, currently Lagloire's six gauge sections. Only `precipitation` is bound to it; building-level datasets use `corridor_500`.

Facts checked for this change:

- `einzugsgebiete.gpkg`, layer `Einzugsgebiete`: 1,600 MultiPolygons, `gpkg_geometry_columns.srs_id = 2169`, bounds x 31.9–110.6 km, y 49.6–160.9 km — already EPSG:2169, no reprojection. Fields: `EZGID` (unique, 1,600 distinct), `UEZGID` (downstream `EZGID`; 7 features point outside the layer = outlets), `FLAECHE_r` (cumulative upstream area, km²), `LEGENDE` (basin name, tributaries included), `GEBKZ`.
- Around km 35–50 the main-stem chain is visible in the data: 1599 → 1590 → 1582 → 1565 → 1571 → 1564 → 1532 → 1514 → 1499 → 1502 → 1474 → 1443, with `FLAECHE_r` 253.5 → 361.5; tributary pieces flowing into it have 1–44 km².
- OSM waterways (`data/raw/Buildings/luxembourg.gpkg`, `gis_osm_waterways_free`, in the container `/app/data/buildings/luxembourg.gpkg`): classes river 237, stream 13,635, canal 70, drain 359; the Alzette is named exactly `Alzette`.
- Literal `corridor_500` outside the registry: `eddie_aoi/publish.py:39` (`MODULE_CORRIDOR_KEY`), `eddie_aoi/wps.py:266,391`, `eddie_base_data/publish.py:87` (default of `current_area_filter`), `eddie_flood_costs/flood_costs/blueprint.py:67`, `eddie_water_level/blueprint.py:48`, `EDDIE/eddie_antarctica/terriajs/water-level-control.js:834` (clips the drawn water).
- `AOI_HQ_EXTREME_PATH` is not set in `docker-compose.override.yml`, so `hq_extreme` is unavailable today and has no fallback. The source exists: `/app/data/flood_hazard/HWGK2021_HQext/HWGK2021_HQext.shp` (used by `eddie_base_data`).

## Goals / Non-Goals

**Goals**
- `watersheds` = the reach river's own sub-catchments along the reach, whole, no tributaries.
- Lagloire's area unchanged, under `watersheds_gauged`.
- Building-level datasets and the map's area of interest on `watersheds`; flood costs on `hq_extreme`.
- Tributaries shown in baby blue inside the watersheds.
- No literal variant key left where a binding should decide.

**Non-Goals**
- Changing the water surface (300 m), REM, flood-cost depths, water-fee gauge sections, `/weather/aoi`.
- Supporting watershed layers without a downstream network (they fall back as before).

## Decisions

### D1. Main-stem selection as a new lookup mode, `MODE_MAIN_STEM`

Added next to `MODE_FEATURES` and `MODE_CLIP` in `variants.py`; `LookupVariant` gains optional field names `id_field`, `downstream_field`, `accumulation_field` (defaults `EZGID`, `UEZGID`, `FLAECHE_r`), required when the mode is main-stem.

Algorithm for a reach:
1. `candidates` = exploded source features intersecting the centerline.
2. `outlet` = the candidate with the largest accumulation (the most downstream piece the reach touches; a grazed tributary piece always has a smaller accumulation than the main-stem piece it flows into).
3. Walk upstream from `outlet`: `children` = features whose downstream id is the current id; `next` = the child with the largest accumulation. Continue while `next` is in `candidates`.
4. Result = the walked chain; dissolve as usual.

Why: the data itself says which pieces form the river, so the rough marker-built centerline only decides where the reach starts and ends, never whether a piece is the river. Alternative considered: keep a piece only if the centerline runs ≥ 50 m inside it — simpler and source-agnostic, but a heuristic that can still fail at awkward confluences. Chosen by the team (2026-12-02).

**Band along the river (added during apply, 2026-12-02):** on the map the main-stem-only area left one bank out wherever a tributary's catchment reaches the river — at confluences (Hesperange: pieces 1543, 1563, 1579 around main-stem slivers of 0.04 and 0.12 km²) and where a tributary runs alongside the river before joining (km 60–65: 700 m of north bank in piece 1630). Measured on km 35–50 / km 60–65: whole tributary catchments 113 / 43 km² (too large, up to 10.6 km away); whole tributary mouth pieces 56 / 34 km²; mouth pieces clipped to 500 m 37.6 / 13.8 km² (option C, briefly implemented: still left the bank at the km 60 end, which lies in a tributary of the next piece downstream); **main-stem pieces plus a 500 m band along the river 37.7 / 14.3 km² (chosen by the team)**. The band contains every tributary strip within 500 m, so C's extra step is not needed. Step 5 therefore unions the dissolved main-stem pieces with `centerline.buffer(river_band_m)` (flat caps, 64 segments per quadrant, like the corridor). `river_band_m` is a build parameter, so it is part of the variant key: the binding is `Binding("watersheds", {"river_band_m": 500.0})`, key `watersheds_500`. Verified: no point 50, 150 or 450 m beside the river is outside the area along km 35–50, 60–65 and 60–67, except exactly at the flat reach ends. Note: the variant cache invalidates on the source file only, so a change to this code needs the cached `watersheds_500` rows dropped (done during apply).

Availability: unavailable (with the missing field names) when the configured source lacks any of the three fields; the declared 5 km buffer fallback then applies, as for a missing file.

Edge: the chain must be contiguous; a candidate that is on the main stem but separated from the outlet by a non-candidate (not expected for a connected centerline) is dropped and logged.

### D2. Two watershed variants, two env vars

| Variant | Source env | Mode | Fallback |
|---|---|---|---|
| `watersheds` | `AOI_WATERSHEDS_PATH` → `/app/src/static/geo/einzugsgebiete.gpkg` | `main_stem` | buffer 5 km |
| `watersheds_gauged` | `AOI_WATERSHEDS_GAUGED_PATH` → `/venv/lib/python3.11/site-packages/eddie_weather/aoi_watersheds.gpkg` | `features` | buffer 5 km |

The existing variant cache invalidates `watersheds` on its own because its `source_sha256` changes with the new file. `watersheds_gauged` is a new key, so it is built fresh.

### D3. Bindings after the change

| Dataset | Before | After |
|---|---|---|
| buildings, building_population, flood_zones | corridor 500 | `watersheds_500` (main stem + 500 m band along the river) |
| dem_publish, landcover, addresses | corridor 300 | `watersheds_500` |
| flood_costs | corridor 500 | `hq_extreme` (approved by Devika, 2026-12-02) |
| precipitation | watersheds | `watersheds_gauged` |
| water_clip (new) | — | corridor 500 |
| water_gauges, dem_build | unchanged | unchanged |

`validate_binding` accepts all of them (`flood_costs` does not declare `measures` = HQextreme footprint). `dem_build` stays the envelope; the envelope is the bbox over all bound variants and already included the much larger gauge sections, so it does not grow.

### D4. Key from binding, not literal

`binding_for(dataset).key` replaces each literal:
- `eddie_aoi/publish.py`: `MODULE_CORRIDOR_KEY` → `SHOWN_AREA_KEY = binding_for("buildings").key`; the "exactly one shown by default" logic applies to that key, whatever its variant.
- `eddie_aoi/wps.py`: the Terria member after Execute shows the shown area; name "AOI watersheds - …".
- `eddie_base_data/publish.py`: `current_area_filter(conn, dataset)` takes the dataset and resolves its key; callers in `eddie_flood_costs` pass `"flood_costs"` — the rows are flood-cost results, so they are cut to the flood-cost area (corrected during apply; the draft said `"buildings"`).
- `eddie_flood_costs/flood_costs/blueprint.py:67`: `binding_for("building_population").key`.
- `water-level-control.js:834` keeps `corridor_500`: it is the water clip and is now backed by the `water_clip` binding (spec: a variant a client depends on is kept built).

### D5. Tributaries layer

New endpoints `GET /aoi/reach/<reach_id>/tributaries.geojson` and `GET /aoi/current/tributaries.geojson` in `eddie_aoi/blueprint.py`, built in a new module `eddie_aoi/waterways.py` (kept out of `publish.py`, which stays SQL-only).

**Source revised during apply (2026-12-02, team decision):** the first version clipped OSM waterways to the watersheds. On the map that showed short, unconnected, unnamed OSM fragments ~3 km from the river (drainage on the Findel plateau, inside main-stem piece 1443, whose link to the Alzette is culverted and not in OSM). The layer now uses the **official river-kilometre markers** the centerline is built from (`AOI_MARKERS_PATH`, both layers "primäre" and "sekundäre Gewässer", EPSG:2169, one point per 100 m, one stream per `TOPONYME`):
- per stream, markers ordered by `KILO_KM` and joined into a line, split where two consecutive markers are more than 300 m apart (so a gap is never bridged);
- a stream is a tributary of the reach when its mouth (its lowest-km marker) lies within 400 m of the reach centerline (the same tolerance as `TRIBUTARY_MOUTH_MAX_M` in `eddie_water_level`);
- the reach's own river is excluded by name;
- drawn over its full recorded length, NOT clipped to the watersheds. Clipped, km 35–50 would show only two ~600 m stubs (Drosbech, Peitruss), since the watersheds exclude the tributaries' catchments. The tributaries' catchments are not shown: the layer is display only and changes no dataset's area; the full contributing area is in `watersheds_gauged`.
- streams flowing into a tributary (second order) are not shown.

Not cached in the DB: ~12,000 points, read once per process. Style: stroke `#89cff0` (baby blue), width 2. `AOI_WATERWAYS_PATH` (OSM) is no longer used and removed from the compose file.

`eddie_water_level/blueprint.py` `AOI_MAP_LAYERS`: the `aoi-centerline` kind now adds two items, the centerline and the tributaries (the user's rule: tributaries whenever the centerline is shown), so the panel needs no extra checkbox; `aoi-watersheds` shows the area (`shown_area_key()`). `aoi-corridor` stays as an alias of `aoi-watersheds` until the Terria image is rebuilt with the new checkbox in `water-level-control.js`.

### D6. Configuration

`docker-compose.override.yml`, both services that set it today (lines 31 and 119): `AOI_WATERSHEDS_PATH` → new file, add `AOI_WATERSHEDS_GAUGED_PATH` (old value), `AOI_HQ_EXTREME_PATH=/app/data/flood_hazard/HWGK2021_HQext/HWGK2021_HQext.shp`, `AOI_WATERWAYS_PATH`. The `einzugsgebiete.gpkg` lives in `src/static/geo`, which is mounted at `/app/src/static/geo`; the flood-hazard directory must be mounted for the AOI worker (check during apply).

## Risks / Trade-offs

- **Bigger building sets.** Sub-catchments reach the ridges; for km 35–50 a rough bbox estimate is 2–3× the corridor and likely a large part of Luxembourg City. → Measure building counts and CZML size before/after (tasks), and report to Pegah.
- **Flood costs on HQextreme before Devika agrees.** → Apply the binding last; if she prefers otherwise it is one registry entry.
- **Outlet choice.** If the reach grazes the next downstream main-stem piece at its end, that piece is included whole (and becomes the outlet). Accepted: consistent with "cut pieces stay whole".
- **OSM naming.** Only the exact river name is excluded; a side channel of the Alzette named differently would show as a tributary. Acceptable for a display layer.
- **Lagloire's stored rain** tagged `watersheds` is no longer reused; one recompute under `watersheds_gauged`.

## Migration Plan

1. Ship variants and config (D1, D2, D6) with bindings unchanged except `precipitation` → `watersheds_gauged`; verify Lagloire's area is identical.
2. Add `water_clip`, remove literals (D4), add tributaries (D5).
3. Rebind building-level datasets (D3), then `flood_costs` after Devika confirms.
4. Select km 35–50 again so FOLLOWERS recompute; compare counts.

Rollback: restore the old `BINDINGS` entries and `AOI_WATERSHEDS_PATH`; cached variants invalidate by source hash.

## Open Questions

- ~~**Devika:** `flood_costs` on HQextreme, HQ100, or keep `corridor_500`?~~ Resolved 2026-12-02: HQextreme approved; buildings touching the extent are assessed (ST_Intersects, as the module already selects).
- ~~Does the AOI worker container mount `/app/data/flood_hazard`?~~ Yes (backend and worker), verified during apply.
