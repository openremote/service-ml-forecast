"""Independent library fits verify asset and calendar feature wiring through Darts."""

from typing import Any

import numpy as np
import pandas as pd
import pytest
from lightgbm import LGBMRegressor
from openremote_client import AssetDatapoint
from prophet import Prophet
from xgboost import XGBRegressor

from service_ml_forecast.ml.model_provider_factory import ModelProviderFactory
from service_ml_forecast.models.feature_data_wrappers import AssetFeatureDatapoints, ForecastDataSet, TrainingDataSet
from service_ml_forecast.models.model_config import FutureAssetDatapointFeature, ProphetModelConfig, TreeModelConfig
from tests.services.test_model_artifact_lifecycle import config

HISTORY = 20 * 24
HORIZON = 6
LAGS = 24


def points(index: pd.DatetimeIndex, values: np.ndarray[Any, Any], name: str) -> AssetFeatureDatapoints:
    return AssetFeatureDatapoints(
        feature_name=name,
        datapoints=[
            AssetDatapoint(x=int(stamp.value // 1_000_000), y=float(value))
            for stamp, value in zip(index, values, strict=True)
        ],
    )


@pytest.mark.parametrize("model_type", ["prophet", "xgboost", "lightgbm"])
@pytest.mark.parametrize("features", ["asset", "calendar", "both"])
def test_asset_and_calendar_forecasts_match_native_libraries(model_type: str, features: str) -> None:
    index = pd.date_range("2026-10-15", periods=HISTORY + HORIZON, freq="1h")
    position = np.arange(len(index))
    temperature = 15 + np.sin(position / 17) * 8
    target = 50 + np.sin(position / 12) * 10 + temperature * 0.7 + position * 0.02
    external = pd.DataFrame(index=index)
    current = config(model_type)
    assert isinstance(current, ProphetModelConfig | TreeModelConfig)
    current.forecast_periods = HORIZON
    asset = FutureAssetDatapointFeature(asset_id="f" * 22, attribute_name="temperature")
    use_asset = features in {"asset", "both"}
    if use_asset:
        external[asset.get_feature_name()] = temperature
        if isinstance(current, ProphetModelConfig):
            current.regressors = [asset]
        else:
            current.future_covariates = [asset]
            current.lags_future_covariates = [0]
    if features in {"calendar", "both"}:
        current.calendar_timezone = "Europe/Amsterdam"
        local = index.tz_localize("UTC").tz_convert("Europe/Amsterdam")
        external["calendar_hour_sin"] = np.sin(local.hour * 2 * np.pi / 24)
        external["calendar_hour_cos"] = np.cos(local.hour * 2 * np.pi / 24)
        external["calendar_weekday_sin"] = np.sin(local.dayofweek * 2 * np.pi / 7)
        external["calendar_weekday_cos"] = np.cos(local.dayofweek * 2 * np.pi / 7)
    if isinstance(current, TreeModelConfig):
        current.lags = LAGS
        current.n_estimators = 20
    history = TrainingDataSet(
        target=points(index[:HISTORY], target[:HISTORY], "power"),
        covariates=[points(index[:HISTORY], temperature[:HISTORY], asset.get_feature_name())] if use_asset else None,
    )
    future = ForecastDataSet(
        covariates=[points(index[HISTORY:], temperature[HISTORY:], asset.get_feature_name())] if use_asset else []
    )
    provider = ModelProviderFactory.create_provider(current)
    model = provider.train_model(history)
    assert model is not None
    provider.save_model(model)
    actual = provider.generate_forecast(future)
    expected = (
        native_prophet(current, external, target)
        if isinstance(current, ProphetModelConfig)
        else native_tree(current, external, target, model_type)
    )
    np.testing.assert_allclose([point.y for point in actual.datapoints], expected, rtol=1e-6, atol=1e-5)
    assert [point.x for point in actual.datapoints] == [int(stamp.value // 1_000_000) for stamp in index[HISTORY:]]


def native_prophet(current: ProphetModelConfig, external: pd.DataFrame, target: np.ndarray[Any, Any]) -> list[float]:
    native = Prophet(
        yearly_seasonality=current.yearly_seasonality,
        weekly_seasonality=current.weekly_seasonality,
        daily_seasonality=current.daily_seasonality,
        seasonality_mode=current.seasonality_mode,
        changepoint_prior_scale=current.changepoint_prior_scale,
        changepoint_range=current.changepoint_range,
    )
    for column in external:
        native.add_regressor(column)
    training = external.iloc[:HISTORY].copy()
    training["ds"] = training.index
    training["y"] = target[:HISTORY]
    native.fit(training)
    prediction = external.iloc[HISTORY:].copy()
    prediction["ds"] = prediction.index
    return [float(value) for value in native.predict(prediction)["yhat"]]


def native_tree(
    current: TreeModelConfig, external: pd.DataFrame, target: np.ndarray[Any, Any], model_type: str
) -> list[float]:
    windows = np.lib.stride_tricks.sliding_window_view(target[:HISTORY], LAGS + 1)
    train_x = np.column_stack([windows[:, :-1], external.iloc[LAGS:HISTORY].to_numpy()])
    options: dict[str, Any] = {"subsample_freq": 1} if model_type == "lightgbm" else {}
    estimator = XGBRegressor if model_type == "xgboost" else LGBMRegressor
    reference = estimator(
        n_estimators=current.n_estimators,
        max_depth=current.max_depth,
        learning_rate=current.learning_rate,
        subsample=current.subsample,
        random_state=current.random_state,
        verbosity=0,
        **options,
    )
    reference.fit(train_x, windows[:, -1])
    context = [float(value) for value in target[:HISTORY]]
    expected = []
    for lead in range(HORIZON):
        row = np.r_[context[-LAGS:], external.iloc[HISTORY + lead].to_numpy()]
        value = float(reference.predict(row.reshape(1, -1))[0])
        expected.append(value)
        context.append(value)
    return expected
