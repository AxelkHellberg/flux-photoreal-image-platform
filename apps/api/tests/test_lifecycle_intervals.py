from __future__ import annotations

import socket
from unittest.mock import Mock

import pytest
from image_platform_api import reaper
from image_platform_shared.config import Settings, get_settings
from image_platform_worker import main as worker
from pydantic import ValidationError

INTERVAL_FIELDS = ("heartbeat_interval_seconds", "reaper_interval_seconds")


@pytest.fixture(autouse=True)
def isolate_lifecycle_settings(monkeypatch):
    for field in INTERVAL_FIELDS:
        monkeypatch.delenv(field.upper(), raising=False)
    get_settings.cache_clear()
    network = Mock(side_effect=AssertionError("Lifecycle settings tests must remain offline"))
    monkeypatch.setattr(socket.socket, "connect", network)
    yield
    get_settings.cache_clear()
    network.assert_not_called()


@pytest.mark.parametrize("field", INTERVAL_FIELDS)
@pytest.mark.parametrize("value", [0, -1])
def test_settings_reject_nonpositive_lifecycle_intervals(field, value):
    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None, **{field: value})

    assert error.value.errors()[0]["loc"] == (field,)


@pytest.mark.parametrize("field", INTERVAL_FIELDS)
@pytest.mark.parametrize("value", ["0", "-1"])
def test_settings_reject_nonpositive_lifecycle_intervals_from_environment(monkeypatch, field, value):
    monkeypatch.setenv(field.upper(), value)

    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None)

    assert error.value.errors()[0]["loc"] == (field,)


def test_lifecycle_interval_defaults_remain_unchanged():
    settings = Settings(_env_file=None)

    assert settings.heartbeat_interval_seconds == 10
    assert settings.reaper_interval_seconds == 15


@pytest.mark.parametrize("field", INTERVAL_FIELDS)
@pytest.mark.parametrize("value", [1, 60])
def test_settings_preserve_positive_lifecycle_intervals(monkeypatch, field, value):
    monkeypatch.setenv(field.upper(), str(value))

    assert getattr(Settings(_env_file=None), field) == value
    assert getattr(Settings(_env_file=None, **{field: value}), field) == value


@pytest.mark.parametrize("service", [worker, reaper], ids=["worker", "reaper"])
@pytest.mark.parametrize("field", INTERVAL_FIELDS)
def test_invalid_lifecycle_intervals_stop_services_before_dependency_initialization(monkeypatch, service, field):
    monkeypatch.setenv(field.upper(), "0")
    queue = Mock(side_effect=AssertionError("Invalid settings reached queue initialization"))
    database = Mock(side_effect=AssertionError("Invalid settings reached database initialization"))
    monkeypatch.setattr(service, "ImageJobQueue", queue)
    monkeypatch.setattr(service, "session_scope", database)

    with pytest.raises(ValidationError):
        service.main()

    queue.assert_not_called()
    database.assert_not_called()
