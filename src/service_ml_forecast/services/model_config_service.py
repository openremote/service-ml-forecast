# Copyright 2026, OpenRemote Inc.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import logging
from pathlib import Path
from uuid import UUID

from pydantic import TypeAdapter, ValidationError

from service_ml_forecast.common.exceptions import (
    ResourceAlreadyExistsError,
    ResourceNotFoundError,
    ResourceValidationError,
)
from service_ml_forecast.common.fs_util import FsUtil
from service_ml_forecast.common.model_lock import model_operation_lock
from service_ml_forecast.config import DIRS
from service_ml_forecast.ml.model_provider_factory import get_all_covariates
from service_ml_forecast.models.model_config import ModelConfig
from service_ml_forecast.services.model_storage_service import ModelStorageService
from service_ml_forecast.services.openremote_service import OpenRemoteService

logger = logging.getLogger(__name__)
MODEL_MUTATION_LOCK_TIMEOUT_SECONDS = 5


class ModelConfigService:
    """Manages the persistence of model configurations."""

    CONFIG_FILE_PREFIX = "config"
    CONFIG_FILE_EXTENSION = "json"

    def __init__(self, openremote_service: OpenRemoteService):
        self.openremote_service = openremote_service
        self.model_storage_service = ModelStorageService()

    def create(self, realm: str, config: ModelConfig) -> ModelConfig:
        """Create a new model config.

        Args:
            realm: The realm of the model config.
            config: The model config to create.

        Returns:
            The created model config.

        Raises:
            ResourceValidationError: Mismatching realm | invalid asset dependencies
            ResourceAlreadyExistsError: Config already exists
        """
        # Check if the config has a matching realm
        if config.realm != realm:
            raise ResourceValidationError(f"Cannot create config: {config.id} - realm does not match")

        path = self._get_config_file_path(config.id)

        if not self._has_valid_asset_dependencies(config):
            raise ResourceValidationError(
                f"Invalid model config: {config.id}! - some of the assets do not exist or are not in the correct realm"
            )
        self._ensure_single_enabled_target(config)

        try:
            FsUtil.create_file(path, config.model_dump_json())
        except FileExistsError as e:
            logger.error(f"Could not create config: {config.id} - already exists: {e}")
            raise ResourceAlreadyExistsError(f"Could not create config: {config.id} - already exists") from e

        return config

    def get_all(self, realm: str | None = None) -> list[ModelConfig]:
        """Get all model configs for a given realm.

        Args:
            realm: The realm of the model configs to get. If None, all configs will be returned.

        Returns:
            A list of all model configs for the given realm.
        """
        existing_config_files = FsUtil.get_files_in_dir(DIRS.ML_CONFIGS_DATA_DIR, self.CONFIG_FILE_EXTENSION)
        configs = []

        for file in existing_config_files:
            try:
                file_content = FsUtil.read_file(file)
                config = self._parse(file_content)
                configs.append(config)
            except ValidationError as e:
                logger.error(f"Invalid config file detected: {file}, skipping - details: {e}")
                continue

        # Filter the configs by realm
        filtered_configs = [config for config in configs if realm is None or config.realm == realm]

        # Sort the configs by enabled status
        return sorted(filtered_configs, key=lambda x: x.enabled, reverse=True)

    def get(self, realm: str, config_id: UUID) -> ModelConfig:
        """Get a model config by its ID and realm.

        Args:
            realm: The realm of the model config to get.
            config_id: The ID of the model config to get.

        Returns:
            The model config.

        Raises:
            ResourceNotFoundError: Config does not exist
        """
        path = self._get_config_file_path(config_id)

        try:
            file_content = FsUtil.read_file(path)
            config = self._parse(file_content)

            # Check if the config has a matching realm
            if not self._has_matching_realm(config, realm):
                raise ResourceValidationError(f"Cannot get config: {config_id} - realm does not match")
            return config
        except FileNotFoundError as e:
            logger.error(f"Cannot get config: {config_id} - does not exist: {e}")
            raise ResourceNotFoundError(f"Cannot get config: {config_id} - does not exist") from e

    def update(self, realm: str, config_id: UUID, updated_config: ModelConfig) -> ModelConfig:
        with model_operation_lock(config_id, "publish", wait_seconds=MODEL_MUTATION_LOCK_TIMEOUT_SECONDS):
            return self._update(realm, config_id, updated_config)

    def _update(self, realm: str, config_id: UUID, updated_config: ModelConfig) -> ModelConfig:
        """Update a model config.

        Args:
            realm: The realm of the model config to update.
            config_id: The ID of the model config to update.
            updated_config: The updated model config.

        Returns:
            The updated model config.

        Raises:
            ResourceValidationError: Mismatching realm | invalid asset dependencies
            ResourceNotFoundError: Config does not exist
        """
        existing_config = self.get(realm, config_id)
        if updated_config.id != config_id:
            raise ResourceValidationError("Cannot update config: ID does not match path")

        # Check if the updated config has a matching realm
        if not self._has_matching_realm(updated_config, realm):
            raise ResourceValidationError(f"Cannot update config: {config_id} - realm does not match")
        if not self._has_valid_asset_dependencies(updated_config):
            raise ResourceValidationError(
                f"Invalid model config: {config_id}! - some of the assets do not exist or are not in the correct realm"
            )
        self._ensure_single_enabled_target(updated_config)

        path = self._get_config_file_path(existing_config.id)
        FsUtil.update_file(path, updated_config.model_dump_json())
        if self.model_storage_service.fingerprint(existing_config) != self.model_storage_service.fingerprint(
            updated_config
        ):
            self.model_storage_service.mark_training_pending(updated_config)

        return updated_config

    def delete(self, realm: str, config_id: UUID) -> None:
        with model_operation_lock(config_id, "publish", wait_seconds=MODEL_MUTATION_LOCK_TIMEOUT_SECONDS):
            self._delete(realm, config_id)

    def _delete(self, realm: str, config_id: UUID) -> None:
        """Delete a model config.

        Args:
            realm: The realm of the model config to delete.
            config_id: The ID of the model config to delete.

        Raises:
            ResourceValidationError: Mismatching realm
            ResourceNotFoundError: Config does not exist
        """
        existing_config = self.get(realm, config_id)

        # Check if given realm matches the found config realm
        if existing_config.realm != realm:
            raise ResourceValidationError(f"Cannot delete config: {config_id} - realm does not match")

        # Delete the config file
        path = self._get_config_file_path(existing_config.id)
        FsUtil.delete_file(path)

        # Clean up any model files -- Handle not found errors gracefully
        try:
            self.model_storage_service.delete(config_id)
        except ResourceNotFoundError as e:
            logger.info(f"Config did not have a model file to delete: {config_id} - {e}")

    def _parse(self, json: str) -> ModelConfig:
        """Parse the provided model config JSON string into the concrete type."""

        model_adapter: TypeAdapter[ModelConfig] = TypeAdapter(ModelConfig)
        return model_adapter.validate_json(json)

    def _get_config_file_path(self, config_id: UUID) -> Path:
        return Path(f"{DIRS.ML_CONFIGS_DATA_DIR}/{self.CONFIG_FILE_PREFIX}-{config_id}.{self.CONFIG_FILE_EXTENSION}")

    def _has_matching_realm(self, config: ModelConfig, realm: str) -> bool:
        """Check whether the model config has a matching realm."""

        if config.realm != realm:
            return False

        return True

    def _has_valid_asset_dependencies(self, config: ModelConfig) -> bool:
        """Check the asset dependencies of the model config."""

        asset_ids_to_check: set[str] = set()

        asset_ids_to_check.add(config.target.asset_id)

        # Add all covariate asset IDs to check
        for covariate in get_all_covariates(config):
            asset_ids_to_check.add(covariate.asset_id)

        assets = self.openremote_service.get_assets_by_ids(config.realm, list(asset_ids_to_check))

        if len(assets) != len(asset_ids_to_check):
            logger.error(f"Invalid model config: {config.id} - some assets do not exist in the correct realm")
            return False

        return True

    def _ensure_single_enabled_target(self, config: ModelConfig) -> None:
        """Only one scheduled writer may own an asset attribute at a time."""
        if not config.enabled:
            return
        for existing in self.get_all(config.realm):
            if (
                existing.id != config.id
                and existing.enabled
                and existing.target.asset_id == config.target.asset_id
                and existing.target.attribute_name == config.target.attribute_name
            ):
                raise ResourceValidationError(
                    f"Cannot enable config {config.id}: target {config.target.asset_id}/"
                    f"{config.target.attribute_name} is already owned by enabled config {existing.id}"
                )
