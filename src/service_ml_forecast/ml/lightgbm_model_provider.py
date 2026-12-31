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

from typing import ClassVar

from darts.models import LightGBMModel

from service_ml_forecast.ml.xgboost_model_provider import TreeModelProvider


class LightGBMModelProvider(TreeModelProvider):
    """LightGBM model provider using the shared Darts tree pipeline."""

    model_class = LightGBMModel
    model_name = "LightGBM"
    model_options: ClassVar[dict[str, int]] = {"subsample_freq": 1}
