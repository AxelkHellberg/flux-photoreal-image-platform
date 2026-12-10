from __future__ import annotations

import threading
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from image_platform_shared.config import Settings
from image_platform_shared.database import Base
from image_platform_shared.enums import JobStatus
from image_platform_shared.generators.base import GenerationResult
from image_platform_shared.jobs import claim_job, create_job, get_job
from image_platform_shared.schemas import CreateImageRequest
from image_platform_shared.storage import LocalFilesystemStorageBackend
from image_platform_worker import main as worker
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker


def heartbeat_with_waits(monkeypatch, waits):
    heartbeat = worker.HeartbeatThread(job_id="job-1", lease_token="lease-1", interval_seconds=10)
    wait = Mock(side_effect=waits)
    monkeypatch.setattr(heartbeat._stop_event, "wait", wait)
    return heartbeat, wait


@pytest.mark.parametrize("failure_stage", ["open", "update", "commit"])
def test_heartbeat_recovers_after_database_failure(monkeypatch, failure_stage):
    heartbeat, wait = heartbeat_with_waits(monkeypatch, [False, False, False, True])
    warning = Mock()
    monkeypatch.setattr(worker.logger, "warning", warning)
    attempts = 0
    committed = []
    updates = []
    database_error = OperationalError("heartbeat", {}, ConnectionError("temporary database outage"))

    @contextmanager
    def session_scope():
        nonlocal attempts
        attempts += 1
        if attempts == 1 and failure_stage == "open":
            raise database_error
        yield attempts
        if attempts == 1 and failure_stage == "commit":
            raise database_error
        committed.append(attempts)

    def update_heartbeat(session, job_id, lease_token):
        updates.append((session, job_id, lease_token))
        if session == 1 and failure_stage == "update":
            raise database_error
        return True

    monkeypatch.setattr(worker, "session_scope", session_scope)
    monkeypatch.setattr(worker, "update_heartbeat", update_heartbeat)

    heartbeat.run()

    assert attempts == 3
    assert committed == [2, 3]
    assert updates[-2:] == [(2, "job-1", "lease-1"), (3, "job-1", "lease-1")]
    assert not heartbeat.lost_lease
    assert wait.call_args_list == [call(10)] * 4
    warning.assert_called_once()
    assert warning.call_args.kwargs["job_id"] == "job-1"


def test_heartbeat_stops_after_confirmed_lease_loss(monkeypatch):
    heartbeat, wait = heartbeat_with_waits(monkeypatch, [False, False])
    committed = []

    @contextmanager
    def session_scope():
        yield "session"
        committed.append(True)

    update = Mock(return_value=False)
    monkeypatch.setattr(worker, "session_scope", session_scope)
    monkeypatch.setattr(worker, "update_heartbeat", update)

    heartbeat.run()

    assert heartbeat.lost_lease
    assert committed == [True]
    assert wait.call_count == 1
    update.assert_called_once_with("session", "job-1", "lease-1")


def test_failed_commit_does_not_confirm_lease_loss(monkeypatch):
    heartbeat, _ = heartbeat_with_waits(monkeypatch, [False, False, True])
    attempts = 0

    @contextmanager
    def session_scope():
        nonlocal attempts
        attempts += 1
        yield attempts
        if attempts == 1:
            raise OperationalError("heartbeat", {}, ConnectionError("commit response lost"))

    update = Mock(side_effect=[False, True])
    monkeypatch.setattr(worker, "session_scope", session_scope)
    monkeypatch.setattr(worker, "update_heartbeat", update)

    heartbeat.run()

    assert attempts == 2
    assert update.call_count == 2
    assert not heartbeat.lost_lease


def test_non_database_heartbeat_errors_are_not_hidden(monkeypatch):
    heartbeat, _ = heartbeat_with_waits(monkeypatch, [False])

    @contextmanager
    def session_scope():
        yield "session"

    monkeypatch.setattr(worker, "session_scope", session_scope)
    monkeypatch.setattr(worker, "update_heartbeat", Mock(side_effect=ValueError("programming error")))

    with pytest.raises(ValueError, match="programming error"):
        heartbeat.run()


def test_stopping_heartbeat_interrupts_its_interval(monkeypatch):
    update = Mock()
    monkeypatch.setattr(worker, "update_heartbeat", update)
    heartbeat = worker.HeartbeatThread(job_id="job-1", lease_token="lease-1", interval_seconds=3600)
    heartbeat.start()
    heartbeat.stop()
    heartbeat.join(timeout=1)

    assert not heartbeat.is_alive()
    update.assert_not_called()


def test_process_job_finishes_after_heartbeat_database_recovery(monkeypatch, tmp_path):
    settings = Settings(database_url=f"sqlite+pysqlite:///{tmp_path / 'jobs.sqlite3'}")
    engine = create_engine(settings.database_url)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    recovered = threading.Event()
    heartbeat_attempts = 0
    heartbeats = []
    heartbeat_class = worker.HeartbeatThread

    def start_heartbeat(**kwargs):
        heartbeat = heartbeat_class(**{**kwargs, "interval_seconds": 0.001})
        heartbeats.append(heartbeat)
        return heartbeat

    @contextmanager
    def session_scope():
        nonlocal heartbeat_attempts
        is_heartbeat = isinstance(threading.current_thread(), heartbeat_class)
        if is_heartbeat:
            heartbeat_attempts += 1
            if heartbeat_attempts == 1:
                raise OperationalError("heartbeat", {}, ConnectionError("temporary database outage"))
        with factory.begin() as session:
            yield session
        if is_heartbeat:
            recovered.set()

    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(worker, "session_scope", session_scope)
    monkeypatch.setattr(worker, "HeartbeatThread", start_heartbeat)
    with session_scope() as session:
        request = CreateImageRequest(prompt="A quiet garden", aspect_ratio="1:1", mode="photoreal")
        job = create_job(session, request, settings)
        claimed = claim_job(session, job.id, "worker-test")
        assert claimed is not None

    def generate(request, on_progress):
        assert recovered.wait(timeout=2), "heartbeat did not recover while generation was active"
        on_progress(90, "finishing")
        return GenerationResult(image_bytes=b"offline fixture", mime_type="image/png", metadata={})

    storage = LocalFilesystemStorageBackend(str(tmp_path / "storage"))
    storage.ensure_ready()
    try:
        worker.process_job(claimed, generator=SimpleNamespace(generate=generate), storage=storage, enhancer=None)
        with session_scope() as session:
            finished = get_job(session, job.id)
            assert finished.status == JobStatus.SUCCEEDED
            assert storage.get_bytes(finished.storage_key) == b"offline fixture"
        assert heartbeat_attempts >= 2
        assert len(heartbeats) == 1
        assert not heartbeats[0].is_alive()
    finally:
        for heartbeat in heartbeats:
            heartbeat.stop()
            heartbeat.join(timeout=1)
        engine.dispose()
