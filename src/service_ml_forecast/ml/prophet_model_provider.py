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
from uuid import UUID

import pandas as pd
from darts import TimeSeries
from darts.models import Prophet as DartsProphet
from openremote_client import AssetDatapoint

from service_ml_forecast.common.time_util import TimeUtil
from service_ml_forecast.ml.backtesting import calculate_backtest_parameters, run_darts_backtest
from service_ml_forecast.ml.calendar_regressors import CALENDAR_COLUMNS, add_calendar_regressors
from service_ml_forecast.ml.data_processing import (
    align_forecast_data,
    align_training_data,
)
from service_ml_forecast.ml.evaluation_metrics import EvaluationMetrics
from service_ml_forecast.ml.model_provider import ModelProvider
from service_ml_forecast.models.feature_data_wrappers import (
    ForecastDataSet,
    ForecastResult,
    TrainingDataSet,
)
from service_ml_forecast.models.model_config import ProphetModelConfig
from service_ml_forecast.services.model_storage_service import ModelStorageService

logger = logging.getLogger(__name__)

# Constants
MIN_DATAPOINTS_FOR_PROPHET = 2
MIN_RECOMMENDED_DATAPOINTS = 50
TIMESTAMP_COLUMN_NAME = "ds"
VALUE_COLUMN_NAME = "y"
FORECAST_COLUMN_NAME = "yhat"


class ProphetModelProvider(ModelProvider[DartsProphet]):
    """Prophet model provider using Darts."""

    def __init__(self, config: ProphetModelConfig) -> None:
        self.config = config
        self.model_storage_service = ModelStorageService()

    def train_model(self, training_dataset: TrainingDataSet) -> DartsProphet | None:
        if training_dataset.target.datapoints is None or len(training_dataset.target.datapoints) == 0:
            logger.error("No target data provided, cannot train model")
            return None

        logger.info(f"Training model {self.config.id} with {len(training_dataset.target.datapoints)} datapoints")

        dataframe = align_training_data(
            training_dataset,
            self.config.forecast_frequency,
            timestamp_col=TIMESTAMP_COLUMN_NAME,
            value_col=VALUE_COLUMN_NAME,
        )

        if dataframe.empty or len(dataframe) < MIN_DATAPOINTS_FOR_PROPHET:
            logger.error(f"Insufficient training data for model {self.config.id}")
            return None
        elif len(dataframe) < MIN_RECOMMENDED_DATAPOINTS:
            logger.warning(
                f"Limited training data: {len(dataframe)} points (recommended: {MIN_RECOMMENDED_DATAPOINTS})"
            )

        if self.config.calendar_timezone:
            dataframe = add_calendar_regressors(dataframe, TIMESTAMP_COLUMN_NAME, self.config.calendar_timezone)

        regressor_columns = [
            column for column in dataframe.columns if column not in (TIMESTAMP_COLUMN_NAME, VALUE_COLUMN_NAME)
        ]
        if regressor_columns:
            missing_regressors = dataframe[regressor_columns].isna().any(axis=1)
            dataframe.loc[missing_regressors, VALUE_COLUMN_NAME] = float("nan")

        target_series = TimeSeries.from_dataframe(
            dataframe, time_col=TIMESTAMP_COLUMN_NAME, value_cols=[VALUE_COLUMN_NAME]
        )

        covariates = None
        if training_dataset.covariates or self.config.calendar_timezone:
            covariate_cols = [r.feature_name for r in training_dataset.covariates or []]
            if self.config.calendar_timezone:
                covariate_cols.extend(CALENDAR_COLUMNS)
            logger.info("Training with %s regressors", len(covariate_cols))
            available_cols = [col for col in covariate_cols if col in dataframe.columns]
            if available_cols:
                covariates = TimeSeries.from_dataframe(
                    dataframe, time_col=TIMESTAMP_COLUMN_NAME, value_cols=available_cols
                )

        model = DartsProphet(
            weekly_seasonality=self.config.weekly_seasonality,
            yearly_seasonality=self.config.yearly_seasonality,
            daily_seasonality=self.config.daily_seasonality,
            seasonality_mode=self.config.seasonality_mode,
            changepoint_prior_scale=self.config.changepoint_prior_scale,
            changepoint_range=self.config.changepoint_range,
        )

        model.fit(target_series, future_covariates=covariates)

        return model

    def load_model(self, model_id: UUID) -> DartsProphet:
        return self.model_storage_service.load(DartsProphet, model_id, self.config)

    def save_model(self, model: DartsProphet) -> None:
        self.model_storage_service.save(model, self.config.id, self.config)

    def generate_forecast(self, forecast_dataset: ForecastDataSet | None = None) -> ForecastResult:
        """Generate a forecast for the given forecast dataset.

        Args:
            forecast_dataset: The forecast dataset to use for forecasting.

        Returns:
            The forecast result.
        """
        model = self.load_model(self.config.id)
        if model.training_series is None:
            raise ValueError("Stored model has no training cutoff; retrain before forecasting")
        first_requested = forecast_dataset.forecast_start_timestamp if forecast_dataset else None
        periods = TimeUtil.forecast_periods_from_cutoff(
            model.training_series.end_time(),
            self.config.forecast_frequency,
            self.config.forecast_periods,
            first_requested,
        )
        future_covariates = None
        if (forecast_dataset and forecast_dataset.covariates) or self.config.calendar_timezone:
            logger.info("Generating forecast with asset and calendar regressors")

            if model.training_series is not None:
                start_time = model.training_series.end_time() + pd.Timedelta(self.config.forecast_frequency)
            else:
                start_time = pd.Timestamp.now().round(self.config.forecast_frequency)
                logger.warning("No training data available, using current time")

            future_base = pd.DataFrame(
                {
                    TIMESTAMP_COLUMN_NAME: pd.date_range(
                        start=start_time, periods=periods, freq=self.config.forecast_frequency
                    )
                }
            )

            future_prepared = align_forecast_data(
                future_base,
                forecast_dataset,
                self.config.forecast_frequency,
                self.config.id,
                timestamp_col=TIMESTAMP_COLUMN_NAME,
            )

            if self.config.calendar_timezone:
                future_prepared = add_calendar_regressors(
                    future_prepared, TIMESTAMP_COLUMN_NAME, self.config.calendar_timezone
                )

            covariate_cols = [r.feature_name for r in forecast_dataset.covariates or []] if forecast_dataset else []
            if self.config.calendar_timezone:
                covariate_cols.extend(CALENDAR_COLUMNS)
            available_cols = [col for col in covariate_cols if col in future_prepared.columns]
            if available_cols:
                future_covariates = TimeSeries.from_dataframe(
                    future_prepared, time_col=TIMESTAMP_COLUMN_NAME, value_cols=available_cols
                )

        forecast_series = model.predict(n=periods, future_covariates=future_covariates)
        datapoints = _convert_darts_forecast_to_datapoints(forecast_series.to_dataframe())
        datapoints = datapoints[-self.config.forecast_periods :]

        return ForecastResult(
            asset_id=self.config.target.asset_id,
            attribute_name=self.config.target.attribute_name,
            datapoints=datapoints,
        )

    def evaluate_model(self, model: DartsProphet) -> EvaluationMetrics | None:
        """Evaluate model using Darts backtesting.

        Args:
            model: The Darts forecasting model to evaluate.

        Returns:
            The evaluation metrics or None if evaluation could not be performed.
        """
        try:
            if model.training_series is None:
                logger.warning("No training data available for evaluation")
                return None

            backtest_config = calculate_backtest_parameters(
                series_length=len(model.training_series),
                forecast_periods=self.config.forecast_periods,
            )
            if not backtest_config:
                return None

            return run_darts_backtest(model=model, backtest_config=backtest_config)

        except Exception as e:
            logger.error(f"Error during model evaluation: {e}")
            return None


def _convert_darts_forecast_to_datapoints(dataframe: pd.DataFrame) -> list[AssetDatapoint]:
    """Convert Darts TimeSeries DataFrame to OpenRemote AssetDatapoints.

    Args:
        dataframe: The Darts TimeSeries DataFrame to convert.

    Returns:
        The list of AssetDatapoints.
    """
    df_reset = dataframe.reset_index()
    timestamp_col = df_reset.columns[0]
    value_col = df_reset.columns[1]

    datapoints = []
    for _, row in df_reset.iterrows():
        millis = TimeUtil.sec_to_ms(int(row[timestamp_col].timestamp()))
        datapoints.append(AssetDatapoint(x=millis, y=row[value_col]))

    return datapoints
