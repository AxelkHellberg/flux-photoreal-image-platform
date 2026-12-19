from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "infra/scripts/sync_s3_directory.py"


@pytest.fixture
def sync_script():
    spec = importlib.util.spec_from_file_location("sync_s3_upload_source", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeS3Client:
    def __init__(self):
        self.objects: dict[str, bytes] = {}

    def list_objects_v2(self, **kwargs):
        return {
            "Contents": [
                {"Key": key, "Size": len(payload)}
                for key, payload in self.objects.items()
                if key.startswith(kwargs["Prefix"])
            ]
        }

    def upload_file(self, filename, bucket, key):
        self.objects[key] = Path(filename).read_bytes()

    def download_file(self, bucket, key, filename):
        Path(filename).write_bytes(self.objects[key])


def set_cli_args(monkeypatch, direction, root):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            str(SCRIPT),
            direction,
            "--local-root",
            str(root),
            "--bucket",
            "test-bucket",
            "--prefix",
            "cache",
            "--access-key-id",
            "fake",
            "--secret-access-key",
            "fake",
        ],
    )


@pytest.mark.parametrize("source_kind", ["missing", "file"])
def test_upload_cli_rejects_invalid_source_before_constructing_client(tmp_path, source_kind):
    source = tmp_path / "source"
    if source_kind == "file":
        source.write_bytes(b"preserve this file")
    command = (
        "import boto3, runpy, sys; "
        "boto3.client = lambda *a, **kw: sys.exit('unexpected S3 client construction'); "
        "sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name='__main__')"
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            command,
            str(SCRIPT),
            "upload",
            "--local-root",
            str(source),
            "--bucket",
            "test-bucket",
            "--access-key-id",
            "fake",
            "--secret-access-key",
            "fake",
        ],
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )

    assert result.returncode != 0
    assert "upload source must be an existing directory" in result.stderr
    assert "unexpected S3 client construction" not in result.stderr
    assert "Traceback" not in result.stderr
    assert result.stdout == ""
    if source_kind == "missing":
        assert not source.exists()
    else:
        assert source.read_bytes() == b"preserve this file"


@pytest.mark.parametrize("populated", [False, True])
def test_upload_accepts_existing_directories(sync_script, monkeypatch, tmp_path, capsys, populated):
    source = tmp_path / "source"
    source.mkdir()
    if populated:
        (source / "weights.bin").write_bytes(b"weights")
    client = FakeS3Client()
    monkeypatch.setattr(sync_script, "build_client", lambda **kwargs: client)
    set_cli_args(monkeypatch, "upload", source)

    assert sync_script.main() == 0

    assert client.objects == ({"cache/weights.bin": b"weights"} if populated else {})
    assert capsys.readouterr().out == f"uploaded={int(populated)} skipped=0\n"


def test_download_creates_missing_destination(sync_script, monkeypatch, tmp_path, capsys):
    destination = tmp_path / "nested" / "destination"
    client = FakeS3Client()
    client.objects["cache/weights.bin"] = b"weights"
    monkeypatch.setattr(sync_script, "build_client", lambda **kwargs: client)
    set_cli_args(monkeypatch, "download", destination)

    assert sync_script.main() == 0

    assert (destination / "weights.bin").read_bytes() == b"weights"
    assert capsys.readouterr().out == "downloaded=1 skipped=0\n"
