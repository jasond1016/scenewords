from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import app.worker as worker_module
from app.config import AppConfig, load_app_config
from app.db import TaskStore


@dataclass(slots=True)
class PosterBackfillStats:
    scanned: int = 0
    updated: int = 0
    skipped_existing: int = 0
    skipped_missing_video: int = 0
    failed: int = 0


async def backfill_local_video_posters(*, store: TaskStore, output_dir: Path) -> PosterBackfillStats:
    stats = PosterBackfillStats()
    for task in store.list_succeeded_tasks(asset_type="video"):
        stats.scanned += 1
        task_id, result = str(task["task_id"]), task.get("result")
        if not isinstance(result, dict):
            stats.skipped_missing_video += 1
            continue
        if _existing_file(_resolve_task_asset_path(task_id, result.get("local_poster_url"), output_dir)):
            stats.skipped_existing += 1
            continue
        video_path = _resolve_local_video_path(task_id, result, output_dir)
        if video_path is None:
            stats.skipped_missing_video += 1
            continue
        poster_path = await worker_module._create_local_video_poster(video_path)
        if poster_path is None:
            stats.failed += 1
            continue
        store.update_result_payload(task_id, {**result, "local_poster_url": f"/v1/assets/{task_id}/{poster_path.name}"})
        stats.updated += 1
    return stats


async def run_backfill(app_config: AppConfig | None = None) -> PosterBackfillStats:
    cfg = app_config or load_app_config()
    return await backfill_local_video_posters(store=TaskStore(cfg.db_path), output_dir=cfg.output_dir)


def _existing_file(path: Path | None) -> bool:
    return path is not None and path.is_file()


def _resolve_local_video_path(task_id: str, result: dict[str, Any], output_dir: Path) -> Path | None:
    resolved = _resolve_task_asset_path(task_id, result.get("local_video_url"), output_dir)
    if _existing_file(resolved):
        return resolved
    archive_dir = output_dir / "assets" / task_id
    if not archive_dir.is_dir():
        return None
    for pattern in ("video_*.mp4", "video_*.webm", "video_*.mov", "video_*.mpeg"):
        if matches := sorted(archive_dir.glob(pattern)):
            return matches[0]
    return None


def _resolve_task_asset_path(task_id: str, asset_url: Any, output_dir: Path) -> Path | None:
    prefix = f"/v1/assets/{task_id}/"
    if not isinstance(asset_url, str) or not asset_url.startswith(prefix):
        return None
    filename = asset_url[len(prefix):].strip()
    return (output_dir / "assets" / task_id / filename) if filename else None


def main() -> int:
    stats = asyncio.run(run_backfill())
    print(f"Poster backfill complete: scanned={stats.scanned} updated={stats.updated} skipped_existing={stats.skipped_existing} skipped_missing_video={stats.skipped_missing_video} failed={stats.failed}")
    return 0 if stats.failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
