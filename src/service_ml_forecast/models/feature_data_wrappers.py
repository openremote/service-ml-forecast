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

from openremote_client import AssetDatapoint
from pydantic import BaseModel, Field


class AssetFeatureDatapoints(BaseModel):
    """Feature with the feature name and the datapoints.

    The feature name is the combined asset id and attribute name e.g. "asset_id.attribute_name".
    """

    feature_name: str
    datapoints: list[AssetDatapoint]
    excluded_windows: list[tuple[int, int]] = Field(default_factory=list)


class TrainingDataSet(BaseModel):
    """Training set of the asset target and optional asset covariates.

    The target is required, but the covariates are optional.
    """

    target: AssetFeatureDatapoints
    covariates: list[AssetFeatureDatapoints] | None = None


class ForecastDataSet(BaseModel):
    """Forecast feature set with asset covariates.

    The covariates are required.
    """

    covariates: list[AssetFeatureDatapoints]
    forecast_start_timestamp: int | None = None


class ForecastResult(BaseModel):
    """Forecast result with the asset id, attribute name and the forecasted datapoints.

    The forecast result is a list of AssetDatapoint objects.
    """

    asset_id: str
    attribute_name: str
    datapoints: list[AssetDatapoint]
