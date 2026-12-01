"""Quick proof of the river model on CAMELS-LUX alone, before the twin's own rain is complete.

Tunes GR4J on the rain (``tp``, ERA5, the same source as the twin's past rain) and the Oudin
evaporation (``PET_Oudin``) given in each CAMELS-LUX daily file, against its measured flow
(``Q``), on November 2005 - October 2015, and scores it on November 2015 - October 2021. The
first year (from November 2004) only fills the model's stores. Nothing is written anywhere.

Run inside the worker:

    /venv/bin/python -m eddie_weather.check_camels /app/data/camels_lux/timeseries/daily

or for some gauges only: ``... daily 3 6``.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import List, Optional, Sequence

import numpy as np
import pandas as pd

from eddie_weather import alzette, hydro

FILE = "CAMELS_LUX_hydromet_timeseries__daily_ID_{:02d}.csv"
WARMUP_START, CALIBRATION, VALIDATION = "2004-11-01", ("2005-11-01", "2015-10-31"), ("2015-11-01", "2021-10-31")


def read_inputs(path: Path) -> pd.DataFrame:
    frame = pd.read_csv(path, parse_dates=["Date"], index_col="Date")
    out = frame[["Q", "tp", "PET_Oudin"]].apply(pd.to_numeric, errors="coerce")
    return out.loc[WARMUP_START:VALIDATION[1]]


def check_gauge(directory: Path, gauge_id: int, iterations: int = 1500) -> dict:
    gauge = alzette.BY_ID[gauge_id]
    data = read_inputs(directory / FILE.format(gauge_id))
    gaps = {c: int(data[c].isna().sum()) for c in ("tp", "PET_Oudin")}
    # The model cannot skip a day: a missing rain counts as dry, a missing evaporation as the
    # mean of that calendar day. The number of such days is reported.
    rain = data["tp"].fillna(0.0).to_numpy()
    pet = data["PET_Oudin"].fillna(data["PET_Oudin"].groupby(data.index.dayofyear).transform("mean")).to_numpy()
    observed = hydro.m3s_to_mm_per_day(data["Q"].to_numpy(dtype=float), gauge.area_km2)
    days = data.index
    cal = slice(days.get_loc(pd.Timestamp(CALIBRATION[0])), days.get_loc(pd.Timestamp(CALIBRATION[1])) + 1)
    val = slice(days.get_loc(pd.Timestamp(VALIDATION[0])), days.get_loc(pd.Timestamp(VALIDATION[1])) + 1)
    started = time.time()
    result = hydro.calibrate_gr4j(rain, pet, observed, cal, val, warmup_days=cal.start, iterations=iterations)
    flow = hydro.mm_per_day_to_m3s(hydro.gr4j(tuple(result.params.values()), rain, pet).flow, gauge.area_km2)
    july = slice(days.get_loc(pd.Timestamp("2021-07-12")), days.get_loc(pd.Timestamp("2021-07-20")) + 1)
    return {
        "gauge": f"{gauge_id} {gauge.name}",
        "kge_cal": result.calibration["kge"], "kge_val": result.validation["kge"],
        "nse_val": hydro.nse(flow[val], data["Q"].to_numpy()[val]),
        "bias_val": result.validation["beta"],
        "peak_2021_obs": float(np.nanmax(data["Q"].to_numpy()[july])),
        "peak_2021_sim": float(np.max(flow[july])),
        "params": result.params, "at_bound": result.at_bound,
        "missing_flow_days": int(data["Q"].isna().sum()), "filled_input_days": gaps,
        "seconds": round(time.time() - started),
    }


def main(argv: Optional[Sequence[str]] = None) -> List[dict]:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        raise SystemExit(__doc__)
    directory = Path(args[0])
    gauges = [int(a) for a in args[1:]] or [g.camels_id for g in alzette.GAUGES]
    rows = []
    print(f"{'gauge':<28}{'KGE 05-15':>10}{'KGE 15-21':>10}{'NSE 15-21':>10}{'bias':>7}"
          f"{'Jul21 obs':>11}{'Jul21 sim':>11}  x1/x2/x3/x4")
    for gauge_id in gauges:
        r = check_gauge(directory, gauge_id)
        rows.append(r)
        p = r["params"]
        print(f"{r['gauge']:<28}{r['kge_cal']:>10.2f}{r['kge_val']:>10.2f}{r['nse_val']:>10.2f}{r['bias_val']:>7.2f}"
              f"{r['peak_2021_obs']:>11.1f}{r['peak_2021_sim']:>11.1f}  "
              f"{p['x1']:.0f}/{p['x2']:.2f}/{p['x3']:.0f}/{p['x4']:.2f}"
              + (f"  at bound: {','.join(r['at_bound'])}" if r["at_bound"] else ""), flush=True)
    print("KGE: 1 is perfect; above 0.7 good, 0.5 acceptable for daily flow. bias: simulated / observed volume.")
    print("Jul21: highest daily flow (m3/s) between 12 and 20 July 2021.")
    return rows


if __name__ == "__main__":
    main()
