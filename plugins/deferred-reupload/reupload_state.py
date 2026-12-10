"""
持久化状态管理（纯标准库实现，原子写入）。

管理插件数据目录（plugin_data/{plugin_id}/）下的 3 个 JSON 文件：
  - schedules.json : 定时自动重传任务配置与最近执行结果
  - history.json   : 手动/卡片/定时重传执行历史记录（最多保留 200 条）
  - inflight.json  : 插件直传进行中任务崩溃恢复日志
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

from reupload_repo import DEFERRED_STATUSES, TASK_KINDS


logger = logging.getLogger(__name__)

MAX_HISTORY_RECORDS = 200
MAX_HISTORY_SAMPLES = 200
MAX_HISTORY_ERRORS = 50
VALID_MODES = ("direct", "reset_pending")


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
        (log_obj or logger).warning(f"[DeferredReupload] Failed to read {path.name}, fallback to default: {exc}")
        return default


def _normalize_list(values: Any, allowed: tuple, default_val: tuple, label: str) -> List[str]:
    if values is None:
        return list(default_val)
    if not isinstance(values, (list, tuple, set)):
        raise ValueError(f"{label}格式无效")
    cleaned = []
    for v in values:
        s = str(v).strip()
        if s in allowed and s not in cleaned:
            cleaned.append(s)
    if not cleaned:
        raise ValueError(f"请至少选择一个{label}")
    return cleaned


def _normalize_drive_ids(values: Any) -> List[int]:
    if not values:
        return []
    if not isinstance(values, (list, tuple, set)):
        raise ValueError("网盘 ID 列表格式无效")
    out: List[int] = []
    for v in values:
        try:
            iv = int(v)
        except (TypeError, ValueError):
            continue
        if iv > 0 and iv not in out:
            out.append(iv)
    return out


class ReuploadState:
    """线程安全的插件持久化状态管理器。"""

    def __init__(self, directory: Any, logger_obj: Optional[Any] = None):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._logger = logger_obj or logger
        self._schedules_path = self.directory / "schedules.json"
        self._history_path = self.directory / "history.json"
        self._inflight_path = self.directory / "inflight.json"

    # ── 定时重传任务 CRUD ──

    def list_schedules(self) -> List[Dict[str, Any]]:
        with self._lock:
            data = _read_json(self._schedules_path, [], self._logger)
            return data if isinstance(data, list) else []

    def get_schedule(self, schedule_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            for item in self.list_schedules():
                if item.get("id") == schedule_id:
                    return dict(item)
            return None

    def upsert_schedule(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        name = str(payload.get("name") or "").strip()
        if not name:
            raise ValueError("定时任务名称不能为空")

        task_types = _normalize_list(payload.get("task_types"), TASK_KINDS, TASK_KINDS, "任务类型")
        statuses = _normalize_list(payload.get("statuses"), DEFERRED_STATUSES, DEFERRED_STATUSES, "暂缓状态")
        drive_ids = _normalize_drive_ids(payload.get("drive_ids"))

        mode = str(payload.get("mode") or "direct")
        if mode not in VALID_MODES:
            raise ValueError("执行模式仅支持 direct 或 reset_pending")

        schedule_type = str(payload.get("schedule_type") or "daily")
        if schedule_type not in ("daily", "interval"):
            raise ValueError("调度类型仅支持 daily 或 interval")

        interval_minutes = max(10, min(43200, int(payload.get("interval_minutes") or 60)))
        daily_time = str(payload.get("daily_time") or "00:05").strip()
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

        max_tasks_per_run = max(0, min(10000, int(payload.get("max_tasks_per_run") or 0)))
        concurrency = max(1, min(10, int(payload.get("concurrency") or 2)))
        pause_ms = max(0, min(60000, int(payload.get("pause_ms") if payload.get("pause_ms") is not None else 300)))
        now = time.time()

        with self._lock:
            schedules = self.list_schedules()
            sid = str(payload.get("id") or "").strip()
            existing = next((s for s in schedules if s.get("id") == sid), None) if sid else None
            if not sid:
                sid = uuid.uuid4().hex[:12]

            record = {
                "id": sid,
                "name": name,
                "enabled": bool(payload.get("enabled", True)),
                "task_types": task_types,
                "statuses": statuses,
                "drive_ids": drive_ids,
                "mode": mode,
                "schedule_type": schedule_type,
                "interval_minutes": interval_minutes,
                "daily_time": daily_time,
                "dry_run": bool(payload.get("dry_run", False)),
                "max_tasks_per_run": max_tasks_per_run,
                "concurrency": concurrency,
                "pause_ms": pause_ms,
                "created_at": (existing or {}).get("created_at", now),
                "updated_at": now,
                "last_run_at": (existing or {}).get("last_run_at"),
                "last_status": (existing or {}).get("last_status"),
                "last_summary": (existing or {}).get("last_summary"),
            }

            new_list = [s for s in schedules if s.get("id") != sid]
            new_list.append(record)
            _atomic_write_json(self._schedules_path, new_list)
            return dict(record)

    def delete_schedule(self, schedule_id: str) -> bool:
        with self._lock:
            schedules = self.list_schedules()
            filtered = [s for s in schedules if s.get("id") != schedule_id]
            if len(filtered) == len(schedules):
                return False
            _atomic_write_json(self._schedules_path, filtered)
            return True

    def toggle_schedule(self, schedule_id: str, enabled: Optional[bool] = None) -> Optional[Dict[str, Any]]:
        with self._lock:
            schedules = self.list_schedules()
            updated = None
            for s in schedules:
                if s.get("id") == schedule_id:
                    s["enabled"] = (not bool(s.get("enabled"))) if enabled is None else bool(enabled)
                    s["updated_at"] = time.time()
                    updated = dict(s)
                    break
            if updated is None:
                return None
            _atomic_write_json(self._schedules_path, schedules)
            return updated

    def update_schedule_run_result(
        self,
        schedule_id: str,
        status: str,
        summary: Dict[str, Any],
        ran_at: float,
    ) -> Optional[Dict[str, Any]]:
        with self._lock:
            schedules = self.list_schedules()
            updated = None
            for s in schedules:
                if s.get("id") == schedule_id:
                    s["last_run_at"] = ran_at
                    s["last_status"] = status
                    s["last_summary"] = summary
                    updated = dict(s)
                    break
            if updated is None:
                return None
            _atomic_write_json(self._schedules_path, schedules)
            return updated

    # ── 执行历史 ──

    def list_history(self, limit: int = 50, offset: int = 0) -> Dict[str, Any]:
        safe_limit = max(1, min(200, int(limit)))
        safe_offset = max(0, int(offset))
        with self._lock:
            data = _read_json(self._history_path, [], self._logger)
            if not isinstance(data, list):
                data = []
            return {"items": data[safe_offset:safe_offset + safe_limit], "total": len(data)}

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

    # ── 崩溃恢复日志（inflight.json） ──

    def list_inflight(self) -> List[Dict[str, Any]]:
        with self._lock:
            data = _read_json(self._inflight_path, [], self._logger)
            return data if isinstance(data, list) else []

    def record_inflight(self, kind: str, task_id: int, original_status: str) -> None:
        key = f"{kind}:{task_id}"
        with self._lock:
            items = [i for i in self.list_inflight() if i.get("key") != key]
            items.append({
                "key": key,
                "kind": kind,
                "id": int(task_id),
                "original_status": original_status,
                "started_at": time.time(),
            })
            _atomic_write_json(self._inflight_path, items)

    def clear_inflight(self, kind: str, task_id: int) -> None:
        key = f"{kind}:{task_id}"
        with self._lock:
            items = self.list_inflight()
            filtered = [i for i in items if i.get("key") != key]
            if len(filtered) != len(items):
                _atomic_write_json(self._inflight_path, filtered)
