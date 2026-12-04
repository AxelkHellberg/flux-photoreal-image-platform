from __future__ import annotations

import base64
from io import BytesIO
from types import SimpleNamespace

import pytest
from image_platform_shared.enums import AspectRatioPreset, GenerationMode, SeedStrategy
from image_platform_shared.generators.base import GenerationRequest
from image_platform_shared.generators.flux import FluxImageGeneratorAdapter
from image_platform_shared.jobs import claim_job, retry_job
from image_platform_shared.models import ImageJob
from PIL import Image


@pytest.mark.parametrize("aspect_ratio", list(AspectRatioPreset))
@pytest.mark.parametrize("with_reference", [False, True], ids=["text2img", "img2img"])
def test_new_and_retried_jobs_preserve_aspect_ratio_through_flux_packing(
    client, session_factory, settings, aspect_ratio, with_reference
):
    test_client, _ = client
    payload = {"prompt": "A mountain lake", "aspect_ratio": aspect_ratio.value, "mode": "photoreal", "seed": 42}
    input_bytes = None
    if with_reference:
        buffer = BytesIO()
        Image.new("RGB", (32, 32)).save(buffer, format="PNG")
        input_bytes = buffer.getvalue()
        payload.update(
            input_image_base64=base64.b64encode(input_bytes).decode("ascii"),
            input_image_mime_type="image/png",
            input_image_strength=0.6,
        )

    response = test_client.post("/v1/images", json=payload)
    assert response.status_code == 202
    body = response.json()

    class PackingPipeline:
        def __call__(self, *, width, height, **kwargs):
            # FLUX compresses images by 8 and packs 2x2 latent patches. Its
            # prepare_latents floors image dimensions to multiples of 16.
            size = (width // 16 * 16, height // 16 * 16)
            if with_reference:
                assert kwargs["image"].size == (width, height)
            return SimpleNamespace(images=[Image.new("RGB", size)])

    adapter = FluxImageGeneratorAdapter(settings)
    adapter._pipeline = PackingPipeline()
    adapter._pipeline_kind = "img2img" if with_reference else "text2img"
    adapter._torch = SimpleNamespace(Generator=lambda device: SimpleNamespace(manual_seed=lambda seed: None))

    with session_factory() as session:
        claimed = claim_job(session, body["id"], "test-worker")
        assert claimed is not None
        job = claimed.job
        assert (job.width, job.height) == (body["width"], body["height"])
        assert (job.generation_params["width"], job.generation_params["height"]) == (job.width, job.height)
        result = adapter.generate(
            GenerationRequest(
                job_id=job.id,
                prompt=job.prompt_final,
                negative_prompt=job.negative_prompt,
                width=job.width,
                height=job.height,
                seed=job.seed,
                mode=GenerationMode(job.mode),
                generation_params=job.generation_params,
                input_image_bytes=input_bytes,
                input_image_strength=0.6 if with_reference else None,
            )
        )
        with Image.open(BytesIO(result.image_bytes)) as image:
            assert image.size == (body["width"], body["height"])
            ratio_width, ratio_height = map(int, aspect_ratio.value.split(":"))
            assert image.width * ratio_height == image.height * ratio_width

        retried = retry_job(session, job, SeedStrategy.SAME, settings)
        assert (retried.width, retried.height) == (job.width, job.height)
        assert (retried.generation_params["width"], retried.generation_params["height"]) == (job.width, job.height)
        assert retried.generation_params["input_image_enabled"] is with_reference


@pytest.mark.parametrize(
    ("aspect_ratio", "old_dimensions", "new_dimensions"),
    [("16:9", (1152, 648), (1280, 720)), ("9:16", (648, 1152), (720, 1280))],
)
def test_retry_uses_aligned_preset_without_changing_existing_job(
    client, session_factory, aspect_ratio, old_dimensions, new_dimensions
):
    test_client, queue = client
    response = test_client.post(
        "/v1/images", json={"prompt": "A mountain lake", "aspect_ratio": aspect_ratio, "mode": "photoreal", "seed": 42}
    )
    assert response.status_code == 202
    job_id = response.json()["id"]
    with session_factory() as session:
        original = session.get(ImageJob, job_id)
        original.width, original.height = old_dimensions
        original.generation_params = {
            **original.generation_params,
            "width": old_dimensions[0],
            "height": old_dimensions[1],
        }
        session.commit()

    response = test_client.post(f"/v1/images/{job_id}/retry", json={"seed_strategy": "same"})
    assert response.status_code == 202
    retried = response.json()
    assert (retried["width"], retried["height"]) == new_dimensions
    assert (retried["generation_params"]["width"], retried["generation_params"]["height"]) == new_dimensions
    assert retried["seed"] == 42
    assert retried["retried_from_job_id"] == job_id
    assert queue.items == [job_id, retried["id"]]
    original = test_client.get(f"/v1/images/{job_id}").json()
    assert (original["width"], original["height"]) == old_dimensions
    assert (original["generation_params"]["width"], original["generation_params"]["height"]) == old_dimensions
