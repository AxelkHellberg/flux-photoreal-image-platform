from __future__ import annotations

import base64
from io import BytesIO

import pytest
from image_platform_shared.config import Settings
from image_platform_shared.models import ImageJob
from PIL import Image
from pydantic import ValidationError


@pytest.mark.parametrize("value", [-0.1, 1.1, float("nan"), float("inf"), float("-inf")])
def test_invalid_default_input_image_strength_is_rejected(value):
    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None, flux_input_image_strength=value)

    assert error.value.errors()[0]["loc"] == ("flux_input_image_strength",)


@pytest.mark.parametrize("value", ["-0.1", "1.1", "nan", "inf", "-inf"])
def test_invalid_input_image_strength_environment_is_rejected(monkeypatch, value):
    monkeypatch.setenv("FLUX_INPUT_IMAGE_STRENGTH", value)

    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None)

    assert error.value.errors()[0]["loc"] == ("flux_input_image_strength",)


@pytest.mark.parametrize("value", [0.0, 0.6, 1.0])
def test_valid_default_input_image_strength_is_preserved(monkeypatch, value):
    monkeypatch.setenv("FLUX_INPUT_IMAGE_STRENGTH", str(value))

    assert Settings(_env_file=None).flux_input_image_strength == value
    assert Settings(_env_file=None, flux_input_image_strength=value).flux_input_image_strength == value


def test_default_input_image_strength_is_unchanged(monkeypatch):
    monkeypatch.delenv("FLUX_INPUT_IMAGE_STRENGTH", raising=False)

    assert Settings(_env_file=None).flux_input_image_strength == 0.6


@pytest.mark.parametrize(
    "default_strength,override,include_override",
    [
        (0.0, None, False),
        (0.6, None, False),
        (1.0, None, False),
        (0.75, None, False),
        (0.75, None, True),
        (0.75, 0.25, True),
        (0.75, 0.0, True),
    ],
)
def test_image_creation_uses_valid_strength_default_or_override(
    client, settings, session_factory, storage_backend, default_strength, override, include_override
):
    test_client, queue = client
    settings.flux_input_image_strength = default_strength
    image_bytes = BytesIO()
    Image.new("RGB", (2, 2), (10, 20, 30)).save(image_bytes, format="PNG")
    payload = {
        "prompt": "Use the reference composition",
        "aspect_ratio": "1:1",
        "mode": "photoreal",
        "input_image_base64": base64.b64encode(image_bytes.getvalue()).decode("ascii"),
        "input_image_mime_type": "image/png",
    }
    if include_override:
        payload["input_image_strength"] = override

    response = test_client.post("/v1/images", json=payload)

    assert response.status_code == 202
    body = response.json()
    expected_strength = default_strength if override is None else override
    assert body["generation_params"]["input_image_strength"] == expected_strength
    assert queue.items == [body["id"]]
    with session_factory() as session:
        job = session.get(ImageJob, body["id"])
        assert job.generation_params["input_image_strength"] == expected_strength
        assert storage_backend.get_bytes(job.generation_params["input_image_key"]).startswith(b"\x89PNG")
