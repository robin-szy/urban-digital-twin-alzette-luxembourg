"""Rating curves: river flow (m3/s) <-> water level at the gauges (Lagloire, 2026-12-07).

The river model gives flow; people, the flood services and the twin's water surface read a
water level. A rating curve links the two at a gauge. It is fitted here on the 15-minute pairs of
measured flow (CAMELS-LUX, LIST, CC BY 4.0) and measured level (the AGE readings the gauge
collector stores in ``water_level_history``), both on the UTC+1 clock, December 2017 to
October 2021 (the years both cover).

The curve has two parts, because one power law fitted mostly on ordinary days overshoots the
flow of a flood at a given level (it put the July 2021 peak at Pfaffenthal 79 cm too low when
used backwards; the two-part curve 6 cm):

    Q = a (h - h0)^b                              up to a break level hb
    Q = Q(hb) ((h - h0) / (hb - h0))^b2           above it (continuous at hb)

The twin uses it backwards (:func:`level_of_flow`), so the scores are level errors in cm.

Each gauge's level station: the AGE station at the same place, except Hunsdorf (gauge 4), a
LIST research station with no published level: the nearest AGE station, Steinsel, a few km
upstream, stands in for it and is marked approximate.

No ``eddie`` import and no database: plain pandas / numpy, tested on their own.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Optional

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class LevelStation:
    station_id: int      # Héichwaasser / AGE station id (water_level_history.station_id)
    name: str
    same_place: bool     # False: a nearby station stands in for the gauge


# CAMELS-LUX gauge id -> its level station.
STATIONS: Dict[int, LevelStation] = {
    1: LevelStation(35, "Livange", True),
    2: LevelStation(57, "Hesperange", True),
    3: LevelStation(33, "Pfaffenthal", True),
    4: LevelStation(41, "Steinsel", False),
    5: LevelStation(53, "Mersch", True),
    6: LevelStation(61, "Ettelbrück", True),
}

FIT_START, FIT_END = "2017-12-14", "2021-11-01"   # both series exist (CAMELS-LUX ends 2021-10-31)
FLOOD = ("2021-07-13", "2021-07-19")              # the July 2021 flood, the hardest check
SPIKE_CM = 30.0
MIN_PAIRS = 5000            # about 52 days of 15-minute pairs
MIN_ABOVE_BREAK = 100       # readings above the break level (25 hours), at least
# When the curve can be trusted for floods: its level error at the July 2021 peak, and the median
# error on the highest 1 % of flows (cm).
GOOD_PEAK_CM, GOOD_TOP_CM = 60.0, 10.0


def clean_levels(level_cm: pd.Series) -> pd.Series:
    """Drop impossible readings: zero or below, far above anything else (a 6,552 cm reading at
    Pfaffenthal on 2026-06-15), and one-step spikes that come straight back."""
    level = level_cm.dropna()
    level = level[level > 0]
    if level.empty:
        return level
    level = level[level < 3.0 * level.quantile(0.999)]
    d, nxt = level.diff(), level.diff(-1)
    spike = (d.abs() >= SPIKE_CM) & (nxt.abs() >= SPIKE_CM) & (np.sign(d) == np.sign(nxt))
    return level[~spike]


def flow_of_level(curve: dict, h_m) -> np.ndarray:
    """Flow (m3/s) at a level (m above the gauge zero)."""
    h = np.asarray(h_m, dtype=float)
    x = np.clip(h - curve["h0"], 1e-6, None)
    q = curve["a"] * x ** curve["b"]
    if curve.get("hb") is not None:
        xb = curve["hb"] - curve["h0"]
        q = np.where(h > curve["hb"], curve["a"] * xb ** curve["b"] * (x / xb) ** curve["b2"], q)
    return q


def level_of_flow(curve: dict, q_m3s) -> np.ndarray:
    """The curve backwards: level (m) for a flow (m3/s)."""
    q = np.clip(np.asarray(q_m3s, dtype=float), 1e-9, None)
    h = curve["h0"] + (q / curve["a"]) ** (1.0 / curve["b"])
    if curve.get("hb") is not None:
        xb = curve["hb"] - curve["h0"]
        qb = curve["a"] * xb ** curve["b"]
        h = np.where(q > qb, curve["h0"] + xb * (q / qb) ** (1.0 / curve["b2"]), h)
    return h


def fit_one(h: np.ndarray, q: np.ndarray) -> dict:
    """Q = a (h - h0)^b by least squares in logs, h0 searched below the lowest level."""
    logq = np.log(q)
    best = None
    for h0 in np.linspace(h.min() - 1.5, h.min() - 0.005, 300):
        x = np.log(h - h0)
        b, log_a = np.polyfit(x, logq, 1)
        sse = float(np.sum((logq - (log_a + b * x)) ** 2))
        if best is None or sse < best[0]:
            best = (sse, float(np.exp(log_a)), float(b), float(h0))
    return {"a": best[1], "b": best[2], "h0": best[3], "hb": None, "b2": None}


def fit_two(h: np.ndarray, q: np.ndarray, one: dict) -> Optional[dict]:
    """The one-part curve below a break level hb (searched), a second exponent b2 above it."""
    logq = np.log(q)
    order = np.sort(h)
    if len(order) <= MIN_ABOVE_BREAK:
        return None
    highest = order[-MIN_ABOVE_BREAK]   # floods are rare: leave enough readings above the break
    low = np.quantile(h, 0.80)
    if highest <= low:
        return None
    best = None
    for hb in np.unique(np.linspace(low, highest, 120)):
        above = h > hb
        if above.sum() < MIN_ABOVE_BREAK or (~above).sum() < MIN_ABOVE_BREAK:
            continue
        x = np.log(h[~above] - one["h0"])
        b, log_a = np.polyfit(x, logq[~above], 1)
        xb = hb - one["h0"]
        u = np.log((h[above] - one["h0"]) / xb)
        v = logq[above] - (log_a + b * np.log(xb))
        b2 = float(np.sum(u * v) / np.sum(u * u))
        sse = float(np.sum((logq[~above] - (log_a + b * x)) ** 2) + np.sum((v - b2 * u) ** 2))
        if best is None or sse < best[0]:
            best = (sse, {"a": float(np.exp(log_a)), "b": float(b), "h0": one["h0"], "hb": float(hb), "b2": b2})
    return best[1] if best else None


def pairs(level_cm: pd.Series, flow_m3s: pd.Series) -> pd.DataFrame:
    """15-minute pairs (h in m, q in m3/s) on the same clock, readings cleaned, flow > 0."""
    h = (clean_levels(level_cm) / 100.0).rename("h")
    q = flow_m3s.dropna()
    q = q[q > 0].rename("q")
    both = pd.concat([h, q], axis=1, join="inner").dropna()
    return both.loc[FIT_START:FIT_END]


def scores(curve: dict, both: pd.DataFrame) -> dict:
    """Level errors (cm) when the measured flow is turned into a level."""
    h, q = both["h"].to_numpy(), both["q"].to_numpy()
    err = (level_of_flow(curve, q) - h) * 100.0
    top = q >= np.quantile(q, 0.99)
    ratio = pd.Series(q / flow_of_level(curve, h), index=both.index)
    out = {"pairs": int(len(both)), "from": f"{both.index[0]:%Y-%m-%d}", "to": f"{both.index[-1]:%Y-%m-%d}",
           "level_error_median_abs_cm": round(float(np.median(np.abs(err))), 1),
           "level_error_top1pct_median_cm": round(float(np.median(err[top])), 1),
           "flow_ratio_by_year": {str(k): round(float(v), 3) for k, v in ratio.groupby(both.index.year).median().items()}}
    flood = both.loc[FLOOD[0]:FLOOD[1]]
    if not flood.empty:
        peak = flood["q"].idxmax()
        hp, qp = float(flood.at[peak, "h"]), float(flood.at[peak, "q"])
        out["july_2021_peak"] = {"time": f"{peak:%Y-%m-%d %H:%M}", "flow_m3s": round(qp, 1),
                                 "level_m": round(hp, 2),
                                 "curve_level_m": round(float(level_of_flow(curve, qp)), 2),
                                 "error_cm": round(100.0 * (float(level_of_flow(curve, qp)) - hp), 1)}
    return out


def trust(curve_scores: dict, same_place: bool) -> str:
    """How far the curve can be trusted: "good", "approximate" (another place, or weaker at the
    top) or "not for floods" (badly off at the July 2021 peak)."""
    peak = (curve_scores.get("july_2021_peak") or {}).get("error_cm")
    if peak is not None and abs(peak) > 2 * GOOD_PEAK_CM:
        return "not for floods"
    if not same_place or abs(curve_scores["level_error_top1pct_median_cm"]) > GOOD_TOP_CM \
            or (peak is not None and abs(peak) > GOOD_PEAK_CM):
        return "approximate"
    return "good"


def fit(level_cm: pd.Series, flow_m3s: pd.Series, same_place: bool = True) -> dict:
    """The rating curve of one gauge: ``{"curve": {...}, "kind", "scores", "one_part_scores", "trust"}``.

    ``level_cm`` and ``flow_m3s``: 15-minute series on the same clock (naive UTC+1 times).
    The two-part curve is kept when it is better on the highest flows, else the one-part one.
    """
    both = pairs(level_cm, flow_m3s)
    if len(both) < MIN_PAIRS:
        raise ValueError(f"only {len(both)} pairs of level and flow (at least {MIN_PAIRS} needed)")
    h, q = both["h"].to_numpy(), both["q"].to_numpy()
    one = fit_one(h, q)
    one_scores = scores(one, both)
    two = fit_two(h, q, one)
    if two is not None:
        two_scores = scores(two, both)
        if abs(two_scores["level_error_top1pct_median_cm"]) <= abs(one_scores["level_error_top1pct_median_cm"]):
            return {"curve": two, "kind": "two parts", "scores": two_scores, "one_part_scores": one_scores,
                    "trust": trust(two_scores, same_place)}
    return {"curve": one, "kind": "one part", "scores": one_scores, "one_part_scores": one_scores,
            "trust": trust(one_scores, same_place)}


def read_camels_15min(path) -> pd.Series:
    """The 15-minute flow (m3/s) of a CAMELS-LUX file, good readings only (Qflag 0), UTC+1 clock."""
    frame = pd.read_csv(path, usecols=["Date", "Q", "Qflag"])
    frame["Date"] = pd.to_datetime(frame["Date"])
    good = frame[(frame["Qflag"] == 0) & frame["Q"].notna()]
    return pd.Series(good["Q"].to_numpy(dtype=float), index=pd.DatetimeIndex(good["Date"]), name="q").sort_index()


def camels_15min_file(directory: str, gauge_id: int) -> str:
    import os  # pylint: disable=import-outside-toplevel

    name = f"CAMELS_LUX_hydromet_timeseries_15min_ID_{gauge_id:02d}.csv"
    for candidate in (os.path.join(directory, name), os.path.join(directory, "timeseries", "15min", name)):
        if os.path.isfile(candidate):
            return candidate
    raise FileNotFoundError(f"no {name} under {directory}")
