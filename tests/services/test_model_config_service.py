import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest
from pydantic import ValidationError

from service_ml_forecast.common.exceptions import ResourceNotFoundError, ResourceValidationError
from service_ml_forecast.common.model_lock import model_operation_lock
from service_ml_forecast.config import DIRS
from service_ml_forecast.models.model_config import (
    FutureAssetDatapointFeature,
    ProphetModelConfig,
    TargetAssetDatapointsFeature,
)
from service_ml_forecast.services import model_config_service as module
from service_ml_forecast.services.model_config_service import ModelConfigService
from tests.services.test_model_artifact_lifecycle import FakeModel


def test_save_config(config_service: ModelConfigService, prophet_basic_config: ProphetModelConfig) -> None:
    """Test saving a new model configuration.

    Verifies that:
    - The configuration is successfully saved
    - The saved configuration can be retrieved
    """
    assert config_service.create(prophet_basic_config.realm, prophet_basic_config)
    assert config_service.get(prophet_basic_config.realm, prophet_basic_config.id) is not None


def test_get_config(config_service: ModelConfigService, prophet_basic_config: ProphetModelConfig) -> None:
    """Test retrieving a specific model configuration by ID.

    Verifies that:
    - A saved configuration can be retrieved by its ID
    - The retrieved configuration matches the original
    """
    assert config_service.create(prophet_basic_config.realm, prophet_basic_config)
    config = config_service.get(prophet_basic_config.realm, prophet_basic_config.id)
    assert config is not None
    assert config.id == prophet_basic_config.id


def test_get_config_not_found(config_service: ModelConfigService) -> None:
    """Test behavior when retrieving a non-existent configuration.

    Verifies that:
    - Requesting a configuration with an unknown ID returns None
    - The system handles non-existent configurations gracefully
    """
    with pytest.raises(ResourceNotFoundError):
        config_service.get("master", uuid4())


def test_get_all_configs(config_service: ModelConfigService, prophet_basic_config: ProphetModelConfig) -> None:
    """Test retrieving all model configurations.

    Verifies that:
    - All saved configurations can be retrieved as a collection
    - The collection is non-empty when configurations exist
    """
    assert config_service.create(prophet_basic_config.realm, prophet_basic_config)
    configs = config_service.get_all()
    assert configs is not None
    assert len(configs) > 0


def test_get_all_configs_with_realm(
    config_service: ModelConfigService, prophet_basic_config: ProphetModelConfig
) -> None:
    """Test retrieving all model configurations with a specific realm.

    Verifies that:
    - All saved configurations for the specified realm can be retrieved
    - The collection is non-empty when configurations exist for the realm
    """
    prophet_basic_config.realm = "test"
    assert config_service.create(prophet_basic_config.realm, prophet_basic_config)
    configs = config_service.get_all(realm="test")
    assert configs is not None
    assert len(configs) > 0

    configs = config_service.get_all(realm="non-existent")
    assert configs is not None
    assert len(configs) == 0


@pytest.mark.parametrize("attribute_name", ["t", "kw"])
@pytest.mark.parametrize("dependency", ["target", "regressor"])
def test_load_legacy_config_with_short_attribute_name(
    config_service: ModelConfigService,
    prophet_basic_config: ProphetModelConfig,
    attribute_name: str,
    dependency: str,
) -> None:
    payload = prophet_basic_config.model_dump(mode="json")
    feature = {**payload["target"], "attribute_name": attribute_name}
    if dependency == "target":
        payload["target"] = feature
    else:
        payload["regressors"] = [feature]
    path = DIRS.ML_CONFIGS_DATA_DIR / f"config-{prophet_basic_config.id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    saved_bytes = json.dumps(payload).encode("utf-8")
    path.write_bytes(saved_bytes)

    configs = config_service.get_all(prophet_basic_config.realm)
    assert len(configs) == 1
    loaded = config_service.get(prophet_basic_config.realm, prophet_basic_config.id)
    assert configs[0] == loaded
    if dependency == "target":
        assert loaded.target.attribute_name == attribute_name
    else:
        assert isinstance(loaded, ProphetModelConfig)
        assert loaded.regressors is not None
        assert loaded.regressors[0].attribute_name == attribute_name
    assert path.read_bytes() == saved_bytes


@pytest.mark.parametrize("dependency", ["target", "regressor"])
def test_reject_empty_attribute_name(prophet_basic_config: ProphetModelConfig, dependency: str) -> None:
    feature_type = TargetAssetDatapointsFeature if dependency == "target" else FutureAssetDatapointFeature
    with pytest.raises(ValidationError, match="string_too_short"):
        feature_type(asset_id=prophet_basic_config.target.asset_id, attribute_name="")


def test_update_config(config_service: ModelConfigService, prophet_basic_config: ProphetModelConfig) -> None:
    """Test updating an existing model configuration.

    Verifies that:
    - An existing configuration can be updated with new values
    - The updated values are persisted and can be retrieved
    """
    assert config_service.create(prophet_basic_config.realm, prophet_basic_config) is not None

    prophet_basic_config.name = "Updated Config"
    assert config_service.update(prophet_basic_config.realm, prophet_basic_config.id, prophet_basic_config)

    config = config_service.get(prophet_basic_config.realm, prophet_basic_config.id)
    assert config is not None
    assert config.name == "Updated Config"


@pytest.mark.parametrize("dependency", ["target", "regressor"])
def test_update_config_rejects_assets_outside_its_realm(
    config_service: ModelConfigService,
    prophet_basic_config: ProphetModelConfig,
    monkeypatch: pytest.MonkeyPatch,
    dependency: str,
) -> None:
    config_service.create(prophet_basic_config.realm, prophet_basic_config)
    updated = prophet_basic_config.model_copy(deep=True)
    unavailable_asset_id = "44ORIhkDVAlT97dYGUD9n5"
    if dependency == "target":
        updated.target.asset_id = unavailable_asset_id
    else:
        updated.regressors = [
            FutureAssetDatapointFeature(
                asset_id=unavailable_asset_id,
                attribute_name="temperature",
                training_data_period=updated.target.training_data_period,
            )
        ]

    def available_assets(realm: str, asset_ids: list[str]) -> list[dict[str, str]]:
        return [{"id": asset_id, "realm": realm} for asset_id in asset_ids if asset_id != unavailable_asset_id]

    monkeypatch.setattr(config_service.openremote_service, "get_assets_by_ids", available_assets)

    with pytest.raises(ResourceValidationError, match="assets do not exist or are not in the correct realm"):
        config_service.update(updated.realm, updated.id, updated)

    assert config_service.get(prophet_basic_config.realm, prophet_basic_config.id) == prophet_basic_config


def test_delete_config(config_service: ModelConfigService, prophet_basic_config: ProphetModelConfig) -> None:
    """Test deleting a model configuration.

    Verifies that:
    - A configuration can be successfully deleted
    - The deleted configuration is no longer retrievable
    """
    assert config_service.create(prophet_basic_config.realm, prophet_basic_config) is not None

    config_service.delete(prophet_basic_config.realm, prophet_basic_config.id)

    with pytest.raises(ResourceNotFoundError):
        config_service.get(prophet_basic_config.realm, prophet_basic_config.id)


def test_only_one_enabled_writer_per_target(
    config_service: ModelConfigService, prophet_basic_config: ProphetModelConfig
) -> None:
    config_service.create(prophet_basic_config.realm, prophet_basic_config)
    second = prophet_basic_config.model_copy(update={"id": uuid4(), "name": "Second model", "enabled": False})
    config_service.create(second.realm, second)

    with pytest.raises(ResourceValidationError, match="already owned"):
        config_service.update(second.realm, second.id, second.model_copy(update={"enabled": True}))
    assert not config_service.get(second.realm, second.id).enabled

    with pytest.raises(ResourceValidationError, match="already owned"):
        config_service.create(
            second.realm,
            second.model_copy(update={"id": uuid4(), "enabled": True}),
        )

    config_service.update(
        prophet_basic_config.realm,
        prophet_basic_config.id,
        prophet_basic_config.model_copy(update={"enabled": False}),
    )
    config_service.update(second.realm, second.id, second.model_copy(update={"enabled": True}))
    assert config_service.get(second.realm, second.id).enabled


@pytest.mark.parametrize("operation", ["update", "delete"])
def test_config_mutations_wait_for_publication_before_touching_files(
    config_service: ModelConfigService, prophet_basic_config: ProphetModelConfig, operation: str
) -> None:
    original = prophet_basic_config
    config_service.create(original.realm, original)
    storage = config_service.model_storage_service
    storage.save(FakeModel(), original.id, original)
    changed = original.model_copy(update={"changepoint_prior_scale": 0.2})
    entered = Event()

    def mutate() -> None:
        entered.set()
        if operation == "update":
            config_service.update(original.realm, original.id, changed)
        else:
            config_service.delete(original.realm, original.id)

    with ThreadPoolExecutor(max_workers=1) as executor:
        with model_operation_lock(original.id, "publish"):
            future = executor.submit(mutate)
            assert entered.wait(1)
            with pytest.raises(TimeoutError):
                future.result(timeout=0.1)
            assert config_service.get(original.realm, original.id) == original
            assert storage.load(FakeModel, original.id, original).payload == b"trained model"
        future.result(timeout=2)
    if operation == "update":
        assert config_service.get(original.realm, original.id) == changed
        assert storage._pending_path(original.id).exists()
    else:
        with pytest.raises(ResourceNotFoundError):
            config_service.get(original.realm, original.id)
        assert not list(DIRS.ML_MODELS_DATA_DIR.glob(f"model-{original.id}*"))


@pytest.mark.parametrize("operation", ["update", "delete"])
def test_lock_timeout_preserves_configuration_and_artifact(
    config_service: ModelConfigService,
    prophet_basic_config: ProphetModelConfig,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    original = prophet_basic_config
    config_service.create(original.realm, original)
    storage = config_service.model_storage_service
    storage.save(FakeModel(), original.id, original)
    monkeypatch.setattr(module, "MODEL_MUTATION_LOCK_TIMEOUT_SECONDS", 0.02)

    def mutate() -> None:
        if operation == "update":
            config_service.update(
                original.realm, original.id, original.model_copy(update={"changepoint_prior_scale": 0.2})
            )
        else:
            config_service.delete(original.realm, original.id)

    with ThreadPoolExecutor(max_workers=1) as executor:
        with model_operation_lock(original.id, "publish"):
            with pytest.raises(ResourceValidationError, match="already in progress"):
                executor.submit(mutate).result(timeout=2)
        assert config_service.get(original.realm, original.id) == original
        assert storage.load(FakeModel, original.id, original).payload == b"trained model"
        assert not storage._pending_path(original.id).exists()
