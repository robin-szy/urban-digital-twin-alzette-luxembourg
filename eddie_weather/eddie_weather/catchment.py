"""Rain per sub-catchment: from a grid of weather points to one value per area.

The reanalysis (ERA5-Land 0.1 degree, ERA5 0.25) and the forecasts give values on a regular
grid. Each grid point stands for the cell around it, so the rain of an area is the mean of
the cells it covers, weighted by the share of the area inside each cell:

    rain(area) = sum over cells of  rain(cell) x overlap(cell, area) / area(area)

The weights are computed once per area and kept as a matrix (areas x points); a whole time
series is then one matrix product. Areas are measured in an equal-area projection
(sinusoidal, centred on the Alzette), so no projection library is needed.

The sub-catchments are the areas between consecutive gauges: the catchment of a gauge minus
the catchment of the gauge upstream. Times are UTC everywhere; the levels of detail (day,
month, season, year) are cut in local time, the way people read them.

Pure numpy, pandas and shapely: no database and no ``eddie`` import, so it is tested alone.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
import shapely
from shapely import ops
from shapely.geometry import MultiPolygon, Polygon, box, mapping, shape
from shapely.geometry.base import BaseGeometry

EARTH_RADIUS_M = 6371008.8
CENTRAL_LON = 6.1  # Alzette basin
LOCAL_TIME_ZONE = "Europe/Luxembourg"
ERA5_LAND_STEP_DEG = 0.1


# --- areas --------------------------------------------------------------------------------

def _sinusoidal(coords: np.ndarray) -> np.ndarray:
    phi = np.radians(coords[:, 1])
    x = EARTH_RADIUS_M * np.radians(coords[:, 0] - CENTRAL_LON) * np.cos(phi)
    y = EARTH_RADIUS_M * phi
    return np.column_stack([x, y])


def equal_area(geometry: BaseGeometry) -> BaseGeometry:
    """The geometry (longitude, latitude) in an equal-area projection, in metres."""
    return shapely.transform(geometry, _sinusoidal)


def area_km2(geometry: BaseGeometry) -> float:
    """Area of a longitude/latitude geometry in km2."""
    return equal_area(geometry).area / 1e6


def _clean(geometry: BaseGeometry) -> BaseGeometry:
    if not geometry.is_valid:
        geometry = geometry.buffer(0)
    return geometry


def sub_catchments(catchments: Mapping[str, BaseGeometry], upstream: Mapping[str, Sequence[str]],
                   min_area_km2: float = 0.5) -> Dict[str, BaseGeometry]:
    """The area between each gauge and the gauges directly upstream of it.

    ``catchments`` maps a gauge to its whole catchment (longitude, latitude). ``upstream``
    maps a gauge to the gauges directly upstream (an empty list for a headwater gauge).
    Slivers left by small differences between nested outlines (under ``min_area_km2``) are
    dropped from the result.
    """
    result = {}
    for gauge, whole in catchments.items():
        part = _clean(whole)
        for up in upstream.get(gauge, ()):
            part = part.difference(_clean(catchments[up]))
        part = _clean(part)
        if isinstance(part, MultiPolygon):
            kept = [p for p in part.geoms if area_km2(p) >= min_area_km2]
            part = MultiPolygon(kept) if len(kept) > 1 else (kept[0] if kept else Polygon())
        if part.is_empty:
            raise ValueError(f"the sub-catchment of {gauge} is empty: check the upstream gauges")
        result[gauge] = part
    return result


# --- grid and weights ---------------------------------------------------------------------

def grid_points(geometry: BaseGeometry, step_deg: float = ERA5_LAND_STEP_DEG) -> List[Tuple[float, float]]:
    """Centres (latitude, longitude) of the grid cells that touch ``geometry``.

    The cells are aligned on multiples of ``step_deg``, like the ERA5-Land grid, so asking
    the weather service for these exact points returns the grid values themselves.
    """
    minx, miny, maxx, maxy = geometry.bounds
    lons = np.arange(math.floor(minx / step_deg + 0.5), math.floor(maxx / step_deg + 0.5) + 1) * step_deg
    lats = np.arange(math.floor(miny / step_deg + 0.5), math.floor(maxy / step_deg + 0.5) + 1) * step_deg
    half = step_deg / 2.0
    points = []
    for lat in lats:
        for lon in lons:
            if box(lon - half, lat - half, lon + half, lat + half).intersects(geometry):
                points.append((round(float(lat), 6), round(float(lon), 6)))
    return points


def cell_weights(areas: Mapping[str, BaseGeometry], points: Sequence[Tuple[float, float]],
                 step_deg: float = ERA5_LAND_STEP_DEG) -> np.ndarray:
    """Matrix (areas x points): the share of each area that lies in each point's cell.

    Every row sums to 1 when the cells cover the area. A part of an area outside every cell
    (the grid was too small) is an error, because its rain would silently be lost.
    """
    half = step_deg / 2.0
    cells = [equal_area(box(lon - half, lat - half, lon + half, lat + half)) for lat, lon in points]
    weights = np.zeros((len(areas), len(points)))
    for row, (name, geometry) in enumerate(areas.items()):
        projected = equal_area(_clean(geometry))
        total = projected.area
        if total <= 0:
            raise ValueError(f"{name} has no area")
        for col, cell in enumerate(cells):
            if cell.intersects(projected):
                weights[row, col] = cell.intersection(projected).area / total
        covered = weights[row].sum()
        if covered < 0.999:
            raise ValueError(f"the grid covers only {covered:.1%} of {name}: add points around it")
        weights[row] /= covered
    return weights


@dataclass
class Places:
    """The areas the rain is given for, with their weights on a set of grid points."""

    names: List[str]
    area_km2: np.ndarray
    points: List[Tuple[float, float]]
    weights: np.ndarray  # names x points

    @classmethod
    def build(cls, areas: Mapping[str, BaseGeometry], step_deg: float = ERA5_LAND_STEP_DEG) -> "Places":
        merged = ops.unary_union([_clean(g) for g in areas.values()])
        points = grid_points(merged, step_deg)
        return cls(names=list(areas), area_km2=np.array([area_km2(g) for g in areas.values()]),
                   points=points, weights=cell_weights(areas, points, step_deg))

    def average(self, values_by_point) -> np.ndarray:
        """Values (time x points) to values (time x places).

        A missing value (NaN) at a point is replaced by the weighted mean of the other points
        of the same place at that time; a place with no value at all stays NaN.
        """
        values = np.asarray(values_by_point, dtype=float)
        single = values.ndim == 1
        values = np.atleast_2d(values)
        if values.shape[1] != len(self.points):
            raise ValueError(f"expected {len(self.points)} points, got {values.shape[1]}")
        present = ~np.isnan(values)
        filled = np.where(present, values, 0.0)
        sums = filled @ self.weights.T
        shares = present.astype(float) @ self.weights.T
        with np.errstate(invalid="ignore", divide="ignore"):
            result = np.where(shares > 1e-9, sums / shares, np.nan)
        return result[0] if single else result

    def combine(self, names: Sequence[str], values_by_place) -> np.ndarray:
        """Area-weighted mean of several places, e.g. all sub-catchments above a gauge."""
        index = [self.names.index(n) for n in names]
        values = np.atleast_2d(np.asarray(values_by_place, dtype=float))
        areas = self.area_km2[index]
        return values[:, index] @ areas / areas.sum()

    def to_geojson(self, geometries: Mapping[str, BaseGeometry], extra: Optional[Mapping[str, dict]] = None) -> dict:
        """The places as a GeoJSON feature collection (for the map)."""
        features = []
        for name, a in zip(self.names, self.area_km2):
            props = {"id": name, "area_km2": round(float(a), 2)}
            props.update((extra or {}).get(name, {}))
            features.append({"type": "Feature", "id": name, "properties": props,
                             "geometry": mapping(geometries[name])})
        return {"type": "FeatureCollection", "features": features}


# --- volumes ------------------------------------------------------------------------------

def rain_volume_m3(rain_mm, area_km2_value):
    """Water brought by ``rain_mm`` on ``area_km2_value``: 1 mm on 1 km2 is 1,000 m3."""
    return np.asarray(rain_mm, dtype=float) * np.asarray(area_km2_value, dtype=float) * 1000.0


# --- levels of detail ---------------------------------------------------------------------

LEVELS = ("15min", "hour", "day", "month", "season", "year")
_FREQ = {"15min": "15min", "hour": "h", "day": "D", "month": "MS", "year": "YS"}
_STEP_MINUTES = {"15min": 15, "hour": 60}


def _first_days(years, months, time_zone: str) -> pd.DatetimeIndex:
    """Local midnights of the first day of the given months (never ambiguous in Europe)."""
    naive = pd.to_datetime(pd.DataFrame({"year": np.asarray(years), "month": np.asarray(months), "day": 1}))
    return pd.DatetimeIndex(naive).tz_localize(time_zone)


def _season_start(local: pd.DatetimeIndex, time_zone: str) -> pd.DatetimeIndex:
    """First day (local midnight) of the meteorological season: Dec-Feb, Mar-May, ..."""
    month = np.asarray(local.month)
    year = np.asarray(local.year)
    start_month = np.where(month == 12, 12, np.where(month < 3, 12, (month // 3) * 3))
    start_year = np.where(month < 3, year - 1, year)
    return _first_days(start_year, start_month, time_zone)


def aggregate(series: pd.Series, level: str, how: str = "sum", step_minutes: Optional[int] = None,
              time_zone: str = LOCAL_TIME_ZONE) -> pd.DataFrame:
    """Values at fine times (UTC index) gathered to a level of detail.

    Returns one row per period with ``start`` (UTC), ``value``, ``count`` (values found) and
    ``complete`` (all expected values found). Days, months, seasons and years start at local
    midnight, so a day is 23 or 25 hours long when the clocks change. Periods are labelled
    by their start, as in the stored tables. ``how`` is ``sum`` (rain) or ``mean``
    (temperature, flow). Seasons are labelled by their first day: winter 2024 starts on
    1 December 2023.
    """
    if level not in LEVELS:
        raise ValueError(f"unknown level {level!r}: use one of {', '.join(LEVELS)}")
    if how not in ("sum", "mean", "max", "min"):
        raise ValueError("how must be sum, mean, max or min")
    if series.index.tz is None:
        raise ValueError("the times must carry a time zone (UTC)")
    series = series.sort_index()
    if step_minutes is None:
        step_minutes = _step_minutes(series.index)
    local = series.index.tz_convert(time_zone)
    if level in _STEP_MINUTES:
        # Luxembourg is a whole number of hours from UTC: cut in UTC, no ambiguous hour.
        keys = series.index.tz_convert("UTC").floor(_FREQ[level]).tz_convert(time_zone)
    elif level == "day":
        keys = local.tz_localize(None).normalize().tz_localize(time_zone)
    elif level == "month":
        keys = _first_days(local.year, local.month, time_zone)
    elif level == "year":
        keys = _first_days(local.year, np.ones(len(local), dtype=int), time_zone)
    else:
        keys = _season_start(local, time_zone)
    frame = pd.DataFrame({"key": keys, "value": series.to_numpy(dtype=float)})
    grouped = frame.groupby("key", sort=True)["value"]
    value = getattr(grouped, how)(min_count=1) if how == "sum" else getattr(grouped, how)()
    count = grouped.count()
    starts = value.index
    ends = [_period_end(s, level, time_zone) for s in starts]
    expected = np.array([(e - s).total_seconds() / 60.0 / step_minutes for s, e in zip(starts, ends)])
    out = pd.DataFrame({
        "start": starts.tz_convert("UTC"),
        "value": value.to_numpy(),
        "count": count.to_numpy(),
        "complete": count.to_numpy() >= np.round(expected),
    })
    return out.reset_index(drop=True)


def _period_end(start: pd.Timestamp, level: str, time_zone: str) -> pd.Timestamp:
    if level == "15min":
        return start + pd.Timedelta(minutes=15)
    if level == "hour":
        return start + pd.Timedelta(hours=1)
    naive = start.tz_localize(None)
    if level == "day":
        nxt = naive + pd.Timedelta(days=1)
    elif level == "month":
        nxt = naive + pd.offsets.MonthBegin(1)
    elif level == "season":
        nxt = naive + pd.offsets.MonthBegin(3)
    else:
        nxt = naive + pd.offsets.YearBegin(1)
    return nxt.tz_localize(time_zone)


def _step_minutes(index: pd.DatetimeIndex) -> int:
    """The usual time step of a series, in minutes (60 for a single value)."""
    if len(index) < 2:
        return 60
    gaps = np.diff(index.tz_convert("UTC").tz_localize(None).values).astype("timedelta64[s]").astype(float)
    return max(1, int(round(float(np.median(gaps)) / 60.0)))


def daily_for_model(series: pd.Series, how: str = "sum", utc_offset_hours: int = 1) -> pd.Series:
    """Daily values on a fixed clock (UTC+1, like CAMELS-LUX), for GR4J.

    The model needs days of equal length; the observed flow of CAMELS-LUX is given in
    UTC+1 all year, so the rain and evaporation fed to the model are cut the same way.
    Days with a missing hour are NaN.
    """
    shifted = series.copy()
    shifted.index = series.index.tz_convert("UTC").tz_localize(None) + pd.Timedelta(hours=utc_offset_hours)
    grouped = shifted.groupby(shifted.index.floor("D"))
    counts = grouped.count()
    values = grouped.sum(min_count=1) if how == "sum" else grouped.mean()
    step = _step_minutes(series.index)
    values[counts < round(1440 / step)] = np.nan
    values.index.name = "day"
    return values


def read_geojson(collection: dict, id_field: str) -> Dict[str, BaseGeometry]:
    """Geometries of a GeoJSON feature collection, keyed by a property."""
    return {str(f["properties"][id_field]): shape(f["geometry"]) for f in collection["features"]}


# --- measured rain per area: inverse-distance weighting of the stations (IDW) -------------

# Lagloire's IDW settings, validated by leave-one-out cross-validation on the ASTA stations
# (eddie_precip_interpolation, IDW_CONFIG): the same rules here, so the twin keeps one method.
IDW_POWER = 1.0
IDW_MAX_STATIONS = 5
IDW_RADIUS_KM = 15.0
IDW_MIN_STATIONS = 3
#: Identifies the method that produced the stored measured rain; a change makes the twin
#: recompute it from the stored station values.
MEASURED_METHOD = f"idw p={IDW_POWER:g} n<={IDW_MAX_STATIONS} r={IDW_RADIUS_KM:g}km min={IDW_MIN_STATIONS} grid=1km fixed"
#: An area gets a measured value for an hour only if this share of its points has a value.
STATION_MIN_COVERAGE = 0.9


# One fixed grid for the whole twin: the map of measured rain is drawn on its cells and the
# rain of an area is the mean of the cells inside it, so the map and the numbers always agree.
# The origin and the latitude of reference are fixed, so a cell keeps its place and its id.
GRID_SPACING_KM = 1.0
GRID_ORIGIN = (5.7, 49.4)  # lon, lat of the grid's south-west corner (west of the basin)
GRID_LAT_REF = 49.65  # the middle of the basin, for the width of a cell in longitude


def grid_steps(spacing_km: float = GRID_SPACING_KM) -> Tuple[float, float]:
    """Size of a cell in degrees: (longitude, latitude)."""
    dlat = spacing_km / 111.2
    return spacing_km / (111.2 * math.cos(math.radians(GRID_LAT_REF))), dlat


def basin_grid(areas: Mapping[str, BaseGeometry], spacing_km: float = GRID_SPACING_KM) -> pd.DataFrame:
    """The cells of the fixed grid whose centre lies in one of the areas.

    Columns: cell_id ("<column>_<row>"), place_id, lon, lat (centre), west, south, east, north.
    An area too small to hold a cell centre gets the cell of its representative point.
    """
    dlon, dlat = grid_steps(spacing_km)
    lon0, lat0 = GRID_ORIGIN
    rows, seen = [], set()

    def add(i: int, j: int, place: str) -> None:
        cell_id = f"{i}_{j}"
        if cell_id in seen:
            return
        seen.add(cell_id)
        west, south = lon0 + i * dlon, lat0 + j * dlat
        rows.append((cell_id, place, west + dlon / 2, south + dlat / 2, west, south, west + dlon, south + dlat))

    for place, geometry in areas.items():
        geometry = _clean(geometry)
        minx, miny, maxx, maxy = geometry.bounds
        cols = np.arange(math.floor((minx - lon0) / dlon), math.ceil((maxx - lon0) / dlon))
        lines = np.arange(math.floor((miny - lat0) / dlat), math.ceil((maxy - lat0) / dlat))
        before = len(rows)
        if len(cols) and len(lines):
            ii, jj = np.meshgrid(cols, lines)
            lon = lon0 + (ii.ravel() + 0.5) * dlon
            lat = lat0 + (jj.ravel() + 0.5) * dlat
            inside = shapely.contains_xy(geometry, lon, lat)
            for i, j in zip(ii.ravel()[inside], jj.ravel()[inside]):
                add(int(i), int(j), place)
        if len(rows) == before:
            centre = geometry.representative_point()
            add(math.floor((centre.x - lon0) / dlon), math.floor((centre.y - lat0) / dlat), place)
    return pd.DataFrame(rows, columns=["cell_id", "place_id", "lon", "lat", "west", "south", "east", "north"])


def _area_points(geometry: BaseGeometry, spacing_km: float = 1.0) -> np.ndarray:
    """Points (lon, lat) about ``spacing_km`` apart inside an area; at least its centre."""
    minx, miny, maxx, maxy = geometry.bounds
    dlat = spacing_km / 111.2
    dlon = spacing_km / (111.2 * math.cos(math.radians((miny + maxy) / 2)))
    lons = np.arange(minx + dlon / 2, maxx, dlon)
    lats = np.arange(miny + dlat / 2, maxy, dlat)
    if len(lons) and len(lats):
        grid_lon, grid_lat = np.meshgrid(lons, lats)
        inside = shapely.contains_xy(geometry, grid_lon.ravel(), grid_lat.ravel())
        points = np.column_stack([grid_lon.ravel()[inside], grid_lat.ravel()[inside]])
        if len(points):
            return points
    centre = geometry.representative_point()
    return np.array([[centre.x, centre.y]])


def _distance_km(points: np.ndarray, lon: np.ndarray, lat: np.ndarray) -> np.ndarray:
    """Great-circle distance (km) from each point to each station: points x stations."""
    p_lon, p_lat = np.radians(points[:, 0])[:, None], np.radians(points[:, 1])[:, None]
    s_lon, s_lat = np.radians(lon)[None, :], np.radians(lat)[None, :]
    h = np.sin((s_lat - p_lat) / 2) ** 2 + np.cos(p_lat) * np.cos(s_lat) * np.sin((s_lon - p_lon) / 2) ** 2
    return 2 * 6371.0088 * np.arcsin(np.sqrt(np.clip(h, 0.0, 1.0)))


def idw_point_weights(distances: np.ndarray, working: np.ndarray, power: float = IDW_POWER,
                      max_stations: int = IDW_MAX_STATIONS, radius_km: float = IDW_RADIUS_KM,
                      min_stations: int = IDW_MIN_STATIONS) -> np.ndarray:
    """IDW weights of each point on each station (points x stations); a row of zeros = no value.

    The rules of Lagloire's ``idw_grid``: only stations with a value, within ``radius_km``;
    the ``max_stations`` nearest; no value with fewer than ``min_stations``; a station at
    zero distance gives its own value; no silent widening of the radius.
    """
    d = np.where(working[None, :] & (distances <= radius_km), distances, np.inf)
    weights = np.zeros_like(d)
    if d.shape[1] == 0:
        return weights
    order = np.argsort(d, axis=1, kind="stable")[:, :max_stations]
    rows = np.arange(d.shape[0])[:, None]
    chosen = d[rows, order]
    usable = np.isfinite(chosen)
    enough = usable.sum(axis=1) >= min_stations
    with np.errstate(divide="ignore"):
        w = np.where(usable, 1.0 / np.power(np.where(usable, chosen, 1.0), power), 0.0)
    exact = usable & (chosen == 0)
    # A station on the point itself: its value, as in idw_grid (the first such station).
    on_station = np.flatnonzero(exact.any(axis=1))
    first_exact = np.argmax(exact, axis=1)
    w[on_station] = 0.0
    w[on_station, first_exact[on_station]] = 1.0
    w[~enough] = 0.0
    sums = w.sum(axis=1, keepdims=True)
    w = np.divide(w, sums, out=np.zeros_like(w), where=sums > 0)
    weights[rows, order] = w
    return weights


@dataclass
class StationAreas:
    """The rain of each area from the stations, by IDW on the cells of the fixed 1 km grid.

    Each cell gets the IDW value of the stations at its centre (``idw_point_weights``); the
    area's rain is the mean of its cells that have a value, so it is exactly the average of the
    rain map (:meth:`cell_values`) over the area. Its coverage is the share of its cells that
    have a value. IDW is linear in the station values, so for a given set of working stations
    the result is one weighted sum: those weights are computed once per set and reused.
    """

    names: List[str]
    station_ids: List[str]
    cells: pd.DataFrame  # basin_grid(): one row per cell, in the order of the distances
    distances: np.ndarray  # cells x stations, km

    @classmethod
    def build(cls, areas: Mapping[str, BaseGeometry], stations: pd.DataFrame,
              spacing_km: float = GRID_SPACING_KM) -> "StationAreas":
        cells = basin_grid(areas, spacing_km)
        lon = stations["lon"].to_numpy(dtype=float)
        lat = stations["lat"].to_numpy(dtype=float)
        distances = _distance_km(cells[["lon", "lat"]].to_numpy(dtype=float), lon, lat)
        return cls(names=list(areas), station_ids=list(stations["station_id"]), cells=cells, distances=distances)

    def _owners(self) -> np.ndarray:
        """Area index of each cell."""
        index = {name: a for a, name in enumerate(self.names)}
        return self.cells["place_id"].map(index).to_numpy()

    def cell_weights(self, working: np.ndarray) -> np.ndarray:
        """IDW weights of each cell on each station (cells x stations); a row of zeros = no value."""
        return idw_point_weights(self.distances, working)

    def weights(self, working: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
        """For a set of working stations (bool per station): weights (areas x stations) and coverage."""
        cell_w = self.cell_weights(working)
        has_value = cell_w.sum(axis=1) > 0
        owners = self._owners()
        w = np.zeros((len(self.names), len(self.station_ids)))
        coverage = np.zeros(len(self.names))
        for a in range(len(self.names)):
            mine = owners == a
            if not mine.any():
                continue
            coverage[a] = has_value[mine].mean()
            if has_value[mine].any():
                w[a] = cell_w[mine & has_value].mean(axis=0)
        return w, coverage

    def _patterns(self, values: pd.DataFrame):
        table = values.reindex(columns=self.station_ids)
        data = table.to_numpy(dtype=float)
        return table, data, ~np.isnan(data)

    def average(self, values: pd.DataFrame, min_coverage: float = STATION_MIN_COVERAGE) -> Tuple[pd.DataFrame, pd.DataFrame]:
        """Station values (times x station ids, NaN = missing) -> area rain and coverage (times x areas).

        An hour where an area's coverage is below ``min_coverage`` has no measured value (NaN).
        """
        table, data, working = self._patterns(values)
        rain = np.full((len(table), len(self.names)), np.nan)
        cover = np.zeros((len(table), len(self.names)))
        cache: Dict[bytes, Tuple[np.ndarray, np.ndarray]] = {}
        for i in range(len(table)):
            key = working[i].tobytes()
            if key not in cache:
                cache[key] = self.weights(working[i])
            w, coverage = cache[key]
            cover[i] = coverage
            filled = np.where(working[i], data[i], 0.0)
            ok = coverage >= min_coverage
            rain[i, ok] = (w @ filled)[ok]
        return (pd.DataFrame(rain, index=table.index, columns=self.names),
                pd.DataFrame(cover, index=table.index, columns=self.names))

    def cell_values(self, values: pd.DataFrame) -> Tuple[pd.DataFrame, pd.DataFrame]:
        """The rain map: station values (times x station ids) -> rain of each cell and the number
        of stations behind it (times x cell ids). A cell without value (fewer than 3 stations in
        reach) is NaN, with 0 stations."""
        table, data, working = self._patterns(values)
        ids = list(self.cells["cell_id"])
        rain = np.full((len(table), len(ids)), np.nan)
        used = np.zeros((len(table), len(ids)), dtype=int)
        cache: Dict[bytes, np.ndarray] = {}
        for i in range(len(table)):
            key = working[i].tobytes()
            if key not in cache:
                cache[key] = self.cell_weights(working[i])
            w = cache[key]
            has_value = w.sum(axis=1) > 0
            filled = np.where(working[i], data[i], 0.0)
            rain[i, has_value] = (w @ filled)[has_value]
            used[i] = (w > 0).sum(axis=1)
        return (pd.DataFrame(rain, index=table.index, columns=ids),
                pd.DataFrame(used, index=table.index, columns=ids))
