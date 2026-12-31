"""Quarantined source identities remain unsafe after the storage UTC migration."""

from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from service_ml_forecast.config import ENV, HistoryExclusion
from service_ml_forecast.services.openremote_service import OpenRemoteService


class MockClientService(OpenRemoteService):
    client: Mock


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> MockClientService:
    monkeypatch.setattr(ENV, "ML_OR_DATAPOINT_TIMEZONE", "UTC")
    monkeypatch.setattr(
        ENV,
        "ML_OR_HISTORY_EXCLUSIONS",
        [
            HistoryExclusion(
                asset_id="measured",
                attribute_name="power",
                first_ms=1000,
                last_ms=2000,
                reason="Original source-hour identity unavailable",
            )
        ],
    )
    result = MockClientService(Mock())
    result.client.assets.get_historical_datapoints.return_value = []
    return result


@pytest.mark.parametrize(("first", "last"), [(1000, 1000), (2000, 2000), (0, 1000), (2000, 3000), (0, 3000)])
def test_overlap_skips_only_excluded_source_range(service: MockClientService, first: int, last: int) -> None:
    assert service._get_historical_datapoints("measured", "power", first, last) == []
    for call in service.client.assets.get_historical_datapoints.call_args_list:
        requested_first, requested_last = call.args[2:]
        exclusion = ENV.ML_OR_HISTORY_EXCLUSIONS[0]
        assert requested_last < exclusion.first_ms or requested_first > exclusion.last_ms


@pytest.mark.parametrize(
    ("asset", "attr", "first", "last"),
    [
        ("fixture", "power", 1000, 2000),
        ("measured", "wind", 1000, 2000),
        ("measured", "power", 0, 999),
        ("measured", "power", 2001, 3000),
    ],
)
def test_other_assets_attributes_and_disjoint_windows_remain_usable(
    service: MockClientService, asset: str, attr: str, first: int, last: int
) -> None:
    assert service._get_historical_datapoints(asset, attr, first, last) == []


@pytest.mark.parametrize("change", [{"last_ms": 999}, {"first_ms": -1}, {"reason": ""}, {"extra": True}])
def test_invalid_exclusion_configuration_fails_validation(change: dict[str, object]) -> None:
    data = {
        "asset_id": "measured",
        "attribute_name": "power",
        "first_ms": 1000,
        "last_ms": 2000,
        "reason": "quarantined",
    }
    with pytest.raises(ValidationError):
        HistoryExclusion.model_validate(data | change)


@pytest.mark.parametrize("frequency", ["1h", "15min"])
def test_explicit_exclusion_is_not_interpolated_during_training(frequency: str) -> None:
    import pandas as pd
    from openremote_client import AssetDatapoint

    from service_ml_forecast.ml.data_processing import align_training_data
    from service_ml_forecast.models.feature_data_wrappers import AssetFeatureDatapoints, TrainingDataSet

    index = pd.date_range("2026-10-01", periods=12, freq="1h")
    first = index[4].value // 1_000_000
    last = index[6].value // 1_000_000 - 1
    target = AssetFeatureDatapoints(
        feature_name="power",
        excluded_windows=[(first, last)],
        datapoints=[
            AssetDatapoint(x=t.value // 1_000_000, y=10 + i)
            for i, t in enumerate(index)
            if not first <= t.value // 1_000_000 <= last
        ],
    )
    result = align_training_data(TrainingDataSet(target=target), frequency)
    excluded = result["timestamp"].between(pd.Timestamp(first, unit="ms"), pd.Timestamp(last, unit="ms"))
    assert excluded.any()
    assert result.loc[excluded, "value"].isna().all()
    observed = result["timestamp"].isin([t for t in index if not first <= t.value // 1_000_000 <= last])
    assert result.loc[observed, "value"].notna().all()
    assert result.loc[result["timestamp"] < pd.Timestamp(first, unit="ms"), "value"].notna().any()
    assert result.loc[result["timestamp"] > pd.Timestamp(last, unit="ms"), "value"].notna().any()
