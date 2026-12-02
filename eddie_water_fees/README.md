# eddie_water_fees

EDDIE plugin for the five water-fee scenarios Pegah runs in `users/Pegah/main.py`, written to
be copied out of `users/Pegah/`:

* **scenario 1, seasonal river tariff** — `src/timeseries_model_first_scenario.py`: the gauge
  readings give a total river volume every 15 minutes, which becomes a tariff shared by the
  non-residential buildings by footprint. Its intervals are **averaged, not summed**: the mean
  stage of each gauge gives one mean standing volume, one 7 % pool and one tariff for the
  season, so a season is one charge, not 8 832 of them. Since 2026-12-03 a run covers **all
  four seasons** of the chosen year, and `water_fee_year_eur` is their sum.
* **scenario 2, seasonal rain** — `seasonal_rain.py` (Lagloire's module) +
  `src/simple_model_second_scenario.py`: the rain of a season on the roofs becomes a volume,
  shared by footprint over **all** buildings.
* **scenario 3, flood-risk proximity levy** — `src/simple_model_third_scenario.py`: the
  closer a building is to the water, the higher the levy, `150 € × (1 − distance / 50 m)`
  inside 50 m and 0 beyond.
* **scenario 4, water-quality surcharge** — `src/simple_model_fourth_scenario.py`:
  `footprint × pollution multiplier × 2 €/m²`: 3.0 for an industrial OSM `type`,
  1.0 residential (from the cadastre's `building_type`, OSM as fallback), 2.0 for
  commercial / blank / unclassified — so the standard band pays 4 €/m².
* **scenario 5, water consumption** — `src/simple_model_fifth_scenario.py`: 0.16 m³ (160 l)
  per person for residential buildings and `footprint × floors × 0.80 × 0.16/3 m³` for the
  non-residential ones, at 5 €/m³ — m³ and €/m³, like every other scenario.

All five write **extra columns on the existing `building_population` rows** — no new table, no
new GeoServer layer. The map layer `input_layers:building_population_4326` (tick
**Water fees (model result)** under *River*) therefore shows the new values on the same
buildings, and the panel reads the totals back from `/water-fees/summary.json`.

## What it writes

| column | meaning |
|---|---|
| `water_area_share_15min` | share of the non-residential footprint (0 for residential / unclassified) |
| `allocated_water_volume_15min_m3` | mean pool of the window × share |
| `water_fee_15min_mean_eur` | mean tariff of the window × share — the typical 15-minute charge |
| `water_fee_season_eur` | the season's charge × share — **scenario 1's fee for the season** (mean level, not the sum of the intervals) |
| `allocated_water_volume_season_m3` | the season's mean tariff pool × share |
| `tariff_total_eur_season`, `water_volume_season_m3` | the season's tariff at the mean level and the mean standing volume it prices |
| `water_fee_15min_min_eur`, `water_fee_15min_max_eur` | cheapest / dearest interval × share |
| `tariff_mean_eur_15min`, `tariff_intervals_15min` | the window's tariff and how many intervals priced |
| `gauge_quality_15min` | weakest interval label: `observed` / `interpolated` / `carried` / `missing` |
| `gauge_window_start_utc`, `gauge_window_end_utc` | the window actually computed |
| `rainwater_area_share` | share of the total footprint, over all buildings |
| `allocated_rainwater_volume_m3`, `rainwater_cost_eur` | the rain on that building's roof, and its fee |
| `rain_mm_season`, `rain_volume_m3` | the season's rain and the volume on all the roofs |
| `rainwater_unit_price_eur_per_m3`, `rain_season`, `rain_source` | the parameters of the run |
| `distance_to_river_m` | shortest distance from the footprint to the mapped watercourse |
| `flood_risk_fee_eur` | **scenario 3's levy**: 150 € at 0 m, falling to 0 at 50 m |
| `pollution_multiplier` | scenario 4's OSM runoff factor (3.0 / 2.0 / 1.0) |
| `water_quality_charge_eur` | **scenario 4's surcharge**: footprint × multiplier × 2 €/m² |
| `water_consumption_m3` | scenario 5's water the building consumes, in m³ |
| `water_consumption_cost_eur` | **scenario 5's cost** at 5 €/m³ |
| `water_fees_computed_utc` | when this task last wrote the scope |

The old pool-model columns (`area_share`, `allocated_water_volume`, `total_cost`,
`total_water_baseline`, `extra_water_pool`, `unit_price`) were **removed from EDDIE on
2026-11-27** (user request): Pegah's scenario 1 replaces that model, so the click card no
longer shows a second, older price next to the five scenarios. The model's code
(`eddie_building_population/simple_economic_model.py`) is kept in the repository.

### The colour on the map

The *Water fees (model result)* tick under *River* colours the **3D buildings themselves**, the
way the flood status colours them (plain / orange / red): **green** for the cheapest fee,
yellow and orange in between, **red** for the dearest, and the plain building colour for a
building the model has no fee for. The classes are the 20/40/60/80 % quantiles of the current
reach's `water_fees_total_eur` (the five scenarios summed per building), so they follow the
last run.

How: the tick adds `fees=<version>` to the buildings' CZML URL, and
`eddie_buildings.buildings_3d.build_czml(fees=...)` sets each packet's
`polygon.material.solidColor.color.rgba` - the same property the flood status uses. The item
gets a new id per version, so Terria does not keep the previous colouring.

The same numbers are still served by GeoServer on `input_layers:building_population_4326` with
the gradient style `eddie_water_fees_total` (`map_style.py`, rewritten at the end of every run,
no outline) for *Input Layers*; the map itself no longer adds that flat raster, because under
the 3D buildings it was invisible.

### Seasons and the year

Since 2026-12-03 (user request) the panel asks for the **year only**, and one run writes all
four seasons plus the year for every building:

| scenario | per season | per year |
|---|---|---|
| 1 river tariff | `water_fee_<season>_eur`, on that season's gauge window | `water_fee_year_eur`, the four summed |
| 2 rain on the roofs | `rainwater_<season>_eur`, on that season's rain (`rain_mm_<season>`) | `rainwater_year_eur`, the year's rain |
| 3 flood-risk levy | the year × days/365 (`flood_risk_<season>_eur`, **apportioned**) | `flood_risk_fee_eur` |
| 4 water-quality surcharge | the year × days/365 (`water_quality_<season>_eur`, **apportioned**) | `water_quality_charge_eur` |
| 5 consumption | `water_consumption_<season>_eur` (the model's volume is the season's) | `water_consumption_year_eur`, four seasons |

`water_fees_total_<season>_eur` is the season's total of all five scenarios, and
`water_fees_total_eur` is the four seasons (the number the map colours the buildings by), so
the per-season line of the card adds up to the yearly total.

Scenarios 3 and 4 have **no seasonal term** in their source modules (a yearly levy, a yearly
charge per m²), so since 2026-12-03 their year figure is *apportioned* over the four seasons by
their length in days (2024: 91 / 92 / 92 / 91), in whole cents with the remainder in autumn. The
card marks those lines `annual ÷ days:` so an apportioned number is never mistaken for a modelled
one. The click card shows each scenario's year fee with its four season fees underneath, then
the building's two totals. Season dates are `seasonal_rain.season_dates` (winter of year *Y* =
Dec *Y-1* to Feb *Y*).

## Install (three steps, all outside `users/Pegah/`)

1. **Copy the package** into the repo root as `eddie_water_fees/eddie_water_fees/` (the
   folder next to `eddie_building_population/`), i.e. copy the inner
   `eddie_water_fees/eddie_water_fees/` of this folder to `<repo>/eddie_water_fees/eddie_water_fees/`.
2. **Mount it** — snippet `snippets/01-docker-compose-mount.md`:
   one line in each of the `backend` and `celery_worker` services of
   `EDDIE/eddie_antarctica/docker-compose.override.yml`, then
   `docker compose up -d --no-build --no-deps backend celery_worker`.
3. **Add the button** — snippet `snippets/02-water-level-control.js.md`: one block in
   `EDDIE/eddie_antarctica/terriajs/water-level-control.js` (the panel *and* the one line that
   loads the click popup), then rebuild Terria with a bumped `?v=`.

Nothing else is needed: EDDIE discovers packages named `eddie_*` in `site-packages`, imports
`tasks.py` in the worker and `blueprint.py` in the backend. `blueprint.py` and `tasks.py` are
both present because the plugin contract requires both.

## Run it

In the map: **Water-fee model** panel → *All five scenarios (one run)* → **Run the five
scenarios**. Choose the share (7 % by default since 2026-12-03), the tariff and the **year**
(the run covers all four seasons of it), and tick *Use 1991-2020 normals* to stay offline.
The gauge-window fields left the panel then too — each season uses its own window — but the
API still accepts `"tariff_period": "window"` with `gauge_start` / `gauge_end`.

The panel's *Population model* section only reports the rows the run reads (buildings and
residents); its Run button is gone, because the population model has no parameter in that panel
and the AOI selector already recomputes it for every reach.

The same panel also sets scenarios 3-5, which used to be backend defaults only: *Flood zone*
(`distance_threshold`, m), *Flood levy* (`flood_risk_base_fee`, € **per year**), *Quality fee*
(`quality_unit_price`, €/m²), *Use per person* (`m3_per_person`, m³), *Use fee*
(`unit_price_per_m3`, €/m³) and *Usable floor space* (`usable_space_pct`, 0-1). The API
accepts the same fields.

Without the interface:

```powershell
curl.exe -s -X POST http://localhost:5000/water-fees/run -H "Content-Type: application/json" -d "{\"gauge_start\": \"2026-11-20T14:00\", \"gauge_end\": \"2026-11-20T18:00\"}"
curl.exe -s http://localhost:5000/water-fees/summary.json
```

Or straight in the worker, which is the quickest way to see the log:

```powershell
docker exec -w /app celery_worker_digital_twin /venv/bin/python -c "from eddie.tasks import app; print(app.send_task('eddie_water_fees.tasks.compute_water_fees', kwargs={'gauge_start': '2026-11-20T14:00', 'gauge_end': '2026-11-20T18:00'}).get(timeout=500))"
```

## Click a building: the prices of the five scenarios

Clicking a building in the 3D view opens Terria's **Feature Information** card; this plugin puts a
**Water fee** section at the top of that card with **scenarios 1 to 5** and **their sum**
for the clicked building — the prices only, as asked. It is served entirely by this plugin:

| route | what it returns |
|---|---|
| `GET /water-fees/building/<building_id>.json` | one building's five `scenarios` (cost, volume, how it was computed), their `total_eur`, its scope and the run time |
| `GET /water-fees/popup.js` | `static/water_fees_popup.js`, the card section itself |

The id is the map's (`ACT_…`, the 3D buildings' `buildingid`) or the table's
(`Building2D.ACT_…`, `gml_id` / `localid`); both are accepted. The lookup takes the row with
the newest `water_fees_computed_utc` across scopes, so a building shows its last run's prices
whichever scope holds them.

```powershell
curl.exe -s http://localhost:5000/water-fees/building/ACT_3e3e3aaf-17fa-4dd2-9dca-4405b04fc25e.json
```

`total_eur` is the sum of all five scenarios, so a building's card is a single figure for the
whole fee model, not one per scenario.

The script is loaded by the fee block in `water-level-control.js` (one `<script>` tag pointing at
`/water-fees/popup.js`). It adds its own `<li>` as the first child of the card's
`.tjs-feature-info-panel__body` list and puts it back if Terria re-renders that list, so **no
other popup, panel or layer is touched**: the flood-cost popup, the Terria feature-info template
and `eddie_buildings` stay as their authors wrote them, and the HQ10/HQ100 content of the card
keeps rendering below the prices. A building without a result for the run says so instead of
showing numbers, and deselecting the building removes the section.

## Check the model without EDDIE (host)

From this folder, with the repository's raw data in place:

```powershell
python -m eddie_water_fees.gauge_timeseries --start 2026-11-20T14:00 --end 2026-11-20T18:00
```

It prints the three section areas, the interval count and the mean tariff, using
`data/raw/River_kilometers/kilometrage-des-cours-deau.gpkg` and the OSM extract. Expected for
that window on the current extract: Pfaffenthal 159 462 m², Hesperange 195 124 m², Livange
0 m², 17 intervals, mean tariff 179 209.30 EUR — the same numbers `users/Pegah/main.py`
writes.

## What to say about the numbers

**Scenario 1 (15-minute tariff)**

* It is a levy on the volume in the river, not a bill for water consumed: nothing measures
  what a building uses.
* The mapped river surface is treated as a fixed area and the gauge stage as its effective
  thickness, so the volume is an *indicator*, not a surveyed discharge.
* Livange has no mapped water polygon in km 49.845–50 (0 m²), so the total is effectively
  Pfaffenthal + Hesperange.
* A missing gauge is interpolated between the others at that timestamp; if no gauge reports,
  the previous 15-minute value is carried forward. `gauge_quality_15min` says how weak the
  window was, so a stale stretch is visible instead of being averaged silently.
* Timestamps are treated as UTC, as the collector stores them; around a clock change a
  period boundary can shift by an hour.
* With `tariff_period = season` (the default) the gauges are read from the first to the last
  day of the chosen season — 8 832 intervals for summer 2024 — and their **mean** level is
  charged: the stages are averaged into one height, giving one mean standing volume
  (about 146 660 m³ over summer 2024), one 7 % pool and a tariff of about 71 864 € for the
  scope, shared by footprint. The intervals are *not* summed: charging each of them would
  bill the same river 8 832 times and inflate scenario 1 to ~636 M€ (≈72× the real Alzette
  throughput, MQ 3.96 m³/s). The share is the `percentage` parameter (default **0.07** since
  2026-12-03, when the user asked for 7 %; 0.04 before, 0.10 in Pegah's source).
* `tariff_period = window` keeps the earlier behaviour: the `gauge_start` / `gauge_end`
  window, and `water_fee_15min_mean_eur` is the fee shown.

**Scenario 2 (rain)**

* This is the rain that falls, not the runoff into drains or the river — no runoff
  coefficient, so it is an upper bound.
* The reanalysis is modelled rain on a grid of about 9 km: the region's rain, not one
  street's.
* The 1991–2020 normals come from one station (Findel, about 5 km east of the river).

**Scenario 3 (flood-risk proximity levy)**

* The distance is measured to the nearest mapped watercourse around the reach
  (`gis_osm_waterways_free`, classes river / stream / canal / drain), not to one chosen
  line, so a building on a side stream is charged like one on the Alzette.
* The levy is the source model's: 150 € at 0 m, falling linearly to 0 € at 50 m.

**Scenario 4 (water-quality surcharge)**

* The pollution multiplier uses the cadastre's `building_type` for residential (3.0
  industrial from the OSM `type` tag, 1.0 residential, 2.0 for commercial / blank /
  unclassified), unlike `simple_model_fourth_scenario.py`, which only reads the OSM tag: the
  spatial join misses most buildings, so 10,373 houses of the km 35-50 scope used to be
  charged as "other".
* The unit price is **2 €/m² per multiplier unit** (0.5 before 2026-12-03, when the user
  asked for 2; the source model's 2.5 charged 5 €/m²). At 2.0 the bands are 2.00 / 4.00 /
  6.00 €/m², so the standard band pays 4 €/m² a year — above the 0.4–2.0 €/m² of a German
  stormwater levy and just under the source model. That makes scenario 4 the second largest
  of the five (€502 k of a €1.08 M year on km 43–46, 47 %), where at 0.5 it was 9.4 %.

**Scenario 5 (water consumption)**

* The source model's residential test — `"residential" in building_type` — is **corrected**
  here: `"non-residential"` contains `"residential"`, which used to send those 3,769
  buildings through the per-person branch and left the floor-area formula dead (as in
  `main.py`). In EDDIE a building typed non-residential now always pays
  `footprint × floors × usable_space_pct × 160/3 l`, which is also what makes the
  `usable_space_pct` control do something.
* A positive population below 1 counts as one person, as in the source model.

## Traps

* **Rows are matched on `ctid`, not on `gml_id`.** The km 35-50 scope holds one building twice
  (14,684 rows, 14,683 distinct `gml_id`), so an id join would either fail or write the same fee
  to two rows. The task reads `ctid` with the rows and updates by it.
* **A population run resets these columns.** `eddie_building_population` deletes and rewrites
  its scope's rows, so run this task again after it. The columns stay, filled with NULL for
  the rewritten rows.
* **Scope.** The task writes the newest computed scope in `building_population` unless
  `reach_id` / `variant_key` are given, matching the scope the panel reports. Rows of other
  scopes keep their old values.
* **The layer draws every scope in the table.** The `_4326` view has no scope filter, so
  overlapping scopes draw the same building twice. Look at the panel's scope, not the map,
  when numbers disagree.
* **GeoServer's attribute list.** The task rebuilds `<table>_4326` and re-registers it, so the
  drawing updates at once; GeoServer still caches the attribute list of the existing feature
  type, so WFS / identify may not list the new columns until the feature type is reloaded in
  GeoServer.
* **Colour.** The WMS layer uses GeoServer's default polygon style, so the new columns are
  drawn as footprints, not as a graduated fee. Colouring by `water_fee_15min_mean_eur` needs
  an SLD uploaded to GeoServer and a `styles` parameter on the catalog item in
  `eddie_water_level/blueprint.py` — ask and it can be added.
* **GeoServer keeps a layer's bounding box** from when the layer was created; after a run for
  a different reach the layer may need its bounds recalculated in the GeoServer UI.
* `setup_environment.get_database()` is autocommit, so the write here uses
  `eddie_base_data.ingest.transactional` and checks that it updated as many rows as it staged.
