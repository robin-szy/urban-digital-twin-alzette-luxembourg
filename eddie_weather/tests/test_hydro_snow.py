"""CemaNeige snow and GR4J with snow (2026-12-06)."""

import numpy as np
import pytest

from eddie_weather import hydro


def test_rain_or_snow_follows_the_temperature():
    share = hydro.solid_fraction([-5.0, -1.0, 1.0, 3.0, 10.0, np.nan])
    assert list(share) == [1.0, 1.0, 0.5, 0.0, 0.0, 0.0]


def test_warm_days_pass_the_rain_straight_through():
    rain = np.array([5.0, 0.0, 12.0, 3.0])
    run = hydro.cemaneige((0.25, 3.74), rain, np.full(4, 12.0), melt_threshold_mm=50.0)
    assert np.allclose(run.liquid, rain) and np.allclose(run.pack, 0.0) and np.allclose(run.melt, 0.0)


def test_snow_builds_up_in_the_cold_and_melts_when_it_warms():
    precip = np.array([10.0, 10.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
    temp = np.array([-4.0, -4.0, -2.0, 4.0, 6.0, 8.0, 8.0, 8.0])
    run = hydro.cemaneige((0.25, 3.74), precip, temp, melt_threshold_mm=20.0)
    assert run.pack[1] == pytest.approx(20.0) and run.liquid[:3].sum() == 0.0, "all snow, nothing reaches the soil"
    assert run.melt[3:].sum() > 0 and run.pack[-1] < run.pack[2], "it melts once it is warm"
    # Water balance: what fell = what left as rain or melt + what is still on the ground.
    assert precip.sum() == pytest.approx(run.liquid.sum() + run.pack[-1])


def test_the_pack_must_warm_up_before_it_melts():
    # After a long cold spell the pack's temperature lags: the first mild day barely melts it.
    temp = np.array([-10.0] * 10 + [2.0])
    precip = np.array([5.0] * 10 + [0.0])
    slow = hydro.cemaneige((0.9, 4.0), precip, temp, melt_threshold_mm=40.0)
    quick = hydro.cemaneige((0.0, 4.0), precip, temp, melt_threshold_mm=40.0)
    assert slow.melt[-1] == 0.0 and quick.melt[-1] > 0.0


def test_the_state_carries_over_between_runs():
    rng = np.random.default_rng(3)
    precip = rng.gamma(0.6, 5.0, 200)
    temp = 3.0 + 7.0 * np.sin(np.arange(200) / 30.0) + rng.normal(0, 2, 200)
    whole = hydro.cemaneige((0.3, 3.0), precip, temp, 30.0)
    first = hydro.cemaneige((0.3, 3.0), precip[:120], temp[:120], 30.0)
    second = hydro.cemaneige((0.3, 3.0), precip[120:], temp[120:], 30.0, hydro.SnowState.from_dict(first.state.to_dict()))
    assert np.allclose(np.concatenate([first.liquid, second.liquid]), whole.liquid)


def test_gr4j_with_snow_is_gr4j_when_it_never_freezes():
    rng = np.random.default_rng(1)
    rain = rng.gamma(0.5, 6.0, 400)
    pet = np.full(400, 1.5)
    params = (350.0, 0.0, 90.0, 1.7)
    plain = hydro.gr4j(params, rain, pet).flow
    snow = hydro.gr4j_snow(params + (0.25, 3.74), rain, np.full(400, 15.0), pet, 10.0).flow
    assert np.allclose(plain, snow)


def test_the_snow_parameters_are_found_again():
    # A synthetic catchment with cold winters: the calibration must get the flow back.
    rng = np.random.default_rng(7)
    days = 6 * 365
    doy = np.arange(days) % 365
    temp = 6.0 - 9.0 * np.cos(2 * np.pi * doy / 365.0) + rng.normal(0, 2.5, days)
    precip = rng.gamma(0.55, 5.5, days)
    pet = hydro.oudin_pet(temp, doy + 1, 49.65)
    truth = (420.0, -0.8, 110.0, 1.6, 0.4, 3.0)
    threshold = hydro.SNOW_THRESHOLD_SHARE * hydro.mean_yearly_snowfall(precip, temp)
    observed = hydro.gr4j_snow(truth, precip, temp, pet, threshold).flow
    result = hydro.calibrate_gr4j_snow(precip, temp, pet, observed, slice(365, 4 * 365), slice(4 * 365, days),
                                       warmup_days=365, iterations=300, restarts=1)
    assert result.calibration["kge"] > 0.97 and result.validation["kge"] > 0.95
    assert set(result.params) == set(hydro.SNOW_GR4J_NAMES) | {"melt_threshold_mm"}
    assert result.params["melt_threshold_mm"] == pytest.approx(threshold)
