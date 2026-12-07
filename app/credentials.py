"""Server-owned credential references and the persisted request boundary."""
from __future__ import annotations

import base64
from collections.abc import Iterable
from functools import lru_cache
import os
import re
from typing import Any
from urllib.parse import quote, quote_plus, urlsplit

from app.config import ProviderConfig


class CredentialBoundaryError(ValueError):
    pass


# Only known generation parameters may cross the request persistence boundary.
# In particular, arbitrary headers, transport overrides and extra_body are not
# safe just because their keys do not happen to look like credential names.
_SCALAR_OPTIONS = {
    "background", "character_create", "character_from_task", "character_model",
    "character_timestamps", "end_frame_file_id", "input_fidelity", "mask_file_id",
    "moderation", "n", "orientation_mode", "output_compression", "output_format",
    "poll_interval_sec", "quality", "resolution_tier", "response_format",
    "source_video_id", "start_frame_file_id", "submit_timeout_sec", "timeout_sec",
    "user", "watermark",
}
_PATH_OPTIONS = {"project", "location"}
_LIST_OPTIONS = {"image", "images", "image_file_ids", "input_reference", "input_references", "input_reference_file_ids"}


def validate_provider_options(options: dict[str, Any]) -> None:
    for key, value in options.items():
        if key in _PATH_OPTIONS and isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]+", value):
            continue
        if key in _SCALAR_OPTIONS and (value is None or isinstance(value, (str, int, float, bool))):
            continue
        if key in _LIST_OPTIONS and (value is None or isinstance(value, str) or (
            isinstance(value, list) and all(isinstance(item, str) for item in value)
        )):
            continue
        # Do not echo caller-controlled names or values in diagnostics.
        raise CredentialBoundaryError("Unsupported or unsafe provider option; use server configuration")


def configured_secrets(configs: list[ProviderConfig], extra: str | None = None) -> list[str]:
    secrets = [extra] if extra else []
    for config in configs:
        configured = config.extra.get("api_key")
        environment = os.getenv(config.auth_env) if config.auth_env else None
        secrets.extend(item for item in (configured, environment) if isinstance(item, str) and item)
    secrets.extend([item.strip() for item in secrets if item.strip() != item and item.strip()])
    return list(set(secrets))


def _credential_variants(secret: str) -> set[str]:
    encoded = secret.encode("utf-8")
    standard = base64.b64encode(encoded).decode("ascii")
    urlsafe = base64.urlsafe_b64encode(encoded).decode("ascii")
    return {secret, quote(secret, safe=""), quote_plus(secret, safe=""),
            standard, standard.rstrip("="), urlsafe, urlsafe.rstrip("=")}


def _escape_variant_pattern(variant: str) -> str:
    return re.sub(
        r"%([0-9a-fA-F]{2})",
        lambda match: "%" + "".join(f"[{c.lower()}{c.upper()}]" if c.isalpha() else c for c in match.group(1)),
        re.escape(variant),
    )


@lru_cache(maxsize=128)
def _compiled_redaction(secrets: tuple[str, ...]) -> tuple[re.Pattern[str], int] | None:
    variants = sorted(
        {variant for secret in secrets if secret for variant in _credential_variants(secret)},
        key=lambda item: (len(item), item),
        reverse=True,
    )
    if not variants:
        return None
    min_len = min(len(variant) for variant in variants)
    patterns = list(dict.fromkeys(_escape_variant_pattern(variant) for variant in variants))
    return re.compile("|".join(patterns)), min_len


def reject_configured_secrets(value: Any, configs: list[ProviderConfig], extra: str | None = None) -> None:
    compiled = _compiled_redaction(tuple(sorted(configured_secrets(configs, extra))))
    if compiled is None:
        return
    pattern, min_len = compiled

    def contains(item: Any) -> bool:
        if isinstance(item, str):
            return len(item) >= min_len and pattern.search(item) is not None
        if isinstance(item, list):
            return any(contains(child) for child in item)
        if isinstance(item, dict):
            return any(contains(key) or contains(child) for key, child in item.items())
        return False

    if contains(value):
        raise CredentialBoundaryError("Request must not contain server credentials")


def credential_ref(config: ProviderConfig) -> str | None:
    if config.provider_type in {"tuzi_image", "tuzi_sora", "tuzi_veo"} and config.extra.get("api_key"):
        return f"provider:{config.provider_id}:config"
    if config.auth_env:
        return f"provider:{config.provider_id}:env:{config.auth_env}"
    return None


def validate_credential_ref(config: ProviderConfig, reference: str | None) -> None:
    if reference != credential_ref(config):
        raise CredentialBoundaryError("Credential reference is unavailable or not authorized for this provider")


def resolve_credential(config: ProviderConfig, reference: str | None) -> str | None:
    validate_credential_ref(config, reference)
    if reference is None:
        return None
    if reference.endswith(":config"):
        secret = config.extra.get("api_key")
    else:
        secret = os.getenv(config.auth_env or "")
    if not isinstance(secret, str) or not secret.strip():
        raise CredentialBoundaryError("Configured provider credential is unavailable")
    return secret.strip()


def _origin(url: str) -> tuple[str, str, int | None] | None:
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            return None
        return parsed.scheme, parsed.hostname, parsed.port
    except ValueError:
        return None


def provider_query_url(config: ProviderConfig) -> str | None:
    """Resolve the trusted query template before a potentially billable submit."""
    base = config.base_url or ""
    path = config.extra.get("query_path") or "/v1/videos/{task_id}"
    if not isinstance(path, str) or not _origin(base):
        return None
    target = path if path.startswith(("http://", "https://")) else f"{base.rstrip('/')}/{path.lstrip('/')}"
    try:
        parsed = urlsplit(target)
        if "{" in parsed.netloc or "}" in parsed.netloc:
            return None
        rendered = target.format(task_id="checkpoint", id="checkpoint", video_id="checkpoint")
    except (KeyError, ValueError, IndexError, AttributeError):
        return None
    return rendered if _origin(rendered) else None


def checkpoint_matches_provider(endpoint: str, config: ProviderConfig) -> bool:
    query = provider_query_url(config)
    actual = _origin(endpoint)
    return bool(query and actual and actual in {_origin(config.base_url or ""), _origin(query)})


def redact_credentials(value: Any, secrets: Iterable[str]) -> Any:
    """Remove literal and common encoded forms across all secrets in one traversal."""
    compiled = _compiled_redaction(tuple(sorted({secret for secret in secrets if secret})))
    if compiled is None:
        return value
    pattern, min_len = compiled

    def _redact(item: Any) -> Any:
        if isinstance(item, str):
            return item if len(item) < min_len else pattern.sub("[redacted]", item)
        if isinstance(item, list):
            return [_redact(child) for child in item]
        if isinstance(item, dict):
            return {_redact(key): _redact(val) for key, val in item.items()}
        return item

    return _redact(value)


def redact_credential(value: Any, secret: str | None) -> Any:
    """Remove literal and common encoded forms; arbitrary transformations cannot be detected."""
    return redact_credentials(value, (secret,) if secret else ())
