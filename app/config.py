from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_PROVIDER_KEYS = {"id", "display_name", "type", "enabled", "base_url", "api_path", "auth_env", "models", "supports_custom_endpoint"}


@dataclass(slots=True)
class ProviderModelConfig:
    name: str
    display_name: str
    is_default: bool = False
    extra: dict[str, Any] | None = None


@dataclass(slots=True)
class ProviderConfig:
    provider_id: str
    display_name: str
    provider_type: str
    enabled: bool
    base_url: str | None
    api_path: str | None
    auth_env: str | None
    models: list[ProviderModelConfig]
    supports_custom_endpoint: bool
    extra: dict[str, Any]


@dataclass(slots=True)
class AppConfig:
    provider_config_path: Path
    pricing_config_path: Path
    db_path: Path
    output_dir: Path
    upload_dir: Path
    bearer_token: str | None
    allow_endpoint_override: bool
    max_recent_tasks: int
    max_upload_mb: int

    @property
    def max_upload_bytes(self) -> int:
        return max(1, self.max_upload_mb) * 1024 * 1024


def load_app_config() -> AppConfig:
    return AppConfig(
        provider_config_path=Path(os.getenv("VIDEO_GATEWAY_CONFIG", "config/providers.json")).resolve(),
        pricing_config_path=Path(os.getenv("VIDEO_GATEWAY_PRICING_CONFIG", "config/pricing.json")).resolve(),
        db_path=Path(os.getenv("VIDEO_GATEWAY_DB_PATH", "data/tasks.db")).resolve(),
        output_dir=Path(os.getenv("VIDEO_GATEWAY_OUTPUT_DIR", "data/outputs")).resolve(),
        upload_dir=Path(os.getenv("VIDEO_GATEWAY_UPLOAD_DIR", "data/uploads")).resolve(),
        bearer_token=os.getenv("VIDEO_GATEWAY_BEARER_TOKEN"),
        allow_endpoint_override=os.getenv("VIDEO_GATEWAY_ALLOW_ENDPOINT_OVERRIDE", "true").lower() == "true",
        max_recent_tasks=int(os.getenv("VIDEO_GATEWAY_MAX_RECENT_TASKS", "50")),
        max_upload_mb=int(os.getenv("VIDEO_GATEWAY_MAX_UPLOAD_MB", "10")),
    )


def load_provider_configs(path: Path) -> dict[str, ProviderConfig]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    providers: dict[str, ProviderConfig] = {}
    for raw in payload.get("providers", []):
        models = [
            ProviderModelConfig(
                name=m["name"],
                display_name=m.get("display_name", m["name"]),
                is_default=bool(m.get("default", False)),
                extra={k: v for k, v in m.items() if k not in {"name", "display_name", "default"}},
            )
            for m in raw.get("models", [])
        ]
        providers[raw["id"]] = ProviderConfig(
            provider_id=raw["id"],
            display_name=raw.get("display_name", raw["id"]),
            provider_type=raw["type"],
            enabled=bool(raw.get("enabled", True)),
            base_url=raw.get("base_url"),
            api_path=raw.get("api_path"),
            auth_env=raw.get("auth_env"),
            models=models,
            supports_custom_endpoint=bool(raw.get("supports_custom_endpoint", True)),
            extra={k: v for k, v in raw.items() if k not in _PROVIDER_KEYS},
        )
    return providers
