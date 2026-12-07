from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import mimetypes
from collections.abc import Mapping
from pathlib import Path
import shutil
from typing import Any
from urllib.parse import urlparse

from PIL import Image

from app.config import ProviderConfig
from app.credentials import (
    CredentialBoundaryError, checkpoint_matches_provider, configured_secrets, credential_ref,
    provider_query_url, redact_credentials, reject_configured_secrets, resolve_credential, validate_provider_options,
)
from app.db import TaskStore
from app.providers import PROVIDER_TYPE_REGISTRY
from app.providers.base import Provider, ProviderError, string_or_none
from app.schemas import VideoGenerationRequest
from app.thumbnails import generate_thumbnail_sync

ARCHIVE_LOGGER = logging.getLogger("uvicorn.error")

_CONTENT_TYPE_EXT = {
    "image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif",
    "video/mp4": ".mp4", "video/webm": ".webm", "video/quicktime": ".mov", "video/mpeg": ".mpeg",
}


def generation_unavailable_reason(
    provider_configs: dict[str, ProviderConfig], provider_id: str, model: str,
) -> str | None:
    config = provider_configs.get(provider_id)
    if not config or not config.enabled or config.provider_type not in PROVIDER_TYPE_REGISTRY:
        return f"Provider unavailable: {provider_id} (removed, unconfigured or disabled)"
    if not any(item.name == model for item in config.models):
        return f"Model unavailable: {model} for provider {provider_id} (removed or unconfigured)"
    return None


class TaskWorker:
    def __init__(
        self,
        store: TaskStore,
        provider_configs: dict[str, ProviderConfig],
        providers: Mapping[str, Provider],
        worker_count: int = 1,
        gateway_bearer_token: str | None = None,
    ) -> None:
        self.store = store
        self.provider_configs = provider_configs
        self.providers = providers
        self.queue: asyncio.Queue[str] = asyncio.Queue()
        self.worker_count = worker_count
        self.gateway_bearer_token = gateway_bearer_token
        self._tasks: list[asyncio.Task[None]] = []
        self._running_jobs: dict[str, asyncio.Task[None]] = {}
        self._canceled_task_ids: set[str] = set()
        self._stopping = False

    async def start(self) -> None:
        self._stopping = False
        self._tasks = [asyncio.create_task(self._run_loop()) for _ in range(self.worker_count)]

    async def stop(self) -> None:
        self._stopping = True
        for job in list(self._running_jobs.values()):
            if not job.done():
                job.cancel()
        for _ in self._tasks:
            await self.queue.put("")
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    async def submit(self, task_id: str) -> None:
        await self.queue.put(task_id)

    def cancel(self, task_id: str) -> None:
        try:
            task = self.store.get_task(task_id)
        except KeyError:
            return
        if task["status"] not in {"queued", "running"}:
            return
        self._canceled_task_ids.add(task_id)
        running = self._running_jobs.get(task_id)
        if running and not running.done():
            running.cancel()

    async def _run_loop(self) -> None:
        while not self._stopping:
            task_id = await self.queue.get()
            if not task_id:
                self.queue.task_done()
                continue
            if task_id in self._canceled_task_ids:
                self._canceled_task_ids.discard(task_id)
                self.queue.task_done()
                continue
            try:
                job = asyncio.create_task(self._process_task(task_id))
                self._running_jobs[task_id] = job
                try:
                    await job
                except asyncio.CancelledError:
                    pass
                except Exception:
                    ARCHIVE_LOGGER.error("worker_preparation_failed task_id=%s", task_id)
                    try:
                        self.store.set_error(task_id=task_id, code="internal_error", message="Unexpected worker error", raw_error=None)
                    except Exception:
                        ARCHIVE_LOGGER.error("worker_failure_persistence_failed task_id=%s", task_id)
            finally:
                self._running_jobs.pop(task_id, None)
                self._canceled_task_ids.discard(task_id)
                self.queue.task_done()

    async def _process_task(self, task_id: str) -> None:
        if task_id in self._canceled_task_ids:
            return
        try:
            task = self.store.get_task(task_id)
        except KeyError:
            return

        provider_id = task["provider"]
        provider_config = self.provider_configs.get(provider_id)
        if unavailable := generation_unavailable_reason(self.provider_configs, provider_id, task["model"]):
            self.store.set_error(task_id=task_id, code="generation_unavailable", message=unavailable, raw_error={"provider": provider_id})
            return
        assert provider_config is not None
        provider = self.providers.get(provider_id)
        if not provider:
            self.store.set_error(task_id=task_id, code="provider_not_initialized", message=f"Provider {provider_id} not initialized", raw_error={"provider_type": provider_config.provider_type})
            return

        self.store.set_status(task_id=task_id, status="running")
        request = VideoGenerationRequest.model_validate(task["request"])
        resume_job_id = string_or_none(task.get("provider_job_id"))
        resume_endpoint = string_or_none(task.get("provider_query_endpoint"))
        accepted = False
        snapshot_validated = False

        def redact_known(value: Any) -> Any:
            return redact_credentials(
                value, configured_secrets(list(self.provider_configs.values()), self.gateway_bearer_token)
            )

        def _report_provider_progress(payload: dict[str, Any]) -> None:
            nonlocal accepted
            job_id = string_or_none(payload.get("provider_job_id"))
            endpoint = string_or_none(payload.get("provider_query_endpoint"))
            accepted = accepted or bool(job_id)
            if (endpoint and (not checkpoint_matches_provider(endpoint, provider_config) or redact_known(endpoint) != endpoint)) or (job_id and redact_known(job_id) != job_id):
                try:
                    self.store.set_provider_progress(task_id, clear_checkpoint=True)
                except Exception:
                    ARCHIVE_LOGGER.error("unsafe_checkpoint_clear_failed task_id=%s", task_id)
                raise CredentialBoundaryError("Provider returned an unsafe checkpoint")
            self.store.set_provider_progress(
                task_id=task_id,
                provider_job_id=job_id,
                provider_status=redact_known(string_or_none(payload.get("provider_status"))),
                provider_query_endpoint=endpoint,
            )

        request.provider_options["__provider_progress_reporter"] = _report_provider_progress
        if resume_job_id:
            request.provider_options["__resume_provider_job_id"] = resume_job_id
        if resume_endpoint:
            request.provider_options["__resume_provider_query_endpoint"] = resume_endpoint
        route = request.provider_options.get("__routing")

        def persist_route() -> None:
            snapshot = request.model_copy(deep=False)
            snapshot.provider_options = {k: v for k, v in request.provider_options.items() if k not in {"__provider_progress_reporter", "__credential"}}
            self.store.update_execution(task_id, snapshot.model_dump(mode="json"), task["estimated_cost"])

        try:
            validate_provider_options({k: v for k, v in request.provider_options.items() if not k.startswith("__")})
            reject_configured_secrets(task["request"], list(self.provider_configs.values()), self.gateway_bearer_token)
            if route and isinstance(route.get("intent"), dict):
                intent_options = route["intent"].get("provider_options") or {}
                validate_provider_options(intent_options)
                reject_configured_secrets(intent_options, list(self.provider_configs.values()))
            if resume_endpoint and (not checkpoint_matches_provider(resume_endpoint, provider_config) or redact_known(resume_endpoint) != resume_endpoint or redact_known(resume_job_id) != resume_job_id):
                raise CredentialBoundaryError("Saved provider checkpoint is not authorized")
            snapshot_validated = True
            if request.credential_ref is None and "credential_ref" not in task["request"]:
                request.credential_ref = credential_ref(provider_config)

            while True:
                if route:
                    if not resume_job_id:
                        index = len(route["attempts"])
                        if index >= len(route["plan"]) or sum(a["cost"] for a in route["attempts"]) + route["plan"][index]["cost"] > route["budget"] + 1e-9:
                            route["stop_reason"] = "attempt_or_budget_limit"
                            persist_route()
                            raise ProviderError("routing_limit", "Routing attempt or budget limit reached")
                        choice = route["plan"][index]
                        if unavail := generation_unavailable_reason(self.provider_configs, choice["provider"], choice["model"]):
                            raise ProviderError("generation_unavailable", unavail)
                        prev_provider = request.provider
                        request.provider, request.model = choice["provider"], choice["model"]
                        provider_config = self.provider_configs[request.provider]
                        provider = self.providers[request.provider]
                        if request.provider != prev_provider:
                            request.credential_ref = credential_ref(provider_config)
                        task["estimated_cost"] = choice["cost"]
                        route["attempts"].append({**choice, "status": "submitting"})
                    persist_route()
                try:
                    is_async_tuzi = provider_config.provider_type in {"tuzi_sora", "tuzi_veo"} or (
                        provider_config.provider_type == "tuzi_image"
                        and (request.operation in {"generate_async", "async_generate"} or (request.operation in {None, "generate"} and request.model.lower().endswith("-async")))
                    )
                    if is_async_tuzi:
                        query = provider_query_url(provider_config)
                        if not query or redact_known(query) != query:
                            raise CredentialBoundaryError("Provider query configuration is unavailable")
                    request.provider_options["__credential"] = resolve_credential(provider_config, request.credential_ref)
                    result = await provider.generate(provider_config=provider_config, request=request)
                    if route:
                        route["attempts"][-1]["status"] = "succeeded"
                        route["stop_reason"] = "succeeded"
                        persist_route()
                    break
                except ProviderError as error:
                    if route:
                        route["attempts"][-1].update(status="failed", code=redact_known(error.code))
                        checkpoint = self.store.get_task(task_id).get("provider_job_id")
                        safe = error.safe_to_fallback and not checkpoint and not accepted and request.seed is None
                        route["stop_reason"] = "rejected_before_acceptance" if safe else "unsafe_to_resubmit"
                        persist_route()
                        if safe and len(route["attempts"]) < len(route["plan"]):
                            continue
                    raise

            result = redact_known(result)
            result = await _archive_result_assets(task_id=task_id, asset_type=task.get("asset_type", "video"), result=result, provider=provider)
            actual_cost, cost_source = _extract_settled_cost(task, result)
            self.store.set_result(task_id=task_id, result=result, actual_cost=actual_cost, cost_source=cost_source)
        except CredentialBoundaryError:
            if snapshot_validated and route and route.get("attempts"):
                route["stop_reason"] = "unsafe_to_resubmit"
                route["attempts"][-1].update(status="failed", code="credential_unavailable")
                persist_route()
            self.store.set_error(task_id, "credential_unavailable", "Provider credential or legacy options are unavailable; create a new task", None)
        except ProviderError as error:
            self.store.set_error(
                task_id=task_id,
                code=redact_known(error.code),
                message="Upstream generation failed; see routing diagnostics" if route else redact_known(error.message),
                raw_error={"code": redact_known(error.code)} if route else redact_known(error.raw_error),
            )
        except asyncio.CancelledError:
            pass
        except Exception as error:
            if route:
                route["stop_reason"] = "unsafe_to_resubmit"
                if route["attempts"]:
                    route["attempts"][-1].update(status="failed", code="internal_error")
                persist_route()
            self.store.set_error(task_id=task_id, code="internal_error", message="Unexpected worker error", raw_error={"code": "internal_error"} if route else redact_known(str(error)))


def build_provider_clients(
    provider_configs: dict[str, ProviderConfig], providers_by_type: dict[str, Provider]
) -> dict[str, Provider]:
    return {
        pid: client
        for pid, cfg in provider_configs.items()
        if (client := providers_by_type.get(cfg.provider_type))
    }


def _extract_actual_cost(result: dict[str, object]) -> float | None:
    for candidate in (
        result.get("cost"),
        result.get("usage", {}).get("total_cost") if isinstance(result.get("usage"), dict) else None,
        result.get("billing", {}).get("amount") if isinstance(result.get("billing"), dict) else None,
    ):
        if isinstance(candidate, (int, float)):
            return float(candidate)
    return None


def _extract_settled_cost(task: dict[str, Any], result: dict[str, object]) -> tuple[float | None, str | None]:
    if (provider_cost := _extract_actual_cost(result)) is not None:
        return provider_cost, "provider_api"
    if isinstance(estimated := task.get("estimated_cost"), (int, float)):
        src = task.get("cost_source")
        return float(estimated), str(src) if src in {"provider_api", "local_config", "unknown"} else "unknown"
    return None, None


async def _archive_result_assets(*, task_id: str, asset_type: Any, result: dict[str, Any], provider: Provider) -> dict[str, Any]:
    if not isinstance(result, dict):
        return result
    archived = dict(result)
    if str(asset_type or "video").lower() == "image":
        local_image_urls: list[str] = []
        image_outputs: list[dict[str, Any]] = []
        remote_urls = _extract_image_urls(archived)
        images = archived.get("images")
        ordered = [
            item for item in images
            if isinstance(item, dict) and (string_or_none(item.get("url")) or string_or_none(item.get("b64_json")))
        ] if isinstance(images, list) else []
        ordered_urls = {url for item in ordered if (url := string_or_none(item.get("url")))}
        sources = ordered if ordered and set(remote_urls) == ordered_urls else (
            [{"url": url} for url in remote_urls] + [{"b64_json": data} for data in _extract_base64_images(archived)]
        )
        image_thumbnails: dict[str, str] = {}
        image_dimensions: dict[str, dict[str, int]] = {}
        output_format = str(archived.get("output_format") or "png").lower()
        for index, source in enumerate(sources):
            if source_url := string_or_none(source.get("url")):
                local_url = await _download_media_to_local(task_id=task_id, source_url=source_url, provider=provider, kind="image", index=index)
            else:
                source_url = None
                local_url = _archive_base64_image(task_id=task_id, encoded=source["b64_json"].strip(), output_format=output_format, output_dir=provider.app_config.output_dir, index=index)
            image_outputs.append({"index": index, "url": source_url, "local_url": local_url})
            if local_url:
                local_image_urls.append(local_url)
                archive_path = provider.app_config.output_dir / "assets" / task_id / local_url.rsplit("/", 1)[-1]
                thumb_path = archive_path.parent / f"thumb_{index + 1}.webp"
                if (dims := await asyncio.to_thread(generate_thumbnail_sync, archive_path, thumb_path, 512)) is not None:
                    image_thumbnails[str(index)] = f"/v1/assets/{task_id}/{thumb_path.name}"
                    image_dimensions[str(index)] = {"width": dims[0], "height": dims[1]}
        archived["image_outputs"] = image_outputs
        if local_image_urls:
            archived["local_image_urls"] = local_image_urls
        if image_thumbnails:
            archived["image_thumbnails"] = image_thumbnails
        if image_dimensions:
            archived["image_dimensions"] = image_dimensions
        _annotate_image_resolution(task_id=task_id, result=archived, output_dir=provider.app_config.output_dir)
        _strip_archived_base64(archived)
        return archived

    source_video_url = next((url for k in ("video_url", "url", "download_url") if (url := string_or_none(archived.get(k)))), None)
    if source_video_url and (local_video_url := await _download_media_to_local(task_id=task_id, source_url=source_video_url, provider=provider, kind="video", index=0)):
        archived["local_video_url"] = local_video_url
        local_video_path = provider.app_config.output_dir / "assets" / task_id / local_video_url.rsplit("/", 1)[-1]
        if (poster_path := await _create_local_video_poster(local_video_path)) is not None:
            archived["local_poster_url"] = f"/v1/assets/{task_id}/{poster_path.name}"
    return archived


def _annotate_image_resolution(*, task_id: str, result: dict[str, Any], output_dir: Path) -> None:
    if (requested := _parse_image_size(result.get("requested_size"))) is None:
        return
    dims = result.get("image_dimensions")
    first_dim = dims.get("0") if isinstance(dims, dict) else None
    cached_size = (
        (first_dim["width"], first_dim["height"])
        if isinstance(first_dim, dict) and isinstance(first_dim.get("width"), int) and isinstance(first_dim.get("height"), int)
        else None
    )
    actual = cached_size or _read_first_archived_image_size(task_id, result.get("local_image_urls"), output_dir) or _find_reported_image_size(result.get("raw_response"))
    result["resolution_validation"] = {
        "requested": f"{requested[0]}x{requested[1]}",
        "actual": f"{actual[0]}x{actual[1]}" if actual else None,
        "matches": actual == requested if actual else None,
    }


def _parse_image_size(value: Any) -> tuple[int, int] | None:
    if not isinstance(value, str) or "x" not in value.lower():
        return None
    left, _, right = value.strip().lower().partition("x")
    try:
        w, h = int(left.strip()), int(right.strip())
    except ValueError:
        return None
    return (w, h) if w > 0 and h > 0 else None


def _read_first_archived_image_size(task_id: str, local_urls: Any, output_dir: Path) -> tuple[int, int] | None:
    if not isinstance(local_urls, list):
        return None
    archive_dir = output_dir / "assets" / task_id
    for local_url in local_urls:
        if not (text := string_or_none(local_url)):
            continue
        try:
            with Image.open(archive_dir / text.rsplit("/", 1)[-1]) as img:
                if img.size[0] > 0 and img.size[1] > 0:
                    return img.size
        except (OSError, ValueError):
            continue
    return None


def _find_reported_image_size(value: Any) -> tuple[int, int] | None:
    if isinstance(value, dict):
        w, h = value.get("width"), value.get("height")
        if isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0:
            return w, h
        for nested in value.values():
            if found := _find_reported_image_size(nested):
                return found
    elif isinstance(value, list):
        for nested in value:
            if found := _find_reported_image_size(nested):
                return found
    return None


def _write_archived_bytes(output_dir: Path, task_id: str, filename: str, content: bytes) -> str | None:
    archive_dir = output_dir / "assets" / task_id
    try:
        archive_dir.mkdir(parents=True, exist_ok=True)
        (archive_dir / filename).write_bytes(content)
    except OSError:
        return None
    return f"/v1/assets/{task_id}/{filename}"


async def _download_media_to_local(*, task_id: str, source_url: str, provider: Provider, kind: str, index: int) -> str | None:
    parsed = urlparse(source_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    try:
        response = await provider.http_client.get(source_url, timeout=90.0, follow_redirects=True)
    except Exception:
        return None
    if response.status_code >= 400 or not response.content:
        return None
    ext = _resolve_media_extension(source_url=source_url, content_type=response.headers.get("content-type"), kind=kind)
    return _write_archived_bytes(provider.app_config.output_dir, task_id, f"{kind}_{index + 1}{ext}", response.content)


async def _create_local_video_poster(video_path: Path) -> Path | None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not video_path.exists() or not video_path.is_file():
        return None
    poster_path = video_path.with_name("poster_1.jpg")
    try:
        proc = await asyncio.create_subprocess_exec(
            ffmpeg, "-y", "-ss", "0.5", "-i", str(video_path), "-frames:v", "1", "-q:v", "2", str(poster_path),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        rc = await proc.wait()
    except Exception:
        return None
    return poster_path if rc == 0 and poster_path.exists() and poster_path.is_file() else None


def _resolve_media_extension(*, source_url: str, content_type: str | None, kind: str) -> str:
    if isinstance(content_type, str) and content_type.strip():
        if mapped := _CONTENT_TYPE_EXT.get(content_type.split(";")[0].strip().lower()):
            return mapped
    suffix = Path(urlparse(source_url).path).suffix.lower()
    if suffix in {* _CONTENT_TYPE_EXT.values(), ".jpeg"}:
        return suffix
    guessed, _ = mimetypes.guess_type(source_url)
    if guessed and (mapped := _CONTENT_TYPE_EXT.get(guessed.lower())):
        return mapped
    return ".mp4" if kind == "video" else ".jpg"


def _extract_image_urls(result: dict[str, Any], fallback_keys: tuple[str, ...] = ("url", "download_url", "video_url")) -> list[str]:
    urls: list[str] = []
    if isinstance(direct := result.get("image_urls"), list):
        urls.extend(text for item in direct if (text := string_or_none(item)))
    if isinstance(images := result.get("images"), list):
        urls.extend(text for item in images if isinstance(item, dict) and (text := string_or_none(item.get("url"))))
    if not urls:
        urls.extend(text for key in fallback_keys if (text := string_or_none(result.get(key))))
    return list(dict.fromkeys(urls))


def _extract_base64_images(result: dict[str, Any]) -> list[str]:
    images = result.get("images")
    return [text for item in images if isinstance(item, dict) and (text := string_or_none(item.get("b64_json")))] if isinstance(images, list) else []


def _strip_b64_json(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_b64_json(v) for k, v in value.items() if k != "b64_json"}
    if isinstance(value, list):
        return [_strip_b64_json(item) for item in value]
    return value


def _strip_archived_base64(archived: dict[str, Any]) -> None:
    if isinstance(archived.get("images"), list):
        cleaned_images = [
            cleaned
            for item in archived["images"]
            for cleaned in (_strip_b64_json(item),)
            if not isinstance(cleaned, dict) or cleaned
        ]
        if cleaned_images:
            archived["images"] = cleaned_images
        else:
            archived.pop("images", None)
    if "raw_response" in archived:
        archived["raw_response"] = _strip_b64_json(archived["raw_response"])


def _archive_base64_image(*, task_id: str, encoded: str, output_format: str, output_dir: Path, index: int) -> str | None:
    try:
        content = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        return None
    if not content:
        return None
    ext = {"png": ".png", "jpeg": ".jpg", "webp": ".webp"}.get(output_format, ".png")
    return _write_archived_bytes(output_dir, task_id, f"image_{index + 1}{ext}", content)
