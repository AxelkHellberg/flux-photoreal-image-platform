from __future__ import annotations

import sys
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from image_platform_shared.config import Settings
from image_platform_shared.generators.flux import FluxImageGeneratorAdapter


@pytest.fixture
def pipeline_runtime(monkeypatch):
    state = SimpleNamespace(
        cuda_available=True,
        offload_error=None,
        pipelines=[],
        current_device=0,
        bf16_support={0: True, 1: False},
        bf16_probes=[],
        bf16_error=None,
        device_contexts=[],
    )

    class FakeCuda:
        @staticmethod
        def is_available():
            return state.cuda_available

        @staticmethod
        def is_bf16_supported():
            state.bf16_probes.append(state.current_device)
            if state.bf16_error is not None:
                raise state.bf16_error
            return state.bf16_support[state.current_device]

        @staticmethod
        @contextmanager
        def device(device):
            previous_device = state.current_device
            state.current_device = int(device.split(":", 1)[1]) if ":" in device else previous_device
            state.device_contexts.append(device)
            try:
                yield
            finally:
                state.current_device = previous_device

    class FakePipeline:
        def __init__(self):
            self.offload_devices = []
            self.direct_devices = []
            self.execution_device = None

        @classmethod
        def from_pretrained(cls, *args, **kwargs):
            pipeline = cls()
            pipeline.dtype = kwargs["torch_dtype"]
            pipeline.current_device_at_load = state.current_device
            state.pipelines.append(pipeline)
            return pipeline

        def enable_model_cpu_offload(self, gpu_id=None, device=None):
            self.offload_devices.append(device)
            if state.offload_error is not None:
                raise state.offload_error
            # Diffusers defaults an unspecified CUDA device index to zero.
            self.execution_device = device if device and ":" in device else "cuda:0"

        def to(self, device):
            self.direct_devices.append(device)
            self.execution_device = device
            return self

    class FakeImg2ImgPipeline(FakePipeline):
        pass

    monkeypatch.setitem(
        sys.modules,
        "torch",
        SimpleNamespace(
            float32="float32",
            float16="float16",
            bfloat16="bfloat16",
            cuda=FakeCuda(),
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "diffusers",
        SimpleNamespace(FluxPipeline=FakePipeline, FluxImg2ImgPipeline=FakeImg2ImgPipeline),
    )
    monkeypatch.setitem(
        sys.modules,
        "huggingface_hub",
        SimpleNamespace(snapshot_download=lambda **kwargs: kwargs["local_dir"]),
    )
    state.classes = {"text2img": FakePipeline, "img2img": FakeImg2ImgPipeline}
    return state


def make_adapter(tmp_path, *, device, offload=True, dtype="float32"):
    return FluxImageGeneratorAdapter(
        Settings(
            hf_token="hf_test",
            model_cache_dir=str(tmp_path / "cache"),
            flux_dtype=dtype,
            flux_device=device,
            flux_enable_model_cpu_offload=offload,
        )
    )


@pytest.mark.parametrize("kind", ["text2img", "img2img"])
@pytest.mark.parametrize("device", ["cuda", "cuda:0", "cuda:1"])
def test_cpu_offload_runs_on_configured_cuda_device(pipeline_runtime, tmp_path, kind, device):
    adapter = make_adapter(tmp_path, device=device)

    pipeline = adapter._ensure_pipeline(kind)

    assert type(pipeline) is pipeline_runtime.classes[kind]
    assert pipeline.execution_device == ("cuda:0" if device == "cuda" else device)
    assert pipeline.offload_devices == [device]
    assert pipeline.direct_devices == []
    assert adapter._ensure_pipeline(kind) is pipeline
    assert pipeline_runtime.pipelines == [pipeline]


@pytest.mark.parametrize("kind", ["text2img", "img2img"])
@pytest.mark.parametrize("device,offload", [("cpu", True), ("cuda:1", False)])
def test_direct_placement_preserves_configured_device(pipeline_runtime, tmp_path, kind, device, offload):
    adapter = make_adapter(tmp_path, device=device, offload=offload)

    pipeline = adapter._ensure_pipeline(kind)

    assert pipeline.execution_device == device
    assert pipeline.offload_devices == []
    assert pipeline.direct_devices == [device]


@pytest.mark.parametrize("kind", ["text2img", "img2img"])
def test_failed_offload_falls_back_to_configured_cuda_device(pipeline_runtime, tmp_path, kind):
    pipeline_runtime.offload_error = RuntimeError("offload failed")
    adapter = make_adapter(tmp_path, device="cuda:1")

    pipeline = adapter._ensure_pipeline(kind)

    assert pipeline.execution_device == "cuda:1"
    assert pipeline.direct_devices == ["cuda:1"]
    assert adapter._pipeline is pipeline


@pytest.mark.parametrize("kind", ["text2img", "img2img"])
def test_failed_offload_reports_unavailable_cuda(pipeline_runtime, tmp_path, kind):
    pipeline_runtime.cuda_available = False
    pipeline_runtime.offload_error = RuntimeError("CUDA unavailable")
    adapter = make_adapter(tmp_path, device="cuda:1")

    with pytest.raises(RuntimeError, match="CUDA is unavailable") as error:
        adapter._ensure_pipeline(kind)

    assert error.value.__cause__ is pipeline_runtime.offload_error
    assert pipeline_runtime.pipelines[0].direct_devices == []
    assert adapter._pipeline is None
    assert adapter._pipeline_kind is None


@pytest.mark.parametrize("kind", ["text2img", "img2img"])
@pytest.mark.parametrize("offload", [True, False])
@pytest.mark.parametrize("target_support", [True, False])
def test_dtype_uses_configured_gpu_capabilities(pipeline_runtime, tmp_path, kind, offload, target_support):
    pipeline_runtime.bf16_support = {0: not target_support, 1: target_support}
    adapter = make_adapter(tmp_path, device="cuda:1", offload=offload, dtype="bfloat16")

    pipeline = adapter._ensure_pipeline(kind)

    assert pipeline.dtype == ("bfloat16" if target_support else "float16")
    assert pipeline_runtime.bf16_probes == [1]
    assert pipeline_runtime.current_device == 0
    assert pipeline.current_device_at_load == 0
    assert pipeline.execution_device == "cuda:1"
    assert adapter._ensure_pipeline(kind) is pipeline
    assert pipeline_runtime.bf16_probes == [1]


@pytest.mark.parametrize("kind", ["text2img", "img2img"])
def test_dtype_probe_failure_restores_previous_device(pipeline_runtime, tmp_path, kind):
    pipeline_runtime.bf16_error = RuntimeError("capability check failed")
    adapter = make_adapter(tmp_path, device="cuda:1", dtype="bfloat16")

    with pytest.raises(RuntimeError, match="capability check failed") as error:
        adapter._ensure_pipeline(kind)

    assert error.value is pipeline_runtime.bf16_error
    assert pipeline_runtime.bf16_probes == [1]
    assert pipeline_runtime.current_device == 0
    assert pipeline_runtime.pipelines == []
    assert adapter._pipeline is None


@pytest.mark.parametrize("dtype", ["float16", "float32"])
def test_explicit_dtype_does_not_probe_cuda(pipeline_runtime, tmp_path, dtype):
    adapter = make_adapter(tmp_path, device="cuda:1", dtype=dtype)

    pipeline = adapter._ensure_pipeline("text2img")

    assert pipeline.dtype == dtype
    assert pipeline_runtime.bf16_probes == []
    assert pipeline_runtime.device_contexts == []
    assert pipeline_runtime.current_device == 0


@pytest.mark.parametrize("device,available", [("cpu", True), ("cuda:1", False)])
def test_bfloat16_fallback_without_cuda_probe(pipeline_runtime, tmp_path, device, available):
    pipeline_runtime.cuda_available = available
    adapter = make_adapter(tmp_path, device=device, offload=False, dtype="bfloat16")

    pipeline = adapter._ensure_pipeline("text2img")

    assert pipeline.dtype == "float16"
    assert pipeline_runtime.bf16_probes == []
    assert pipeline_runtime.device_contexts == []


def test_unindexed_cuda_dtype_uses_current_device(pipeline_runtime, tmp_path):
    pipeline_runtime.current_device = 1
    adapter = make_adapter(tmp_path, device="cuda", offload=False, dtype="bfloat16")

    pipeline = adapter._ensure_pipeline("text2img")

    assert pipeline.dtype == "float16"
    assert pipeline_runtime.bf16_probes == [1]
    assert pipeline_runtime.current_device == 1
