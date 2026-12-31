"""Future input alignment follows source cadence without filling long outages."""

from uuid import uuid4

import pandas as pd
import pytest
from openremote_client import AssetDatapoint

from service_ml_forecast.ml.data_processing import align_forecast_data
from service_ml_forecast.models.feature_data_wrappers import AssetFeatureDatapoints, ForecastDataSet


def inputs(hours: list[int]) -> ForecastDataSet:
    origin = pd.Timestamp("2026-10-01")
    return ForecastDataSet(
        covariates=[
            AssetFeatureDatapoints(
                feature_name="weather",
                datapoints=[
                    AssetDatapoint(x=int((origin + pd.Timedelta(hours=h)).value // 1_000_000), y=10 + h) for h in hours
                ],
            )
        ]
    )


@pytest.mark.parametrize("last_source_hour", [3, 4])
def test_hourly_regressor_covers_quarter_hour_forecast(last_source_hour: int) -> None:
    future = pd.DataFrame({"timestamp": pd.date_range("2026-10-01", periods=16, freq="15min")})
    result = align_forecast_data(future, inputs(list(range(last_source_hour + 1))), "15min", uuid4())
    assert result["weather"].notna().all()
    assert list(result["timestamp"]) == list(future["timestamp"])
    assert result["weather"].iloc[1] == pytest.approx(10.25)


def test_coarse_regressor_does_not_hide_a_long_internal_outage() -> None:
    future = pd.DataFrame({"timestamp": pd.date_range("2026-10-01", periods=21, freq="15min")})
    with pytest.raises(ValueError, match="full forecast window"):
        align_forecast_data(future, inputs([0, 1, 4, 5]), "15min", uuid4())


def test_coarse_regressor_cannot_be_extended_by_an_entire_source_step() -> None:
    future = pd.DataFrame({"timestamp": pd.date_range("2026-10-01", periods=17, freq="15min")})
    with pytest.raises(ValueError, match="full forecast window"):
        align_forecast_data(future, inputs([0, 1, 2, 3]), "15min", uuid4())


@pytest.mark.parametrize("window", [(1, 2), (3, 4)])
def test_quarantined_regressor_bins_are_not_interpolated_or_held(window: tuple[int, int]) -> None:
    supplied = inputs([0, 1, 2, 3])
    origin = pd.Timestamp("2026-10-01").value // 1_000_000
    supplied.covariates[0].excluded_windows = [(origin + window[0] * 3_600_000, origin + window[1] * 3_600_000 - 1)]
    future = pd.DataFrame({"timestamp": pd.date_range("2026-10-01", periods=16, freq="15min")})
    with pytest.raises(ValueError, match="full forecast window"):
        align_forecast_data(future, supplied, "15min", uuid4())
