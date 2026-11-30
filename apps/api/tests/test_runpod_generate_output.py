from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest


@pytest.fixture
def generate_script(monkeypatch, tmp_path):
    script_path = Path(__file__).resolve().parents[3] / "infra/scripts/runpod_generate.py"
    spec = importlib.util.spec_from_file_location("runpod_generate_output", script_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    for key in (
        "OUTPUT",
        "REMOTE_OUTPUT_DIR",
        "REMOTE_GENERATE_API_BASE_URL",
        "NEXT_PUBLIC_API_BASE_URL",
        "REMOTE_GENERATE_TIMEOUT_SECONDS",
        "REMOTE_GENERATE_POLL_INTERVAL_SECONDS",
        "INPUT_IMAGE",
        "INPUT_IMAGE_STRENGTH",
        "SEED",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PROMPT", "A quiet garden")
    monkeypatch.setenv("PUBLIC_API_BASE_URL", "http://unused.invalid")
    monkeypatch.chdir(tmp_path)
    return module


def test_output_environment_selects_custom_png_path(generate_script, monkeypatch, tmp_path):
    monkeypatch.setenv("OUTPUT", "selected/garden.png")

    payload, settings = generate_script.resolve_settings(generate_script.build_parser().parse_args([]))

    assert settings["output"] == "selected/garden.png"
    assert generate_script.resolve_output_path(payload, settings, {}) == tmp_path / "selected/garden.png"


def test_explicit_output_takes_precedence_over_environment(generate_script, monkeypatch, tmp_path):
    monkeypatch.setenv("OUTPUT", "environment/garden.png")
    args = generate_script.build_parser().parse_args(["--output", "cli/garden.png"])

    payload, settings = generate_script.resolve_settings(args)

    assert settings["output"] == "cli/garden.png"
    assert generate_script.resolve_output_path(payload, settings, {}) == tmp_path / "cli/garden.png"


@pytest.mark.parametrize("output", [None, ""])
def test_empty_or_unset_output_keeps_generated_filename(generate_script, monkeypatch, tmp_path, output):
    if output is not None:
        monkeypatch.setenv("OUTPUT", output)
    args = generate_script.build_parser().parse_args(["--output-dir", "generated"])

    payload, settings = generate_script.resolve_settings(args)
    path = generate_script.resolve_output_path(payload, settings, {"job_id": "12345678-rest"})

    assert not settings["output"]
    assert path.parent == tmp_path / "generated"
    assert path.name.endswith("-12345678-a-quiet-garden.png")


def test_main_saves_image_and_metadata_at_environment_output(generate_script, monkeypatch, tmp_path):
    monkeypatch.setenv("OUTPUT", "selected/garden.png")
    monkeypatch.setattr("sys.argv", ["runpod_generate.py", "--no-open"])
    image_bytes = b"offline image response"
    metadata = {"job_id": "offline-job", "content_type": "image/png"}
    calls = []

    def fake_poll_job(payload, settings):
        calls.append(payload)
        return image_bytes, metadata

    monkeypatch.setattr(generate_script, "poll_job", fake_poll_job)

    assert generate_script.main() == 0

    output_path = tmp_path / "selected/garden.png"
    assert output_path.read_bytes() == image_bytes
    saved = json.loads(output_path.with_suffix(".json").read_text(encoding="utf-8"))
    assert saved["output_path"] == str(output_path)
    assert saved["request"] == calls[0]
    assert saved["result"] == metadata
    assert len(calls) == 1
    assert not (tmp_path / "outputs").exists()
