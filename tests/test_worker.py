from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from uuid import uuid4

import httpx
import app.worker as worker_module
import pytest
from PIL import Image

from app.config import AppConfig, ProviderConfig, ProviderModelConfig
from app.db import TaskStore
from app.providers.base import Provider
from app.schemas import VideoGenerationRequest
from app.worker import TaskWorker


class _BlockingProvider(Provider):
    def __init__(
        self,
        *,
        app_config: AppConfig,
        http_client: httpx.AsyncClient,
        started: asyncio.Event,
        release: asyncio.Event,
    ) -> None:
        super().__init__(app_config=app_config, http_client=http_client)
        self._started = started
        self._release = release

    async def generate(
        self, provider_config: ProviderConfig, request: VideoGenerationRequest
    ) -> dict[str, object]:
        self._started.set()
        await self._release.wait()
        return {"video_url": "https://example.com/done.mp4"}


class _StaticResultProvider(Provider):
    def __init__(
        self,
        *,
        app_config: AppConfig,
        http_client: httpx.AsyncClient,
        result_payload: dict[str, object],
    ) -> None:
        super().__init__(app_config=app_config, http_client=http_client)
        self._result_payload = result_payload

    async def generate(
        self, provider_config: ProviderConfig, request: VideoGenerationRequest
    ) -> dict[str, object]:
        del provider_config
        del request
        return dict(self._result_payload)


async def _wait_for_status(
    store: TaskStore,
    *,
    task_id: str,
    expected: str,
    timeout_sec: float = 3.0,
) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_sec
    while asyncio.get_running_loop().time() < deadline:
        try:
            task = store.get_task(task_id)
        except KeyError:
            await asyncio.sleep(0.01)
            continue
        if task["status"] == expected:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"Task {task_id} did not reach status={expected!r} within timeout")


def _build_app_config(tmp_path: Path) -> AppConfig:
    return AppConfig(
        provider_config_path=tmp_path / "providers.json",
        pricing_config_path=tmp_path / "pricing.json",
        db_path=tmp_path / "tasks.db",
        output_dir=tmp_path / "outputs",
        upload_dir=tmp_path / "uploads",
        bearer_token=None,
        allow_endpoint_override=True,
        max_recent_tasks=50,
        max_upload_mb=10,
    )


def _build_provider_config() -> ProviderConfig:
    return ProviderConfig(
        provider_id="demo_provider",
        display_name="Demo Provider",
        provider_type="openai_compatible",
        enabled=True,
        base_url="https://example.com",
        api_path="/v1/videos",
        auth_env=None,
        models=[
            ProviderModelConfig(
                name="demo-model",
                display_name="Demo Model",
                is_default=True,
            )
        ],
        supports_custom_endpoint=True,
        extra={},
    )


def _seed_task(
    store: TaskStore,
    *,
    asset_type: str = "video",
    estimated_cost: float | None = None,
    currency: str | None = None,
    cost_source: str | None = None,
) -> str:
    task_id = str(uuid4())
    store.create_task(
        task_id=task_id,
        provider="demo_provider",
        model="demo-model",
        operation="generate",
        prompt="test prompt",
        request_payload={
            "provider": "demo_provider",
            "model": "demo-model",
            "operation": "generate",
            "prompt": "test prompt",
            "provider_options": {},
        },
        asset_type=asset_type,
        estimated_cost=estimated_cost,
        currency=currency,
        cost_source=cost_source,
    )
    return task_id


def test_cancel_running_task_unblocks_next_queued_task(tmp_path: Path) -> None:
    async def _run() -> None:
        store = TaskStore(tmp_path / "tasks.db")
        app_config = _build_app_config(tmp_path)
        provider_config = _build_provider_config()
        started = asyncio.Event()
        release = asyncio.Event()
        http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(404, request=request))
        )
        provider = _BlockingProvider(
            app_config=app_config,
            http_client=http_client,
            started=started,
            release=release,
        )
        worker = TaskWorker(
            store=store,
            provider_configs={"demo_provider": provider_config},
            providers={"demo_provider": provider},
            worker_count=1,
        )

        task_1 = _seed_task(store)
        task_2 = _seed_task(store)

        await worker.start()
        try:
            await worker.submit(task_1)
            await worker.submit(task_2)

            await asyncio.wait_for(started.wait(), timeout=1.0)
            await _wait_for_status(store, task_id=task_1, expected="running")

            worker.cancel(task_1)
            store.delete_task(task_1)

            await _wait_for_status(store, task_id=task_2, expected="running")
            release.set()
            await _wait_for_status(store, task_id=task_2, expected="succeeded")
        finally:
            await worker.stop()
            await http_client.aclose()

    asyncio.run(_run())


def test_worker_skips_canceled_and_deleted_tasks_before_generation(tmp_path: Path) -> None:
    async def _run() -> None:
        store = TaskStore(tmp_path / "tasks.db")
        started = asyncio.Event()
        release = asyncio.Event()
        release.set()
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(404, request=request)
        )) as client:
            provider = _BlockingProvider(
                app_config=_build_app_config(tmp_path), http_client=client,
                started=started, release=release,
            )
            worker = TaskWorker(
                store=store,
                provider_configs={"demo_provider": _build_provider_config()},
                providers={"demo_provider": provider},
            )
            canceled = _seed_task(store)
            deleted = _seed_task(store)
            active = _seed_task(store)
            worker.cancel(canceled)
            store.delete_task(deleted)

            await worker._process_task(canceled)
            await worker._process_task(deleted)
            assert not started.is_set()
            assert store.get_task(canceled)["status"] == "queued"

            await worker._process_task(active)
            assert started.is_set()
            assert store.get_task(active)["status"] == "succeeded"

    asyncio.run(_run())


def test_invalid_persisted_request_does_not_stop_worker(tmp_path: Path) -> None:
    async def run() -> None:
        store = TaskStore(tmp_path / "tasks.db")
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(404, request=request)
        )) as client:
            provider = _StaticResultProvider(
                app_config=_build_app_config(tmp_path), http_client=client, result_payload={},
            )
            worker = TaskWorker(store, {"demo_provider": _build_provider_config()}, {"demo_provider": provider})
            bad = _seed_task(store)
            good = _seed_task(store)
            store.update_execution(bad, {
                "provider": "demo_provider", "model": "demo-model", "prompt": "bad", "fps": 0,
            }, 0)
            await worker.start()
            try:
                await worker.submit(bad)
                await worker.submit(good)
                await _wait_for_status(store, task_id=bad, expected="failed")
                await _wait_for_status(store, task_id=good, expected="succeeded")
                worker.cancel(good)
                assert good not in worker._canceled_task_ids
            finally:
                await worker.stop()

    asyncio.run(run())


def test_archives_image_results_with_stable_local_urls(tmp_path: Path) -> None:
    async def _run() -> None:
        store = TaskStore(tmp_path / "tasks.db")
        app_config = _build_app_config(tmp_path)
        provider_config = _build_provider_config()

        image_1 = b"\xff\xd8\xff\xe0jpg"
        image_2 = b"\x89PNG\r\n\x1a\npng"

        def _handler(request: httpx.Request) -> httpx.Response:
            if str(request.url) == "https://archive.test/img-1.jpg":
                return httpx.Response(
                    200,
                    content=image_1,
                    headers={"content-type": "image/jpeg"},
                )
            if str(request.url) == "https://archive.test/img-2.png":
                return httpx.Response(
                    200,
                    content=image_2,
                    headers={"content-type": "image/png"},
                )
            return httpx.Response(404, json={"detail": "not found"})

        http_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        provider = _StaticResultProvider(
            app_config=app_config,
            http_client=http_client,
            result_payload={
                "image_urls": [
                    "https://archive.test/img-1.jpg",
                    "https://archive.test/img-2.png",
                ]
            },
        )
        worker = TaskWorker(
            store=store,
            provider_configs={"demo_provider": provider_config},
            providers={"demo_provider": provider},
            worker_count=1,
        )

        task_id = _seed_task(store, asset_type="image")
        await worker.start()
        try:
            await worker.submit(task_id)
            await _wait_for_status(store, task_id=task_id, expected="succeeded")
            task = store.get_task(task_id)
            result = task["result"]
            assert isinstance(result, dict)
            local_urls = result.get("local_image_urls")
            assert isinstance(local_urls, list)
            assert len(local_urls) == 2
            for local_url in local_urls:
                assert isinstance(local_url, str)
                assert local_url.startswith(f"/v1/assets/{task_id}/")
                filename = local_url.rsplit("/", 1)[-1]
                archived_path = app_config.output_dir / "assets" / task_id / filename
                assert archived_path.exists()
        finally:
            await worker.stop()
            await http_client.aclose()

    asyncio.run(_run())


@pytest.mark.parametrize("failed_index", [0, 1, 2])
def test_image_archive_retains_original_indices_when_download_fails(tmp_path, monkeypatch, failed_index):
    async def download(*, index, **kwargs):
        return None if index == failed_index else f"/v1/assets/task/image_{index + 1}.png"

    monkeypatch.setattr(worker_module, "_download_media_to_local", download)
    provider = _StaticResultProvider(
        app_config=_build_app_config(tmp_path), http_client=None, result_payload={}
    )
    urls = [f"https://example.test/{index}.png" for index in range(3)]
    result = asyncio.run(worker_module._archive_result_assets(
        task_id="task", asset_type="image", result={"image_urls": urls}, provider=provider
    ))
    assert result["image_outputs"] == [
        {"index": index, "url": url,
         "local_url": None if index == failed_index else f"/v1/assets/task/image_{index + 1}.png"}
        for index, url in enumerate(urls)
    ]
    assert len(result["local_image_urls"]) == 2  # Legacy clients retain their original field.


def test_image_archive_maps_mixed_and_failed_base64_outputs(tmp_path, monkeypatch):
    async def download(**kwargs):
        return None

    monkeypatch.setattr(worker_module, "_download_media_to_local", download)
    provider = _StaticResultProvider(
        app_config=_build_app_config(tmp_path), http_client=None, result_payload={}
    )
    result = asyncio.run(worker_module._archive_result_assets(
        task_id="task", asset_type="image", provider=provider,
        result={"image_urls": ["https://example.test/a.png"], "images": [
            {"b64_json": "invalid!"}, {"b64_json": base64.b64encode(b"third").decode()}
        ]},
    ))
    assert result["image_outputs"] == [
        {"index": 0, "url": "https://example.test/a.png", "local_url": None},
        {"index": 1, "url": None, "local_url": None},
        {"index": 2, "url": None, "local_url": "/v1/assets/task/image_3.png"},
    ]
    assert (tmp_path / "outputs/assets/task/image_3.png").read_bytes() == b"third"


def test_image_archive_preserves_mixed_order_from_provider_images(tmp_path, monkeypatch):
    async def download(**kwargs):
        return None

    monkeypatch.setattr(worker_module, "_download_media_to_local", download)
    provider = _StaticResultProvider(
        app_config=_build_app_config(tmp_path), http_client=None, result_payload={}
    )
    result = asyncio.run(worker_module._archive_result_assets(
        task_id="task", asset_type="image", provider=provider,
        result={"image_urls": ["https://example.test/second.png"], "images": [
            {"b64_json": base64.b64encode(b"first").decode()},
            {"url": "https://example.test/second.png"},
            {"b64_json": base64.b64encode(b"third").decode()},
        ]},
    ))
    assert result["image_outputs"] == [
        {"index": 0, "url": None, "local_url": "/v1/assets/task/image_1.png"},
        {"index": 1, "url": "https://example.test/second.png", "local_url": None},
        {"index": 2, "url": None, "local_url": "/v1/assets/task/image_3.png"},
    ]
    assert (tmp_path / "outputs/assets/task/image_1.png").read_bytes() == b"first"
    assert (tmp_path / "outputs/assets/task/image_3.png").read_bytes() == b"third"


def test_archives_base64_image_using_requested_output_format(tmp_path: Path) -> None:
    content = b"RIFFfake-webp"

    local_url = worker_module._archive_base64_image(
        task_id="base64-task",
        encoded=base64.b64encode(content).decode("ascii"),
        output_format="webp",
        output_dir=tmp_path,
        index=0,
    )

    assert local_url == "/v1/assets/base64-task/image_1.webp"
    assert (tmp_path / "assets/base64-task/image_1.webp").read_bytes() == content


def test_image_resolution_validation_uses_archived_pixels(tmp_path: Path) -> None:
    task_id = "final-task"
    archive_dir = tmp_path / "assets" / task_id
    archive_dir.mkdir(parents=True)
    Image.new("RGB", (1536, 1024)).save(archive_dir / "image_1.png")
    result = {
        "requested_size": "3840x2160",
        "local_image_urls": [f"/v1/assets/{task_id}/image_1.png"],
        # The archived image is the source of truth even if the API reports
        # the requested dimensions rather than the delivered dimensions.
        "raw_response": {"width": 3840, "height": 2160},
    }

    worker_module._annotate_image_resolution(
        task_id=task_id,
        result=result,
        output_dir=tmp_path,
    )

    assert result["resolution_validation"] == {
        "requested": "3840x2160",
        "actual": "1536x1024",
        "matches": False,
    }


def test_image_resolution_validation_falls_back_to_provider_dimensions(tmp_path: Path) -> None:
    result = {
        "requested_size": "3840x2160",
        "raw_response": {"data": [{"width": 3840, "height": 2160}]},
    }

    worker_module._annotate_image_resolution(
        task_id="remote-only",
        result=result,
        output_dir=tmp_path,
    )

    assert result["resolution_validation"] == {
        "requested": "3840x2160",
        "actual": "3840x2160",
        "matches": True,
    }


def test_success_without_provider_cost_uses_estimated_cost_as_actual(tmp_path: Path) -> None:
    async def _run() -> None:
        store = TaskStore(tmp_path / "tasks.db")
        app_config = _build_app_config(tmp_path)
        provider_config = _build_provider_config()
        http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(404, request=request))
        )
        provider = _StaticResultProvider(
            app_config=app_config,
            http_client=http_client,
            result_payload={"video_url": "https://example.com/video.mp4"},
        )
        worker = TaskWorker(
            store=store,
            provider_configs={"demo_provider": provider_config},
            providers={"demo_provider": provider},
            worker_count=1,
        )

        task_id = _seed_task(
            store,
            estimated_cost=1.25,
            currency="USD",
            cost_source="local_config",
        )
        await worker.start()
        try:
            await worker.submit(task_id)
            await _wait_for_status(store, task_id=task_id, expected="succeeded")
            task = store.get_task(task_id)
            assert task["actual_cost"] == 1.25
            assert task["cost_source"] == "local_config"
        finally:
            await worker.stop()
            await http_client.aclose()

    asyncio.run(_run())


def test_archives_video_results_with_local_poster_url(tmp_path: Path, monkeypatch) -> None:
    async def _fake_create_local_video_poster(video_path: Path) -> Path | None:
        poster_path = video_path.with_name("poster_1.jpg")
        poster_path.write_bytes(b"fake-poster")
        return poster_path

    monkeypatch.setattr(worker_module, "_create_local_video_poster", _fake_create_local_video_poster)

    async def _run() -> None:
        store = TaskStore(tmp_path / "tasks.db")
        app_config = _build_app_config(tmp_path)
        provider_config = _build_provider_config()

        video_bytes = b"\x00\x00\x00\x20ftypisomfake-video"

        def _handler(request: httpx.Request) -> httpx.Response:
            if str(request.url) == "https://archive.test/video.mp4":
                return httpx.Response(
                    200,
                    content=video_bytes,
                    headers={"content-type": "video/mp4"},
                )
            return httpx.Response(404, json={"detail": "not found"})

        http_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        provider = _StaticResultProvider(
            app_config=app_config,
            http_client=http_client,
            result_payload={"video_url": "https://archive.test/video.mp4"},
        )
        worker = TaskWorker(
            store=store,
            provider_configs={"demo_provider": provider_config},
            providers={"demo_provider": provider},
            worker_count=1,
        )

        task_id = _seed_task(store)
        await worker.start()
        try:
            await worker.submit(task_id)
            await _wait_for_status(store, task_id=task_id, expected="succeeded")
            task = store.get_task(task_id)
            result = task["result"]
            assert isinstance(result, dict)
            assert result["local_video_url"] == f"/v1/assets/{task_id}/video_1.mp4"
            assert result["local_poster_url"] == f"/v1/assets/{task_id}/poster_1.jpg"
            assert (app_config.output_dir / "assets" / task_id / "video_1.mp4").exists()
            assert (app_config.output_dir / "assets" / task_id / "poster_1.jpg").exists()
        finally:
            await worker.stop()
            await http_client.aclose()

    asyncio.run(_run())


def test_provider_reported_cost_overrides_estimated_cost(tmp_path: Path) -> None:
    async def _run() -> None:
        store = TaskStore(tmp_path / "tasks.db")
        app_config = _build_app_config(tmp_path)
        provider_config = _build_provider_config()
        http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(404, request=request))
        )
        provider = _StaticResultProvider(
            app_config=app_config,
            http_client=http_client,
            result_payload={
                "video_url": "https://example.com/video.mp4",
                "billing": {"amount": 2.5},
            },
        )
        worker = TaskWorker(
            store=store,
            provider_configs={"demo_provider": provider_config},
            providers={"demo_provider": provider},
            worker_count=1,
        )

        task_id = _seed_task(
            store,
            estimated_cost=1.25,
            currency="USD",
            cost_source="local_config",
        )
        await worker.start()
        try:
            await worker.submit(task_id)
            await _wait_for_status(store, task_id=task_id, expected="succeeded")
            task = store.get_task(task_id)
            assert task["actual_cost"] == 2.5
            assert task["cost_source"] == "provider_api"
        finally:
            await worker.stop()
            await http_client.aclose()

    asyncio.run(_run())
