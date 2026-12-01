"""Measured rain: the ASTA weather stations of Luxembourg (agrimeteo network, CC0).

Two services of the national INSPIRE geoportal, both free and without a key:

* **Hourly** (``mf`` workspace): every hour of the last 366 days, published about once a day.
* **Live** (``ml`` workspace): the latest hours, updated every hour.

What is known about their time, and how it is used here:

* The timestamps are **local winter time, UTC+1, all year** (dataset page on data.public.lu:
  "local wintertime (GMT+1)"). The ``day`` and ``time`` fields say so (``01:00:00+01:00``);
  the ``datetime`` field shows the same clock time wrongly marked ``Z``. The instant of the
  label is therefore ``day`` + ``time``, converted to UTC.
* Whether a value is the rain of the hour **before** its label or **after** it is not
  documented. :data:`LABEL` holds the convention; ``check_timing`` measures it on the twin's
  own data. "end" (the hour before) is the usual convention for sums and the starting value.

Every value is stored in the twin's convention: UTC, labelled by the start of its hour.
No ``eddie`` import: tested alone.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

HOURLY_URL = "https://wms.inspire.geoportail.lu/geoserver/mf/wfs"
HOURLY_LAYER = "MF.PointTimeSeriesObservation_Hourly_ASTA_sum_nn050"
LIVE_URL = "https://wms.inspire.geoportail.lu/geoserver/ml/wfs"
LIVE_LAYER = "MF.PointTimeSeriesObservation_Live_ASTA_sum_nn050"
SOURCE = "ASTA stations (geoportail.lu, CC0)"
HORIZON_DAYS = 366  # the hourly service keeps a rolling year

#: Offset of the stations' clock from UTC, in hours (local winter time all year: documented).
CLOCK_OFFSET_H = 1
#: "end": a value is the rain of the hour ending at its label; "start": of the hour starting
#: there. To be set from the result of ``python -m eddie_weather.check_timing`` (env override).
LABEL = os.environ.get("WEATHER_ASTA_LABEL", "end")

Fetcher = Callable[[str, float], object]


class StationError(RuntimeError):
    """The station service did not give a usable answer."""


def _fetch_json(url: str, timeout: float) -> object:
    request = urllib.request.Request(url, headers={"User-Agent": "eddie-weather (Alzette digital twin, student project)"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _clock_z(moment: dt.datetime) -> str:
    """A UTC instant written on the stations' clock, as their ``datetime`` filter expects."""
    local = moment.astimezone(dt.timezone.utc) + dt.timedelta(hours=CLOCK_OFFSET_H)
    return local.strftime("%Y-%m-%dT%H:%M:%SZ")


def hourly_url(start: dt.datetime, end: dt.datetime) -> str:
    """Request for every station between two instants (UTC; both bounds exclusive at the source)."""
    params = {"SERVICE": "WFS", "VERSION": "2.0.0", "REQUEST": "GetFeature", "TYPENAME": HOURLY_LAYER,
              "SRSNAME": "EPSG:4326", "OUTPUTFORMAT": "application/json",
              "CQL_FILTER": f"datetime AFTER {_clock_z(start)} AND datetime BEFORE {_clock_z(end)}"}
    return HOURLY_URL + "?" + urllib.parse.urlencode(params)


def live_url() -> str:
    params = {"service": "WFS", "version": "2.0.0", "request": "GetFeature", "typeNames": LIVE_LAYER,
              "SRSNAME": "EPSG:4326", "outputFormat": "application/json", "count": "2000"}
    return LIVE_URL + "?" + urllib.parse.urlencode(params)


@dataclass
class Parsed:
    stations: pd.DataFrame   # station_id, name, lat, lon
    values: pd.DataFrame     # station_id, label_utc, start_utc, value
    anomalies: int           # features whose two time fields disagree (skipped)


def label_instant(props: dict) -> Optional[pd.Timestamp]:
    """The instant of a feature's label, in UTC, from ``day`` + ``time`` (which carries +01:00).

    Checked against ``datetime`` (the same clock time marked Z): if they disagree, the feature
    is not trusted and ``None`` is returned.
    """
    day, time, raw = props.get("day"), props.get("time"), props.get("datetime")
    if not day or not time:
        return None
    try:
        label = pd.Timestamp(f"{day}T{time}")
    except ValueError:
        return None
    if label.tzinfo is None:
        label = label.tz_localize(dt.timezone(dt.timedelta(hours=CLOCK_OFFSET_H)))
    label = label.tz_convert("UTC")
    if raw:
        try:
            clock = pd.Timestamp(raw).tz_localize(None) if pd.Timestamp(raw).tzinfo else pd.Timestamp(raw)
        except ValueError:
            return None
        if clock != (label + pd.Timedelta(hours=CLOCK_OFFSET_H)).tz_localize(None):
            return None
    return label


def to_start(label_utc: pd.Timestamp, label: str = None) -> pd.Timestamp:
    """The start of the hour a value belongs to, under the label convention."""
    convention = label or LABEL
    if convention not in ("end", "start"):
        raise ValueError("the label convention is 'end' or 'start'")
    return label_utc - pd.Timedelta(hours=1) if convention == "end" else label_utc


def parse(answer: dict, label: str = None) -> Parsed:
    """A WFS answer -> stations and values (UTC, start of hour). Missing values stay missing."""
    stations: Dict[str, dict] = {}
    rows: List[dict] = []
    anomalies = 0
    for feature in (answer or {}).get("features", []):
        props = feature.get("properties") or {}
        href = str(props.get("featureofinterest_xlink_href") or "")
        station_id = href.rstrip("/").rsplit("/", 1)[-1]
        if not station_id:
            continue
        coords = (feature.get("geometry") or {}).get("coordinates") or [None, None]
        if station_id not in stations and coords[0] is not None:
            stations[station_id] = {"station_id": station_id, "name": props.get("name_descr") or station_id,
                                    "lon": float(coords[0]), "lat": float(coords[1])}
        when = label_instant(props)
        if when is None:
            anomalies += 1
            continue
        value = props.get("sum_nn050")
        value = None if value is None else float(value)
        if value is not None and (value < 0 or not math.isfinite(value)):
            value = None
        rows.append({"station_id": station_id, "label_utc": when, "start_utc": to_start(when, label), "value": value})
    values = pd.DataFrame(rows, columns=["station_id", "label_utc", "start_utc", "value"])
    if not values.empty:
        values = values.drop_duplicates(["station_id", "start_utc"], keep="last").sort_values(["station_id", "start_utc"])
    return Parsed(pd.DataFrame(list(stations.values()), columns=["station_id", "name", "lat", "lon"]),
                  values.reset_index(drop=True), anomalies)


def fetch_hourly(start: dt.datetime, end: dt.datetime, fetch: Optional[Fetcher] = None, chunk_days: int = 7,
                 timeout: float = 120.0, label: str = None) -> Parsed:
    """Every station's hourly rain between two UTC instants, a week per request."""
    pieces: List[Parsed] = []
    first = start
    while first < end:
        last = min(first + dt.timedelta(days=chunk_days), end)
        # One hour of overlap at each side: the source's bounds are exclusive.
        url = hourly_url(first - dt.timedelta(hours=1), last + dt.timedelta(hours=1))
        try:
            pieces.append(parse((fetch or _fetch_json)(url, timeout), label))
        except (OSError, ValueError) as error:
            raise StationError(f"ASTA hourly service failed for {first:%Y-%m-%d}: {error}") from error
        first = last
    return _join(pieces)


def fetch_live(fetch: Optional[Fetcher] = None, timeout: float = 60.0, label: str = None) -> Parsed:
    try:
        return parse((fetch or _fetch_json)(live_url(), timeout), label)
    except (OSError, ValueError) as error:
        raise StationError(f"ASTA live service failed: {error}") from error


def _join(pieces: Sequence[Parsed]) -> Parsed:
    if not pieces:
        return Parsed(pd.DataFrame(columns=["station_id", "name", "lat", "lon"]),
                      pd.DataFrame(columns=["station_id", "label_utc", "start_utc", "value"]), 0)
    stations = pd.concat([p.stations for p in pieces]).drop_duplicates("station_id")
    values = pd.concat([p.values for p in pieces if not p.values.empty] or [pieces[0].values])
    values = values.drop_duplicates(["station_id", "start_utc"], keep="last").sort_values(["station_id", "start_utc"])
    return Parsed(stations.reset_index(drop=True), values.reset_index(drop=True), sum(p.anomalies for p in pieces))


def near(stations: pd.DataFrame, bounds: Tuple[float, float, float, float], margin_km: float = 15.0) -> pd.DataFrame:
    """Stations inside the bounds (lon/lat) widened by ``margin_km``: those that can serve the basin."""
    west, south, east, north = bounds
    dlat = margin_km / 111.2
    dlon = margin_km / (111.2 * math.cos(math.radians((south + north) / 2)))
    keep = (stations["lon"].between(west - dlon, east + dlon)) & (stations["lat"].between(south - dlat, north + dlat))
    return stations[keep].reset_index(drop=True)


def best_lag(station_hours: pd.Series, model_hours: pd.Series, lags: Sequence[int] = (-3, -2, -1, 0, 1, 2, 3)) -> dict:
    """Correlation of station rain with model rain when the station's labels are shifted by each lag (hours).

    Both series are hourly, indexed by UTC. ``station_hours`` is indexed by the LABEL instant.
    A best lag of -1 means the label is the END of the hour; 0 means its START.
    """
    out = {}
    for lag in lags:
        shifted = station_hours.copy()
        shifted.index = shifted.index + pd.Timedelta(hours=lag)
        both = pd.concat([shifted.rename("s"), model_hours.rename("m")], axis=1, sort=True).dropna()
        wet = both[(both["s"] > 0) | (both["m"] > 0.1)]
        out[lag] = {"r": float(np.corrcoef(both["s"], both["m"])[0, 1]) if len(both) > 2 and both["s"].std() > 0 and both["m"].std() > 0 else float("nan"),
                    "n": int(len(both)), "wet_hours": int(len(wet))}
    valid = {k: v for k, v in out.items() if not math.isnan(v["r"])}
    best = max(valid, key=lambda k: valid[k]["r"]) if valid else None
    return {"lags": out, "best": best, "convention": {-1: "end", 0: "start"}.get(best, "unclear")}
