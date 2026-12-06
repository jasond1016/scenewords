from __future__ import annotations

from typing import Any

from app.config import ProviderConfig
from app.providers.base import (
    Provider,
    ProviderError,
    build_auth_headers,
    choose_value,
    join_url,
    post_provider_json,
    require_prompt,
    safe_dict,
    string_or_none,
)
from app.schemas import VideoGenerationRequest


class VertexVeoProvider(Provider):
    async def generate(self, provider_config: ProviderConfig, request: VideoGenerationRequest) -> dict[str, Any]:
        prompt = require_prompt(request.prompt)
        base_url = choose_value(provider_config.base_url, request.provider_options.get("base_url"), self.app_config.allow_endpoint_override)
        api_path = choose_value(provider_config.api_path, request.provider_options.get("api_path"), self.app_config.allow_endpoint_override)
        if not base_url or not api_path:
            raise ProviderError(code="missing_endpoint", message="Vertex provider requires both base_url and api_path")

        model_name = string_or_none(request.provider_options.get("model", request.model))
        if not model_name:
            raise ProviderError(code="invalid_model", message="model is required")

        rendered_path = api_path.format(
            model=model_name,
            project=str(request.provider_options.get("project", "PROJECT_ID")),
            location=str(request.provider_options.get("location", "us-central1")),
        )
        parameters: dict[str, Any] = {
            "durationSeconds": request.duration_sec if isinstance(request.duration_sec, int) else 4,
            "fps": request.fps if isinstance(request.fps, int) else 24,
            "resolution": request.resolution or "1280x720",
        }
        if request.negative_prompt:
            parameters["negativePrompt"] = request.negative_prompt
        payload: dict[str, Any] = {
            "instances": [{"prompt": prompt}],
            "parameters": parameters,
            **safe_dict(request.provider_options.get("extra_body")),
        }

        response_json = await post_provider_json(
            self.http_client,
            join_url(base_url, rendered_path),
            headers=build_auth_headers(provider_config, request.provider_options, json_content_type=True),
            payload=payload,
            timeout_sec=float(request.provider_options.get("timeout_sec", 120)),
            request_error_message="Failed to call Vertex Veo endpoint",
            http_error_prefix="Vertex provider returned HTTP",
        )
        return {
            "mode": "vertex_veo",
            "provider_job_id": response_json.get("name") or response_json.get("id"),
            "video_url": None,
            "raw_response": response_json,
        }
