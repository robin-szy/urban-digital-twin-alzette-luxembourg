"""Measure the ASTA stations' time convention on the twin's own data. Reads only, writes nothing.

The stations' values are labelled on local winter time (documented), but whether a value is
the rain of the hour before its label or after it is not documented. This compares each
station's hourly rain with the model rain of the sub-catchment around it (ERA5 and ICON,
already stored by the twin) when the labels are shifted by -3 to +3 hours. The shift with
the best correlation is the convention:

    -1 hour -> the label is the END of the hour   (WEATHER_ASTA_LABEL=end, the default)
     0      -> the label is the START of the hour (WEATHER_ASTA_LABEL=start)

Rain at a point and rain over an area are not the same thing, so the correlations are well
below 1; what matters is which shift is best, for most stations.

Run inside the worker:

    /venv/bin/python -m eddie_weather.check_timing            (the last 120 days)
    /venv/bin/python -m eddie_weather.check_timing 200
"""

from __future__ import annotations

import collections
import datetime as dt
import sys
from typing import Optional, Sequence

import pandas as pd
from shapely.geometry import Point

from eddie_weather import db, pipeline, stations


def run(conn, days: int = 120, fetch=None, now: Optional[pd.Timestamp] = None) -> dict:
    now = (now or pd.Timestamp.now(tz="UTC")).to_pydatetime()
    geometries = pipeline.place_geometries(conn)
    if not geometries:
        raise LookupError("no sub-catchments yet: run the setup first")
    parsed = stations.fetch_hourly(now - dt.timedelta(days=days), now, fetch=fetch, label="start")
    sites = stations.near(parsed.stations, pipeline._basin_bounds(geometries))  # pylint: disable=protected-access
    model = db.wide(db.read_values(conn, list(geometries), "rain", "hour",
                                   now - dt.timedelta(days=days + 1), now), list(geometries))
    per_station, pooled_s, pooled_m = [], [], []
    for site in sites.itertuples():
        point = Point(site.lon, site.lat)
        place = min(geometries, key=lambda pid: geometries[pid].distance(point))
        series = parsed.values[parsed.values["station_id"] == site.station_id].set_index("label_utc")["value"].dropna()
        if place not in model or series.empty:
            continue
        result = stations.best_lag(series, model[place].dropna())
        per_station.append({"station": site.name, "place": place, "best": result["best"],
                            "r_end": result["lags"][-1]["r"], "r_start": result["lags"][0]["r"],
                            "hours": result["lags"][0]["n"]})
        pooled_s.append(series.rename(site.station_id))
        pooled_m.append(model[place].rename(site.station_id))
    votes = collections.Counter(s["best"] for s in per_station if s["best"] is not None)
    pooled = None
    if pooled_s:
        # All stations together: each one against its own sub-catchment, same shift for all.
        lags = {}
        for lag in (-3, -2, -1, 0, 1, 2, 3):
            pairs = []
            for s_series, m_series in zip(pooled_s, pooled_m):
                shifted = s_series.copy()
                shifted.index = shifted.index + pd.Timedelta(hours=lag)
                pairs.append(pd.concat([shifted.rename("s"), m_series.rename("m")], axis=1, sort=True).dropna())
            both = pd.concat(pairs)
            lags[lag] = float(both["s"].corr(both["m"])) if len(both) > 2 else float("nan")
        pooled = max(lags, key=lambda k: (lags[k] if lags[k] == lags[k] else -2))
    convention = {-1: "end", 0: "start"}.get(pooled, "unclear")
    return {"days": days, "stations": per_station, "votes": dict(votes), "pooled_best_lag": pooled,
            "convention": convention, "anomalies": parsed.anomalies,
            "current_setting": stations.LABEL}


def _print(report: dict) -> None:
    print(f"ASTA stations against the model rain of their sub-catchment, last {report['days']} days")
    print(f"{'station':<24}{'sub-catchment':<18}{'hours':>7}{'r if end':>10}{'r if start':>12}{'best shift':>12}")
    for s in report["stations"]:
        print(f"{s['station']:<24}{s['place']:<18}{s['hours']:>7}{s['r_end']:>10.3f}{s['r_start']:>12.3f}{str(s['best']):>12}")
    print(f"Best shift per station (hours): {report['votes']}")
    print(f"All stations together: best shift {report['pooled_best_lag']} -> the label is the "
          f"{report['convention'].upper()} of the hour. Current setting: {report['current_setting']}.")
    print(f"Features whose two time fields disagreed (skipped): {report['anomalies']}")
    if report["convention"] in ("end", "start") and report["convention"] != report["current_setting"]:
        print(f"-> Set WEATHER_ASTA_LABEL={report['convention']} for the worker, then fetch the stations again.")


def main(argv: Optional[Sequence[str]] = None) -> dict:
    from eddie.digitaltwin import setup_environment  # pylint: disable=import-outside-toplevel

    args = list(sys.argv[1:] if argv is None else argv)
    days = int(args[0]) if args else 120
    with setup_environment.get_database().connect() as conn:
        report = run(conn, days)
    _print(report)
    return report


if __name__ == "__main__":
    main()
