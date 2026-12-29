from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from image_platform_shared.config import Settings
from image_platform_shared.database import Base
from image_platform_shared.enums import AspectRatioPreset, GenerationMode, JobStatus
from image_platform_shared.generators.base import GenerationRequest
from image_platform_shared.generators.flux import FluxImageGeneratorAdapter
from image_platform_shared.jobs import claim_job, create_job
from image_platform_shared.schemas import CreateImageRequest
from image_platform_worker import main as worker
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


@pytest.mark.parametrize("model_id", [None, "", "a/different-model"])
@pytest.mark.parametrize("input_image_bytes", [None, b"reference-image"])
@pytest.mark.parametrize("cached", [False, True])
def test_rejects_unmatched_model_before_pipeline_use(monkeypatch, model_id, input_image_bytes, cached):
    adapter = FluxImageGeneratorAdapter(Settings(hf_token="hf_test"))
    if cached:
        adapter._pipeline = object()
        adapter._pipeline_kind = "img2img" if input_image_bytes else "text2img"

    def unexpected_pipeline_use(kind):
        pytest.fail("An invalid queued model must not load or reuse a pipeline")

    monkeypatch.setattr(adapter, "_ensure_pipeline", unexpected_pipeline_use)
    request = GenerationRequest(
        job_id="job-mismatched-model",
        prompt="Studio photograph of a teapot",
        negative_prompt="",
        width=1024,
        height=1024,
        seed=42,
        mode=GenerationMode.PHOTOREAL,
        generation_params={} if model_id is None else {"model_id": model_id},
        input_image_bytes=input_image_bytes,
    )
    progress = []

    with pytest.raises(ValueError, match="model_id.*configured worker model"):
        adapter.generate(request, on_progress=lambda *marker: progress.append(marker))

    assert progress == []


def test_worker_records_model_mismatch_without_uploading_a_result(monkeypatch):
    settings = Settings(hf_token="hf_test", heartbeat_interval_seconds=3600)
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    @contextmanager
    def session_scope():
        with factory.begin() as session:
            yield session

    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(worker, "session_scope", session_scope)
    with session_scope() as session:
        job = create_job(
            session,
            CreateImageRequest(
                prompt="Studio photograph of a teapot",
                aspect_ratio=AspectRatioPreset.SQUARE,
                mode=GenerationMode.PHOTOREAL,
            ),
            Settings(flux_model_id="a/different-model"),
        )
        claimed = claim_job(session, job.id, "worker-test")
        assert claimed is not None

    uploads = []
    storage = SimpleNamespace(bucket_name=None, put_bytes=lambda *args: uploads.append(args))
    adapter = FluxImageGeneratorAdapter(settings)

    def blocked_pipeline_load(kind):
        raise RuntimeError("Pipeline loading is forbidden in this test")

    monkeypatch.setattr(adapter, "_ensure_pipeline", blocked_pipeline_load)
    try:
        worker.process_job(claimed, adapter, storage, enhancer=None)
        with session_scope() as session:
            job = session.get(type(job), job.id)
            assert job.status == JobStatus.FAILED
            assert job.error_code == "generation_failed"
            assert "configured worker model" in job.error_message
            assert job.storage_key is None
        assert uploads == []
    finally:
        engine.dispose()
