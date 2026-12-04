from __future__ import annotations

import socket
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from image_platform_api import reaper
from image_platform_shared import jobs
from image_platform_shared.config import Settings, get_settings
from image_platform_shared.database import Base
from image_platform_shared.enums import JobStatus
from image_platform_shared.schemas import CreateImageRequest
from image_platform_worker import main as worker
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

TIMING_FIELDS = (
    "heartbeat_interval_seconds",
    "reaper_interval_seconds",
    "heartbeat_timeout_seconds",
    "progress_timeout_seconds",
)
TIMEOUT_FIELDS = ("heartbeat_timeout_seconds", "progress_timeout_seconds")


@pytest.fixture(autouse=True)
def isolate_lifecycle_settings(monkeypatch):
    for field in TIMING_FIELDS:
        monkeypatch.delenv(field.upper(), raising=False)
    get_settings.cache_clear()
    network = Mock(side_effect=AssertionError("Lifecycle settings tests must remain offline"))
    monkeypatch.setattr(socket.socket, "connect", network)
    yield
    get_settings.cache_clear()
    network.assert_not_called()


@pytest.mark.parametrize("field", TIMING_FIELDS)
@pytest.mark.parametrize("value", [0, -1])
def test_settings_reject_nonpositive_lifecycle_timing(field, value):
    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None, **{field: value})

    assert error.value.errors()[0]["loc"] == (field,)


@pytest.mark.parametrize("field", TIMING_FIELDS)
@pytest.mark.parametrize("value", ["0", "-1"])
def test_settings_reject_nonpositive_lifecycle_timing_from_environment(monkeypatch, field, value):
    monkeypatch.setenv(field.upper(), value)

    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None)

    assert error.value.errors()[0]["loc"] == (field,)


def test_lifecycle_timing_defaults_remain_unchanged():
    settings = Settings(_env_file=None)

    assert settings.heartbeat_interval_seconds == 10
    assert settings.reaper_interval_seconds == 15
    assert settings.heartbeat_timeout_seconds == 60
    assert settings.progress_timeout_seconds == 300


@pytest.mark.parametrize("field", TIMING_FIELDS)
@pytest.mark.parametrize("value", [1, 60])
def test_settings_preserve_positive_lifecycle_timing(monkeypatch, field, value):
    monkeypatch.setenv(field.upper(), str(value))

    assert getattr(Settings(_env_file=None), field) == value
    assert getattr(Settings(_env_file=None, **{field: value}), field) == value


@pytest.mark.parametrize("service", [worker, reaper], ids=["worker", "reaper"])
@pytest.mark.parametrize("field", TIMING_FIELDS)
def test_invalid_lifecycle_timing_stop_services_before_dependency_initialization(monkeypatch, service, field):
    monkeypatch.setenv(field.upper(), "0")
    queue = Mock(side_effect=AssertionError("Invalid settings reached queue initialization"))
    database = Mock(side_effect=AssertionError("Invalid settings reached database initialization"))
    monkeypatch.setattr(service, "ImageJobQueue", queue)
    monkeypatch.setattr(service, "session_scope", database)

    with pytest.raises(ValidationError):
        service.main()

    queue.assert_not_called()
    database.assert_not_called()


@pytest.mark.parametrize("field", TIMEOUT_FIELDS)
@pytest.mark.parametrize("elapsed", [0.999, 1, 1.001])
@pytest.mark.parametrize("max_attempts", [1, 3])
def test_minimum_liveness_timeout_preserves_fresh_jobs_and_recovers_stale_jobs(
    monkeypatch, field, elapsed, max_attempts
):
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(jobs, "utc_now", lambda: now)
    settings = Settings(_env_file=None, **{field: 1}, max_attempts=max_attempts)
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    try:
        with Session(engine, expire_on_commit=False) as session:
            job = jobs.create_job(
                session,
                CreateImageRequest(prompt="A ceramic vase in soft daylight", aspect_ratio="1:1", mode="photoreal"),
                settings,
            )
            session.commit()
            claimed = jobs.claim_job(session, job.id, "offline-worker")
            session.commit()
            assert claimed is not None
            lease_token = claimed.lease_token

            now += timedelta(seconds=elapsed)
            outcome = jobs.requeue_stale_jobs(session, settings)
            session.commit()

            if elapsed <= 1:
                assert outcome.requeued_job_ids == []
                assert outcome.failed_job_ids == []
                assert job.status == JobStatus.RUNNING
                assert job.lease_token == lease_token
            elif max_attempts > 1:
                assert outcome.requeued_job_ids == [job.id]
                assert outcome.failed_job_ids == []
                assert job.status == JobStatus.QUEUED
                assert job.lease_token is None
            else:
                assert outcome.requeued_job_ids == []
                assert outcome.failed_job_ids == [job.id]
                assert job.status == JobStatus.FAILED
                assert job.error_code == field.removesuffix("_seconds")
    finally:
        engine.dispose()
