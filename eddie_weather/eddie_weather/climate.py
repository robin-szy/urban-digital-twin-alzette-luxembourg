"""Climate around 2050 (2026-12-03): how much wetter or drier, and warmer, the seasons get.

Not the weather of any day: the average of many years, from climate models.

* Source: the Open-Meteo Climate API (https://climate-api.open-meteo.com/v1/climate): CMIP6
  HighResMIP models, a high-emission scenario ("as close to RCP8.5 as possible within CMIP6"),
  statistically downscaled to 10 km and bias-corrected with ERA5-Land by Open-Meteo, daily,
  1950 to 2050. Seven models: their spread is shown, since they disagree on rain far more than
  on temperature.
* One point, the centre of the Alzette basin: the models' own cells are 20 to 50 km wide, so a
  finer split would be invented detail.
* Daily rain and mean temperature from 1991 to 2049 are fetched once (about 2,200 weighted
  calls of the free API, in 2-year requests within the twin's call budget) and kept as monthly
  sums: rain (mm), mean temperature (degC) and days with at least 20 mm of rain.
* Compared: 1991-2020 (the reference the twin uses elsewhere) with 2021-2035 and 2036-2049
  ("around 2050"), per season (winter = December to February) and for the year.

Attribution (required): climate data CMIP6 (CC BY 4.0), via Open-Meteo.
"""

from __future__ import annotations

import datetime as dt
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from eddie_weather import sources

CLIMATE_URL = "https://climate-api.open-meteo.com/v1/climate"
MODELS: Tuple[str, ...] = ("CMCC_CM2_VHR4", "FGOALS_f3_H", "HiRAM_SIT_HR", "MRI_AGCM3_2_S",
                           "EC_Earth3P_HR", "MPI_ESM1_2_XR", "NICAM16_8S")
DAILY: Tuple[str, ...] = ("precipitation_sum", "temperature_2m_mean")
FIRST_DAY = dt.date(1991, 1, 1)
LAST_DAY = dt.date(2049, 12, 31)  # the service's data ends at 2050-01-01
CHUNK_YEARS = 2  # one request: 2 years x 7 models x 2 variables = about 73 weighted calls
HEAVY_MM = 20.0  # a heavy-rain day (mm in the day)
BASELINE = (1991, 2020)
WINDOWS: Tuple[Tuple[str, int, int], ...] = (("2021-2035", 2021, 2035), ("2036-2049", 2036, 2049))
SEASONS: Dict[str, Tuple[int, ...]] = {"winter": (12, 1, 2), "spring": (3, 4, 5), "summer": (6, 7, 8),
                                       "autumn": (9, 10, 11), "year": tuple(range(1, 13))}
SCENARIO = ("CMIP6 HighResMIP climate models, high-emission scenario (close to RCP8.5), downscaled to "
            "10 km and bias-corrected with ERA5-Land by Open-Meteo")
ATTRIBUTION = "Climate data: CMIP6 (CC BY 4.0), via Open-Meteo"
JOB = "climate"


def chunks(first: dt.date = FIRST_DAY, last: dt.date = LAST_DAY, years: int = CHUNK_YEARS) -> List[Tuple[dt.date, dt.date]]:
    """The requests: ``years`` calendar years each."""
    out = []
    year = first.year
    while year <= last.year:
        end = min(dt.date(year + years - 1, 12, 31), last)
        out.append((max(first, dt.date(year, 1, 1)), end))
        year += years
    return out


def chunk_name(start: dt.date, end: dt.date) -> str:
    return f"{start.year}-{end.year}"


def request_cost(start: dt.date, end: dt.date, models: Sequence[str] = MODELS) -> float:
    """Weighted calls of one request (the service counts models x variables together)."""
    return sources.CallBudget.cost(1, (end - start).days + 1, len(models) * len(DAILY))


def fetch_daily(point: Tuple[float, float], start: dt.date, end: dt.date, models: Sequence[str] = MODELS,
                fetch=None, budget: Optional[sources.CallBudget] = None, timeout: float = 120.0) -> pd.DataFrame:
    """Daily rain (mm) and mean temperature (degC) of each model at ``point`` (lat, lon):
    columns date, model, rain_mm, temp_c. Raises SourceError when the budget is spent."""
    cost = request_cost(start, end, models)
    if budget is not None and not budget.take(cost, wait=True):
        raise sources.SourceError("daily call budget spent: the rest waits for tomorrow")
    params = {"latitude": f"{point[0]:.4f}", "longitude": f"{point[1]:.4f}",
              "start_date": start.isoformat(), "end_date": end.isoformat(),
              "models": ",".join(models), "daily": ",".join(DAILY), "timezone": "GMT"}
    answer = sources._get(sources._query(CLIMATE_URL, params), fetch, timeout)[0]  # pylint: disable=protected-access
    return parse_daily(answer, models)


def parse_daily(answer: dict, models: Sequence[str] = MODELS) -> pd.DataFrame:
    """The service's answer as rows. With several models a column is ``<variable>_<model>``;
    with one, just ``<variable>``."""
    daily = answer.get("daily") or {}
    dates = pd.to_datetime(daily.get("time", []))
    frames = []
    for model in models:
        rain = daily.get(f"precipitation_sum_{model}", daily.get("precipitation_sum") if len(models) == 1 else None)
        temp = daily.get(f"temperature_2m_mean_{model}", daily.get("temperature_2m_mean") if len(models) == 1 else None)
        if rain is None and temp is None:
            continue
        frames.append(pd.DataFrame({
            "date": dates, "model": model,
            "rain_mm": pd.to_numeric(pd.Series(rain if rain is not None else [None] * len(dates)), errors="coerce").to_numpy(),
            "temp_c": pd.to_numeric(pd.Series(temp if temp is not None else [None] * len(dates)), errors="coerce").to_numpy(),
        }))
    if not frames:
        raise sources.SourceError("the climate service answered without any model's values")
    return pd.concat(frames, ignore_index=True)


def monthly(daily: pd.DataFrame) -> pd.DataFrame:
    """Monthly rain sum, mean temperature and heavy-rain days per model: model, year, month,
    rain_mm, temp_c, heavy_days, days (days with a rain value)."""
    frame = daily.dropna(subset=["rain_mm", "temp_c"], how="all").copy()
    frame["year"] = frame["date"].dt.year
    frame["month"] = frame["date"].dt.month
    frame["heavy"] = (frame["rain_mm"] >= HEAVY_MM).astype(int)
    out = frame.groupby(["model", "year", "month"]).agg(
        rain_mm=("rain_mm", "sum"), temp_c=("temp_c", "mean"), heavy_days=("heavy", "sum"),
        days=("rain_mm", "count")).reset_index()
    return out


def seasonal(months: pd.DataFrame) -> pd.DataFrame:
    """Per model, season and season-year: rain total (mm), mean temperature, heavy days. A winter
    belongs to the year of its January (December from the year before). Only complete seasons."""
    if months.empty:
        return pd.DataFrame(columns=["model", "season", "year", "rain_mm", "temp_c", "heavy_days"])
    rows = []
    frame = months.copy()
    for season, wanted in SEASONS.items():
        part = frame[frame["month"].isin(wanted)].copy()
        part["season_year"] = np.where((season == "winter") & (part["month"] == 12), part["year"] + 1, part["year"])
        grouped = part.groupby(["model", "season_year"]).agg(
            rain_mm=("rain_mm", "sum"), temp_c=("temp_c", "mean"), heavy_days=("heavy_days", "sum"),
            months=("month", "nunique"))
        grouped = grouped[grouped["months"] == len(wanted)].reset_index()
        grouped["season"] = season
        rows.append(grouped.rename(columns={"season_year": "year"}).drop(columns="months"))
    return pd.concat(rows, ignore_index=True)[["model", "season", "year", "rain_mm", "temp_c", "heavy_days"]]


def _window(frame: pd.DataFrame, first: int, last: int) -> pd.DataFrame:
    return frame[(frame["year"] >= first) & (frame["year"] <= last)].groupby(["model", "season"]).agg(
        rain_mm=("rain_mm", "mean"), temp_c=("temp_c", "mean"), heavy_days=("heavy_days", "mean"),
        years=("year", "nunique"))


def _spread(values: pd.Series, digits: int) -> dict:
    values = values.dropna()
    if values.empty:
        return {"median": None, "low": None, "high": None}
    return {"median": round(float(values.median()), digits), "low": round(float(values.min()), digits),
            "high": round(float(values.max()), digits)}


def summary(months: pd.DataFrame, expected_chunks: int, done_chunks: int) -> dict:
    """The changes per season and window (median of the models and their range), the reference
    values, and each decade's year values for a small chart."""
    answer = {"status": "ready" if done_chunks >= expected_chunks and not months.empty else
              ("partial" if not months.empty else "not_loaded"),
              "loaded": f"{done_chunks} of {expected_chunks} parts", "scenario": SCENARIO, "attribution": ATTRIBUTION,
              "point": "centre of the Alzette basin (the models' cells are 20-50 km wide)",
              "baseline": f"{BASELINE[0]}-{BASELINE[1]}", "heavy_mm": HEAVY_MM,
              "models": sorted(months["model"].unique().tolist()) if not months.empty else [],
              "seasons": [], "decades": []}
    if months.empty:
        return answer
    seasons = seasonal(months)
    base = _window(seasons, *BASELINE)
    for season in SEASONS:
        entry = {"season": season, "reference": {}, "windows": []}
        if season in base.index.get_level_values("season"):
            ref = base.xs(season, level="season")
            entry["reference"] = {"rain_mm": _spread(ref["rain_mm"], 0), "temp_c": _spread(ref["temp_c"], 1),
                                  "heavy_days": _spread(ref["heavy_days"], 1)}
        for name, first, last in WINDOWS:
            future = _window(seasons, first, last)
            if season not in future.index.get_level_values("season") or season not in base.index.get_level_values("season"):
                entry["windows"].append({"window": name, "available": False})
                continue
            fut, ref = future.xs(season, level="season"), base.xs(season, level="season")
            common = fut.index.intersection(ref.index)
            fut, ref = fut.loc[common], ref.loc[common]
            entry["windows"].append({
                "window": name, "available": True, "models": int(len(common)),
                "rain_change_pct": _spread((fut["rain_mm"] - ref["rain_mm"]) / ref["rain_mm"] * 100.0, 0),
                "temp_change_c": _spread(fut["temp_c"] - ref["temp_c"], 1),
                "heavy_days_change": _spread(fut["heavy_days"] - ref["heavy_days"], 1),
            })
        answer["seasons"].append(entry)
    years = seasons[seasons["season"] == "year"].copy()
    years["decade"] = (years["year"] // 10) * 10
    for decade, group in years.groupby("decade"):
        per_model = group.groupby("model").agg(rain_mm=("rain_mm", "mean"), temp_c=("temp_c", "mean"))
        answer["decades"].append({"decade": f"{decade}s", "years": int(group["year"].nunique()),
                                  "rain_mm": _spread(per_model["rain_mm"], 0), "temp_c": _spread(per_model["temp_c"], 1)})
    return answer


def basin_point(conn) -> Tuple[float, float]:
    """(lat, lon) of the centre of the basin's sub-catchments."""
    import shapely  # pylint: disable=import-outside-toplevel

    from eddie_weather import pipeline  # pylint: disable=import-outside-toplevel

    geometries = list(pipeline.place_geometries(conn).values())
    if not geometries:
        raise ValueError("no sub-catchments stored yet: run the setup first")
    centre = shapely.union_all(geometries).centroid
    return float(centre.y), float(centre.x)


def update(conn, fetch=None, budget: Optional[sources.CallBudget] = None, checkpoint=None,
           max_chunks: Optional[int] = None) -> dict:
    """Fetch the parts not stored yet (job ``climate``), each saved at once. Stops when the
    day's call budget is spent; the next run goes on."""
    from eddie_weather import db  # pylint: disable=import-outside-toplevel

    point = basin_point(conn)
    done = db.done_chunks(conn, JOB)
    todo = [c for c in chunks() if chunk_name(*c) not in done]
    fetched, rows = [], 0
    for start, end in todo[:max_chunks] if max_chunks else todo:
        name = chunk_name(start, end)
        try:
            months = monthly(fetch_daily(point, start, end, fetch=fetch, budget=budget))
        except sources.SourceError as error:
            db.mark_job(conn, JOB, name, "failed", message=str(error)[:300])
            if checkpoint:
                checkpoint()
            return {"status": "stopped", "reason": str(error), "fetched": fetched, "rows": rows,
                    "left": len(todo) - len(fetched)}
        rows += db.write_climate(conn, months)
        db.mark_job(conn, JOB, name, "done", rows=len(months), message=f"{start} to {end}, {months['model'].nunique()} models")
        fetched.append(name)
        if checkpoint:
            checkpoint()
    return {"status": "success", "fetched": fetched, "rows": rows, "left": len(todo) - len(fetched),
            "point": [round(point[0], 4), round(point[1], 4)]}


def report(conn) -> dict:
    """:func:`summary` of what is stored."""
    from eddie_weather import db  # pylint: disable=import-outside-toplevel

    expected = {chunk_name(*c) for c in chunks()}
    done = db.done_chunks(conn, JOB) & expected
    return summary(db.read_climate(conn), len(expected), len(done))
