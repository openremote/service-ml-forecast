# Copyright 2025, OpenRemote Inc.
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
import os
import shutil
import tempfile
import time

import cmdstanpy
from apscheduler.executors.pool import ProcessPoolExecutor, ThreadPoolExecutor
from apscheduler.jobstores.memory import MemoryJobStore
from apscheduler.schedulers.background import BackgroundScheduler

from service_ml_forecast.common.fs_util import FsUtil
from service_ml_forecast.common.singleton import Singleton
from service_ml_forecast.common.time_util import TimeUtil
from service_ml_forecast.config import DIRS
from service_ml_forecast.ml.model_provider_factory import ModelProviderFactory
from service_ml_forecast.models.model_config import ModelConfig
from service_ml_forecast.services.model_config_service import ModelConfigService
from service_ml_forecast.services.openremote_service import OpenRemoteService

logger = logging.getLogger(__name__)

CONFIG_WATCHER_JOB_ID = "model:config-watcher"
TRAINING_JOB_ID_PREFIX = "model:training"
FORECAST_JOB_ID_PREFIX = "model:forecast"

CONFIG_POLLING_INTERVAL = 30  # Poll configs for changes every 30 seconds


class ModelScheduler(Singleton):
    """Manages the scheduling of ML model training and forecasting jobs."""

    def __init__(self, openremote_service: OpenRemoteService) -> None:
        self.config_storage = ModelConfigService(openremote_service)
        self.openremote_service = openremote_service

        executors = {
            # For CPU-intensive training tasks. Each job gets a new process, so that CmdStanPy
            # removes its temporary files when the process exits
            "process_pool": ProcessPoolExecutor(
                max_workers=1,
                pool_kwargs={"max_tasks_per_child": 1, "initializer": _init_job_process},
            ),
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

    def start(self) -> None:
        """Start the scheduler for ML model training and forecasting.

        Does not start the scheduler if it is already running.
        """
        if self.scheduler.running:
            logger.warning("Scheduler for ML Model Training already running")
            return

        # Remove files left behind by writes that were interrupted before the rename
        FsUtil.delete_temp_files(DIRS.ML_MODELS_DATA_DIR)
        FsUtil.delete_temp_files(DIRS.ML_CONFIGS_DATA_DIR)

        # Give the job processes their own temporary directory, which can be safely cleared
        DIRS.ML_JOBS_TMP_DIR.mkdir(parents=True, exist_ok=True)
        tempfile.gettempdir()  # cache the temporary directory of this process before changing TMPDIR
        os.environ["TMPDIR"] = str(DIRS.ML_JOBS_TMP_DIR)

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

        self.scheduler.shutdown()

    def _add_training_job(self, config: ModelConfig) -> None:
        """Add a training job for the given model config."""

        job_id = f"{TRAINING_JOB_ID_PREFIX}:{config.id}"
        seconds = TimeUtil.parse_iso_duration(config.forecast_interval)

        if not self._is_job_scheduling_needed(job_id, config):
            return

        self.scheduler.add_job(
            _model_training_job,
            trigger="interval",
            args=[config, self.openremote_service],
            seconds=seconds,
            id=job_id,
            name=job_id,
            executor="process_pool",
            replace_existing=True,
        )

    def _add_forecast_job(self, config: ModelConfig) -> None:
        """Add a forecast job for the given model config."""

        job_id = f"{FORECAST_JOB_ID_PREFIX}:{config.id}"
        seconds = TimeUtil.parse_iso_duration(config.forecast_interval)

        if not self._is_job_scheduling_needed(job_id, config):
            return

        self.scheduler.add_job(
            _model_forecast_job,
            trigger="interval",
            args=[config, self.openremote_service],
            seconds=seconds,
            id=job_id,
            name=job_id,
            executor="process_pool",
            replace_existing=True,
        )

    def _poll_configs(self) -> None:
        """Poll for configurations and schedule the jobs based on the new configs"""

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

        expected_jobs = training_jobs + forecast_jobs + [CONFIG_WATCHER_JOB_ID]

        for job in self.scheduler.get_jobs():
            if job.id not in expected_jobs:
                self.scheduler.remove_job(job.id)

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


def _init_job_process() -> None:
    """Runs in each new job process. Removes the temporary data of earlier job processes,
    which stays behind when a process is killed, e.g. by the OOM killer.
    """
    for entry in DIRS.ML_JOBS_TMP_DIR.glob("*"):
        if str(entry) == cmdstanpy._TMPDIR:  # created when this process imported CmdStanPy
            continue

        if entry.is_dir():
            shutil.rmtree(entry, ignore_errors=True)
        else:
            entry.unlink(missing_ok=True)


def _model_training_job(config: ModelConfig, data_service: OpenRemoteService) -> None:
    """Model training job. Constructs the model provider, retrieves the training feature set,
    trains the model, and saves the model.

    Args:
        config: The model configuration
        data_service: The data service
    """
    start_time = time.perf_counter()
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
            f"Type: {config.type}, Interval: {config.forecast_interval}"
        )
        return

    # Save the model
    provider.save_model(model)

    # Log the first and last datapoint datetimes of the target attribute
    target_first_datapoint_datetime = datetime.datetime.fromtimestamp(training_dataset.target.datapoints[0].x / 1000)
    target_last_datapoint_datetime = datetime.datetime.fromtimestamp(training_dataset.target.datapoints[-1].x / 1000)

    end_time = time.perf_counter()
    logger.info(
        f"Training job for {config.id} completed - duration: {end_time - start_time}s, "
        f"Type: {config.type}, Interval: {config.forecast_interval}, "
        f"Target first datapoint datetime: {target_first_datapoint_datetime}, "
        f"Target last datapoint datetime: {target_last_datapoint_datetime}"
    )


def _model_forecast_job(config: ModelConfig, data_service: OpenRemoteService) -> None:
    """Model forecast job. Constructs the model provider, retrieves the forecast dataset,
    generates the forecast, and writes the forecasted datapoints to OpenRemote.

    Args:
        config: The model configuration
        data_service: The data service
    """
    start_time = time.perf_counter()
    provider = ModelProviderFactory.create_provider(config)

    # Retrieve the forecast dataset
    forecast_dataset = data_service.get_forecast_dataset(config)

    if config.regressors is not None and forecast_dataset is None:
        logger.error(
            f"Cannot forecast model {config.id} - config has regressors but no forecast dataset. "
            f"Asset ID: {config.target.asset_id}, Attribute: {config.target.attribute_name}, "
            f"Regressors: {', '.join(r.attribute_name for r in config.regressors)}"
        )
        return

    # Generate the forecast
    forecast = provider.generate_forecast(forecast_dataset)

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
        return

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
