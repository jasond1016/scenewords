from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
import base64
import json
import logging
import os
from pathlib import Path
from typing import Any, Callable

import httpx

from app.config import AppConfig, ProviderConfig
from app.credentials import CredentialBoundaryError
from app.schemas import VideoGenerationRequest


class ProviderError(RuntimeError):
    def __init__(self, code: str, message: str, raw_error: Any | None = None, *, safe_to_fallback: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.raw_error = raw_error
        self.safe_to_fallback = safe_to_fallback


class Provider(ABC):
    def __init__(self, app_config: AppConfig, http_client: httpx.AsyncClient) -> None:
        self.app_config = app_config
        self.http_client = http_client

    @abstractmethod
    async def generate(self, provider_config: ProviderConfig, request: VideoGenerationRequest) -> dict[str, Any]:
        raise NotImplementedError


def string_or_none(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def safe_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def safe_json(response: Any) -> Any:
    try:
        return response.json()
    except Exception:
        return {"raw_text": response.text}


def choose_value(configured: str | None, override: Any, allow_override: bool) -> str | None:
    if allow_override and (text := string_or_none(override)):
        return text
    return configured


def require_prompt(value: str | None) -> str:
    if text := string_or_none(value):
        return text
    raise ProviderError(code="invalid_prompt", message="prompt is required")


def join_url(base_url: str, path: str) -> str:
    if path.startswith(("http://", "https://")):
        return path
    return f"{base_url.rstrip('/')}/{path.lstrip('/')}"


def render_task_url(base_url: str, path_template: str, task_id: str) -> str:
    target = join_url(base_url, path_template)
    try:
        return target.format(task_id=task_id, id=task_id, video_id=task_id)
    except KeyError as error:
        raise ProviderError(
            code="invalid_api_path",
            message=f"Missing path variable in template: {error}",
            raw_error={"path_template": path_template, "task_id": task_id},
        ) from error


def coerce_positive_float(value: Any, fallback: float, field_name: str) -> float:
    if value is None:
        return fallback
    try:
        parsed = float(value)
    except (TypeError, ValueError) as error:
        raise ProviderError(code="invalid_provider_option", message=f"{field_name} must be a positive number", raw_error={field_name: value}) from error
    if parsed <= 0:
        raise ProviderError(code="invalid_provider_option", message=f"{field_name} must be a positive number", raw_error={field_name: value})
    return parsed


def resolve_tuzi_poll_timing(
    provider_config: ProviderConfig, provider_options: dict[str, Any], *, default_poll_interval: float
) -> tuple[float, float]:
    timeout_sec = coerce_positive_float(
        provider_options.get("timeout_sec"),
        coerce_positive_float(provider_config.extra.get("default_timeout_sec"), 1200.0, "default_timeout_sec"),
        "timeout_sec",
    )
    poll_interval_sec = coerce_positive_float(
        provider_options.get("poll_interval_sec"),
        coerce_positive_float(provider_config.extra.get("default_poll_interval_sec"), default_poll_interval, "default_poll_interval_sec"),
        "poll_interval_sec",
    )
    return timeout_sec, poll_interval_sec


def resolve_api_key(provider_config: ProviderConfig, provider_options: dict[str, Any]) -> str | None:
    if "__credential" in provider_options:
        return provider_options["__credential"]
    for candidate in (provider_options.get("api_key"), provider_config.extra.get("api_key")):
        if text := string_or_none(candidate):
            return text
    if provider_config.auth_env:
        return os.getenv(provider_config.auth_env) or None
    return None


def build_auth_headers(
    provider_config: ProviderConfig, provider_options: dict[str, Any], *, json_content_type: bool = False
) -> dict[str, str]:
    headers = {**safe_dict(provider_options.get("headers"))}
    if json_content_type:
        headers["Content-Type"] = "application/json"
    if api_key := resolve_api_key(provider_config, provider_options):
        header_name = string_or_none(provider_options.get("auth_header")) or string_or_none(provider_config.extra.get("auth_header")) or "Authorization"
        headers["Authorization" if header_name.lower() == "authorization" else header_name] = (
            f"Bearer {api_key}" if header_name.lower() == "authorization" else api_key
        )
    return headers


def extract_task_id(payload: dict[str, Any]) -> str | None:
    for key in ("id", "task_id", "video_id"):
        if text := string_or_none(payload.get(key)):
            return text
    return None


def extract_status(payload: dict[str, Any]) -> str | None:
    text = string_or_none(payload.get("status"))
    return text.lower() if text else None


def find_video_url(payload: Any) -> str | None:
    if isinstance(payload, dict):
        for key in ("video_url", "download_url", "url", "uri"):
            value = payload.get(key)
            if isinstance(value, str) and value:
                return value
        for nested_key in ("data", "result", "output", "outputs", "video"):
            if found := find_video_url(payload.get(nested_key)):
                return found
    elif isinstance(payload, list):
        for item in payload:
            if found := find_video_url(item):
                return found
    return None


def normalize_string_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [item.strip() for item in value.replace("\n", ",").split(",") if item.strip()]
    if isinstance(value, list):
        return [item.strip() for item in value if isinstance(item, str) and item.strip()]
    return []


def to_form_value(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, bytes):
        return base64.b64encode(value).decode("utf-8")
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def append_form_fields(form_parts: list[tuple[str, Any]], fields: dict[str, Any]) -> None:
    for key, value in fields.items():
        if value is None:
            continue
        items = value if isinstance(value, list) else [value]
        for item in items:
            coerced = to_form_value(item)
            if coerced is not None:
                form_parts.append((key, (None, coerced)))


def read_uploaded_file(entry: dict[str, Any]) -> tuple[bytes, str, str]:
    path_text = string_or_none(entry.get("path"))
    if not path_text:
        raise ProviderError(code="file_not_found", message="Uploaded file path is missing", raw_error={"entry": entry})
    file_path = Path(path_text)
    if not file_path.exists():
        raise ProviderError(code="file_not_found", message=f"Uploaded file not found: {file_path}", raw_error={"path": str(file_path)})
    try:
        content = file_path.read_bytes()
    except OSError as error:
        raise ProviderError(code="file_read_failed", message=f"Failed to read uploaded file: {file_path}", raw_error=str(error)) from error
    filename = string_or_none(entry.get("original_name")) or file_path.name
    mime_type = string_or_none(entry.get("mime_type")) or "application/octet-stream"
    return content, filename, mime_type


def collect_file_parts(
    provider_options: dict[str, Any],
    resolved_key: str,
    target_field_name: str,
    *,
    required: bool = False,
    single: bool = False,
    transform: Callable[[dict[str, Any], bytes, str, str], tuple[str, bytes, str, dict[str, Any] | None]] | None = None,
) -> tuple[list[tuple[str, Any]], list[dict[str, Any]]]:
    raw = provider_options.get(resolved_key)
    if raw is None:
        if required:
            raise ProviderError(code="invalid_provider_option", message=f"{resolved_key} is required")
        return [], []
    if not isinstance(raw, list):
        raise ProviderError(code="invalid_provider_option", message=f"{resolved_key} must be a resolved file entry list")
    if required and not raw:
        raise ProviderError(code="invalid_provider_option", message=f"{resolved_key} is required")
    if single and len(raw) > 1:
        raise ProviderError(code="invalid_provider_option", message=f"{resolved_key} only supports one file")

    parts: list[tuple[str, Any]] = []
    meta_list: list[dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            if single:
                raise ProviderError(code="invalid_provider_option", message=f"{resolved_key} has invalid file metadata")
            continue
        content, filename, mime_type = read_uploaded_file(entry)
        if transform is not None:
            filename, content, mime_type, meta = transform(entry, content, filename, mime_type)
            if meta is not None:
                meta_list.append(meta)
        parts.append((target_field_name, (filename, content, mime_type)))
    return parts, meta_list


async def post_provider_json(
    http_client: httpx.AsyncClient,
    endpoint: str,
    *,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout_sec: float,
    request_error_message: str,
    http_error_prefix: str,
) -> Any:
    try:
        response = await http_client.post(endpoint, headers=headers, json=payload, timeout=timeout_sec)
        response_json = safe_json(response)
    except Exception as error:
        raise ProviderError(code="provider_request_failed", message=request_error_message, raw_error=str(error)) from error
    if response.status_code >= 400:
        raise ProviderError(
            code="provider_http_error",
            message=f"{http_error_prefix} {response.status_code}",
            raw_error=response_json,
        )
    return response_json


async def tuzi_post(
    http_client: httpx.AsyncClient,
    *,
    endpoint: str,
    headers: dict[str, str],
    timeout_sec: float,
    json_body: dict[str, Any] | None = None,
    files: list[tuple[str, Any]] | None = None,
    request_error_message: str,
    http_error_prefix: str,
    invalid_response_message: str,
) -> dict[str, Any]:
    request_headers = {**headers}
    if files is not None:
        request_headers.pop("Content-Type", None)
    try:
        response = await http_client.post(endpoint, headers=request_headers, files=files, json=json_body, timeout=timeout_sec)
        payload = safe_json(response)
    except Exception as error:
        raise ProviderError(code="provider_request_failed", message=request_error_message, raw_error=str(error)) from error
    if response.status_code >= 400:
        raise ProviderError(
            code="provider_http_error",
            message=f"{http_error_prefix} {response.status_code}",
            raw_error=payload,
            safe_to_fallback=response.status_code == 429 and not (isinstance(payload, dict) and extract_task_id(payload)),
        )
    if not isinstance(payload, dict):
        raise ProviderError(code="provider_invalid_response", message=invalid_response_message, raw_error=payload)
    return payload


async def tuzi_poll(
    http_client: httpx.AsyncClient,
    *,
    endpoint: str,
    headers: dict[str, str],
    timeout_sec: float,
    poll_interval_sec: float,
    request: VideoGenerationRequest,
    provider_job_id: str,
    is_failure: Callable[[dict[str, Any], str | None], bool],
    is_success: Callable[[dict[str, Any], str | None], bool],
    label: str,
) -> dict[str, Any]:
    deadline = asyncio.get_event_loop().time() + timeout_sec
    while asyncio.get_event_loop().time() < deadline:
        try:
            response = await http_client.get(endpoint, headers=headers, timeout=30.0)
            payload = safe_json(response)
        except Exception as error:
            raise ProviderError(code="provider_poll_failed", message=f"Failed to poll {label}", raw_error=str(error)) from error
        if response.status_code >= 400:
            raise ProviderError(code="provider_http_error", message=f"{label} returned HTTP {response.status_code} while polling", raw_error=payload)
        if not isinstance(payload, dict):
            raise ProviderError(code="provider_invalid_response", message=f"{label} poll response is not a JSON object", raw_error=payload)

        status = extract_status(payload)
        report_provider_progress(request, provider_job_id=provider_job_id, provider_query_endpoint=endpoint, provider_status=status or "polling")
        if is_failure(payload, status):
            raise ProviderError(code="provider_job_failed", message=f"{label} task failed with status: {status or 'unknown'}", raw_error=payload)
        if is_success(payload, status):
            report_provider_progress(request, provider_job_id=provider_job_id, provider_query_endpoint=endpoint, provider_status="succeeded")
            return payload
        await asyncio.sleep(poll_interval_sec)

    raise ProviderError(code="provider_timeout", message=f"{label} timed out after {int(timeout_sec)} seconds", raw_error={"query_endpoint": endpoint})


def report_provider_progress(
    request: VideoGenerationRequest,
    *,
    provider_job_id: str | None = None,
    provider_status: str | None = None,
    provider_query_endpoint: str | None = None,
) -> None:
    callback = request.provider_options.get("__provider_progress_reporter")
    if not callable(callback):
        return
    payload = {
        key: text
        for key, value in (
            ("provider_job_id", provider_job_id),
            ("provider_status", provider_status),
            ("provider_query_endpoint", provider_query_endpoint),
        )
        if (text := string_or_none(value))
    }
    if not payload:
        return
    try:
        callback(payload)
    except CredentialBoundaryError:
        raise
    except Exception:
        # The remote job may already be accepted; avoid logging payloads or exceptions containing credentials.
        logging.getLogger("uvicorn.error").error("provider_progress_persistence_failed")


def extract_resume_checkpoint(request: VideoGenerationRequest) -> tuple[str | None, str | None]:
    opts = request.provider_options
    return string_or_none(opts.get("__resume_provider_job_id")), string_or_none(opts.get("__resume_provider_query_endpoint"))
