from __future__ import annotations

import importlib.util
import json
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def remote_generate(monkeypatch):
    script = Path(__file__).resolve().parents[3] / "infra/scripts/runpod_generate.py"
    spec = importlib.util.spec_from_file_location("runpod_generate_negative_prompt", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "os", SimpleNamespace(environ={}))
    return module


@pytest.mark.parametrize(
    ("environment_value", "arguments", "expected"),
    [
        (None, [], ""),
        ("", [], ""),
        ("blurry, cartoon", [], "blurry, cartoon"),
        ("blurry, cartoon", ["--negative-prompt", ""], ""),
        ("blurry, cartoon", ["--negative-prompt", "watermark"], "watermark"),
        ("blurry, cartoon", ["--negative-prompt", "  flou, 漫画  "], "  flou, 漫画  "),
    ],
)
def test_negative_prompt_precedence(remote_generate, environment_value, arguments, expected):
    if environment_value is not None:
        remote_generate.os.environ["NEGATIVE_PROMPT"] = environment_value
    environment_before = dict(remote_generate.os.environ)
    args = remote_generate.build_parser().parse_args(
        ["--prompt", "A portrait", "--api-base-url", "http://example.invalid", *arguments]
    )

    payload, _ = remote_generate.resolve_settings(args)

    assert payload["negative_prompt"] == expected
    assert remote_generate.os.environ == environment_before


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [([], "blurry, cartoon"), (["--negative-prompt", ""], ""), (["--negative-prompt", "watermark"], "watermark")],
)
def test_main_sends_and_records_the_selected_negative_prompt(
    remote_generate, monkeypatch, tmp_path, arguments, expected
):
    remote_generate.os.environ["NEGATIVE_PROMPT"] = "blurry, cartoon"
    monkeypatch.chdir(tmp_path)
    output = tmp_path / "result.png"
    monkeypatch.setattr(
        remote_generate.sys,
        "argv",
        [
            "runpod_generate.py",
            "--prompt",
            "A portrait",
            "--api-base-url",
            "http://example.invalid",
            "--output",
            str(output),
            "--no-open",
            *arguments,
        ],
    )
    sent_payloads = []
    job = {
        "id": "job-1",
        "status": "succeeded",
        "progress_percent": 100,
        "progress_stage": "completed",
        "attempt_count": 1,
        "max_attempts": 3,
    }

    def fake_urlopen(request, *, timeout):
        assert timeout == 180
        if request.get_method() == "POST":
            assert request.full_url == "http://example.invalid/v1/images"
            sent_payloads.append(json.loads(request.data))
            payload = json.dumps({"id": "job-1"}).encode()
            content_type = "application/json"
        elif request.full_url.endswith("/result"):
            payload, content_type = b"png-result", "image/png"
        else:
            assert request.full_url == "http://example.invalid/v1/images/job-1"
            payload = json.dumps(job).encode()
            content_type = "application/json"
        response = BytesIO(payload)
        response.headers = {"Content-Type": content_type}
        return response

    monkeypatch.setattr(
        remote_generate,
        "urllib",
        SimpleNamespace(
            request=SimpleNamespace(urlopen=fake_urlopen, Request=remote_generate.urllib.request.Request),
            error=remote_generate.urllib.error,
        ),
    )

    assert remote_generate.main() == 0

    assert sent_payloads[0]["negative_prompt"] == expected
    assert output.read_bytes() == b"png-result"
    metadata = json.loads(output.with_suffix(".json").read_text())
    assert metadata["request"] == sent_payloads[0]
    assert metadata["request"]["negative_prompt"] == expected
