# eddie_weather

Lagloire's weather module of the Alzette digital twin: **the one place where the twin's rain is
fetched, checked, computed and stored.** The map and the other modules read it; none of them
computes rain on its own.

It answers two questions for every part of the Alzette:

* **Where did it rain, and how much?** Rain per watershed: every hour back to 1950, the latest
  hour measured by the stations, and the forecast for the coming week, with day, month, season
  and year totals and the volume of water (1 mm on 1 km² = 1,000 m³).
* **Where will that water reach the river?** The watersheds say which stretch of river each
  area drains to, and the river model (GR4J, tuned on CAMELS-LUX) gives the flow at each gauge.

## What a value is

Every value says what it is, so the map can say it too.

| Series (`variable`) | What it is |
|---|---|
| `rain_best` | **The twin's rain.** Measured where the stations cover the area, otherwise the reanalysis (ERA5), otherwise the forecast (ICON). The default everywhere. |
| `rain` | Model rain alone: ERA5 (final), ICON (provisional). What the river model uses (see "The river model's rain"). |
| `rain_measured` | Stations alone (ASTA), interpolated with IDW over each area. |
| `station_coverage` | Share of each area within 15 km of a working station, per hour. |
| `temperature` | ERA5-Land (final), ICON (provisional): for the evaporation. |
| `soil_moisture` | Water in the top metre of soil, **mm**, ERA5-Land (layers 0–7, 7–28, 28–100 cm). No forecast: the newest value is about 5 days old and is shown with its date. A day is the mean of its hours (a state, not a sum). |
| `flow` | River flow at a gauge (GR4J), m³/s. |
| `snow_pack` | Snow on the ground over a gauge's catchment, mm of water (CemaNeige, with the river model; 2026-12-06). |
| `model_soil` | How full the river model's soil store is (share of its capacity, 0–1), per gauge (2026-12-06). |
| `river_level` | The river model's daily water level at a gauge's level station, cm above the gauge zero: its `flow` through the gauge's rating curve (2026-12-07, see "The water level"). |

**Quality**, ranked: `measured` > `final` > `provisional`. A stored value is replaced only by one
of the same or a better rank. A total (day to year) takes the lowest quality of its hours, and is
`provisional` while it is not complete. `provisional` therefore means "may still change".

## The rules that keep it coherent

| Rule | How |
|---|---|
| One rain | The rain of an area and an hour is chosen in one place (`rain_best`), with its origin. |
| One clock | Stored in UTC, each value labelled by the **start** of its period. Days, months, seasons and years are cut at Luxembourg midnight. Each source's clock is converted on arrival (below). The river model's days run on UTC+1, like CAMELS-LUX. |
| One set of areas | The sub-catchments cut at the six CAMELS-LUX gauges (`alzette-sub-<id>`) and the whole catchment above each gauge (`alzette-gauge-<id>`). The same file is given to the AOI module as its watersheds. |
| One store | The tables below. The station values are stored once, as received, with their original label. |
| One evaporation | Oudin (2005), from the temperature and the latitude, as in CAMELS-LUX. |

## Sources, and what is known about their time

| Source | Gives | Time as received | Status |
|---|---|---|---|
| ASTA stations, hourly service (geoportail.lu, CC0) | measured rain, last 366 days | local winter time (UTC+1) all year; `datetime` shows that clock wrongly marked Z | UTC+1: documented and coded. Whether a value is the hour **before** (`end`) or **after** (`start`) its label is **not documented**: `check_timing` measures it (default `end`). |
| ASTA stations, live service | measured rain, latest hours | same | same |
| ERA5 via Open-Meteo | model rain, 1940 to ~5 days ago, ~28 km | UTC, sum of the hour ending at the time | verified (Open-Meteo docs); stored at the hour's start. Open-Meteo's ERA5-Land has no rain (checked on the twin). |
| ERA5-Land via Open-Meteo | temperature and soil moisture, 1950 to ~5 days ago, ~11 km | UTC, instant | verified; soil moisture has values back to 1950 (checked on the twin, 28 November 2026) |
| DWD ICON-D2 / ICON via Open-Meteo | forecast, 15 minutes for 2 days, hourly to 7 days | UTC, sums end-labelled | verified |
| CAMELS-LUX v2.1 (LIST) | catchment outlines, measured river flow 2004–2021 | UTC+1 days | documented |

## Measured rain per area (IDW)

The stations are interpolated with inverse-distance weighting, with the settings Lagloire
validated by leave-one-out cross-validation for the station map (`eddie_precip_interpolation`):
power 1, the 5 nearest stations that have a value, within 15 km, at least 3 (otherwise no
value), a station on the point gives its own value, no silent widening of the radius.

All areas share one fixed grid of 1 km cells (fixed origin, so a cell keeps its place and id).
The area's rain is the mean of the IDW values of its cells, so it is exactly the average of the
rain map drawn on those cells (below): the map and the numbers cannot disagree. Its coverage is
the share of its cells that have a value; below 90 % the area has no measured value
for that hour, and the twin's rain falls back to the model. Stations more than 15 km outside the
basin's bounding box are not used.

Why IDW: the literature finds no method best everywhere; for catchment rain IDW is comparable
to kriging, and better suited than Thiessen polygons to catchments under 500 km² (ours are
53–380 km²). With stations 10–15 km apart, its real detail is the station spacing.

The method is recorded with the values. If it changes, the twin recomputes all the measured rain
from the stored station values (nothing is downloaded again) and the twin's rain of those hours.

## The map of measured rain, and the two map layers

The stations' rain is also drawn as a map, on the same 1 km cells (`weather_grid_*` tables):
updated with the stations for the last 7 days, and drawn on request for any day of the stations'
year (`POST /weather/map/day`, about a second; such a day is kept 60 days). A cell under 3
stations in reach has no value and is not drawn.

GeoServer publishes two time layers, in their own workspace `weather`, set up by the worker at
each start (`tasks.publish_layers`): time dimension (UTC, hourly interval, nearest match) and
colours (the WMO intensity classes in mm per hour: very light 0.1, light 0.5, moderate 2.5,
heavy 10, extreme 50; WMO-No. 8) come from the code, not from settings made by hand.

| Layer | What | Period |
|---|---|---|
| `weather:weather_rain_map` | measured rain per 1 km cell (stations, IDW), with `stations_used` | last 7 days, and the days asked for |
| `weather:weather_rain_areas` | the twin's rain per sub-catchment (`rain_best`), with its `quality` and `source` | 2002 to 7 days ahead |
| `weather:weather_rain_map_aoi` | the 1 km map cut to an area of interest (filter `area_key`) | as the map |
| `weather:weather_rain_areas_aoi` | the sub-catchments' rain cut to an area of interest (filter `area_key`) | as the areas |

`GET /weather/terria/rain/<date>.json` is a Terria init file for one Luxembourg day with both
layers on the timeline (the map only if stations measured that day). To look at a day, open the
twin with `#http://localhost:5000/weather/terria/rain/2026-11-20.json` after its address.

**Falling rain (3D).** `GET /weather/map/cells.json` gives the same map as numbers: every 1 km
cell once (lon / lat of its centre), then per hour only the wet cells (at least 0.1 mm) and their
mm. With `?start=&end=` (UTC, at most 72 hours) the hours are drawn if missing, like a day asked
for; with `?latest=3` the newest hours the stations measured. The twin's `weather-rain3d.js`
(terriajs) uses it to let rain fall from a cloud layer over each cell of the 3D map: 26 drops per
cell per mm/h (at most 60,000 in all), so the density of the drops is the intensity, and a dry
cell gets none. It follows the rain layer and the timeline (an hour is shown exactly at its
middle, as on the 2D map, and blends into the next). Heights are not to scale (cloud base drawn
2.5 km above the ground). A switch "Falling rain in 3D" sits under the Rain panel's note.

**Older hours (model rain).** An hour the stations do not cover (older than their 366 days, or a
gap) comes from the twin's rain per sub-catchment instead (`rain_best`: ERA5, or the forecast for
the coming days): every cell of a sub-catchment gets its value, marked `source: "model"`, and the
twin's note says "model rain (ERA5), one value per sub-catchment: not measured". So the rain falls
for any hour back to the first year the backfill has stored (1950 when it is done), coarse but
true to that day. `prepare_rain_period(days)` tells eddie_water_level's replay of a day or a
period (up to 31 days) which days have the 1 km map and which only the model rain; the replay then
shows `weather:weather_rain_areas` for the latter, named "model".

**The forecast (2026-12-03).** The days to come can be replayed like past days, up to the end of
the stored forecast (DWD ICON via Open-Meteo, about 7 days ahead; "Forecast: next 7 days" in the
Data replay panel). Their rain is one value per sub-catchment, as the model rain, and is labelled
"forecast, not measured" on the map, in the falling rain (``forecast: true`` per hour in
`cells.json`) and in the replay's item name. A day past the forecast is refused with how far the
forecast reaches. There is no river forecast.

**The climate around 2050 (2026-12-03, `climate.py`).** How much wetter or drier, and warmer, the
seasons get - averages of many years, not any day's weather. Source: the Open-Meteo Climate API,
seven CMIP6 HighResMIP models, a high-emission scenario (close to RCP8.5), downscaled to 10 km and
bias-corrected with ERA5-Land by Open-Meteo, at one point (the basin's centre: the models' cells
are 20-50 km wide). Daily rain and temperature 1991-2049 are fetched once (about 2,200 weighted
calls, 30 requests of 2 years, within the call budget; task `update_climate`, at the worker's start
and daily at 04:25 UTC until complete) and kept as monthly sums (`weather_climate`).
`GET /weather/climate.json` compares 1991-2020 with 2021-2035 and 2036-2049 per season (winter =
December to February): change of rain (%), temperature (degC) and days with at least 20 mm, as the
models' median and range, plus each decade's yearly values. The Rain panel shows it under
"Climate around 2050 (scenario)". Attribution: CMIP6 (CC BY 4.0), via Open-Meteo.

**Where the rain is shown (2026-12-02).** Only inside the current area of interest: the same area
as the buildings and the other modules, Robin's AOI for "precipitation" - the official watersheds
(`einzugsgebiete.gpkg`, the national layer) along the chosen river section, whole, plus 500 m
along the river. Nothing upstream and nothing outside: an AOI is the area chosen, and upstream
reaches into France, where no station measures (the teacher's point). Upstream rain matters for
the river's water, so it belongs to the river model (which keeps the gauge catchments), not to the
map. (From 2026-11-30 to 2026-12-02 the section and everything upstream, or the whole basin, by
choice.)

The area is cut once into the 1 km cells and sub-catchments it covers (`weather_areas`,
`weather_area_parts`: each part with its `share` of the cell or sub-catchment), under a key that
changes with the area. `GET /weather/rain-area.json` tells the area (label, km², key, the CQL
filter `area_key = '…'` and the cut layers). The 2D layers become their `_aoi` versions, so the
colours are drawn in the AOI's own shape; the falling rain gets the cells reaching into the area
with their share and, for a cell partly inside, its inside part's outline: the drops fall only
there, as many as the part's share of the cell. A cell's rain is the same all over it (1 km map)
and the model rain is one value per sub-catchment, so a part keeps its cell's or sub-catchment's
value. Without an AOI (module missing) the whole basin is shown, and the answer says why.

Being in their own workspace, these layers are not in the twin's automatic catalogue; the map
panel chooses when to show them. They are meant to replace the station map of
`eddie_precip_interpolation` (5 stations, ASTA's clock read as UTC, the AOI only) once the team
has compared them and agrees.

## The river model's rain

The river model is fed `rain` (ERA5), the rain it is tuned on, not `rain_best`. Feeding it
measured rain would need it tuned on measured rain (CAMELS-LUX `RR_stn`); that is open until the
origin of `RR_stn` is checked against the ASTA stations.

## Temperature and soil moisture: in the background, and one line (2026-12-06)

No map layers for them. They work in the background, in the river model:

* **Snow** (`hydro.cemaneige`, CemaNeige of Valéry et al. 2014, as airGR pairs it with GR4J):
  the day's precipitation is split into rain and snow by the mean temperature (all snow at
  −1 °C or below, all rain at 3 °C or above), the snow builds a pack that melts on warm days
  (degree-day), and GR4J receives the rain plus the melt. Two more parameters, CTG and Kf,
  tuned with GR4J's four; the melt threshold is 0.9 × the mean yearly snowfall.
* **Evaporation**: Oudin, from the temperature (as before).
* **Soil**: GR4J's own soil store, kept per gauge (`model_soil`); at calibration it is checked
  against the ERA5-Land soil moisture of the same catchment (`soil_check`, the correlation of
  the daily values, in the model's scores).
* **Calibration** (`calibrate_all`, daily at 05:10 UTC and `POST /weather/run/calibrate_all`):
  each gauge not tuned with snow yet is tuned on its CAMELS-LUX flow (`WEATHER_CAMELS_FLOW_DIR`,
  default `/app/data/camels_lux`) once the rain and temperature of November 2002 to October 2021
  are stored; until then it reports the missing years. Then the flow runs forward daily
  (`update_flow`), storing `flow`, `snow_pack` and `model_soil`. The state (GR4J's stores and the
  snow) is saved at the end of the final days, so the forecast never enters the model's memory.

And **one line** in the Rain panel, under the rain (`GET /weather/ground.json?day=`,
`ground.py`), for the area and the day shown: *"Ground: wetter than usual for the time of year
(soil water 312 mm, 82nd percentile of 1991–2020). No snow. Air 11 °C (from 7 to 14)."*

* Soil: the area's ERA5-Land soil water against the same time of year (± 15 days) in 1991–2020,
  in five classes (much drier, drier, about as usual, wetter, much wetter: below the 10th, 30th,
  70th, 90th percentile, or above). ERA5-Land lags about 5 days: the newest stored day is used
  and named. At least 10 reference years are needed; until then the line gives the value and
  says how many of the 30 are stored.
* Snow: the river model's snow pack of the gauge whose sub-catchment covers most of the area;
  before the model is tuned, the same routine with its usual settings on the area's own
  precipitation and temperature since 1 September, named an estimate.
* Air: the area's mean, lowest and highest hourly temperature that day.

## Tuning for floods, as a trial (2026-12-07)

The river model is tuned on **KGE**: timing, volume and variability in balance over all days of
2004–2015. That is good on average (NSE 0.69–0.79), but a rare flood weighs little in it: on
15 July 2021 (a test year, never used for tuning) it gave 66 m³/s at Pfaffenthal where 114
were measured. A second target, **`floods`**, is half KGE and half a **high-flow NSE** (the
squared errors of the 10 % highest-flow days, `hydro.high_flow_nse`), so the floods weigh more.

It runs as a **trial**: tuned again next to the model in use (table `weather_model_trials`),
both checked on the same test years (Nov 2015 – Oct 2021) by `pipeline.flood_check`: NSE, KGE,
high-flow NSE, each year's highest flow against the measured one, the July 2021 flood, and the
summer low flows (the price a flood tuning may pay). A verdict sums it up: *better for floods,
ordinary days kept*, *a trade-off*, or *not better*. Nothing in use changes until chosen:

* `POST /weather/run/flood_tuning` (optionally `{"gauges": [3]}`): one trial per tuned gauge,
  about as long as a tuning; the comparisons are under `trials` in `GET /weather/status`.
* `POST /weather/run/use_flood_tuning` with `{"gauges": [3, 5]}`: those trials become the
  models in use, their flow (and so their water level) is run again from 2002, and the levels
  are checked against the measured ones again.

## The water level: rating curves (2026-12-07)

The river model gives flow (m³/s); people, the flood services and the twin's water surface read a
water level. A **rating curve** links them at a gauge. It is fitted (`rating.py`) on the
15-minute pairs of **measured flow** (CAMELS-LUX, 15-minute files) and **measured level** (the AGE
readings the gauge collector stores in `water_level_history`, read only), both on the UTC+1
clock, 14 December 2017 to 31 October 2021: about 134,000 pairs per gauge.

* **Cleaning** of the levels first: readings at or below zero, readings far above anything else
  (a 6,552 cm reading at Pfaffenthal on 2026-06-15) and one-step spikes that come straight back
  (25 at Livange, e.g. −281 cm on 2018-03-02) are left out.
* **Two parts**: Q = a (h − h0)^b up to a break level hb, then a second exponent above it
  (continuous). One curve fitted mostly on ordinary days overshot the July 2021 peaks: used
  backwards (flow → level, as the twin does) it put the peak at Pfaffenthal 79 cm too low and at
  Ettelbrück 109 cm too low; the two-part curve 6 cm and 39 cm.
* **Scores** are level errors in cm (all readings, highest 1 % of flows, July 2021 peak), and the
  curve's **trust**: `good`, `approximate` (another place, or weaker at the top) or
  `not for floods`. First fit on the twin (2026-12-07), two parts at every gauge:

| Gauge | Level station | Median error | Top 1 % | July 2021 peak | Trust |
|---|---|---|---|---|---|
| 1 Livange | Livange | 3.5 cm | +1.1 cm | +255 cm | not for floods |
| 2 Hesperange | Hesperange | 0.6 cm | +0.8 cm | +53 cm | good |
| 3 Luxembourg | Pfaffenthal | 0.7 cm | +0.6 cm | +6 cm | good |
| 4 Hunsdorf | Steinsel (upstream: LIST's Hunsdorf station publishes no level) | 2.8 cm | +5.1 cm | −47 cm | approximate |
| 5 Mersch | Mersch | 0.4 cm | −1.2 cm | +3 cm | good |
| 6 Ettelbrück | Ettelbrück | 1.0 cm | +3.1 cm | −39 cm | good |

* **The model's level**: each flow run also writes `river_level` (the daily flow through the
  curve, with the flow's quality: final, or provisional for the forecast days). After a new curve,
  all the stored flow is turned into levels and **checked against the measured daily mean
  levels** (`model_vs_measured` in the curve's scores, shown under `ratings` in `GET /weather/status`
  and in the `fit_ratings` task's answer): two errors add up there, the river model's and the curve's.
* **`GET /weather/river.json?day=`**: per gauge, the measured daily mean level and latest reading,
  the model's level, the highest level the model expects in the next 7 days, the alert levels and
  the trust; and one line with the gauges whose curve is `good`, e.g. for 15 July 2021:
  "Pfaffenthal: measured 3.98 m, model 2.70 m, falling or steady in the next days, above the
  second alert level". The line is shown in the Rain panel under the Ground line
  (`weather-rain3d.js`), for the day the map shows; for today it is asked again every hour.
* **Stand on the Red Bridge** (a row in the Rain panel, two buttons): the camera at eye height on
  the Grand Duchess Charlotte Bridge, 74 m above the Alzette in Pfaffenthal, looking up or down
  the valley, to watch the water rise during a replay (e.g. 14–15 July 2021, buildings off). The
  height is the Pfaffenthal gauge's water on the 3D terrain (`/water-level/gauges.json`) + 74 m;
  the bridge itself is not drawn.

Limits: the curves come from 2017–2021; a river bed that changes later shifts them (the
year-by-year ratio is printed with the scores: steady at Pfaffenthal, Mersch and Ettelbrück, a
slow drift of about 2 % a year at Hesperange). Daily levels hide the hours of a flash flood. The
July 2021 peak is one event: the errors there are the honest test, not a statistic.

## The request log (2026-12-08)

To find what freezes the twin, `request_log.py` writes one line when **any** backend request
starts (`REQ>`) and one when it ends (`REQ<`, with status, seconds and size), for every module.
A request killed by gunicorn's 600 s timeout never ends, so it shows as a start without an end,
which gunicorn's own access log cannot show. It only observes (nothing about a request changes,
its errors are swallowed); `WEATHER_REQUEST_LOG=0` switches it off. `analyze_requests.ps1` (on the
PC) reads the lines from `docker logs backend_digital_twin`, names the request that held each
killed worker (the culprit) apart from those waiting behind it, and ranks the time per kind of
request.

## The area of interest (Robin's AOI module)

* `GET /weather/aoi` reads the current reach from the AOI module's tables (read only) and gives
  the sub-catchments it runs through (`local`: rain reaching the river along the reach) and all
  those upstream (`upstream`: all the rain flowing past it), with their rain on request.
* Since 2026-12-02 the AOI's "precipitation" area is its "watersheds" (the official national
  sub-catchments along the reach + 500 m along the river), the same as the buildings', and the
  map shows the rain only there (see "Where the rain is shown"). The gauge sub-catchments below
  are its "watersheds_gauged" variant, still built for every reach, for the river model.
* `python -m eddie_weather.export_watersheds <file>` writes the sub-catchments as the AOI's
  "watersheds_gauged" layer (EPSG:2169, its rule; `AOI_WATERSHEDS_GAUGED_PATH`, until 2026-12-02
  `AOI_WATERSHEDS_PATH`). Without it that variant is a 5 km band. That setting belongs to the AOI module.
  On the twin (28 November 2026): the file is `eddie_weather/aoi_watersheds.gpkg` in this
  folder, already shared with the backend and the worker, and `docker-compose.override.yml`
  sets `AOI_WATERSHEDS_PATH=/venv/lib/python3.11/site-packages/eddie_weather/aoi_watersheds.gpkg`
  for both. Reach km 35-50 then gets Hesperange, Pfaffenthal and Hunsdorf (184 km2, not
  degraded). The AOI's envelope grows with it, which is harmless: only the start-up base data
  uses it, and it downloads nothing. Write the file again if the sub-catchments change.
* `tasks.derive_precipitation` is the AOI's precipitation follower (`eddie_aoi.resolver.FOLLOWERS`):
  for the current reach, the newest station hour over its area, from the 1 km map's cells
  reaching into it (cells, mean weighted by each cell's part inside, max), with the AOI scope
  (reach, variant, degraded). It replaces
  `eddie_precip_interpolation.tasks.derive_precipitation` there; the old module's own layers
  keep running until the team retires them.

A sub-catchment is whole: for a short reach it is larger than the land near the reach.

## Files

| File | What it does |
|---|---|
| `stations.py` | ASTA services: requests, clock conversion, parsing, timing measure |
| `sources.py` | Open-Meteo archive (ERA5, ERA5-Land) and forecast (ICON), call budget, retries |
| `catchment.py` | Sub-catchments, grid weights, area averages, the fixed 1 km grid, station rain per area and per cell (IDW), levels of detail, volumes |
| `geoserver.py` | The map layers in GeoServer (and their versions cut to the AOI): time dimension and colours, from the code |
| `hydro.py` | GR4J, CemaNeige snow, Oudin evaporation, KGE and NSE, DDS calibration |
| `ground.py` | The ground in one line: soil against the usual, snow, air (2026-12-06) |
| `rating.py` | Rating curves flow <-> water level, cleaning of the levels, their scores (2026-12-07) |
| `request_log.py` | A start and an end line for every backend request, to find what freezes the twin (2026-12-08) |
| `alzette.py` | The six gauges, their order, the model periods |
| `camels.py`, `check_camels.py` | Reading CAMELS-LUX; quick model check on CAMELS-LUX alone |
| `db.py` | The tables, every read and write, the quality ranks |
| `pipeline.py` | Setup, archive, forecast, stations, measured and best rain, totals, quality report, AOI link, calibration, flow, answers for the map |
| `tasks.py` | Celery tasks, schedule, start-up catch-up, the lock (the only file importing `eddie`) |
| `blueprint.py` | The data API, the day's map, the Terria init file |
| `check_timing.py`, `export_watersheds.py` | Commands to run in the worker |

## Tables (PostGIS, created on first use)

* `weather_places`: the areas (outline as GeoJSON and as a `geometry` column for GeoServer), grid weights.
* `weather_values`: place, variable, level (`15min` … `year`), time (UTC, start), value, unit, quality, source, complete.
* `weather_station_sites`, `weather_station_values`: the stations and their hourly rain (UTC, start of hour, plus the source's own label).
* `weather_models`: the tuned GR4J of each gauge, its scores and saved state.
* `weather_model_trials`: a trial tuning per gauge (the `floods` target) and its comparison with the model in use, until chosen (2026-12-07).
* `weather_ratings`: the rating curve of each gauge, its level station, scores (with the model's levels against the measured ones) and trust (2026-12-07). `water_level_history` (the gauge collector's) is only read.
* `weather_grid_cells`, `weather_grid_values`: the 1 km cells (with a `geometry` column) and the map's hourly rain per cell.
* `weather_jobs`: the backfill log, so a restart resumes where it stopped; also the days asked for on the map.
* `weather_areas`, `weather_area_parts`: the areas of interest the rain is shown for, cut into the cells and sub-catchments they cover (with a `geometry` column), one set per area key.
* Views `weather_rain_map`, `weather_rain_areas` and their `_aoi` versions: what GeoServer publishes (see "The map of measured rain").
* `weather_settings`: shared settings (none used since 2026-12-02).

## Schedule (UTC)

| When | Task | What |
|---|---|---|
| every 15 minutes (:05, :20, :35, :50) | `update_stations` (live) | the newest measured hour, then the measured and the twin's rain; asked four times an hour, as the live service gives only the newest hour and the archive is about a day behind (each value is still one hour of rain) |
| every hour at :20 | `update_forecast` | ICON from a week ago to a week ahead (provisional) |
| every hour at :35 | `update_flow` | GR4J of the tuned gauges, and their water level where a rating curve exists |
| daily 05:10 | `calibrate_all` | tunes each gauge (GR4J with snow) once the history 2002–2021 is stored; until then reports the missing years |
| daily 05:40 | `fit_ratings` | rating curves of the gauges without one, then all the model flow turned into levels and checked; afterwards only "fitted already" |
| every hour at :45 | `backfill` | one more year of reanalysis, then one year of soil moisture for the years fetched before it was added (newest first), while the day's budget allows |
| every day at 06:50 | `update_stations` (recent) | last 3 days, for corrections and gaps |
| every day at 07:10 | `catch_up` | reanalysis from the last final hour to the newest day |
| when a worker starts | `catch_up` → `update_stations` (auto) → `update_forecast` → `update_flow` | fills the gap left by a stop; the first time, the stations' year |

The tasks that write rain share one database lock, so they never write the same values at once;
a run that finds the lock taken skips. Each runs in a real transaction (EDDIE's engine is in
autocommit; the module switches its own connection back), and the archive saves month by month.

**Call budget.** Open-Meteo's free API allows 10,000 calls a day (non-commercial). A year of
reanalysis costs about 1,000 calls (soil moisture rides on the temperature requests: up to 10
variables count as one call); the module keeps under 8,000 a day, so 1950 to today takes
about 10 days of background work, 2002 onwards first. Filling soil moisture for the years
fetched before it was added costs about 800 calls a year (ERA5-Land only). The station services have no stated limit.

## API

| Request | Answer |
|---|---|
| `GET /weather/places[?kind=sub_catchment]` | GeoJSON of the areas |
| `GET /weather/series?places=a,b&variable=rain_best&start=…&end=…[&level=auto]` | per place: times (UTC and local), values, quality, complete; for rain, the volume in m³ |
| `GET /weather/at?time=…&level=hour` | one value per place for the period holding `time` |
| `GET /weather/aoi[?start=…&end=…]` | the current reach, its local and upstream watersheds, their rain |
| `GET /weather/stations` | the stations, their latest hour and last 24 h |
| `GET /weather/quality[?start=…&end=…]` | model against measured rain per area: hours, days, totals, bias, hourly and daily correlation, wet/dry agreement (default: last 90 days) |
| `GET /weather/status` | what is stored, the backfill log, the stations, the model scores, the rating curves |
| `POST /weather/map/day` with `{"date": "YYYY-MM-DD"}` | draws that Luxembourg day's map of measured rain if missing: `ready`, `cached`, or `no_data` (404) |
| `GET /weather/rain-area.json` | where the rain is shown: the current area of interest (label, km², key, CQL filter, cut layers) |
| `GET /weather/river.json[?day=YYYY-MM-DD]` | water level per gauge: measured (daily mean, latest reading), the river model's, the highest ahead, alert levels, trust; one line |
| `GET /weather/climate.json` | the climate around 2050: change of rain, temperature and heavy-rain days per season (median and range of 7 models) |
| `GET /weather/map/cells.json?start=…&end=…` or `?latest=3` | the rain of each 1 km cell per hour (stations' map, or the model rain per sub-catchment for older hours), for the falling rain; `no_data` (404) when neither is stored |
| `GET /weather/terria/rain/<date>.json` | Terria init file: that day's rain (sub-catchments, and the map when stations measured) |
| `POST /weather/run/<setup\|backfill\|catch_up\|forecast\|stations\|flow\|calibrate\|calibrate_all\|ratings\|flood_tuning\|use_flood_tuning\|publish>` | starts a step now (`ratings` with `{"force": true}` refits every curve; see "Tuning for floods") |

Dates without a zone (`2025-12-01`) are Luxembourg time. `level=auto` picks the finest level
that keeps the answer small (15 minutes up to 3 days, hours up to a month, days up to 2 years,
months up to 15 years, then years).

## Setting it up (on the PC)

1. Mount the module (backend, celery_worker, celery_beat) and CAMELS-LUX (celery_worker) in
   `docker-compose.override.yml`, as on branch `lagloire/eddie-weather`; restart them.
2. `POST /weather/run/setup` with `{"path": "/app/data/camels_lux/catchments_CAMELS-LUX.shp", "id_field": "gauge_id"}`.
   (Since 2026-12-05 the worker does this itself on start when no places are stored and that file is
   mounted, `WEATHER_CAMELS_CATCHMENTS`.)
3. Measure the stations' clock: `docker compose exec celery_worker /venv/bin/python -m eddie_weather.check_timing`.
   If it reports `start`, set `WEATHER_ASTA_LABEL=start` for the worker, restart it, and run
   `POST /weather/run/stations` with `{"mode": "backfill"}` so the stored hours are rewritten.
4. The schedule does the rest. Follow it on `GET /weather/status` and `GET /weather/quality`.
5. Once 2002–2021 is in, tune each gauge (`POST /weather/run/calibrate`, see `check_camels.py` first).
6. With Robin: export the watersheds and set `AOI_WATERSHEDS_PATH` (see above).

## Tests

```bash
pip install -e eddie_weather[dev]
pytest eddie_weather/tests                       # SQLite, stand-ins for Open-Meteo and ASTA
TEST_WEATHER_POSTGIS_URL=postgresql+psycopg2://user@host:port/db pytest eddie_weather/tests
```

The second line adds the parts that need PostGIS: real transactions on an autocommit engine,
the lock, the geometry column, the AOI tables. Use an empty database: the tests drop and
create their tables.

## Limits to state with the results

* ERA5 rain is modelled on cells of about 28 km: the rain of an area, not of a street. ICON-D2
  (2 km) is sampled at the same grid points.
* The stations are point measurements about 10–15 km apart; between them, IDW gives a smooth
  estimate, not a measurement. Measured history goes back a year only (the service keeps 366 days).
  The south of the Livange sub-catchment reaches France, where ASTA has no stations: there,
  more hours fall back on ERA5.
* The stations' hour convention is measured, not documented: `check_timing` found the value
  belongs to the hour before its label for 29 of 30 stations (27 November 2026).
* Before 1979 ERA5 had no satellite data to work from: values of 1950–1978 (rain, temperature,
  soil moisture) are less certain than recent ones.
* Soil moisture is modelled (ERA5-Land), not measured, and the river model does not use it as an
  input: GR4J keeps its own soil store, checked against it. It is shown, as one line, as an
  indicator of how wet the ground is compared with the usual.
* The snow routine has one elevation layer (the basin lies between about 200 and 450 m) and
  splits rain and snow on the daily mean temperature only.
* GR4J is a lumped model: one flow per gauge, no flooded areas. Daily: on 15 July 2021 at
  Pfaffenthal it gave 66 m³/s where 114 were measured (daily means): it turns too little of an
  extreme rain into quick runoff, and does not follow the flood wave down the valley.
* The model's water level adds the rating curve's error to the model's (see "The water level").
* Provisional values change until better ones arrive.

## Planned extensions (decided 27 November 2026)

In this order, each one tested on the twin before the next:

1. **Map panel**: the twin's precipitation per sub-catchment, labelled measured / model / forecast,
   shown as "Precipitation (rain and snow, mm of water)": the stored `rain` series is total
   precipitation, as in ERA5 and at the stations.
2. **Snow and evaporation, with the river model's calibration**: done 2026-12-06 (see
   "Temperature and soil moisture"); no map layers, as decided then.
3. **"Wetter than usual"**: done 2026-12-06, as one line in the Rain panel.

Not planned: wind and pressure. They do not change where the water goes, and an average over a
sub-catchment means little for them; if a module needs them, they belong at the station points.

Data: ASTA (CC0), Open-Meteo (CC BY 4.0), ERA5 and ERA5-Land (Copernicus Climate Change
Service), DWD ICON, CAMELS-LUX v2.1 (LIST, CC BY 4.0, doi:10.5281/zenodo.18776538).
