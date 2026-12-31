"""Forecast horizons remain usable when observations or saved models are late."""

import math
from typing import cast

import pandas as pd
import pytest
from openremote_client import AssetDatapoint

from service_ml_forecast.common.time_util import TimeUtil
from service_ml_forecast.ml.model_provider_factory import ModelProviderFactory
from service_ml_forecast.models.feature_data_wrappers import AssetFeatureDatapoints, ForecastDataSet, TrainingDataSet
from service_ml_forecast.models.model_config import ModelConfig
from service_ml_forecast.services.model_scheduler import _validate_forecast_before_write
from service_ml_forecast.services.model_storage_service import ModelStorageService
from tests.services.test_model_artifact_lifecycle import config


@pytest.mark.parametrize("model_type", ["prophet", "xgboost", "lightgbm", "wea"])
@pytest.mark.parametrize(
    ("frequency", "late_steps", "sample_offset"), [("1h", 1, 0), ("1h", 6, 0), ("15min", 5, 0), ("1h", 0, 55)]
)
def test_saved_model_predicts_requested_future_window(
    model_type: str, frequency: str, late_steps: int, sample_offset: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = config(model_type)
    fields = current.model_dump()
    fields.update(forecast_frequency=frequency, forecast_periods=12)
    if model_type in {"xgboost", "lightgbm"}:
        fields.update(lags=12, n_estimators=8)
    if model_type == "wea":
        fields.update(past_period="P1D")
    current = cast(ModelConfig, type(current).model_validate(fields))
    times = pd.date_range("2026-10-01", periods=8 * 24 * 4, freq=frequency) + pd.Timedelta(minutes=sample_offset)
    step = pd.Timedelta(frequency)
    now = times[-1] + late_steps * step + pd.Timedelta(minutes=5 if sample_offset else 1)
    monkeypatch.setattr(TimeUtil, "get_timestamp_ms", lambda: now.value // 1_000_000)
    dataset = TrainingDataSet(
        target=AssetFeatureDatapoints(
            feature_name="power",
            datapoints=[
                AssetDatapoint(x=int(stamp.value // 1_000_000), y=40 + 5 * math.sin(i / 12))
                for i, stamp in enumerate(times)
            ],
        )
    )
    provider = ModelProviderFactory.create_provider(current)
    model = provider.train_model(dataset)
    assert model is not None
    provider.save_model(model)
    first = now.floor(frequency) + step
    request = ForecastDataSet(covariates=[], forecast_start_timestamp=int(first.value // 1_000_000))
    restarted = ModelProviderFactory.create_provider(current)
    result = restarted.generate_forecast(request)
    expected = pd.date_range(first, periods=current.forecast_periods, freq=frequency)
    assert [point.x for point in result.datapoints] == [int(stamp.value // 1_000_000) for stamp in expected]
    assert all(point.y is not None and math.isfinite(point.y) for point in result.datapoints)
    cutoff = ModelStorageService().get_ready_manifest(current)["training_cutoff"]
    _validate_forecast_before_write(current, result, cutoff)
