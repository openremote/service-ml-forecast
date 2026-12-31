"""Compare preserved training histories with the underlying forecasting libraries."""

from typing import Any

import numpy as np
import pandas as pd
import pytest
from lightgbm import LGBMRegressor
from openremote_client import AssetDatapoint
from prophet import Prophet
from xgboost import XGBRegressor

from service_ml_forecast.ml.data_processing import align_training_data
from service_ml_forecast.ml.model_provider_factory import ModelProviderFactory
from service_ml_forecast.models.feature_data_wrappers import AssetFeatureDatapoints, TrainingDataSet
from service_ml_forecast.models.model_config import ProphetModelConfig, TreeModelConfig
from tests.services.test_model_artifact_lifecycle import config

HOURS = 20 * 24
LAGS = 24
HORIZON = 6
GAP_HOURS = 4


def history(gap_days: int | None = None) -> tuple[TrainingDataSet, pd.DataFrame]:
    frame = pd.DataFrame({"timestamp": pd.date_range("2026-10-01", periods=HOURS, freq="1h")})
    position = np.arange(HOURS)
    frame["value"] = 60 + position * 0.02 + 12 * np.sin(position * np.pi / 12)
    if gap_days is not None:
        frame.loc[HOURS - gap_days * 24 : HOURS - gap_days * 24 + GAP_HOURS - 1, "value"] = np.nan
    valid = frame.dropna()
    points = [
        AssetDatapoint(x=int(stamp.value // 1_000_000), y=float(value))
        for stamp, value in zip(pd.DatetimeIndex(valid["timestamp"]), valid["value"].to_numpy(), strict=True)
    ]
    return TrainingDataSet(target=AssetFeatureDatapoints(feature_name="power", datapoints=points)), frame


def test_recent_gap_preserves_history_before_and_after_it() -> None:
    dataset, _ = history(2)
    result = align_training_data(dataset, "1h")
    assert len(result) == HOURS
    assert result["value"].isna().sum() == GAP_HOURS
    assert result["value"].notna().sum() == HOURS - GAP_HOURS


def test_hourly_observations_can_be_resampled_to_quarter_hours() -> None:
    dataset, _ = history()
    result = align_training_data(dataset, "15min")
    assert len(result) == (HOURS - 1) * 4 + 1
    assert result["value"].notna().all()


@pytest.mark.parametrize("gap_days", [None, 2, 4, 7, 14])
@pytest.mark.parametrize("model_type", ["xgboost", "lightgbm"])
def test_tree_forecast_matches_native_library_using_all_complete_segments(
    model_type: str, gap_days: int | None
) -> None:
    dataset, frame = history(gap_days)
    current = config(model_type)
    assert isinstance(current, TreeModelConfig)
    current.forecast_periods = HORIZON
    current.lags = LAGS
    current.n_estimators = 15
    provider = ModelProviderFactory.create_provider(current)
    model = provider.train_model(dataset)
    assert model is not None
    provider.save_model(model)
    actual = provider.generate_forecast()

    groups = frame["value"].isna().cumsum()
    windows = [
        np.lib.stride_tricks.sliding_window_view(part["value"].to_numpy(), LAGS + 1)
        for _, part in frame.dropna().groupby(groups)
        if len(part) > LAGS
    ]
    training = np.concatenate(windows)
    estimator_type = XGBRegressor if model_type == "xgboost" else LGBMRegressor
    options: dict[str, Any] = {"subsample_freq": 1} if model_type == "lightgbm" else {}
    reference = estimator_type(
        n_estimators=current.n_estimators,
        max_depth=current.max_depth,
        learning_rate=current.learning_rate,
        subsample=current.subsample,
        random_state=current.random_state,
        verbosity=0,
        **options,
    )
    reference.fit(training[:, :-1], training[:, -1])
    context = frame["value"].iloc[-LAGS:].tolist()
    expected = []
    for _ in range(HORIZON):
        value = float(reference.predict(np.array([context[-LAGS:]]))[0])
        expected.append(value)
        context.append(value)
    np.testing.assert_allclose([point.y for point in actual.datapoints], expected, rtol=1e-6, atol=1e-5)


@pytest.mark.parametrize("gap_days", [2, 7])
def test_prophet_keeps_observations_on_both_sides_of_gap(gap_days: int) -> None:
    dataset, frame = history(gap_days)
    current = config("prophet")
    assert isinstance(current, ProphetModelConfig)
    current.forecast_periods = HORIZON
    provider = ModelProviderFactory.create_provider(current)
    model = provider.train_model(dataset)
    assert model is not None
    provider.save_model(model)
    actual = provider.generate_forecast()
    reference = Prophet(
        weekly_seasonality=current.weekly_seasonality,
        yearly_seasonality=current.yearly_seasonality,
        daily_seasonality=current.daily_seasonality,
        seasonality_mode=current.seasonality_mode,
        changepoint_prior_scale=current.changepoint_prior_scale,
        changepoint_range=current.changepoint_range,
    )
    reference.fit(frame.dropna().rename(columns={"timestamp": "ds", "value": "y"}))
    future = pd.DataFrame({"ds": pd.date_range(frame["timestamp"].iloc[-1], periods=HORIZON + 1, freq="1h")[1:]})
    expected = reference.predict(future)["yhat"].to_numpy()
    assert len(model.model.history) == HOURS - GAP_HOURS
    np.testing.assert_allclose([point.y for point in actual.datapoints], expected, rtol=1e-6, atol=1e-5)
