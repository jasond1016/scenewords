from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
import logging
import mimetypes
import os
from pathlib import Path
import random
import re
import shutil
from typing import Any, Literal
from urllib.parse import urlparse
from uuid import uuid4

import httpx
from fastapi import Depends, FastAPI, File, HTTPException, Request, UploadFile, status
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from app.capabilities import CapabilityValidationError, apply_operation_defaults_and_validate, build_model_operations
from app.config import AppConfig, ProviderConfig, load_app_config, load_provider_configs
from app.credentials import (
    CredentialBoundaryError, configured_secrets, credential_ref, redact_credentials, reject_configured_secrets,
    validate_credential_ref, validate_provider_options,
)
from app.db import TaskStore, summarize_task_error_payload, summarize_task_result_payload
from app.pricing import PricingCatalog
from app.providers import PROVIDER_TYPE_REGISTRY
from app.providers.base import Provider, ProviderError, string_or_none
from app.providers.tuzi_image import _validate_official_image_options
from app.providers.tuzi_image_models import GPT_IMAGE_25_OFFICIAL_MODELS
from app.routing import RoutingConfig
from app.thumbnails import generate_thumbnail_sync, quantize_thumb_width
from app.schemas import (
    AssetType, ImageContext, PricingCatalogResponse, PricingEntryResponse, ProviderCatalogResponse, ProviderInfo,
    ProviderModelInfo, ProviderModelOperationInfo, RetryTaskRequest, SceneCreateInput, SceneDetailResponse,
    SceneGenerationResponse, SceneResponse, SubjectAssetInput, SubjectAssetResponse, SubjectReferenceFromTaskInput,
    SubjectReferenceResponse, TaskCostSummaryResponse, UploadedFileResponse, VideoGenerationRequest, VideoTaskDetail,
    VideoTaskResponse,
)
from app.worker import TaskWorker, _extract_image_urls, _parse_image_size, build_provider_clients, generation_unavailable_reason

if os.name == "nt" and hasattr(asyncio, "WindowsSelectorEventLoopPolicy"):
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

try:
    from PIL import Image
except Exception:  # pragma: no cover
    Image = None  # type: ignore[assignment]

STATIC_DIR = Path(__file__).parent / "static"
FRONTEND_BUILD_HINT = "Frontend assets not found. Run: pnpm --dir frontend build"
LOGGER = logging.getLogger("scenewords.shutdown")
ASYNCIO_LOGGER = logging.getLogger("scenewords.asyncio")
MIME_TO_EXTENSION = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}
ALLOWED_IMAGE_MIME_TYPES = set(MIME_TO_EXTENSION)
IMMUTABLE_CACHE_HEADERS = {"Cache-Control": "private, max-age=31536000, immutable"}


def create_app() -> FastAPI:
    STATIC_DIR.mkdir(parents=True, exist_ok=True)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        _install_asyncio_exception_handler()
        cfg = load_app_config()
        app.state.inflight_requests = {}
        app.state.inflight_request_seq = 0
        app.state.shutdown_diagnostics_enabled = os.getenv("VIDEO_GATEWAY_SHUTDOWN_DIAGNOSTICS", "false").strip().lower() in {"1", "true", "yes", "on"}
        app.state.worker_shutdown_timeout_sec = _parse_positive_float_env(os.getenv("VIDEO_GATEWAY_WORKER_SHUTDOWN_TIMEOUT_SEC"), fallback=20.0)
        for d in (cfg.output_dir, cfg.upload_dir, cfg.db_path.parent, cfg.pricing_config_path.parent):
            d.mkdir(parents=True, exist_ok=True)

        provider_configs = load_provider_configs(cfg.provider_config_path)
        pricing_catalog = PricingCatalog.load(cfg.pricing_config_path)
        routing_config = RoutingConfig.load(Path(os.getenv("VIDEO_GATEWAY_ROUTING_CONFIG", "config/routing.json")))
        store = TaskStore(cfg.db_path)
        http_client = httpx.AsyncClient()
        providers_by_type: dict[str, Provider] = {
            ptype: pcls(app_config=cfg, http_client=http_client) for ptype, pcls in PROVIDER_TYPE_REGISTRY.items()
        }
        worker = TaskWorker(
            store=store,
            provider_configs=provider_configs,
            providers=build_provider_clients(provider_configs, providers_by_type),
            worker_count=20,
            gateway_bearer_token=cfg.bearer_token,
        )
        await worker.start()
        app.state.config, app.state.provider_configs, app.state.pricing_catalog = cfg, provider_configs, pricing_catalog
        app.state.routing_config, app.state.store, app.state.http_client, app.state.worker = routing_config, store, http_client, worker
        await _recover_unfinished_tasks_after_restart(app)
        try:
            yield
        finally:
            if app.state.shutdown_diagnostics_enabled:
                _log_inflight_requests_snapshot(app, context="lifespan_shutdown_start")
            try:
                await asyncio.wait_for(worker.stop(), timeout=app.state.worker_shutdown_timeout_sec)
            except asyncio.TimeoutError:
                LOGGER.error("Timed out after %.1fs while waiting for worker.stop()", app.state.worker_shutdown_timeout_sec)
                if app.state.shutdown_diagnostics_enabled:
                    _log_pending_asyncio_tasks(context="worker_stop_timeout")
            await http_client.aclose()
            store.close()

    app = FastAPI(title="Video Gateway", version="0.1.0", lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, error: RequestValidationError) -> Response:
        if request.url.path not in {"/v1/image/generations", "/v1/video/generations"}:
            return await request_validation_exception_handler(request, error)
        known = set(VideoGenerationRequest.model_fields) | {"body", "mode", "task_id", "image_index"}
        details = [
            {"loc": [part if isinstance(part, int) or part in known else "<field>" for part in item.get("loc", ())],
             "type": item.get("type", "invalid"), "msg": "Invalid request value"}
            for item in error.errors()
        ]
        return JSONResponse(status_code=422, content={"detail": details})

    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=True, allow_methods=["*"], allow_headers=["*"])
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.middleware("http")
    async def track_inflight_requests(request: Request, call_next: Any) -> Response:
        if not app.state.shutdown_diagnostics_enabled:
            return await call_next(request)
        app.state.inflight_request_seq += 1
        seq, started = app.state.inflight_request_seq, asyncio.get_running_loop().time()
        entry = {
            "method": request.method,
            "path": request.url.path,
            "started_at": started,
            "client": f"{request.client.host}:{request.client.port}" if request.client else "unknown",
        }
        app.state.inflight_requests[seq] = entry
        try:
            return await call_next(request)
        finally:
            app.state.inflight_requests.pop(seq, None)
            LOGGER.warning("request_completed seq=%s method=%s path=%s duration_sec=%.3f client=%s",
                           seq, entry["method"], entry["path"], max(0.0, asyncio.get_running_loop().time() - started), entry["client"])

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/", response_class=FileResponse)
    async def index() -> FileResponse:
        index_path = STATIC_DIR / "index.html"
        if not index_path.exists():
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=FRONTEND_BUILD_HINT)
        return FileResponse(str(index_path))

    for asset_name in ("favicon.ico", "favicon-32.png", "apple-touch-icon.png", "logo-mark.png"):
        def _make_asset_route(name: str):
            async def _serve_root_asset() -> FileResponse:
                return _serve_frontend_root_asset(name)
            return _serve_root_asset
        app.add_api_route(f"/{asset_name}", _make_asset_route(asset_name), methods=["GET"], response_class=FileResponse, include_in_schema=False)

    @app.get("/v1/models", response_model=ProviderCatalogResponse)
    async def list_models(_: None = Depends(require_auth)) -> ProviderCatalogResponse:
        provider_configs: dict[str, ProviderConfig] = app.state.provider_configs
        providers = [
            ProviderInfo(
                id=p.provider_id,
                display_name=p.display_name,
                type=p.provider_type,
                supports_custom_endpoint=p.supports_custom_endpoint,
                models=[
                    ProviderModelInfo(name=m.name, display_name=m.display_name, is_default=m.is_default, operations=build_model_operations(p, m.name))
                    for m in p.models
                ],
            )
            for p in provider_configs.values()
            if p.enabled
        ]
        return ProviderCatalogResponse(providers=providers, routing_providers=app.state.routing_config.catalog(provider_configs), max_upload_bytes=app.state.config.max_upload_bytes)

    def _build_queue_position_map(asset_type: str | None = None) -> dict[str, int]:
        active = app.state.store.list_active_queue_entries(asset_type=asset_type)
        queue_map: dict[str, int] = {}
        queued_idx = 1
        for task_id, task_status in active:
            if task_status == "running":
                queue_map[task_id] = 0
            elif task_status == "queued":
                queue_map[task_id] = queued_idx
                queued_idx += 1
        return queue_map

    def _known_secrets() -> list[str]:
        return configured_secrets(list(app.state.provider_configs.values()), app.state.config.bearer_token)

    def _redact_known(value: Any, *, secrets: list[str] | None = None) -> Any:
        return redact_credentials(value, _known_secrets() if secrets is None else secrets)

    def _public_detail_dict(
        task: dict[str, Any], *, secrets: list[str] | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        return redact_credentials(
            _to_task_detail_dict(task, **kwargs), _known_secrets() if secrets is None else secrets
        )

    def _get_typed_task(task_id: str, asset_type: str) -> dict[str, Any]:
        try:
            task = app.state.store.get_task(task_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="Task not found") from error
        if task.get("asset_type", "video") != asset_type:
            raise HTTPException(status_code=404, detail="Task not found")
        return task

    def _validate_generation_payload(
        payload: VideoGenerationRequest, *, allowed_provider_types: set[str] | None = None
    ) -> tuple[ProviderConfig, ProviderModelOperationInfo]:
        provider_configs: dict[str, ProviderConfig] = app.state.provider_configs
        extra_body = payload.provider_options.get("extra_body")
        models = [payload.model, *(text for o in (payload.provider_options.get("model"), extra_body.get("model") if isinstance(extra_body, dict) else None) if (text := string_or_none(o)))]
        for model in models:
            if unavailable := generation_unavailable_reason(provider_configs, payload.provider, model):
                raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=unavailable)
        cfg = provider_configs[payload.provider]
        if allowed_provider_types and cfg.provider_type not in allowed_provider_types:
            raise HTTPException(status_code=400, detail=f"Provider type {cfg.provider_type} is not allowed for this route. Allowed: {', '.join(sorted(allowed_provider_types))}")

        operations = build_model_operations(cfg, payload.model)
        configured_sizes = {size for sizes in app.state.routing_config.ratio_sizes.values() for size in sizes.values()}
        if payload.model in GPT_IMAGE_25_OFFICIAL_MODELS and payload.resolution in configured_sizes:
            for op in operations:
                for field in op.fields:
                    if field.key == "resolution":
                        field.options = []
        try:
            apply_operation_defaults_and_validate(payload, operations)
            if cfg.provider_type == "tuzi_image" and payload.model.lower() in GPT_IMAGE_25_OFFICIAL_MODELS:
                _validate_official_image_options(payload.provider_options)
        except (CapabilityValidationError, ProviderError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        operation = next((item for item in operations if item.id == payload.operation), None)
        if not operation:
            raise HTTPException(status_code=400, detail=f"Unsupported operation: {payload.operation}")
        return cfg, operation

    def _estimate_cost_for_request(payload: VideoGenerationRequest) -> tuple[float | None, str | None, str]:
        if route := payload.provider_options.get("__routing"):
            return route["plan"][0]["cost"], route["currency"], "local_config"
        quality = string_or_none(payload.resolution_tier or payload.provider_options.get("resolution_tier") or payload.provider_options.get("quality"))
        amount, currency, source = app.state.pricing_catalog.estimate(
            provider=payload.provider, model=payload.model, operation=payload.operation,
            duration_sec=payload.duration_sec, resolution=payload.resolution, quality=quality,
        )
        if amount is not None and payload.model in GPT_IMAGE_25_OFFICIAL_MODELS:
            amount = round(amount * int(payload.provider_options.get("n", 1)), 6)
        return amount, currency, source

    async def _resolve_image_context(payload: VideoGenerationRequest, asset_type: str) -> None:
        context = payload.image_context
        if context is None or context.mode == "none":
            return
        if asset_type != "image":
            raise HTTPException(status_code=400, detail="Image context is only supported for images")
        _prepare_generation_lineage(payload, asset_type=asset_type, store=app.state.store, create=False)
        if any(payload.provider_options.get(k) for k in ("image_file_ids", "image", "input_reference_file_ids", "input_references", "input_reference")):
            if context.mode == "latest":
                payload.image_context = ImageContext(mode="none")
            return
        source = None
        image_index = 0 if context.mode == "latest" else context.image_index
        if context.mode == "latest":
            if payload.scene_id:
                source = next((t for t in app.state.store.list_scene_image_results(payload.scene_id) if _has_image_output(t, 0, app.state.config)), None)
            if source is None:
                payload.image_context = ImageContext(mode="none")
                return
        else:
            if not context.task_id:
                raise HTTPException(status_code=400, detail="Selected image context requires task_id")
            try:
                source = app.state.store.get_task(context.task_id)
            except KeyError as error:
                raise HTTPException(status_code=404, detail="Task not found") from error

        payload.image_context = ImageContext(mode="selected", task_id=source["task_id"], image_index=image_index)
        if context.mode == "latest" and source.get("generation_id"):
            payload.generation_id = source["generation_id"]
            payload.parent_version_id = source["task_id"]
        imported = await _archive_image_output_as_file(source["task_id"], image_index)
        payload.provider_options["image_file_ids"] = [imported.file_id]

    async def _enqueue_task(
        payload: VideoGenerationRequest, *, asset_type: str, allowed_provider_types: set[str] | None = None, smart_retry: bool = False
    ) -> VideoTaskResponse:
        if any(key.startswith("__") for key in payload.provider_options):
            raise HTTPException(status_code=400, detail="Internal provider options cannot be supplied")
        try:
            validate_provider_options(payload.provider_options)
            reject_configured_secrets(payload.model_dump(mode="json"), list(app.state.provider_configs.values()), app.state.config.bearer_token)
            if bool(payload.provider) != bool(payload.model):
                raise HTTPException(status_code=400, detail="Supply both provider and model, or neither")
            if payload.credential_ref is not None:
                cfg = app.state.provider_configs.get(payload.provider)
                if cfg is None:
                    raise HTTPException(status_code=400, detail="Credential reference is unavailable or not authorized")
                validate_credential_ref(cfg, payload.credential_ref)
        except CredentialBoundaryError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

        await _resolve_image_context(payload, asset_type)
        if not payload.provider or smart_retry:
            try:
                payload = app.state.routing_config.resolve(payload, asset_type, app.state.provider_configs, app.state.pricing_catalog)
            except ValueError as error:
                raise HTTPException(status_code=400, detail=str(error)) from error

        provider_config, operation = _validate_generation_payload(payload, allowed_provider_types=allowed_provider_types)
        if payload.credential_ref is None:
            payload.credential_ref = credential_ref(provider_config)
        try:
            validate_credential_ref(provider_config, payload.credential_ref)
        except CredentialBoundaryError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

        _resolve_uploaded_files(payload, operation, app.state.store, app.state.config)
        _apply_orientation_mode_to_resolution(payload)
        try:
            reject_configured_secrets(payload.model_dump(mode="json"), list(app.state.provider_configs.values()), app.state.config.bearer_token)
        except CredentialBoundaryError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

        scene_id, generation_id, parent_task_id = _prepare_generation_lineage(payload, asset_type=asset_type, store=app.state.store)
        estimated_cost, currency, cost_source = _estimate_cost_for_request(payload)
        task_id = str(uuid4())
        task = app.state.store.create_task(
            task_id=task_id, provider=payload.provider, model=payload.model, operation=payload.operation,
            prompt=payload.prompt or "", request_payload=payload.model_dump(mode="json"), asset_type=asset_type,
            estimated_cost=estimated_cost, currency=currency, cost_source=cost_source,
            scene_id=scene_id, generation_id=generation_id, parent_task_id=parent_task_id,
        )
        await app.state.worker.submit(task_id)
        return _to_task_response(task, queue_map=_build_queue_position_map(asset_type=asset_type))

    def _retry_request(task: dict[str, Any], retry: RetryTaskRequest) -> VideoGenerationRequest:
        stored = task["request"]
        route = stored.get("provider_options", {}).get("__routing")
        payload = VideoGenerationRequest.model_validate(route["intent"] if route and retry.routing_mode == "auto" else stored)
        public_options = {k: v for k, v in payload.provider_options.items() if not k.startswith("__")}
        try:
            stored_opts = stored.get("provider_options") or {}
            validate_provider_options({k: v for k, v in stored_opts.items() if not k.startswith("__")})
            validate_provider_options(public_options)
            reject_configured_secrets(public_options, list(app.state.provider_configs.values()))
        except CredentialBoundaryError as error:
            raise HTTPException(status_code=400, detail="Legacy task contains unsupported or unsafe options; create a new task") from error
        if not payload.resolution_tier:
            rule = next((r for r in app.state.routing_config.models if r.provider == task["provider"] and r.model == task["model"]), None)
            if rule and len(rule.tiers) == 1:
                payload.resolution_tier = rule.tiers[0]
        payload.provider_options = public_options
        if retry.prompt is not None:
            payload.prompt = retry.prompt
        if retry.retry_mode == "new_seed":
            cfg = app.state.provider_configs.get(task["provider"])
            if cfg and cfg.provider_type.startswith("tuzi"):
                raise HTTPException(status_code=400, detail="This provider cannot honor new_seed")
            payload.seed = random.SystemRandom().randint(1, 2_147_483_647)
        if retry.routing_mode == "exact" or (retry.retry_mode == "same_seed" and payload.seed is not None):
            payload.provider, payload.model = task["provider"], task["model"]
        else:
            payload.provider = payload.model = ""
            payload.credential_ref = None
        if task.get("generation_id"):
            payload.scene_id, payload.generation_id, payload.parent_version_id = task.get("scene_id"), task["generation_id"], task["task_id"]
        return payload

    def _register_task_routes(asset_type: AssetType) -> None:
        allowed = {"tuzi_image"} if asset_type == "image" else None

        @app.post(f"/v1/{asset_type}/generations", response_model=VideoTaskResponse, operation_id=f"create_{asset_type}_task")
        async def create_task(payload: VideoGenerationRequest, _: None = Depends(require_auth)) -> VideoTaskResponse:
            return await _enqueue_task(payload, asset_type=asset_type, allowed_provider_types=allowed)

        @app.post(f"/v1/{asset_type}/tasks/{{task_id}}/retry", response_model=VideoTaskResponse, operation_id=f"retry_{asset_type}_task")
        async def retry_task(task_id: str, retry_payload: RetryTaskRequest, _: None = Depends(require_auth)) -> VideoTaskResponse:
            task = _get_typed_task(task_id, asset_type)
            unavailable = generation_unavailable_reason(app.state.provider_configs, task["provider"], task["model"])
            if unavailable and retry_payload.routing_mode == "exact":
                raise HTTPException(status_code=503, detail=unavailable)
            return await _enqueue_task(_retry_request(task, retry_payload), asset_type=asset_type, allowed_provider_types=allowed, smart_retry=retry_payload.routing_mode == "auto")

        @app.post(f"/v1/{asset_type}/tasks/{{task_id}}/cancel", response_model=VideoTaskDetail, operation_id=f"cancel_{asset_type}_task")
        async def cancel_task(task_id: str, _: None = Depends(require_auth)) -> Response:
            task = _get_typed_task(task_id, asset_type)
            if task["status"] in {"queued", "running"}:
                app.state.worker.cancel(task_id)
                app.state.store.set_canceled(task_id)
                task = app.state.store.get_task(task_id)
            detail = _public_detail_dict(task, queue_map=_build_queue_position_map(asset_type=asset_type))
            return _json_response(detail)

        @app.delete(f"/v1/{asset_type}/tasks/{{task_id}}", status_code=status.HTTP_204_NO_CONTENT, response_class=Response, operation_id=f"delete_{asset_type}_task")
        async def delete_task(task_id: str, _: None = Depends(require_auth)) -> Response:
            _get_typed_task(task_id, asset_type)
            app.state.worker.cancel(task_id)
            _delete_archived_assets(app.state.config.output_dir, task_id)
            app.state.store.delete_task(task_id)
            return Response(status_code=status.HTTP_204_NO_CONTENT)

        @app.get(f"/v1/{asset_type}/tasks", response_model=list[VideoTaskDetail], operation_id=f"list_{asset_type}_tasks")
        async def list_tasks(limit: int = 20, offset: int = 0, view: Literal["full", "summary"] = "full", _: None = Depends(require_auth)) -> Response:
            clamped_limit = min(max(limit, 1), app.state.config.max_recent_tasks)
            clamped_offset = max(offset, 0)
            tasks = (
                app.state.store.list_tasks_summary(limit=clamped_limit, asset_type=asset_type, offset=clamped_offset)
                if view == "summary"
                else app.state.store.list_tasks(limit=clamped_limit, asset_type=asset_type, offset=clamped_offset)
            )
            queue_map = _build_queue_position_map(asset_type=asset_type)
            secrets = _known_secrets()
            return _json_response([_public_detail_dict(t, secrets=secrets, queue_map=queue_map, view=view) for t in tasks])

        @app.get(f"/v1/{asset_type}/tasks/{{task_id}}", response_model=VideoTaskDetail, operation_id=f"get_{asset_type}_task")
        async def get_task(task_id: str, _: None = Depends(require_auth)) -> Response:
            detail = _public_detail_dict(_get_typed_task(task_id, asset_type), queue_map=_build_queue_position_map(asset_type=asset_type))
            return _json_response(detail)

        @app.get(f"/v1/{asset_type}/tasks/{{task_id}}/result", operation_id=f"get_{asset_type}_result")
        async def get_task_result(task_id: str, _: None = Depends(require_auth)) -> dict[str, Any]:
            task = _get_typed_task(task_id, asset_type)
            if task["status"] != "succeeded":
                raise HTTPException(status_code=409, detail={"status": task["status"], "error": _public_detail_dict(task)["error"]})
            result = summarize_task_result_payload(task["result"]) if _has_unsafe_legacy_options(task) else task["result"]
            return {"task_id": task_id, "result": _redact_known(result)}

    _register_task_routes("video")
    _register_task_routes("image")

    @app.get("/v1/pricing", response_model=PricingCatalogResponse)
    async def get_pricing(_: None = Depends(require_auth)) -> PricingCatalogResponse:
        pc: PricingCatalog = app.state.pricing_catalog
        return PricingCatalogResponse(mode="local_config", currency=pc.currency, pricing_version=pc.pricing_version, entries=[PricingEntryResponse(**asdict(e)) for e in pc.entries])

    @app.get("/v1/tasks/summary", response_model=TaskCostSummaryResponse)
    async def get_task_cost_summary(_: None = Depends(require_auth)) -> TaskCostSummaryResponse:
        return TaskCostSummaryResponse(**app.state.store.summarize_task_costs(), currency=app.state.pricing_catalog.currency)

    def _file_response(record: dict[str, Any]) -> UploadedFileResponse:
        return UploadedFileResponse(
            file_id=record["file_id"], original_name=record["original_name"], mime_type=record["mime_type"],
            size_bytes=record["size_bytes"], sha256=record["sha256"], created_at=record["created_at"], url=f"/v1/files/{record['file_id']}",
        )

    def _store_uploaded_bytes(file_bytes: bytes, *, mime_type: str, original_name: str, error_detail: str) -> UploadedFileResponse:
        ext, file_id = MIME_TO_EXTENSION[mime_type], str(uuid4())
        stored_name = f"{file_id}{ext}"
        try:
            (app.state.config.upload_dir / stored_name).write_bytes(file_bytes)
        except OSError as error:
            raise HTTPException(status_code=500, detail=error_detail) from error
        record = app.state.store.create_file(
            file_id=file_id, original_name=original_name, stored_name=stored_name,
            mime_type=mime_type, size_bytes=len(file_bytes), sha256=hashlib.sha256(file_bytes).hexdigest(),
        )
        return _file_response(record)

    async def _archive_image_output_as_file(task_id: str, image_index: int) -> UploadedFileResponse:
        try:
            task = app.state.store.get_task(task_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="Task not found") from error
        if task.get("asset_type") != "image" or task.get("status") != "succeeded":
            raise HTTPException(status_code=409, detail="Task has no completed image result")

        output = next((item for item in _image_outputs(task.get("result") or {}, task_id) if item["index"] == image_index), None)
        file_bytes: bytes | None = None
        mime_type: str | None = None
        if local_match := _local_asset_file(app.state.config.output_dir, task_id, output.get("local_url") if output else None):
            source_path, mime_type = local_match
            try:
                file_bytes = source_path.read_bytes()
            except OSError as error:
                raise HTTPException(status_code=500, detail="Failed to read archived generated image") from error

        if file_bytes is None or mime_type is None:
            source_url = output.get("url") if output else None
            if not isinstance(source_url, str) or not source_url:
                raise HTTPException(status_code=400, detail="Image result not found")
            response: httpx.Response | None = None
            for attempt in range(2):
                try:
                    response = await app.state.http_client.get(source_url, timeout=90.0, follow_redirects=True)
                except Exception as error:
                    if attempt == 0:
                        continue
                    LOGGER.warning("Failed to recover remote image output for task %s", task_id)
                    raise HTTPException(status_code=502, detail="Failed to download generated image from provider") from error
                if response.status_code != 429 and response.status_code < 500:
                    break
            if response is None or response.status_code >= 400 or not response.content:
                raise HTTPException(status_code=502, detail="Failed to download generated image from provider")
            try:
                mime_type = _resolve_upload_mime_type(response.headers.get("content-type"), Path(urlparse(source_url).path).name)
            except HTTPException as error:
                raise HTTPException(status_code=502, detail="Provider result is not a supported image") from error
            file_bytes = response.content

        file_sha256 = hashlib.sha256(file_bytes).hexdigest()
        for record in app.state.store.find_files_by_sha256(file_sha256):
            stored_path = app.state.config.upload_dir / record["stored_name"]
            try:
                if record["mime_type"] == mime_type and stored_path.is_file() and hashlib.sha256(stored_path.read_bytes()).hexdigest() == file_sha256:
                    app.state.store.touch_file(record["file_id"])
                    return _file_response(record)
            except OSError:
                continue

        ext = MIME_TO_EXTENSION[mime_type]
        return _store_uploaded_bytes(
            file_bytes, mime_type=mime_type, original_name=f"generated-{task_id[:8]}-{image_index}{ext}",
            error_detail="Failed to persist generated image",
        )

    @app.post("/v1/image/tasks/{task_id}/outputs/{image_index}/file", response_model=UploadedFileResponse)
    async def import_image_task_output(task_id: str, image_index: int, _: None = Depends(require_auth)) -> UploadedFileResponse:
        if image_index < 0:
            raise HTTPException(status_code=400, detail="Image result not found")
        return await _archive_image_output_as_file(task_id, image_index)

    @app.post("/v1/files", response_model=UploadedFileResponse)
    async def upload_file(file: UploadFile = File(...), _: None = Depends(require_auth)) -> UploadedFileResponse:
        cfg: AppConfig = app.state.config
        file_bytes = await file.read(cfg.max_upload_bytes + 1)
        if not file_bytes:
            raise HTTPException(status_code=400, detail="Uploaded file is empty")
        if len(file_bytes) > cfg.max_upload_bytes:
            raise HTTPException(status_code=413, detail=f"File exceeds max size: {cfg.max_upload_mb}MB")
        original_name = (file.filename or "").strip() or "upload"
        mime_type = _resolve_upload_mime_type(file.content_type, original_name)
        return _store_uploaded_bytes(file_bytes, mime_type=mime_type, original_name=original_name, error_detail="Failed to persist uploaded file")

    @app.get("/v1/files/{file_id}")
    async def get_uploaded_file(file_id: str, w: int | None = None, _: None = Depends(require_auth)) -> FileResponse:
        try:
            record = app.state.store.get_file(file_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="File not found") from error
        file_path = app.state.config.upload_dir / record["stored_name"]
        if not file_path.exists():
            raise HTTPException(status_code=404, detail="File content not found on disk")
        if w is not None and w > 0:
            bucket = quantize_thumb_width(w)
            thumb_path = app.state.config.upload_dir / ".thumbs" / f"{file_id}_{bucket}.webp"
            if thumb_path.is_file() or (await asyncio.to_thread(generate_thumbnail_sync, file_path, thumb_path, bucket)) is not None:
                return FileResponse(str(thumb_path), media_type="image/webp", headers=IMMUTABLE_CACHE_HEADERS)
        return FileResponse(str(file_path), media_type=record["mime_type"], filename=record["original_name"], headers=IMMUTABLE_CACHE_HEADERS)

    def _subject_response(subject: dict[str, Any]) -> SubjectAssetResponse:
        return SubjectAssetResponse(
            **{k: v for k, v in subject.items() if k != "references"},
            references=[SubjectReferenceResponse(**r, url=f"/v1/files/{r['file_id']}") for r in subject["references"]],
        )

    def _validated_subject_fields(payload: SubjectAssetInput) -> dict[str, Any]:
        name = payload.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="Subject name is required")
        seen: set[str] = set()
        refs: list[dict[str, Any]] = []
        primary_assigned = False
        for item in payload.references:
            fid = item.file_id.strip()
            if not fid or fid in seen:
                continue
            try:
                app.state.store.get_file(fid)
            except KeyError as error:
                raise HTTPException(status_code=400, detail=f"Unknown file: {fid}") from error
            seen.add(fid)
            is_primary = bool(item.is_primary and not primary_assigned)
            primary_assigned = primary_assigned or is_primary
            refs.append({"reference_id": str(uuid4()), "file_id": fid, "role": item.role.strip() or "reference", "is_primary": is_primary})
        if refs and not primary_assigned:
            refs[0]["is_primary"] = True
        return {
            "kind": payload.kind, "name": name, "description": payload.description.strip(),
            "fixed_traits": _clean_string_list(payload.fixed_traits), "variable_traits": _clean_string_list(payload.variable_traits),
            "references": refs,
        }

    @app.get("/v1/subjects", response_model=list[SubjectAssetResponse])
    async def list_subjects(_: None = Depends(require_auth)) -> list[SubjectAssetResponse]:
        return [_subject_response(item) for item in app.state.store.list_subjects()]

    @app.post("/v1/subjects", response_model=SubjectAssetResponse, status_code=201)
    async def create_subject(payload: SubjectAssetInput, _: None = Depends(require_auth)) -> SubjectAssetResponse:
        return _subject_response(app.state.store.create_subject(subject_id=str(uuid4()), **_validated_subject_fields(payload)))

    @app.put("/v1/subjects/{subject_id}", response_model=SubjectAssetResponse)
    async def update_subject(subject_id: str, payload: SubjectAssetInput, _: None = Depends(require_auth)) -> SubjectAssetResponse:
        fields = _validated_subject_fields(payload)
        try:
            return _subject_response(app.state.store.update_subject(subject_id=subject_id, **fields))
        except KeyError as error:
            raise HTTPException(status_code=404, detail="Subject not found") from error

    @app.delete("/v1/subjects/{subject_id}", status_code=204)
    async def delete_subject(subject_id: str, _: None = Depends(require_auth)) -> Response:
        try:
            app.state.store.delete_subject(subject_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="Subject not found") from error
        return Response(status_code=204)

    @app.post("/v1/subjects/{subject_id}/references/from-task", response_model=SubjectAssetResponse)
    async def add_subject_reference_from_task(subject_id: str, payload: SubjectReferenceFromTaskInput, _: None = Depends(require_auth)) -> SubjectAssetResponse:
        try:
            subject = app.state.store.get_subject(subject_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="Subject not found") from error
        imported = await _archive_image_output_as_file(payload.task_id, payload.image_index)
        return _subject_response(app.state.store.add_subject_reference(
            subject_id=subject_id, reference_id=str(uuid4()), file_id=imported.file_id,
            role=payload.role.strip() or "reference", is_primary=payload.is_primary or not subject["references"],
        ))

    @app.get("/v1/scenes", response_model=list[SceneResponse])
    async def list_scenes(_: None = Depends(require_auth)) -> list[SceneResponse]:
        return [SceneResponse(**s) for s in app.state.store.list_scenes()]

    @app.get("/v1/scenes/{scene_id}", response_model=SceneDetailResponse)
    async def get_scene(scene_id: str, view: Literal["full", "summary"] = "summary", _: None = Depends(require_auth)) -> Response:
        try:
            scene = app.state.store.get_scene(scene_id)
            generations = app.state.store.get_scene_generations(scene_id, summary=(view == "summary"))
        except KeyError as error:
            raise HTTPException(status_code=404, detail="Scene not found") from error
        secrets = _known_secrets()
        summarize_error = False if view == "summary" else None
        payload = {
            "scene_id": scene["scene_id"],
            "title": scene["title"],
            "description": scene["description"],
            "generation_count": scene["generation_count"],
            "version_count": scene["version_count"],
            "created_at": _format_iso_utc(scene["created_at"]),
            "updated_at": _format_iso_utc(scene["updated_at"]),
            "generations": [
                {
                    "generation_id": g["generation_id"],
                    "asset_type": g["asset_type"],
                    "created_at": _format_iso_utc(g["created_at"]),
                    "versions": [_public_detail_dict(v, secrets=secrets, view=view, summarize_error=summarize_error) for v in g["versions"]],
                }
                for g in generations
            ],
        }
        return _json_response(payload)

    @app.post("/v1/scenes", response_model=SceneResponse, status_code=201)
    async def create_scene(payload: SceneCreateInput, _: None = Depends(require_auth)) -> SceneResponse:
        title = payload.title.strip()
        if not title:
            raise HTTPException(status_code=400, detail="Scene title is required")
        return SceneResponse(**app.state.store.create_scene(scene_id=str(uuid4()), title=title, description=payload.description.strip()))

    @app.delete("/v1/generations/{generation_id}", status_code=status.HTTP_204_NO_CONTENT, response_class=Response)
    async def delete_generation(generation_id: str, _: None = Depends(require_auth)) -> Response:
        try:
            task_ids = app.state.store.list_generation_task_ids(generation_id)
            for tid in task_ids:
                app.state.worker.cancel(tid)
            app.state.store.delete_generation(generation_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="Generation not found") from error
        for tid in task_ids:
            _delete_archived_assets(app.state.config.output_dir, tid)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.get("/v1/assets/{task_id}/{filename}")
    async def get_archived_asset(task_id: str, filename: str, w: int | None = None, _: None = Depends(require_auth)) -> FileResponse:
        if Path(filename).name != filename or filename.startswith("."):
            raise HTTPException(status_code=400, detail="Invalid filename")
        archive_root = app.state.config.output_dir / "assets"
        file_path = (archive_root / task_id / filename).resolve()
        try:
            file_path.relative_to(archive_root.resolve())
        except ValueError as error:
            raise HTTPException(status_code=400, detail="Invalid asset path") from error
        if not file_path.is_file():
            raise HTTPException(status_code=404, detail="Archived asset not found")
        if w is not None and w > 0:
            bucket = quantize_thumb_width(w)
            thumb_path = file_path.parent / f".thumb_{file_path.stem}_{bucket}.webp"
            if thumb_path.is_file() or (await asyncio.to_thread(generate_thumbnail_sync, file_path, thumb_path, bucket)) is not None:
                return FileResponse(str(thumb_path), media_type="image/webp", headers=IMMUTABLE_CACHE_HEADERS)
        media_type, _ = mimetypes.guess_type(str(file_path))
        return FileResponse(str(file_path), media_type=media_type or "application/octet-stream", filename=filename, headers=IMMUTABLE_CACHE_HEADERS)

    return app


def _prepare_generation_lineage(
    payload: VideoGenerationRequest, *, asset_type: str, store: TaskStore, create: bool = True
) -> tuple[str | None, str | None, str | None]:
    scene_id = string_or_none(payload.scene_id)
    generation_id = string_or_none(payload.generation_id)
    parent_task_id = string_or_none(payload.parent_version_id)
    if not scene_id:
        if generation_id or parent_task_id:
            raise HTTPException(status_code=400, detail="Version lineage requires a scene")
        payload.scene_id = payload.generation_id = payload.parent_version_id = None
        return None, None, None
    try:
        store.get_scene(scene_id)
    except KeyError as error:
        raise HTTPException(status_code=400, detail="Unknown scene") from error
    parent = None
    if parent_task_id:
        try:
            parent = store.get_task(parent_task_id)
        except KeyError as error:
            raise HTTPException(status_code=400, detail="Unknown parent version") from error
        if parent.get("scene_id") != scene_id or parent.get("asset_type") != asset_type:
            raise HTTPException(status_code=400, detail="Parent version belongs to another scene")
    if generation_id:
        try:
            generation = store.get_generation(generation_id)
        except KeyError as error:
            raise HTTPException(status_code=400, detail="Unknown generation") from error
        if generation["scene_id"] != scene_id or generation["asset_type"] != asset_type:
            raise HTTPException(status_code=400, detail="Generation does not belong to this scene")
        if parent and parent.get("generation_id") != generation_id:
            raise HTTPException(status_code=400, detail="Parent version belongs to another generation")
    elif create:
        generation_id = str(uuid4())
        store.create_generation(generation_id=generation_id, scene_id=scene_id, asset_type=asset_type)
    payload.scene_id, payload.generation_id, payload.parent_version_id = scene_id, generation_id, parent_task_id
    return scene_id, generation_id, parent_task_id


def require_auth(request: Request) -> None:
    token = request.app.state.config.bearer_token
    if token and request.headers.get("Authorization") != f"Bearer {token}":
        raise HTTPException(status_code=401, detail="Unauthorized")


def _resolve_uploaded_files(request_payload: VideoGenerationRequest, operation: ProviderModelOperationInfo, store: TaskStore, app_config: AppConfig) -> None:
    for field in operation.fields:
        if field.input_type not in {"file", "file_list"} or field.target != "provider_options":
            continue
        raw_value = request_payload.provider_options.get(field.key)
        if raw_value is None:
            continue
        file_ids = _normalize_file_ids(raw_value, field.input_type == "file_list", field.key)
        if not file_ids:
            continue
        resolved: list[dict[str, Any]] = []
        for fid in file_ids:
            try:
                rec = store.get_file(fid)
            except KeyError as error:
                raise HTTPException(status_code=400, detail=f"Unknown uploaded file: {fid}") from error
            path = app_config.upload_dir / rec["stored_name"]
            if not path.exists():
                raise HTTPException(status_code=400, detail=f"Uploaded file content missing: {fid}")
            store.touch_file(fid)
            resolved.append({"file_id": rec["file_id"], "path": str(path), "original_name": rec["original_name"], "mime_type": rec["mime_type"], "size_bytes": rec["size_bytes"]})
        request_payload.provider_options[f"__resolved_{field.key}"] = resolved
    if string_or_none(request_payload.provider_options.get("end_frame_file_id")) and not string_or_none(request_payload.provider_options.get("start_frame_file_id")):
        raise HTTPException(status_code=400, detail="end_frame_file_id requires start_frame_file_id")


def _apply_orientation_mode_to_resolution(request_payload: VideoGenerationRequest) -> None:
    opts = request_payload.provider_options
    mode = (string_or_none(opts.get("orientation_mode")) or "").lower() if isinstance(opts, dict) else ""
    if mode not in {"auto", "landscape", "portrait"}:
        return
    if not (resolution := _parse_image_size(request_payload.resolution)):
        return
    w, h = resolution
    desired = _infer_orientation_from_resolved_references(opts) if mode == "auto" else mode
    if desired == "landscape" and w < h or desired == "portrait" and w > h:
        w, h = h, w
    if desired:
        request_payload.resolution = f"{w}x{h}"


def _infer_orientation_from_resolved_references(provider_options: dict[str, Any]) -> str | None:
    if Image is None:
        return None
    for key in ("__resolved_start_frame_file_id", "__resolved_input_reference_file_ids", "__resolved_end_frame_file_id"):
        entries = provider_options.get(key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, dict) and (p := string_or_none(entry.get("path"))) and Path(p).exists():
                try:
                    with Image.open(p) as img:
                        w, h = img.size
                    if w > 0 and h > 0 and w != h:
                        return "landscape" if w > h else "portrait"
                except Exception:
                    continue
    return None


def _normalize_file_ids(raw_value: Any, expect_list: bool, field_key: str) -> list[str]:
    if expect_list:
        if text := string_or_none(raw_value):
            return [text]
        if isinstance(raw_value, list):
            return [text for item in raw_value if (text := string_or_none(item))]
        raise HTTPException(status_code=400, detail=f"{field_key} must be a list of file ids")
    if text := string_or_none(raw_value):
        return [text]
    raise HTTPException(status_code=400, detail=f"{field_key} must be a file id")


def _resolve_upload_mime_type(content_type: str | None, filename: str) -> str:
    if text := string_or_none(content_type):
        if (norm := text.split(";")[0].strip().lower()) in ALLOWED_IMAGE_MIME_TYPES:
            return norm
    guessed, _ = mimetypes.guess_type(filename)
    if isinstance(guessed, str) and guessed.lower() in ALLOWED_IMAGE_MIME_TYPES:
        return guessed.lower()
    raise HTTPException(status_code=400, detail="Unsupported file type; only jpg/png/webp are allowed")


def _local_asset_file(output_dir: Path, task_id: str, url: Any) -> tuple[Path, str] | None:
    prefix = f"/v1/assets/{task_id}/"
    if not isinstance(url, str) or not url.startswith(prefix):
        return None
    filename = url.removeprefix(prefix).split("?", 1)[0]
    mime_type, _ = mimetypes.guess_type(filename)
    path = output_dir / "assets" / task_id / filename
    if Path(filename).name == filename and mime_type in ALLOWED_IMAGE_MIME_TYPES and path.is_file():
        return path, mime_type
    return None


def _image_outputs(result: dict[str, Any], task_id: str) -> list[dict[str, Any]]:
    """Map original output indices; legacy archives use their numbered filenames."""
    if isinstance(stored := result.get("image_outputs"), list):
        return [item for item in stored if isinstance(item, dict) and isinstance(item.get("index"), int)]
    outputs = {i: {"index": i, "url": url, "local_url": None} for i, url in enumerate(_extract_image_urls(result, ("url", "download_url")))}
    local_urls = result.get("local_image_urls")
    if not isinstance(local_urls, list):
        return list(outputs.values())
    prefix = f"/v1/assets/{task_id}/"
    numbered = []
    for url in local_urls:
        if isinstance(url, str) and url.startswith(prefix):
            if m := re.fullmatch(r"image_(\d+)\.(?:png|jpe?g|webp|gif)", url.removeprefix(prefix).split("?", 1)[0], re.IGNORECASE):
                numbered.append((int(m.group(1)), url))
    offset = 0 if any(idx == 0 for idx, _ in numbered) else 1
    for number, url in numbered:
        if (idx := number - offset) >= 0:
            outputs.setdefault(idx, {"index": idx, "url": None, "local_url": None})["local_url"] = url
    return [outputs[idx] for idx in sorted(outputs)]


def _has_image_output(task: dict[str, Any], image_index: int, config: AppConfig) -> bool:
    out = next((i for i in _image_outputs(task.get("result") or {}, task["task_id"]) if i["index"] == image_index), None)
    return bool(out and (_local_asset_file(config.output_dir, task["task_id"], out.get("local_url")) or out.get("url")))


def _delete_archived_assets(output_dir: Path, task_id: str) -> None:
    try:
        shutil.rmtree(output_dir / "assets" / task_id)
    except OSError:
        return


async def _recover_unfinished_tasks_after_restart(app: FastAPI) -> None:
    store: TaskStore = app.state.store
    worker: TaskWorker = app.state.worker
    counts = {"requeued": 0, "resumed": 0, "interrupted": 0}
    for task in store.list_active_tasks():
        tid, st = task["task_id"], task.get("status")
        if unavailable := generation_unavailable_reason(app.state.provider_configs, task["provider"], task["model"]):
            store.set_error(tid, "generation_unavailable", unavailable, {"reason": "gateway_restart"})
            counts["interrupted"] += 1
        elif st == "queued":
            await worker.submit(tid)
            counts["requeued"] += 1
        elif st == "running":
            if string_or_none(task.get("provider_job_id")) and string_or_none(task.get("provider_query_endpoint")):
                store.set_status(tid, "queued")
                store.set_provider_progress(tid, provider_status="resuming")
                await worker.submit(tid)
                counts["resumed"] += 1
            else:
                store.set_error(tid, "worker_interrupted", "Gateway restarted while task was running. Retry the task to continue.", {"reason": "gateway_restart"})
                counts["interrupted"] += 1
    if any(counts.values()):
        LOGGER.warning("Recovered unfinished tasks after restart: requeued=%s resumed=%s interrupted=%s", counts["requeued"], counts["resumed"], counts["interrupted"])


def _format_iso_utc(value: Any) -> str:
    if isinstance(value, str):
        return f"{value[:-6]}Z" if value.endswith("+00:00") else value
    if isinstance(value, datetime):
        return f"{value.replace(tzinfo=None).isoformat()}Z" if value.tzinfo == timezone.utc else value.isoformat()
    return str(value)


def _json_response(payload: Any) -> Response:
    return Response(content=json.dumps(payload, ensure_ascii=False), media_type="application/json")


def _task_base_fields(task: dict[str, Any], queue_map: dict[str, int] | None) -> dict[str, Any]:
    return {
        "task_id": task["task_id"], "status": task["status"], "asset_type": task.get("asset_type", "video"),
        "provider": task["provider"], "model": task["model"], "scene_id": task.get("scene_id"),
        "scene_title": task.get("scene_title"), "generation_id": task.get("generation_id"),
        "parent_version_id": task.get("parent_task_id"), "version_number": task.get("version_number"),
        "queue_position": queue_map.get(task["task_id"]) if queue_map is not None else None,
        "created_at": task["created_at"], "updated_at": task["updated_at"],
    }


def _to_task_response(task: dict[str, Any], *, queue_map: dict[str, int] | None = None) -> VideoTaskResponse:
    return VideoTaskResponse(**_task_base_fields(task, queue_map))


def _to_task_detail_dict(
    task: dict[str, Any],
    *,
    queue_map: dict[str, int] | None = None,
    view: Literal["full", "summary"] = "full",
    summarize_error: bool | None = None,
) -> dict[str, Any]:
    req = task.get("request") or {}
    opts = req.get("provider_options")
    safe_opts: dict[str, Any] = {}
    if isinstance(opts, dict):
        for k, v in opts.items():
            if not k.startswith("__"):
                try:
                    validate_provider_options({k: v})
                    safe_opts[k] = v
                except CredentialBoundaryError:
                    continue
    legacy = _has_unsafe_legacy_options(task)
    cost_source = task.get("cost_source")
    cost_source = cost_source if cost_source in {"provider_api", "local_config", "unknown"} else "unknown"
    result_payload, error_payload = task["result"], task["error"]
    if (task.get("asset_type") or "video") == "image" and isinstance(result_payload, dict):
        outputs = _image_outputs(result_payload, task["task_id"])
        if outputs or "image_outputs" in result_payload:
            result_payload = {**result_payload, "image_outputs": outputs}
    if view == "summary" or legacy:
        result_payload = summarize_task_result_payload(result_payload)
    should_summarize_error = (view == "summary") if summarize_error is None else summarize_error
    if should_summarize_error or legacy:
        error_payload = summarize_task_error_payload(error_payload)
        if legacy and error_payload:
            error_payload = {"code": "legacy_task_error", "message": "Historical task failed"}

    raw_context = req.get("image_context")
    image_context = (
        {"mode": raw_context.get("mode"), "task_id": raw_context.get("task_id"), "image_index": raw_context.get("image_index", 0)}
        if isinstance(raw_context, dict) else None
    )
    raw_bindings = req.get("subject_bindings") or []
    subject_bindings = [
        {
            "subject_id": b["subject_id"],
            "kind": b["kind"],
            "name": b["name"],
            "description": b.get("description", ""),
            "fixed_traits": b.get("fixed_traits") if isinstance(b.get("fixed_traits"), list) else [],
            "reference_file_ids": b.get("reference_file_ids") if isinstance(b.get("reference_file_ids"), list) else [],
        }
        for b in raw_bindings
        if isinstance(b, dict)
    ]

    return {
        "task_id": task["task_id"],
        "status": task["status"],
        "asset_type": task.get("asset_type") or "video",
        "provider": task["provider"],
        "model": task["model"],
        "scene_id": task.get("scene_id"),
        "scene_title": task.get("scene_title"),
        "generation_id": task.get("generation_id"),
        "parent_version_id": task.get("parent_task_id"),
        "version_number": task.get("version_number"),
        "queue_position": queue_map.get(task["task_id"]) if queue_map is not None else None,
        "created_at": _format_iso_utc(task["created_at"]),
        "updated_at": _format_iso_utc(task["updated_at"]),
        "operation": task.get("operation") or req.get("operation"),
        "image_context": image_context,
        "credential_ref": req.get("credential_ref"),
        "routing": opts.get("__routing") if isinstance(opts, dict) and not legacy else None,
        "provider_job_id": task.get("provider_job_id"),
        "provider_status": task.get("provider_status"),
        "provider_query_endpoint": None,
        "prompt": task["prompt"],
        "negative_prompt": req.get("negative_prompt"),
        "duration_sec": req.get("duration_sec"),
        "resolution": req.get("resolution"),
        "fps": req.get("fps"),
        "seed": req.get("seed"),
        "provider_options": safe_opts,
        "subject_bindings": subject_bindings,
        "estimated_cost": task.get("estimated_cost"),
        "actual_cost": task.get("actual_cost"),
        "currency": task.get("currency"),
        "cost_source": cost_source,
        "result": result_payload,
        "error": error_payload,
    }


def _has_unsafe_legacy_options(task: dict[str, Any]) -> bool:
    options = (task.get("request") or {}).get("provider_options") or {}
    try:
        validate_provider_options({k: v for k, v in options.items() if not k.startswith("__")})
        routing = options.get("__routing")
        if isinstance(routing, dict) and isinstance(routing.get("intent"), dict):
            validate_provider_options(routing["intent"].get("provider_options") or {})
    except (CredentialBoundaryError, AttributeError, TypeError):
        return True
    return False


def _clean_string_list(values: list[str]) -> list[str]:
    return list(dict.fromkeys(value.strip() for value in values if value.strip()))


def _parse_positive_float_env(raw_value: str | None, *, fallback: float) -> float:
    try:
        parsed = float(raw_value or "")
        return parsed if parsed > 0 else fallback
    except ValueError:
        return fallback


def _log_inflight_requests_snapshot(app: FastAPI, *, context: str, limit: int = 20) -> None:
    inflight: dict[int, dict[str, Any]] = app.state.inflight_requests
    if not inflight:
        LOGGER.warning("No inflight requests during %s", context)
        return
    now = asyncio.get_running_loop().time()
    LOGGER.warning("Inflight requests during %s: %s", context, len(inflight))
    for rid, e in list(inflight.items())[:limit]:
        LOGGER.warning("inflight seq=%s method=%s path=%s age_sec=%.3f client=%s",
                       rid, e.get("method", "?"), e.get("path", ""), max(0.0, now - float(e.get("started_at", now))), e.get("client", "unknown"))


def _log_pending_asyncio_tasks(*, context: str, limit: int = 20) -> None:
    loop = asyncio.get_running_loop()
    current = asyncio.current_task(loop=loop)
    pending = [t for t in asyncio.all_tasks(loop) if t is not current and not t.done()]
    LOGGER.warning("Pending asyncio tasks during %s: %s", context, len(pending))
    for idx, task in enumerate(pending[:limit], start=1):
        coro = getattr(task.get_coro(), "__qualname__", repr(task.get_coro()))
        stack = task.get_stack(limit=1)
        loc = f"{stack[-1].f_code.co_filename}:{stack[-1].f_lineno}" if stack else "unknown"
        LOGGER.warning("pending_task[%s] coro=%s location=%s cancelled=%s", idx, coro, loc, task.cancelled())


def _should_suppress_asyncio_connection_reset(context: dict[str, Any]) -> bool:
    exc = context.get("exception")
    if os.name != "nt" or not isinstance(exc, ConnectionResetError) or getattr(exc, "winerror", None) != 10054:
        return False
    combined = f"{context.get('message') or ''} {'' if context.get('handle') is None else repr(context.get('handle'))}"
    return "_ProactorBasePipeTransport._call_connection_lost" in combined


def _install_asyncio_exception_handler() -> None:
    loop = asyncio.get_running_loop()
    if getattr(loop, "_scenewords_exception_handler_installed", False):
        return
    prev = loop.get_exception_handler()

    def _handler(cur_loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
        if _should_suppress_asyncio_connection_reset(context):
            ASYNCIO_LOGGER.debug("Suppressed noisy Windows connection reset: %s", context)
        elif prev is not None:
            prev(cur_loop, context)
        else:
            cur_loop.default_exception_handler(context)

    loop.set_exception_handler(_handler)
    setattr(loop, "_scenewords_exception_handler_installed", True)


def _serve_frontend_root_asset(filename: str) -> FileResponse:
    path = STATIC_DIR / filename
    if not path.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Frontend asset not found: {filename}")
    media_type, _ = mimetypes.guess_type(str(path))
    return FileResponse(str(path), media_type=media_type or "application/octet-stream", filename=filename)


app = create_app()
