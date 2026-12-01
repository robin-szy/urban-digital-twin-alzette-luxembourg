"""Stand-ins shared by the tests: nested catchments and a fake Open-Meteo service."""

import urllib.parse

import numpy as np
import pandas as pd
import datetime as dt
from shapely.geometry import box

from eddie_weather import alzette

TODAY = dt.date(2026, 11, 20)


def nested_catchments():
    """Six nested boxes, west to east, each gauge's catchment containing the one upstream."""
    return {g.camels_id: box(5.95, 49.45, 6.05 + 0.08 * i, 49.75) for i, g in enumerate(alzette.GAUGES)}


def rain_at(times: pd.DatetimeIndex, lat: float, lon: float) -> np.ndarray:
    """Deterministic showers: the same hour and place always get the same rain, whatever the request."""
    hours = (times.tz_convert("UTC").tz_localize(None) - pd.Timestamp("2000-01-01")) // pd.Timedelta(hours=1)
    hours = np.asarray(hours, dtype=np.int64)
    wet = ((hours * 2654435761) % 1000) < 120
    place = 1.0 + 0.1 * ((round(lat * 20) + 3 * round(lon * 20)) % 7)
    return np.where(wet, 0.4 + (hours % 7) * 0.3, 0.0) * place


def temperature_at(times):
    doy = np.asarray(times.dayofyear)
    return 9.0 - 7.0 * np.cos(2 * np.pi * (doy - 15) / 365.0)


SOIL_LAYERS = {"soil_moisture_0_to_7cm": 0.30, "soil_moisture_7_to_28cm": 0.28, "soil_moisture_28_to_100cm": 0.26}


def soil_at(times, layer: str) -> np.ndarray:
    """Volumetric water (m3/m3) of a layer: its base value, wetter in winter."""
    doy = np.asarray(times.dayofyear)
    return SOIL_LAYERS[layer] + 0.04 * np.cos(2 * np.pi * (doy - 15) / 365.0)


def soil_mm_at(times) -> np.ndarray:
    """What the twin should store: the water of the top metre, in mm."""
    return sum(np.round(soil_at(times, layer), 3) * t * 1000.0
               for layer, t in (("soil_moisture_0_to_7cm", 0.07), ("soil_moisture_7_to_28cm", 0.21),
                                ("soil_moisture_28_to_100cm", 0.72)))


class FakeOpenMeteo:
    """Answers archive and forecast requests like the service: lists of locations, GMT times."""

    def __init__(self, now=pd.Timestamp("2026-11-20 10:00", tz="UTC"), forecast_bias=1.0):
        self.calls = []
        self.now = now
        self.forecast_bias = forecast_bias

    def __call__(self, url, timeout):
        self.calls.append(url)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(url).query).items()}
        lats = [float(v) for v in q["latitude"].split(",")]
        lons = [float(v) for v in q["longitude"].split(",")]
        no_rain = q.get("models") == "era5_land"  # Open-Meteo's ERA5-Land has no precipitation
        answer = []
        if "archive" in url:
            times = pd.date_range(q["start_date"], pd.Timestamp(q["end_date"]) + pd.Timedelta(hours=23), freq="h", tz="UTC")
            blocks = {"hourly": (times, 1.0)}
        else:
            day = self.now.floor("D")
            first = day - pd.Timedelta(days=int(q["past_days"]))
            last = day + pd.Timedelta(days=int(q["forecast_days"]))
            blocks = {"hourly": (pd.date_range(first, last, freq="h", tz="UTC", inclusive="left"), self.forecast_bias),
                      "minutely_15": (pd.date_range(first, last, freq="15min", tz="UTC", inclusive="left"),
                                      self.forecast_bias / 4.0)}
        for i in range(len(lats)):
            location = {}
            for block, (times, scale) in blocks.items():
                # The service labels a sum by the END of its interval.
                step = pd.Timedelta(hours=1) if block == "hourly" else pd.Timedelta(minutes=15)
                location[block] = {
                    "time": [t.strftime("%Y-%m-%dT%H:%M") for t in times],
                    "precipitation": [None] * len(times) if no_rain
                    else list(np.round(rain_at(times - step, lats[i], lons[i]) * scale, 3)),
                    "temperature_2m": list(np.round(temperature_at(times), 2)),
                }
                if "archive" in url:  # only the reanalysis is asked for soil moisture
                    for layer in SOIL_LAYERS:
                        location[block][layer] = list(np.round(soil_at(times, layer), 3))
            answer.append(location)
        return answer if len(answer) > 1 else answer[0]


# --- a stand-in for the ASTA station services ------------------------------------------------

# Twenty stations over and around the nested boxes (4 rows x 5 columns, 11-13 km apart, like
# the ASTA network) and one far away: (id, name, lon, lat).
FAKE_STATIONS = [(f"AGM_{4 * c + r + 1:03d}", f"Station {c}{r}", 5.90 + 0.15 * c, 49.40 + 0.12 * r)
                 for c in range(5) for r in range(4)] + [("AGM_099", "Far", 7.40, 49.60)]
NETWORK = FAKE_STATIONS[:20]


def station_rain(label_utc: pd.Timestamp, station, label: str = "end") -> float:
    """Rain the fake station reports for the hour ending (default) or starting at its label."""
    start = label_utc - pd.Timedelta(hours=1) if label == "end" else label_utc
    return round(float(rain_at(pd.DatetimeIndex([start]), station[3], station[2])[0]) * 1.5, 2)


def asta_feature(station, label_utc, value):
    sid, name, lon, lat = station
    clock = (label_utc + pd.Timedelta(hours=1)).tz_localize(None)  # local winter time, UTC+1
    return {"type": "Feature", "geometry": {"type": "Point", "coordinates": [lon, lat]},
            "properties": {"datetime": clock.strftime("%Y-%m-%dT%H:%M:%SZ"), "day": clock.strftime("%Y-%m-%d"),
                           "time": clock.strftime("%H:%M:%S") + "+01:00", "name_descr": name,
                           "featureofinterest_xlink_href": "http://catalog.example/dataset/x/" + sid,
                           "sum_nn050": value}}


class FakeAsta:
    """Answers the hourly service (CQL datetime window, station clock) and the live one (last 6 hours)."""

    def __init__(self, now=pd.Timestamp("2026-11-20 10:00", tz="UTC"), missing=(), label="end"):
        self.now, self.calls, self.missing = now, [], set(missing)  # missing: station ids that send nothing
        self.label = label

    def __call__(self, url, timeout):
        self.calls.append(url)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(url).query).items()}
        if "CQL_FILTER" in q:
            parts = q["CQL_FILTER"].split()
            after = pd.Timestamp(parts[2].rstrip("Z")).tz_localize("UTC") - pd.Timedelta(hours=1)
            before = pd.Timestamp(parts[6].rstrip("Z")).tz_localize("UTC") - pd.Timedelta(hours=1)
            labels = pd.date_range(after + pd.Timedelta(hours=1), before - pd.Timedelta(hours=1), freq="h")
            labels = labels[labels <= self.now.floor("h")]
        else:
            labels = pd.date_range(self.now.floor("h") - pd.Timedelta(hours=5), self.now.floor("h"), freq="h")
        features = []
        for station in FAKE_STATIONS:
            for label in labels:
                value = None if station[0] in self.missing else station_rain(label, station, self.label)
                features.append(asta_feature(station, label, value))
        return {"type": "FeatureCollection", "features": features}
