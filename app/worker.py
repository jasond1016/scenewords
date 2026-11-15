from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import mimetypes
from collections.abc import Mapping
from pathlib import Path
import shutil
from time import perf_counter
from typing import Any
from urllib.parse import urlparse

from PIL import Image

from app.config import ProviderConfig
from app.credentials import (
    CredentialBoundaryError, checkpoint_matches_provider, configured_secrets, credential_ref,
    provider_query_url, redact_credential, reject_configured_secrets, resolve_credential, validate_provider_options,
)
from app.db import TaskStore
from app.providers import PROVIDER_TYPE_REGISTRY
from app.providers.base import Provider, ProviderError
from app.schemas import VideoGenerationRequest


ARCHIVE_LOGGER = logging.getLogger("uvicorn.error")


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
        self._tasks = [
            asyncio.create_task(self._run_loop(worker_id=index))
            for index in range(self.worker_count)
        ]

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

    async def _run_loop(self, worker_id: int) -> None:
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
                    # Task cancellation is intentional (user-triggered delete/cancel).
                    pass
                except Exception:
                    # Preparation can fail before the provider error boundary. A bad
                    # persisted request must not permanently consume a worker slot.
                    ARCHIVE_LOGGER.error("worker_preparation_failed task_id=%s", task_id)
                    try:
                        self.store.set_error(task_id=task_id, code="internal_error",
                                             message="Unexpected worker error", raw_error=None)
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
        unavailable = generation_unavailable_reason(self.provider_configs, provider_id, task["model"])
        if unavailable:
            self.store.set_error(
                task_id=task_id,
                code="generation_unavailable",
                message=unavailable,
                raw_error={"provider": provider_id},
            )
            return

        provider = self.providers.get(provider_id)
        if not provider:
            self.store.set_error(
                task_id=task_id,
                code="provider_not_initialized",
                message=f"Provider {provider_id} not initialized",
                raw_error={"provider_type": provider_config.provider_type},
            )
            return

        self.store.set_status(task_id=task_id, status="running")
        request = VideoGenerationRequest.model_validate(task["request"])
        resume_provider_job_id = task.get("provider_job_id")
        resume_provider_query_endpoint = task.get("provider_query_endpoint")
        secret: str | None = None
        accepted = False
        snapshot_validated = False

        def redact_known(value: Any) -> Any:
            for item in configured_secrets(list(self.provider_configs.values()), self.gateway_bearer_token):
                value = redact_credential(value, item)
            return value

        def _report_provider_progress(payload: dict[str, Any]) -> None:
            nonlocal accepted
            job_id = _as_optional_text(payload.get("provider_job_id"))
            endpoint = _as_optional_text(payload.get("provider_query_endpoint"))
            accepted = accepted or bool(job_id)
            if ((endpoint and (not checkpoint_matches_provider(endpoint, provider_config)
                               or redact_known(endpoint) != endpoint))
                    or (job_id and redact_known(job_id) != job_id)):
                # Never resume an older job after receiving an unsafe new checkpoint.
                try:
                    self.store.set_provider_progress(task_id, clear_checkpoint=True)
                except Exception:
                    ARCHIVE_LOGGER.error("unsafe_checkpoint_clear_failed task_id=%s", task_id)
                raise CredentialBoundaryError("Provider returned an unsafe checkpoint")
            self.store.set_provider_progress(
                task_id=task_id,
                provider_job_id=job_id,
                provider_status=redact_known(_as_optional_text(payload.get("provider_status"))),
                provider_query_endpoint=endpoint,
            )

        request.provider_options["__provider_progress_reporter"] = _report_provider_progress
        if isinstance(resume_provider_job_id, str) and resume_provider_job_id.strip():
            request.provider_options["__resume_provider_job_id"] = resume_provider_job_id.strip()
        if (
            isinstance(resume_provider_query_endpoint, str)
            and resume_provider_query_endpoint.strip()
        ):
            request.provider_options["__resume_provider_query_endpoint"] = (
                resume_provider_query_endpoint.strip()
            )
        route = request.provider_options.get("__routing")

        def persist_route() -> None:
            snapshot = request.model_copy(deep=False)
            snapshot.provider_options = {k: v for k, v in request.provider_options.items()
                                         if k not in {"__provider_progress_reporter", "__credential"}}
            self.store.update_execution(task_id, snapshot.model_dump(mode="json"), task["estimated_cost"])

        try:
            public_options = {k: v for k, v in request.provider_options.items() if not k.startswith("__")}
            validate_provider_options(public_options)
            reject_configured_secrets(task["request"], list(self.provider_configs.values()), self.gateway_bearer_token)
            if route and isinstance(route.get("intent"), dict):
                intent_options = route["intent"].get("provider_options") or {}
                validate_provider_options(intent_options)
                reject_configured_secrets(intent_options, list(self.provider_configs.values()))
            if resume_provider_query_endpoint and (
                not checkpoint_matches_provider(resume_provider_query_endpoint, provider_config)
                or redact_known(resume_provider_query_endpoint) != resume_provider_query_endpoint
                or redact_known(resume_provider_job_id) != resume_provider_job_id
            ):
                raise CredentialBoundaryError("Saved provider checkpoint is not authorized")
            snapshot_validated = True
            if request.credential_ref is None and "credential_ref" not in task["request"]:
                # Old requests without request-level credentials use their configured provider.
                request.credential_ref = credential_ref(provider_config)
            while True:
                if route:
                    # Recovery resumes only the current checkpoint, never advances the plan.
                    if not resume_provider_job_id:
                        index = len(route["attempts"])
                        if index >= len(route["plan"]) or sum(a["cost"] for a in route["attempts"]) + route["plan"][index]["cost"] > route["budget"] + 1e-9:
                            route["stop_reason"] = "attempt_or_budget_limit"
                            persist_route()
                            raise ProviderError("routing_limit", "Routing attempt or budget limit reached")
                        choice = route["plan"][index]
                        unavailable = generation_unavailable_reason(self.provider_configs, choice["provider"], choice["model"])
                        if unavailable:
                            raise ProviderError("generation_unavailable", unavailable)
                        previous_provider = request.provider
                        request.provider, request.model = choice["provider"], choice["model"]
                        provider_config = self.provider_configs[request.provider]
                        provider = self.providers[request.provider]
                        if request.provider != previous_provider:
                            request.credential_ref = credential_ref(provider_config)
                        task["estimated_cost"] = choice["cost"]
                        route["attempts"].append({**choice, "status": "submitting"})
                    persist_route()
                try:
                    is_async_tuzi = provider_config.provider_type in {"tuzi_sora", "tuzi_veo"} or (
                        provider_config.provider_type == "tuzi_image" and (
                            request.operation in {"generate_async", "async_generate"}
                            or (request.operation in {None, "generate"} and request.model.lower().endswith("-async"))
                        )
                    )
                    if is_async_tuzi:
                        query = provider_query_url(provider_config)
                        if not query or redact_known(query) != query:
                            raise CredentialBoundaryError("Provider query configuration is unavailable")
                    secret = resolve_credential(provider_config, request.credential_ref)
                    request.provider_options["__credential"] = secret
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
            result = await _archive_result_assets(
                task_id=task_id,
                asset_type=task.get("asset_type", "video"),
                result=result,
                provider=provider,
            )
            actual_cost, cost_source = _extract_settled_cost(task, result)
            self.store.set_result(
                task_id=task_id,
                result=result,
                actual_cost=actual_cost,
                cost_source=cost_source,
            )
        except CredentialBoundaryError:
            if snapshot_validated and route and route.get("attempts"):
                route["stop_reason"] = "unsafe_to_resubmit"
                route["attempts"][-1].update(status="failed", code="credential_unavailable")
                persist_route()
            self.store.set_error(task_id, "credential_unavailable",
                                 "Provider credential or legacy options are unavailable; create a new task",
                                 None)
        except ProviderError as error:
            self.store.set_error(
                task_id=task_id,
                code=redact_known(error.code),
                message="Upstream generation failed; see routing diagnostics" if route else redact_known(error.message),
                raw_error={"code": redact_known(error.code)} if route else redact_known(error.raw_error),
            )
        except asyncio.CancelledError:
            # Cancellation is expected when users cancel/delete an in-progress task.
            pass
        except Exception as error:
            if route:
                route["stop_reason"] = "unsafe_to_resubmit"
                if route["attempts"]:
                    route["attempts"][-1].update(status="failed", code="internal_error")
                persist_route()
            self.store.set_error(
                task_id=task_id,
                code="internal_error",
                message="Unexpected worker error",
                raw_error={"code": "internal_error"} if route else redact_known(str(error)),
            )


def build_provider_clients(
    provider_configs: dict[str, ProviderConfig], providers_by_type: dict[str, Provider]
) -> dict[str, Provider]:
    clients: dict[str, Provider] = {}
    for provider_id, provider_config in provider_configs.items():
        provider_client = providers_by_type.get(provider_config.provider_type)
        if provider_client:
            clients[provider_id] = provider_client
    return clients


def supported_provider_types() -> set[str]:
    return set(PROVIDER_TYPE_REGISTRY.keys())


def _extract_actual_cost(result: dict[str, object]) -> float | None:
    direct = result.get("cost")
    if isinstance(direct, (int, float)):
        return float(direct)
    usage = result.get("usage")
    if isinstance(usage, dict):
        nested = usage.get("total_cost")
        if isinstance(nested, (int, float)):
            return float(nested)
    billing = result.get("billing")
    if isinstance(billing, dict):
        nested = billing.get("amount")
        if isinstance(nested, (int, float)):
            return float(nested)
    return None


def _extract_settled_cost(
    task: dict[str, Any],
    result: dict[str, object],
) -> tuple[float | None, str | None]:
    provider_cost = _extract_actual_cost(result)
    if provider_cost is not None:
        return provider_cost, "provider_api"

    estimated_cost = task.get("estimated_cost")
    if isinstance(estimated_cost, (int, float)):
        return float(estimated_cost), _normalize_cost_source(task.get("cost_source"))
    return None, None


def _normalize_cost_source(value: Any) -> str:
    if value in {"provider_api", "local_config", "unknown"}:
        return str(value)
    return "unknown"


def _as_optional_text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


async def _archive_result_assets(
    *,
    task_id: str,
    asset_type: Any,
    result: dict[str, Any],
    provider: Provider,
) -> dict[str, Any]:
    if not isinstance(result, dict):
        return result

    archive_started = perf_counter()
    archived = dict(result)
    normalized_asset_type = str(asset_type or "video").lower()
    if normalized_asset_type == "image":
        local_image_urls: list[str] = []
        image_outputs: list[dict[str, Any]] = []
        remote_image_urls = _extract_image_urls(archived)
        base64_images = _extract_base64_images(archived)
        images = archived.get("images")
        ordered = [item for item in images if isinstance(item, dict) and
                   (isinstance(item.get("url"), str) and item["url"].strip() or
                    isinstance(item.get("b64_json"), str) and item["b64_json"].strip())] if isinstance(images, list) else []
        image_urls = {item["url"].strip() for item in ordered if isinstance(item.get("url"), str) and item["url"].strip()}
        # Tuzi returns an ordered images list plus a mirrored image_urls list.
        # When both describe the same outputs, keep mixed URL/base64 order.
        # Other providers may expose separate lists, for which legacy ordering applies.
        sources = ordered if ordered and set(remote_image_urls) == image_urls else (
            [{"url": url} for url in remote_image_urls] + [{"b64_json": data} for data in base64_images]
        )
        output_format = str(archived.get("output_format") or "png").lower()
        for index, source in enumerate(sources):
            source_url = source.get("url")
            if isinstance(source_url, str) and source_url.strip():
                source_url = source_url.strip()
                local_url = await _download_media_to_local(
                    task_id=task_id, source_url=source_url, provider=provider, kind="image", index=index,
                )
            else:
                source_url = None
                local_url = _archive_base64_image(
                    task_id=task_id, encoded=source["b64_json"].strip(), output_format=output_format,
                    output_dir=provider.app_config.output_dir, index=index,
                )
            image_outputs.append({"index": index, "url": source_url, "local_url": local_url})
            if local_url:
                local_image_urls.append(local_url)
        archived["image_outputs"] = image_outputs
        if local_image_urls:
            archived["local_image_urls"] = local_image_urls
        _annotate_image_resolution(
            task_id=task_id,
            result=archived,
            output_dir=provider.app_config.output_dir,
        )
        ARCHIVE_LOGGER.info(
            "image_archive_summary task_id=%s remote_count=%d base64_count=%d "
            "archived_count=%d total_ms=%.2f",
            task_id,
            len(remote_image_urls),
            len(base64_images),
            len(local_image_urls),
            (perf_counter() - archive_started) * 1000,
        )
        return archived

    source_video_url = _extract_video_url(archived)
    if source_video_url:
        local_video_url = await _download_media_to_local(
            task_id=task_id,
            source_url=source_video_url,
            provider=provider,
            kind="video",
            index=0,
        )
        if local_video_url:
            archived["local_video_url"] = local_video_url
            archive_dir = provider.app_config.output_dir / "assets" / task_id
            local_video_path = archive_dir / local_video_url.rsplit("/", 1)[-1]
            poster_path = await _create_local_video_poster(local_video_path)
            if poster_path is not None:
                archived["local_poster_url"] = f"/v1/assets/{task_id}/{poster_path.name}"
    return archived


def _annotate_image_resolution(
    *,
    task_id: str,
    result: dict[str, Any],
    output_dir: Path,
) -> None:
    requested = _parse_image_size(result.get("requested_size"))
    if requested is None:
        return

    actual = _read_first_archived_image_size(
        task_id=task_id,
        local_urls=result.get("local_image_urls"),
        output_dir=output_dir,
    )
    if actual is None:
        actual = _find_reported_image_size(result.get("raw_response"))

    requested_text = f"{requested[0]}x{requested[1]}"
    actual_text = f"{actual[0]}x{actual[1]}" if actual else None
    result["resolution_validation"] = {
        "requested": requested_text,
        "actual": actual_text,
        "matches": actual == requested if actual else None,
    }


def _parse_image_size(value: Any) -> tuple[int, int] | None:
    if not isinstance(value, str):
        return None
    left, separator, right = value.strip().lower().partition("x")
    if not separator:
        return None
    try:
        width, height = int(left), int(right)
    except ValueError:
        return None
    return (width, height) if width > 0 and height > 0 else None


def _read_first_archived_image_size(
    *,
    task_id: str,
    local_urls: Any,
    output_dir: Path,
) -> tuple[int, int] | None:
    if not isinstance(local_urls, list):
        return None
    archive_dir = output_dir / "assets" / task_id
    for local_url in local_urls:
        if not isinstance(local_url, str) or not local_url.strip():
            continue
        image_path = archive_dir / local_url.rsplit("/", 1)[-1]
        try:
            with Image.open(image_path) as image:
                width, height = image.size
        except (OSError, ValueError):
            continue
        if width > 0 and height > 0:
            return width, height
    return None


def _find_reported_image_size(value: Any) -> tuple[int, int] | None:
    if isinstance(value, dict):
        width, height = value.get("width"), value.get("height")
        if isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0:
            return width, height
        for nested in value.values():
            found = _find_reported_image_size(nested)
            if found:
                return found
    elif isinstance(value, list):
        for nested in value:
            found = _find_reported_image_size(nested)
            if found:
                return found
    return None


async def _download_media_to_local(
    *,
    task_id: str,
    source_url: str,
    provider: Provider,
    kind: str,
    index: int,
) -> str | None:
    if not _is_http_url(source_url):
        if kind == "image":
            ARCHIVE_LOGGER.info(
                "image_archive_fetch task_id=%s index=%d outcome=skipped reason=non_http_url",
                task_id,
                index,
            )
        return None
    fetch_started = perf_counter()
    try:
        response = await provider.http_client.get(
            source_url,
            timeout=90.0,
            follow_redirects=True,
        )
    except Exception:
        if kind == "image":
            ARCHIVE_LOGGER.info(
                "image_archive_fetch task_id=%s index=%d outcome=failed reason=request_error "
                "fetch_ms=%.2f",
                task_id,
                index,
                (perf_counter() - fetch_started) * 1000,
            )
        return None
    if response.status_code >= 400:
        if kind == "image":
            ARCHIVE_LOGGER.info(
                "image_archive_fetch task_id=%s index=%d outcome=failed reason=http_status "
                "status=%d fetch_ms=%.2f",
                task_id,
                index,
                response.status_code,
                (perf_counter() - fetch_started) * 1000,
            )
        return None
    content = response.content
    fetch_ms = (perf_counter() - fetch_started) * 1000
    if not content:
        if kind == "image":
            ARCHIVE_LOGGER.info(
                "image_archive_fetch task_id=%s index=%d outcome=failed reason=empty_body "
                "fetch_ms=%.2f",
                task_id,
                index,
                fetch_ms,
            )
        return None

    archive_dir = provider.app_config.output_dir / "assets" / task_id
    try:
        archive_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        if kind == "image":
            ARCHIVE_LOGGER.info(
                "image_archive_write task_id=%s index=%d outcome=failed reason=mkdir "
                "fetch_ms=%.2f bytes=%d",
                task_id,
                index,
                fetch_ms,
                len(content),
            )
        return None

    extension = _resolve_media_extension(
        source_url=source_url,
        content_type=response.headers.get("content-type"),
        kind=kind,
    )
    filename = f"{kind}_{index + 1}{extension}"
    target_path = archive_dir / filename
    write_started = perf_counter()
    try:
        target_path.write_bytes(content)
    except OSError:
        if kind == "image":
            ARCHIVE_LOGGER.info(
                "image_archive_write task_id=%s index=%d outcome=failed reason=write "
                "fetch_ms=%.2f write_ms=%.2f bytes=%d",
                task_id,
                index,
                fetch_ms,
                (perf_counter() - write_started) * 1000,
                len(content),
            )
        return None
    if kind == "image":
        ARCHIVE_LOGGER.info(
            "image_archive_item task_id=%s index=%d source=remote_url outcome=archived "
            "fetch_ms=%.2f write_ms=%.2f bytes=%d",
            task_id,
            index,
            fetch_ms,
            (perf_counter() - write_started) * 1000,
            len(content),
        )
    return f"/v1/assets/{task_id}/{filename}"


async def _create_local_video_poster(video_path: Path) -> Path | None:
    if not video_path.exists() or not video_path.is_file():
        return None

    ffmpeg_executable = shutil.which("ffmpeg")
    if not ffmpeg_executable:
        return None

    poster_path = video_path.with_name("poster_1.jpg")
    try:
        process = await asyncio.create_subprocess_exec(
            ffmpeg_executable,
            "-y",
            "-ss",
            "0.5",
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            "-q:v",
            "2",
            str(poster_path),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        return_code = await process.wait()
    except Exception:
        return None

    if return_code != 0 or not poster_path.exists() or not poster_path.is_file():
        return None
    return poster_path


def _is_http_url(value: str) -> bool:
    parsed = urlparse(value)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _resolve_media_extension(*, source_url: str, content_type: str | None, kind: str) -> str:
    content_type_map = {
        "image/jpeg": ".jpg",
        "image/png": ".png",
        "image/webp": ".webp",
        "image/gif": ".gif",
        "video/mp4": ".mp4",
        "video/webm": ".webm",
        "video/quicktime": ".mov",
        "video/mpeg": ".mpeg",
    }
    if isinstance(content_type, str) and content_type.strip():
        normalized_type = content_type.split(";")[0].strip().lower()
        mapped = content_type_map.get(normalized_type)
        if mapped:
            return mapped

    guessed_from_url = Path(urlparse(source_url).path).suffix.lower()
    allowed_suffixes = {
        ".jpg",
        ".jpeg",
        ".png",
        ".webp",
        ".gif",
        ".mp4",
        ".webm",
        ".mov",
        ".mpeg",
    }
    if guessed_from_url in allowed_suffixes:
        return guessed_from_url

    guessed_type, _ = mimetypes.guess_type(source_url)
    if guessed_type:
        mapped = content_type_map.get(guessed_type.lower())
        if mapped:
            return mapped
    return ".mp4" if kind == "video" else ".jpg"


def _extract_video_url(result: dict[str, Any]) -> str | None:
    for key in ("video_url", "url", "download_url"):
        value = result.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _extract_image_urls(result: dict[str, Any]) -> list[str]:
    urls: list[str] = []
    direct = result.get("image_urls")
    if isinstance(direct, list):
        for item in direct:
            if isinstance(item, str) and item.strip():
                urls.append(item.strip())
    images = result.get("images")
    if isinstance(images, list):
        for item in images:
            if isinstance(item, dict):
                url = item.get("url")
                if isinstance(url, str) and url.strip():
                    urls.append(url.strip())
    if not urls:
        for key in ("url", "download_url", "video_url"):
            value = result.get(key)
            if isinstance(value, str) and value.strip():
                urls.append(value.strip())
    deduped: list[str] = []
    seen: set[str] = set()
    for url in urls:
        if url in seen:
            continue
        seen.add(url)
        deduped.append(url)
    return deduped


def _extract_base64_images(result: dict[str, Any]) -> list[str]:
    images = result.get("images")
    if not isinstance(images, list):
        return []
    return [
        value.strip()
        for item in images
        if isinstance(item, dict)
        and isinstance((value := item.get("b64_json")), str)
        and value.strip()
    ]


def _archive_base64_image(
    *,
    task_id: str,
    encoded: str,
    output_format: str,
    output_dir: Path,
    index: int,
) -> str | None:
    decode_started = perf_counter()
    try:
        content = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        ARCHIVE_LOGGER.info(
            "image_archive_item task_id=%s index=%d source=base64 outcome=failed "
            "reason=decode decode_ms=%.2f",
            task_id,
            index,
            (perf_counter() - decode_started) * 1000,
        )
        return None
    decode_ms = (perf_counter() - decode_started) * 1000
    if not content:
        ARCHIVE_LOGGER.info(
            "image_archive_item task_id=%s index=%d source=base64 outcome=failed "
            "reason=empty_content decode_ms=%.2f",
            task_id,
            index,
            decode_ms,
        )
        return None
    extension = {"png": ".png", "jpeg": ".jpg", "webp": ".webp"}.get(
        output_format,
        ".png",
    )
    archive_dir = output_dir / "assets" / task_id
    filename = f"image_{index + 1}{extension}"
    write_started = perf_counter()
    try:
        archive_dir.mkdir(parents=True, exist_ok=True)
        (archive_dir / filename).write_bytes(content)
    except OSError:
        ARCHIVE_LOGGER.info(
            "image_archive_item task_id=%s index=%d source=base64 outcome=failed "
            "reason=write decode_ms=%.2f write_ms=%.2f bytes=%d",
            task_id,
            index,
            decode_ms,
            (perf_counter() - write_started) * 1000,
            len(content),
        )
        return None
    ARCHIVE_LOGGER.info(
        "image_archive_item task_id=%s index=%d source=base64 outcome=archived "
        "decode_ms=%.2f write_ms=%.2f bytes=%d",
        task_id,
        index,
        decode_ms,
        (perf_counter() - write_started) * 1000,
        len(content),
    )
    return f"/v1/assets/{task_id}/{filename}"
