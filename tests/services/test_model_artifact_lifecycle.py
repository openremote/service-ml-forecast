"""Failure-path checks for model revision publication and forecast gating."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from service_ml_forecast.common.exceptions import ResourceNotFoundError, ResourceValidationError
from service_ml_forecast.config import DIRS
from service_ml_forecast.models.model_config import (
    LightGBMModelConfig,
    ModelConfig,
    ProphetModelConfig,
    TargetAssetDatapointsFeature,
    WEAModelConfig,
    XGBoostModelConfig,
)
from service_ml_forecast.services.model_storage_service import ModelStorageService


class FakeModel:
    training_series: None = None
    training_cutoff: str | None = None

    def __init__(self, payload: bytes = b"trained model") -> None:
        self.payload = payload

    def save(self, path: Path) -> None:
        path.write_bytes(self.payload)

    @classmethod
    def load(cls, path: Path) -> FakeModel:
        payload = path.read_bytes()
        if not payload:
            raise ValueError("Empty artifact")
        return cls(payload)


def config(model_type: str, model_id: UUID | None = None) -> ModelConfig:
    common = {
        "id": model_id or uuid4(),
        "realm": "gems",
        "name": "Lifecycle test",
        "enabled": True,
        "target": TargetAssetDatapointsFeature(
            asset_id="4naJ3T4B7l7K6XP41dQNdx", attribute_name="power", training_data_period="P1M"
        ),
        "forecast_interval": "P1D",
        "forecast_periods": 24,
        "forecast_frequency": "1h",
    }
    config_types: dict[
        str, type[ProphetModelConfig] | type[XGBoostModelConfig] | type[LightGBMModelConfig] | type[WEAModelConfig]
    ] = {
        "prophet": ProphetModelConfig,
        "xgboost": XGBoostModelConfig,
        "lightgbm": LightGBMModelConfig,
        "wea": WEAModelConfig,
    }
    return config_types[model_type].model_validate(common)


@pytest.fixture
def storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModelStorageService:
    monkeypatch.setattr(DIRS, "ML_MODELS_DATA_DIR", tmp_path)
    return ModelStorageService()


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("prophet", "xgboost"),
        ("prophet", "lightgbm"),
        ("xgboost", "prophet"),
        ("xgboost", "lightgbm"),
        ("lightgbm", "prophet"),
        ("lightgbm", "xgboost"),
    ],
)
def test_all_model_type_changes_reject_prior_artifact(storage: ModelStorageService, before: str, after: str) -> None:
    first = config(before)
    second = config(after, first.id)
    storage.save(FakeModel(), first.id, first)
    assert storage.get_ready_manifest(first)["model_type"] == before
    with pytest.raises(ResourceValidationError, match="does not match"):
        storage.get_ready_manifest(second)


def test_parameter_change_rejects_prior_artifact(storage: ModelStorageService) -> None:
    first = config("xgboost")
    assert isinstance(first, XGBoostModelConfig)
    storage.save(FakeModel(), first.id, first)
    changed = first.model_copy(update={"n_estimators": first.n_estimators + 1})
    with pytest.raises(ResourceValidationError, match="does not match"):
        storage.get_ready_manifest(changed)
    renamed = first.model_copy(update={"name": "Renamed", "forecast_interval": "PT12H"})
    assert storage.get_ready_manifest(renamed)["config_id"] == str(first.id)


def test_failed_retraining_and_restart_keep_compatible_model_available(storage: ModelStorageService) -> None:
    current = config("lightgbm")
    storage.save(FakeModel(), current.id, current)
    storage.mark_training_pending(current)
    assert storage.get_ready_manifest(current)["config_fingerprint"] == storage.fingerprint(current)
    restarted = ModelStorageService()
    assert restarted.load(FakeModel, current.id, current).payload == b"trained model"
    storage.save(FakeModel(b"new model"), current.id, current)
    assert restarted.load(FakeModel, current.id, current).payload == b"new model"


def test_interrupted_manifest_publication_keeps_compatible_prior_artifact_available(
    storage: ModelStorageService, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = config("prophet")
    storage.save(FakeModel(), current.id, current)
    storage.mark_training_pending(current)
    original = storage._atomic_json

    def interrupt(path: Path, payload: dict[str, object]) -> None:
        if path.name.endswith(".pending.json"):
            return original(path, payload)
        raise OSError("interrupted publication")

    monkeypatch.setattr(storage, "_atomic_json", interrupt)
    with pytest.raises(OSError, match="interrupted"):
        storage.save(FakeModel(b"new model"), current.id, current)
    assert storage.load(FakeModel, current.id, current).payload == b"trained model"


def test_pending_parameter_change_cannot_reuse_incompatible_artifact(storage: ModelStorageService) -> None:
    current = config("xgboost")
    storage.save(FakeModel(), current.id, current)
    changed = current.model_copy(update={"forecast_periods": current.forecast_periods + 1})
    storage.mark_training_pending(changed)
    with pytest.raises(ResourceValidationError):
        storage.get_ready_manifest(changed)


def test_missing_or_tampered_artifact_never_loads(storage: ModelStorageService) -> None:
    current = config("xgboost")
    with pytest.raises(ResourceNotFoundError, match="manifest"):
        storage.load(FakeModel, current.id, current)
    storage.save(FakeModel(), current.id, current)
    manifest = storage.get_ready_manifest(current)
    (DIRS.ML_MODELS_DATA_DIR / manifest["artifact"]).write_bytes(b"tampered")
    with pytest.raises(ResourceValidationError, match="checksum"):
        storage.load(FakeModel, current.id, current)


def test_training_retains_current_and_previous_revisions(storage: ModelStorageService) -> None:
    current = config("xgboost")
    unrelated = DIRS.ML_MODELS_DATA_DIR / "unrelated.pkl"
    unrelated.write_bytes(b"keep")
    retained_revisions = 2
    previous = None
    for revision in range(8):
        storage.save(FakeModel(str(revision).encode()), current.id, current)
        manifest = storage.get_ready_manifest(current)
        if previous is not None:
            assert manifest["previous_artifact"] == previous
        previous = manifest["artifact"]
    artifacts = list(DIRS.ML_MODELS_DATA_DIR.glob(f"model-{current.id}-*.pkl"))
    assert len(artifacts) == retained_revisions
    assert {path.read_bytes() for path in artifacts} == {b"6", b"7"}
    assert unrelated.read_bytes() == b"keep"


def test_pinned_revision_survives_retention_until_reader_finishes(storage: ModelStorageService) -> None:
    current = config("xgboost")
    storage.save(FakeModel(b"pinned"), current.id, current)
    retained_revisions = 2
    active_revisions = retained_revisions + 1
    with storage.pin_forecast(current):
        for revision in range(4):
            storage.save(FakeModel(str(revision).encode()), current.id, current)
        assert storage.load(FakeModel, current.id, current).payload == b"pinned"
        assert len(list(DIRS.ML_MODELS_DATA_DIR.glob(f"model-{current.id}-*.pkl"))) == active_revisions
    assert len(list(DIRS.ML_MODELS_DATA_DIR.glob(f"model-{current.id}-*.pkl"))) == retained_revisions


def test_forecast_audit_rotates_with_bounded_backups(
    storage: ModelStorageService, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = config("xgboost")
    storage.save(FakeModel(), current.id, current)
    manifest = storage.get_ready_manifest(current)
    audit_limit = 2048
    monkeypatch.setattr(ModelStorageService, "AUDIT_MAX_BYTES", audit_limit)
    for _ in range(30):
        storage.record_forecast(current, 1000, 2000, 2, manifest=manifest)
    files = list(DIRS.ML_MODELS_DATA_DIR.glob("forecast-audit.jsonl*"))
    assert len(files) == storage.AUDIT_BACKUP_COUNT + 1
    assert all(path.stat().st_size <= audit_limit for path in files)

    for path in files:
        for line in path.read_text().splitlines():
            assert json.loads(line)["config_id"] == str(current.id)


def test_concurrent_forecast_audit_entries_remain_complete(storage: ModelStorageService) -> None:
    current = config("xgboost")
    storage.save(FakeModel(), current.id, current)
    manifest = storage.get_ready_manifest(current)
    count = 40

    def record(index: int) -> None:
        storage.record_forecast(current, index, index + 1, 1, manifest=manifest)

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(record, range(count)))
    entries = [json.loads(line) for line in (DIRS.ML_MODELS_DATA_DIR / "forecast-audit.jsonl").read_text().splitlines()]
    assert {entry["first_timestamp_ms"] for entry in entries} == set(range(count))
    assert len(entries) == count
