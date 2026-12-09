from __future__ import annotations

import importlib.util
import json
from datetime import datetime
from pathlib import Path

import pytest


@pytest.fixture
def generate_script(monkeypatch, tmp_path):
    script_path = Path(__file__).resolve().parents[3] / "infra/scripts/runpod_generate.py"
    spec = importlib.util.spec_from_file_location("runpod_generate_source_preservation", script_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for key in (
        "PROMPT",
        "NEGATIVE_PROMPT",
        "ASPECT_RATIO",
        "MODE",
        "SEED",
        "INPUT_IMAGE",
        "INPUT_IMAGE_STRENGTH",
        "OUTPUT",
        "REMOTE_OUTPUT_DIR",
        "PUBLIC_API_BASE_URL",
        "REMOTE_GENERATE_API_BASE_URL",
        "NEXT_PUBLIC_API_BASE_URL",
        "REMOTE_GENERATE_TIMEOUT_SECONDS",
        "REMOTE_GENERATE_POLL_INTERVAL_SECONDS",
        "AUTO_ENHANCE_PROMPT",
        "OPEN_GENERATED_IMAGE",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PROMPT", "A quiet garden")
    monkeypatch.setenv("PUBLIC_API_BASE_URL", "http://unused.invalid")
    monkeypatch.chdir(tmp_path)
    return module


@pytest.mark.parametrize("control", ["cli", "environment"])
@pytest.mark.parametrize("artifact", ["image", "metadata"])
@pytest.mark.parametrize("alias", ["same", "normalized", "symlink", "parent_symlink", "hardlink"])
def test_main_rejects_reference_collisions_before_polling(
    generate_script, monkeypatch, tmp_path, control, artifact, alias
):
    reference = tmp_path / ("reference.png" if artifact == "image" else "reference.json")
    original = b"original reference image"
    reference.write_bytes(original)
    target = reference
    if alias == "normalized":
        (tmp_path / "nested").mkdir()
        target = tmp_path / "nested" / ".." / reference.name
    elif alias in {"symlink", "hardlink"}:
        target = tmp_path / ("alias.png" if artifact == "image" else "alias.json")
        if alias == "symlink":
            target.symlink_to(reference)
        else:
            target.hardlink_to(reference)
    elif alias == "parent_symlink":
        linked = tmp_path / "linked"
        linked.symlink_to(tmp_path, target_is_directory=True)
        target = linked / reference.name

    output = target if artifact == "image" else target.with_suffix(".png")
    argv = ["runpod_generate.py", "--input-image", str(reference), "--no-open"]
    if control == "cli":
        argv.extend(["--output", str(output)])
    else:
        monkeypatch.setenv("OUTPUT", str(output))
    monkeypatch.setattr("sys.argv", argv)
    calls = []

    def fake_poll(payload, settings):
        calls.append(payload)
        return b"generated image", {"job_id": "offline-job"}

    monkeypatch.setattr(generate_script, "poll_job", fake_poll)

    with pytest.raises(ValueError, match="reference image"):
        generate_script.main()

    assert calls == []
    assert reference.read_bytes() == original
    if artifact == "metadata":
        assert not output.exists()


@pytest.mark.parametrize("artifact", ["image", "metadata"])
def test_main_checks_generated_names_before_writing(generate_script, monkeypatch, tmp_path, artifact):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls):
            return cls(2026, 12, 9, 9, 0, 0)

    monkeypatch.setattr(generate_script, "datetime", FixedDatetime)
    reference = tmp_path / ("20261209-090000-offline--a-quiet-garden." + ("png" if artifact == "image" else "json"))
    original = b"original reference image"
    reference.write_bytes(original)
    monkeypatch.setattr(
        "sys.argv", ["runpod_generate.py", "--input-image", str(reference), "--output-dir", ".", "--no-open"]
    )
    monkeypatch.setattr(generate_script, "poll_job", lambda *_: (b"generated", {"job_id": "offline-job"}))

    with pytest.raises(ValueError, match="reference image"):
        generate_script.main()

    assert reference.read_bytes() == original
    if artifact == "metadata":
        assert not reference.with_suffix(".png").exists()


@pytest.mark.parametrize("artifact", ["image", "metadata"])
def test_main_rechecks_aliases_after_polling(generate_script, monkeypatch, tmp_path, artifact):
    reference = tmp_path / "reference.png"
    original = b"original reference image"
    reference.write_bytes(original)
    output = tmp_path / "result.png"
    target = output if artifact == "image" else output.with_suffix(".json")
    monkeypatch.setattr(
        "sys.argv", ["runpod_generate.py", "--input-image", str(reference), "--output", str(output), "--no-open"]
    )

    def fake_poll(*_):
        target.symlink_to(reference)
        return b"generated", {"job_id": "offline-job"}

    monkeypatch.setattr(generate_script, "poll_job", fake_poll)

    with pytest.raises(ValueError, match="reference image"):
        generate_script.main()

    assert reference.read_bytes() == original
    if artifact == "metadata":
        assert not output.exists()


@pytest.mark.parametrize("has_reference", [False, True])
def test_main_keeps_distinct_image_and_metadata_outputs(generate_script, monkeypatch, tmp_path, has_reference):
    reference = tmp_path / "reference.png"
    original = b"original reference image"
    reference.write_bytes(original)
    output = tmp_path / "selected" / "result.jpeg"
    argv = ["runpod_generate.py", "--output", str(output), "--no-open"]
    if has_reference:
        argv.extend(["--input-image", str(reference)])
    monkeypatch.setattr("sys.argv", argv)
    monkeypatch.setattr(generate_script, "poll_job", lambda *_: (b"generated", {"job_id": "offline-job"}))

    assert generate_script.main() == 0

    output = output.with_suffix(".png")
    assert output.read_bytes() == b"generated"
    saved = json.loads(output.with_suffix(".json").read_text(encoding="utf-8"))
    assert saved["result"]["job_id"] == "offline-job"
    assert reference.read_bytes() == original
