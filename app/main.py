from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import logging
import os
import random
import re
from datetime import datetime
import mimetypes
from pathlib import Path
import shutil
from time import perf_counter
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

from app.capabilities import (
    CapabilityValidationError,
    apply_operation_defaults_and_validate,
    build_model_operations,
)
from app.config import AppConfig, ProviderConfig, load_app_config, load_provider_configs
from app.credentials import (
    CredentialBoundaryError, configured_secrets, credential_ref, redact_credential, reject_configured_secrets,
    validate_credential_ref, validate_provider_options,
)
from app.db import TaskStore
from app.pricing import PricingCatalog
from app.routing import RoutingConfig
from app.providers import PROVIDER_TYPE_REGISTRY
from app.providers.base import Provider
from app.providers.base import ProviderError
from app.providers.tuzi_image import _validate_official_image_options
from app.providers.tuzi_image_models import GPT_IMAGE_25_OFFICIAL_MODELS
from app.schemas import (
    ImageContext,
    PricingCatalogResponse,
    PricingEntryResponse,
    ProviderCatalogResponse,
    ProviderInfo,
    ProviderModelInfo,
    ProviderModelOperationInfo,
    RetryTaskRequest,
    SceneCreateInput,
    SceneDetailResponse,
    SceneGenerationResponse,
    SceneResponse,
    SubjectAssetInput,
    SubjectAssetResponse,
    SubjectReferenceFromTaskInput,
    SubjectReferenceResponse,
    TaskCostSummaryResponse,
    UploadedFileResponse,
    VideoGenerationRequest,
    VideoTaskDetail,
    VideoTaskResponse,
)
from app.worker import TaskWorker, build_provider_clients, generation_unavailable_reason

if os.name == "nt" and hasattr(asyncio, "WindowsSelectorEventLoopPolicy"):
    # The default Proactor loop on Windows can emit noisy ConnectionResetError
    # callbacks when browsers or upstream services close sockets aggressively.
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

try:
    from PIL import Image
except Exception:  # pragma: no cover - optional dependency at import time
    Image = None  # type: ignore[assignment]

STATIC_DIR = Path(__file__).parent / "static"
FRONTEND_BUILD_HINT = "Frontend assets not found. Run: pnpm --dir frontend build"
LOGGER = logging.getLogger("scenewords.shutdown")
ASYNCIO_LOGGER = logging.getLogger("scenewords.asyncio")
ARCHIVE_LOGGER = logging.getLogger("uvicorn.error")
ALLOWED_IMAGE_MIME_TYPES = {
    "image/jpeg",
    "image/png",
    "image/webp",
}
MIME_TO_EXTENSION = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}
TASK_LIST_VIEW_SUMMARY = "summary"
TASK_LIST_VIEW_FULL = "full"
TASK_SUMMARY_RESULT_KEYS = {
    "local_video_url",
    "video_url",
    "url",
    "download_url",
    "local_image_urls",
    "image_urls",
    "image_outputs",
    "thumbnail_url",
    "local_thumbnail_url",
    "poster_url",
    "local_poster_url",
    "cover_url",
    "preview_image_url",
    "first_frame_url",
}


def create_app() -> FastAPI:
    # `StaticFiles` requires the directory to exist at app creation time.
    STATIC_DIR.mkdir(parents=True, exist_ok=True)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        _install_asyncio_exception_handler()
        app_config = load_app_config()
        app.state.inflight_requests: dict[int, dict[str, Any]] = {}
        app.state.inflight_request_seq = 0
        app.state.shutdown_diagnostics_enabled = _parse_bool_env(
            os.getenv("VIDEO_GATEWAY_SHUTDOWN_DIAGNOSTICS", "false")
        )
        app.state.worker_shutdown_timeout_sec = _parse_positive_float_env(
            os.getenv("VIDEO_GATEWAY_WORKER_SHUTDOWN_TIMEOUT_SEC"),
            fallback=20.0,
        )
        app_config.output_dir.mkdir(parents=True, exist_ok=True)
        app_config.upload_dir.mkdir(parents=True, exist_ok=True)
        app_config.db_path.parent.mkdir(parents=True, exist_ok=True)
        app_config.pricing_config_path.parent.mkdir(parents=True, exist_ok=True)

        provider_configs = load_provider_configs(app_config.provider_config_path)
        pricing_catalog = PricingCatalog.load(app_config.pricing_config_path)
        routing_config = RoutingConfig.load(Path(os.getenv("VIDEO_GATEWAY_ROUTING_CONFIG", "config/routing.json")))
        store = TaskStore(app_config.db_path)
        http_client = httpx.AsyncClient()
        providers_by_type: dict[str, Provider] = {
            provider_type: provider_class(app_config=app_config, http_client=http_client)
            for provider_type, provider_class in PROVIDER_TYPE_REGISTRY.items()
        }
        providers_by_id = build_provider_clients(provider_configs, providers_by_type)
        worker = TaskWorker(
            store=store,
            provider_configs=provider_configs,
            providers=providers_by_id,
            worker_count=20,
            gateway_bearer_token=app_config.bearer_token,
        )
        await worker.start()

        app.state.config = app_config
        app.state.provider_configs = provider_configs
        app.state.pricing_catalog = pricing_catalog
        app.state.routing_config = routing_config
        app.state.store = store
        app.state.http_client = http_client
        app.state.worker = worker
        await _recover_unfinished_tasks_after_restart(app)
        try:
            yield
        finally:
            if app.state.shutdown_diagnostics_enabled:
                _log_inflight_requests_snapshot(app, context="lifespan_shutdown_start")
            try:
                await asyncio.wait_for(
                    worker.stop(),
                    timeout=app.state.worker_shutdown_timeout_sec,
                )
            except asyncio.TimeoutError:
                LOGGER.error(
                    "Timed out after %.1fs while waiting for worker.stop()",
                    app.state.worker_shutdown_timeout_sec,
                )
                if app.state.shutdown_diagnostics_enabled:
                    _log_pending_asyncio_tasks(context="worker_stop_timeout")
            await http_client.aclose()

    app = FastAPI(title="Video Gateway", version="0.1.0", lifespan=lifespan)
    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, error: RequestValidationError) -> Response:
        if request.url.path not in {"/v1/image/generations", "/v1/video/generations"}:
            return await request_validation_exception_handler(request, error)
        known = set(VideoGenerationRequest.model_fields) | {"body", "mode", "task_id", "image_index"}
        details = [{"loc": [part if isinstance(part, int) or part in known else "<field>"
                            for part in item.get("loc", ())],
                    "type": item.get("type", "invalid"), "msg": "Invalid request value"}
                   for item in error.errors()]
        return JSONResponse(status_code=422, content={"detail": details})

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.middleware("http")
    async def track_inflight_requests(
        request: Request,
        call_next: Any,
    ) -> Response:
        app.state.inflight_request_seq += 1
        request_seq = app.state.inflight_request_seq
        started_at = asyncio.get_running_loop().time()
        app.state.inflight_requests[request_seq] = {
            "method": request.method,
            "path": request.url.path,
            "started_at": started_at,
            "client": (
                f"{request.client.host}:{request.client.port}"
                if request.client
                else "unknown"
            ),
        }
        try:
            return await call_next(request)
        finally:
            entry = app.state.inflight_requests.pop(request_seq, None)
            if app.state.shutdown_diagnostics_enabled and entry is not None:
                duration_sec = max(0.0, asyncio.get_running_loop().time() - started_at)
                LOGGER.warning(
                    "request_completed seq=%s method=%s path=%s duration_sec=%.3f client=%s",
                    request_seq,
                    entry["method"],
                    entry["path"],
                    duration_sec,
                    entry["client"],
                )

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/", response_class=FileResponse)
    async def index() -> FileResponse:
        index_path = STATIC_DIR / "index.html"
        if not index_path.exists():
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=FRONTEND_BUILD_HINT,
            )
        return FileResponse(str(index_path))

    @app.get("/favicon.ico", response_class=FileResponse)
    async def favicon_ico() -> FileResponse:
        return _serve_frontend_root_asset("favicon.ico")

    @app.get("/favicon-32.png", response_class=FileResponse)
    async def favicon_png_32() -> FileResponse:
        return _serve_frontend_root_asset("favicon-32.png")

    @app.get("/apple-touch-icon.png", response_class=FileResponse)
    async def apple_touch_icon() -> FileResponse:
        return _serve_frontend_root_asset("apple-touch-icon.png")

    @app.get("/logo-mark.png", response_class=FileResponse)
    async def logo_mark() -> FileResponse:
        return _serve_frontend_root_asset("logo-mark.png")

    @app.get("/v1/models", response_model=ProviderCatalogResponse)
    async def list_models(_: None = Depends(require_auth)) -> ProviderCatalogResponse:
        provider_configs: dict[str, ProviderConfig] = app.state.provider_configs
        providers = []
        for provider in provider_configs.values():
            if not provider.enabled:
                continue
            providers.append(
                ProviderInfo(
                    id=provider.provider_id,
                    display_name=provider.display_name,
                    type=provider.provider_type,
                    supports_custom_endpoint=provider.supports_custom_endpoint,
                    models=[
                        ProviderModelInfo(
                            name=model.name,
                            display_name=model.display_name,
                            is_default=model.is_default,
                            operations=build_model_operations(
                                provider_config=provider, model_name=model.name
                            ),
                        )
                        for model in provider.models
                    ],
                )
            )
        return ProviderCatalogResponse(providers=providers, routing_providers=app.state.routing_config.catalog(provider_configs), max_upload_bytes=app.state.config.max_upload_bytes)

    def _build_queue_position_map(asset_type: str | None = None) -> dict[str, int]:
        active_tasks = app.state.store.list_active_tasks(asset_type=asset_type)
        running_tasks = [task for task in active_tasks if task["status"] == "running"]
        queued_tasks = [task for task in active_tasks if task["status"] == "queued"]

        queue_map: dict[str, int] = {}
        for task in running_tasks:
            queue_map[task["task_id"]] = 0
        for index, task in enumerate(queued_tasks, start=1):
            queue_map[task["task_id"]] = index
        return queue_map

    def _redact_known(value: Any) -> Any:
        for secret in configured_secrets(list(app.state.provider_configs.values()), app.state.config.bearer_token):
            value = redact_credential(value, secret)
        return value

    def _public_detail(task: dict[str, Any], **kwargs: Any) -> VideoTaskDetail:
        detail = _to_task_detail(task, **kwargs)
        return VideoTaskDetail.model_validate(_redact_known(detail.model_dump()))

    def _validate_generation_payload(
        payload: VideoGenerationRequest,
        *,
        allowed_provider_types: set[str] | None = None,
    ) -> tuple[ProviderConfig, ProviderModelOperationInfo]:
        provider_configs: dict[str, ProviderConfig] = app.state.provider_configs
        models = [payload.model]
        extra_body = payload.provider_options.get("extra_body")
        for override in (
            payload.provider_options.get("model"),
            extra_body.get("model") if isinstance(extra_body, dict) else None,
        ):
            if isinstance(override, str) and override.strip():
                models.append(override.strip())
        for model in models:
            unavailable = generation_unavailable_reason(provider_configs, payload.provider, model)
            if unavailable:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail=unavailable,
                )
        provider_config = provider_configs[payload.provider]
        if (
            allowed_provider_types
            and provider_config.provider_type not in allowed_provider_types
        ):
            accepted = ", ".join(sorted(allowed_provider_types))
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Provider type {provider_config.provider_type} is not allowed for this route. "
                    f"Allowed: {accepted}"
                ),
            )
        operations = build_model_operations(
            provider_config=provider_config, model_name=payload.model
        )
        configured_sizes = {size for sizes in app.state.routing_config.ratio_sizes.values() for size in sizes.values()}
        if payload.model in GPT_IMAGE_25_OFFICIAL_MODELS and payload.resolution in configured_sizes:
            for operation in operations:
                for field in operation.fields:
                    if field.key == "resolution":
                        field.options = []
        try:
            apply_operation_defaults_and_validate(request=payload, operations=operations)
            if provider_config.provider_type == "tuzi_image" and payload.model.lower() in GPT_IMAGE_25_OFFICIAL_MODELS:
                _validate_official_image_options(payload.provider_options)
        except (CapabilityValidationError, ProviderError) as error:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(error),
            ) from error
        operation = next(
            (item for item in operations if item.id == payload.operation),
            None,
        )
        if not operation:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Unsupported operation: {payload.operation}",
            )
        return provider_config, operation

    def _estimate_cost_for_request(
        payload: VideoGenerationRequest,
    ) -> tuple[float | None, str | None, str]:
        pricing_catalog: PricingCatalog = app.state.pricing_catalog
        route = payload.provider_options.get("__routing")
        if route:
            return route["plan"][0]["cost"], route["currency"], "local_config"
        quality = payload.resolution_tier or payload.provider_options.get("resolution_tier")
        if quality is None:
            quality = payload.provider_options.get("quality")
        quality_text = quality.strip() if isinstance(quality, str) and quality.strip() else None
        amount, currency, source = pricing_catalog.estimate(
            provider=payload.provider,
            model=payload.model,
            operation=payload.operation,
            duration_sec=payload.duration_sec,
            resolution=payload.resolution,
            quality=quality_text,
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
        # Validate caller lineage before importing anything, without creating a generation.
        _prepare_generation_lineage(payload, asset_type=asset_type, store=app.state.store, create=False)
        if any(payload.provider_options.get(key) for key in (
            "image_file_ids", "image", "input_reference_file_ids", "input_references", "input_reference",
        )):
            # In particular, retries already carry the durable file ids. Never reselect.
            if context.mode == "latest":
                payload.image_context = ImageContext(mode="none")
            return
        source = None
        image_index = context.image_index
        if context.mode == "latest":
            image_index = 0
            if payload.scene_id:
                source = next((task for task in app.state.store.list_scene_image_results(payload.scene_id)
                               if _has_image_output(task, 0, app.state.config)), None)
            if source is None:
                # Freeze the absence of context too: retries must not acquire a later image.
                payload.image_context = ImageContext(mode="none")
                return
        else:
            if not context.task_id:
                raise HTTPException(status_code=400, detail="Selected image context requires task_id")
            try:
                source = app.state.store.get_task(context.task_id)
            except KeyError as error:
                raise HTTPException(status_code=404, detail="Task not found") from error
        # Pin the source before the first await; do not query latest after download/queueing.
        payload.image_context = ImageContext(mode="selected", task_id=source["task_id"], image_index=image_index)
        if context.mode == "latest" and source.get("generation_id"):
            payload.generation_id = source["generation_id"]
            payload.parent_version_id = source["task_id"]
        imported = await _archive_image_output_as_file(source["task_id"], image_index)
        payload.provider_options["image_file_ids"] = [imported.file_id]

    async def _enqueue_task(
        payload: VideoGenerationRequest,
        *,
        asset_type: str,
        allowed_provider_types: set[str] | None = None,
        prepare_lineage: bool = True,
        smart_retry: bool = False,
    ) -> VideoTaskResponse:
        if any(key.startswith("__") for key in payload.provider_options):
            raise HTTPException(status_code=400, detail="Internal provider options cannot be supplied")
        try:
            validate_provider_options(payload.provider_options)
            reject_configured_secrets(payload.model_dump(mode="json"), list(app.state.provider_configs.values()),
                                      app.state.config.bearer_token)
        except CredentialBoundaryError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        if bool(payload.provider) != bool(payload.model):
            raise HTTPException(status_code=400, detail="Supply both provider and model, or neither")
        if payload.credential_ref is not None:
            config = app.state.provider_configs.get(payload.provider)
            if config is None:
                raise HTTPException(status_code=400, detail="Credential reference is unavailable or not authorized")
            try:
                validate_credential_ref(config, payload.credential_ref)
            except CredentialBoundaryError as error:
                raise HTTPException(status_code=400, detail=str(error)) from error
        await _resolve_image_context(payload, asset_type)
        if not payload.provider or smart_retry:
            try:
                payload = app.state.routing_config.resolve(payload, asset_type, app.state.provider_configs, app.state.pricing_catalog)
            except ValueError as error:
                raise HTTPException(status_code=400, detail=str(error)) from error
        provider_config, operation = _validate_generation_payload(
            payload,
            allowed_provider_types=allowed_provider_types,
        )
        if payload.credential_ref is None:
            payload.credential_ref = credential_ref(provider_config)
        try:
            validate_credential_ref(provider_config, payload.credential_ref)
        except CredentialBoundaryError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        _resolve_uploaded_files(
            request_payload=payload,
            operation=operation,
            store=app.state.store,
            app_config=app.state.config,
        )
        _apply_orientation_mode_to_resolution(payload)
        try:
            reject_configured_secrets(payload.model_dump(mode="json"), list(app.state.provider_configs.values()),
                                      app.state.config.bearer_token)
        except CredentialBoundaryError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        if prepare_lineage:
            scene_id, generation_id, parent_task_id = _prepare_generation_lineage(
                payload,
                asset_type=asset_type,
                store=app.state.store,
            )
        else:
            scene_id = (payload.scene_id or "").strip() or None
            generation_id = None
            parent_task_id = None
            payload.generation_id = None
            payload.parent_version_id = None
        estimated_cost, currency, cost_source = _estimate_cost_for_request(payload)
        task_id = str(uuid4())
        prompt_text = payload.prompt or ""
        task = app.state.store.create_task(
            task_id=task_id,
            provider=payload.provider,
            model=payload.model,
            operation=payload.operation,
            prompt=prompt_text,
            request_payload=payload.model_dump(mode="json"),
            asset_type=asset_type,
            estimated_cost=estimated_cost,
            currency=currency,
            cost_source=cost_source,
            scene_id=scene_id,
            generation_id=generation_id,
            parent_task_id=parent_task_id,
        )
        await app.state.worker.submit(task_id)
        return _to_task_response(
            task,
            queue_map=_build_queue_position_map(asset_type=asset_type),
        )

    async def _enqueue_video_task(payload: VideoGenerationRequest, *, smart_retry: bool = False) -> VideoTaskResponse:
        return await _enqueue_task(payload, asset_type="video", smart_retry=smart_retry)

    async def _enqueue_image_task(payload: VideoGenerationRequest, *, smart_retry: bool = False) -> VideoTaskResponse:
        return await _enqueue_task(
            payload,
            asset_type="image",
            allowed_provider_types={"tuzi_image"},
            smart_retry=smart_retry,
        )

    def _retry_request(task: dict[str, Any], retry: RetryTaskRequest) -> VideoGenerationRequest:
        stored = task["request"]
        route = stored.get("provider_options", {}).get("__routing")
        source = route["intent"] if route and retry.routing_mode == "auto" else stored
        payload = VideoGenerationRequest.model_validate(source)
        public_options = {key: value for key, value in payload.provider_options.items() if not key.startswith("__")}
        try:
            stored_options = stored.get("provider_options") or {}
            validate_provider_options({key: value for key, value in stored_options.items() if not key.startswith("__")})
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
            if not _provider_supports_seed_retry(task["provider"], app.state.provider_configs):
                raise HTTPException(status_code=400, detail="This provider cannot honor new_seed")
            payload.seed = random.SystemRandom().randint(1, 2_147_483_647)
        pinned = retry.routing_mode == "exact" or (retry.retry_mode == "same_seed" and payload.seed is not None)
        if pinned:
            payload.provider, payload.model = task["provider"], task["model"]
        else:
            payload.provider = payload.model = ""
            payload.credential_ref = None
        if task.get("generation_id"):
            payload.scene_id = task.get("scene_id")
            payload.generation_id = task["generation_id"]
            payload.parent_version_id = task["task_id"]
        return payload

    @app.post("/v1/video/generations", response_model=VideoTaskResponse)
    async def create_video_task(
        payload: VideoGenerationRequest, _: None = Depends(require_auth)
    ) -> VideoTaskResponse:
        return await _enqueue_video_task(payload)

    @app.post("/v1/video/tasks/{task_id}/retry", response_model=VideoTaskResponse)
    async def retry_video_task(
        task_id: str,
        retry_payload: RetryTaskRequest,
        _: None = Depends(require_auth),
    ) -> VideoTaskResponse:
        try:
            task = app.state.store.get_task(task_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="Task not found") from error
        if task.get("asset_type", "video") != "video":
            raise HTTPException(status_code=404, detail="Task not found")

        unavailable = generation_unavailable_reason(app.state.provider_configs, task["provider"], task["model"])
        if unavailable and retry_payload.routing_mode == "exact":
            raise HTTPException(status_code=503, detail=unavailable)
        return await _enqueue_video_task(_retry_request(task, retry_payload), smart_retry=retry_payload.routing_mode == "auto")

    @app.post("/v1/video/tasks/{task_id}/cancel", response_model=VideoTaskDetail)
    async def cancel_video_task(
        task_id: str, _: None = Depends(require_auth)
    ) -> VideoTaskDetail:
        try:
            task = app.state.store.get_task(task_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="Task not found") from error
        if task.get("asset_type", "video") != "video":
            raise HTTPException(status_code=404, detail="Task not found")

        if task["status"] in {"queued", "running"}:
            app.state.worker.cancel(task_id)
            app.state.store.set_canceled(task_id)
            task = app.state.store.get_task(task_id)
        return _public_detail(task, queue_map=_build_queue_position_map(asset_type="video"))

    @app.delete(
        "/v1/video/tasks/{task_id}",
        status_code=status.HTTP_204_NO_CONTENT,
        response_class=Response,
    )
    async def delete_video_task(task_id: str, _: None = Depends(require_auth)) -> Response:
        try:
            task = app.state.store.get_task(task_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="Task not found") from error
        if task.get("asset_type", "video") != "video":
            raise HTTPException(status_code=404, detail="Task not found")
        app.state.worker.cancel(task_id)
        _delete_archived_assets(app.state.config.output_dir, task_id)
        app.state.store.delete_task(task_id)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.get("/v1/video/tasks", response_model=list[VideoTaskDetail])
    async def list_video_tasks(
        limit: int = 20,
        offset: int = 0,
        view: Literal["full", "summary"] = TASK_LIST_VIEW_FULL,
        _: None = Depends(require_auth),
    ) -> list[VideoTaskDetail]:
        max_limit = app.state.config.max_recent_tasks
        bounded_limit = min(max(limit, 1), max_limit)
        bounded_offset = max(offset, 0)
        tasks = app.state.store.list_tasks(
            limit=bounded_limit,
            asset_type="video",
            offset=bounded_offset,
        )
        queue_map = _build_queue_position_map(asset_type="video")
        return [_public_detail(task, queue_map=queue_map, view=view) for task in tasks]

    @app.get("/v1/video/tasks/{task_id}", response_model=VideoTaskDetail)
    async def get_video_task(
        task_id: str, _: None = Depends(require_auth)
    ) -> VideoTaskDetail:
        try:
            task = app.state.store.get_task(task_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="Task not found") from error
        if task.get("asset_type", "video") != "video":
            raise HTTPException(status_code=404, detail="Task not found")
        return _public_detail(task, queue_map=_build_queue_position_map(asset_type="video"))

    @app.get("/v1/pricing", response_model=PricingCatalogResponse)
    async def get_pricing(_: None = Depends(require_auth)) -> PricingCatalogResponse:
        pricing_catalog: PricingCatalog = app.state.pricing_catalog
        entries = [
            PricingEntryResponse(
                provider=entry.provider,
                model=entry.model,
                operation=entry.operation,
                quality=entry.quality,
                resolution=entry.resolution,
                duration_sec=entry.duration_sec,
                fixed_cost=entry.fixed_cost,
                cost_per_second=entry.cost_per_second,
                discount_rate=entry.discount_rate,
                currency=entry.currency,
                effective_from=entry.effective_from,
            )
            for entry in pricing_catalog.entries
        ]
        return PricingCatalogResponse(
            mode="local_config",
            currency=pricing_catalog.currency,
            pricing_version=pricing_catalog.pricing_version,
            entries=entries,
        )

    @app.get("/v1/tasks/summary", response_model=TaskCostSummaryResponse)
    async def get_task_cost_summary(
        _: None = Depends(require_auth),
    ) -> TaskCostSummaryResponse:
        summary = app.state.store.summarize_task_costs()
        pricing_catalog: PricingCatalog = app.state.pricing_catalog
        return TaskCostSummaryResponse(
            charged_cost_total=summary["charged_cost_total"],
            charged_task_count=summary["charged_task_count"],
            pending_estimated_cost_total=summary["pending_estimated_cost_total"],
            pending_estimated_task_count=summary["pending_estimated_task_count"],
            currency=pricing_catalog.currency,
        )

    @app.get("/v1/video/tasks/{task_id}/result")
    async def get_video_result(
        task_id: str, _: None = Depends(require_auth)
    ) -> dict[str, Any]:
        try:
            task = app.state.store.get_task(task_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="Task not found") from error
        if task.get("asset_type", "video") != "video":
            raise HTTPException(status_code=404, detail="Task not found")

        if task["status"] != "succeeded":
            raise HTTPException(
                status_code=409,
                detail={"status": task["status"], "error": _public_detail(task).error},
            )
        result = task["result"]
        if _has_unsafe_legacy_options(task):
            result = _summarize_task_result_payload(result)
        return {"task_id": task_id, "result": _redact_known(result)}

    @app.post("/v1/image/generations", response_model=VideoTaskResponse)
    async def create_image_task(
        payload: VideoGenerationRequest, _: None = Depends(require_auth)
    ) -> VideoTaskResponse:
        return await _enqueue_image_task(payload)

    @app.post("/v1/image/tasks/{task_id}/retry", response_model=VideoTaskResponse)
    async def retry_image_task(
        task_id: str,
        retry_payload: RetryTaskRequest,
        _: None = Depends(require_auth),
    ) -> VideoTaskResponse:
        try:
            task = app.state.store.get_task(task_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="Task not found") from error
        if task.get("asset_type", "video") != "image":
            raise HTTPException(status_code=404, detail="Task not found")

        unavailable = generation_unavailable_reason(app.state.provider_configs, task["provider"], task["model"])
        if unavailable and retry_payload.routing_mode == "exact":
            raise HTTPException(status_code=503, detail=unavailable)
        return await _enqueue_image_task(_retry_request(task, retry_payload), smart_retry=retry_payload.routing_mode == "auto")

    @app.post("/v1/image/tasks/{task_id}/cancel", response_model=VideoTaskDetail)
    async def cancel_image_task(
        task_id: str, _: None = Depends(require_auth)
    ) -> VideoTaskDetail:
        try:
            task = app.state.store.get_task(task_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="Task not found") from error
        if task.get("asset_type", "video") != "image":
            raise HTTPException(status_code=404, detail="Task not found")

        if task["status"] in {"queued", "running"}:
            app.state.worker.cancel(task_id)
            app.state.store.set_canceled(task_id)
            task = app.state.store.get_task(task_id)
        return _public_detail(task, queue_map=_build_queue_position_map(asset_type="image"))

    @app.delete(
        "/v1/image/tasks/{task_id}",
        status_code=status.HTTP_204_NO_CONTENT,
        response_class=Response,
    )
    async def delete_image_task(task_id: str, _: None = Depends(require_auth)) -> Response:
        try:
            task = app.state.store.get_task(task_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="Task not found") from error
        if task.get("asset_type", "video") != "image":
            raise HTTPException(status_code=404, detail="Task not found")
        app.state.worker.cancel(task_id)
        _delete_archived_assets(app.state.config.output_dir, task_id)
        app.state.store.delete_task(task_id)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.get("/v1/image/tasks", response_model=list[VideoTaskDetail])
    async def list_image_tasks(
        limit: int = 20,
        offset: int = 0,
        view: Literal["full", "summary"] = TASK_LIST_VIEW_FULL,
        _: None = Depends(require_auth),
    ) -> list[VideoTaskDetail]:
        max_limit = app.state.config.max_recent_tasks
        bounded_limit = min(max(limit, 1), max_limit)
        bounded_offset = max(offset, 0)
        tasks = app.state.store.list_tasks(
            limit=bounded_limit,
            asset_type="image",
            offset=bounded_offset,
        )
        queue_map = _build_queue_position_map(asset_type="image")
        return [_public_detail(task, queue_map=queue_map, view=view) for task in tasks]

    @app.get("/v1/image/tasks/{task_id}", response_model=VideoTaskDetail)
    async def get_image_task(
        task_id: str, _: None = Depends(require_auth)
    ) -> VideoTaskDetail:
        try:
            task = app.state.store.get_task(task_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="Task not found") from error
        if task.get("asset_type", "video") != "image":
            raise HTTPException(status_code=404, detail="Task not found")
        return _public_detail(task, queue_map=_build_queue_position_map(asset_type="image"))

    @app.get("/v1/image/tasks/{task_id}/result")
    async def get_image_result(
        task_id: str, _: None = Depends(require_auth)
    ) -> dict[str, Any]:
        try:
            task = app.state.store.get_task(task_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="Task not found") from error
        if task.get("asset_type", "video") != "image":
            raise HTTPException(status_code=404, detail="Task not found")

        if task["status"] != "succeeded":
            raise HTTPException(
                status_code=409,
                detail={"status": task["status"], "error": _public_detail(task).error},
            )
        result = task["result"]
        if _has_unsafe_legacy_options(task):
            result = _summarize_task_result_payload(result)
        return {"task_id": task_id, "result": _redact_known(result)}

    async def _archive_image_output_as_file(
        task_id: str, image_index: int
    ) -> UploadedFileResponse:
        import_started = perf_counter()
        task_lookup_started = perf_counter()
        try:
            task = app.state.store.get_task(task_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="Task not found") from error
        task_lookup_ms = (perf_counter() - task_lookup_started) * 1000
        if task.get("asset_type") != "image" or task.get("status") != "succeeded":
            raise HTTPException(status_code=409, detail="Task has no completed image result")
        result = task.get("result") or {}
        file_bytes: bytes | None = None
        mime_type: str | None = None
        source_kind = "remote_url"
        source_elapsed_ms = 0.0
        local_resolve_ms = 0.0
        mime_guess_ms = 0.0
        local_resolve_started = perf_counter()
        output = next((item for item in _image_outputs(result, task_id) if item["index"] == image_index), None)
        image_url = output.get("local_url") if output else None
        if image_url:
            expected_prefix = f"/v1/assets/{task_id}/"
            if isinstance(image_url, str) and image_url.startswith(expected_prefix):
                filename = image_url.removeprefix(expected_prefix).split("?", 1)[0]
                if Path(filename).name == filename:
                    source_path = app.state.config.output_dir / "assets" / task_id / filename
                    if source_path.is_file():
                        mime_started = perf_counter()
                        guessed_mime_type, _ = mimetypes.guess_type(filename)
                        mime_guess_ms = (perf_counter() - mime_started) * 1000
                        if guessed_mime_type in ALLOWED_IMAGE_MIME_TYPES:
                            local_resolve_ms = (perf_counter() - local_resolve_started) * 1000
                            source_started = perf_counter()
                            try:
                                file_bytes = source_path.read_bytes()
                            except OSError as error:
                                raise HTTPException(
                                    status_code=500,
                                    detail="Failed to read archived generated image",
                                ) from error
                            mime_type = guessed_mime_type
                            source_kind = "local_archive"
                            source_elapsed_ms = (perf_counter() - source_started) * 1000

        if file_bytes is None or mime_type is None:
            local_resolve_ms = (perf_counter() - local_resolve_started) * 1000
            source_url = output.get("url") if output else None
            if not isinstance(source_url, str) or not source_url:
                raise HTTPException(status_code=400, detail="Image result not found")
            source_started = perf_counter()
            response: httpx.Response | None = None
            for attempt in range(2):
                try:
                    response = await app.state.http_client.get(
                        source_url,
                        timeout=90.0,
                        follow_redirects=True,
                    )
                except Exception as error:
                    if attempt == 0:
                        continue
                    LOGGER.warning(
                        "Failed to recover remote image output for task %s",
                        task_id,
                    )
                    ARCHIVE_LOGGER.info(
                        "reuse_file_import task_id=%s image_index=%d source=remote_url "
                        "outcome=failed stage=fetch source_ms=%.2f total_ms=%.2f",
                        task_id,
                        image_index,
                        (perf_counter() - source_started) * 1000,
                        (perf_counter() - import_started) * 1000,
                    )
                    raise HTTPException(
                        status_code=502,
                        detail="Failed to download generated image from provider",
                    ) from error
                if response.status_code != 429 and response.status_code < 500:
                    break
            if response is None:
                ARCHIVE_LOGGER.info(
                    "reuse_file_import task_id=%s image_index=%d source=remote_url "
                    "outcome=failed stage=fetch source_ms=%.2f total_ms=%.2f",
                    task_id,
                    image_index,
                    (perf_counter() - source_started) * 1000,
                    (perf_counter() - import_started) * 1000,
                )
                raise HTTPException(
                    status_code=502,
                    detail="Failed to download generated image from provider",
                )
            if response.status_code >= 400 or not response.content:
                ARCHIVE_LOGGER.info(
                    "reuse_file_import task_id=%s image_index=%d source=remote_url "
                    "outcome=failed stage=fetch status=%d source_ms=%.2f total_ms=%.2f",
                    task_id,
                    image_index,
                    response.status_code,
                    (perf_counter() - source_started) * 1000,
                    (perf_counter() - import_started) * 1000,
                )
                raise HTTPException(
                    status_code=502,
                    detail="Failed to download generated image from provider",
                )
            try:
                mime_type = _resolve_upload_mime_type(
                    response.headers.get("content-type"),
                    Path(urlparse(source_url).path).name,
                )
            except HTTPException as error:
                ARCHIVE_LOGGER.info(
                    "reuse_file_import task_id=%s image_index=%d source=remote_url "
                    "outcome=failed stage=mime source_ms=%.2f total_ms=%.2f",
                    task_id,
                    image_index,
                    (perf_counter() - source_started) * 1000,
                    (perf_counter() - import_started) * 1000,
                )
                raise HTTPException(
                    status_code=502,
                    detail="Provider result is not a supported image",
                ) from error
            file_bytes = response.content
            source_elapsed_ms = (perf_counter() - source_started) * 1000

        # Reuse by verified content, not by the caller-controlled original filename.
        file_hash_started = perf_counter()
        file_sha256 = hashlib.sha256(file_bytes).hexdigest()
        file_hash_ms = (perf_counter() - file_hash_started) * 1000
        for record in app.state.store.find_files_by_sha256(file_sha256):
            stored_path = app.state.config.upload_dir / record["stored_name"]
            try:
                matches = (record["mime_type"] == mime_type and stored_path.is_file()
                           and hashlib.sha256(stored_path.read_bytes()).hexdigest() == file_sha256)
            except OSError:
                continue
            if matches:
                app.state.store.touch_file(record["file_id"])
                return UploadedFileResponse(
                    file_id=record["file_id"], original_name=record["original_name"],
                    mime_type=record["mime_type"], size_bytes=record["size_bytes"],
                    sha256=record["sha256"], created_at=_as_datetime(record["created_at"]),
                    url=f"/v1/files/{record['file_id']}",
                )

        write_started = perf_counter()
        try:
            file_id = str(uuid4())
            extension = MIME_TO_EXTENSION[mime_type]
            stored_name = f"{file_id}{extension}"
            (app.state.config.upload_dir / stored_name).write_bytes(file_bytes)
        except OSError as error:
            raise HTTPException(status_code=500, detail="Failed to persist generated image") from error
        file_write_ms = (perf_counter() - write_started) * 1000
        record_started = perf_counter()
        file_record = app.state.store.create_file(
            file_id=file_id,
            original_name=f"generated-{task_id[:8]}-{image_index}{extension}",
            stored_name=stored_name,
            mime_type=mime_type,
            size_bytes=len(file_bytes),
            sha256=file_sha256,
        )
        file_record_ms = (perf_counter() - record_started) * 1000
        total_ms = (perf_counter() - import_started) * 1000
        other_ms = max(
            0.0,
            total_ms
            - task_lookup_ms
            - local_resolve_ms
            - source_elapsed_ms
            - file_write_ms
            - file_hash_ms
            - file_record_ms,
        )
        ARCHIVE_LOGGER.info(
            "reuse_file_import task_id=%s image_index=%d source=%s bytes=%d "
            "task_lookup_ms=%.2f local_resolve_ms=%.2f mime_guess_ms=%.2f source_ms=%.2f "
            "file_write_ms=%.2f file_hash_ms=%.2f file_record_ms=%.2f "
            "other_ms=%.2f total_ms=%.2f",
            task_id,
            image_index,
            source_kind,
            len(file_bytes),
            task_lookup_ms,
            local_resolve_ms,
            mime_guess_ms,
            source_elapsed_ms,
            file_write_ms,
            file_hash_ms,
            file_record_ms,
            other_ms,
            total_ms,
        )
        return UploadedFileResponse(
            file_id=file_record["file_id"],
            original_name=file_record["original_name"],
            mime_type=file_record["mime_type"],
            size_bytes=file_record["size_bytes"],
            sha256=file_record["sha256"],
            created_at=_as_datetime(file_record["created_at"]),
            url=f"/v1/files/{file_record['file_id']}",
        )

    @app.post(
        "/v1/image/tasks/{task_id}/outputs/{image_index}/file",
        response_model=UploadedFileResponse,
    )
    async def import_image_task_output(
        task_id: str,
        image_index: int,
        _: None = Depends(require_auth),
    ) -> UploadedFileResponse:
        if image_index < 0:
            raise HTTPException(status_code=400, detail="Image result not found")
        return await _archive_image_output_as_file(task_id, image_index)

    @app.post("/v1/files", response_model=UploadedFileResponse)
    async def upload_file(
        file: UploadFile = File(...), _: None = Depends(require_auth)
    ) -> UploadedFileResponse:
        app_config: AppConfig = app.state.config
        max_size_bytes = app_config.max_upload_bytes
        file_bytes = await file.read(max_size_bytes + 1)
        if not file_bytes:
            raise HTTPException(status_code=400, detail="Uploaded file is empty")
        if len(file_bytes) > max_size_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"File exceeds max size: {app_config.max_upload_mb}MB",
            )

        original_name = (file.filename or "").strip() or "upload"
        mime_type = _resolve_upload_mime_type(
            content_type=file.content_type,
            filename=original_name,
        )
        extension = MIME_TO_EXTENSION[mime_type]
        file_id = str(uuid4())
        stored_name = f"{file_id}{extension}"
        target_path = app_config.upload_dir / stored_name

        try:
            with target_path.open("wb") as target:
                target.write(file_bytes)
        except OSError as error:
            raise HTTPException(status_code=500, detail="Failed to persist uploaded file") from error

        sha256 = hashlib.sha256(file_bytes).hexdigest()
        file_record = app.state.store.create_file(
            file_id=file_id,
            original_name=original_name,
            stored_name=stored_name,
            mime_type=mime_type,
            size_bytes=len(file_bytes),
            sha256=sha256,
        )
        return UploadedFileResponse(
            file_id=file_record["file_id"],
            original_name=file_record["original_name"],
            mime_type=file_record["mime_type"],
            size_bytes=file_record["size_bytes"],
            sha256=file_record["sha256"],
            created_at=_as_datetime(file_record["created_at"]),
            url=f"/v1/files/{file_record['file_id']}",
        )

    @app.get("/v1/files/{file_id}")
    async def get_uploaded_file(
        file_id: str, _: None = Depends(require_auth)
    ) -> FileResponse:
        try:
            file_record = app.state.store.get_file(file_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="File not found") from error

        app.state.store.touch_file(file_id)
        file_path = app.state.config.upload_dir / file_record["stored_name"]
        if not file_path.exists():
            raise HTTPException(status_code=404, detail="File content not found on disk")

        return FileResponse(
            str(file_path),
            media_type=file_record["mime_type"],
            filename=file_record["original_name"],
        )

    def _subject_response(subject: dict[str, Any]) -> SubjectAssetResponse:
        return SubjectAssetResponse(
            subject_id=subject["subject_id"],
            kind=subject["kind"],
            name=subject["name"],
            description=subject["description"],
            fixed_traits=subject["fixed_traits"],
            variable_traits=subject["variable_traits"],
            references=[
                SubjectReferenceResponse(
                    **reference,
                    url=f"/v1/files/{reference['file_id']}",
                )
                for reference in subject["references"]
            ],
            created_at=_as_datetime(subject["created_at"]),
            updated_at=_as_datetime(subject["updated_at"]),
        )

    def _validated_subject_references(
        payload: SubjectAssetInput,
    ) -> list[dict[str, Any]]:
        seen_file_ids: set[str] = set()
        references: list[dict[str, Any]] = []
        primary_assigned = False
        for item in payload.references:
            file_id = item.file_id.strip()
            if not file_id or file_id in seen_file_ids:
                continue
            try:
                app.state.store.get_file(file_id)
            except KeyError as error:
                raise HTTPException(status_code=400, detail=f"Unknown file: {file_id}") from error
            seen_file_ids.add(file_id)
            is_primary = bool(item.is_primary and not primary_assigned)
            primary_assigned = primary_assigned or is_primary
            references.append(
                {
                    "reference_id": str(uuid4()),
                    "file_id": file_id,
                    "role": item.role.strip() or "reference",
                    "is_primary": is_primary,
                }
            )
        if references and not primary_assigned:
            references[0]["is_primary"] = True
        return references

    @app.get("/v1/subjects", response_model=list[SubjectAssetResponse])
    async def list_subjects(_: None = Depends(require_auth)) -> list[SubjectAssetResponse]:
        return [_subject_response(item) for item in app.state.store.list_subjects()]

    @app.post("/v1/subjects", response_model=SubjectAssetResponse, status_code=201)
    async def create_subject(
        payload: SubjectAssetInput, _: None = Depends(require_auth)
    ) -> SubjectAssetResponse:
        name = payload.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="Subject name is required")
        subject = app.state.store.create_subject(
            subject_id=str(uuid4()),
            kind=payload.kind,
            name=name,
            description=payload.description.strip(),
            fixed_traits=_clean_string_list(payload.fixed_traits),
            variable_traits=_clean_string_list(payload.variable_traits),
            references=_validated_subject_references(payload),
        )
        return _subject_response(subject)

    @app.put("/v1/subjects/{subject_id}", response_model=SubjectAssetResponse)
    async def update_subject(
        subject_id: str,
        payload: SubjectAssetInput,
        _: None = Depends(require_auth),
    ) -> SubjectAssetResponse:
        name = payload.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="Subject name is required")
        try:
            subject = app.state.store.update_subject(
                subject_id=subject_id,
                kind=payload.kind,
                name=name,
                description=payload.description.strip(),
                fixed_traits=_clean_string_list(payload.fixed_traits),
                variable_traits=_clean_string_list(payload.variable_traits),
                references=_validated_subject_references(payload),
            )
        except KeyError as error:
            raise HTTPException(status_code=404, detail="Subject not found") from error
        return _subject_response(subject)

    @app.delete("/v1/subjects/{subject_id}", status_code=204)
    async def delete_subject(subject_id: str, _: None = Depends(require_auth)) -> Response:
        try:
            app.state.store.delete_subject(subject_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="Subject not found") from error
        return Response(status_code=204)

    @app.post(
        "/v1/subjects/{subject_id}/references/from-task",
        response_model=SubjectAssetResponse,
    )
    async def add_subject_reference_from_task(
        subject_id: str,
        payload: SubjectReferenceFromTaskInput,
        _: None = Depends(require_auth),
    ) -> SubjectAssetResponse:
        try:
            subject = app.state.store.get_subject(subject_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="Subject not found") from error
        imported_file = await _archive_image_output_as_file(
            payload.task_id, payload.image_index
        )
        updated = app.state.store.add_subject_reference(
            subject_id=subject_id,
            reference_id=str(uuid4()),
            file_id=imported_file.file_id,
            role=payload.role.strip() or "reference",
            is_primary=payload.is_primary or not subject["references"],
        )
        return _subject_response(updated)

    def _scene_response(scene: dict[str, Any]) -> SceneResponse:
        return SceneResponse(
            scene_id=scene["scene_id"],
            title=scene["title"],
            description=scene["description"],
            generation_count=scene["generation_count"],
            version_count=scene["version_count"],
            created_at=_as_datetime(scene["created_at"]),
            updated_at=_as_datetime(scene["updated_at"]),
        )

    @app.get("/v1/scenes", response_model=list[SceneResponse])
    async def list_scenes(_: None = Depends(require_auth)) -> list[SceneResponse]:
        return [_scene_response(scene) for scene in app.state.store.list_scenes()]

    @app.get("/v1/scenes/{scene_id}", response_model=SceneDetailResponse)
    async def get_scene(
        scene_id: str, _: None = Depends(require_auth)
    ) -> SceneDetailResponse:
        try:
            scene = app.state.store.get_scene(scene_id)
            generations = app.state.store.get_scene_generations(scene_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="Scene not found") from error
        return SceneDetailResponse(
            **_scene_response(scene).model_dump(),
            generations=[
                SceneGenerationResponse(
                    generation_id=generation["generation_id"],
                    asset_type=generation["asset_type"],
                    created_at=_as_datetime(generation["created_at"]),
                    versions=[
                        _public_detail(version) for version in generation["versions"]
                    ],
                )
                for generation in generations
            ],
        )

    @app.post("/v1/scenes", response_model=SceneResponse, status_code=201)
    async def create_scene(
        payload: SceneCreateInput, _: None = Depends(require_auth)
    ) -> SceneResponse:
        title = payload.title.strip()
        if not title:
            raise HTTPException(status_code=400, detail="Scene title is required")
        scene = app.state.store.create_scene(
            scene_id=str(uuid4()),
            title=title,
            description=payload.description.strip(),
        )
        return _scene_response(scene)

    @app.delete(
        "/v1/generations/{generation_id}",
        status_code=status.HTTP_204_NO_CONTENT,
        response_class=Response,
    )
    async def delete_generation(
        generation_id: str, _: None = Depends(require_auth)
    ) -> Response:
        try:
            task_ids = app.state.store.list_generation_task_ids(generation_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="Generation not found") from error
        for task_id in task_ids:
            app.state.worker.cancel(task_id)
        try:
            app.state.store.delete_generation(generation_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="Generation not found") from error
        for task_id in task_ids:
            _delete_archived_assets(app.state.config.output_dir, task_id)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.get("/v1/assets/{task_id}/{filename}")
    async def get_archived_asset(
        task_id: str,
        filename: str,
        _: None = Depends(require_auth),
    ) -> FileResponse:
        if Path(filename).name != filename:
            raise HTTPException(status_code=400, detail="Invalid filename")

        archive_root = app.state.config.output_dir / "assets"
        file_path = (archive_root / task_id / filename).resolve()
        try:
            file_path.relative_to(archive_root.resolve())
        except ValueError as error:
            raise HTTPException(status_code=400, detail="Invalid asset path") from error

        if not file_path.exists() or not file_path.is_file():
            raise HTTPException(status_code=404, detail="Archived asset not found")

        media_type, _ = mimetypes.guess_type(str(file_path))
        return FileResponse(
            str(file_path),
            media_type=media_type or "application/octet-stream",
            filename=filename,
        )

    return app


def _provider_supports_seed_retry(
    provider_id: str, provider_configs: dict[str, ProviderConfig]
) -> bool:
    provider_config = provider_configs.get(provider_id)
    if not provider_config:
        return True
    return not provider_config.provider_type.startswith("tuzi")


def _prepare_generation_lineage(
    payload: VideoGenerationRequest,
    *,
    asset_type: str,
    store: TaskStore,
    create: bool = True,
) -> tuple[str | None, str | None, str | None]:
    scene_id = (payload.scene_id or "").strip() or None
    generation_id = (payload.generation_id or "").strip() or None
    parent_task_id = (payload.parent_version_id or "").strip() or None
    if not scene_id:
        if generation_id or parent_task_id:
            raise HTTPException(status_code=400, detail="Version lineage requires a scene")
        payload.scene_id = None
        payload.generation_id = None
        payload.parent_version_id = None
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
        store.create_generation(
            generation_id=generation_id,
            scene_id=scene_id,
            asset_type=asset_type,
        )
    payload.scene_id = scene_id
    payload.generation_id = generation_id
    payload.parent_version_id = parent_task_id
    return scene_id, generation_id, parent_task_id


def require_auth(request: Request) -> None:
    app_config: AppConfig = request.app.state.config
    if not app_config.bearer_token:
        return
    authorization = request.headers.get("Authorization")
    expected = f"Bearer {app_config.bearer_token}"
    if authorization != expected:
        raise HTTPException(status_code=401, detail="Unauthorized")


def _resolve_uploaded_files(
    request_payload: VideoGenerationRequest,
    operation: ProviderModelOperationInfo,
    store: TaskStore,
    app_config: AppConfig,
) -> None:
    for field in operation.fields:
        if field.input_type not in {"file", "file_list"}:
            continue

        if field.target != "provider_options":
            continue
        raw_value = request_payload.provider_options.get(field.key)
        if raw_value is None:
            continue

        file_ids = _normalize_file_ids(
            raw_value=raw_value,
            expect_list=field.input_type == "file_list",
            field_key=field.key,
        )
        if not file_ids:
            continue

        resolved_entries: list[dict[str, Any]] = []
        for file_id in file_ids:
            try:
                file_record = store.get_file(file_id)
            except KeyError as error:
                raise HTTPException(
                    status_code=400,
                    detail=f"Unknown uploaded file: {file_id}",
                ) from error

            file_path = app_config.upload_dir / file_record["stored_name"]
            if not file_path.exists():
                raise HTTPException(
                    status_code=400,
                    detail=f"Uploaded file content missing: {file_id}",
                )
            store.touch_file(file_id)
            resolved_entries.append(
                {
                    "file_id": file_record["file_id"],
                    "path": str(file_path),
                    "original_name": file_record["original_name"],
                    "mime_type": file_record["mime_type"],
                    "size_bytes": file_record["size_bytes"],
                }
            )

        request_payload.provider_options[f"__resolved_{field.key}"] = resolved_entries

    _validate_file_dependencies(request_payload.provider_options)


def _apply_orientation_mode_to_resolution(request_payload: VideoGenerationRequest) -> None:
    provider_options = request_payload.provider_options
    if not isinstance(provider_options, dict):
        return
    orientation_mode = _normalize_orientation_mode(provider_options.get("orientation_mode"))
    if orientation_mode is None:
        return
    resolution = _parse_resolution_value(request_payload.resolution)
    if resolution is None:
        return
    width, height = resolution
    desired_orientation = orientation_mode
    if orientation_mode == "auto":
        desired_orientation = _infer_orientation_from_resolved_references(provider_options)
    if desired_orientation is None:
        return
    if desired_orientation == "landscape" and width < height:
        width, height = height, width
    elif desired_orientation == "portrait" and width > height:
        width, height = height, width
    request_payload.resolution = f"{width}x{height}"


def _normalize_orientation_mode(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    if normalized in {"auto", "landscape", "portrait"}:
        return normalized
    return None


def _parse_resolution_value(raw_resolution: str | None) -> tuple[int, int] | None:
    if not isinstance(raw_resolution, str):
        return None
    normalized = raw_resolution.strip().lower()
    if "x" not in normalized:
        return None
    width_part, _, height_part = normalized.partition("x")
    try:
        width = int(width_part.strip())
        height = int(height_part.strip())
    except (TypeError, ValueError):
        return None
    if width <= 0 or height <= 0:
        return None
    return width, height


def _infer_orientation_from_resolved_references(
    provider_options: dict[str, Any],
) -> str | None:
    for key in (
        "__resolved_start_frame_file_id",
        "__resolved_input_reference_file_ids",
        "__resolved_end_frame_file_id",
    ):
        dimensions = _read_first_resolved_image_size(provider_options.get(key))
        if dimensions is None:
            continue
        width, height = dimensions
        if width > height:
            return "landscape"
        if height > width:
            return "portrait"
    return None


def _read_first_resolved_image_size(raw_entries: Any) -> tuple[int, int] | None:
    if Image is None or not isinstance(raw_entries, list):
        return None
    for entry in raw_entries:
        if not isinstance(entry, dict):
            continue
        path_text = entry.get("path")
        if not isinstance(path_text, str) or not path_text.strip():
            continue
        file_path = Path(path_text)
        if not file_path.exists():
            continue
        try:
            with Image.open(file_path) as image:
                width, height = image.size
        except Exception:
            continue
        if width > 0 and height > 0:
            return width, height
    return None


def _normalize_file_ids(raw_value: Any, expect_list: bool, field_key: str) -> list[str]:
    if expect_list:
        if isinstance(raw_value, str) and raw_value.strip():
            return [raw_value.strip()]
        if isinstance(raw_value, list):
            normalized = []
            for item in raw_value:
                if isinstance(item, str) and item.strip():
                    normalized.append(item.strip())
            return normalized
        raise HTTPException(
            status_code=400,
            detail=f"{field_key} must be a list of file ids",
        )

    if isinstance(raw_value, str) and raw_value.strip():
        return [raw_value.strip()]
    raise HTTPException(
        status_code=400,
        detail=f"{field_key} must be a file id",
    )


def _validate_file_dependencies(provider_options: dict[str, Any]) -> None:
    has_start = isinstance(provider_options.get("start_frame_file_id"), str) and bool(
        provider_options.get("start_frame_file_id", "").strip()
    )
    has_end = isinstance(provider_options.get("end_frame_file_id"), str) and bool(
        provider_options.get("end_frame_file_id", "").strip()
    )
    if has_end and not has_start:
        raise HTTPException(
            status_code=400,
            detail="end_frame_file_id requires start_frame_file_id",
        )


def _resolve_upload_mime_type(content_type: str | None, filename: str) -> str:
    normalized = ""
    if isinstance(content_type, str) and content_type.strip():
        normalized = content_type.split(";")[0].strip().lower()
    if normalized in ALLOWED_IMAGE_MIME_TYPES:
        return normalized

    guessed_type, _ = mimetypes.guess_type(filename)
    if isinstance(guessed_type, str):
        guessed_type = guessed_type.lower()
        if guessed_type in ALLOWED_IMAGE_MIME_TYPES:
            return guessed_type

    raise HTTPException(
        status_code=400,
        detail="Unsupported file type; only jpg/png/webp are allowed",
    )


def _extract_result_image_urls(result: dict[str, Any]) -> list[str]:
    urls: list[str] = []
    direct = result.get("image_urls")
    if isinstance(direct, list):
        urls.extend(
            item.strip() for item in direct if isinstance(item, str) and item.strip()
        )
    images = result.get("images")
    if isinstance(images, list):
        for item in images:
            if not isinstance(item, dict):
                continue
            url = item.get("url")
            if isinstance(url, str) and url.strip():
                urls.append(url.strip())
    if not urls:
        for key in ("url", "download_url"):
            value = result.get(key)
            if isinstance(value, str) and value.strip():
                urls.append(value.strip())
    return list(dict.fromkeys(urls))


def _image_outputs(result: dict[str, Any], task_id: str) -> list[dict[str, Any]]:
    """Map original output indices; legacy archives use their numbered filenames."""
    stored = result.get("image_outputs")
    if isinstance(stored, list):
        return [item for item in stored if isinstance(item, dict) and isinstance(item.get("index"), int)]

    outputs = {i: {"index": i, "url": url, "local_url": None}
               for i, url in enumerate(_extract_result_image_urls(result))}
    local_urls = result.get("local_image_urls")
    if not isinstance(local_urls, list):
        return list(outputs.values())
    numbered: list[tuple[int, str]] = []
    prefix = f"/v1/assets/{task_id}/"
    for url in local_urls:
        if not isinstance(url, str) or not url.startswith(prefix):
            continue
        filename = url.removeprefix(prefix).split("?", 1)[0]
        match = re.fullmatch(r"image_(\d+)\.(?:png|jpe?g|webp|gif)", filename, re.IGNORECASE)
        if match:
            numbered.append((int(match.group(1)), url))
    # The worker has always used one-based filenames; accept older zero-based
    # archives when their first filename explicitly establishes that scheme.
    offset = 0 if any(index == 0 for index, _ in numbered) else 1
    for number, url in numbered:
        index = number - offset
        if index < 0:
            continue
        outputs.setdefault(index, {"index": index, "url": None, "local_url": None})["local_url"] = url
    return [outputs[index] for index in sorted(outputs)]


def _has_image_output(task: dict[str, Any], image_index: int, config: AppConfig) -> bool:
    result = task.get("result") or {}
    output = next((item for item in _image_outputs(result, task["task_id"]) if item["index"] == image_index), None)
    if output:
        url = output.get("local_url")
        prefix = f"/v1/assets/{task['task_id']}/"
        if isinstance(url, str) and url.startswith(prefix):
            filename = url.removeprefix(prefix).split("?", 1)[0]
            if (Path(filename).name == filename
                    and mimetypes.guess_type(filename)[0] in ALLOWED_IMAGE_MIME_TYPES
                    and (config.output_dir / "assets" / task["task_id"] / filename).is_file()):
                return True
    return bool(output and output.get("url"))


def _delete_archived_assets(output_dir: Path, task_id: str) -> None:
    target = output_dir / "assets" / task_id
    try:
        shutil.rmtree(target)
    except FileNotFoundError:
        return
    except OSError:
        # Best-effort cleanup; task deletion should still succeed.
        return


async def _recover_unfinished_tasks_after_restart(app: FastAPI) -> None:
    store: TaskStore = app.state.store
    worker: TaskWorker = app.state.worker
    active_tasks = store.list_active_tasks()
    if not active_tasks:
        return

    requeued_count = 0
    resumed_count = 0
    interrupted_count = 0
    for task in active_tasks:
        task_id = task["task_id"]
        status = task.get("status")
        unavailable = generation_unavailable_reason(app.state.provider_configs, task["provider"], task["model"])
        if unavailable:
            store.set_error(task_id, "generation_unavailable", unavailable, {"reason": "gateway_restart"})
            interrupted_count += 1
            continue
        if status == "queued":
            await worker.submit(task_id)
            requeued_count += 1
            continue
        if status == "running":
            provider_job_id = task.get("provider_job_id")
            provider_query_endpoint = task.get("provider_query_endpoint")
            if (
                isinstance(provider_job_id, str)
                and provider_job_id.strip()
                and isinstance(provider_query_endpoint, str)
                and provider_query_endpoint.strip()
            ):
                store.set_status(task_id, "queued")
                store.set_provider_progress(
                    task_id,
                    provider_status="resuming",
                )
                await worker.submit(task_id)
                resumed_count += 1
                continue
            store.set_error(
                task_id=task_id,
                code="worker_interrupted",
                message="Gateway restarted while task was running. Retry the task to continue.",
                raw_error={"reason": "gateway_restart"},
            )
            interrupted_count += 1

    if requeued_count or resumed_count or interrupted_count:
        LOGGER.warning(
            "Recovered unfinished tasks after restart: requeued=%s resumed=%s interrupted=%s",
            requeued_count,
            resumed_count,
            interrupted_count,
        )


def _to_task_response(
    task: dict[str, Any],
    *,
    queue_map: dict[str, int] | None = None,
) -> VideoTaskResponse:
    queue_position = None
    if queue_map is not None:
        queue_position = queue_map.get(task["task_id"])
    return VideoTaskResponse(
        task_id=task["task_id"],
        status=task["status"],
        asset_type=task.get("asset_type", "video"),
        provider=task["provider"],
        model=task["model"],
        scene_id=task.get("scene_id"),
        scene_title=task.get("scene_title"),
        generation_id=task.get("generation_id"),
        parent_version_id=task.get("parent_task_id"),
        version_number=task.get("version_number"),
        queue_position=queue_position,
        created_at=_as_datetime(task["created_at"]),
        updated_at=_as_datetime(task["updated_at"]),
    )


def _to_task_detail(
    task: dict[str, Any],
    *,
    queue_map: dict[str, int] | None = None,
    view: Literal["full", "summary"] = TASK_LIST_VIEW_FULL,
) -> VideoTaskDetail:
    request_payload = task.get("request") or {}
    provider_options = request_payload.get("provider_options")
    safe_provider_options: dict[str, Any] = {}
    if isinstance(provider_options, dict):
        for key, value in provider_options.items():
            if key.startswith("__"):
                continue
            try:
                validate_provider_options({key: value})
            except CredentialBoundaryError:
                continue
            safe_provider_options[key] = value
    legacy = _has_unsafe_legacy_options(task)
    cost_source = task.get("cost_source") or "unknown"
    if cost_source not in {"provider_api", "local_config", "unknown"}:
        cost_source = "unknown"
    queue_position = None
    if queue_map is not None:
        queue_position = queue_map.get(task["task_id"])
    result_payload = task["result"]
    error_payload = task["error"]
    if task.get("asset_type") == "image" and isinstance(result_payload, dict):
        outputs = _image_outputs(result_payload, task["task_id"])
        if outputs or "image_outputs" in result_payload:
            result_payload = {**result_payload, "image_outputs": outputs}
    if view == TASK_LIST_VIEW_SUMMARY or legacy:
        result_payload = _summarize_task_result_payload(result_payload)
        error_payload = _summarize_task_error_payload(error_payload)
        if legacy and error_payload:
            error_payload = {"code": "legacy_task_error", "message": "Historical task failed"}

    return VideoTaskDetail(
        task_id=task["task_id"],
        status=task["status"],
        asset_type=task.get("asset_type", "video"),
        provider=task["provider"],
        model=task["model"],
        scene_id=task.get("scene_id"),
        scene_title=task.get("scene_title"),
        generation_id=task.get("generation_id"),
        parent_version_id=task.get("parent_task_id"),
        version_number=task.get("version_number"),
        operation=task.get("operation") or request_payload.get("operation"),
        image_context=request_payload.get("image_context"),
        credential_ref=request_payload.get("credential_ref"),
        routing=provider_options.get("__routing") if isinstance(provider_options, dict) and not legacy else None,
        provider_job_id=task.get("provider_job_id"),
        provider_status=task.get("provider_status"),
        provider_query_endpoint=None,
        prompt=task["prompt"],
        negative_prompt=request_payload.get("negative_prompt"),
        duration_sec=request_payload.get("duration_sec"),
        resolution=request_payload.get("resolution"),
        fps=request_payload.get("fps"),
        seed=request_payload.get("seed"),
        provider_options=safe_provider_options,
        subject_bindings=request_payload.get("subject_bindings") or [],
        queue_position=queue_position,
        estimated_cost=task.get("estimated_cost"),
        actual_cost=task.get("actual_cost"),
        currency=task.get("currency"),
        cost_source=cost_source,  # type: ignore[arg-type]
        result=result_payload,
        error=error_payload,
        created_at=_as_datetime(task["created_at"]),
        updated_at=_as_datetime(task["updated_at"]),
    )


def _summarize_task_result_payload(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    summarized: dict[str, Any] = {}
    for key in TASK_SUMMARY_RESULT_KEYS:
        value = payload.get(key)
        if value is not None:
            summarized[key] = value

    images = payload.get("images")
    if isinstance(images, list):
        lightweight_images: list[dict[str, Any]] = []
        for item in images:
            if not isinstance(item, dict):
                continue
            entry: dict[str, Any] = {}
            for nested_key in ("url", "download_url"):
                nested_value = item.get(nested_key)
                if isinstance(nested_value, str) and nested_value.strip():
                    entry[nested_key] = nested_value.strip()
            if entry:
                lightweight_images.append(entry)
        if lightweight_images:
            summarized["images"] = lightweight_images
    return summarized or None


def _has_unsafe_legacy_options(task: dict[str, Any]) -> bool:
    request = task.get("request") or {}
    options = request.get("provider_options") or {}
    try:
        validate_provider_options({key: value for key, value in options.items() if not key.startswith("__")})
        routing = options.get("__routing")
        if isinstance(routing, dict) and isinstance(routing.get("intent"), dict):
            validate_provider_options(routing["intent"].get("provider_options") or {})
    except (CredentialBoundaryError, AttributeError, TypeError):
        return True
    return False


def _summarize_task_error_payload(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    summarized: dict[str, Any] = {}
    for key in ("code", "message"):
        value = payload.get(key)
        if value is not None:
            summarized[key] = value
    return summarized or None


def _as_datetime(value: datetime | str) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(value)


def _clean_string_list(values: list[str]) -> list[str]:
    return list(dict.fromkeys(value.strip() for value in values if value.strip()))


def _parse_bool_env(raw_value: str) -> bool:
    normalized = raw_value.strip().lower()
    return normalized in {"1", "true", "yes", "on"}


def _parse_positive_float_env(raw_value: str | None, *, fallback: float) -> float:
    if not isinstance(raw_value, str) or not raw_value.strip():
        return fallback
    try:
        parsed = float(raw_value)
    except ValueError:
        return fallback
    if parsed <= 0:
        return fallback
    return parsed


def _log_inflight_requests_snapshot(app: FastAPI, *, context: str, limit: int = 20) -> None:
    inflight: dict[int, dict[str, Any]] = app.state.inflight_requests
    if not inflight:
        LOGGER.warning("No inflight requests during %s", context)
        return
    now = asyncio.get_running_loop().time()
    LOGGER.warning(
        "Inflight requests during %s: %s",
        context,
        len(inflight),
    )
    for request_id, entry in list(inflight.items())[:limit]:
        age_sec = max(0.0, now - float(entry.get("started_at", now)))
        path = entry.get("path", "")
        LOGGER.warning(
            "inflight seq=%s method=%s path=%s age_sec=%.3f client=%s",
            request_id,
            entry.get("method", "?"),
            path,
            age_sec,
            entry.get("client", "unknown"),
        )


def _log_pending_asyncio_tasks(*, context: str, limit: int = 20) -> None:
    loop = asyncio.get_running_loop()
    current = asyncio.current_task(loop=loop)
    pending = [task for task in asyncio.all_tasks(loop) if task is not current and not task.done()]
    LOGGER.warning("Pending asyncio tasks during %s: %s", context, len(pending))
    for index, task in enumerate(pending[:limit], start=1):
        coro_name = getattr(task.get_coro(), "__qualname__", repr(task.get_coro()))
        stack = task.get_stack(limit=1)
        location = "unknown"
        if stack:
            frame = stack[-1]
            location = f"{frame.f_code.co_filename}:{frame.f_lineno}"
        LOGGER.warning(
            "pending_task[%s] coro=%s location=%s cancelled=%s",
            index,
            coro_name,
            location,
            task.cancelled(),
        )


def _should_suppress_asyncio_connection_reset(context: dict[str, Any]) -> bool:
    if os.name != "nt":
        return False

    exception = context.get("exception")
    if not isinstance(exception, ConnectionResetError):
        return False
    if getattr(exception, "winerror", None) != 10054:
        return False

    message = str(context.get("message") or "")
    handle = context.get("handle")
    handle_text = "" if handle is None else repr(handle)
    combined = f"{message} {handle_text}"
    return "_ProactorBasePipeTransport._call_connection_lost" in combined


def _install_asyncio_exception_handler() -> None:
    loop = asyncio.get_running_loop()
    if getattr(loop, "_scenewords_exception_handler_installed", False):
        return

    previous_handler = loop.get_exception_handler()

    def _handler(current_loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
        if _should_suppress_asyncio_connection_reset(context):
            ASYNCIO_LOGGER.debug("Suppressed noisy Windows connection reset: %s", context)
            return

        if previous_handler is not None:
            previous_handler(current_loop, context)
            return
        current_loop.default_exception_handler(context)

    loop.set_exception_handler(_handler)
    setattr(loop, "_scenewords_exception_handler_installed", True)


app = create_app()


def _serve_frontend_root_asset(filename: str) -> FileResponse:
    asset_path = STATIC_DIR / filename
    if not asset_path.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Frontend asset not found: {filename}",
        )
    media_type, _ = mimetypes.guess_type(str(asset_path))
    return FileResponse(
        str(asset_path),
        media_type=media_type or "application/octet-stream",
        filename=filename,
    )
