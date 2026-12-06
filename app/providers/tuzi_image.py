from __future__ import annotations

import base64
from typing import Any

from app.config import ProviderConfig
from app.providers.base import (
    Provider,
    ProviderError,
    append_form_fields,
    build_auth_headers,
    choose_value,
    coerce_positive_float,
    collect_file_parts,
    extract_resume_checkpoint,
    extract_task_id,
    join_url,
    normalize_string_list,
    read_uploaded_file,
    render_task_url,
    report_provider_progress,
    require_prompt,
    resolve_tuzi_poll_timing,
    safe_dict,
    string_or_none,
    tuzi_poll,
    tuzi_post,
)
from app.providers.tuzi_image_models import (
    GPT_IMAGE_25_1K,
    GPT_IMAGE_25_1K_SIZES,
    GPT_IMAGE_25_OFFICIAL_MODELS,
)
from app.schemas import VideoGenerationRequest

_OFFICIAL_KEYS = ("quality", "background", "output_format", "output_compression", "moderation", "n", "user")


class TuziImageProvider(Provider):
    async def generate(self, provider_config: ProviderConfig, request: VideoGenerationRequest) -> dict[str, Any]:
        operation = _normalize_operation(request=request)
        base_url = choose_value(provider_config.base_url, request.provider_options.get("base_url"), self.app_config.allow_endpoint_override)
        allow = self.app_config.allow_endpoint_override

        if operation == "generate":
            path = choose_value(string_or_none(provider_config.extra.get("generate_path")) or provider_config.api_path or "/v1/images/generations", request.provider_options.get("generate_path"), allow)
            return await _run_sync_image(self, provider_config, request, operation="generate", base_url=base_url, path=path, is_edit=False)
        if operation == "edit":
            path = choose_value(string_or_none(provider_config.extra.get("edit_path")) or "/v1/images/edits", request.provider_options.get("edit_path"), allow)
            return await _run_sync_image(self, provider_config, request, operation="edit", base_url=base_url, path=path, is_edit=True)
        if operation in {"generate_async", "async_generate"}:
            return await _generate_async(self, provider_config, request, base_url=base_url)
        raise ProviderError(code="unsupported_operation", message=f"Unsupported Tuzi image operation: {operation}", raw_error={"operation": operation})


async def _run_sync_image(
    provider: Provider,
    provider_config: ProviderConfig,
    request: VideoGenerationRequest,
    *,
    operation: str,
    base_url: str | None,
    path: str | None,
    is_edit: bool,
) -> dict[str, Any]:
    if not base_url or not path:
        raise ProviderError(code="missing_endpoint", message=f"Tuzi image {operation} requires base_url and {operation}_path")

    endpoint = join_url(base_url, path)
    timeout_sec = coerce_positive_float(request.provider_options.get("submit_timeout_sec"), 120.0, "submit_timeout_sec")
    headers = build_auth_headers(provider_config, request.provider_options, json_content_type=not is_edit)
    payload = None if is_edit else _build_generate_payload(request=request)
    form_parts = _build_edit_form(request=request) if is_edit else None

    response_payload = await _post_tuzi_image(provider, endpoint, headers, timeout_sec, json_body=payload, files=form_parts)
    return _build_image_result(
        operation=operation,
        provider_job_id=extract_task_id(response_payload),
        images=_extract_images(response_payload),
        raw_response={"submit_endpoint": endpoint, "submit": response_payload},
        requested_size=string_or_none(request.resolution if is_edit else payload.get("size")),
        output_format=string_or_none(request.provider_options.get("output_format") if is_edit else payload.get("output_format")),
    )


async def _generate_async(
    provider: Provider,
    provider_config: ProviderConfig,
    request: VideoGenerationRequest,
    *,
    base_url: str | None,
) -> dict[str, Any]:
    allow = provider.app_config.allow_endpoint_override
    submit_path = choose_value(string_or_none(provider_config.extra.get("async_path")) or "/v1/videos", request.provider_options.get("async_path"), allow)
    query_path = choose_value(string_or_none(provider_config.extra.get("query_path")) or "/v1/videos/{task_id}", request.provider_options.get("query_path"), allow)
    if not base_url or not submit_path or not query_path:
        raise ProviderError(code="missing_endpoint", message="Tuzi image async generate requires base_url, async_path and query_path")

    headers = build_auth_headers(provider_config, request.provider_options)
    submit_endpoint = join_url(base_url, submit_path)
    submit_timeout_sec = coerce_positive_float(request.provider_options.get("submit_timeout_sec"), 120.0, "submit_timeout_sec")

    resume_task_id, resume_query_endpoint = extract_resume_checkpoint(request)
    if resume_task_id and resume_query_endpoint:
        task_id, query_endpoint, submit_payload = resume_task_id, resume_query_endpoint, None
        report_provider_progress(request, provider_job_id=task_id, provider_query_endpoint=query_endpoint, provider_status="resuming")
    else:
        submit_payload = await _post_tuzi_image(provider, submit_endpoint, headers, submit_timeout_sec, files=_build_async_form(request))
        task_id = extract_task_id(submit_payload)
        if not task_id:
            raise ProviderError(code="missing_provider_job_id", message="Tuzi async submit response missing task id", raw_error=submit_payload)
        query_endpoint = render_task_url(base_url, query_path, task_id)
        report_provider_progress(request, provider_job_id=task_id, provider_query_endpoint=query_endpoint, provider_status="submitted")

    timeout_sec, poll_interval_sec = resolve_tuzi_poll_timing(provider_config, request.provider_options, default_poll_interval=8.0)
    query_payload = await tuzi_poll(
        provider.http_client,
        endpoint=query_endpoint,
        headers=headers,
        timeout_sec=timeout_sec,
        poll_interval_sec=poll_interval_sec,
        request=request,
        provider_job_id=task_id,
        is_failure=lambda _p, status: status in {"failed", "error", "canceled", "cancelled", "timeout", "expired"},
        is_success=lambda p, status: bool(_extract_images(p)) or status in {"completed", "succeeded", "success", "done"},
        label="Tuzi image async",
    )
    images = _extract_images(query_payload)
    if not images:
        raise ProviderError(
            code="missing_image_url",
            message="Tuzi async image task completed but no image result was found",
            raw_error={"query": query_payload, "query_endpoint": query_endpoint},
        )
    return _build_image_result(
        operation="generate_async",
        provider_job_id=task_id,
        images=images,
        raw_response={
            "submit_endpoint": None if submit_payload is None else submit_endpoint,
            "submit": submit_payload,
            "query_endpoint": query_endpoint,
            "query": query_payload,
            "resume": bool(resume_task_id and resume_query_endpoint),
        },
    )


async def _post_tuzi_image(
    provider: Provider,
    endpoint: str,
    headers: dict[str, str],
    timeout_sec: float,
    *,
    json_body: dict[str, Any] | None = None,
    files: list[tuple[str, Any]] | None = None,
) -> dict[str, Any]:
    return await tuzi_post(
        provider.http_client,
        endpoint=endpoint,
        headers=headers,
        timeout_sec=timeout_sec,
        json_body=json_body,
        files=files,
        request_error_message="Failed to request Tuzi image provider",
        http_error_prefix="Tuzi image provider returned HTTP",
        invalid_response_message="Tuzi image provider response is not a JSON object",
    )


def _build_generate_payload(request: VideoGenerationRequest) -> dict[str, Any]:
    model_name = _resolve_model_name(request)
    is_official = model_name.lower() in GPT_IMAGE_25_OFFICIAL_MODELS
    payload: dict[str, Any] = {"model": model_name, "prompt": require_prompt(request.prompt)}
    if size := _sync_image_size(model_name, request.resolution):
        payload["size"] = size
    if quality := string_or_none(request.provider_options.get("quality")) or _quality_from_model(model_name):
        payload["quality"] = quality

    if is_official:
        payload.update(_official_image_options(request.provider_options))
        _validate_official_image_options(payload)
    else:
        payload["response_format"] = string_or_none(request.provider_options.get("response_format")) or "url"

    images = normalize_string_list(request.provider_options.get("image", request.provider_options.get("images")))
    images.extend(_resolved_files_as_data_urls(request.provider_options.get("__resolved_image_file_ids")))
    if images:
        payload["image"] = images if len(images) > 1 else images[0]
    payload.update(safe_dict(request.provider_options.get("extra_body")))
    return payload


def _build_edit_form(request: VideoGenerationRequest) -> list[tuple[str, Any]]:
    model_name = _resolve_model_name(request)
    is_official = model_name.lower() in GPT_IMAGE_25_OFFICIAL_MODELS
    fields: dict[str, Any] = {"model": model_name, "prompt": require_prompt(request.prompt)}
    if size := _sync_image_size(model_name, request.resolution):
        fields["size"] = size
    quality = string_or_none(request.provider_options.get("quality")) or _quality_from_model(model_name)
    if quality and not is_official:
        fields["quality"] = quality

    if is_official:
        official = _official_image_options(request.provider_options, include_input_fidelity=True)
        _validate_official_image_options(official)
        fields.update(official)
    else:
        fields["response_format"] = string_or_none(request.provider_options.get("response_format")) or "url"
        if user_value := string_or_none(request.provider_options.get("user")):
            fields["user"] = user_value

    form_parts: list[tuple[str, Any]] = []
    append_form_fields(form_parts, fields)
    form_parts.extend(collect_file_parts(request.provider_options, "__resolved_image_file_ids", "image", required=True)[0])
    form_parts.extend(collect_file_parts(request.provider_options, "__resolved_mask_file_id", "mask", single=True)[0])
    append_form_fields(form_parts, safe_dict(request.provider_options.get("extra_body")))
    return form_parts


def _build_async_form(request: VideoGenerationRequest) -> list[tuple[str, Any]]:
    form_parts: list[tuple[str, Any]] = []
    fields: dict[str, Any] = {"model": _resolve_model_name(request), "prompt": require_prompt(request.prompt)}
    if size := _size_from_resolution(request.resolution, style=":"):
        fields["size"] = size
    append_form_fields(form_parts, fields)
    for reference in normalize_string_list(request.provider_options.get("input_references", request.provider_options.get("input_reference"))):
        form_parts.append(("input_reference", (None, reference)))
    form_parts.extend(collect_file_parts(request.provider_options, "__resolved_input_reference_file_ids", "input_reference")[0])
    append_form_fields(form_parts, safe_dict(request.provider_options.get("extra_body")))
    return form_parts


def _resolved_files_as_data_urls(raw: Any) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ProviderError(code="invalid_provider_option", message="__resolved_image_file_ids must be a resolved file entry list")
    urls: list[str] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        content, _filename, mime_type = read_uploaded_file(entry)
        urls.append(f"data:{mime_type};base64,{base64.b64encode(content).decode('ascii')}")
    return urls


def _build_image_result(
    *,
    operation: str,
    provider_job_id: str | None,
    images: list[dict[str, str]],
    raw_response: dict[str, Any],
    requested_size: str | None = None,
    output_format: str | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "mode": "tuzi_image",
        "operation": operation,
        "asset_type": "image",
        "provider_job_id": provider_job_id,
        "images": images,
        "image_urls": [item["url"] for item in images if "url" in item],
        "raw_response": raw_response,
    }
    if requested_size:
        result["requested_size"] = requested_size
    if output_format:
        result["output_format"] = output_format
    return result


def _official_image_options(provider_options: dict[str, Any], *, include_input_fidelity: bool = False) -> dict[str, Any]:
    keys = [*_OFFICIAL_KEYS, "input_fidelity"] if include_input_fidelity else _OFFICIAL_KEYS
    return {
        key: value
        for key in keys
        if (value := provider_options.get(key)) is not None and (not isinstance(value, str) or value.strip())
    }


def _validate_official_image_options(options: dict[str, Any]) -> None:
    output_format = string_or_none(options.get("output_format")) or "png"
    if string_or_none(options.get("background")) == "transparent" and output_format not in {"png", "webp"}:
        raise ProviderError(code="invalid_provider_option", message="transparent background requires PNG or WebP output")
    if options.get("output_compression") is not None and output_format not in {"jpeg", "webp"}:
        raise ProviderError(code="invalid_provider_option", message="output_compression is only supported for JPEG or WebP output")


def _extract_images(payload: Any) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []

    def _walk(value: Any) -> None:
        if isinstance(value, dict):
            for key in ("url", "download_url", "uri", "video_url"):
                if text := string_or_none(value.get(key)):
                    items.append({"url": text})
            if b64 := string_or_none(value.get("b64_json")):
                items.append({"b64_json": b64})
            for nested_key in ("data", "result", "output", "outputs", "image", "images", "video"):
                _walk(value.get(nested_key))
        elif isinstance(value, list):
            for item in value:
                _walk(item)

    _walk(payload)
    seen: set[tuple[str, str]] = set()
    deduped: list[dict[str, str]] = []
    for item in items:
        marker = next(iter(item.items()))
        if marker not in seen:
            seen.add(marker)
            deduped.append(item)
    return deduped


def _normalize_operation(request: VideoGenerationRequest) -> str:
    model_name = (string_or_none(request.model) or "").lower()
    op = (string_or_none(request.operation) or string_or_none(request.provider_options.get("operation")) or "generate").lower()
    return "generate_async" if op == "generate" and model_name.endswith("-async") else op


def _resolve_model_name(request: VideoGenerationRequest) -> str:
    if model_name := string_or_none(request.provider_options.get("model")) or string_or_none(request.model):
        return model_name
    raise ProviderError(code="invalid_model", message="model is required")


def _quality_from_model(model_name: str) -> str | None:
    normalized = model_name.strip().lower()
    if "4k" in normalized:
        return "4k"
    if "2k" in normalized:
        return "2k"
    return "1k" if normalized.startswith("gemini-3-pro-image-preview") else None


def _sync_image_size(model_name: str, resolution: str | None) -> str | None:
    if model_name.lower() != GPT_IMAGE_25_1K:
        return _size_from_resolution(resolution, style="x")
    normalized = _size_from_resolution(resolution or "16:9", style=":")
    if normalized in GPT_IMAGE_25_1K_SIZES:
        return GPT_IMAGE_25_1K_SIZES[normalized]
    size = _size_from_resolution(resolution, style="x")
    if size in GPT_IMAGE_25_1K_SIZES.values():
        return size
    raise ProviderError(code="invalid_resolution", message=f"Unsupported resolution for {GPT_IMAGE_25_1K}: {resolution}")


def _size_from_resolution(raw_resolution: str | None, *, style: str) -> str | None:
    normalized = string_or_none(raw_resolution)
    if not normalized:
        return None
    value = normalized.lower().replace(" ", "")
    sep = "x" if "x" in value else ":" if ":" in value else ""
    if not sep:
        return value
    left, _, right = value.partition(sep)
    return f"{left}{':' if style == ':' else 'x'}{right}" if left and right else None
