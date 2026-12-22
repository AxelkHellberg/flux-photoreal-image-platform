from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest


@pytest.fixture
def cache_sync():
    script = Path(__file__).resolve().parents[3] / "infra/scripts/sync_s3_directory.py"
    spec = importlib.util.spec_from_file_location("cache_sync_force", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeS3Client:
    def __init__(self, objects: dict[str, bytes]):
        self.objects = dict(objects)
        self.transfers: list[str] = []

    def list_objects_v2(self, **kwargs):
        assert kwargs["Bucket"] == "test-bucket"
        return {
            "Contents": [
                {"Key": key, "Size": len(payload)}
                for key, payload in self.objects.items()
                if key.startswith(kwargs["Prefix"])
            ]
        }

    def upload_file(self, path, bucket, key):
        assert bucket == "test-bucket"
        self.objects[key] = Path(path).read_bytes()
        self.transfers.append(key)

    def download_file(self, bucket, key, path):
        assert bucket == "test-bucket"
        Path(path).write_bytes(self.objects[key])
        self.transfers.append(key)


def write_files(root: Path, files: dict[str, bytes]) -> None:
    for name, payload in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)


def run_main(cache_sync, monkeypatch, root, client, direction, *, force=False):
    monkeypatch.setattr(cache_sync, "build_client", lambda **kwargs: client)
    arguments = [
        "sync_s3_directory.py",
        direction,
        "--local-root",
        str(root),
        "--bucket",
        "test-bucket",
        "--prefix",
        "cache",
        "--access-key-id",
        "local-test",
        "--secret-access-key",
        "local-test",
    ]
    if force:
        arguments.append("--force")
    monkeypatch.setattr(sys, "argv", arguments)
    return cache_sync.main()


@pytest.mark.parametrize("direction", ["upload", "download"])
@pytest.mark.parametrize("force", [False, True])
def test_main_transfers_same_size_changes_only_when_forced(
    cache_sync,
    monkeypatch,
    tmp_path,
    capsys,
    direction,
    force,
):
    source = {
        "same.json": b'{"v":2}',
        "nested/changed.bin": b"longer bytes",
        "new.bin": b"",
    }
    destination = {
        "same.json": b'{"v":1}',
        "nested/changed.bin": b"x",
        "keep.bin": b"keep",
    }
    if direction == "upload":
        write_files(tmp_path, source)
        client = FakeS3Client({f"cache/{name}": payload for name, payload in destination.items()})
    else:
        write_files(tmp_path, destination)
        client = FakeS3Client({f"cache/{name}": payload for name, payload in source.items()})

    assert run_main(cache_sync, monkeypatch, tmp_path, client, direction, force=force) == 0

    expected = {**destination, **source}
    if not force:
        expected["same.json"] = destination["same.json"]
    if direction == "upload":
        assert client.objects == {f"cache/{name}": payload for name, payload in expected.items()}
    else:
        assert {
            path.relative_to(tmp_path).as_posix(): path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()
        } == expected
    expected_transfers = {"cache/nested/changed.bin", "cache/new.bin"}
    if force:
        expected_transfers.add("cache/same.json")
    assert set(client.transfers) == expected_transfers
    verb = "uploaded" if direction == "upload" else "downloaded"
    assert capsys.readouterr().out == f"{verb}={3 if force else 2} skipped={0 if force else 1}\n"


@pytest.mark.parametrize("direction", ["upload", "download"])
def test_python_api_can_force_a_same_size_transfer(cache_sync, tmp_path, direction):
    write_files(tmp_path, {"config.json": b'{"v":2}'})
    client = FakeS3Client({"cache/config.json": b'{"v":1}'})
    operation = cache_sync.upload_directory if direction == "upload" else cache_sync.download_directory

    assert operation(client, "test-bucket", "cache", tmp_path, force=True) == (1, 0)

    assert (tmp_path / "config.json").read_bytes() == client.objects["cache/config.json"]
    assert client.transfers == ["cache/config.json"]


@pytest.mark.parametrize("direction", ["upload", "download"])
def test_main_propagates_forced_transfer_errors(cache_sync, monkeypatch, tmp_path, capsys, direction):
    write_files(tmp_path, {"config.json": b'{"v":2}'})
    client = FakeS3Client({"cache/config.json": b'{"v":1}'})

    def fail_transfer(*args):
        raise OSError("transfer interrupted")

    method = "upload_file" if direction == "upload" else "download_file"
    monkeypatch.setattr(client, method, fail_transfer)

    with pytest.raises(OSError, match="transfer interrupted"):
        run_main(cache_sync, monkeypatch, tmp_path, client, direction, force=True)

    assert capsys.readouterr().out == ""
    assert (tmp_path / "config.json").read_bytes() == b'{"v":2}'
    assert client.objects["cache/config.json"] == b'{"v":1}'


@pytest.mark.parametrize("direction", ["upload", "download"])
def test_force_with_no_selected_files_does_not_delete_files(
    cache_sync,
    monkeypatch,
    tmp_path,
    capsys,
    direction,
):
    client = FakeS3Client({"other/keep.bin": b"remote"})
    if direction == "download":
        write_files(tmp_path, {"keep.bin": b"local"})

    assert run_main(cache_sync, monkeypatch, tmp_path, client, direction, force=True) == 0

    assert client.transfers == []
    assert client.objects == {"other/keep.bin": b"remote"}
    if direction == "download":
        assert (tmp_path / "keep.bin").read_bytes() == b"local"
    verb = "uploaded" if direction == "upload" else "downloaded"
    assert capsys.readouterr().out == f"{verb}=0 skipped=0\n"
