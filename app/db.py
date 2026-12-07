from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY, status TEXT NOT NULL, asset_type TEXT NOT NULL,
    provider TEXT NOT NULL, model TEXT NOT NULL, operation TEXT,
    provider_job_id TEXT, provider_status TEXT, provider_query_endpoint TEXT,
    prompt TEXT NOT NULL, request_json TEXT NOT NULL, result_json TEXT, error_json TEXT,
    estimated_cost REAL, actual_cost REAL, currency TEXT, cost_source TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS task_summaries (
    task_id TEXT PRIMARY KEY,
    result_summary_json TEXT,
    error_summary_json TEXT
);
CREATE TABLE IF NOT EXISTS files (
    file_id TEXT PRIMARY KEY, original_name TEXT NOT NULL, stored_name TEXT NOT NULL,
    mime_type TEXT NOT NULL, size_bytes INTEGER NOT NULL, sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL, last_used_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS subjects (
    subject_id TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL, description TEXT NOT NULL,
    fixed_traits_json TEXT NOT NULL, variable_traits_json TEXT NOT NULL,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS subject_references (
    reference_id TEXT PRIMARY KEY, subject_id TEXT NOT NULL, file_id TEXT NOT NULL,
    role TEXT NOT NULL, is_primary INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
    FOREIGN KEY(subject_id) REFERENCES subjects(subject_id) ON DELETE CASCADE,
    FOREIGN KEY(file_id) REFERENCES files(file_id)
);
CREATE TABLE IF NOT EXISTS scenes (
    scene_id TEXT PRIMARY KEY, title TEXT NOT NULL, description TEXT NOT NULL,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS generations (
    generation_id TEXT PRIMARY KEY, scene_id TEXT NOT NULL, asset_type TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY(scene_id) REFERENCES scenes(scene_id) ON DELETE CASCADE
);
"""

_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_tasks_asset_created ON tasks(asset_type, created_at ASC);
CREATE INDEX IF NOT EXISTS idx_tasks_created ON tasks(created_at ASC);
CREATE INDEX IF NOT EXISTS idx_tasks_active_cover ON tasks(asset_type, created_at ASC, task_id, status) WHERE status IN ('queued', 'running');
CREATE INDEX IF NOT EXISTS idx_tasks_scene_created ON tasks(scene_id, created_at ASC);
CREATE INDEX IF NOT EXISTS idx_tasks_scene_image_succeeded ON tasks(scene_id, created_at DESC, task_id DESC) WHERE asset_type = 'image' AND status = 'succeeded';
CREATE INDEX IF NOT EXISTS idx_tasks_generation ON tasks(generation_id);
CREATE INDEX IF NOT EXISTS idx_generations_scene_created ON generations(scene_id, created_at ASC);
CREATE INDEX IF NOT EXISTS idx_files_sha256 ON files(sha256, created_at DESC, file_id DESC);
CREATE INDEX IF NOT EXISTS idx_subject_refs_subject ON subject_references(subject_id, is_primary DESC, created_at ASC);
CREATE INDEX IF NOT EXISTS idx_scenes_updated ON scenes(updated_at ASC);
"""

_TASK_SELECT = "SELECT t.*, s.title AS scene_title FROM tasks t LEFT JOIN scenes s ON s.scene_id = t.scene_id"
_TASK_SUMMARY_SELECT = (
    "SELECT t.task_id, t.status, t.asset_type, t.provider, t.model, t.operation, "
    "t.provider_job_id, t.provider_status, t.prompt, t.request_json, "
    "ts.result_summary_json AS result_json, ts.error_summary_json AS error_json, "
    "t.estimated_cost, t.actual_cost, t.currency, t.cost_source, "
    "t.scene_id, s.title AS scene_title, t.generation_id, t.parent_task_id, t.version_number, "
    "t.created_at, t.updated_at "
    "FROM tasks t LEFT JOIN scenes s ON s.scene_id = t.scene_id LEFT JOIN task_summaries ts ON ts.task_id = t.task_id"
)
_SCENE_SELECT = (
    "SELECT s.*, "
    "(SELECT COUNT(*) FROM generations g WHERE g.scene_id = s.scene_id) AS generation_count, "
    "(SELECT COUNT(*) FROM tasks t JOIN generations g ON g.generation_id = t.generation_id WHERE g.scene_id = s.scene_id) AS version_count "
    "FROM scenes s"
)
TASK_SUMMARY_RESULT_KEYS = {
    "local_video_url", "video_url", "url", "download_url", "local_image_urls", "image_urls", "image_outputs",
    "image_thumbnails", "image_dimensions",
    "thumbnail_url", "local_thumbnail_url", "poster_url", "local_poster_url", "cover_url", "preview_image_url", "first_frame_url",
}
_EXTRA_TASK_COLUMNS = {
    "asset_type": "TEXT", "operation": "TEXT", "provider_job_id": "TEXT", "provider_status": "TEXT",
    "provider_query_endpoint": "TEXT", "estimated_cost": "REAL", "actual_cost": "REAL",
    "currency": "TEXT", "cost_source": "TEXT", "scene_id": "TEXT", "generation_id": "TEXT",
    "parent_task_id": "TEXT", "version_number": "INTEGER",
}


class TaskStore:
    def __init__(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(str(db_path), check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        self._configure_connection()
        self._init_schema()

    def _configure_connection(self) -> None:
        with self._lock:
            self._connection.execute("PRAGMA journal_mode=WAL")
            self._connection.execute("PRAGMA synchronous=NORMAL")
            self._connection.execute("PRAGMA busy_timeout=5000")
            self._connection.execute("PRAGMA temp_store=MEMORY")
            self._connection.execute("PRAGMA cache_size=-16000")

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def _exec(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        with self._lock:
            cur = self._connection.execute(sql, params)
            self._connection.commit()
            return cur.rowcount

    def _one(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._connection.execute(sql, params).fetchone()

    def _all(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._connection.execute(sql, params).fetchall()

    def _init_schema(self) -> None:
        with self._lock:
            self._connection.executescript(_SCHEMA_SQL)
            existing = {r["name"] for r in self._connection.execute("PRAGMA table_info(tasks)").fetchall()}
            for col, typ in _EXTRA_TASK_COLUMNS.items():
                if col not in existing:
                    self._connection.execute(f"ALTER TABLE tasks ADD COLUMN {col} {typ}")
            self._connection.execute("UPDATE tasks SET asset_type = 'video' WHERE asset_type IS NULL OR asset_type = ''")
            self._connection.executescript(_INDEX_SQL)
            missing_rows = self._connection.execute(
                "SELECT task_id, result_json, error_json FROM tasks "
                "WHERE (result_json IS NOT NULL OR error_json IS NOT NULL) "
                "AND NOT EXISTS (SELECT 1 FROM task_summaries ts WHERE ts.task_id = tasks.task_id)"
            ).fetchall()
            if missing_rows:
                summaries: list[tuple[str, str | None, str | None]] = []
                for row in missing_rows:
                    res_sum = summarize_task_result_payload(json.loads(row["result_json"])) if row["result_json"] else None
                    err_sum = summarize_task_error_payload(json.loads(row["error_json"])) if row["error_json"] else None
                    summaries.append((
                        row["task_id"],
                        _dumps(res_sum) if res_sum is not None else None,
                        _dumps(err_sum) if err_sum is not None else None,
                    ))
                self._connection.executemany(
                    "INSERT OR REPLACE INTO task_summaries (task_id, result_summary_json, error_summary_json) VALUES (?, ?, ?)",
                    summaries,
                )
            self._connection.commit()

    def create_task(
        self, task_id: str, provider: str, model: str, operation: str | None, prompt: str,
        request_payload: dict[str, Any], asset_type: str = "video", estimated_cost: float | None = None,
        currency: str | None = None, cost_source: str | None = None, scene_id: str | None = None,
        generation_id: str | None = None, parent_task_id: str | None = None,
    ) -> dict[str, Any]:
        now_iso = _now_iso()
        with self._lock:
            version_number = None
            if generation_id:
                row = self._connection.execute(
                    "SELECT COALESCE(MAX(version_number), 0) AS current_version FROM tasks WHERE generation_id = ?",
                    (generation_id,),
                ).fetchone()
                version_number = int(row["current_version"] or 0) + 1
            self._connection.execute(
                """INSERT INTO tasks (
                    task_id, status, asset_type, provider, model, operation, prompt, request_json,
                    estimated_cost, currency, cost_source, scene_id, generation_id, parent_task_id,
                    version_number, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (task_id, "queued", asset_type, provider, model, operation, prompt, _dumps(request_payload),
                 estimated_cost, currency, cost_source, scene_id, generation_id, parent_task_id,
                 version_number, now_iso, now_iso),
            )
            if scene_id:
                self._connection.execute("UPDATE scenes SET updated_at = ? WHERE scene_id = ?", (now_iso, scene_id))
            self._connection.commit()
        return self.get_task(task_id)

    def set_status(self, task_id: str, status: str) -> None:
        self._exec("UPDATE tasks SET status = ?, updated_at = ? WHERE task_id = ?", (status, _now_iso(), task_id))

    def update_execution(self, task_id: str, request_payload: dict[str, Any], estimated_cost: float) -> None:
        """Persist the selected attempt before any upstream submission, including its budget reservation."""
        self._exec(
            "UPDATE tasks SET provider = ?, model = ?, request_json = ?, estimated_cost = ?, updated_at = ? WHERE task_id = ?",
            (request_payload["provider"], request_payload["model"], _dumps(request_payload), estimated_cost, _now_iso(), task_id),
        )

    def set_provider_progress(
        self, task_id: str, *, provider_job_id: str | None = None, provider_status: str | None = None,
        provider_query_endpoint: str | None = None, clear_checkpoint: bool = False,
    ) -> None:
        updates = ["provider_job_id = NULL", "provider_query_endpoint = NULL"] if clear_checkpoint else []
        params: list[Any] = []
        for col, val in (("provider_job_id", provider_job_id), ("provider_status", provider_status), ("provider_query_endpoint", provider_query_endpoint)):
            if isinstance(val, str) and val.strip():
                updates.append(f"{col} = ?")
                params.append(val.strip())
        if not updates:
            return
        self._exec(f"UPDATE tasks SET {', '.join(updates)}, updated_at = ? WHERE task_id = ?", (*params, _now_iso(), task_id))

    def set_canceled(self, task_id: str) -> None:
        now_iso = _now_iso()
        with self._lock:
            cur = self._connection.execute(
                "UPDATE tasks SET status = ?, provider_status = ?, error_json = NULL, updated_at = ? WHERE task_id = ?",
                ("canceled", "canceled", now_iso, task_id),
            )
            if cur.rowcount:
                self._connection.execute("UPDATE task_summaries SET error_summary_json = NULL WHERE task_id = ?", (task_id,))
            self._connection.commit()

    def set_result(self, task_id: str, result: dict[str, Any], actual_cost: float | None = None, cost_source: str | None = None) -> None:
        now_iso = _now_iso()
        res_sum = summarize_task_result_payload(result)
        res_sum_json = _dumps(res_sum) if res_sum is not None else None
        with self._lock:
            cur = self._connection.execute(
                "UPDATE tasks SET status = ?, result_json = ?, error_json = NULL, actual_cost = ?, cost_source = COALESCE(?, cost_source), provider_status = ?, updated_at = ? WHERE task_id = ?",
                ("succeeded", _dumps(result), actual_cost, cost_source, "succeeded", now_iso, task_id),
            )
            if cur.rowcount:
                self._connection.execute(
                    "INSERT INTO task_summaries (task_id, result_summary_json, error_summary_json) VALUES (?, ?, NULL) "
                    "ON CONFLICT(task_id) DO UPDATE SET result_summary_json = excluded.result_summary_json, error_summary_json = NULL",
                    (task_id, res_sum_json),
                )
            self._connection.commit()

    def update_result_payload(self, task_id: str, result: dict[str, Any]) -> None:
        now_iso = _now_iso()
        res_sum = summarize_task_result_payload(result)
        res_sum_json = _dumps(res_sum) if res_sum is not None else None
        with self._lock:
            cur = self._connection.execute(
                "UPDATE tasks SET result_json = ?, updated_at = ? WHERE task_id = ?",
                (_dumps(result), now_iso, task_id),
            )
            if not cur.rowcount:
                raise KeyError(task_id)
            self._connection.execute(
                "INSERT INTO task_summaries (task_id, result_summary_json, error_summary_json) VALUES (?, ?, NULL) "
                "ON CONFLICT(task_id) DO UPDATE SET result_summary_json = excluded.result_summary_json",
                (task_id, res_sum_json),
            )
            self._connection.commit()

    def set_error(self, task_id: str, code: str, message: str, raw_error: Any) -> None:
        payload = {"code": code, "message": message, "raw_error": raw_error}
        err_sum = summarize_task_error_payload(payload)
        err_sum_json = _dumps(err_sum) if err_sum is not None else None
        now_iso = _now_iso()
        with self._lock:
            cur = self._connection.execute(
                "UPDATE tasks SET status = ?, provider_status = ?, error_json = ?, updated_at = ? WHERE task_id = ?",
                ("failed", "failed", _dumps(payload), now_iso, task_id),
            )
            if cur.rowcount:
                self._connection.execute(
                    "INSERT INTO task_summaries (task_id, result_summary_json, error_summary_json) VALUES (?, NULL, ?) "
                    "ON CONFLICT(task_id) DO UPDATE SET error_summary_json = excluded.error_summary_json",
                    (task_id, err_sum_json),
                )
            self._connection.commit()

    def get_task(self, task_id: str) -> dict[str, Any]:
        row = self._one(f"{_TASK_SELECT} WHERE t.task_id = ?", (task_id,))
        if row is None:
            raise KeyError(task_id)
        return _row_to_dict(row)

    def delete_task(self, task_id: str) -> None:
        with self._lock:
            row = self._connection.execute("SELECT task_id, scene_id, generation_id FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(task_id)
            self._connection.execute("DELETE FROM task_summaries WHERE task_id = ?", (task_id,))
            self._connection.execute("DELETE FROM tasks WHERE task_id = ?", (task_id,))
            if row["generation_id"] and self._connection.execute("SELECT 1 FROM tasks WHERE generation_id = ? LIMIT 1", (row["generation_id"],)).fetchone() is None:
                self._connection.execute("DELETE FROM generations WHERE generation_id = ?", (row["generation_id"],))
            if row["scene_id"]:
                self._connection.execute("UPDATE scenes SET updated_at = ? WHERE scene_id = ?", (_now_iso(), row["scene_id"]))
            self._connection.commit()

    def _list_tasks_where(
        self, where: str, params: tuple[Any, ...], *, order: str, asset_type: str | None,
        limit: int | None = None, offset: int | None = None, select_sql: str = _TASK_SELECT,
    ) -> list[dict[str, Any]]:
        clauses = [where] if where else []
        args = list(params)
        if asset_type:
            clauses.append("t.asset_type = ?")
            args.append(asset_type)
        sql = f"{select_sql} {'WHERE ' + ' AND '.join(clauses) if clauses else ''} ORDER BY {order}"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            args.extend([limit, max(offset or 0, 0)])
        return [_row_to_dict(row) for row in self._all(sql, tuple(args))]

    def list_tasks(self, limit: int = 20, asset_type: str | None = None, offset: int = 0) -> list[dict[str, Any]]:
        return self._list_tasks_where("", (), order="t.created_at DESC, t.rowid DESC", asset_type=asset_type, limit=limit, offset=offset)

    def list_tasks_summary(self, limit: int = 20, asset_type: str | None = None, offset: int = 0) -> list[dict[str, Any]]:
        return self._list_tasks_where(
            "", (), order="t.created_at DESC, t.rowid DESC", asset_type=asset_type,
            limit=limit, offset=offset, select_sql=_TASK_SUMMARY_SELECT,
        )

    def list_active_queue_entries(self, asset_type: str | None = None) -> list[tuple[str, str]]:
        sql = "SELECT task_id, status FROM tasks WHERE status IN ('queued', 'running')"
        args: list[Any] = []
        if asset_type:
            sql += " AND asset_type = ?"
            args.append(asset_type)
        sql += " ORDER BY created_at ASC"
        return [(row["task_id"], row["status"]) for row in self._all(sql, tuple(args))]

    def list_active_tasks(self, asset_type: str | None = None) -> list[dict[str, Any]]:
        return self._list_tasks_where("t.status IN ('queued', 'running')", (), order="t.created_at ASC", asset_type=asset_type)

    def list_succeeded_tasks(self, asset_type: str | None = None) -> list[dict[str, Any]]:
        return self._list_tasks_where("t.status = 'succeeded'", (), order="t.created_at DESC", asset_type=asset_type)

    def summarize_task_costs(self) -> dict[str, Any]:
        row = self._one(
            """SELECT
                COALESCE(SUM(CASE WHEN status = 'succeeded' AND actual_cost IS NOT NULL THEN actual_cost ELSE 0 END), 0) AS charged_cost_total,
                COALESCE(SUM(CASE WHEN status = 'succeeded' AND actual_cost IS NOT NULL THEN 1 ELSE 0 END), 0) AS charged_task_count,
                COALESCE(SUM(CASE WHEN status IN ('queued', 'running') AND estimated_cost IS NOT NULL THEN estimated_cost ELSE 0 END), 0) AS pending_estimated_cost_total,
                COALESCE(SUM(CASE WHEN status IN ('queued', 'running') AND estimated_cost IS NOT NULL THEN 1 ELSE 0 END), 0) AS pending_estimated_task_count
            FROM tasks"""
        )
        assert row is not None
        return {
            "charged_cost_total": _as_float(row["charged_cost_total"]) or 0.0,
            "charged_task_count": int(row["charged_task_count"] or 0),
            "pending_estimated_cost_total": _as_float(row["pending_estimated_cost_total"]) or 0.0,
            "pending_estimated_task_count": int(row["pending_estimated_task_count"] or 0),
        }

    def create_file(self, file_id: str, original_name: str, stored_name: str, mime_type: str, size_bytes: int, sha256: str) -> dict[str, Any]:
        now_iso = _now_iso()
        self._exec(
            "INSERT INTO files (file_id, original_name, stored_name, mime_type, size_bytes, sha256, created_at, last_used_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (file_id, original_name, stored_name, mime_type, size_bytes, sha256, now_iso, now_iso),
        )
        return self.get_file(file_id)

    def get_file(self, file_id: str) -> dict[str, Any]:
        row = self._one("SELECT * FROM files WHERE file_id = ?", (file_id,))
        if row is None:
            raise KeyError(file_id)
        return _file_row_to_dict(row)

    def touch_file(self, file_id: str) -> None:
        self._exec("UPDATE files SET last_used_at = ? WHERE file_id = ?", (_now_iso(), file_id))

    def find_files_by_sha256(self, sha256: str) -> list[dict[str, Any]]:
        return [_file_row_to_dict(r) for r in self._all("SELECT * FROM files WHERE sha256 = ? ORDER BY created_at DESC, file_id DESC", (sha256,))]

    def list_scene_image_results(self, scene_id: str) -> list[dict[str, Any]]:
        return [_row_to_dict(r) for r in self._all(f"{_TASK_SELECT} WHERE t.scene_id = ? AND t.asset_type = 'image' AND t.status = 'succeeded' ORDER BY t.created_at DESC, t.task_id DESC", (scene_id,))]

    def create_scene(self, *, scene_id: str, title: str, description: str) -> dict[str, Any]:
        now_iso = _now_iso()
        self._exec("INSERT INTO scenes (scene_id, title, description, created_at, updated_at) VALUES (?, ?, ?, ?, ?)", (scene_id, title, description, now_iso, now_iso))
        return self.get_scene(scene_id)

    def get_scene(self, scene_id: str) -> dict[str, Any]:
        row = self._one(f"{_SCENE_SELECT} WHERE s.scene_id = ?", (scene_id,))
        if row is None:
            raise KeyError(scene_id)
        return _scene_row_to_dict(row)

    def list_scenes(self) -> list[dict[str, Any]]:
        return [_scene_row_to_dict(r) for r in self._all(f"{_SCENE_SELECT} ORDER BY s.updated_at DESC, s.rowid DESC")]

    def create_generation(self, *, generation_id: str, scene_id: str, asset_type: str) -> dict[str, Any]:
        now_iso = _now_iso()
        with self._lock:
            if self._connection.execute("SELECT scene_id FROM scenes WHERE scene_id = ?", (scene_id,)).fetchone() is None:
                raise KeyError(scene_id)
            self._connection.execute("INSERT INTO generations (generation_id, scene_id, asset_type, created_at) VALUES (?, ?, ?, ?)", (generation_id, scene_id, asset_type, now_iso))
            self._connection.execute("UPDATE scenes SET updated_at = ? WHERE scene_id = ?", (now_iso, scene_id))
            self._connection.commit()
        return self.get_generation(generation_id)

    def get_generation(self, generation_id: str) -> dict[str, Any]:
        row = self._one("SELECT * FROM generations WHERE generation_id = ?", (generation_id,))
        if row is None:
            raise KeyError(generation_id)
        return dict(row)

    def list_generation_task_ids(self, generation_id: str) -> list[str]:
        with self._lock:
            if self._connection.execute("SELECT generation_id FROM generations WHERE generation_id = ?", (generation_id,)).fetchone() is None:
                raise KeyError(generation_id)
            rows = self._connection.execute("SELECT task_id FROM tasks WHERE generation_id = ? ORDER BY created_at ASC", (generation_id,)).fetchall()
        return [row["task_id"] for row in rows]

    def delete_generation(self, generation_id: str) -> None:
        now_iso = _now_iso()
        with self._lock:
            generation = self._connection.execute("SELECT scene_id FROM generations WHERE generation_id = ?", (generation_id,)).fetchone()
            if generation is None:
                raise KeyError(generation_id)
            self._connection.execute("DELETE FROM task_summaries WHERE task_id IN (SELECT task_id FROM tasks WHERE generation_id = ?)", (generation_id,))
            self._connection.execute("DELETE FROM tasks WHERE generation_id = ?", (generation_id,))
            self._connection.execute("DELETE FROM generations WHERE generation_id = ?", (generation_id,))
            self._connection.execute("UPDATE scenes SET updated_at = ? WHERE scene_id = ?", (now_iso, generation["scene_id"]))
            self._connection.commit()

    def get_scene_generations(self, scene_id: str, *, summary: bool = False) -> list[dict[str, Any]]:
        scene = self.get_scene(scene_id)
        task_sql = (
            "SELECT t.task_id, t.status, t.asset_type, t.provider, t.model, t.operation, "
            "t.provider_job_id, t.provider_status, t.prompt, t.request_json, "
            "ts.result_summary_json AS result_json, "
            "CASE WHEN t.status = 'failed' THEN t.error_json ELSE ts.error_summary_json END AS error_json, "
            "t.estimated_cost, t.actual_cost, t.currency, t.cost_source, "
            "t.scene_id, t.generation_id, t.parent_task_id, t.version_number, "
            "t.created_at, t.updated_at "
            "FROM tasks t LEFT JOIN task_summaries ts ON ts.task_id = t.task_id "
            "WHERE t.scene_id = ? ORDER BY t.created_at ASC"
        ) if summary else "SELECT * FROM tasks WHERE scene_id = ? ORDER BY created_at ASC"
        with self._lock:
            gen_rows = self._connection.execute("SELECT * FROM generations WHERE scene_id = ? ORDER BY created_at ASC", (scene_id,)).fetchall()
            task_rows = self._connection.execute(task_sql, (scene_id,)).fetchall()
        by_gen: dict[str, list[dict[str, Any]]] = {}
        for row in task_rows:
            task = _row_to_dict(row)
            if gid := task.get("generation_id"):
                task["scene_title"] = scene["title"]
                by_gen.setdefault(gid, []).append(task)
        return [
            {"generation_id": r["generation_id"], "asset_type": r["asset_type"], "created_at": _parse_iso(r["created_at"]), "versions": by_gen.get(r["generation_id"], [])}
            for r in gen_rows
        ]

    def create_subject(self, *, subject_id: str, kind: str, name: str, description: str, fixed_traits: list[str], variable_traits: list[str], references: list[dict[str, Any]]) -> dict[str, Any]:
        now_iso = _now_iso()
        with self._lock:
            self._connection.execute(
                "INSERT INTO subjects (subject_id, kind, name, description, fixed_traits_json, variable_traits_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (subject_id, kind, name, description, _dumps(fixed_traits), _dumps(variable_traits), now_iso, now_iso),
            )
            self._replace_subject_references(subject_id, references, now_iso)
            self._connection.commit()
        return self.get_subject(subject_id)

    def update_subject(self, *, subject_id: str, kind: str, name: str, description: str, fixed_traits: list[str], variable_traits: list[str], references: list[dict[str, Any]]) -> dict[str, Any]:
        now_iso = _now_iso()
        with self._lock:
            cur = self._connection.execute(
                "UPDATE subjects SET kind = ?, name = ?, description = ?, fixed_traits_json = ?, variable_traits_json = ?, updated_at = ? WHERE subject_id = ?",
                (kind, name, description, _dumps(fixed_traits), _dumps(variable_traits), now_iso, subject_id),
            )
            if cur.rowcount == 0:
                raise KeyError(subject_id)
            self._connection.execute("DELETE FROM subject_references WHERE subject_id = ?", (subject_id,))
            self._replace_subject_references(subject_id, references, now_iso)
            self._connection.commit()
        return self.get_subject(subject_id)

    def _replace_subject_references(self, subject_id: str, references: list[dict[str, Any]], created_at: str) -> None:
        for ref in references:
            self._connection.execute(
                "INSERT INTO subject_references (reference_id, subject_id, file_id, role, is_primary, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (ref["reference_id"], subject_id, ref["file_id"], ref["role"], 1 if ref.get("is_primary") else 0, created_at),
            )

    def add_subject_reference(self, *, subject_id: str, reference_id: str, file_id: str, role: str, is_primary: bool) -> dict[str, Any]:
        now_iso = _now_iso()
        with self._lock:
            if self._connection.execute("SELECT subject_id FROM subjects WHERE subject_id = ?", (subject_id,)).fetchone() is None:
                raise KeyError(subject_id)
            if is_primary:
                self._connection.execute("UPDATE subject_references SET is_primary = 0 WHERE subject_id = ?", (subject_id,))
            self._connection.execute(
                "INSERT INTO subject_references (reference_id, subject_id, file_id, role, is_primary, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (reference_id, subject_id, file_id, role, 1 if is_primary else 0, now_iso),
            )
            self._connection.execute("UPDATE subjects SET updated_at = ? WHERE subject_id = ?", (now_iso, subject_id))
            self._connection.commit()
        return self.get_subject(subject_id)

    def get_subject(self, subject_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._connection.execute("SELECT * FROM subjects WHERE subject_id = ?", (subject_id,)).fetchone()
            if row is None:
                raise KeyError(subject_id)
            refs = self._connection.execute(
                "SELECT sr.*, f.original_name, f.mime_type FROM subject_references sr JOIN files f ON f.file_id = sr.file_id WHERE sr.subject_id = ? ORDER BY sr.is_primary DESC, sr.created_at ASC",
                (subject_id,),
            ).fetchall()
        return _subject_row_to_dict(row, refs)

    def list_subjects(self) -> list[dict[str, Any]]:
        with self._lock:
            subjects = self._connection.execute("SELECT * FROM subjects ORDER BY updated_at DESC").fetchall()
            refs = self._connection.execute(
                "SELECT sr.*, f.original_name, f.mime_type FROM subject_references sr "
                "JOIN files f ON f.file_id = sr.file_id ORDER BY sr.is_primary DESC, sr.created_at ASC"
            ).fetchall()
        refs_by_subject: dict[str, list[sqlite3.Row]] = {}
        for ref in refs:
            refs_by_subject.setdefault(ref["subject_id"], []).append(ref)
        return [_subject_row_to_dict(row, refs_by_subject.get(row["subject_id"], [])) for row in subjects]

    def delete_subject(self, subject_id: str) -> None:
        with self._lock:
            if self._connection.execute("SELECT subject_id FROM subjects WHERE subject_id = ?", (subject_id,)).fetchone() is None:
                raise KeyError(subject_id)
            self._connection.execute("DELETE FROM subject_references WHERE subject_id = ?", (subject_id,))
            self._connection.execute("DELETE FROM subjects WHERE subject_id = ?", (subject_id,))
            self._connection.commit()


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    return {
        "task_id": d["task_id"],
        "status": d["status"],
        "asset_type": d.get("asset_type") or "video",
        "provider": d["provider"],
        "model": d["model"],
        "operation": d.get("operation"),
        "provider_job_id": d.get("provider_job_id"),
        "provider_status": d.get("provider_status"),
        "provider_query_endpoint": d.get("provider_query_endpoint"),
        "prompt": d["prompt"],
        "request": json.loads(d["request_json"]),
        "result": json.loads(d["result_json"]) if d["result_json"] else None,
        "error": json.loads(d["error_json"]) if d["error_json"] else None,
        "estimated_cost": _as_float(d.get("estimated_cost")),
        "actual_cost": _as_float(d.get("actual_cost")),
        "currency": d.get("currency"),
        "cost_source": d.get("cost_source"),
        "scene_id": d.get("scene_id"),
        "scene_title": d.get("scene_title"),
        "generation_id": d.get("generation_id"),
        "parent_task_id": d.get("parent_task_id"),
        "version_number": d.get("version_number"),
        "created_at": _parse_iso(d["created_at"]),
        "updated_at": _parse_iso(d["updated_at"]),
    }


def _file_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    return {**d, "size_bytes": int(d["size_bytes"]), "created_at": _parse_iso(d["created_at"]), "last_used_at": _parse_iso(d["last_used_at"])}


def _subject_row_to_dict(row: sqlite3.Row, references: list[sqlite3.Row]) -> dict[str, Any]:
    return {
        "subject_id": row["subject_id"], "kind": row["kind"], "name": row["name"], "description": row["description"],
        "fixed_traits": json.loads(row["fixed_traits_json"]), "variable_traits": json.loads(row["variable_traits_json"]),
        "references": [{**dict(r), "is_primary": bool(r["is_primary"])} for r in references],
        "created_at": _parse_iso(row["created_at"]), "updated_at": _parse_iso(row["updated_at"]),
    }


def _scene_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "scene_id": row["scene_id"], "title": row["title"], "description": row["description"],
        "generation_count": int(row["generation_count"] or 0), "version_count": int(row["version_count"] or 0),
        "created_at": _parse_iso(row["created_at"]), "updated_at": _parse_iso(row["updated_at"]),
    }


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _now_iso() -> str:
    return datetime.now(tz=timezone.utc).isoformat()


def _parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _string_or_none(value: Any) -> str | None:
    if isinstance(value, str):
        text = value.strip()
        return text or None
    return None


def summarize_task_result_payload(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    summarized = {k: payload[k] for k in TASK_SUMMARY_RESULT_KEYS if payload.get(k) is not None}
    if isinstance(images := payload.get("images"), list):
        lw = [{k: t for k in ("url", "download_url") if (t := _string_or_none(item.get(k)))} for item in images if isinstance(item, dict)]
        lw = [e for e in lw if e]
        if lw:
            summarized["images"] = lw
    return summarized or None


def summarize_task_error_payload(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    return {k: payload[k] for k in ("code", "message") if payload.get(k) is not None} or None


def _as_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
