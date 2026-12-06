"""The ground in one line (2026-12-06): wetter or drier than usual, snow, air temperature.

Shown under the rain in the Rain panel for the area and the day the map shows, never as a map
layer: it explains why the same rain floods one week and not the next (wet ground lets more of
it run off). Temperature and soil moisture are otherwise used in the background only, by the
river model (evaporation, snow, soil store).

* Soil: ERA5-Land water in the top metre (mm), the area's daily mean, compared with the same
  time of year (the day +/- 15 days) in the reference years 1991-2020: its percentile among
  those days, in five classes. At least 10 reference years are needed; until the history is
  back the line says how many are stored. ERA5-Land lags about five days, so for the last
  days (and the forecast) the newest stored day is used, and the line says which.
* Snow: the snow on the ground (mm of water), from the river model's snow pack (CemaNeige,
  tuned with GR4J) of the gauge whose sub-catchment covers most of the area; before the model is
  tuned, the same snow routine with its usual settings run on the area's own precipitation and
  temperature since 1 September - and the line says it is an estimate.
* Air: the area's mean temperature that day (stored hourly temperature, the forecast for days to
  come).
"""

from __future__ import annotations

import datetime as dt
from typing import Dict, Mapping, Optional

import numpy as np
import pandas as pd

from eddie_weather import alzette, db, hydro

REFERENCE = (1991, 2020)
WINDOW_DAYS = 15
MIN_REFERENCE_YEARS = 10
SOIL_LAG_DAYS = 10  # look back this far for the newest ERA5-Land day
LOCAL = "Europe/Luxembourg"
CLASSES = ((10, "much drier than usual"), (30, "drier than usual"), (70, "about as usual"),
           (90, "wetter than usual"), (101, "much wetter than usual"))


def soil_class(percentile: float) -> str:
    for limit, name in CLASSES:
        if percentile < limit:
            return name
    return CLASSES[-1][1]


def _weighted_daily(conn, weights: Mapping[str, float], variable: str, level: str, start, end) -> pd.Series:
    """The area's value per stored time: the places' values weighted by their share of the area
    (only times where every place has a value)."""
    long = db.read_values(conn, list(weights), variable, level, start, end)
    if long.empty:
        return pd.Series(dtype=float)
    table = db.wide(long, list(weights)).dropna()
    if table.empty:
        return pd.Series(dtype=float)
    w = np.array([weights[p] for p in table.columns], dtype=float)
    return pd.Series(table.to_numpy() @ (w / w.sum()), index=table.index)


def _local_day(times: pd.DatetimeIndex) -> pd.DatetimeIndex:
    return times.tz_convert(LOCAL).tz_localize(None).normalize()


def _local_bounds(day: dt.date):
    start = pd.Timestamp(day).tz_localize(LOCAL).tz_convert("UTC")
    return start, start + pd.Timedelta(days=1)


def soil_state(conn, weights: Mapping[str, float], day: dt.date) -> dict:
    """The area's soil moisture on ``day`` (or the newest day before it) against the reference."""
    first = day - dt.timedelta(days=SOIL_LAG_DAYS)
    start, _ = _local_bounds(first)
    _, end = _local_bounds(day)
    recent = _weighted_daily(conn, weights, "soil_moisture", "day", start, end)
    if recent.empty:
        return {"status": "no_data", "note": f"no ERA5-Land soil moisture stored for {day} or the {SOIL_LAG_DAYS} days before"}
    when = _local_day(recent.index)[-1].date()
    value = float(recent.iloc[-1])
    ref_start, _ = _local_bounds(dt.date(REFERENCE[0], 1, 1))
    _, ref_end = _local_bounds(dt.date(REFERENCE[1], 12, 31))
    reference = _weighted_daily(conn, weights, "soil_moisture", "day", ref_start, ref_end)
    answer = {"mm": round(value, 1), "as_of": when.isoformat(), "reference": f"{REFERENCE[0]}-{REFERENCE[1]}"}
    if reference.empty:
        return dict(answer, status="not_enough_history", reference_years=0)
    days = _local_day(reference.index)
    target = pd.Timestamp(when).dayofyear
    distance = np.abs(days.dayofyear.to_numpy() - target)
    distance = np.minimum(distance, 365 - distance)
    window = reference[distance <= WINDOW_DAYS]
    years = int(pd.Index(days[distance <= WINDOW_DAYS].year).nunique())
    answer["reference_years"] = years
    if years < MIN_REFERENCE_YEARS:
        return dict(answer, status="not_enough_history")
    values = window.to_numpy()
    percentile = float((values < value).mean() * 100.0)
    # Lagloire 2026-12-06: say "wetter / drier than any stored year" at the extremes, not "100th percentile".
    extreme = "wettest" if value > values.max() else "driest" if value < values.min() else None
    return dict(answer, status="ok", percentile=round(percentile), extreme=extreme,
                **{"class": soil_class(percentile)})


def _main_gauge(weights: Mapping[str, float]) -> alzette.Gauge:
    """The gauge whose sub-catchment holds most of the area."""
    by_place = {g.place_id: g for g in alzette.GAUGES}
    best = max((p for p in weights if p in by_place), key=lambda p: weights[p], default=alzette.GAUGES[-1].place_id)
    return by_place[best]


def snow_state(conn, weights: Mapping[str, float], day: dt.date) -> dict:
    """Snow on the ground at the end of ``day`` (mm of water)."""
    gauge = _main_gauge(weights)
    start, end = _local_bounds(day)
    # The river model's pack, when it is tuned and has run that day (UTC+1 model days).
    stored = db.read_values(conn, [gauge.catchment_id], "snow_pack", "day",
                            start - pd.Timedelta(hours=2), end)
    if not stored.empty:
        return {"status": "ok", "mm": round(float(stored["value"].iloc[-1]), 1),
                "source": f"river model (CemaNeige, tuned on {gauge.name})"}
    # Otherwise the same routine with its usual settings on the area's own weather since 1 September.
    season = dt.date(day.year if day.month >= 9 else day.year - 1, 9, 1)
    first, _ = _local_bounds(season)
    rain = _weighted_daily(conn, weights, "rain_best", "day", first, end)
    temp = _weighted_daily(conn, weights, "temperature", "day", first, end)
    both = pd.DataFrame({"rain": rain, "temp": temp}).dropna()
    if both.empty or _local_day(both.index)[-1].date() < day - dt.timedelta(days=1):
        return {"status": "no_data", "note": "no rain or temperature stored for the season so far"}
    threshold = hydro.SNOW_THRESHOLD_SHARE * max(10.0, hydro.mean_yearly_snowfall(both["rain"], both["temp"]))
    run = hydro.cemaneige(hydro.SNOW_TYPICAL, both["rain"].to_numpy(), both["temp"].to_numpy(), threshold)
    return {"status": "estimate", "mm": round(float(run.pack[-1]), 1),
            "source": "estimated with the snow routine's usual settings, the river model is not tuned yet"}


def air_state(conn, weights: Mapping[str, float], day: dt.date) -> dict:
    start, end = _local_bounds(day)
    hourly = _weighted_daily(conn, weights, "temperature", "hour", start, end)
    if hourly.empty:
        return {"status": "no_data"}
    return {"status": "ok", "mean_c": round(float(hourly.mean()), 1),
            "min_c": round(float(hourly.min()), 1), "max_c": round(float(hourly.max()), 1)}


def describe(soil: dict, snow: dict, air: dict) -> str:
    """The one line."""
    parts = []
    if soil.get("status") == "ok":
        when = "" if soil.get("as_of_day_shown") else f", as of {soil['as_of']}"
        years = soil.get("reference_years", 0)
        reference = soil["reference"] if years >= 30 else f"the {years} years of {soil['reference']} stored so far"
        extreme = soil.get("extreme")
        if extreme:
            more = "more" if extreme == "wettest" else "less"
            stored = (f"any year of {soil['reference']}" if years >= 30
                      else f"any of the {years} stored years of {soil['reference']}")
            compared = f"{more} than in {stored} at this time of year"
        else:
            compared = f"{_ordinal(soil['percentile'])} percentile of {reference}"
        parts.append(f"Ground: {soil['class']} for the time of year (soil water {soil['mm']:.0f} mm, "
                     f"{compared}{when}).")
    elif soil.get("status") == "not_enough_history":
        parts.append(f"Ground: soil water {soil['mm']:.0f} mm (as of {soil['as_of']}); compared with the usual once "
                     f"more reference years are stored ({soil.get('reference_years', 0)} of 30 so far).")
    else:
        parts.append("Ground: no soil moisture stored for this day yet.")
    if snow.get("status") in ("ok", "estimate"):
        mm = snow["mm"]
        parts.append("No snow." if mm < 1.0 else f"Snow on the ground: {mm:.0f} mm of water ({snow['source']}).")
    if air.get("status") == "ok":
        parts.append(f"Air {air['mean_c']:.0f} °C (from {air['min_c']:.0f} to {air['max_c']:.0f}).")
    return " ".join(parts)


def _ordinal(n: int) -> str:
    n = int(n)
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def ground(conn, weights: Mapping[str, float], day: dt.date) -> dict:
    """Everything for the line, for an area (place -> km2 inside it) and a local day."""
    soil = soil_state(conn, weights, day)
    if soil.get("as_of"):
        soil["as_of_day_shown"] = soil["as_of"] == day.isoformat()
    snow = snow_state(conn, weights, day)
    air = air_state(conn, weights, day)
    return {"day": day.isoformat(), "soil": soil, "snow": snow, "air": air, "text": describe(soil, snow, air)}


def area_weights(conn, area: Optional[dict]) -> Dict[str, float]:
    """The sub-catchments of the area shown and their km2 inside it (the whole basin without an AOI)."""
    if area and area.get("mode") == "aoi":
        parts = db.read_area_parts(conn, area["key"], "place")
        if not parts.empty:
            return {r.part_id: float(r.area_km2) for r in parts.itertuples() if r.area_km2 > 0}
    return {g.place_id: alzette.sub_catchment_area_km2(g.camels_id) for g in alzette.GAUGES}
