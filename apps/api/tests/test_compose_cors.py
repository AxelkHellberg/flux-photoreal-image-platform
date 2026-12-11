from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
PREFLIGHT = """
import json
import os
import sys

config = json.load(sys.stdin)
os.environ["CORS_ORIGINS"] = config["cors_origins"]
from fastapi.testclient import TestClient
from image_platform_api.main import app

with TestClient(app) as client:
    response = client.options(
        "/v1/images",
        headers={
            "Origin": config["origin"],
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
print(json.dumps({
    "status": response.status_code,
    "allow_origin": response.headers.get("access-control-allow-origin"),
}))
"""


@pytest.fixture(scope="module")
def compose():
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("Docker Compose is required to validate the rendered development configuration")
    version = subprocess.run([docker, "compose", "version"], capture_output=True, timeout=10)
    if version.returncode:
        pytest.skip("Docker Compose is required to validate the rendered development configuration")
    return [docker, "compose"]


def rendered_config(compose, tmp_path, filename, *, example_env=False, cors_origins=None):
    env_file = tmp_path / "compose.env"
    env_file.write_text((ROOT / ".env.example").read_text() if example_env else "")
    env = {key: value for key, value in os.environ.items() if key != "CORS_ORIGINS"}
    env.update(
        POSTGRES_PASSWORD="test-password",
        S3_ENDPOINT_URL="http://storage.invalid",
        S3_BUCKET="test-bucket",
        S3_ACCESS_KEY_ID="test-key",
        S3_SECRET_ACCESS_KEY="test-secret",
    )
    if cors_origins is not None:
        env["CORS_ORIGINS"] = cors_origins
    result = subprocess.run(
        [*compose, "--env-file", str(env_file), "-f", str(ROOT / filename), "config", "--format", "json"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    return json.loads(result.stdout)["services"]


def preflight(cors_origins, origin, tmp_path):
    env = dict(os.environ, STORAGE_BACKEND="local", LOCAL_STORAGE_ROOT=str(tmp_path / "storage"))
    result = subprocess.run(
        [sys.executable, "-c", PREFLIGHT],
        cwd=ROOT,
        env=env,
        input=json.dumps({"cors_origins": cors_origins, "origin": origin}),
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    return json.loads(result.stdout.splitlines()[-1])


@pytest.mark.parametrize("filename", ["docker-compose.yml", "docker-compose.local.yml"])
@pytest.mark.parametrize("example_env", [False, True], ids=["defaults", "documented-env"])
def test_compose_api_accepts_published_web_origin(compose, tmp_path, filename, example_env):
    services = rendered_config(compose, tmp_path, filename, example_env=example_env)
    web_port = services["web"]["ports"][0]["published"]
    origin = f"http://localhost:{web_port}"
    response = preflight(services["api"]["environment"]["CORS_ORIGINS"], origin, tmp_path)
    assert response == {"status": 200, "allow_origin": origin}


@pytest.mark.parametrize("filename", ["docker-compose.yml", "docker-compose.local.yml"])
def test_compose_preserves_explicit_cors_origins(compose, tmp_path, filename):
    origins = ["http://127.0.0.1:13000", "http://localhost:3000"]
    services = rendered_config(compose, tmp_path, filename, example_env=True, cors_origins=",".join(origins))
    configured = services["api"]["environment"]["CORS_ORIGINS"]
    for origin in origins:
        assert preflight(configured, origin, tmp_path) == {"status": 200, "allow_origin": origin}
    assert preflight(configured, "http://localhost:13000", tmp_path) == {"status": 400, "allow_origin": None}
