from __future__ import annotations

import base64
import json
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

import app.main as app_main


def _write_test_configs(
    *,
    case_dir: Path,
) -> tuple[Path, Path]:
    providers_path = case_dir / "providers.json"
    providers_path.write_text(
        json.dumps(
            {
                "providers": [
                    {
                        "id": "demo_provider",
                        "display_name": "Demo Provider",
                        "type": "openai_compatible",
                        "enabled": True,
                        "base_url": "https://example.com",
                        "api_path": "/v1/videos",
                        "auth_env": "DEMO_API_KEY",
                        "models": [
                            {
                                "name": "demo-model",
                                "display_name": "Demo Model",
                                "default": True,
                            }
                        ],
                    },
                    {
                        "id": "tuzi_image_demo",
                        "display_name": "Tuzi Image Demo",
                        "type": "tuzi_image",
                        "enabled": True,
                        "base_url": "https://example.com",
                        "api_path": "/v1/images/generations",
                        "generate_path": "/v1/images/generations",
                        "edit_path": "/v1/images/edits",
                        "async_path": "/v1/videos",
                        "query_path": "/v1/videos/{task_id}",
                        "auth_env": "DEMO_API_KEY",
                        "models": [
                            {
                                "name": "gemini-3-pro-image-preview",
                                "display_name": "Nano Banana Pro (1K)",
                                "default": True,
                            },
                            {
                                "name": "gpt-image-2.5",
                                "display_name": "GPT Image 2.5",
                                "default": False,
                            }
                        ],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    pricing_path = case_dir / "pricing.json"
    pricing_path.write_text(
        json.dumps(
            {
                "mode": "local_config",
                "currency": "USD",
                "pricing_version": "test-version",
                "entries": [
                    {
                        "provider": "demo_provider",
                        "model": "demo-model",
                        "operation": "generate",
                        "fixed_cost": 1.25,
                        "discount_rate": 0.8,
                        "currency": "USD",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return providers_path, pricing_path


@pytest.fixture
def client_factory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def _build(*, with_index: bool = False) -> TestClient:
        case_dir = tmp_path / uuid4().hex
        case_dir.mkdir(parents=True, exist_ok=True)
        providers_path, pricing_path = _write_test_configs(case_dir=case_dir)
        static_dir = case_dir / "static"
        if with_index:
            static_dir.mkdir(parents=True, exist_ok=True)
            (static_dir / "index.html").write_text(
                "<html><body>ok</body></html>", encoding="utf-8"
            )

        monkeypatch.setenv("VIDEO_GATEWAY_CONFIG", str(providers_path))
        monkeypatch.setenv("VIDEO_GATEWAY_PRICING_CONFIG", str(pricing_path))
        monkeypatch.setenv("VIDEO_GATEWAY_DB_PATH", str(case_dir / "tasks.db"))
        monkeypatch.setenv("VIDEO_GATEWAY_OUTPUT_DIR", str(case_dir / "outputs"))
        monkeypatch.setenv("VIDEO_GATEWAY_UPLOAD_DIR", str(case_dir / "uploads"))
        monkeypatch.setenv("VIDEO_GATEWAY_MAX_UPLOAD_MB", "1")
        monkeypatch.setattr(app_main, "STATIC_DIR", static_dir)
        return TestClient(app_main.create_app())

    return _build


def test_health(client_factory) -> None:
    with client_factory() as client:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_index_returns_503_without_build_artifacts(client_factory) -> None:
    with client_factory(with_index=False) as client:
        response = client.get("/")
    assert response.status_code == 503
    assert response.json()["detail"] == app_main.FRONTEND_BUILD_HINT


def test_index_serves_html_when_index_exists(client_factory) -> None:
    with client_factory(with_index=True) as client:
        response = client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]


def test_upload_file_rejects_non_image(client_factory) -> None:
    with client_factory() as client:
        response = client.post(
            "/v1/files",
            files={"file": ("note.txt", b"hello", "text/plain")},
        )
    assert response.status_code == 400
    assert "only jpg/png/webp" in response.json()["detail"]


def test_upload_and_readback_file(client_factory) -> None:
    with client_factory() as client:
        png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
        upload_response = client.post(
            "/v1/files",
            files={"file": ("image.png", png_bytes, "image/png")},
        )
        assert upload_response.status_code == 200
        file_info = upload_response.json()
        download_response = client.get(file_info["url"])
    assert download_response.status_code == 200
    assert download_response.headers["content-type"].startswith("image/png")
    assert download_response.content == png_bytes


def test_subject_asset_crud_preserves_reference_roles(client_factory) -> None:
    with client_factory() as client:
        uploads = []
        for name in ("anchor.png", "side.png"):
            response = client.post(
                "/v1/files",
                files={"file": (name, b"\x89PNG\r\n\x1a\nimage", "image/png")},
            )
            assert response.status_code == 200
            uploads.append(response.json())

        create_response = client.post(
            "/v1/subjects",
            json={
                "kind": "character",
                "name": " Xiao Wang ",
                "description": "Recurring office character",
                "fixed_traits": ["yellow hoodie", "round face", "yellow hoodie"],
                "variable_traits": ["expression", "pose"],
                "references": [
                    {
                        "file_id": uploads[0]["file_id"],
                        "role": "3/4 full body",
                        "is_primary": False,
                    },
                    {
                        "file_id": uploads[1]["file_id"],
                        "role": "side",
                        "is_primary": False,
                    },
                ],
            },
        )
        assert create_response.status_code == 201
        created = create_response.json()
        assert created["name"] == "Xiao Wang"
        assert created["fixed_traits"] == ["yellow hoodie", "round face"]
        assert created["references"][0]["is_primary"] is True
        assert created["references"][0]["role"] == "3/4 full body"

        list_response = client.get("/v1/subjects")
        assert list_response.status_code == 200
        assert [item["subject_id"] for item in list_response.json()] == [created["subject_id"]]

        update_response = client.put(
            f"/v1/subjects/{created['subject_id']}",
            json={
                "kind": "object",
                "name": "Yellow mascot",
                "description": "",
                "fixed_traits": ["yellow"],
                "variable_traits": [],
                "references": [
                    {
                        "file_id": uploads[1]["file_id"],
                        "role": "side",
                        "is_primary": True,
                    }
                ],
            },
        )
        assert update_response.status_code == 200
        assert update_response.json()["kind"] == "object"
        assert len(update_response.json()["references"]) == 1

        delete_response = client.delete(f"/v1/subjects/{created['subject_id']}")
        assert delete_response.status_code == 204
        assert client.get("/v1/subjects").json() == []


def test_subject_asset_rejects_unknown_reference(client_factory) -> None:
    with client_factory() as client:
        response = client.post(
            "/v1/subjects",
            json={
                "kind": "object",
                "name": "Cup",
                "references": [
                    {"file_id": "missing", "role": "front", "is_primary": True}
                ],
            },
        )
    assert response.status_code == 400
    assert response.json()["detail"] == "Unknown file: missing"


def test_list_video_tasks_default_empty(client_factory) -> None:
    with client_factory() as client:
        response = client.get("/v1/video/tasks")
    assert response.status_code == 200
    assert response.json() == []


def test_task_detail_returns_immutable_subject_binding_snapshot(client_factory) -> None:
    with client_factory() as client:
        task_id = str(uuid4())
        snapshot = {
            "subject_id": "subject-1",
            "kind": "character",
            "name": "Xiao Wang",
            "description": "Office character",
            "fixed_traits": ["yellow hoodie"],
            "reference_file_ids": ["reference-1"],
        }
        client.app.state.store.create_task(
            task_id=task_id,
            provider="demo_provider",
            model="demo-model",
            operation="generate",
            prompt="compiled prompt",
            request_payload={
                "provider": "demo_provider",
                "model": "demo-model",
                "operation": "generate",
                "prompt": "compiled prompt",
                "provider_options": {},
                "subject_bindings": [snapshot],
            },
        )
        response = client.get(f"/v1/video/tasks/{task_id}")
    assert response.status_code == 200
    assert response.json()["subject_bindings"] == [snapshot]


def test_list_video_tasks_supports_offset(client_factory) -> None:
    with client_factory() as client:
        oldest = _seed_task(client)
        middle = _seed_task(client)
        newest = _seed_task(client)
        response = client.get("/v1/video/tasks?limit=1&offset=1")
    assert response.status_code == 200
    payload = response.json()
    assert len(payload) == 1
    assert payload[0]["task_id"] == middle
    assert payload[0]["task_id"] != newest
    assert payload[0]["task_id"] != oldest


def test_list_video_tasks_summary_view_strips_raw_payloads(client_factory) -> None:
    with client_factory() as client:
        task_id = _seed_task(client)
        client.app.state.store.set_result(
            task_id=task_id,
            result={
                "video_url": "https://example.com/video.mp4",
                "local_video_url": "/v1/assets/video.mp4",
                "raw_response": {"huge": {"nested": True}},
                "images": [
                    {"url": "https://example.com/image-1.png", "meta": {"ignored": 1}},
                    {"download_url": "https://example.com/image-2.png", "foo": "bar"},
                ],
            },
        )
        summary_response = client.get("/v1/video/tasks?view=summary")
        full_response = client.get("/v1/video/tasks?view=full")
    assert summary_response.status_code == 200
    assert full_response.status_code == 200
    summary_task = summary_response.json()[0]
    full_task = full_response.json()[0]
    assert "raw_response" not in (summary_task["result"] or {})
    assert summary_task["result"]["video_url"] == "https://example.com/video.mp4"
    assert summary_task["result"]["local_video_url"] == "/v1/assets/video.mp4"
    assert summary_task["result"]["images"] == [
        {"url": "https://example.com/image-1.png"},
        {"download_url": "https://example.com/image-2.png"},
    ]
    assert "raw_response" in (full_task["result"] or {})


def test_create_video_task_persists_estimated_cost(client_factory) -> None:
    with client_factory() as client:
        async def _submit_noop(task_id: str) -> None:
            return None

        client.app.state.worker.submit = _submit_noop
        response = client.post(
            "/v1/video/generations",
            json={
                "provider": "demo_provider",
                "model": "demo-model",
                "operation": "generate",
                "prompt": "test prompt",
                "provider_options": {},
            },
        )
        task = client.app.state.store.get_task(response.json()["task_id"])

    assert response.status_code == 200
    assert "task_stage" not in response.json()
    assert "final_source_task_id" not in response.json()
    assert task["estimated_cost"] == 1.0
    assert task["actual_cost"] is None
    assert task["cost_source"] == "local_config"


def test_list_video_tasks_summary_view_strips_raw_error_details(client_factory) -> None:
    with client_factory() as client:
        task_id = _seed_task(client)
        client.app.state.store.set_error(
            task_id=task_id,
            code="upstream_error",
            message="failed to generate",
            raw_error={"provider": {"trace": "verbose"}},
        )
        summary_response = client.get("/v1/video/tasks?view=summary")
        full_response = client.get("/v1/video/tasks?view=full")
    assert summary_response.status_code == 200
    assert full_response.status_code == 200
    summary_task = summary_response.json()[0]
    full_task = full_response.json()[0]
    assert summary_task["error"] == {
        "code": "upstream_error",
        "message": "failed to generate",
    }
    assert full_task["error"]["raw_error"] == {"provider": {"trace": "verbose"}}


def test_task_cost_summary_excludes_failed_tasks(client_factory) -> None:
    with client_factory() as client:
        charged_task_id = str(uuid4())
        client.app.state.store.create_task(
            task_id=charged_task_id,
            provider="demo_provider",
            model="demo-model",
            operation="generate",
            prompt="charged task",
            request_payload={
                "provider": "demo_provider",
                "model": "demo-model",
                "operation": "generate",
                "prompt": "charged task",
                "provider_options": {},
            },
            estimated_cost=1.25,
            currency="USD",
            cost_source="local_config",
        )
        client.app.state.store.set_result(
            task_id=charged_task_id,
            result={"video_url": "https://example.com/video.mp4"},
            actual_cost=1.5,
            cost_source="provider_api",
        )

        failed_task_id = str(uuid4())
        client.app.state.store.create_task(
            task_id=failed_task_id,
            provider="demo_provider",
            model="demo-model",
            operation="generate",
            prompt="failed task",
            request_payload={
                "provider": "demo_provider",
                "model": "demo-model",
                "operation": "generate",
                "prompt": "failed task",
                "provider_options": {},
            },
            estimated_cost=0.8,
            currency="USD",
            cost_source="local_config",
        )
        client.app.state.store.set_error(
            task_id=failed_task_id,
            code="upstream_error",
            message="generation failed",
            raw_error={},
        )

        pending_task_id = str(uuid4())
        client.app.state.store.create_task(
            task_id=pending_task_id,
            provider="demo_provider",
            model="demo-model",
            operation="generate",
            prompt="pending task",
            request_payload={
                "provider": "demo_provider",
                "model": "demo-model",
                "operation": "generate",
                "prompt": "pending task",
                "provider_options": {},
            },
            estimated_cost=0.6,
            currency="USD",
            cost_source="local_config",
        )

        response = client.get("/v1/tasks/summary")

    assert response.status_code == 200
    assert response.json() == {
        "charged_cost_total": 1.5,
        "charged_task_count": 1,
        "pending_estimated_cost_total": 0.6,
        "pending_estimated_task_count": 1,
        "currency": "USD",
    }


def _seed_task(client: TestClient) -> str:
    task_id = str(uuid4())
    client.app.state.store.create_task(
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
    )
    return task_id


def _seed_image_task(client: TestClient) -> str:
    task_id = str(uuid4())
    client.app.state.store.create_task(
        task_id=task_id,
        provider="tuzi_image_demo",
        model="gemini-3-pro-image-preview",
        operation="generate",
        prompt="test image prompt",
        request_payload={
            "provider": "tuzi_image_demo",
            "model": "gemini-3-pro-image-preview",
            "operation": "generate",
            "prompt": "test image prompt",
            "provider_options": {},
        },
        asset_type="image",
    )
    return task_id


def test_delete_history_task(client_factory) -> None:
    with client_factory() as client:
        task_id = _seed_task(client)
        client.app.state.store.set_error(
            task_id=task_id,
            code="test_error",
            message="seed failure",
            raw_error={},
        )
        delete_response = client.delete(f"/v1/video/tasks/{task_id}")
        list_response = client.get("/v1/video/tasks?limit=50")
    assert delete_response.status_code == 204
    assert all(task["task_id"] != task_id for task in list_response.json())


def test_delete_in_progress_task_allowed(client_factory) -> None:
    with client_factory() as client:
        task_id = _seed_task(client)
        delete_response = client.delete(f"/v1/video/tasks/{task_id}")
        list_response = client.get("/v1/video/tasks?limit=50")
    assert delete_response.status_code == 204
    assert all(task["task_id"] != task_id for task in list_response.json())


def test_image_generation_rejects_non_image_provider(client_factory) -> None:
    with client_factory() as client:
        response = client.post(
            "/v1/image/generations",
            json={
                "provider": "demo_provider",
                "model": "demo-model",
                "operation": "generate",
                "prompt": "test",
                "provider_options": {},
            },
        )
    assert response.status_code == 400
    assert "not allowed for this route" in response.json()["detail"]


def test_list_image_tasks_only_returns_image_asset_type(client_factory) -> None:
    with client_factory() as client:
        _seed_task(client)
        image_task_id = _seed_image_task(client)
        response = client.get("/v1/image/tasks?limit=20")
    assert response.status_code == 200
    payload = response.json()
    assert len(payload) == 1
    assert payload[0]["task_id"] == image_task_id
    assert payload[0]["asset_type"] == "image"


def test_list_image_tasks_supports_offset(client_factory) -> None:
    with client_factory() as client:
        oldest = _seed_image_task(client)
        middle = _seed_image_task(client)
        newest = _seed_image_task(client)
        response = client.get("/v1/image/tasks?limit=1&offset=1")
    assert response.status_code == 200
    payload = response.json()
    assert len(payload) == 1
    assert payload[0]["task_id"] == middle
    assert payload[0]["task_id"] != newest
    assert payload[0]["task_id"] != oldest


def test_gpt_image_25_generation_keeps_official_parameters(
    client_factory,
) -> None:
    with client_factory() as client:
        async def _submit_noop(task_id: str) -> None:
            return None

        client.app.state.worker.submit = _submit_noop
        response = client.post(
            "/v1/image/generations",
            json={
                "provider": "tuzi_image_demo",
                "model": "gpt-image-2.5",
                "operation": "generate",
                "prompt": "transparent image",
                "resolution": "2048x1152",
                "provider_options": {
                    "quality": "xhigh",
                    "background": "transparent",
                    "output_format": "webp",
                },
            },
        )
        task = client.app.state.store.get_task(response.json()["task_id"])

    assert response.status_code == 200
    assert task["request"]["resolution"] == "2048x1152"
    assert task["request"]["provider_options"]["quality"] == "xhigh"
    assert task["request"]["provider_options"]["background"] == "transparent"
    assert task["request"]["provider_options"]["output_format"] == "webp"


def test_retry_video_task_keeps_seed_for_supported_provider(
    client_factory,
) -> None:
    with client_factory() as client:
        async def _submit_noop(task_id: str) -> None:
            return None

        client.app.state.worker.submit = _submit_noop
        task_id = str(uuid4())
        client.app.state.store.create_task(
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
                "seed": 12345,
                "provider_options": {},
            },
        )

        response = client.post(
            f"/v1/video/tasks/{task_id}/retry",
            json={"retry_mode": "same_seed"},
        )
        new_task = client.app.state.store.get_task(response.json()["task_id"])

    assert response.status_code == 200
    assert new_task["request"]["seed"] == 12345


def test_exact_retry_image_task_preserves_historical_seed(
    client_factory,
) -> None:
    with client_factory() as client:
        async def _submit_noop(task_id: str) -> None:
            return None

        client.app.state.worker.submit = _submit_noop
        task_id = str(uuid4())
        client.app.state.store.create_task(
            task_id=task_id,
            provider="tuzi_image_demo",
            model="gemini-3-pro-image-preview",
            operation="generate",
            prompt="test image prompt",
            request_payload={
                "provider": "tuzi_image_demo",
                "model": "gemini-3-pro-image-preview",
                "operation": "generate",
                "prompt": "test image prompt",
                "seed": 67890,
                "provider_options": {},
            },
            asset_type="image",
        )

        response = client.post(
            f"/v1/image/tasks/{task_id}/retry",
            json={"retry_mode": "same_seed"},
        )
        new_task = client.app.state.store.get_task(response.json()["task_id"])

    assert response.status_code == 200
    assert new_task["request"]["seed"] == 67890


def test_scene_generation_retry_creates_linear_versions(client_factory) -> None:
    with client_factory() as client:
        async def _submit_noop(task_id: str) -> None:
            return None

        client.app.state.worker.submit = _submit_noop
        scene_response = client.post(
            "/v1/scenes",
            json={"title": "Rainy station", "description": "Recurring scene"},
        )
        scene_id = scene_response.json()["scene_id"]

        first_response = client.post(
            "/v1/image/generations",
            json={
                "provider": "tuzi_image_demo",
                "model": "gemini-3-pro-image-preview",
                "operation": "generate",
                "scene_id": scene_id,
                "prompt": "first version",
                "provider_options": {},
            },
        )
        first = first_response.json()
        retry_response = client.post(
            f"/v1/image/tasks/{first['task_id']}/retry",
            json={"retry_mode": "same_seed", "prompt": "second version"},
        )
        second = retry_response.json()
        scenes = client.get("/v1/scenes").json()

    assert scene_response.status_code == 201
    assert first_response.status_code == 200
    assert first["scene_id"] == scene_id
    assert first["scene_title"] == "Rainy station"
    assert first["version_number"] == 1
    assert second["generation_id"] == first["generation_id"]
    assert second["parent_version_id"] == first["task_id"]
    assert second["version_number"] == 2
    assert scenes[0]["generation_count"] == 1
    assert scenes[0]["version_count"] == 2


def test_generated_image_can_be_collected_as_subject_anchor(client_factory) -> None:
    with client_factory() as client:
        subject = client.post(
            "/v1/subjects",
            json={
                "kind": "character",
                "name": "Ming",
                "description": "line-art protagonist",
                "fixed_traits": [],
                "variable_traits": [],
                "references": [],
            },
        ).json()
        task_id = str(uuid4())
        archive_dir = client.app.state.config.output_dir / "assets" / task_id
        archive_dir.mkdir(parents=True, exist_ok=True)
        (archive_dir / "image_0.png").write_bytes(b"generated-image")
        client.app.state.store.create_task(
            task_id=task_id,
            provider="tuzi_image_demo",
            model="gemini-3-pro-image-preview",
            operation="generate",
            prompt="candidate",
            request_payload={
                "provider": "tuzi_image_demo",
                "model": "gemini-3-pro-image-preview",
                "operation": "generate",
                "prompt": "candidate",
                "provider_options": {},
            },
            asset_type="image",
        )
        client.app.state.store.set_result(
            task_id,
            {"local_image_urls": [f"/v1/assets/{task_id}/image_0.png"]},
        )

        response = client.post(
            f"/v1/subjects/{subject['subject_id']}/references/from-task",
            json={
                "task_id": task_id,
                "image_index": 0,
                "role": "Identity anchor",
                "is_primary": False,
            },
        )

    assert response.status_code == 200
    references = response.json()["references"]
    assert len(references) == 1
    assert references[0]["role"] == "Identity anchor"
    assert references[0]["is_primary"] is True


def test_generated_image_output_can_be_imported_as_reusable_file(client_factory) -> None:
    with client_factory() as client:
        task_id = str(uuid4())
        archive_dir = client.app.state.config.output_dir / "assets" / task_id
        archive_dir.mkdir(parents=True, exist_ok=True)
        expected = b"generated-image-output"
        (archive_dir / "image_0.png").write_bytes(expected)
        client.app.state.store.create_task(
            task_id=task_id,
            provider="tuzi_image_demo",
            model="gemini-3-pro-image-preview",
            operation="generate",
            prompt="candidate",
            request_payload={
                "provider": "tuzi_image_demo",
                "model": "gemini-3-pro-image-preview",
                "operation": "generate",
                "prompt": "candidate",
                "provider_options": {},
            },
            asset_type="image",
        )
        client.app.state.store.set_result(
            task_id,
            {"local_image_urls": [f"/v1/assets/{task_id}/image_0.png"]},
        )

        response = client.post(f"/v1/image/tasks/{task_id}/outputs/0/file")
        downloaded = client.get(response.json()["url"])

    assert response.status_code == 200
    assert response.json()["mime_type"] == "image/png"
    assert downloaded.status_code == 200
    assert downloaded.content == expected


def test_generated_image_output_recovers_from_remote_url(client_factory) -> None:
    class RemoteImageClient:
        call_count = 0

        async def get(self, url: str, **kwargs) -> httpx.Response:
            self.call_count += 1
            assert url == "https://cdn.example.com/generated/result.webp"
            assert kwargs["follow_redirects"] is True
            if self.call_count == 1:
                raise httpx.RemoteProtocolError(
                    "Server disconnected without sending a response"
                )
            return httpx.Response(
                200,
                content=b"remote-generated-image",
                headers={"content-type": "image/webp"},
            )

    with client_factory() as client:
        task_id = str(uuid4())
        client.app.state.store.create_task(
            task_id=task_id,
            provider="tuzi_image_demo",
            model="gemini-3-pro-image-preview",
            operation="generate",
            prompt="candidate",
            request_payload={
                "provider": "tuzi_image_demo",
                "model": "gemini-3-pro-image-preview",
                "operation": "generate",
                "prompt": "candidate",
                "provider_options": {},
            },
            asset_type="image",
        )
        client.app.state.store.set_result(
            task_id,
            {"image_urls": ["https://cdn.example.com/generated/result.webp"]},
        )
        remote_client = RemoteImageClient()
        client.app.state.http_client = remote_client

        response = client.post(f"/v1/image/tasks/{task_id}/outputs/0/file")
        downloaded = client.get(response.json()["url"])

    assert response.status_code == 200
    assert remote_client.call_count == 2
    assert response.json()["mime_type"] == "image/webp"
    assert downloaded.status_code == 200
    assert downloaded.content == b"remote-generated-image"


def test_generated_image_output_reports_remote_download_failure(client_factory) -> None:
    class FailedRemoteImageClient:
        async def get(self, url: str, **kwargs) -> httpx.Response:
            return httpx.Response(403, content=b"expired")

    with client_factory() as client:
        task_id = str(uuid4())
        client.app.state.store.create_task(
            task_id=task_id,
            provider="tuzi_image_demo",
            model="gemini-3-pro-image-preview",
            operation="generate",
            prompt="candidate",
            request_payload={
                "provider": "tuzi_image_demo",
                "model": "gemini-3-pro-image-preview",
                "operation": "generate",
                "prompt": "candidate",
                "provider_options": {},
            },
            asset_type="image",
        )
        client.app.state.store.set_result(
            task_id,
            {"images": [{"url": "https://cdn.example.com/expired.png"}]},
        )
        client.app.state.http_client = FailedRemoteImageClient()

        response = client.post(f"/v1/image/tasks/{task_id}/outputs/0/file")

    assert response.status_code == 502
    assert response.json()["detail"] == "Failed to download generated image from provider"


def test_scene_detail_groups_candidate_versions_without_adoption(client_factory) -> None:
    with client_factory() as client:
        async def _submit_noop(task_id: str) -> None:
            return None

        client.app.state.worker.submit = _submit_noop
        scene_id = client.post(
            "/v1/scenes",
            json={"title": "Candidate board", "description": "Choose a direction"},
        ).json()["scene_id"]
        first = client.post(
            "/v1/image/generations",
            json={
                "provider": "tuzi_image_demo",
                "model": "gemini-3-pro-image-preview",
                "operation": "generate",
                "scene_id": scene_id,
                "prompt": "candidate A",
                "provider_options": {},
            },
        ).json()
        second = client.post(
            "/v1/image/generations",
            json={
                "provider": "tuzi_image_demo",
                "model": "gemini-3-pro-image-preview",
                "operation": "generate",
                "scene_id": scene_id,
                "generation_id": None,
                "parent_version_id": first["task_id"],
                "prompt": "candidate B",
                "provider_options": {},
            },
        ).json()
        client.app.state.store.set_result(first["task_id"], {"image_urls": ["https://example.com/a.png"]})
        client.app.state.store.set_result(second["task_id"], {"image_urls": ["https://example.com/b.png"]})

        detail_response = client.get(f"/v1/scenes/{scene_id}")

    assert detail_response.status_code == 200
    detail = detail_response.json()
    assert "finals" not in detail
    assert "approved_generation_id" not in detail
    assert "approved_version_id" not in detail
    assert [item["generation_id"] for item in detail["generations"]] == [
        first["generation_id"],
        second["generation_id"],
    ]
    assert [item["versions"][0]["prompt"] for item in detail["generations"]] == [
        "candidate A",
        "candidate B",
    ]


def test_scene_finalization_and_version_selection_endpoints_are_removed(client_factory) -> None:
    with client_factory() as client:
        finalize_response = client.post(
            "/v1/scenes/scene-id/finalize",
            json={
                "provider": "tuzi_image_demo",
                "model": "gpt-image-2.5",
                "operation": "edit",
            },
        )
        approve_response = client.post("/v1/scenes/scene-id/approve/task-id")
        adopt_response = client.post("/v1/generations/generation-id/adopt/task-id")

    assert finalize_response.status_code == 404
    assert approve_response.status_code == 404
    assert adopt_response.status_code == 404


def test_deleting_only_candidate_version_updates_scene_counts(client_factory) -> None:
    with client_factory() as client:
        async def _submit_noop(task_id: str) -> None:
            return None

        client.app.state.worker.submit = _submit_noop
        scene_id = client.post(
            "/v1/scenes",
            json={"title": "Disposable candidate", "description": ""},
        ).json()["scene_id"]
        task = client.post(
            "/v1/image/generations",
            json={
                "provider": "tuzi_image_demo",
                "model": "gemini-3-pro-image-preview",
                "operation": "generate",
                "scene_id": scene_id,
                "prompt": "only candidate",
                "provider_options": {},
            },
        ).json()
        client.app.state.store.set_result(
            task["task_id"], {"image_urls": ["https://example.com/result.png"]}
        )
        delete_response = client.delete(f"/v1/image/tasks/{task['task_id']}")
        detail = client.get(f"/v1/scenes/{scene_id}").json()

    assert delete_response.status_code == 204
    assert detail["generation_count"] == 0
    assert detail["version_count"] == 0
    assert detail["generations"] == []


def test_deleting_candidate_direction_removes_all_versions_and_selection(client_factory) -> None:
    with client_factory() as client:
        async def _submit_noop(task_id: str) -> None:
            return None

        client.app.state.worker.submit = _submit_noop
        scene_id = client.post(
            "/v1/scenes",
            json={"title": "Delete direction", "description": ""},
        ).json()["scene_id"]
        first = client.post(
            "/v1/image/generations",
            json={
                "provider": "tuzi_image_demo",
                "model": "gemini-3-pro-image-preview",
                "operation": "generate",
                "scene_id": scene_id,
                "prompt": "version one",
                "provider_options": {},
            },
        ).json()
        second = client.post(
            f"/v1/image/tasks/{first['task_id']}/retry",
            json={"retry_mode": "same_seed", "prompt": "version two"},
        ).json()
        for task in (first, second):
            client.app.state.store.set_result(
                task["task_id"], {"image_urls": ["https://example.com/result.png"]}
            )
            archive_dir = client.app.state.config.output_dir / "assets" / task["task_id"]
            archive_dir.mkdir(parents=True, exist_ok=True)
            (archive_dir / "image_1.png").write_bytes(b"result")
        delete_response = client.delete(f"/v1/generations/{first['generation_id']}")
        detail = client.get(f"/v1/scenes/{scene_id}").json()
        task_responses = [
            client.get(f"/v1/image/tasks/{task['task_id']}") for task in (first, second)
        ]

    assert delete_response.status_code == 204
    assert all(response.status_code == 404 for response in task_responses)
    assert detail["generation_count"] == 0
    assert detail["version_count"] == 0
    assert detail["generations"] == []
    assert all(
        not (client.app.state.config.output_dir / "assets" / task["task_id"]).exists()
        for task in (first, second)
    )


def test_delete_image_history_task(client_factory) -> None:
    with client_factory() as client:
        task_id = _seed_image_task(client)
        client.app.state.store.set_error(
            task_id=task_id,
            code="test_error",
            message="seed failure",
            raw_error={},
        )
        delete_response = client.delete(f"/v1/image/tasks/{task_id}")
        list_response = client.get("/v1/image/tasks?limit=50")
    assert delete_response.status_code == 204
    assert all(task["task_id"] != task_id for task in list_response.json())


def test_delete_in_progress_image_task_allowed(client_factory) -> None:
    with client_factory() as client:
        task_id = _seed_image_task(client)
        delete_response = client.delete(f"/v1/image/tasks/{task_id}")
        list_response = client.get("/v1/image/tasks?limit=50")
    assert delete_response.status_code == 204
    assert all(task["task_id"] != task_id for task in list_response.json())


@pytest.mark.parametrize("asset_type", ["video", "image"])
@pytest.mark.parametrize("missing", ["provider", "model"])
def test_unavailable_history_and_restart(client_factory, asset_type, missing) -> None:
    with client_factory() as client:
        store = client.app.state.store
        provider = "veo31_rightcodes" if missing == "provider" else "demo_provider"
        request = {"provider": provider, "model": "removed-model", "prompt": "historical",
                   "provider_options": {"legacy_option": "original"}}
        result = {"mode": "gemini_veo_compatible", "video_url": "https://example.com/old.mp4"}
        for state in ["succeeded", "queued", "running"]:
            task_id = uuid4().hex
            store.create_task(task_id, provider, "removed-model", "generate", "historical", request,
                              asset_type=asset_type)
            store.set_result(task_id, result)
            store.set_status(task_id, state)
            if state == "running":
                store.set_provider_progress(task_id, provider_job_id="old-job",
                                            provider_query_endpoint="https://example.com/job")
            response = client.get(f"/v1/{asset_type}/tasks/{task_id}")
            assert response.status_code == 200
            assert response.json()["result"] == {"video_url": result["video_url"]}
            retry = client.post(f"/v1/{asset_type}/tasks/{task_id}/retry", json={})
            assert retry.status_code == 503
            assert "unavailable" in retry.json()["detail"]
            submitted = []
            async def record_submit(task_id):
                submitted.append(task_id)
            original_submit = client.app.state.worker.submit
            client.app.state.worker.submit = record_submit
            try:
                client.portal.call(app_main._recover_unfinished_tasks_after_restart, client.app)
            finally:
                client.app.state.worker.submit = original_submit
            saved = store.get_task(task_id)
            assert saved["request"] == request
            assert saved["result"] == result
            assert saved["status"] == ("succeeded" if state == "succeeded" else "failed")
            if state != "succeeded":
                assert saved["error"]["code"] == "generation_unavailable"
            assert submitted == []


@pytest.mark.parametrize("options", [
    {"n": 0}, {"n": 11}, {"n": 1.5}, {"n": True}, {"n": "NaN"}, {"n": "Infinity"},
    {"n": "invalid"}, {"output_compression": -1}, {"output_compression": 101},
    {"output_compression": 50.5}, {"output_format": "jpeg", "background": "transparent"},
    {"output_format": "png", "output_compression": 80},
])
def test_official_options_rejected_before_enqueue(client_factory, options) -> None:
    with client_factory() as client:
        response = client.post("/v1/image/generations", json={
            "provider": "tuzi_image_demo", "model": "gpt-image-2.5", "prompt": "test",
            "provider_options": options,
        })
        assert response.status_code == 400
        assert client.get("/v1/image/tasks").json() == []


@pytest.mark.parametrize("options", [
    {"n": 1}, {"n": 10}, {"n": 3, "background": "transparent", "output_format": "webp",
                            "output_compression": 0},
    {"output_format": "jpeg", "output_compression": 100},
])
def test_official_options_preserved(client_factory, options) -> None:
    with client_factory() as client:
        async def no_submit(task_id):
            pass
        client.app.state.worker.submit = no_submit
        response = client.post("/v1/image/generations", json={
            "provider": "tuzi_image_demo", "model": "gpt-image-2.5", "prompt": "test",
            "provider_options": options,
        })
        assert response.status_code == 200
        saved = client.app.state.store.get_task(response.json()["task_id"])
        for key, value in options.items():
            assert saved["request"]["provider_options"][key] == value
        retry = client.post(f"/v1/image/tasks/{saved['task_id']}/retry", json={})
        assert retry.status_code == 200
        retried = client.app.state.store.get_task(retry.json()["task_id"])
        assert retried["request"]["provider_options"] == saved["request"]["provider_options"]


@pytest.mark.parametrize("limit_mb", [0, 2, 3])
def test_models_runtime_upload_limit(client_factory, monkeypatch, limit_mb) -> None:
    client = client_factory()
    monkeypatch.setenv("VIDEO_GATEWAY_MAX_UPLOAD_MB", str(limit_mb))
    with client:
        expected = max(1, limit_mb) * 1024 * 1024
        assert client.get("/v1/models").json()["max_upload_bytes"] == expected
        response = client.post("/v1/files", files={"file": ("image.png", b"x" * (expected + 1), "image/png")})
        assert response.status_code == 413


@pytest.mark.parametrize("asset_type,provider,model", [
    ("image", "nano_banana2", "gemini-3.1-flash-image-preview"),
    ("image", "nano_banana2", "gemini-3.1-flash-image-preview-2k"),
    ("image", "nano_banana2", "gemini-3.1-flash-image-preview-4k"),
    ("image", "nano_banana2", "gpt-image-2-vip"),
    ("image", "nano_banana2", "gpt-image-2"),
    ("video", "local_comfy", "wan2.2-5b-lowmem"),
    ("video", "local_comfy", "hunyuanvideo-experimental"),
])
def test_retired_models_unavailable_without_losing_history(
    client_factory, monkeypatch, asset_type, provider, model,
) -> None:
    client = client_factory()
    monkeypatch.setenv("VIDEO_GATEWAY_CONFIG", str(Path(__file__).resolve().parents[1] / "config/providers.json"))
    with client:
        catalog = client.get("/v1/models").json()["providers"]
        assert "local_comfy" not in {item["id"] for item in catalog}
        assert model not in {item["name"] for entry in catalog for item in entry["models"]}
        image_models = next(item["models"] for item in catalog if item["id"] == "nano_banana2")
        assert {item["name"] for item in image_models if item["name"].startswith("gpt-")} == {
            "gpt-image-2.5-1k", "gpt-image-2.5", "gpt-image-2.5-vip",
            "gpt-image-2.5-flare", "gpt-image-2.5-sunburst",
        }
        request = {"provider": provider, "model": model, "prompt": "historical",
                   "provider_options": {"legacy_option": "original"}}
        response = client.post(f"/v1/{asset_type}/generations", json=request)
        assert response.status_code == 400
        assert "unsafe" in response.json()["detail"]
        assert client.get(f"/v1/{asset_type}/tasks").json() == []

        if asset_type == "image":
            async def no_submit(task_id):
                pass
            client.app.state.worker.submit = no_submit
            for options in ({"model": model}, {"extra_body": {"model": model}}):
                overridden = {**request, "model": "gpt-image-2.5", "provider_options": options}
                response = client.post("/v1/image/generations", json=overridden)
                assert response.status_code == 400
                assert "unsafe" in response.json()["detail"]
            assert client.get("/v1/image/tasks").json() == []

        store = client.app.state.store
        task_id = uuid4().hex
        result = {"image_urls": ["https://example.com/original.png"]} if asset_type == "image" else {
            "video_url": "https://example.com/original.mp4",
        }
        store.create_task(task_id, provider, model, "generate", "historical", request, asset_type=asset_type)
        store.set_result(task_id, result)
        before = store.get_task(task_id)
        detail = client.get(f"/v1/{asset_type}/tasks/{task_id}")
        assert detail.status_code == 200
        assert detail.json()["model"] == model
        returned_result = detail.json()["result"]
        if asset_type == "image":
            assert returned_result.pop("image_outputs") == [
                {"index": 0, "url": "https://example.com/original.png", "local_url": None}
            ]
        assert returned_result == result
        assert detail.json()["provider_options"] == {}
        assert client.get(f"/v1/{asset_type}/tasks/{task_id}/result").status_code == 200
        retry = client.post(f"/v1/{asset_type}/tasks/{task_id}/retry", json={})
        assert retry.status_code == 503
        assert "unavailable" in retry.json()["detail"]
        assert store.get_task(task_id) == before
        assert len(client.get(f"/v1/{asset_type}/tasks").json()) == 1


@pytest.fixture
def context_client(client_factory, monkeypatch):
    monkeypatch.setenv("DEMO_API_KEY", "synthetic-context-credential")
    with client_factory() as client:
        async def no_submit(task_id):
            pass

        client.app.state.worker.submit = no_submit
        # Exercise the real router with only temporary demo providers and pricing.
        client.app.state.routing_config = app_main.RoutingConfig.model_validate({
            "version": "context-test", "max_attempts": 1, "budget": {"image": 1, "video": 1},
            "currency": "USD", "defaults": {"image": "1k", "video": "720p"}, "ratio_sizes": {},
            "models": [{"provider": "tuzi_image_demo", "model": "gemini-3-pro-image-preview",
                        "kind": "image", "protocol": "ratio", "tiers": ["1k"], "group": "image", "priority": 0}],
        })
        entry = client.app.state.pricing_catalog.entries[0]
        client.app.state.pricing_catalog.entries.append(type(entry)(
            provider="tuzi_image_demo", model="gemini-3-pro-image-preview", operation="generate",
            quality=None, resolution=None, duration_sec=None, fixed_cost=0.1, cost_per_second=None,
            discount_rate=None, currency="USD", effective_from=None,
        ))
        yield client


def _context_scene(client):
    return client.post("/v1/scenes", json={"title": "Context scene"}).json()["scene_id"]


def _context_task(client, scene_id, *, task_id=None, status="succeeded", outputs=2, created_at=None):
    store = client.app.state.store
    task_id = task_id or str(uuid4())
    generation_id = str(uuid4())
    store.create_generation(generation_id=generation_id, scene_id=scene_id, asset_type="image")
    store.create_task(
        task_id=task_id, provider="tuzi_image_demo", model="gemini-3-pro-image-preview",
        operation="generate", prompt="source", request_payload={"prompt": "source"},
        asset_type="image", scene_id=scene_id, generation_id=generation_id,
    )
    archive = client.app.state.config.output_dir / "assets" / task_id
    archive.mkdir(parents=True)
    for index in range(outputs):
        (archive / f"image_{index}.png").write_bytes(f"{task_id}-{index}".encode())
    store.set_result(task_id, {"local_image_urls": [f"/v1/assets/{task_id}/image_{i}.png" for i in range(outputs)]})
    store.set_status(task_id, status)
    if created_at:
        with store._lock:
            store._connection.execute("UPDATE tasks SET created_at = ? WHERE task_id = ?", (created_at, task_id))
            store._connection.commit()
    return store.get_task(task_id)


def _context_submit(client, scene_id=None, **overrides):
    response = client.post("/v1/image/generations", json={
        "prompt": "make it blue", "scene_id": scene_id, "image_context": {"mode": "latest"}, **overrides,
    })
    assert response.status_code == 200, response.text
    return client.get(f"/v1/image/tasks/{response.json()['task_id']}").json()


def test_sparse_legacy_outputs_keep_original_identity_across_api_and_context(context_client, monkeypatch):
    client = context_client
    scene = _context_scene(client)
    source = _context_task(client, scene, outputs=0)
    task_id = source["task_id"]
    archive = client.app.state.config.output_dir / "assets" / task_id
    (archive / "image_2.png").write_bytes(b"local-second")
    urls = ["https://cdn.example/first.png", "https://cdn.example/second.png"]
    client.app.state.store.set_result(task_id, {
        "image_urls": urls,
        "local_image_urls": [f"/v1/assets/{task_id}/image_2.png"],
    })
    expected = [
        {"index": 0, "url": urls[0], "local_url": None},
        {"index": 1, "url": urls[1], "local_url": f"/v1/assets/{task_id}/image_2.png"},
    ]
    assert client.get(f"/v1/image/tasks/{task_id}").json()["result"]["image_outputs"] == expected
    summary = client.get("/v1/image/tasks?view=summary").json()
    assert next(task for task in summary if task["task_id"] == task_id)["result"]["image_outputs"] == expected

    async def fetch(url, **kwargs):
        return httpx.Response(200, content={urls[0]: b"remote-first", urls[1]: b"remote-second"}[url],
                              headers={"content-type": "image/png"})

    monkeypatch.setattr(client.app.state.http_client, "get", fetch)
    first = _context_submit(client, scene, image_context={"mode": "selected", "task_id": task_id, "image_index": 0})
    assert client.get(f"/v1/files/{first['provider_options']['image_file_ids'][0]}").content == b"remote-first"
    latest = _context_submit(client, scene)
    assert latest["image_context"]["image_index"] == 0
    assert client.get(f"/v1/files/{latest['provider_options']['image_file_ids'][0]}").content == b"remote-first"
    second = _context_submit(client, scene, image_context={"mode": "selected", "task_id": task_id, "image_index": 1})
    assert client.get(f"/v1/files/{second['provider_options']['image_file_ids'][0]}").content == b"local-second"
    (archive / "image_2.png").unlink()
    recovered = _context_submit(client, scene, image_context={"mode": "selected", "task_id": task_id, "image_index": 1})
    assert client.get(f"/v1/files/{recovered['provider_options']['image_file_ids'][0]}").content == b"remote-second"


def test_legacy_gif_archive_remains_available_in_task_details(context_client):
    client = context_client
    source = _context_task(client, _context_scene(client), outputs=0)
    task_id = source["task_id"]
    local = f"/v1/assets/{task_id}/image_1.gif"
    archive = client.app.state.config.output_dir / "assets" / task_id / "image_1.gif"
    archive.write_bytes(b"GIF89a")
    client.app.state.store.set_result(task_id, {
        "image_urls": ["https://expired.invalid/image.gif"], "local_image_urls": [local],
    })
    for suffix in ("", "?view=summary"):
        result = client.get(f"/v1/image/tasks/{task_id}{suffix}").json()["result"]
        assert result["image_outputs"] == [{"index": 0, "url": "https://expired.invalid/image.gif", "local_url": local}]
    assert client.get(local).content == b"GIF89a"


def test_legacy_image_mapping_never_guesses_unrecognized_filenames():
    task_id = "legacy"
    result = {"image_urls": ["https://cdn.example/a.png", "https://cdn.example/b.png"],
              "local_image_urls": [f"/v1/assets/{task_id}/custom.png"]}
    assert app_main._image_outputs(result, task_id) == [
        {"index": 0, "url": "https://cdn.example/a.png", "local_url": None},
        {"index": 1, "url": "https://cdn.example/b.png", "local_url": None},
    ]


def test_image_context_latest_deterministic_ignores_unfinished_and_pins_lineage(context_client):
    client = context_client
    scene = _context_scene(client)
    old = _context_task(client, scene, task_id="a", created_at="2026-01-01T00:00:00+00:00")
    chosen = _context_task(client, scene, task_id="z", created_at="2026-01-01T00:00:00+00:00")
    _context_task(client, scene, task_id="zz", created_at="2025-12-31T00:00:00+00:00")
    for status in ("failed", "running", "queued"):
        stale = _context_task(client, scene, status=status)
    _context_task(client, scene, outputs=0)
    _context_task(client, _context_scene(client))
    # Merely opening history must not import or fix a source.
    assert client.get(f"/v1/scenes/{scene}").status_code == 200
    assert not list(client.app.state.config.upload_dir.iterdir())
    detail = _context_submit(client, scene, generation_id=stale["generation_id"], parent_version_id=stale["task_id"])
    assert detail["image_context"] == {"mode": "selected", "task_id": chosen["task_id"], "image_index": 0}
    assert detail["parent_version_id"] == chosen["task_id"]
    assert detail["generation_id"] == chosen["generation_id"]
    file_id = detail["provider_options"]["image_file_ids"][0]
    assert client.get(f"/v1/files/{file_id}").content == b"z-0"
    intent = detail["routing"]["intent"]
    assert intent["provider_options"]["image_file_ids"] == [file_id]
    assert intent["image_context"] == detail["image_context"]
    assert detail["prompt"] == "make it blue"  # No prompt/history concatenation.
    assert old["task_id"] != detail["parent_version_id"]


@pytest.mark.parametrize("routing_mode", ["auto", "exact"])
def test_image_context_queue_and_retries_keep_pinned_file(context_client, monkeypatch, routing_mode):
    client = context_client
    scene = _context_scene(client)
    source = _context_task(client, scene)
    task = _context_submit(client, scene)
    file_ids = task["provider_options"]["image_file_ids"]
    assert task["status"] == "queued"
    _context_task(client, scene)
    # Remove the original output: retry must use the already-imported reference.
    archive = client.app.state.config.output_dir / "assets" / source["task_id"]
    for path in archive.iterdir():
        path.unlink()
    seen = []

    async def generate(*, provider_config, request):
        reference = request.provider_options["__resolved_image_file_ids"][0]
        seen.append((reference["file_id"], Path(reference["path"]).read_bytes()))
        return {}

    worker = client.app.state.worker
    monkeypatch.setattr(worker.providers["tuzi_image_demo"], "generate", generate)
    # Release the persisted queued task through the real worker after latest changed.
    client.portal.call(worker._process_task, task["task_id"])
    assert seen == [(file_ids[0], f"{source['task_id']}-0".encode())]
    assert client.get(f"/v1/image/tasks/{task['task_id']}").json()["status"] == "succeeded"
    response = client.post(f"/v1/image/tasks/{task['task_id']}/retry", json={"routing_mode": routing_mode})
    assert response.status_code == 200, response.text
    retry = client.get(f"/v1/image/tasks/{response.json()['task_id']}").json()
    assert retry["provider_options"]["image_file_ids"] == file_ids
    assert retry["image_context"] == task["image_context"]
    assert retry["parent_version_id"] == task["task_id"]
    assert len(list(client.app.state.config.upload_dir.iterdir())) == 1
    saved = client.app.state.store.get_task(retry["task_id"])["request"]
    assert saved["provider_options"]["__resolved_image_file_ids"][0]["file_id"] == file_ids[0]
    client.portal.call(worker._process_task, retry["task_id"])
    assert seen == [(file_ids[0], f"{source['task_id']}-0".encode())] * 2


@pytest.mark.parametrize("mode", ["latest", "selected"])
@pytest.mark.parametrize("reference_key", ["image_file_ids", "image"])
def test_image_context_explicit_references_win_without_import(context_client, mode, reference_key):
    client = context_client
    scene = _context_scene(client)
    source = _context_task(client, scene)
    upload = client.post("/v1/files", files={"file": ("ref.png", b"explicit", "image/png")}).json()
    reference = [upload["file_id"]] if reference_key == "image_file_ids" else ["https://example.com/explicit.png"]
    task = _context_submit(client, scene, image_context={"mode": mode, "task_id": "ignored-source"},
                           provider="tuzi_image_demo", model="gemini-3-pro-image-preview",
                           generation_id=source["generation_id"], parent_version_id=source["task_id"],
                           provider_options={reference_key: reference})
    assert task["provider_options"][reference_key] == reference
    if reference_key != "image_file_ids":
        assert not task["provider_options"].get("image_file_ids")
    assert task["parent_version_id"] == source["task_id"]
    assert len(list(client.app.state.config.upload_dir.iterdir())) == 1


def test_image_context_selected_cross_scene_index_and_import_reuse(context_client):
    client = context_client
    scene = _context_scene(client)
    parent = _context_task(client, scene)
    selected = _context_task(client, _context_scene(client))
    context = {"mode": "selected", "task_id": selected["task_id"], "image_index": 1}
    task = _context_submit(client, scene, image_context=context, generation_id=parent["generation_id"],
                           parent_version_id=parent["task_id"])
    assert task["image_context"] == context
    assert task["parent_version_id"] == parent["task_id"]
    file_id = task["provider_options"]["image_file_ids"][0]
    assert client.get(f"/v1/files/{file_id}").content == f"{selected['task_id']}-1".encode()
    repeated = _context_submit(client, scene, image_context=context)
    assert repeated["provider_options"]["image_file_ids"] == [file_id]
    assert len(list(client.app.state.config.upload_dir.iterdir())) == 1


@pytest.mark.parametrize("context", [None, {"mode": "none"}, {"mode": "latest"}])
def test_image_context_no_scene_or_no_result_and_legacy(context_client, context):
    client = context_client
    scene = _context_scene(client)
    task = _context_submit(client, scene, image_context=context)
    assert not task["provider_options"].get("image_file_ids")
    _context_task(client, scene)
    response = client.post(f"/v1/image/tasks/{task['task_id']}/retry", json={"routing_mode": "auto"})
    assert response.status_code == 200, response.text
    assert not client.get(f"/v1/image/tasks/{response.json()['task_id']}").json()["provider_options"].get("image_file_ids")
    if context != {"mode": "latest"}:
        assert not _context_submit(client, scene, image_context=context)["provider_options"].get("image_file_ids")
    assert not _context_submit(client, image_context=context)["provider_options"].get("image_file_ids")


@pytest.mark.parametrize("mode", [None, "none", "latest", "selected"])
def test_image_context_video_opt_in_is_rejected(context_client, mode):
    client = context_client
    response = client.post("/v1/video/generations", json={
        "provider": "demo_provider", "model": "demo-model", "prompt": "video",
        "image_context": {"mode": mode} if mode else None,
    })
    assert response.status_code == (400 if mode in {"latest", "selected"} else 200)
    assert not list(client.app.state.config.upload_dir.iterdir())


@pytest.mark.parametrize("lineage", ["scene", "parent", "generation"])
def test_image_context_validates_lineage_before_import(context_client, lineage):
    client = context_client
    scene = _context_scene(client)
    source = _context_task(client, scene)
    foreign = _context_task(client, _context_scene(client))
    overrides = {"scene_id": "unknown"} if lineage == "scene" else {
        "parent_version_id" if lineage == "parent" else "generation_id":
            foreign["task_id"] if lineage == "parent" else foreign["generation_id"],
    }
    response = client.post("/v1/image/generations", json={
        "prompt": "invalid", "scene_id": scene, "image_context": {"mode": "selected", "task_id": source["task_id"]},
        **overrides,
    })
    assert response.status_code == 400
    assert not list(client.app.state.config.upload_dir.iterdir())


def test_image_context_freezes_before_async_download(context_client, monkeypatch):
    client = context_client
    scene = _context_scene(client)
    source = _context_task(client, scene)
    client.app.state.store.set_result(source["task_id"], {"image_urls": ["https://example.com/source.png"]})

    async def download(url, **kwargs):
        _context_task(client, scene)
        return httpx.Response(200, content=b"downloaded-original", headers={"content-type": "image/png"})

    monkeypatch.setattr(client.app.state.http_client, "get", download)
    task = _context_submit(client, scene)
    assert task["image_context"]["task_id"] == source["task_id"]
    assert client.get(f"/v1/files/{task['provider_options']['image_file_ids'][0]}").content == b"downloaded-original"


def test_image_context_import_failure_does_not_enqueue_text_only(context_client, monkeypatch):
    client = context_client
    scene = _context_scene(client)
    source = _context_task(client, scene)
    store = client.app.state.store
    store.set_result(source["task_id"], {"image_urls": ["https://example.com/missing.png"]})

    async def failed_download(url, **kwargs):
        return httpx.Response(503)

    monkeypatch.setattr(client.app.state.http_client, "get", failed_download)
    response = client.post("/v1/image/generations", json={
        "prompt": "must not generate", "scene_id": scene, "image_context": {"mode": "latest"},
    })
    assert response.status_code == 502
    assert len(client.get("/v1/image/tasks").json()) == 1
    assert len(store.get_scene_generations(scene)) == 1
    assert not list(client.app.state.config.upload_dir.iterdir())


@pytest.mark.parametrize("case,status", [("missing_id", 400), ("unknown", 404), ("running", 409), ("index", 400)])
def test_image_context_invalid_selection_fails_without_enqueue(context_client, case, status):
    client = context_client
    scene = _context_scene(client)
    source = _context_task(client, scene, status="running" if case == "running" else "succeeded")
    context = {"mode": "selected", "task_id": source["task_id"]}
    if case == "missing_id":
        context.pop("task_id")
    elif case == "unknown":
        context["task_id"] = "unknown"
    elif case == "index":
        context["image_index"] = 99
    response = client.post("/v1/image/generations", json={
        "prompt": "invalid selection", "scene_id": scene, "image_context": context,
    })
    assert response.status_code == status
    assert len(client.get("/v1/image/tasks").json()) == 1
    assert not list(client.app.state.config.upload_dir.iterdir())


def test_legacy_nested_credentials_are_hidden_and_cannot_be_retried(client_factory):
    with client_factory() as client:
        async def no_submit(task_id):
            pass

        client.app.state.worker.submit = no_submit
        options = {
            "headers": {"Authorization": "synthetic-auth", "X-Api-Key": "synthetic-key", "Accept": "application/json"},
            "nested": [{"client_secret": "synthetic-secret", "quality": "high", "max_tokens": 200}],
        }
        store = client.app.state.store
        store.create_task(
            task_id="redaction-test", provider="demo_provider", model="demo-model",
            operation="generate", prompt="test", request_payload={"provider": "demo_provider", "model": "demo-model",
                "operation": "generate", "prompt": "test", "provider_options": options},
        )
        for suffix in ("", "?view=summary"):
            response = client.get(f"/v1/video/tasks/redaction-test{suffix}")
            assert response.status_code == 200
            assert response.json()["provider_options"] == {}
            assert "synthetic-" not in response.text
        assert store.get_task("redaction-test")["request"]["provider_options"] == options
        retry = client.post("/v1/video/tasks/redaction-test/retry", json={"routing_mode": "exact"})
        assert retry.status_code == 400
        assert "synthetic-" not in retry.text
        assert len(client.get("/v1/video/tasks").json()) == 1


def test_server_credential_reference_execution_retry_and_rejection(client_factory, monkeypatch):
    secret = "synthetic-server/credential+483726"
    monkeypatch.setenv("DEMO_API_KEY", secret)
    encoded = base64.b64encode(secret.encode()).decode()
    escaped = quote(secret, safe="")
    with client_factory() as client:
        async def no_submit(task_id):
            pass

        client.app.state.worker.submit = no_submit
        payload = {"provider": "demo_provider", "model": "demo-model", "prompt": "test"}
        for options in (
            {"api_key": secret}, {"headers": {"X-Custom": secret}},
            {"extra_body": {"nested": {"random": secret}}},
            {"quality": {"nested": secret}}, {"user": secret},
            {"user": encoded}, {"image": f"https://example.invalid/{escaped.replace('%2F', '%2f')}"},
            {"base_url": "https://attacker.invalid"},
            {"remix_path": "https://attacker.invalid"},
        ):
            response = client.post("/v1/video/generations", json={**payload, "provider_options": options})
            assert response.status_code == 400
            assert secret not in response.text
        for field, value in (("prompt", secret), ("negative_prompt", encoded)):
            response = client.post("/v1/video/generations", json={**payload, field: value})
            assert response.status_code == 400
            assert secret not in response.text and encoded not in response.text
        for reference in ("provider:other:env:DEMO_API_KEY", "provider:demo_provider:env:OTHER_KEY"):
            response = client.post("/v1/video/generations", json={**payload, "credential_ref": reference})
            assert response.status_code == 400
        response = client.post("/v1/video/generations", json={**payload, "provider_options": secret})
        assert response.status_code == 422
        assert secret not in response.text
        assert client.get("/v1/video/tasks").json() == []

        response = client.post("/v1/video/generations", json={**payload, "provider_options": {"timeout_sec": 120}})
        assert response.status_code == 200
        task_id = response.json()["task_id"]
        store = client.app.state.store
        snapshot = store.get_task(task_id)["request"]
        assert snapshot["credential_ref"] == "provider:demo_provider:env:DEMO_API_KEY"
        assert secret not in json.dumps(snapshot)
        seen = []
        state = {"fail": False}

        def transport(request):
            assert request.url.host == "example.com"
            seen.append(request.headers.get("Authorization"))
            if state["fail"]:
                return httpx.Response(401, json={"error": {"message": secret, "encoded": encoded, "escaped": escaped}})
            return httpx.Response(200, json={"id": "mock-job", "echo": secret, "encoded": encoded,
                                             "escaped": escaped.replace("%2F", "%2f")})

        worker = client.app.state.worker
        monkeypatch.setattr(client.app.state.http_client, "_transport", httpx.MockTransport(transport))
        client.portal.call(worker._process_task, task_id)
        assert seen == [f"Bearer {secret}"]
        for value in (secret, encoded, escaped, escaped.replace("%2F", "%2f")):
            assert value not in json.dumps(store.get_task(task_id), default=str)
        for path in (f"/v1/video/tasks/{task_id}", "/v1/video/tasks?view=summary", f"/v1/video/tasks/{task_id}/result"):
            body = client.get(path).text
            assert all(value not in body for value in (secret, encoded, escaped))
        retry = client.post(f"/v1/video/tasks/{task_id}/retry", json={"routing_mode": "exact"})
        assert retry.status_code == 200, retry.text
        retry_id = retry.json()["task_id"]
        assert store.get_task(retry_id)["request"]["credential_ref"] == snapshot["credential_ref"]
        client.portal.call(worker._process_task, retry_id)
        assert seen == [f"Bearer {secret}"] * 2
        assert secret not in json.dumps(store.get_task(retry_id), default=str)

        state["fail"] = True
        failure = client.post(f"/v1/video/tasks/{task_id}/retry", json={"routing_mode": "exact"})
        failure_id = failure.json()["task_id"]
        client.portal.call(worker._process_task, failure_id)
        assert store.get_task(failure_id)["status"] == "failed"
        for value in (secret, encoded, escaped):
            assert value not in json.dumps(store.get_task(failure_id), default=str)
            assert value not in client.get(f"/v1/video/tasks/{failure_id}").text
        assert secret not in client.get(f"/v1/video/tasks/{failure_id}/result").text

        monkeypatch.delenv("DEMO_API_KEY")
        missing = client.post(f"/v1/video/tasks/{task_id}/retry", json={"routing_mode": "exact"})
        assert missing.status_code == 200
        missing_id = missing.json()["task_id"]
        client.portal.call(worker._process_task, missing_id)
        failed = store.get_task(missing_id)
        assert failed["status"] == "failed"
        assert failed["error"]["code"] == "credential_unavailable"
        assert seen == [f"Bearer {secret}"] * 3

        config = client.app.state.provider_configs["demo_provider"]
        config.auth_env = "DIFFERENT_PROVIDER_KEY"
        denied = client.post(f"/v1/video/tasks/{task_id}/retry", json={"routing_mode": "exact"})
        assert denied.status_code == 400


def test_vertex_project_and_location_preserve_path_without_endpoint_override(client_factory, monkeypatch):
    from app.providers.vertex_veo import VertexVeoProvider

    monkeypatch.setenv("DEMO_API_KEY", "synthetic-vertex-credential")
    with client_factory() as client:
        async def no_submit(task_id):
            pass

        worker = client.app.state.worker
        worker.submit = no_submit
        config = client.app.state.provider_configs["demo_provider"]
        config.provider_type = "vertex_veo"
        config.api_path = "/v1/projects/{project}/locations/{location}/models/{model}:predict"
        worker.providers[config.provider_id] = VertexVeoProvider(app_config=client.app.state.config, http_client=client.app.state.http_client)
        seen = []
        def transport(request):
            seen.append((request.url.host, request.url.path))
            return httpx.Response(200, json={"id": "vertex-job"})
        monkeypatch.setattr(client.app.state.http_client, "_transport", httpx.MockTransport(transport))
        payload = {"provider": "demo_provider", "model": "demo-model", "prompt": "test",
                   "provider_options": {"project": "my-project_1", "location": "europe-west4"}}
        response = client.post("/v1/video/generations", json=payload)
        assert response.status_code == 200, response.text
        task_id = response.json()["task_id"]
        client.portal.call(worker._process_task, task_id)
        assert client.app.state.store.get_task(task_id)["status"] == "succeeded"
        assert seen == [("example.com", "/v1/projects/my-project_1/locations/europe-west4/models/demo-model:predict")]
        for invalid in ("../other", "https://attacker.invalid", "bad?query=1"):
            response = client.post("/v1/video/generations", json={**payload, "provider_options": {"project": invalid}})
            assert response.status_code == 400
        assert len(seen) == 1


def test_legacy_result_redacts_known_credentials_but_preserves_signed_media(client_factory, monkeypatch):
    secret = "synthetic/legacy+credential"
    monkeypatch.setenv("DEMO_API_KEY", secret)
    encoded = base64.b64encode(secret.encode()).decode()
    signed_url = "https://media.invalid/image.png?signature=synthetic-signed-media"
    with client_factory() as client:
        store = client.app.state.store
        store.create_task(task_id="legacy-result", provider="demo_provider", model="demo-model",
                          operation="generate", prompt="ordinary", request_payload={"provider": "demo_provider",
                          "model": "demo-model", "prompt": "ordinary", "provider_options": {}})
        store.set_result("legacy-result", {"video_url": signed_url, "raw_response": {"value": encoded}})
        for path in ("/v1/video/tasks/legacy-result", "/v1/video/tasks?view=summary",
                     "/v1/video/tasks/legacy-result/result"):
            response = client.get(path)
            assert response.status_code == 200
            assert secret not in response.text and encoded not in response.text
            assert signed_url in response.text


def test_gateway_credential_is_not_persisted_from_upstream_echo(client_factory, monkeypatch):
    gateway_secret = "synthetic-gateway-credential-91642"
    monkeypatch.setenv("VIDEO_GATEWAY_BEARER_TOKEN", gateway_secret)
    monkeypatch.setenv("DEMO_API_KEY", "synthetic-upstream-credential-32716")
    with client_factory() as client:
        client.headers["Authorization"] = f"Bearer {gateway_secret}"

        async def no_submit(task_id):
            pass

        worker = client.app.state.worker
        worker.submit = no_submit
        rejected = client.post("/v1/video/generations", json={"provider": "demo_provider", "model": "demo-model",
                                                            "prompt": gateway_secret})
        assert rejected.status_code == 400 and gateway_secret not in rejected.text
        response = client.post("/v1/video/generations", json={"provider": "demo_provider", "model": "demo-model",
                                                            "prompt": "ordinary"})
        assert response.status_code == 200
        task_id = response.json()["task_id"]
        monkeypatch.setattr(client.app.state.http_client, "_transport", httpx.MockTransport(
            lambda request: httpx.Response(200, json={"id": "job", "echo": gateway_secret})))
        client.portal.call(worker._process_task, task_id)
        assert gateway_secret not in json.dumps(client.app.state.store.get_task(task_id), default=str)
        assert gateway_secret not in client.get(f"/v1/video/tasks/{task_id}").text
