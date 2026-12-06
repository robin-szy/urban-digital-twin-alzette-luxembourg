# Systems inventory: Alzette digital twin

State as of 2026-12-02 (see "Map changes of 2026-12-02" below), after the Casual / In-depth UI work and the In-depth panel restructure. Paths are relative to the repository root;
`EDDIE/…` is `EDDIE/eddie_antarctica/…`.

**UI**: where a system can be used from the map. *Casual* is the simple panel (`terriajs/casual-ui.js`),
*In-depth* the full panels (`terriajs/water-level-control.js`), *Terria* the generic TerriaJS catalogue / workbench.
In-depth paths read *Category ▸ control*; the central panel's categories are, in order, **Time, Rain, River,
Terrain & Buildings, Names**; the **Floods** tick box in River opens the Floods panel (collapsibles **Floods** and **Zones**).
**Status**: functional · data-blocked (works, but the data it needs is missing on this machine) · backend-only
(configured by environment variables, needs a restart) · dead (unused code).

## Map and UI

| System | Where | UI | Parameters a user can change | Status |
|---|---|---|---|---|
| Setup and start (one command) | `start.sh` / `start.ps1`; `.env.example`; `data/README.md` | None (terminal) | `--force`, `--no-generate`; `stop`, `logs`, `status`, `reset [--volumes]` | Functional: checks Docker, `.env` and `data/raw/`, generates the derived data in containers, starts and health-checks the stack |
| Mode selection (entry screen, mode switch) | `EDDIE/terriajs/twin-mode.js` | Entry screen; Casual / In-depth switch at the top of the map | Mode (remembered in localStorage) | Functional (new) |
| Casual panel | `EDDIE/terriajs/casual-ui.js` | Casual | Day, play / pause, timeline; 5 on/off buttons; **panel position** (drag by the top bar, mouse or touch; kept on screen and in localStorage `casual-panel-position`; double-click the bar or ↺ to reset) | Functional |
| Shared twin state and API (`window.AlzetteTwin`) | `EDDIE/terriajs/water-level-control.js` | Used by both modes | – | Functional (new) |
| In-depth central panel and movable panels | `water-level-control.js` (`build`, `makePanel`) | In-depth | Panel position / size, open categories (kept); the River ▸ Floods tick box opens / closes the Floods panel (state kept) | Functional |
| 3D water surface (animated mesh, flow arrows, velocity on hover) | `water-level-control.js` (`buildLevel`, `updateWater`); backend `eddie_water_level/water_surface.py`, `flood_grid.py`, `flood_sections.py`, `rem.py` | Casual *Show river*; In-depth River ▸ Water surface, River ▸ River panel | Show / hide; flow arrows; **ripple size, ripple period, wave strength, animation fps** (new) | Functional |
| Gauge levels: live, manual, per-gauge use, fly to gauge | `water-level-control.js`; `eddie_water_level/blueprint.py` (`/water-level/*`) | In-depth River ▸ River panel, Time ▸ Live replay panel; Casual *Back to now* | Stage per gauge, common slider, gauges used, **live check interval** (new) | Functional |
| Gauge collector service (heichwaasser.lu → `water_level_history`) | `gauge_collector/` (port 5002, every 15 min) | Indirect (live level, replay days) | `COLLECT_INTERVAL_MIN` | Functional, backend-only (its HTTP API has no CORS, so it is not called from the map) |
| Day replay of stored gauge readings | `water-level-control.js` (`replayDay`); `/terria-water-init/date/…` | Casual date + play / pause / timeline; In-depth Time ▸ Data replay panel | Day, **playback speed** (new), gauges used | Functional |
| Flood scenarios HQ10 / HQ100 / HQextreme (water fills the official extent) | `water-level-control.js` (`setScenario`); `water_surface.scenario_wse` | In-depth Floods panel ▸ Floods | Scenario | Functional |
| Flood report (per scenario, HTML) | `eddie_buildings/flood_report.py` (`/flood-report/…`) | In-depth Floods panel ▸ Floods (link) | – | Functional |
| Flood zones (official HWGK 2021 hazard maps) | `/flood-zones/<scenario>.geojson` (`eddie_water_level/blueprint.py`); colour: `FLOOD_ZONE_STYLE` there, the only definition (dark purple `#4b1d6e`, fill opacity 0.35, outline `#2a0d40`), also sent in `/map-layers/status.json` for the Zones legend | Casual *Show flood areas* (HQ100); In-depth Floods panel ▸ Zones (HQ10, HQ100, HQextreme, with a colour swatch) | Which zones | Functional |
| 3D buildings coloured by flooding | `eddie_buildings/buildings_3d.py` (`/buildings-3d.czml`) | Casual *Show buildings*; In-depth Terrain & Buildings ▸ Buildings | Show / hide | Functional; statuses read "none", "touched", "footprint fully covered" (was "fully flooded"). 2026-12-05 fix: empty attributes are left out of the CZML (Cesium dropped the whole layer on one `null` property) |
| POIs inside buildings (building description) | `buildings_3d.building_pois` (spatial join, once per reach) on `place_names.building_pois`; template section in `terriajs/flood-cost-popup.js` | Click a building: section *POIs inside this building* (name, category in its legend colour, OSM class), only when it has some | – | Functional (new) |
| Secondary rivers and streams (display only, no water) | `eddie_buildings/secondary_rivers.py` (`/secondary-rivers.czml`), layer kind `secondary-rivers` in the init files; data `data/raw/Rivers/cours-deau.gpkg` (AGE "Cours d'eau", data.public.lu, CC0), downloaded by `start.sh` when missing | Casual *Show river* (with the water); In-depth River ▸ Secondary rivers & streams | Show / hide | Functional (new); without the data file the toggle is disabled and the console warns |
| 3D trees (display only) | `eddie_buildings/trees.py`: 3D Tiles at `/trees/<reach>/<scope>/<version>/tileset.json` (GPU-instanced glTF tiles, `/trees.json?scope=aoi|all` tells the current URL), layer kind `trees` (`trees.all`: ignore the AOI) in the init files; area: AOI binding `trees` in `eddie_aoi/resolver.py`, `"trees"` in `/map-layers/status.json`; data `data/raw/Trees/ACT2024_LiDAR_Trees_points.gpkg` (ACT "LiDAR 2024 - Arbres", data.public.lu, CC0), downloaded by `start.sh` when missing; prepared per reach in `/stored_data/trees_cache` (with the buildings, by `/aoi/status`) | In-depth Terrain & Buildings ▸ Buildings ▸ *3D trees (LiDAR 2024)*, with a colour legend; In-depth Area of interest ▸ *Trees: ignore the AOI (all around it)*; not in Casual mode | Show / hide; inside the AOI or all around it | Functional (new); without the data file the toggle is disabled |
| Base map: official orthophoto | `terriajs/catalog.json` (`baseMaps`): composite of OpenStreetMap (fallback, under) and geoportail.lu `ortho_latest` tiles (WMTS `GLOBAL_WEBMERCATOR_4_V3`, Web Mercator); only these two base maps are offered | Terria's Map settings | Base map | Functional (new); attribution "© ACT, geoportail.lu, CC0" and "© OpenStreetMap contributors" |
| POI legend | `water-level-control.js` (`renderOverlays`); categories and colours from **new** `/place-names/legend.json` (`place_names.CATEGORY_RGBA`, the points' own mapping) | Both modes, map's bottom-left corner, while names are shown (collapsible, state kept) | Open / closed | Functional (new) |
| Simulation mode and time player | `water-level-control.js` ("Simulation or live": `simulating`, `holdSimulationClock`, `updateSimulationState`) | Both modes: *SIMULATION* badge on the map during a flood scenario or a level set by hand; *Hide / Show time player* button (state in localStorage `wl-time-player-collapsed`) | Time player shown / hidden | Functional (new) |
| Flood-cost building popup (Devika) | `EDDIE/terriajs/flood-cost-popup.js`; `eddie_flood_costs/flood_costs/blueprint.py` | Click a building; comparison box (In-depth only) | HQ10 / HQ100 comparison | Data-blocked: no cost lookup loaded here (`/flood-costs/*` answers 503), so the popup shows "N/A" |
| Flood damage totals per scenario | `/flood-costs/summary/<scenario>.json` | In-depth Floods panel ▸ Floods, under the report link | – | Wired; data-blocked as above (shows "Damage estimate unavailable") |
| Place names (streets, other) | `eddie_buildings/place_names.py` | Casual *Show place names* (both kinds); In-depth Names | Which kinds | Functional |
| Terrain: LiDAR 3D terrain tiles | `EDDIE/scripts/prepare_dem.py`, `setup_terrain.sh`, `build_lidar_terrain.sh` (run by `start.sh`); `/terrain/…` | Always on | DEM, height offset (scripts); `TERRAIN_STEP_TIMEOUT_MIN` (default 1440 = 24 h per step), `CTB_THREADS`, `CTB_CACHE_MB`, `CTB_MEMORY_MB`, `TERRAIN_THREADS` | Functional, backend-only; the tiles live in the `lidar_terrain` Docker volume (mounted into the backend; the geoid grid and `build.stamp` are in `data/terrain/lidar_egm2008/`), shown only once its `terrain/layer.json` exists (else `/terrain/layer.json` is 404 and Cesium shows a flat globe). The national 0.5 m DEM takes hours; finished stages are kept in the `lidar_terrain_work` and `lidar_terrain` volumes and an interrupted build resumes |
| Orthophoto grayscale | `water-level-control.js` (`applyTerrain`: the lowest imagery layer and the orthophoto above its fallback) | In-depth Terrain & Buildings ▸ Terrain panel | On / off | Functional |
| Slope shading | `eddie_water_level/slope_shading.py` | In-depth Terrain & Buildings ▸ Terrain panel | Start angle, full angle, colour, opacity | Functional |
| REM view (height above the river, contours) | `eddie_water_level/rem.py` | In-depth Terrain & Buildings ▸ REM view (style in the Terrain panel) | Contour interval, opacity | Functional |
| Sun filter (tint from the sun's position at the time shown) | `water-level-control.js` (`SUN`, `sunTint`) | In-depth Time ▸ Show sun, Time ▸ Sun settings panel | Dawn / dusk length, day / dawn / night tint strength | Functional |
| Rain: latest interpolated rainfall (live / manual views) | `eddie_precip_interpolation/tasks.py` (`derive_live_precipitation`, every 15 min) → GeoServer `precip_live_test` | Casual *Show rain*; In-depth Rain ▸ Show rain | Show / hide | Wired; data-blocked: no layer is published here, so the layer is left out and the panels say so. The note is shown only while GeoServer has no live rainfall; the status is checked again at every live check, and once rainfall is published the note goes and the layer is loaded |
| Rain: interpolated history of a replayed day | `derive_precipitation_history`; `/load-precipitation-period` | Automatic in day replays (Casual and In-depth) with the rain layer on; In-depth Rain ▸ Prepare a period (closed by default) | Period | Functional on a fresh stack (verified with `start.sh`: 3 Nov 2026, 23 hourly surfaces); fails on a database created by the old template (see notes) |
| ASTA rain observations ingest | `eddie_alzette_ingest/` (`fetch_precipitation`) | **New** route `/alzette-ingest/precipitation`, called by the rain preparation | Period (backfill) | Functional (verified: 3 Nov 2026 fetched) |
| Digital Twin date (precipitation + water-level WMS through time) | `EDDIE/terriajs/date-selector.js`; `/load-digital-twin-date`, `/terria-date-init/…` | In-depth Time ▸ Digital Twin date | Day | Functional; reloads the page by design (GeoServer time domain) |
| Water-fee and population model (Pegah) | `eddie_building_population/` (`compute_building_population`) | In-depth River ▸ Water-fee model panel; River ▸ Water fees (model result) | Water volume, extra share, unit price | Wired; Pegah's inputs (`BU.Building.gml` (+ `.gfs`), `LU00.gpkg`, communes, population CSV, km markers) must be in `src/static/geo` (`BU.Building.*` is git-ignored: put it in `data/raw/static_geo/`, `start.sh` stages it); without them the run fails and the panel reports it |
| AOI selector / browser (river-km reach) | `eddie_aoi/` (WPS `/aoi/wps`, `/terria-aoi-init/…`) | Terria catalogue ("AOI selector", "AOI browser") | River, km range | Functional through Terria's own WPS form (left there: it is a full form already) |
| Base data ingest (PostGIS `base_*` tables) | `eddie_base_data/` | None (runs at worker start) | `force` | Partly data-blocked: only buildings and HQ10 / HQ100 extents are present here |
| GeoServer layer catalogue | `EDDIE/lib/eddie/src/eddie/geoserver/terria_catalogs.py`; `/terria-catalog.json` | Terria catalogue | – | Functional |
| Data layer availability | **new** `/map-layers/status.json` | Drives the In-depth / Casual notes and the Water fees toggle | – | Functional (new) |

## Map changes of 2026-12-02

- **POIs in building descriptions.** For each building of the reach, the place, water-area and landmark
  points (`place_names.BUILDING_POI_CATEGORIES`, before decluttering, so a point the map leaves out still
  counts) inside its 2D footprint, or up to 1 m outside it (on the wall, given to the nearest building only),
  are found with two geopandas spatial joins when the buildings' packets are built (cached per reach). They
  are the building's `pois_inside` property (`{count, items}`: an object, since CZML would read a list as
  time intervals), shown by the building popup as *POIs inside this building*; buildings without POIs have
  no section. One entry per name and category (OSM maps some features twice).
- **Secondary rivers.** Official AGE network, layers *Primäre* and *Sekundäre Gewässer*; left out: the
  intermittent streams (unnamed), piped stretches (`Tuyaux` = 1), and the Alzette (simulated as 3D water),
  by name and, for unnamed pieces, by lying along it (≥ 50 % within 20 m). Its tributaries stay (only their
  last 2 km are simulated). Cut to the reach's area like the buildings. Yellow lines clamped to the terrain;
  labels every 800 m (≥ 500 m apart, longest rivers first), clamped to the ground, never hidden by buildings,
  smaller with distance and hidden beyond 6 km.
- **Trees.** By default the trees inside the AOI (binding `trees`, the same area as the buildings: the
  watersheds with a 500 m band; a non-watershed variant gets 1 km added around it, `TREES_MARGIN_M`). The AOI
  button *Trees: ignore the AOI* loads instead every tree in the rectangle around the AOI plus 1 km (about
  1.1 million trees, 134 km², for km 35-50; built in about a minute the first time). At least 3 m tall
  (`TREES_MIN_HEIGHT_M`): about 290 000 inside the AOI for km 35-50. Read through the GeoPackage's spatial index (about 20 s, in a separate process)
  and cached per reach. Drawn as 3D Tiles with additive refinement: 1/16 of the trees from afar, 1/4 within
  about 10 km, all within about 2 km. Conifers are cones, the others round crowns, each scaled to the tree's
  measured height and crown width, on its LiDAR ground height + the terrain's geoid (they stand on the 3D
  terrain). Colour by the ACT's automatic type (conifer, deciduous, red foliage, other: not a species).
  Clicking a tree shows its height, crown width, type and ACT id.
- **Orthophoto.** Fallback: OpenStreetMap is drawn under the orthophoto, so it shows outside Luxembourg and
  wherever the orthophoto's tiles fail (service down); the app keeps working. A base map chosen earlier and
  stored in the browser no longer replaces it (`enabledBaseMaps`).
- **Wording.** "Fully flooded" → "Footprint fully covered" (building status, buildings legend, buildings layer
  name, flood report); the Flood button → **Floods**.
- **Flood zones** dark purple (one definition, see above).
- **Time controller.** Cause: a flood scenario or a level set by hand is drawn from an init file whose water
  starts at "now" and holds for 24 h at speed 1, so Terria's clock kept running in real time under the
  simulation, looking like the live view; and the live check (every 1–30 min) kept writing the latest gauge
  readings into the River panel over the simulated values. Now, during a simulation, the live check is
  suspended, the clock plays the rise to the simulated level and then stops on it (also after a press on play),
  and a *SIMULATION* badge is shown (Casual's status line says it too). Leaving it (Live level, Back to now,
  unticking the scenario) checks the live readings again and lets the clock run. Day replays (Casual and
  In-depth) are not simulations and keep their clock, play / pause and speed.
- **Collapsible time player.** The button in the map's bottom-left overlays hides Terria's timeline (the map
  takes its place); showing it again makes Cesium's bar measure its width again.

## In-depth UI restructure (2026-11-16)

- **Map layers category removed.** Every control was moved, none dropped: *Rain* → Rain ▸ Show rain (with its status line);
  *Flood zone HQ10 / HQ100 / HQextreme* → Flood panel ▸ Zones; *Water fees (model result)* → River, next to the Water-fee model toggle.
- **Flood panel** (opened by the Flood tick box in River):
  *Floods* holds the three scenarios, the report link and the damage estimate; *Zones* the three official hazard-map layers.
  Opening or closing it only shows or hides it.
- **Rain category** (new): Show rain, the rainfall status, and *Prepare a period* (moved out of the Data replay panel).
- **Data category renamed Time** (replay, live, sun, Digital Twin date). **Terrain renamed Terrain & Buildings.**
- **Water-fee model** (the "cost fee": unit price in €/m³ and the resulting total cost) moved from Data to River.
- **Nothing removed as non-working.** Every collapsible changes the twin when used. Controls that are data-blocked on a machine
  without the inputs (Water fees layer, which stays disabled until the model has a result; the damage estimate; live rain; rain
  history and Digital Twin date on a database created by the old template) are kept, since they work once the data is there.

## Backend-only settings (not in the UI)

Set in `EDDIE/docker-compose.override.yml`, applied on restart; they shape precomputed data, so they are not live map controls:
`WATER_RENDER_OFFSET`, `CHANNEL_MARGIN`, `WATER_LEVEL_STEP_CM`, `WATER_MESH_M`, `MANNING_N`, `SLOPE_SMOOTHING_M`,
`SLOPE_SHADING_START_DEG` / `_FULL_DEG` (defaults; the map's own slope settings override them per tile request),
`WATER_SURFACE_METHOD`, `SECTION_CORRIDOR_M`, `LIVE_WATER_METHOD`, `REM_MIN_RISE_M`, `BUILDING_HEIGHT_M`,
`TERRAIN_HEIGHT_OFFSET`, `COLLECT_INTERVAL_MIN`. The CZML query arguments `transition_s` and `corridor_m` are also not exposed.

## Dead or unused code

- `GET /terria-present-rainfall.json` (`EDDIE/src/eddie_antartica/blueprint.py`): nothing calls it. The live rainfall now comes
  through the `layers/rain/` init prefix. It is left in place.
- `/wps` in `EDDIE/src/eddie_antartica/blueprint.py`: registers no processes (`processes = []`).
- Antarctic leftovers: the `.sld` styles in `EDDIE/src/static/geo/` (air temperature, ice sheet, sediment, …) and
  `src/eddie_antartica/static_boundary_instructions.json` (a New Zealand dataset). The code no longer passes those instructions
  (`instruction_json_path: None`), but a database created by the old template still lists the dataset, and then the request
  (`datafinder.stats.govt.nz`, placeholder key) fails at worker start (`eddie.tasks.add_base_data_to_db`).
- `eddie_precip_interpolation/tasks_placeholder.py`, `eddie_precip_interpolation/New Text Document.txt`.
- `users/*`: personal sandboxes (Devika, Pegah, Robin, Luiz). The integrated versions live in the `eddie_*` packages; Pegah's
  four water-fee scenarios (`users/Pegah/src/simple_model_*_scenario.py`) are not integrated yet.

## Notes

- **Shared state.** Casual and In-depth act on the same state through `window.AlzetteTwin`: layers, the day replayed, the clock.
  Switching modes only shows or hides panels (and Terria's side panel), so nothing reloads.
- **Layers in init files.** Terria replaces its workbench on every init file. The rain, flood-zone and water-fee layers are therefore
  added by the backend with a `layers/<kinds>/` path prefix, like the existing `names/`, `slope/` and `rem/` prefixes. A layer whose
  GeoServer data is not published is left out (`/map-layers/status.json`), so Terria does not show an error dialog.
- **Rain needs a database seeded by this code.** The interpolation (`derive_precipitation_history`) needs the
  `aoi_alzette_35_50_300m` table, which EDDIE's static-file loader creates at worker start. On a fresh stack (`./start.sh`, new
  volumes) it does, and rain works end to end. On a database volume created by the old template, the loader first stops on the
  New Zealand dataset recorded there, so the table is never created: `./start.sh reset --volumes` fixes that, at the cost of the
  database: the gauge history is fetched again automatically, AOIs built by hand must be built again.
- **Live water on start.** The live water level appears once a mode is confirmed on the entry screen. Before that, live readings only
  update a water view already on the map (the existing behaviour).
- **Tests.** `EDDIE/terriajs/tests/mode_checks.js` runs with Node (the `terria_map` container has it); the pytest wrapper is
  `EDDIE/tests/test_twin_modes_frontend.py` and skips without Node. It checks the Casual panel's clamping and stored position,
  where every In-depth control lives, and that the Floods tick box opens and closes its panel without changing the flood state;
  since 2026-12-02 also the secondary rivers following Casual *Show river*, the new controls and overlays, and the
  Simulation badge and suspended live check during a flood scenario.
