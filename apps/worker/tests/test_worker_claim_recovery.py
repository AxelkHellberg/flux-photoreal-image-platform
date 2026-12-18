from contextlib import contextmanager
from pathlib import Path

import pytest
from image_platform_shared.config import Settings
from image_platform_shared.database import Base
from image_platform_shared.enums import JobStatus
from image_platform_shared.jobs import create_job
from image_platform_shared.models import ImageJob
from image_platform_shared.schemas import CreateImageRequest
from image_platform_worker import main as worker
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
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
        heartbeat_interval_seconds=60,
        worker_poll_timeout_seconds=2,
    )
    engine = create_engine(settings.database_url)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        request = CreateImageRequest(prompt="A sunlit library", seed=12, aspect_ratio="1:1", mode="photoreal")
        job = create_job(session, request, settings)
        session.commit()
        job_id = job.id

    class Queue:
        pops = 0
        closed = False

        def blocking_pop(self, timeout):
            self.pops += 1
            if self.pops == 1:
                return job_id
            raise KeyboardInterrupt

        def close(self):
            self.closed = True

    queue = Queue()
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(worker, "configure_logging", lambda settings: None)
    monkeypatch.setattr(worker, "ImageJobQueue", lambda *args: queue)
    yield settings, factory, queue, job_id
    engine.dispose()


@pytest.mark.parametrize("phase", ["open", "claim", "before-commit", "after-commit"])
@pytest.mark.parametrize("failures", [1, 2])
def test_main_retries_popped_job_until_claim_transaction_is_confirmed(
    monkeypatch, worker_runtime, phase, failures
):
    settings, factory, queue, job_id = worker_runtime
    attempts = []
    waits = []

    @contextmanager
    def session_scope():
        with factory() as session:
            attempts.append(session)
            fail = len(attempts) <= failures
            try:
                if fail and phase == "open":
                    raise OperationalError("connect", {}, Exception("database unavailable"))
                yield session
                if fail and phase == "before-commit":
                    raise OperationalError("commit", {}, Exception("database unavailable"))
                session.commit()
                if fail and phase == "after-commit":
                    raise OperationalError("commit", {}, Exception("response lost"))
            except Exception:
                session.rollback()
                raise

    monkeypatch.setattr(worker, "session_scope", session_scope)
    monkeypatch.setattr(worker.time, "sleep", waits.append)
    original_claim_job = worker.claim_job

    def claim_job(*args):
        if phase == "claim" and len(attempts) <= failures:
            raise OperationalError("update", {}, Exception("database unavailable"))
        return original_claim_job(*args)

    monkeypatch.setattr(worker, "claim_job", claim_job)

    worker.main()

    assert queue.closed
    assert queue.pops == 2  # one delivery, then the shutdown signal
    assert waits == [settings.worker_poll_timeout_seconds] * failures
    assert len({id(session) for session in attempts}) == len(attempts)
    with factory() as session:
        job = session.get(ImageJob, job_id)
        assert job.attempt_count == 1
        result = Path(settings.local_storage_root) / f"images/{job_id}/result.png"
        if phase == "after-commit":
            # The first lease was not confirmed: leave recovery to the reaper.
            assert job.status == JobStatus.RUNNING
            assert not result.exists()
        else:
            assert job.status == JobStatus.SUCCEEDED
            assert result.read_bytes().startswith(b"\x89PNG")


def test_main_closes_queue_when_interrupted_during_claim_retry(monkeypatch, worker_runtime):
    _, factory, queue, job_id = worker_runtime

    @contextmanager
    def unavailable():
        raise OperationalError("connect", {}, Exception("database unavailable"))
        yield

    def interrupt(seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(worker, "session_scope", unavailable)
    monkeypatch.setattr(worker.time, "sleep", interrupt)

    worker.main()

    assert queue.closed
    assert queue.pops == 1
    with factory() as session:
        assert session.get(ImageJob, job_id).status == JobStatus.QUEUED


def test_main_does_not_retry_unrelated_claim_errors(monkeypatch, worker_runtime):
    _, _, queue, _ = worker_runtime

    @contextmanager
    def invalid():
        raise ValueError("invalid claim")
        yield

    monkeypatch.setattr(worker, "session_scope", invalid)
    with pytest.raises(ValueError, match="invalid claim"):
        worker.main()
    assert queue.closed
    assert queue.pops == 1
