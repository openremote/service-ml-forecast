"""Transient Manager outages recover through the real scheduler, without live writes."""

import datetime
import threading
from types import SimpleNamespace
from typing import TypedDict
from unittest.mock import Mock

import httpx
import pytest
import respx
from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED, JobExecutionEvent
from apscheduler.schedulers.background import BackgroundScheduler
from openremote_client import OpenRemoteClient

from service_ml_forecast.common.exceptions import ResourceValidationError
from service_ml_forecast.services import model_scheduler as module
from tests.conftest import MOCK_OPENREMOTE_URL


class RecoveryState(TypedDict):
    calls: int
    published: str
    after_failure: str | None


EXPECTED_QUICK_RETRIES = 3
EXPECTED_RECOVERY_CALLS = 2


def harness() -> tuple[module.ModelScheduler, SimpleNamespace]:
    config = SimpleNamespace(enabled=True)
    fake = module.ModelScheduler(Mock())
    fake.scheduler = Mock()
    fake.scheduler.get_job.return_value = SimpleNamespace(args=[config], kwargs={}, func=Mock(), executor="default")
    return fake, config


def event(error: Exception | None = None, job: str = "model:forecast:one") -> JobExecutionEvent:
    return JobExecutionEvent(
        EVENT_JOB_ERROR if error else EVENT_JOB_EXECUTED,
        job,
        "default",
        datetime.datetime.now(datetime.UTC),
        exception=error,
        retval=True,
    )


@pytest.mark.parametrize(
    "error",
    [
        ConnectionRefusedError("Manager starting"),
        TimeoutError("Manager timeout"),
    ],
)
def test_transient_failure_retries_existing_job_and_success_resets_budget(error: Exception) -> None:
    fake, _ = harness()
    for _ in range(8):
        module.ModelScheduler._on_forecast_job_event(fake, event(error))
    assert fake.scheduler.add_job.call_count == EXPECTED_QUICK_RETRIES
    module.ModelScheduler._on_forecast_job_event(fake, event())
    module.ModelScheduler._on_forecast_job_event(fake, event(error))
    assert fake.scheduler.add_job.call_count == EXPECTED_QUICK_RETRIES + 1


@pytest.mark.parametrize(
    "error",
    [
        ResourceValidationError("Invalid provider output"),
        ResourceValidationError("Required historical weather is unavailable"),
        ValueError("invalid model"),
    ],
)
def test_invalid_outputs_and_genuine_missing_data_do_not_spin_in_retry_loop(error: Exception) -> None:
    fake, _ = harness()
    module.ModelScheduler._on_forecast_job_event(fake, event(error))
    fake.scheduler.add_job.assert_not_called()


def test_disabled_removed_and_nonforecast_jobs_are_not_resurrected() -> None:
    fake, config = harness()
    config.enabled = False
    module.ModelScheduler._on_forecast_job_event(fake, event(ConnectionRefusedError()))
    fake.scheduler.get_job.return_value = None
    module.ModelScheduler._on_forecast_job_event(fake, event(ConnectionRefusedError()))
    module.ModelScheduler._on_forecast_job_event(fake, event(ConnectionRefusedError(), "model:training:one"))
    fake.scheduler.add_job.assert_not_called()


@pytest.mark.parametrize("executor", ["threadpool", "debug"])
def test_actual_scheduler_recovers_without_waiting_for_next_hour(
    monkeypatch: pytest.MonkeyPatch, executor: str
) -> None:
    monkeypatch.setattr(module, "FORECAST_RECOVERY_DELAY_SECONDS", 0.03)
    scheduler = BackgroundScheduler(executors={"default": {"type": executor}})
    fake = module.ModelScheduler(Mock())
    fake.scheduler = scheduler
    config = SimpleNamespace(enabled=True)
    done = threading.Event()
    state: RecoveryState = {"calls": 0, "published": "previous-valid-forecast", "after_failure": None}

    def forecast(_: SimpleNamespace) -> bool:
        state["calls"] += 1
        if state["calls"] == 1:
            state["after_failure"] = state["published"]
            raise ConnectionError("Manager starting")
        state["published"] = "new-valid-forecast"
        done.set()
        return True

    scheduler.add_listener(
        lambda e: module.ModelScheduler._on_forecast_job_event(fake, e), EVENT_JOB_ERROR | EVENT_JOB_EXECUTED
    )
    scheduler.add_job(
        forecast,
        "interval",
        hours=1,
        args=[config],
        id="model:forecast:one",
        next_run_time=datetime.datetime.now(datetime.UTC),
    )
    scheduler.start()
    try:
        assert done.wait(3), "The transient failure must recover without a manual rerun"
        assert state["calls"] == EXPECTED_RECOVERY_CALLS
        assert state["after_failure"] == "previous-valid-forecast"
        assert state["published"] == "new-valid-forecast"
        assert len(scheduler.get_jobs()) == 1
        assert scheduler.get_job("model:forecast:one").trigger.interval == datetime.timedelta(hours=1)
    finally:
        fake.stop()


@pytest.mark.parametrize("error", [httpx.ConnectError("offline"), httpx.ReadTimeout("slow"), 503, 429])
def test_real_client_exposes_transient_failures_for_retry(
    mock_openremote_client: OpenRemoteClient, error: httpx.HTTPError | int
) -> None:
    mock_openremote_client.raise_on_transient_error = True
    with respx.mock(base_url=MOCK_OPENREMOTE_URL) as router:
        route = router.post("/api/master/asset/predicted/asset/power")
        if isinstance(error, int):
            route.respond(error)
        else:
            route.mock(side_effect=error)
        with pytest.raises(httpx.HTTPError):
            mock_openremote_client.assets.get_predicted_datapoints("asset", "power", 0, 1000)


@pytest.mark.parametrize("executor", ["threadpool", "debug"])
@pytest.mark.parametrize("failure", ["connect", "timeout", "unavailable", "rate-limit"])
def test_scheduler_recovers_from_real_client_failures(
    monkeypatch: pytest.MonkeyPatch, mock_openremote_client: OpenRemoteClient, executor: str, failure: str
) -> None:
    monkeypatch.setattr(module, "FORECAST_RECOVERY_DELAY_SECONDS", 0.01)
    mock_openremote_client.raise_on_transient_error = True
    subject = module.ModelScheduler(Mock())
    subject.scheduler = BackgroundScheduler(executors={"default": {"type": executor}})
    subject.scheduler.add_listener(subject._on_forecast_job_event, EVENT_JOB_ERROR | EVENT_JOB_EXECUTED)
    finished = threading.Event()
    subject.scheduler.add_listener(lambda event: finished.set() if event.retval is True else None, EVENT_JOB_EXECUTED)
    primary_id = "model:forecast:one"

    def forecast(_: object) -> bool:
        result = mock_openremote_client.assets.get_predicted_datapoints("asset", "power", 0, 1000)
        assert result == []
        return True

    failures: dict[str, httpx.Response | Exception] = {
        "connect": httpx.ConnectError("offline"),
        "timeout": httpx.ReadTimeout("slow"),
        "unavailable": httpx.Response(503),
        "rate-limit": httpx.Response(429),
    }
    with respx.mock(base_url=MOCK_OPENREMOTE_URL) as router:
        route = router.post("/api/master/asset/predicted/asset/power").mock(
            side_effect=[failures[failure], httpx.Response(200, json=[])]
        )
        subject.scheduler.add_job(
            forecast,
            "interval",
            hours=1,
            id=primary_id,
            args=[SimpleNamespace(enabled=True)],
            next_run_time=datetime.datetime.now(datetime.UTC),
        )
        subject.scheduler.start()
        try:
            assert finished.wait(3)
            assert route.call_count == EXPECTED_RECOVERY_CALLS
            assert subject.scheduler.get_job(primary_id).trigger.interval == datetime.timedelta(hours=1)
        finally:
            subject.stop()
    assert subject._forecast_recovery_attempts == {}


def test_skipped_job_does_not_reset_retry_budget() -> None:
    subject, _ = harness()
    subject._on_forecast_job_event(event(httpx.ReadTimeout("slow")))
    skipped = event()
    skipped.retval = False
    subject._on_forecast_job_event(skipped)
    assert subject._forecast_recovery_attempts == {"model:forecast:one": 1}


def test_immediate_failures_exhaust_only_three_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "FORECAST_RECOVERY_DELAY_SECONDS", 0.001)
    subject = module.ModelScheduler(Mock())
    subject.scheduler = BackgroundScheduler(executors={"default": {"type": "debug"}})
    subject.scheduler.add_listener(subject._on_forecast_job_event, EVENT_JOB_ERROR)
    exhausted = threading.Event()
    calls = []

    def fail(_: object) -> None:
        calls.append(True)
        raise httpx.ReadTimeout("Manager unavailable")

    def observed(_: object) -> None:
        if len(calls) == EXPECTED_QUICK_RETRIES + 1:
            exhausted.set()

    subject.scheduler.add_listener(observed, EVENT_JOB_ERROR)
    subject.scheduler.add_job(
        fail,
        "interval",
        hours=1,
        id="model:forecast:one",
        args=[SimpleNamespace(enabled=True)],
        next_run_time=datetime.datetime.now(datetime.UTC),
    )
    subject.scheduler.start()
    try:
        assert exhausted.wait(3)
        assert len(calls) == EXPECTED_QUICK_RETRIES + 1
        assert [job.id for job in subject.scheduler.get_jobs()] == ["model:forecast:one"]
    finally:
        subject.stop()
