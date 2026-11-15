from __future__ import annotations

import asyncio
import io

import httpx
import pytest
from PIL import Image

from app.config import ProviderConfig, load_app_config
from app.providers import PROVIDER_TYPE_REGISTRY
from app.providers.base import ProviderError
from app.providers.tuzi_video import (
    _SubmitRequest,
    _build_create_character_form,
    _build_generation_form,
    _should_retry_upload_failure,
)
from app.schemas import VideoGenerationRequest


def _build_request(provider_options: dict[str, object]) -> VideoGenerationRequest:
    return VideoGenerationRequest(
        provider="sora2",
        model="sora-2",
        operation="create_character",
        provider_options=provider_options,
    )


def test_build_create_character_form_supports_sora2_pro_character() -> None:
    request = _build_request(
        {
            "character_from_task": "1234567890",
            "character_model": "sora-2-pro-character",
        }
    )

    form = _build_create_character_form(request)
    assert ("model", (None, "sora-2-pro-character")) in form


def test_build_create_character_form_rejects_invalid_character_model() -> None:
    request = _build_request(
        {
            "character_from_task": "1234567890",
            "character_model": "not-supported",
        }
    )

    with pytest.raises(ProviderError, match="character_model must be one of"):
        _build_create_character_form(request)


def test_build_generation_form_normalizes_start_frame_to_target_resolution(tmp_path) -> None:
    source_path = tmp_path / "source.jpg"
    Image.new("RGB", (4032, 3024), color=(120, 90, 60)).save(source_path, format="JPEG", quality=95)
    request = VideoGenerationRequest(
        provider="veo31",
        model="veo3.1",
        operation="generate",
        prompt="test",
        duration_sec=8,
        resolution="1280x720",
        provider_options={
            "__resolved_start_frame_file_id": [
                {
                    "file_id": "file_1",
                    "path": str(source_path),
                    "original_name": "source.jpg",
                    "mime_type": "image/jpeg",
                    "size_bytes": source_path.stat().st_size,
                }
            ]
        },
    )

    normal_form, normal_meta = _build_generation_form(request, "generate", upload_profile="normal")
    aggressive_form, aggressive_meta = _build_generation_form(request, "generate", upload_profile="aggressive")

    normal_part = next(part for part in normal_form if part[0] == "input_reference" and isinstance(part[1], tuple))
    aggressive_part = next(part for part in aggressive_form if part[0] == "input_reference" and isinstance(part[1], tuple))
    normal_bytes = normal_part[1][1]
    aggressive_bytes = aggressive_part[1][1]

    with Image.open(io.BytesIO(normal_bytes)) as image:
        assert image.size == (1280, 720)
    with Image.open(io.BytesIO(aggressive_bytes)) as image:
        assert image.size == (1280, 720)

    assert len(normal_meta) == 1
    assert len(aggressive_meta) == 1
    assert normal_meta[0]["output_bytes"] <= 3_000_000
    assert aggressive_meta[0]["output_bytes"] <= normal_meta[0]["output_bytes"]


def test_build_generation_form_preserves_full_portrait_content_with_padding(tmp_path) -> None:
    source_path = tmp_path / "portrait.png"
    image = Image.new("RGB", (600, 900), color=(128, 128, 128))
    # Strong top/bottom color bands let us verify content survives processing.
    for y in range(80):
        for x in range(600):
            image.putpixel((x, y), (255, 0, 0))
            image.putpixel((x, 899 - y), (0, 0, 255))
    image.save(source_path, format="PNG")

    request = VideoGenerationRequest(
        provider="veo31",
        model="veo3.1",
        operation="generate",
        prompt="test",
        duration_sec=8,
        resolution="1280x720",
        provider_options={
            "__resolved_start_frame_file_id": [
                {
                    "file_id": "file_1",
                    "path": str(source_path),
                    "original_name": "portrait.png",
                    "mime_type": "image/png",
                    "size_bytes": source_path.stat().st_size,
                }
            ]
        },
    )

    form, meta = _build_generation_form(request, "generate", upload_profile="normal")
    part = next(part for part in form if part[0] == "input_reference" and isinstance(part[1], tuple))
    processed_bytes = part[1][1]

    with Image.open(io.BytesIO(processed_bytes)) as processed:
        assert processed.size == (1280, 720)
        top = processed.getpixel((640, 30))
        bottom = processed.getpixel((640, 690))

    assert top[0] > 180 and top[1] < 80 and top[2] < 80
    assert bottom[2] > 180 and bottom[0] < 80 and bottom[1] < 80
    assert len(meta) == 1
    assert meta[0]["cropped"] is False
    assert meta[0]["padded"] is True


def test_build_generation_form_maps_4k_landscape_request_to_tuzi_submit_size(tmp_path) -> None:
    source_path = tmp_path / "landscape.jpg"
    Image.new("RGB", (4032, 3024), color=(120, 90, 60)).save(source_path, format="JPEG", quality=95)
    request = VideoGenerationRequest(
        provider="veo31",
        model="veo3.1-4k",
        operation="generate",
        prompt="test",
        duration_sec=8,
        resolution="3840x2160",
        provider_options={
            "__resolved_start_frame_file_id": [
                {
                    "file_id": "file_1",
                    "path": str(source_path),
                    "original_name": "landscape.jpg",
                    "mime_type": "image/jpeg",
                    "size_bytes": source_path.stat().st_size,
                }
            ]
        },
    )

    form, _meta = _build_generation_form(request, "generate", upload_profile="normal")

    size_part = next(part for part in form if part[0] == "size")
    assert size_part == ("size", (None, "1280x720"))

    image_part = next(part for part in form if part[0] == "input_reference" and isinstance(part[1], tuple))
    with Image.open(io.BytesIO(image_part[1][1])) as image:
        assert image.size == (1280, 720)


def test_build_generation_form_maps_4k_portrait_request_to_tuzi_submit_size(tmp_path) -> None:
    source_path = tmp_path / "portrait.jpg"
    Image.new("RGB", (3024, 4032), color=(90, 120, 60)).save(source_path, format="JPEG", quality=95)
    request = VideoGenerationRequest(
        provider="veo31",
        model="veo3.1-4k",
        operation="generate",
        prompt="test",
        duration_sec=8,
        resolution="2160x3840",
        provider_options={
            "__resolved_start_frame_file_id": [
                {
                    "file_id": "file_1",
                    "path": str(source_path),
                    "original_name": "portrait.jpg",
                    "mime_type": "image/jpeg",
                    "size_bytes": source_path.stat().st_size,
                }
            ]
        },
    )

    form, _meta = _build_generation_form(request, "generate", upload_profile="normal")

    size_part = next(part for part in form if part[0] == "size")
    assert size_part == ("size", (None, "720x1280"))

    image_part = next(part for part in form if part[0] == "input_reference" and isinstance(part[1], tuple))
    with Image.open(io.BytesIO(image_part[1][1])) as image:
        assert image.size == (720, 1280)


def test_should_retry_upload_failure_only_once_for_normal_profile() -> None:
    error = ProviderError(
        code="provider_job_failed",
        message="failed",
        raw_error={"error": {"message": "Reason: PUBLIC_ERROR_MINOR_UPLOAD"}},
    )
    normal_submit = _SubmitRequest(
        endpoint="https://example.com",
        timeout_sec=120.0,
        files=[("input_reference", ("a.jpg", b"abc", "image/jpeg"))],
        upload_profile="normal",
    )
    aggressive_submit = _SubmitRequest(
        endpoint="https://example.com",
        timeout_sec=120.0,
        files=[("input_reference", ("a.jpg", b"abc", "image/jpeg"))],
        upload_profile="aggressive",
    )

    assert _should_retry_upload_failure(error=error, submit_request=normal_submit) is True
    assert _should_retry_upload_failure(error=error, submit_request=aggressive_submit) is False


def test_retry_checkpoint_is_reported_before_first_retry_poll(monkeypatch):
    async def run():
        progress = []
        submits = iter([{"id": "first"}, {"id": "second"}])
        config = ProviderConfig(
            provider_id="test", display_name="Test", provider_type="tuzi_veo",
            enabled=True, base_url="https://provider.test", api_path="/v1/videos",
            auth_env=None, models=[], supports_custom_endpoint=False, extra={},
        )
        request = VideoGenerationRequest(
            provider="test", model="test-model", operation="generate", prompt="test",
            provider_options={"__provider_progress_reporter": progress.append},
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: pytest.fail("unexpected network request")
        )) as client:
            provider = PROVIDER_TYPE_REGISTRY["tuzi_veo"](load_app_config(), client)

            async def submit(**kwargs):
                return next(submits)

            async def poll(**kwargs):
                if kwargs["provider_job_id"] == "first":
                    raise ProviderError("provider_job_failed", "failed", {"reason": "PUBLIC_ERROR_MINOR_UPLOAD"})
                assert progress[-1]["provider_job_id"] == "second"
                assert progress[-1]["provider_query_endpoint"].endswith("/second")
                raise ProviderError("poll_failed", "simulated first retry poll failure")

            monkeypatch.setattr(provider, "_submit", submit)
            monkeypatch.setattr(provider, "_poll", poll)
            with pytest.raises(ProviderError, match="simulated first retry poll failure"):
                await provider.generate(config, request)

    asyncio.run(run())


def test_checkpoint_write_failure_does_not_resubmit_or_log_secrets(caplog):
    async def run():
        calls = []

        def handler(request):
            calls.append(request.method)
            if request.method == "POST":
                return httpx.Response(200, json={"id": "accepted-job"})
            return httpx.Response(200, json={"status": "completed", "video_url": "https://media.test/result.mp4"})

        def failed_checkpoint(payload):
            raise RuntimeError("synthetic-secret")

        config = ProviderConfig(
            provider_id="test", display_name="Test", provider_type="tuzi_veo",
            enabled=True, base_url="https://provider.test", api_path="/v1/videos",
            auth_env=None, models=[], supports_custom_endpoint=False, extra={},
        )
        request = VideoGenerationRequest(
            provider="test", model="test-model", operation="generate", prompt="test",
            provider_options={"__provider_progress_reporter": failed_checkpoint},
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = PROVIDER_TYPE_REGISTRY["tuzi_veo"](load_app_config(), client)
            result = await provider.generate(config, request)
        assert result["provider_job_id"] == "accepted-job"
        assert calls == ["POST", "GET"]

    asyncio.run(run())
    assert "provider_progress_persistence_failed" in caplog.text
    assert "synthetic-secret" not in caplog.text


@pytest.mark.parametrize("provider_type", ["tuzi_veo", "tuzi_sora"])
@pytest.mark.parametrize("has_video_url", [True, False])
@pytest.mark.parametrize("resume", [True, False])
def test_video_provider_submit_resume_and_download_policy(provider_type, has_video_url, resume):
    async def run():
        calls = []
        progress = []
        video_url = "https://media.test/result.mp4"

        def handler(request):
            calls.append((request.method, request.url.path))
            if request.method == "POST":
                return httpx.Response(200, json={"id": "job-17"})
            if request.url.path.endswith("/content"):
                return httpx.Response(302, headers={"location": video_url})
            payload = {"status": "completed"}
            if has_video_url:
                payload["video_url"] = video_url
            return httpx.Response(200, json=payload)

        config = ProviderConfig(
            provider_id="test", display_name="Test", provider_type=provider_type,
            enabled=True, base_url="https://provider.test", api_path="/v1/videos",
            auth_env=None, models=[], supports_custom_endpoint=False, extra={},
        )
        options = {"__provider_progress_reporter": progress.append}
        if resume:
            options.update({
                "__resume_provider_job_id": "job-17",
                "__resume_provider_query_endpoint": "https://provider.test/v1/videos/job-17",
            })
        request = VideoGenerationRequest(
            provider="test", model="test-model", operation="generate",
            prompt="test", provider_options=options,
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = PROVIDER_TYPE_REGISTRY[provider_type](load_app_config(), client)
            if not has_video_url and provider_type == "tuzi_veo":
                with pytest.raises(ProviderError) as error:
                    await provider.generate(config, request)
                assert error.value.code == "missing_video_url"
            else:
                result = await provider.generate(config, request)
                assert result["mode"] == provider_type
                assert result["provider_job_id"] == "job-17"
                assert result["video_url"] == video_url

        expected = [] if resume else [("POST", "/v1/videos")]
        expected.append(("GET", "/v1/videos/job-17"))
        if not has_video_url and provider_type == "tuzi_sora":
            expected.append(("GET", "/v1/videos/job-17/content"))
        assert calls == expected
        assert progress[0]["provider_status"] == ("resuming" if resume else "submitted")
        assert progress[-1]["provider_status"] == "succeeded"

    asyncio.run(run())
