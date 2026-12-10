"""
持久化状态管理（纯标准库实现，原子写入）。

管理插件数据目录（plugin_data/{plugin_id}/）下的 3 个 JSON 文件：
  - templates.json : 已保存的规则模板
  - tasks.json     : 定时自动清理任务配置与最近执行状态
  - history.json   : 手动/定时清理执行历史记录（最多保留 200 条）
"""

import json
import logging
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional
import uuid

from cleaner_engine import CleanRuleConfig


logger = logging.getLogger(__name__)

MAX_HISTORY_RECORDS = 200
MAX_HISTORY_SAMPLES = 200
MAX_HISTORY_ERRORS = 50


def _atomic_write_json(path: Path, data: Any) -> None:
    """使用同目录临时文件 + fsync + os.replace 原子写入 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fp:
            tmp_name = fp.name
            json.dump(data, fp, ensure_ascii=False, indent=2)
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(tmp_name, path)
    finally:
        if tmp_name and os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _read_json(path: Path, default: Any, log_obj: Optional[Any] = None) -> Any:
    """读取 JSON 文件；不存在或损坏时安全回退默认值。"""
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        (log_obj or logger).warning(f"[Cleaner] Failed to read {path.name}, fallback to default: {exc}")
        return default


def _normalize_targets(targets: Any) -> List[Dict[str, str]]:
    if not isinstance(targets, list):
        return []
    result: List[Dict[str, str]] = []
    seen = set()
    for t in targets:
        if not isinstance(t, dict):
            continue
        tid = str(t.get("id", "")).strip()
        if not tid or tid in seen:
            continue
        seen.add(tid)
        name = str(t.get("name") or ("根目录" if tid == "0" else tid))
        path = str(t.get("path") or ("/" if tid == "0" else f"/{name}"))
        result.append({"id": tid, "name": name, "path": path})
    return result


class CleanerState:
    """线程安全的插件状态存储器。"""

    def __init__(self, directory: Any, logger_obj: Optional[Any] = None):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._logger = logger_obj or logger
        self._templates_path = self.directory / "templates.json"
        self._tasks_path = self.directory / "tasks.json"
        self._history_path = self.directory / "history.json"

    # ── 模板 CRUD ──

    def list_templates(self) -> List[Dict[str, Any]]:
        with self._lock:
            data = _read_json(self._templates_path, [], self._logger)
            return data if isinstance(data, list) else []

    def save_template(self, name: str, rules: Dict[str, Any]) -> Dict[str, Any]:
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("模板名称不能为空")
        norm_rules = CleanRuleConfig.from_dict(rules).to_dict()
        item = {"name": clean_name, "rules": norm_rules}
        with self._lock:
            templates = [t for t in self.list_templates() if t.get("name") != clean_name]
            templates.append(item)
            _atomic_write_json(self._templates_path, templates)
        return item

    def delete_template(self, name: str) -> bool:
        with self._lock:
            templates = self.list_templates()
            filtered = [t for t in templates if t.get("name") != name]
            if len(filtered) == len(templates):
                return False
            _atomic_write_json(self._templates_path, filtered)
            return True

    # ── 定时任务 CRUD ──

    def list_tasks(self) -> List[Dict[str, Any]]:
        with self._lock:
            data = _read_json(self._tasks_path, [], self._logger)
            return data if isinstance(data, list) else []

    def get_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            for t in self.list_tasks():
                if t.get("id") == task_id:
                    return dict(t)
            return None

    def upsert_task(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        name = str(payload.get("name") or "").strip()
        if not name:
            raise ValueError("任务名称不能为空")
        drive_config_id = int(payload.get("drive_config_id") or 0)
        if drive_config_id <= 0:
            raise ValueError("请选择有效的网盘")
        targets = _normalize_targets(payload.get("targets"))
        if not targets:
            raise ValueError("请至少选择一个清理目录")

        schedule_type = str(payload.get("schedule_type") or "interval")
        if schedule_type not in ("interval", "daily"):
            raise ValueError("调度类型仅支持 interval 或 daily")

        interval_minutes = max(10, min(43200, int(payload.get("interval_minutes") or 1440)))
        daily_time = str(payload.get("daily_time") or "03:00").strip()
        parts = daily_time.split(":")
        if len(parts) != 2:
            raise ValueError("每日执行时间格式须为 HH:MM")
        try:
            hh, mm = int(parts[0]), int(parts[1])
        except ValueError:
            raise ValueError("每日执行时间格式须为 HH:MM") from None
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError("每日执行时间范围须在 00:00 ~ 23:59")
        daily_time = f"{hh:02d}:{mm:02d}"

        norm_rules = CleanRuleConfig.from_dict(payload.get("rules")).to_dict()
        concurrency = max(1, min(20, int(payload.get("concurrency") or 3)))
        pause_ms = max(0, min(60000, int(payload.get("pause_ms") if payload.get("pause_ms") is not None else 500)))
        now = time.time()

        with self._lock:
            tasks = self.list_tasks()
            task_id = str(payload.get("id") or "").strip()
            existing = next((t for t in tasks if t.get("id") == task_id), None) if task_id else None
            if not task_id:
                task_id = uuid.uuid4().hex[:12]

            record = {
                "id": task_id,
                "name": name,
                "enabled": bool(payload.get("enabled", True)),
                "drive_config_id": drive_config_id,
                "drive_name": str(payload.get("drive_name") or (existing or {}).get("drive_name") or ""),
                "targets": targets,
                "rules": norm_rules,
                "schedule_type": schedule_type,
                "interval_minutes": interval_minutes,
                "daily_time": daily_time,
                "dry_run": bool(payload.get("dry_run", True)),
                "concurrency": concurrency,
                "pause_ms": pause_ms,
                "created_at": (existing or {}).get("created_at", now),
                "updated_at": now,
                "last_run_at": (existing or {}).get("last_run_at"),
                "last_status": (existing or {}).get("last_status"),
                "last_summary": (existing or {}).get("last_summary"),
            }

            new_tasks = [t for t in tasks if t.get("id") != task_id]
            new_tasks.append(record)
            _atomic_write_json(self._tasks_path, new_tasks)
            return dict(record)

    def delete_task(self, task_id: str) -> bool:
        with self._lock:
            tasks = self.list_tasks()
            filtered = [t for t in tasks if t.get("id") != task_id]
            if len(filtered) == len(tasks):
                return False
            _atomic_write_json(self._tasks_path, filtered)
            return True

    def toggle_task(self, task_id: str, enabled: Optional[bool] = None) -> Optional[Dict[str, Any]]:
        with self._lock:
            tasks = self.list_tasks()
            updated = None
            for t in tasks:
                if t.get("id") == task_id:
                    t["enabled"] = (not bool(t.get("enabled"))) if enabled is None else bool(enabled)
                    t["updated_at"] = time.time()
                    updated = dict(t)
                    break
            if updated is None:
                return None
            _atomic_write_json(self._tasks_path, tasks)
            return updated

    def update_task_run_result(
        self,
        task_id: str,
        status: str,
        summary: Dict[str, Any],
        ran_at: float,
    ) -> Optional[Dict[str, Any]]:
        with self._lock:
            tasks = self.list_tasks()
            updated = None
            for t in tasks:
                if t.get("id") == task_id:
                    t["last_run_at"] = ran_at
                    t["last_status"] = status
                    t["last_summary"] = summary
                    updated = dict(t)
                    break
            if updated is None:
                return None
            _atomic_write_json(self._tasks_path, tasks)
            return updated

    # ── 清理历史 ──

    def list_history(self, limit: int = 50, offset: int = 0) -> Dict[str, Any]:
        safe_limit = max(1, min(200, int(limit)))
        safe_offset = max(0, int(offset))
        with self._lock:
            data = _read_json(self._history_path, [], self._logger)
            if not isinstance(data, list):
                data = []
            total = len(data)
            items = data[safe_offset:safe_offset + safe_limit]
            return {"items": items, "total": total}

    def append_history(self, record: Dict[str, Any]) -> Dict[str, Any]:
        item = dict(record)
        item.setdefault("id", uuid.uuid4().hex[:12])
        item.setdefault("ran_at", time.time())
        samples = item.get("sample_items") or []
        if len(samples) > MAX_HISTORY_SAMPLES:
            item["sample_items"] = samples[:MAX_HISTORY_SAMPLES]
        errors = item.get("errors") or []
        if len(errors) > MAX_HISTORY_ERRORS:
            item["errors"] = errors[:MAX_HISTORY_ERRORS]

        with self._lock:
            history = _read_json(self._history_path, [], self._logger)
            if not isinstance(history, list):
                history = []
            history.insert(0, item)
            if len(history) > MAX_HISTORY_RECORDS:
                history = history[:MAX_HISTORY_RECORDS]
            _atomic_write_json(self._history_path, history)
        return item

    def clear_history(self) -> None:
        with self._lock:
            _atomic_write_json(self._history_path, [])
