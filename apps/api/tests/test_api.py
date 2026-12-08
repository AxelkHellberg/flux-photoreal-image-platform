from __future__ import annotations

import base64
from io import BytesIO

import pytest
from image_platform_shared.enums import JobStatus
from image_platform_shared.jobs import mark_success
from image_platform_shared.models import ImageJob
from PIL import Image
from sqlalchemy.orm import Session


@pytest.mark.parametrize("prompt", ["", " ", "\t\r\n", "\u00a0", "\u2003"])
def test_blank_prompt_does_not_create_or_queue_a_job(client, session_factory, prompt):
    test_client, queue = client

    response = test_client.post(
        "/v1/images",
        json={"prompt": prompt, "aspect_ratio": "1:1", "mode": "photoreal"},
    )

    assert response.status_code == 422
    assert queue.items == []
    with session_factory() as session:
        assert session.query(ImageJob).count() == 0


@pytest.mark.parametrize("prompt", ["  A portrait  ", "A studio\nportrait\twith soft light", "\u00a0Caf\u00e9\u00a0"])
def test_nonblank_prompt_preserves_literal_text(client, prompt):
    test_client, queue = client

    response = test_client.post(
        "/v1/images",
        json={"prompt": prompt, "negative_prompt": "", "aspect_ratio": "1:1", "mode": "photoreal"},
    )

    assert response.status_code == 202
    body = response.json()
    assert body["prompt_original"] == prompt
    assert body["prompt_final"] == prompt
    assert body["negative_prompt"] == ""
    assert queue.items == [body["id"]]


def test_retry_legacy_blank_prompt_returns_client_error(client, session_factory):
    test_client, queue = client
    created = test_client.post(
        "/v1/images",
        json={"prompt": "Original prompt", "aspect_ratio": "1:1", "mode": "photoreal"},
    ).json()
    with session_factory() as session:
        job = session.get(ImageJob, created["id"])
        job.prompt_original = " \t\n"
        session.commit()

    response = test_client.post(f"/v1/images/{created['id']}/retry", json={"seed_strategy": "same"})

    assert response.status_code == 422
    assert queue.items == [created["id"]]
    with session_factory() as session:
        assert session.query(ImageJob).count() == 1


def test_create_image_queues_job(client):
    test_client, queue = client

    response = test_client.post(
        "/v1/images",
        json={
            "prompt": "Studio portrait of a chrome teapot in sunlight",
            "negative_prompt": "blurry",
            "aspect_ratio": "1:1",
            "mode": "photoreal",
            "seed": 123,
            "auto_enhance_prompt": False,
        },
    )

    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "queued"
    assert queue.items == [body["id"]]


def test_result_download_returns_binary(client, session_factory, storage_backend):
    test_client, _ = client
    create_response = test_client.post(
        "/v1/images",
        json={
            "prompt": "Architectural photo of a brutalist library",
            "negative_prompt": "low quality",
            "aspect_ratio": "1:1",
            "mode": "photoreal",
            "seed": 777,
            "auto_enhance_prompt": False,
        },
    )
    job_id = create_response.json()["id"]

    session: Session = session_factory()
    job = session.get(ImageJob, job_id)
    job.status = JobStatus.RUNNING
    job.lease_token = "lease-1"
    session.commit()

    storage_path = "images/test/result.png"
    storage_backend.put_bytes(storage_path, b"png-bytes", "image/png")
    mark_success(
        session,
        job_id,
        "lease-1",
        storage_bucket=None,
        storage_key=storage_path,
        mime_type="image/png",
        generation_params={"model_name": "stub"},
    )
    session.commit()
    session.close()

    result = test_client.get(f"/v1/images/{job_id}/result")
    assert result.status_code == 200
    assert result.headers["content-type"] == "image/png"
    assert result.content == b"png-bytes"


def test_create_image_persists_input_image_metadata(client, session_factory, storage_backend):
    test_client, queue = client
    source = Image.new("RGB", (128, 96), (10, 20, 30))
    buf = BytesIO()
    source.save(buf, format="PNG")

    response = test_client.post(
        "/v1/images",
        json={
            "prompt": "Use this composition as a base",
            "negative_prompt": "blurry",
            "aspect_ratio": "4:5",
            "mode": "photoreal",
            "seed": 123,
            "auto_enhance_prompt": False,
            "input_image_base64": base64.b64encode(buf.getvalue()).decode("utf-8"),
            "input_image_mime_type": "image/png",
            "input_image_strength": 0.55,
        },
    )

    assert response.status_code == 202
    body = response.json()
    assert queue.items == [body["id"]]
    assert body["generation_params"]["input_image_enabled"] is True
    assert body["generation_params"]["input_image_strength"] == 0.55
    assert body["generation_params"]["input_image_key"] == f"images/{body['id']}/input.png"

    stored = storage_backend.get_bytes(f"images/{body['id']}/input.png")
    assert stored.startswith(b"\x89PNG")
