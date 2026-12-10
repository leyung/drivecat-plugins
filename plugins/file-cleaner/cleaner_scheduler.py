"""
定时自动清理调度器（纯标准库实现）。

职责：
  - 按任务配置（interval / daily）判断是否到期
  - 防重入锁保证同一任务不会并发重叠执行
  - 支持 Dry-Run 模拟试跑与真实流式清理，结果写入 CleanerState
"""

import asyncio
from datetime import datetime
import logging
import time
from typing import Any, Callable, Dict, List, Optional, Set

from cleaner_engine import CleanRuleConfig
from cleaner_manager import CleanerManager
from cleaner_state import CleanerState


class CleanerScheduler:
    """定时清理任务调度与执行器。"""

    def __init__(
        self,
        state: CleanerState,
        drive_getter: Callable[[int], Any],
        drives_lister: Optional[Callable[[], List[Dict[str, Any]]]] = None,
        logger: Optional[Any] = None,
    ):
        self._state = state
        self._drive_getter = drive_getter
        self._drives_lister = drives_lister
        self._logger = logger or logging.getLogger(__name__)
        self._lock = asyncio.Lock()
        self._running_task_ids: Set[str] = set()
        self._active_runs: Set[asyncio.Task] = set()
        self._stop_event = asyncio.Event()

    def is_running(self, task_id: str) -> bool:
        return task_id in self._running_task_ids

    @staticmethod
    def is_task_due(task: Dict[str, Any], now_ts: Optional[float] = None) -> bool:
        """判断单个定时任务在给定时间戳是否到期。"""
        if not task.get("enabled"):
            return False

        now = time.time() if now_ts is None else float(now_ts)
        last_run_at = task.get("last_run_at")
        schedule_type = task.get("schedule_type", "interval")

        if schedule_type == "interval":
            interval_min = max(10, int(task.get("interval_minutes") or 1440))
            if last_run_at is None:
                return True
            return (now - float(last_run_at)) >= interval_min * 60

        if schedule_type == "daily":
            daily_time = str(task.get("daily_time") or "03:00")
            try:
                hh_s, mm_s = daily_time.split(":")
                hh, mm = int(hh_s), int(mm_s)
            except (ValueError, AttributeError):
                return False
            now_dt = datetime.fromtimestamp(now)
            today_target = now_dt.replace(
                hour=hh, minute=mm, second=0, microsecond=0
            ).timestamp()
            if now < today_target:
                return False
            if last_run_at is None:
                return True
            return float(last_run_at) < today_target

        return False

    async def tick(self, now_ts: Optional[float] = None) -> List[str]:
        """巡检所有任务，派发到期的定时任务（非阻塞后台执行）。"""
        if self._stop_event.is_set():
            return []

        tasks = await asyncio.to_thread(self._state.list_tasks)
        now = time.time() if now_ts is None else float(now_ts)
        started_ids: List[str] = []

        async with self._lock:
            for task in tasks:
                tid = task.get("id")
                if not tid or tid in self._running_task_ids:
                    continue
                if self.is_task_due(task, now_ts=now):
                    self._running_task_ids.add(tid)
                    run = asyncio.create_task(self._run_scheduled_wrapper(tid))
                    self._active_runs.add(run)
                    run.add_done_callback(self._active_runs.discard)
                    started_ids.append(tid)

        return started_ids

    async def wait_idle(self) -> None:
        """等待当前所有后台派发的巡检任务完成（供测试与优雅停机使用）。"""
        while self._active_runs:
            await asyncio.gather(*list(self._active_runs), return_exceptions=True)

    async def _run_scheduled_wrapper(self, task_id: str) -> None:
        try:
            await self._run_task_body(task_id, trigger="scheduled", dry_run_override=None)
        finally:
            async with self._lock:
                self._running_task_ids.discard(task_id)

    async def run_task(
        self,
        task_id: str,
        trigger: str = "manual_task",
        dry_run_override: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """手动立即触发一个定时任务。"""
        task = await asyncio.to_thread(self._state.get_task, task_id)
        if task is None:
            raise KeyError(f"Task not found: {task_id}")

        async with self._lock:
            if task_id in self._running_task_ids:
                raise RuntimeError("该任务正在执行中，请稍后再试")
            self._running_task_ids.add(task_id)

        try:
            return await self._run_task_body(
                task_id, trigger=trigger, dry_run_override=dry_run_override
            )
        finally:
            async with self._lock:
                self._running_task_ids.discard(task_id)

    async def _resolve_drive_name(self, drive_id: int, fallback: str) -> str:
        if not self._drives_lister:
            return fallback
        drives = await asyncio.to_thread(self._drives_lister)
        if not drives:
            return fallback
        matched = next((d for d in drives if d.get("id") == drive_id), None)
        if matched is None:
            raise RuntimeError(f"网盘配置不存在 (ID={drive_id})")
        if not matched.get("is_active", True):
            raise RuntimeError(f"网盘「{matched.get('name', drive_id)}」当前已禁用")
        return str(matched.get("name") or fallback)

    async def _run_task_body(
        self,
        task_id: str,
        trigger: str,
        dry_run_override: Optional[bool],
    ) -> Dict[str, Any]:
        task = await asyncio.to_thread(self._state.get_task, task_id)
        if task is None:
            raise KeyError(f"Task not found: {task_id}")

        ran_at = time.time()
        effective_dry_run = (
            bool(task.get("dry_run", True))
            if dry_run_override is None
            else bool(dry_run_override)
        )
        drive_id = int(task["drive_config_id"])
        drive_name = str(task.get("drive_name") or f"网盘 #{drive_id}")
        targets = task.get("targets", [])

        scanned_files = 0
        matched_count = 0
        deleted_files = 0
        deleted_dirs = 0
        failed = 0
        skipped = 0
        freed_bytes = 0
        elapsed_ms = 0
        errors: List[Dict[str, Any]] = []
        sample_items: List[Dict[str, Any]] = []
        status = "success"

        try:
            drive_name = await self._resolve_drive_name(drive_id, drive_name)
            drive = await self._drive_getter(drive_id)
            config = CleanRuleConfig.from_dict(task.get("rules"))

            scan_payload = await CleanerManager.scan(
                drive=drive,
                targets=targets,
                config=config,
                stop_event=self._stop_event,
                logger_obj=self._logger,
            )
            summary = scan_payload["summary"]
            matched_files = scan_payload["matched_files"]
            empty_dirs = scan_payload["empty_dirs"]
            scan_errors = scan_payload.get("scan_errors", [])

            scanned_files = summary["scanned_files"]
            matched_count = len(matched_files)
            elapsed_ms = summary["elapsed_ms"]
            for err in scan_errors:
                errors.append({"path": err.get("path", ""), "error": err.get("error", "")})

            if effective_dry_run:
                status = "dry_run" if not scan_errors else "partial_failed"
                for mf in matched_files[:200]:
                    sample_items.append({
                        "kind": "file",
                        "name": mf["name"],
                        "path": mf["path"],
                        "size": mf["size"],
                        "status": "dry_run",
                        "reason": mf.get("reason", ""),
                    })
                freed_bytes = summary["matched_bytes"]
                self._logger.info(
                    f"[Cleaner] 定时任务「{task.get('name', '')}」试跑完成: "
                    f"扫描 {scanned_files} / 命中 {matched_count} ({freed_bytes} bytes)"
                )
            else:
                done_ev: Optional[Dict[str, Any]] = None
                async for ev in CleanerManager.execute_stream(
                    drive=drive,
                    file_items=matched_files,
                    empty_dirs=empty_dirs,
                    delete_empty_dirs=config.delete_empty_dirs,
                    concurrency=int(task.get("concurrency") or 3),
                    pause_ms=int(task.get("pause_ms") if task.get("pause_ms") is not None else 500),
                    stop_event=self._stop_event,
                    logger_obj=self._logger,
                ):
                    if ev.get("type") == "progress":
                        if ev.get("status") == "failed":
                            errors.append({
                                "path": ev.get("path", ""),
                                "error": ev.get("error", "删除失败"),
                            })
                        if len(sample_items) < 200:
                            sample_items.append({
                                "kind": ev.get("kind", "file"),
                                "name": ev.get("name", ""),
                                "path": ev.get("path", ""),
                                "size": ev.get("size", 0),
                                "status": ev.get("status", ""),
                                "error": ev.get("error", ""),
                            })
                    elif ev.get("type") == "done":
                        done_ev = ev

                if done_ev:
                    deleted_files = done_ev["deleted_files"]
                    deleted_dirs = done_ev["deleted_dirs"]
                    failed = done_ev["failed"]
                    skipped = done_ev["skipped"]
                    freed_bytes = done_ev["freed_bytes"]
                    elapsed_ms += done_ev["elapsed_ms"]

                if failed > 0 or scan_errors:
                    status = (
                        "partial_failed"
                        if (deleted_files > 0 or deleted_dirs > 0)
                        else "failed"
                    )
                else:
                    status = "success"
                log_fn = self._logger.warning if status != "success" else self._logger.info
                log_fn(
                    f"[Cleaner] 定时任务「{task.get('name', '')}」完成({status}): "
                    f"删除 {deleted_files} 文件 / {deleted_dirs} 空目录, 失败 {failed}, 释放 {freed_bytes} bytes"
                )

        except Exception as exc:
            self._logger.warning(f"[Cleaner] Scheduled task '{task.get('name')}' failed: {exc}")
            status = "failed"
            failed = max(1, failed)
            errors.append({"path": "", "error": str(exc)})

        run_summary = {
            "dry_run": effective_dry_run,
            "scanned_files": scanned_files,
            "matched_files": matched_count,
            "deleted_files": deleted_files,
            "deleted_dirs": deleted_dirs,
            "failed": failed,
            "skipped": skipped,
            "freed_bytes": freed_bytes,
            "elapsed_ms": elapsed_ms,
        }

        history_record = {
            "task_id": task_id,
            "task_name": task.get("name", ""),
            "trigger": trigger,
            "drive_config_id": drive_id,
            "drive_name": drive_name,
            "targets": targets,
            "dry_run": effective_dry_run,
            "status": status,
            "scanned_files": scanned_files,
            "matched_files": matched_count,
            "deleted_files": deleted_files,
            "deleted_dirs": deleted_dirs,
            "failed": failed,
            "skipped": skipped,
            "freed_bytes": freed_bytes,
            "elapsed_ms": elapsed_ms,
            "errors": errors,
            "sample_items": sample_items,
            "ran_at": ran_at,
        }

        saved_history = await asyncio.to_thread(self._state.append_history, history_record)
        updated_task = await asyncio.to_thread(
            self._state.update_task_run_result, task_id, status, run_summary, ran_at
        )
        return {"task": updated_task, "history": saved_history}

    async def close(self) -> None:
        """停止调度器并等待进行中的任务退出。"""
        self._stop_event.set()
        for run in list(self._active_runs):
            run.cancel()
        if self._active_runs:
            await asyncio.gather(*list(self._active_runs), return_exceptions=True)
