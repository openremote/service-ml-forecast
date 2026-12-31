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

import datetime
import logging
import math
import threading
import time
from http import HTTPStatus
from typing import Any

import httpx
import pandas as pd
from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED, JobExecutionEvent
from apscheduler.executors.pool import ProcessPoolExecutor, ThreadPoolExecutor
from apscheduler.jobstores.base import JobLookupError
from apscheduler.jobstores.memory import MemoryJobStore
from apscheduler.schedulers.background import BackgroundScheduler

from service_ml_forecast.common.exceptions import ResourceNotFoundError, ResourceValidationError
from service_ml_forecast.common.model_lock import model_operation_lock
from service_ml_forecast.common.singleton import Singleton
from service_ml_forecast.common.time_util import TimeUtil
from service_ml_forecast.ml.model_provider_factory import ModelProviderFactory, get_all_covariates
from service_ml_forecast.models.feature_data_wrappers import ForecastDataSet, ForecastResult
from service_ml_forecast.models.model_config import ModelConfig
from service_ml_forecast.models.model_type import ModelTypeEnum
from service_ml_forecast.services.model_config_service import ModelConfigService
from service_ml_forecast.services.model_storage_service import ModelStorageService
from service_ml_forecast.services.openremote_service import OpenRemoteService

logger = logging.getLogger(__name__)

CONFIG_WATCHER_JOB_ID = "model:config-watcher"
TRAINING_JOB_ID_PREFIX = "model:training"
FORECAST_JOB_ID_PREFIX = "model:forecast"
FORECAST_RETRY_JOB_ID_PREFIX = "model:forecast-retry"
FORECAST_RECOVERY_DELAY_SECONDS = 30
MAX_FORECAST_RECOVERY_ATTEMPTS = 3

CONFIG_POLLING_INTERVAL = 30  # Poll configs for changes every 30 seconds


class ModelScheduler(Singleton):
    """Manages the scheduling of model training and forecasting jobs."""

    def __init__(self, openremote_service: OpenRemoteService) -> None:
        self.config_storage = ModelConfigService(openremote_service)
        self.openremote_service = openremote_service

        executors = {
            "process_pool": ProcessPoolExecutor(max_workers=1),  # For CPU-intensive training tasks
            "thread_pool": ThreadPoolExecutor(max_workers=1),  # For I/O-bound refresh tasks
        }
        jobstores = {"default": MemoryJobStore()}

        self.scheduler = BackgroundScheduler(
            jobstores=jobstores,
            executors=executors,
            daemon=True,  # Ensure any threads/processes are properly exited when the main process exits
            coalesce=True,
            max_instances=1,
            job_defaults={"misfire_grace_time": None},  # Allows jobs to run even if their execution is delayed
            logger=logger,
        )
        self._forecast_recovery_attempts: dict[str, int] = {}
        self._initial_forecasts: dict[str, datetime.datetime] = {}
        self._scheduling_lock = threading.RLock()
        self._stopping = False
        self.scheduler.add_listener(self._on_forecast_job_event, EVENT_JOB_ERROR | EVENT_JOB_EXECUTED)
        self.scheduler.add_listener(self._on_training_job_event, EVENT_JOB_ERROR | EVENT_JOB_EXECUTED)

    @staticmethod
    def _model_is_ready(config: ModelConfig) -> bool:
        try:
            ModelStorageService().get_ready_manifest(config)
        except (ResourceNotFoundError, ResourceValidationError, OSError):
            return False
        return True

    def _on_training_job_event(self, event: JobExecutionEvent) -> None:
        if not event.job_id.startswith(TRAINING_JOB_ID_PREFIX + ":"):
            return
        with self._scheduling_lock:
            if not self._stopping:
                self._handle_training_job_event(event)

    def _handle_training_job_event(self, event: JobExecutionEvent) -> None:
        initial_run = self._initial_forecasts.get(event.job_id)
        if initial_run is None:
            return
        job = self.scheduler.get_job(event.job_id)
        if job is None or not job.args or not job.args[0].enabled:
            return
        if event.scheduled_run_time != initial_run:
            next_run = datetime.datetime.now(datetime.UTC)
            self._initial_forecasts[event.job_id] = next_run
            self.scheduler.modify_job(event.job_id, next_run_time=next_run)
            return
        self._initial_forecasts.pop(event.job_id, None)
        if event.exception is not None:
            return
        config = job.args[0]
        if not self._model_is_ready(config):
            logger.warning("Training did not produce a ready model for %s; retaining its regular schedule", config.id)
            return
        forecast_job_id = f"{FORECAST_JOB_ID_PREFIX}:{config.id}"
        if self.scheduler.get_job(forecast_job_id) is not None:
            self.scheduler.modify_job(forecast_job_id, next_run_time=datetime.datetime.now(datetime.UTC))

    def _on_forecast_job_event(self, event: JobExecutionEvent) -> None:
        with self._scheduling_lock:
            if not self._stopping:
                self._handle_forecast_job_event(event)

    def _handle_forecast_job_event(self, event: JobExecutionEvent) -> None:
        primary_id = event.job_id
        if primary_id.startswith(FORECAST_RETRY_JOB_ID_PREFIX + ":"):
            config_id = primary_id.removeprefix(FORECAST_RETRY_JOB_ID_PREFIX + ":").split(":", 1)[0]
            primary_id = f"{FORECAST_JOB_ID_PREFIX}:{config_id}"
        if not primary_id.startswith(FORECAST_JOB_ID_PREFIX + ":"):
            return
        if event.exception is None:
            if event.retval is True:
                self._forecast_recovery_attempts.pop(primary_id, None)
                self._remove_forecast_retry(primary_id, exclude=event.job_id)
            return
        error = event.exception
        transient = isinstance(error, ConnectionError | TimeoutError | httpx.TransportError) or (
            isinstance(error, httpx.HTTPStatusError)
            and (
                error.response.status_code == HTTPStatus.TOO_MANY_REQUESTS
                or error.response.status_code >= HTTPStatus.INTERNAL_SERVER_ERROR
            )
        )
        if not transient:
            return
        job = self.scheduler.get_job(primary_id)
        if job is None or not job.args or not job.args[0].enabled:
            return
        attempts = self._forecast_recovery_attempts.get(primary_id, 0)
        if attempts >= MAX_FORECAST_RECOVERY_ATTEMPTS:
            logger.warning("Quick recovery exhausted for %s; retaining its regular schedule", primary_id)
            return
        self._remove_forecast_retry(primary_id, exclude=event.job_id)
        self._forecast_recovery_attempts[primary_id] = attempts + 1
        retry_at = datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=FORECAST_RECOVERY_DELAY_SECONDS)
        self.scheduler.add_job(
            job.func,
            trigger="date",
            run_date=retry_at,
            args=job.args,
            kwargs=job.kwargs,
            executor=job.executor,
            id=primary_id.replace(FORECAST_JOB_ID_PREFIX + ":", FORECAST_RETRY_JOB_ID_PREFIX + ":", 1)
            + f":{attempts + 1}",
            replace_existing=True,
            misfire_grace_time=None,
        )
        logger.info("Retrying %s after a transient dependency failure (attempt %s)", primary_id, attempts + 1)

    def _remove_forecast_retry(self, primary_id: str, *, exclude: str = "") -> None:
        prefix = primary_id.replace(FORECAST_JOB_ID_PREFIX + ":", FORECAST_RETRY_JOB_ID_PREFIX + ":", 1)
        for attempt in range(1, MAX_FORECAST_RECOVERY_ATTEMPTS + 1):
            retry_id = f"{prefix}:{attempt}"
            if retry_id == exclude:
                continue
            try:
                self.scheduler.remove_job(retry_id)
            except JobLookupError:
                pass

    def start(self) -> None:
        """Start the scheduler for model training and forecasting.

        Does not start the scheduler if it is already running.
        """
        if self.scheduler.running:
            logger.warning("Scheduler for Model Training already running")
            return

        with self._scheduling_lock:
            self._stopping = False
        self.scheduler.start()
        self._poll_configs()

        self.scheduler.add_job(
            self._poll_configs,
            trigger="interval",
            seconds=CONFIG_POLLING_INTERVAL,
            id=CONFIG_WATCHER_JOB_ID,
            name=CONFIG_WATCHER_JOB_ID,
            executor="thread_pool",
        )

    def stop(self) -> None:
        """Stop the scheduler, does not interrupt any running jobs."""

        with self._scheduling_lock:
            self._stopping = True
        if self.scheduler.running:
            self.scheduler.shutdown()

    def _add_training_job(self, config: ModelConfig) -> None:
        """Add a training job for the given model config."""

        job_id = f"{TRAINING_JOB_ID_PREFIX}:{config.id}"
        seconds = TimeUtil.parse_iso_duration(config.forecast_interval)

        if not self._is_job_scheduling_needed(job_id, config):
            return

        existing_job = self.scheduler.get_job(job_id)
        material_change = existing_job is None or (
            ModelStorageService.fingerprint(existing_job.args[0]) != ModelStorageService.fingerprint(config)
        )
        initial_run = (
            {"next_run_time": datetime.datetime.now(datetime.UTC)}
            if (material_change and not self._model_is_ready(config))
            else {}
        )
        if initial_run:
            self._initial_forecasts[job_id] = initial_run["next_run_time"]
        elif job_id in self._initial_forecasts:
            initial_run = {"next_run_time": self._initial_forecasts[job_id]}
        self.scheduler.add_job(
            _model_training_job,
            trigger="interval",
            args=[config, self.openremote_service],
            seconds=seconds,
            id=job_id,
            name=job_id,
            executor="process_pool",
            replace_existing=True,
            **initial_run,
        )
        logger.info("Scheduled training %s every %s seconds", config.id, seconds)

    def _add_forecast_job(self, config: ModelConfig) -> None:
        """Add a forecast job for the given model config."""

        job_id = f"{FORECAST_JOB_ID_PREFIX}:{config.id}"
        seconds = TimeUtil.parse_iso_duration(config.forecast_interval)

        if not self._is_job_scheduling_needed(job_id, config):
            return

        self._remove_forecast_retry(job_id)
        self._forecast_recovery_attempts.pop(job_id, None)
        initial_run = {"next_run_time": datetime.datetime.now(datetime.UTC)} if self._model_is_ready(config) else {}
        if initial_run:
            self._initial_forecasts.pop(f"{TRAINING_JOB_ID_PREFIX}:{config.id}", None)
        self.scheduler.add_job(
            _model_forecast_job,
            trigger="interval",
            args=[config, self.openremote_service],
            seconds=seconds,
            id=job_id,
            name=job_id,
            executor="process_pool",
            replace_existing=True,
            **initial_run,
        )
        logger.info("Scheduled forecasts %s every %s seconds", config.id, seconds)

    def _poll_configs(self) -> None:
        """Poll for configurations and schedule the jobs based on the new configs"""

        with self._scheduling_lock:
            if self._stopping:
                return
            configs = self.config_storage.get_all()
            self._cleanup_stale_jobs(configs)

            # Queue training and forecast jobs for enabled configs
            for config in configs:
                if config.enabled:
                    self._add_training_job(config)
                    self._add_forecast_job(config)

    def _cleanup_stale_jobs(self, configs: list[ModelConfig]) -> None:
        """Remove jobs for configs that are no longer present in the config storage"""

        # training and forecast jobs for the given configs that are enabled
        training_jobs = [f"{TRAINING_JOB_ID_PREFIX}:{config.id}" for config in configs if config.enabled]
        forecast_jobs = [f"{FORECAST_JOB_ID_PREFIX}:{config.id}" for config in configs if config.enabled]

        retry_jobs = [
            f"{FORECAST_RETRY_JOB_ID_PREFIX}:{config.id}:{attempt}"
            for config in configs
            if config.enabled
            for attempt in range(1, MAX_FORECAST_RECOVERY_ATTEMPTS + 1)
        ]
        expected_jobs = training_jobs + forecast_jobs + retry_jobs + [CONFIG_WATCHER_JOB_ID]

        for job in self.scheduler.get_jobs():
            if job.id not in expected_jobs:
                self.scheduler.remove_job(job.id)
        self._initial_forecasts = {key: value for key, value in self._initial_forecasts.items() if key in training_jobs}
        if hasattr(self, "_forecast_recovery_attempts"):
            self._forecast_recovery_attempts = {
                key: value for key, value in self._forecast_recovery_attempts.items() if key in forecast_jobs
            }

    def _is_job_scheduling_needed(self, job_id: str, config: ModelConfig) -> bool:
        """Compares the given config with the config of an existing job.

        Returns True if the job is not scheduled or if the config has changed.
        """
        existing_job = self.scheduler.get_job(job_id)

        # If the job is not scheduled, then scheduling is needed
        if existing_job is None or existing_job.args is None:
            return True

        # Reschedule if the config has changed
        job_config: ModelConfig = existing_job.args[0]
        return job_config != config


def _model_training_job(config: ModelConfig, data_service: OpenRemoteService) -> None:
    with model_operation_lock(config.id, "training"):
        _run_model_training_job(config, data_service)


def _run_model_training_job(config: ModelConfig, data_service: OpenRemoteService) -> None:
    """Model training job. Constructs the model provider, retrieves the training feature set,
    trains the model, and saves the model.

    Args:
        config: The model configuration
        data_service: The data service
    """
    start_time = time.perf_counter()
    current = ModelConfigService(data_service).get(config.realm, config.id)
    storage = ModelStorageService()
    if not current.enabled or storage.fingerprint(current) != storage.fingerprint(config):
        raise ResourceValidationError(f"Training job has a stale config: {config.id}")
    storage.mark_training_pending(config)
    provider = ModelProviderFactory.create_provider(config)

    training_dataset = data_service.get_training_dataset(config)

    if training_dataset is None:
        logger.error(
            f"Cannot train model {config.id} - no training dataset found. "
            f"Asset ID: {config.target.asset_id}, Attribute: {config.target.attribute_name}, "
        )
        return

    # Train the model
    model = provider.train_model(training_dataset)

    if model is None:
        logger.error(
            f"Model training failed for {config.id} - no model returned. "
            f"Type: {config.type}, Training Interval: {config.forecast_interval}"
        )
        return

    # Save the model
    current = ModelConfigService(data_service).get(config.realm, config.id)
    if not current.enabled or storage.fingerprint(current) != storage.fingerprint(config):
        raise ResourceValidationError(f"Config changed during training: {config.id}")
    provider.save_model(model)

    # Log the first and last datapoint datetimes of the target attribute
    target_first_datapoint_datetime = datetime.datetime.fromtimestamp(training_dataset.target.datapoints[0].x / 1000)
    target_last_datapoint_datetime = datetime.datetime.fromtimestamp(training_dataset.target.datapoints[-1].x / 1000)

    end_time = time.perf_counter()
    logger.info(
        f"Training job for {config.id} completed - duration: {end_time - start_time}s, "
        f"Type: {config.type}, Training Interval: {config.forecast_interval}, "
        f"Target first datapoint datetime: {target_first_datapoint_datetime}, "
        f"Target last datapoint datetime: {target_last_datapoint_datetime}"
    )


def _model_forecast_job(config: ModelConfig, data_service: OpenRemoteService) -> bool:
    with model_operation_lock(config.id, "forecast"):
        with ModelStorageService().pin_forecast(config) as manifest:
            return _run_model_forecast_job(config, data_service, manifest)


def _run_model_forecast_job(
    config: ModelConfig, data_service: OpenRemoteService, generating_manifest: dict[str, Any]
) -> bool:
    """Model forecast job. Constructs the model provider, retrieves the forecast dataset,
    generates the forecast, and writes the forecasted datapoints to OpenRemote.

    Args:
        config: The model configuration
        data_service: The data service
    """
    start_time = time.perf_counter()
    current = ModelConfigService(data_service).get(config.realm, config.id)
    storage = ModelStorageService()
    if not current.enabled or storage.fingerprint(current) != storage.fingerprint(config):
        raise ResourceValidationError(f"Forecast job has a stale or disabled config: {config.id}")
    storage.get_ready_manifest(config)
    provider = ModelProviderFactory.create_provider(config)

    # Retrieve the forecast dataset
    forecast_dataset = data_service.get_forecast_dataset(config)

    all_covariates = get_all_covariates(config)
    if len(all_covariates) > 0 and forecast_dataset is None:
        logger.error(
            f"Cannot forecast model {config.id} - config has covariates but no forecast dataset. "
            f"Asset ID: {config.target.asset_id}, Attribute: {config.target.attribute_name}, "
            f"Covariates: {', '.join(r.attribute_name for r in all_covariates)}"
        )
        return False

    if forecast_dataset is None:
        forecast_dataset = ForecastDataSet(covariates=[])
    frequency = pd.tseries.frequencies.to_offset(config.forecast_frequency)
    first_future = pd.Timestamp(TimeUtil.get_timestamp_ms(), unit="ms").floor(config.forecast_frequency) + frequency
    forecast_dataset.forecast_start_timestamp = int(first_future.value // 1_000_000)

    # Generate the forecast
    forecast = provider.generate_forecast(forecast_dataset)

    # A config may have changed while prediction was running. Never publish
    # results from an old job after a model switch or parameter update.
    current = ModelConfigService(data_service).get(config.realm, config.id)
    if not current.enabled or storage.fingerprint(current) != storage.fingerprint(config):
        raise ResourceValidationError(f"Config changed during forecast: {config.id}")
    manifest = storage.get_ready_manifest(config)
    if manifest["revision"] != generating_manifest["revision"]:
        raise ResourceValidationError(f"Model revision changed during forecast: {config.id}")
    _validate_forecast_before_write(config, forecast, manifest.get("training_cutoff"))

    # Write the forecasted datapoints
    if not data_service.write_predicted_datapoints(
        config,
        forecast.datapoints,
    ):
        logger.error(
            f"Failed to write forecasted datapoints for {config.id}. "
            f"Asset ID: {config.target.asset_id}, Attribute: {config.target.attribute_name}, "
            f"Forecast Size: {len(forecast.datapoints)}, "
        )
        return False

    storage.record_forecast(
        config,
        forecast.datapoints[0].x,
        forecast.datapoints[-1].x,
        len(forecast.datapoints),
        manifest=generating_manifest,
    )

    end_time = time.perf_counter()

    # Log the first and last datapoint datetimes of the forecast
    first_datapoint_datetime = datetime.datetime.fromtimestamp(forecast.datapoints[0].x / 1000)
    last_datapoint_datetime = datetime.datetime.fromtimestamp(forecast.datapoints[-1].x / 1000)

    logger.info(
        f"Forecasting job for {config.id} completed - duration: {end_time - start_time}s, "
        f"Wrote {len(forecast.datapoints)} datapoints, "
        f"First datapoint datetime: {first_datapoint_datetime}, Last datapoint datetime: {last_datapoint_datetime}, "
        f"Asset ID: {config.target.asset_id}, Attribute: {config.target.attribute_name}"
    )

    return True


def _validate_forecast_before_write(config: ModelConfig, forecast: ForecastResult, training_cutoff: str | None) -> None:
    """Reject stale, misrouted, incomplete, or invalid predictions."""
    points = forecast.datapoints
    if forecast.asset_id != config.target.asset_id or forecast.attribute_name != config.target.attribute_name:
        raise ResourceValidationError(f"Forecast target does not match config: {config.id}")
    if len(points) != config.forecast_periods:
        raise ResourceValidationError(f"Forecast has the wrong number of periods: {config.id}")
    if points[0].x <= TimeUtil.get_timestamp_ms():
        raise ResourceValidationError(f"Forecast starts in the past: {config.id}")
    try:
        if not isinstance(training_cutoff, str):
            raise ValueError("Missing training cutoff")
        cutoff = pd.Timestamp(training_cutoff)
        if pd.isna(cutoff):
            raise ValueError("Missing training cutoff")
        if cutoff.tzinfo is not None:
            cutoff = cutoff.tz_convert("UTC").tz_localize(None)
        frequency = pd.tseries.frequencies.to_offset(config.forecast_frequency)
        # WEA retains raw minute timestamps and anchors its issue to a UTC bin.
        # Darts stores the end of its already-resampled training series.
        if config.type == ModelTypeEnum.WEA:
            cutoff = cutoff.floor(config.forecast_frequency)
        next_future = pd.Timestamp(TimeUtil.get_timestamp_ms(), unit="ms").floor(config.forecast_frequency) + frequency
        expected_first = max(cutoff + frequency, next_future)
        if points[0].x != expected_first.value // 1_000_000:
            raise ValueError("Forecast start differs from the trained horizon")
    except (ValueError, TypeError, OverflowError) as error:
        raise ResourceValidationError(f"Forecast does not match its training cutoff: {config.id}") from error
    expected = pd.date_range(
        start=pd.Timestamp(points[0].x, unit="ms"),
        periods=config.forecast_periods,
        freq=config.forecast_frequency,
    )
    actual = pd.to_datetime([point.x for point in points], unit="ms")
    if not expected.equals(actual):
        raise ResourceValidationError(f"Forecast timestamps are not contiguous: {config.id}")
    if any(point.y is None or not math.isfinite(float(point.y)) for point in points):
        raise ResourceValidationError(f"Forecast contains non-finite values: {config.id}")
