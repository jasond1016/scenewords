from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path


@dataclass(slots=True)
class PricingEntry:
    provider: str
    model: str
    operation: str | None
    quality: str | None
    resolution: str | None
    duration_sec: int | None
    fixed_cost: float | None
    cost_per_second: float | None
    discount_rate: float | None
    currency: str
    effective_from: str | None


@dataclass(slots=True)
class PricingCatalog:
    mode: str
    currency: str
    pricing_version: str | None
    entries: list[PricingEntry]

    @classmethod
    def load(cls, path: Path) -> "PricingCatalog":
        if not path.exists():
            return cls(mode="local_config", currency="USD", pricing_version=None, entries=[])
        payload = json.loads(path.read_text(encoding="utf-8"))
        default_currency = str(payload.get("currency", "USD")).strip() or "USD"
        entries = [
            PricingEntry(
                provider=str(raw.get("provider", "")).strip(),
                model=str(raw.get("model", "")).strip(),
                operation=_norm_opt(raw.get("operation")),
                quality=_norm_opt(raw.get("quality")),
                resolution=_norm_opt(raw.get("resolution")),
                duration_sec=_norm_num(raw.get("duration_sec"), as_int=True, gt=0),
                fixed_cost=_norm_num(raw.get("fixed_cost"), ge=0),
                cost_per_second=_norm_num(raw.get("cost_per_second"), ge=0),
                discount_rate=_norm_num(raw.get("discount_rate"), gt=0, le=1),
                currency=str(raw.get("currency", default_currency)).strip() or "USD",
                effective_from=_norm_opt(raw.get("effective_from")),
            )
            for raw in payload.get("entries", [])
            if str(raw.get("provider", "")).strip() and str(raw.get("model", "")).strip()
        ]
        return cls(
            mode=str(payload.get("mode", "local_config")).strip() or "local_config",
            currency=default_currency,
            pricing_version=_norm_opt(payload.get("pricing_version")),
            entries=entries,
        )

    def estimate(
        self, *, provider: str, model: str, operation: str | None, duration_sec: int | None,
        resolution: str | None, quality: str | None,
    ) -> tuple[float | None, str | None, str]:
        match = _best_match(self.entries, provider, model, operation, duration_sec, resolution, quality)
        if not match:
            return None, self.currency, "unknown"
        rate = match.discount_rate if match.discount_rate is not None else 1.0
        if match.fixed_cost is not None:
            return round(match.fixed_cost * rate, 6), match.currency, "local_config"
        if duration_sec is None or duration_sec <= 0 or match.cost_per_second is None:
            return None, match.currency, "local_config"
        return round(match.cost_per_second * duration_sec * rate, 6), match.currency, "local_config"


def _best_match(
    entries: list[PricingEntry], provider: str, model: str, operation: str | None,
    duration_sec: int | None, resolution: str | None, quality: str | None,
) -> PricingEntry | None:
    targets = (_norm_opt(operation), _norm_opt(resolution), _norm_opt(quality), duration_sec)
    candidates: list[tuple[int, PricingEntry]] = []
    for entry in entries:
        if entry.provider != provider or entry.model != model:
            continue
        vals = (entry.operation, entry.resolution, entry.quality, entry.duration_sec)
        if any(v is not None and v != t for v, t in zip(vals, targets)):
            continue
        candidates.append((sum(1 for v in vals if v is not None), entry))
    return max(candidates, key=lambda item: item[0])[1] if candidates else None


def _norm_opt(value: object) -> str | None:
    return (str(value).strip() or None) if value is not None else None


def _norm_num(value: object, *, as_int: bool = False, gt: float | None = None, ge: float | None = None, le: float | None = None) -> Any:
    if value is None:
        return None
    try:
        parsed: int | float = int(value) if as_int else float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if (gt is not None and parsed <= gt) or (ge is not None and parsed < ge) or (le is not None and parsed > le):
        return None
    return parsed
