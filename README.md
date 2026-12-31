# Forecasting Service
[![Lint and Test](https://github.com/openremote/service-ml-forecast/actions/workflows/ci.yml/badge.svg)](https://github.com/openremote/service-ml-forecast/actions/workflows/ci.yml?query=branch%3Amain)
[![Open Source? Yes!](https://badgen.net/badge/Open%20Source%20%3F/Yes%21/blue?icon=github)](https://github.com/Naereen/badges/)

## Installation
Follow the steps below to run the project.

### Prerequisites
[uv](https://docs.astral.sh/uv/) - Python package and project manager
- Install with curl (macOS/Linux): `curl -LsSf https://astral.sh/uv/install.sh | sh`
- Install with PowerShell (Windows): `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`
- Or install with pip: `pip install uv`
- Or with Homebrew (macOS): `brew install uv`

[node](https://nodejs.org/en/download/) - JavaScript runtime + npm (node package manager)
- Install with Homebrew (macOS): `brew install node`
- Install directly (Windows): https://nodejs.org/en/download/
- Install via apt (Linux): `sudo apt install nodejs npm`
- Install via dnf (Linux): `sudo dnf install nodejs npm`
- Install via pacman (Linux): `sudo pacman -S nodejs npm`

***

### Run the back-end (Python)

Create a virtual environment
```bash
# In project root
uv venv
source .venv/bin/activate # On Windows: .venv\Scripts\activate

uv sync
```

Set the required environment variables -- See [config.py](https://github.com/openremote/service-ml-forecast/blob/main/src/service_ml_forecast/config.py) for all configuration options.
```bash
ML_OR_SERVICE_USER=serviceuser
ML_OR_SERVICE_USER_SECRET=secret
```

Optional connection and history settings:

| Variable | Default | Purpose |
| --- | --- | --- |
| `ML_OR_ISSUER_URL` | `${ML_OR_URL}/auth` | Public Keycloak base URL used to validate token issuers, including `/auth` where applicable. Set this when browser tokens use a different URL from the service's internal Manager address. Realm issuer paths are appended automatically. It does not change `ML_OR_KEYCLOAK_URL`, which is used for service authentication. |
| `ML_OR_DATAPOINT_TIMEZONE` | `UTC` | IANA timezone of legacy Manager datapoint storage. Use a local zone only when the storage cannot preserve UTC identity through a backward clock change. Historical and regressor reads skip both occurrences of ambiguous local times; forecast writes covering such a time are rejected. Use `UTC` for verified UTC-preserving storage. |
| `ML_OR_HISTORY_EXCLUSIONS` | `[]` | JSON array of source-history exclusions. Each entry contains `asset_id`, `attribute_name`, inclusive UTC millisecond bounds `first_ms` and `last_ms`, and `reason`. Reads skip the matching range and retain other history. Exclusions remain missing during resampling and interpolation. They do not repair or delete stored data. |

For example, `ML_OR_HISTORY_EXCLUSIONS` can contain:

```json
[{"asset_id":"exampleAssetId","attribute_name":"power","first_ms":1792886400000,"last_ms":1792893599999,"reason":"Unverified source timestamps"}]
```

A model still needs enough usable history after exclusions. Missing required forecast regressors or WEA historical samples cause that forecast to fail rather than filling excluded values.

Start the back-end application
```bash
uv run start

# Exposes the back-end on http://localhost:8000
```

***

### Run the front-end (JavaScript)
Serve the front-end
```bash
cd frontend
npm run serve  # Automatically installs dependencies

# Exposes the front-end on http://localhost:8001
```

***

### UV Helper Scripts
In project root
- Run linting - `uv run lint`
- Format code - `uv run format`
- Run tests - `uv run test`
- Run the application - `uv run start`

### NPM Helper Scripts
in `/frontend`
- Run linting - `npm run lint`
- Format code - `npm run format`
- Run the application - `npm run serve`

## Upgrading from v1

Back up the configuration directory, model directory and Manager database before upgrading. Keep the matching v1 image or version for rollback. Stop the old service before starting v2 against the same data; two service instances must not publish to the same target.

V2 reads existing Prophet configurations in place. Configuration IDs, names, targets, selected models and saved predictions are retained. The XGBoost default applies only to newly created configurations. No configuration conversion script or Manager database schema change is required for this release. Uncertainty is excluded.

Legacy model files without a compatible v2 manifest are retrained promptly. Compatible v2 models are reused after restart; failed periodic retraining leaves the previous compatible model available. Numerical forecasts can change because of retraining, dependency versions and the revised handling of missing data and regressors. Check the first new forecasts and their UTC timestamps against the intended targets before completing the upgrade.

V2 supports Prophet, XGBoost, LightGBM and Weighted Exponential Average. Tree configurations with historical regressors need explicit usable past lags; settings that require future observations are rejected on save. Model storage retains the current and previous revisions, plus any revision in active use. The local forecast audit rotates at 1 MiB with three backups; it is bounded operational provenance, not a permanent archive.

For rollback, stop v2 and restore the backed-up configuration and model directories together with the matching v1 image. Restore the Manager database backup too if the exact pre-upgrade predictions are required. V1 does not support tree or WEA configurations, and v2 model artifacts are not v1 artifacts. Downgrading only the image can leave unsupported configurations or overwritten legacy models; v1 may then wait until its next scheduled training before forecasting.

## License

The OpenRemote Forecasting Service is distributed under [AGPL-3.0-or-later](LICENSE.txt).

```
Copyright 2026, OpenRemote Inc.

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU Affero General Public License as
published by the Free Software Foundation, either version 3 of the
License, or (at your option) any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
GNU Affero General Public License for more details.

You should have received a copy of the GNU Affero General Public License
along with this program. If not, see <https://www.gnu.org/licenses/>.
```

