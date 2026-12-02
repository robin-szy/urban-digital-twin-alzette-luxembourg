# eddie_building_population

EDDIE plugin made from Pegah's code in `users/Pegah/src/` (copied 2026-11-07): building heights and
dasymetric population per building. The non-residential water-fee pool model is **no longer run**:
Pegah's scenario 1 (`eddie_water_fees`) replaces it, so `simple_economic_model.py` is kept in the
repository for reference but is not called and its columns (`total_water_baseline`,
`extra_water_pool`, `unit_price`, `area_share`, `allocated_water_volume`, `total_cost`) are gone
from `building_population`.

Task `eddie_building_population.tasks.compute_building_population` reads the `eddie_base_data` tables,
runs the model and writes the PostGIS table `building_population` (EPSG:2169, one result per
`reach_id` + `variant_key`). GeoServer serves it as `input_layers:building_population_4326`.

The AOI comes from `eddie_base_data.query.resolve_aoi`. Until the reach resolver is connected it is
Pegah's rectangle: the km 35–50 markers' bounding box plus 500 m (`variant_key` = `bbox_500`).

## Changes from `users/Pegah/src/`

`population_model.py` stays as close to Pegah's as possible: `calculate_population_and_heights` takes
GeoDataFrames instead of file paths, and the first two fixes below are its only other changes. `aoi.py`, `aoi_processor.py`, `config.py` and `exporters.py` were dropped because the base tables
and the 4326 view replace them. `simple_economic_model.py` is unchanged.

Three fixes change the numbers. All three were invisible on synthetic data, and the same defects are in
`users/Pegah/src/population_model.py`:

| fix | before | why |
|---|---|---|
| Population joined to communes by name | joined `COMMUNE_CODE` to `LAU2` | They are different numberings: 64 codes coincide, all of them for different communes, and 36 communes get no match. Luxembourg City received Esch-sur-Alzette's population. Names match 100 of 100. |
| `hommes_majeurs` counted | code looked for `hommes_majeures`, and skipped columns it did not find | The 283,201 adult men in the register were left out. |
| A commune's population is divided over all its buildings, then filtered to the AOI | divided over the AOI's buildings only | The whole commune's population landed inside the AOI, and a building's estimate changed with the AOI. This fix is in `tasks.py`, which also checks that each commune's estimates add up to its register total, so a commune without a population row stops the run. |

The water-fee pool (`total_water_volume` × `percentage`) used to be divided among the non-residential
buildings of the AOI, so `allocated_water_volume` and `total_cost` depended on the AOI. That model was
removed from EDDIE on 2026-11-27 (user request): the run now writes population only, and the map's
click card no longer shows a second, older "scenario 1" price next to Pegah's five scenarios.
