from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from image_platform_shared.config import Settings
from image_platform_shared.database import Base
from image_platform_shared.enums import JobStatus
from image_platform_shared.jobs import create_job
from image_platform_shared.models import ImageJob
from image_platform_shared.schemas import CreateImageRequest
from image_platform_worker import main as worker
from redis.exceptions import AuthenticationError, AuthorizationError, ConnectionError, ResponseError, TimeoutError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


@pytest.fixture
def worker_runtime(monkeypatch, tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite+pysqlite:///{tmp_path / 'jobs.sqlite3'}",
        storage_backend="local",
        local_storage_root=str(tmp_path / "storage"),
        image_generator_backend="stub",
        enable_prompt_enhancer=False,
    )
    engine = create_engine(settings.database_url)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    @contextmanager
    def session_scope():
        with factory() as session:
            try:
                yield session
                session.commit()
            except Exception:
                session.rollback()
                raise

    queue = Mock()
    queue_factory = Mock(return_value=queue)
    generator_factory = Mock(wraps=worker.build_generator)
    sleep = Mock()
    logger = Mock()
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(worker, "configure_logging", lambda _: None)
    monkeypatch.setattr(worker, "session_scope", session_scope)
    monkeypatch.setattr(worker, "ImageJobQueue", queue_factory)
    monkeypatch.setattr(worker, "build_generator", generator_factory)
    monkeypatch.setattr(worker, "logger", logger)
    # Patch the retry wait without delaying these offline entry-point tests.
    monkeypatch.setattr("time.sleep", sleep)
    yield SimpleNamespace(
        settings=settings,
        session_scope=session_scope,
        queue=queue,
        queue_factory=queue_factory,
        generator_factory=generator_factory,
        sleep=sleep,
        logger=logger,
        storage_root=tmp_path / "storage",
    )
    engine.dispose()


@pytest.mark.parametrize(
    "errors",
    [
        [ConnectionError("Redis is restarting")],
        [TimeoutError("Redis request timed out")],
        [ConnectionError("disconnected"), TimeoutError("timed out"), ConnectionError("disconnected again")],
    ],
)
def test_main_resumes_generation_after_transient_queue_errors(worker_runtime, errors):
    runtime = worker_runtime
    with runtime.session_scope() as session:
        job = create_job(
            session,
            CreateImageRequest(prompt="A small amber lamp", seed=42, aspect_ratio="1:1", mode="photoreal"),
            runtime.settings,
        )
        job_id = job.id
    runtime.queue.blocking_pop.side_effect = [*errors, job_id, KeyboardInterrupt()]

    worker.main()

    with runtime.session_scope() as session:
        job = session.get(ImageJob, job_id)
        assert job.status == JobStatus.SUCCEEDED
        assert job.attempt_count == 1
        assert (runtime.storage_root / job.storage_key).read_bytes().startswith(b"\x89PNG")
    runtime.queue_factory.assert_called_once()
    runtime.generator_factory.assert_called_once()
    assert runtime.queue.blocking_pop.call_count == len(errors) + 2
    assert runtime.sleep.call_count == len(errors)
    assert all(0 < call.args[0] <= 5 for call in runtime.sleep.call_args_list)
    assert runtime.logger.warning.call_count == len(errors)
    runtime.queue.close.assert_called_once()


def test_main_keeps_empty_and_unclaimable_items_without_retry_delay(worker_runtime):
    runtime = worker_runtime
    runtime.queue.blocking_pop.side_effect = [None, "missing-job", KeyboardInterrupt()]

    worker.main()

    assert runtime.queue.blocking_pop.call_count == 3
    runtime.sleep.assert_not_called()
    runtime.generator_factory.assert_called_once()
    runtime.queue.close.assert_called_once()


def test_main_can_stop_during_queue_retry_wait(worker_runtime):
    runtime = worker_runtime
    runtime.queue.blocking_pop.side_effect = ConnectionError("Redis is restarting")
    runtime.sleep.side_effect = KeyboardInterrupt()

    worker.main()

    runtime.queue.blocking_pop.assert_called_once()
    runtime.sleep.assert_called_once()
    runtime.queue.close.assert_called_once()


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("unexpected failure"),
        ResponseError("invalid Redis command"),
        AuthenticationError("invalid credentials"),
        AuthorizationError("insufficient permissions"),
    ],
)
def test_main_propagates_permanent_and_unexpected_queue_errors(worker_runtime, error):
    runtime = worker_runtime
    runtime.queue.blocking_pop.side_effect = error

    with pytest.raises(type(error), match=str(error)):
        worker.main()

    runtime.queue.blocking_pop.assert_called_once()
    runtime.sleep.assert_not_called()
    runtime.queue.close.assert_called_once()
