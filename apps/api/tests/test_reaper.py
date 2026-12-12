from contextlib import contextmanager
from unittest.mock import Mock

import pytest
from image_platform_api import reaper
from image_platform_shared import database
from image_platform_shared.config import Settings
from image_platform_shared.jobs import ReaperOutcome
from sqlalchemy.exc import OperationalError


def configure_reaper(monkeypatch):
    settings = Settings(reaper_interval_seconds=7)
    queue = Mock()
    logger = Mock()
    sleep = Mock(side_effect=[None, KeyboardInterrupt])
    monkeypatch.setattr(reaper, "get_settings", lambda: settings)
    monkeypatch.setattr(reaper, "configure_logging", Mock())
    monkeypatch.setattr(reaper, "ImageJobQueue", Mock(return_value=queue))
    monkeypatch.setattr(reaper, "logger", logger)
    monkeypatch.setattr(reaper.time, "sleep", sleep)
    return settings, queue, logger, sleep


def database_error():
    return OperationalError("SELECT image_jobs", {}, RuntimeError("temporary database outage"))


def test_main_recovers_after_a_transient_database_failure(monkeypatch):
    settings, queue, logger, sleep = configure_reaper(monkeypatch)
    sessions = []

    @contextmanager
    def session_scope():
        session = object()
        sessions.append(session)
        if len(sessions) == 1:
            raise database_error()
        yield session

    reap = Mock(return_value=ReaperOutcome(requeued_job_ids=["job-a"], failed_job_ids=["job-b"]))
    monkeypatch.setattr(reaper, "session_scope", session_scope)
    monkeypatch.setattr(reaper, "requeue_stale_jobs", reap)

    with pytest.raises(KeyboardInterrupt):
        reaper.main()

    assert len(sessions) == 2
    reap.assert_called_once_with(sessions[1], settings)
    queue.enqueue.assert_called_once_with("job-a")
    logger.exception.assert_called_once_with("reaper.database_error")
    logger.info.assert_any_call("reaper.cycle", requeued_job_ids=["job-a"], failed_job_ids=["job-b"])
    assert [call.args for call in sleep.call_args_list] == [(7,), (7,)]
    queue.close.assert_called_once_with()


def test_main_paces_repeated_database_failures_without_publishing_jobs(monkeypatch):
    _, queue, logger, sleep = configure_reaper(monkeypatch)

    @contextmanager
    def session_scope():
        raise database_error()
        yield  # pragma: no cover

    reap = Mock()
    monkeypatch.setattr(reaper, "session_scope", session_scope)
    monkeypatch.setattr(reaper, "requeue_stale_jobs", reap)

    with pytest.raises(KeyboardInterrupt):
        reaper.main()

    assert logger.exception.call_count == 2
    assert [call.args for call in sleep.call_args_list] == [(7,), (7,)]
    reap.assert_not_called()
    queue.enqueue.assert_not_called()
    queue.close.assert_called_once_with()


def test_main_rolls_back_failed_commit_and_recovers_with_a_fresh_session(monkeypatch):
    settings, queue, logger, sleep = configure_reaper(monkeypatch)
    failed_session = Mock()
    failed_session.commit.side_effect = database_error()
    recovered_session = Mock()
    session_factory = Mock(side_effect=[failed_session, recovered_session])
    monkeypatch.setattr(database, "get_session_factory", lambda: session_factory)
    reap = Mock(
        side_effect=[
            ReaperOutcome(requeued_job_ids=["uncommitted-job"], failed_job_ids=[]),
            ReaperOutcome(requeued_job_ids=["recovered-job"], failed_job_ids=[]),
        ]
    )
    monkeypatch.setattr(reaper, "requeue_stale_jobs", reap)

    with pytest.raises(KeyboardInterrupt):
        reaper.main()

    assert [call.args for call in reap.call_args_list] == [
        (failed_session, settings),
        (recovered_session, settings),
    ]
    failed_session.commit.assert_called_once_with()
    failed_session.rollback.assert_called_once_with()
    failed_session.close.assert_called_once_with()
    recovered_session.commit.assert_called_once_with()
    recovered_session.rollback.assert_not_called()
    recovered_session.close.assert_called_once_with()
    queue.enqueue.assert_called_once_with("recovered-job")
    logger.exception.assert_called_once_with("reaper.database_error")
    assert [call.args for call in sleep.call_args_list] == [(7,), (7,)]
    queue.close.assert_called_once_with()


def test_main_preserves_unexpected_errors_and_closes_the_queue(monkeypatch):
    _, queue, logger, sleep = configure_reaper(monkeypatch)

    @contextmanager
    def session_scope():
        yield object()

    error = RuntimeError("unexpected reaper failure")
    monkeypatch.setattr(reaper, "session_scope", session_scope)
    monkeypatch.setattr(reaper, "requeue_stale_jobs", Mock(side_effect=error))

    with pytest.raises(RuntimeError) as caught:
        reaper.main()

    assert caught.value is error
    logger.exception.assert_not_called()
    sleep.assert_not_called()
    queue.enqueue.assert_not_called()
    queue.close.assert_called_once_with()
