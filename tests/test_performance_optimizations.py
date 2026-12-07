from __future__ import annotations

import asyncio
import base64
import io
import json
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

import app.main as app_main
import app.worker as worker_module
from app.config import AppConfig, ProviderConfig, ProviderModelConfig
from app.credentials import redact_credential, redact_credentials
from app.providers.base import Provider


class _DummyProvider(Provider):
    async def generate(self, provider_config: ProviderConfig, request):  # pragma: no cover
        return {}


def _make_png_bytes(width: int, height: int) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", (width, height), (180, 120, 60, 200)).save(buf, format="PNG")
    return buf.getvalue()


def _setup_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    case_dir = tmp_path / uuid4().hex
    case_dir.mkdir(parents=True, exist_ok=True)
    providers_path = case_dir / "providers.json"
    providers_path.write_text(json.dumps({
        "providers": [{
            "id": "tuzi_image_demo",
            "display_name": "Tuzi Image Demo",
            "type": "tuzi_image",
            "enabled": True,
            "base_url": "https://example.com",
            "api_path": "/v1/images/generations",
            "auth_env": "DEMO_API_KEY",
            "models": [{"name": "gpt-image-2.5", "display_name": "GPT Image 2.5", "default": True}],
        }]
    }), encoding="utf-8")
    pricing_path = case_dir / "pricing.json"
    pricing_path.write_text(json.dumps({"mode": "local_config", "currency": "USD", "entries": []}), encoding="utf-8")
    monkeypatch.setenv("VIDEO_GATEWAY_CONFIG", str(providers_path))
    monkeypatch.setenv("VIDEO_GATEWAY_PRICING_CONFIG", str(pricing_path))
    monkeypatch.setenv("VIDEO_GATEWAY_DB_PATH", str(case_dir / "tasks.db"))
    monkeypatch.setenv("VIDEO_GATEWAY_OUTPUT_DIR", str(case_dir / "outputs"))
    monkeypatch.setenv("VIDEO_GATEWAY_UPLOAD_DIR", str(case_dir / "uploads"))
    monkeypatch.setenv("VIDEO_GATEWAY_MAX_UPLOAD_MB", "5")
    monkeypatch.setattr(app_main, "STATIC_DIR", case_dir / "static")
    return TestClient(app_main.create_app())


def test_redact_credentials_matches_single_pass_variants() -> None:
    s1 = "synthetic/secret+one=1"
    s2 = "gw-token-abcdef123456"
    escaped_lower = quote(s1, safe="").replace("%2F", "%2f")
    b64 = base64.b64encode(s2.encode()).decode()
    payload = {
        "short": "ok",
        "key_" + s1: f"prefix {escaped_lower} suffix",
        "nested": [123, {"inner": f"Bearer {b64}"}],
    }
    single_pass = redact_credentials(payload, [s1, s2])
    sequential = redact_credential(redact_credential(payload, s1), s2)
    assert single_pass == sequential
    serialized = json.dumps(single_pass)
    assert s1 not in serialized and s2 not in serialized and escaped_lower not in serialized and b64 not in serialized


def test_archive_result_assets_strips_b64_and_writes_webp_thumbnail(tmp_path: Path) -> None:
    png_bytes = _make_png_bytes(64, 48)
    b64_data = base64.b64encode(png_bytes).decode("ascii")
    cfg = AppConfig(
        provider_config_path=tmp_path / "p.json",
        pricing_config_path=tmp_path / "pr.json",
        db_path=tmp_path / "t.db",
        output_dir=tmp_path / "outputs",
        upload_dir=tmp_path / "uploads",
        bearer_token=None,
        allow_endpoint_override=True,
        max_recent_tasks=50,
        max_upload_mb=10,
    )
    provider = _DummyProvider(app_config=cfg, http_client=httpx.AsyncClient())
    try:
        archived = asyncio.run(worker_module._archive_result_assets(
            task_id="task-b64",
            asset_type="image",
            provider=provider,
            result={
                "images": [{"b64_json": b64_data}],
                "requested_size": "64x48",
                "raw_response": {"submit": {"data": [{"b64_json": b64_data, "width": 64, "height": 48}]}},
            },
        ))
    finally:
        asyncio.run(provider.http_client.aclose())

    assert "b64_json" not in json.dumps(archived)
    assert "images" not in archived
    assert archived["image_outputs"] == [{"index": 0, "url": None, "local_url": "/v1/assets/task-b64/image_1.png"}]
    assert archived["image_thumbnails"] == {"0": "/v1/assets/task-b64/thumb_1.webp"}
    assert archived["image_dimensions"] == {"0": {"width": 64, "height": 48}}
    assert archived["resolution_validation"] == {"requested": "64x48", "actual": "64x48", "matches": True}
    assert archived["raw_response"] == {"submit": {"data": [{"width": 64, "height": 48}]}}
    thumb_file = cfg.output_dir / "assets" / "task-b64" / "thumb_1.webp"
    assert thumb_file.is_file()
    with Image.open(thumb_file) as thumb_img:
        assert thumb_img.format == "WEBP"
        assert thumb_img.size == (64, 48)


def test_scene_defaults_to_summary_with_full_error_and_supports_full_view(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _setup_client(tmp_path, monkeypatch) as client:
        store = client.app.state.store
        scene_id = client.post("/v1/scenes", json={"title": "Audit scene"}).json()["scene_id"]
        gen_id = str(uuid4())
        store.create_generation(generation_id=gen_id, scene_id=scene_id, asset_type="image")
        ok_id = str(uuid4())
        err_id = str(uuid4())
        req = {"provider": "tuzi_image_demo", "model": "gpt-image-2.5", "prompt": "p", "provider_options": {}}
        store.create_task(ok_id, "tuzi_image_demo", "gpt-image-2.5", "generate", "ok", req, asset_type="image", scene_id=scene_id, generation_id=gen_id)
        store.set_result(ok_id, {"local_image_urls": [f"/v1/assets/{ok_id}/image_1.png"], "raw_response": {"huge": {"nested": True}}})
        store.create_task(err_id, "tuzi_image_demo", "gpt-image-2.5", "generate", "fail", req, asset_type="image", scene_id=scene_id, generation_id=gen_id)
        store.set_error(err_id, "upstream", "failed", {"error": {"message": "Upstream quota exceeded"}})

        summary_scene = client.get(f"/v1/scenes/{scene_id}").json()
        full_scene = client.get(f"/v1/scenes/{scene_id}?view=full").json()

    v_sum_ok, v_sum_err = summary_scene["generations"][0]["versions"]
    v_full_ok, _ = full_scene["generations"][0]["versions"]
    assert "raw_response" not in (v_sum_ok["result"] or {})
    assert v_sum_err["error"]["raw_error"] == {"error": {"message": "Upstream quota exceeded"}}
    assert v_full_ok["result"]["raw_response"] == {"huge": {"nested": True}}


def test_sqlite_wal_indexes_query_plans_and_batched_subjects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _setup_client(tmp_path, monkeypatch) as client:
        store = client.app.state.store
        with store._lock:
            mode = store._connection.execute("PRAGMA journal_mode").fetchone()[0]
            indexes = {
                row[0]
                for row in store._connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index'"
                ).fetchall()
            }
            eqp_summary = " ".join(
                row["detail"]
                for row in store._connection.execute(
                    "EXPLAIN QUERY PLAN SELECT t.task_id FROM tasks t WHERE t.asset_type = 'image' ORDER BY t.created_at DESC, t.rowid DESC LIMIT 50"
                ).fetchall()
            )
            eqp_active = " ".join(
                row["detail"]
                for row in store._connection.execute(
                    "EXPLAIN QUERY PLAN SELECT task_id, status FROM tasks WHERE status IN ('queued', 'running') AND asset_type = 'image' ORDER BY created_at ASC"
                ).fetchall()
            )

        assert str(mode).lower() == "wal"
        assert {
            "idx_tasks_asset_created",
            "idx_tasks_active_cover",
            "idx_tasks_scene_created",
            "idx_tasks_generation",
            "idx_generations_scene_created",
            "idx_files_sha256",
            "idx_subject_refs_subject",
        }.issubset(indexes)
        assert "USING INDEX idx_tasks_asset_created" in eqp_summary
        assert "USE TEMP B-TREE" not in eqp_summary
        assert "USING COVERING INDEX idx_tasks_active_cover" in eqp_active

        f1 = client.post("/v1/files", files={"file": ("a.png", _make_png_bytes(16, 16), "image/png")}).json()["file_id"]
        f2 = client.post("/v1/files", files={"file": ("b.png", _make_png_bytes(16, 16), "image/png")}).json()["file_id"]
        client.post("/v1/subjects", json={"kind": "character", "name": "One", "references": [{"file_id": f1, "role": "side", "is_primary": False}, {"file_id": f2, "role": "front", "is_primary": True}]}).raise_for_status()
        client.post("/v1/subjects", json={"kind": "object", "name": "Two", "references": []}).raise_for_status()
        subjects = store.list_subjects()
        assert len(subjects) == 2
        one = next(s for s in subjects if s["name"] == "One")
        assert one["references"][0]["file_id"] == f2 and one["references"][0]["is_primary"] is True


def test_file_and_asset_endpoints_cache_headers_thumbnails_and_no_touch_on_get(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _setup_client(tmp_path, monkeypatch) as client:
        png_bytes = _make_png_bytes(800, 400)
        uploaded = client.post("/v1/files", files={"file": ("wide.png", png_bytes, "image/png")}).json()
        file_id = uploaded["file_id"]
        before_touch = client.app.state.store.get_file(file_id)["last_used_at"]

        orig_resp = client.get(f"/v1/files/{file_id}")
        assert orig_resp.status_code == 200
        assert orig_resp.headers["cache-control"] == "private, max-age=31536000, immutable"
        assert client.app.state.store.get_file(file_id)["last_used_at"] == before_touch

        thumb_resp = client.get(f"/v1/files/{file_id}?w=200")
        assert thumb_resp.status_code == 200
        assert thumb_resp.headers["content-type"].startswith("image/webp")
        assert thumb_resp.headers["cache-control"] == "private, max-age=31536000, immutable"
        with Image.open(io.BytesIO(thumb_resp.content)) as im:
            assert max(im.size) <= 256
        assert (client.app.state.config.upload_dir / ".thumbs" / f"{file_id}_256.webp").is_file()

        corrupt = client.post("/v1/files", files={"file": ("fake.png", b"not-a-real-png", "image/png")}).json()
        corrupt_resp = client.get(f"/v1/files/{corrupt['file_id']}?w=256")
        assert corrupt_resp.status_code == 200
        assert corrupt_resp.content == b"not-a-real-png"

        task_id = "asset-thumb-task"
        asset_dir = client.app.state.config.output_dir / "assets" / task_id
        asset_dir.mkdir(parents=True, exist_ok=True)
        (asset_dir / "image_1.png").write_bytes(png_bytes)

        asset_thumb = client.get(f"/v1/assets/{task_id}/image_1.png?w=400")
        assert asset_thumb.status_code == 200
        assert asset_thumb.headers["content-type"].startswith("image/webp")
        assert asset_thumb.headers["cache-control"] == "private, max-age=31536000, immutable"
        with Image.open(io.BytesIO(asset_thumb.content)) as im:
            assert max(im.size) <= 512
        assert (asset_dir / ".thumb_image_1_512.webp").is_file()
        assert client.get(f"/v1/assets/{task_id}/.thumb_image_1_512.webp").status_code == 400
