from __future__ import annotations

from typing import Any

from app.config import ProviderConfig
from app.providers.base import (
    Provider,
    ProviderError,
    build_auth_headers,
    choose_value,
    find_video_url,
    join_url,
    post_provider_json,
    require_prompt,
    safe_dict,
)
from app.schemas import VideoGenerationRequest


class OpenAICompatibleProvider(Provider):
    async def generate(self, provider_config: ProviderConfig, request: VideoGenerationRequest) -> dict[str, Any]:
        prompt = require_prompt(request.prompt)
        base_url = choose_value(provider_config.base_url, request.provider_options.get("base_url"), self.app_config.allow_endpoint_override)
        api_path = choose_value(provider_config.api_path, request.provider_options.get("api_path"), self.app_config.allow_endpoint_override)
        model_name = choose_value(request.model, request.provider_options.get("model"), True)
        if not base_url or not api_path:
            raise ProviderError(code="missing_endpoint", message="Provider requires both base_url and api_path")

        payload: dict[str, Any] = {
            "model": model_name,
            "prompt": prompt,
            "duration": request.duration_sec if isinstance(request.duration_sec, int) else 4,
            "resolution": request.resolution or "1280x720",
            "fps": request.fps if isinstance(request.fps, int) else 24,
            "seed": request.seed,
            **({"negative_prompt": request.negative_prompt} if request.negative_prompt else {}),
            **safe_dict(request.provider_options.get("extra_body")),
        }
        payload = {key: value for key, value in payload.items() if value is not None}

        response_json = await post_provider_json(
            self.http_client,
            join_url(base_url, api_path),
            headers=build_auth_headers(provider_config, request.provider_options, json_content_type=True),
            payload=payload,
            timeout_sec=float(request.provider_options.get("timeout_sec", 120)),
            request_error_message=f"Request failed for provider {provider_config.provider_id}",
            http_error_prefix="Provider returned HTTP",
        )
        return {
            "mode": "openai_compatible",
            "provider_job_id": response_json.get("id"),
            "video_url": find_video_url(response_json),
            "raw_response": response_json,
        }
