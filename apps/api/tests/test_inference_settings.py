from __future__ import annotations

import pytest
from image_platform_shared.config import Settings
from image_platform_shared.enums import AspectRatioPreset, GenerationMode
from image_platform_shared.jobs import build_generation_params
from pydantic import ValidationError


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("flux_num_inference_steps", 0),
        ("flux_num_inference_steps", -1),
        ("flux_guidance_scale", float("nan")),
        ("flux_guidance_scale", float("inf")),
        ("flux_guidance_scale", float("-inf")),
    ],
)
@pytest.mark.parametrize("from_environment", [False, True])
def test_invalid_inference_settings_fail_before_jobs_are_created(monkeypatch, field, value, from_environment):
    if from_environment:
        monkeypatch.setenv(field.upper(), str(value))
        values = {}
    else:
        values = {field: value}

    with pytest.raises(ValidationError) as exc_info:
        Settings(_env_file=None, **values)

    assert any(error["loc"] == (field,) for error in exc_info.value.errors())


@pytest.mark.parametrize(("steps", "guidance"), [(1, 0.0), (30, 4.5)])
def test_valid_environment_settings_reach_generation_parameters(monkeypatch, steps, guidance):
    monkeypatch.setenv("FLUX_NUM_INFERENCE_STEPS", str(steps))
    monkeypatch.setenv("FLUX_GUIDANCE_SCALE", str(guidance))

    settings = Settings(_env_file=None)
    params = build_generation_params(GenerationMode.PHOTOREAL, AspectRatioPreset.SQUARE, settings)

    assert params["num_inference_steps"] == steps
    assert params["guidance_scale"] == guidance


def test_inference_defaults_are_preserved(monkeypatch):
    monkeypatch.delenv("FLUX_NUM_INFERENCE_STEPS", raising=False)
    monkeypatch.delenv("FLUX_GUIDANCE_SCALE", raising=False)

    settings = Settings(_env_file=None)

    assert settings.flux_num_inference_steps == 30
    assert settings.flux_guidance_scale == 4.5
