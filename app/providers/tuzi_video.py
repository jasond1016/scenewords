from __future__ import annotations

import io
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from PIL import Image, ImageOps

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
    find_video_url,
    join_url,
    normalize_string_list,
    render_task_url,
    report_provider_progress,
    resolve_tuzi_poll_timing,
    safe_dict,
    safe_json,
    string_or_none,
    tuzi_poll,
    tuzi_post,
)
from app.schemas import VideoGenerationRequest


@dataclass(slots=True)
class _SubmitRequest:
    endpoint: str
    timeout_sec: float
    files: list[tuple[str, Any]] | None = None
    json_body: dict[str, Any] | None = None
    should_poll: bool = True
    upload_profile: Literal["normal", "aggressive"] = "normal"
    image_processing: list[dict[str, Any]] | None = None


class _TuziAsyncVideoProvider(Provider):
    mode_name: str
    enable_download_fallback: bool

    async def generate(self, provider_config: ProviderConfig, request: VideoGenerationRequest) -> dict[str, Any]:
        operation = (string_or_none(request.operation) or string_or_none(request.provider_options.get("operation")) or "generate").lower()
        allow = self.app_config.allow_endpoint_override
        base_url = choose_value(provider_config.base_url, request.provider_options.get("base_url"), allow)
        api_path = choose_value(provider_config.api_path, request.provider_options.get("api_path"), allow)
        query_path = choose_value(string_or_none(provider_config.extra.get("query_path")) or "/v1/videos/{task_id}", request.provider_options.get("query_path"), allow)
        if not base_url or not api_path or not query_path:
            raise ProviderError(code="missing_endpoint", message="Tuzi provider requires base_url, api_path and query_path")

        headers = build_auth_headers(provider_config, request.provider_options)
        submit_url = join_url(base_url, api_path)
        submit_request = _build_submit_request(operation, submit_url, base_url, provider_config, request, "normal")

        resume_task_id, resume_query_endpoint = extract_resume_checkpoint(request)
        if resume_task_id and resume_query_endpoint:
            task_id, query_url = resume_task_id, resume_query_endpoint
            raw_response: dict[str, Any] = {"operation": operation, "resume": True}
            report_provider_progress(request, provider_job_id=task_id, provider_query_endpoint=query_url, provider_status="resuming")
        else:
            submit_json, task_id, query_url = await self._submit_and_checkpoint(submit_request, headers, base_url, query_path, request)
            raw_response = {"operation": operation, "submit": submit_json, "submit_endpoint": submit_request.endpoint}
            if submit_request.image_processing:
                raw_response["image_processing"] = submit_request.image_processing
                raw_response["image_processing_profile"] = submit_request.upload_profile
            if not submit_request.should_poll:
                return {"mode": self.mode_name, "operation": operation, "provider_job_id": task_id, "video_url": find_video_url(submit_json), "raw_response": raw_response}

        timeout_sec, poll_interval_sec = resolve_tuzi_poll_timing(provider_config, request.provider_options, default_poll_interval=5.0)
        try:
            query_json = await self._poll(endpoint=query_url, headers=headers, timeout_sec=timeout_sec, poll_interval_sec=poll_interval_sec, request=request, provider_job_id=task_id)
        except ProviderError as error:
            if request.provider_options.get("__routing") or (resume_task_id and resume_query_endpoint) or not _should_retry_upload_failure(error=error, submit_request=submit_request):
                raise
            retry_req = _build_submit_request(operation, submit_url, base_url, provider_config, request, "aggressive")
            retry_json, retry_id, retry_url = await self._submit_and_checkpoint(retry_req, headers, base_url, query_path, request, previous_error=error)
            raw_response["retry"] = {
                "submit": retry_json,
                "submit_endpoint": retry_req.endpoint,
                "query_endpoint": retry_url,
                "reason": "PUBLIC_ERROR_MINOR_UPLOAD",
                "image_processing_profile": retry_req.upload_profile,
                "image_processing": retry_req.image_processing,
                "previous_task_id": task_id,
                "retry_task_id": retry_id,
            }
            task_id, query_url = retry_id, retry_url
            query_json = await self._poll(endpoint=query_url, headers=headers, timeout_sec=timeout_sec, poll_interval_sec=poll_interval_sec, request=request, provider_job_id=task_id)

        raw_response["query"] = query_json
        raw_response["query_endpoint"] = query_url

        video_url = find_video_url(query_json)
        if not video_url and self.enable_download_fallback and operation in {"generate", "storyboard", "remix"}:
            fallback_url, download_meta = await self._download_fallback(provider_config, request, base_url, task_id, headers)
            if download_meta:
                raw_response["download"] = download_meta
            if fallback_url:
                video_url = fallback_url

        if operation in {"generate", "storyboard", "remix"} and not video_url:
            raise ProviderError(code="missing_video_url", message="Tuzi task completed but no playable video_url was found", raw_error=raw_response)

        return {"mode": self.mode_name, "operation": operation, "provider_job_id": task_id, "video_url": video_url, "raw_response": raw_response}

    async def _submit_and_checkpoint(
        self,
        submit_request: _SubmitRequest,
        headers: dict[str, str],
        base_url: str,
        query_path: str,
        request: VideoGenerationRequest,
        *,
        previous_error: Exception | None = None,
    ) -> tuple[dict[str, Any], str, str | None]:
        submit_json = await self._submit(
            endpoint=submit_request.endpoint,
            headers=headers,
            files=submit_request.files,
            json_body=submit_request.json_body,
            timeout_sec=submit_request.timeout_sec,
        )
        task_id = extract_task_id(submit_json)
        if not task_id:
            msg = "Tuzi retry submit response missing task id" if previous_error else "Tuzi submit response missing task id"
            err = ProviderError(code="missing_provider_job_id", message=msg, raw_error=submit_json)
            if previous_error:
                raise err from previous_error
            raise err
        if not submit_request.should_poll:
            report_provider_progress(request, provider_job_id=task_id, provider_status="submitted")
            return submit_json, task_id, None
        query_url = render_task_url(base_url, query_path, task_id)
        report_provider_progress(request, provider_job_id=task_id, provider_query_endpoint=query_url, provider_status="submitted")
        return submit_json, task_id, query_url

    async def _submit(
        self,
        endpoint: str,
        headers: dict[str, str],
        files: list[tuple[str, Any]] | None,
        json_body: dict[str, Any] | None,
        timeout_sec: float,
    ) -> dict[str, Any]:
        return await tuzi_post(
            self.http_client,
            endpoint=endpoint,
            headers=headers,
            timeout_sec=timeout_sec,
            json_body=json_body,
            files=files,
            request_error_message="Failed to submit request to Tuzi provider",
            http_error_prefix="Tuzi provider returned HTTP",
            invalid_response_message="Tuzi submit response is not a JSON object",
        )

    async def _poll(
        self,
        endpoint: str,
        headers: dict[str, str],
        timeout_sec: float,
        poll_interval_sec: float,
        request: VideoGenerationRequest,
        provider_job_id: str,
    ) -> dict[str, Any]:
        return await tuzi_poll(
            self.http_client,
            endpoint=endpoint,
            headers=headers,
            timeout_sec=timeout_sec,
            poll_interval_sec=poll_interval_sec,
            request=request,
            provider_job_id=provider_job_id,
            is_failure=lambda payload, status: status in {"failed", "error", "canceled", "cancelled", "timeout", "expired"} or payload.get("error") is not None,
            is_success=lambda payload, status: status in {"completed", "succeeded", "success", "done"} or bool(find_video_url(payload)),
            label="Tuzi provider",
        )

    async def _download_fallback(
        self, provider_config: ProviderConfig, request: VideoGenerationRequest, base_url: str, task_id: str, headers: dict[str, str]
    ) -> tuple[str | None, dict[str, Any] | None]:
        download_path = choose_value(
            string_or_none(provider_config.extra.get("download_path")) or "/v1/videos/{task_id}/content",
            request.provider_options.get("download_path"),
            self.app_config.allow_endpoint_override,
        )
        if not download_path:
            return None, None
        endpoint = render_task_url(base_url, download_path, task_id)
        timeout_sec = coerce_positive_float(request.provider_options.get("download_timeout_sec"), 120.0, "download_timeout_sec")
        try:
            response = await self.http_client.get(endpoint, headers=headers, timeout=timeout_sec, follow_redirects=False)
        except Exception as error:
            return None, {"endpoint": endpoint, "error": str(error)}

        meta: dict[str, Any] = {"endpoint": endpoint, "status_code": response.status_code, "content_type": response.headers.get("content-type")}
        if response.status_code >= 400:
            meta["response"] = safe_json(response)
            return None, meta
        if resolved := _extract_download_url(response):
            meta["resolved_video_url"] = resolved
            return resolved, meta
        meta["response"] = safe_json(response)
        return None, meta


class TuziVeoProvider(_TuziAsyncVideoProvider):
    mode_name = "tuzi_veo"
    enable_download_fallback = False


class TuziSoraProvider(_TuziAsyncVideoProvider):
    mode_name = "tuzi_sora"
    enable_download_fallback = True


def _build_submit_request(
    operation: str,
    submit_url: str,
    base_url: str,
    provider_config: ProviderConfig,
    request: VideoGenerationRequest,
    upload_profile: Literal["normal", "aggressive"] = "normal",
) -> _SubmitRequest:
    timeout_sec = coerce_positive_float(request.provider_options.get("submit_timeout_sec"), 120.0, "submit_timeout_sec")
    if operation in {"generate", "storyboard"}:
        form_files, processing = _build_generation_form(request=request, operation=operation, upload_profile=upload_profile)
        return _SubmitRequest(endpoint=submit_url, timeout_sec=timeout_sec, files=form_files, upload_profile=upload_profile, image_processing=processing)
    if operation == "remix":
        source_video_id = string_or_none(request.provider_options.get("source_video_id"))
        if not source_video_id:
            raise ProviderError(code="invalid_provider_option", message="source_video_id is required for remix")
        remix_path = choose_value(string_or_none(provider_config.extra.get("remix_path")) or "/v1/videos/{video_id}/remix", request.provider_options.get("remix_path"), True)
        if not remix_path:
            raise ProviderError(code="missing_endpoint", message="missing remix_path")
        prompt = string_or_none(request.prompt)
        if not prompt:
            raise ProviderError(code="invalid_prompt", message="prompt is required for remix")
        return _SubmitRequest(
            endpoint=render_task_url(base_url, remix_path, source_video_id),
            timeout_sec=timeout_sec,
            json_body={"prompt": prompt, **safe_dict(request.provider_options.get("extra_body"))},
        )
    if operation == "create_character":
        return _SubmitRequest(endpoint=submit_url, timeout_sec=timeout_sec, files=_build_create_character_form(request=request), should_poll=False)
    raise ProviderError(code="unsupported_operation", message=f"Unsupported Tuzi operation: {operation}", raw_error={"operation": operation})


def _build_generation_form(
    request: VideoGenerationRequest, operation: str, upload_profile: Literal["normal", "aggressive"] = "normal"
) -> tuple[list[tuple[str, Any]], list[dict[str, Any]]]:
    model_name = choose_value(request.model, request.provider_options.get("model"), True)
    prompt = string_or_none(request.prompt)
    if not model_name:
        raise ProviderError(code="invalid_model", message="model is required")
    if not prompt:
        raise ProviderError(code="invalid_prompt", message="prompt is required")

    submit_size, target_w, target_h = _resolve_submit_resolution(request.resolution)
    payload: dict[str, Any] = {
        "model": model_name,
        "prompt": prompt,
        "seconds": request.duration_sec if isinstance(request.duration_sec, int) else 10,
        "size": submit_size,
    }
    if (watermark := request.provider_options.get("watermark")) is not None:
        payload["watermark"] = bool(watermark)
    if (character_create := request.provider_options.get("character_create")) is not None:
        payload["character_create"] = bool(character_create)
    elif operation == "storyboard":
        payload["character_create"] = True
    if request.seed is not None:
        payload["seed"] = request.seed
    payload.update(safe_dict(request.provider_options.get("extra_body")))

    form_parts: list[tuple[str, Any]] = []
    append_form_fields(form_parts, payload)

    def _transform(entry: dict[str, Any], content: bytes, filename: str, mime_type: str):
        normalized, meta = _normalize_upload_image(content, filename, mime_type, target_w / target_h, target_w, target_h, upload_profile)
        if normalized is not None:
            filename, content, mime_type = normalized
            if meta is not None:
                meta["field"] = "input_reference"
                for key in ("file_id", "original_name"):
                    if isinstance(entry.get(key), str) and entry[key]:
                        meta[key] = entry[key]
        return filename, content, mime_type, meta

    start_parts, start_meta = collect_file_parts(request.provider_options, "__resolved_start_frame_file_id", "input_reference", single=True, transform=_transform)
    end_parts, end_meta = collect_file_parts(request.provider_options, "__resolved_end_frame_file_id", "input_reference", single=True, transform=_transform)
    if end_parts and not start_parts:
        raise ProviderError(code="invalid_provider_option", message="end_frame_file_id requires start_frame_file_id")

    form_parts.extend(start_parts)
    form_parts.extend(end_parts)
    for reference in normalize_string_list(request.provider_options.get("input_references", request.provider_options.get("input_reference"))):
        form_parts.append(("input_reference", (None, reference)))
    ref_parts, ref_meta = collect_file_parts(request.provider_options, "__resolved_input_reference_file_ids", "input_reference", transform=_transform)
    form_parts.extend(ref_parts)
    return form_parts, [*start_meta, *end_meta, *ref_meta]


def _build_create_character_form(request: VideoGenerationRequest) -> list[tuple[str, tuple[None, str]]]:
    source_task_id = string_or_none(request.provider_options.get("character_from_task"))
    if not source_task_id:
        raise ProviderError(code="invalid_provider_option", message="character_from_task is required for create_character")
    character_model = string_or_none(request.provider_options.get("character_model")) or "sora-2-character"
    if character_model not in {"sora-2-character", "sora-2-pro-character"}:
        raise ProviderError(code="invalid_provider_option", message="character_model must be one of: sora-2-character, sora-2-pro-character")
    payload: dict[str, Any] = {"model": character_model, "character_from_task": source_task_id}
    if (timestamps := request.provider_options.get("character_timestamps")) is not None:
        payload["character_timestamps"] = timestamps
    payload.update(safe_dict(request.provider_options.get("extra_body")))
    parts: list[tuple[str, tuple[None, str]]] = []
    append_form_fields(parts, payload)
    return parts


def _resolve_submit_resolution(raw_resolution: str | None) -> tuple[str, int, int]:
    normalized = str(raw_resolution or "").strip().lower()
    if normalized in {"720x1280", "2160x3840"}:
        return "720x1280", 720, 1280
    if normalized not in {"1280x720", "3840x2160"} and "x" in normalized:
        width_part, _, height_part = normalized.partition("x")
        try:
            width, height = int(width_part.strip()), int(height_part.strip())
            if width > 0 and height > width:
                return "720x1280", 720, 1280
        except (TypeError, ValueError):
            pass
    return "1280x720", 1280, 720


def _should_retry_upload_failure(error: ProviderError, submit_request: _SubmitRequest) -> bool:
    if submit_request.upload_profile == "aggressive" or not submit_request.files or error.code != "provider_job_failed":
        return False
    reason_text = json.dumps(error.raw_error if isinstance(error.raw_error, dict) else {}, ensure_ascii=False).upper()
    return "PUBLIC_ERROR_MINOR_UPLOAD" in reason_text or "UPLOADUSERIMAGE" in reason_text


def _normalize_upload_image(
    content: bytes,
    filename: str,
    mime_type: str,
    target_ratio: float,
    target_w: int,
    target_h: int,
    upload_profile: Literal["normal", "aggressive"],
) -> tuple[tuple[str, bytes, str] | None, dict[str, Any] | None]:
    if not mime_type.lower().startswith("image/"):
        return None, None
    source_bytes = len(content)
    max_bytes = 3_000_000 if upload_profile == "normal" else 1_500_000
    try:
        with Image.open(io.BytesIO(content)) as source:
            image = ImageOps.exif_transpose(source)
            orig_w, orig_h = image.size
            if orig_w <= 0 or orig_h <= 0:
                return None, None
            if image.mode != "RGB":
                image = image.convert("RGB")
            ratio_mismatch = abs((orig_w / orig_h) - target_ratio) > 0.015
            if not (upload_profile == "aggressive" or ratio_mismatch or (orig_w, orig_h) != (target_w, target_h) or source_bytes > max_bytes or mime_type.lower() not in {"image/jpeg", "image/jpg"}):
                return None, None

            resized, padded = False, False
            if ratio_mismatch:
                image, padded, resized = _fit_with_padding(image, target_w, target_h)
            elif image.size != (target_w, target_h):
                image = image.resize((target_w, target_h), Image.Resampling.LANCZOS)
                resized = True

            encoded_bytes, quality_used = _encode_image_with_limit(image, upload_profile, max_bytes)
            base_name = Path(filename).stem.strip() or "image"
            return (f"{base_name}.jpg", encoded_bytes, "image/jpeg"), {
                "profile": upload_profile,
                "original_size": f"{orig_w}x{orig_h}",
                "output_size": f"{image.size[0]}x{image.size[1]}",
                "original_bytes": source_bytes,
                "output_bytes": len(encoded_bytes),
                "cropped": False,
                "padded": padded,
                "resized": resized,
                "quality": quality_used,
            }
    except Exception:
        return None, None


def _fit_with_padding(image: Any, target_w: int, target_h: int) -> tuple[Any, bool, bool]:
    w, h = image.size
    if w <= 0 or h <= 0:
        return image, False, False
    scale = min(target_w / w, target_h / h)
    scaled_size = (max(1, int(round(w * scale))), max(1, int(round(h * scale))))
    resized = scaled_size != image.size
    working = image.resize(scaled_size, Image.Resampling.LANCZOS) if resized else image
    if working.size == (target_w, target_h):
        return working, False, resized
    canvas = Image.new("RGB", (target_w, target_h), color=_estimate_padding_color(working))
    canvas.paste(working, (max(0, (target_w - working.size[0]) // 2), max(0, (target_h - working.size[1]) // 2)))
    return canvas, True, resized


def _estimate_padding_color(image: Any) -> tuple[int, int, int]:
    w, h = image.size
    if w <= 0 or h <= 0:
        return (0, 0, 0)
    pts = [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1), (w // 2, 0), (w // 2, h - 1), (0, h // 2), (w - 1, h // 2)]
    pixels = [p if isinstance(p := image.getpixel(pt), tuple) else (p, p, p) for pt in pts]
    return tuple(int(round(sum(int(px[i if i < len(px) else 0]) for px in pixels) / len(pixels))) for i in range(3))  # type: ignore[return-value]


def _encode_image_with_limit(image: Any, upload_profile: Literal["normal", "aggressive"], max_bytes: int) -> tuple[bytes, int]:
    qualities = [88, 82, 76, 70, 64, 58] if upload_profile == "normal" else [80, 74, 68, 62, 56, 50]
    working, last_data, last_quality = image, b"", qualities[-1]
    for _ in range(4):
        for quality in qualities:
            buf = io.BytesIO()
            working.save(buf, format="JPEG", quality=quality, optimize=True)
            last_data, last_quality = buf.getvalue(), quality
            if len(last_data) <= max_bytes:
                return last_data, quality
        w, h = working.size
        scaled = (max(1, int(round(w * 0.85))), max(1, int(round(h * 0.85))))
        if w < 320 or h < 320 or scaled == working.size:
            break
        working = working.resize(scaled, Image.Resampling.LANCZOS)
    return last_data, last_quality


def _extract_download_url(response: Any) -> str | None:
    location = response.headers.get("location")
    if isinstance(location, str) and location.startswith(("http://", "https://")):
        return location
    if found := find_video_url(safe_json(response)):
        return found
    if "text/plain" in (response.headers.get("content-type") or "").lower():
        text = response.text.strip()
        if text.startswith(("http://", "https://")):
            return text
    return None
