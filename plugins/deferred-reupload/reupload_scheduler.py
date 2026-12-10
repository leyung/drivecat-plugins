"""
定时自动重传调度器（纯标准库实现）。

职责：
  - 按定时任务配置（daily / interval）判断是否到期
  - 防重入锁保证同一调度规则不会并发重叠执行
  - 支持 Dry-Run 试跑预检与真实批量重传，并自动更新历史与上次结果
"""

import asyncio
from datetime import datetime
import logging
import time
from typing import Any, Dict, List, Optional, Set
import uuid

from reupload_manager import ReuploadManager
from reupload_repo import ReuploadRepository
from reupload_state import ReuploadState


class ReuploadScheduler:
    """暂缓传输定时重传调度器。"""

    def __init__(
        self,
        repo: ReuploadRepository,
        state: ReuploadState,
        manager: ReuploadManager,
        logger: Optional[Any] = None,
    ):
        self._repo = repo
        self._state = state
        self._manager = manager
        self._logger = logger or logging.getLogger(__name__)
        self._lock = asyncio.Lock()
        self._running_ids: Set[str] = set()
        self._active_runs: Set[asyncio.Task] = set()
        self._stop_event = asyncio.Event()

    def is_running(self, schedule_id: str) -> bool:
        return schedule_id in self._running_ids

    @staticmethod
    def is_schedule_due(schedule: Dict[str, Any], now_ts: Optional[float] = None) -> bool:
        """判断单个定时任务在给定时间戳是否到期。"""
        if not schedule.get("enabled"):
            return False

        now = time.time() if now_ts is None else float(now_ts)
        last_run_at = schedule.get("last_run_at")
        schedule_type = schedule.get("schedule_type", "daily")

        if schedule_type == "interval":
            interval_min = max(10, int(schedule.get("interval_minutes") or 60))
            if last_run_at is None:
                return True
            return (now - float(last_run_at)) >= interval_min * 60

        if schedule_type == "daily":
            daily_time = str(schedule.get("daily_time") or "00:05")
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
        """巡检定时任务，异步派发所有到期任务（防重入）。"""
        if self._stop_event.is_set():
            return []

        schedules = await asyncio.to_thread(self._state.list_schedules)
        now = time.time() if now_ts is None else float(now_ts)
        started_ids: List[str] = []

        async with self._lock:
            for sched in schedules:
                sid = sched.get("id")
                if not sid or sid in self._running_ids:
                    continue
                if self.is_schedule_due(sched, now_ts=now):
                    self._running_ids.add(sid)
                    task = asyncio.create_task(self._run_scheduled_wrapper(sid))
                    self._active_runs.add(task)
                    task.add_done_callback(self._active_runs.discard)
                    started_ids.append(sid)

        return started_ids

    async def wait_idle(self) -> None:
        while self._active_runs:
            await asyncio.gather(*list(self._active_runs), return_exceptions=True)

    async def _run_scheduled_wrapper(self, schedule_id: str) -> None:
        try:
            await self._run_body(schedule_id, trigger="scheduled", dry_run_override=None)
        except Exception as exc:
            self._logger.warning(
                f"[DeferredReupload] 定时规则({schedule_id})执行异常({type(exc).__name__}): {exc}"
            )
        finally:
            async with self._lock:
                self._running_ids.discard(schedule_id)

    async def run_schedule(
        self,
        schedule_id: str,
        trigger: str = "manual_schedule",
        dry_run_override: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """手动立即触发一个定时重传任务。"""
        sched = await asyncio.to_thread(self._state.get_schedule, schedule_id)
        if sched is None:
            raise KeyError(f"Schedule not found: {schedule_id}")

        async with self._lock:
            if schedule_id in self._running_ids:
                raise RuntimeError("该定时任务正在执行中，请稍后再试")
            self._running_ids.add(schedule_id)

        try:
            return await self._run_body(
                schedule_id, trigger=trigger, dry_run_override=dry_run_override
            )
        finally:
            async with self._lock:
                self._running_ids.discard(schedule_id)

    async def _run_body(
        self,
        schedule_id: str,
        trigger: str,
        dry_run_override: Optional[bool],
    ) -> Dict[str, Any]:
        sched = await asyncio.to_thread(self._state.get_schedule, schedule_id)
        if sched is None:
            raise KeyError(f"Schedule not found: {schedule_id}")

        ran_at = time.time()
        effective_dry_run = (
            bool(sched.get("dry_run", False))
            if dry_run_override is None
            else bool(dry_run_override)
        )
        mode = str(sched.get("mode") or "direct")
        max_tasks = int(sched.get("max_tasks_per_run") or 0)

        listing = await asyncio.to_thread(
            self._repo.list_deferred_tasks,
            kinds=sched.get("task_types"),
            statuses=sched.get("statuses"),
            drive_ids=sched.get("drive_ids") or None,
            limit=max_tasks if max_tasks > 0 else 10000,
            offset=0,
        )
        items = listing["items"]

        if not items:
            summary = {
                "dry_run": effective_dry_run,
                "mode": mode,
                "total": 0,
                "success": 0,
                "failed": 0,
                "skipped": 0,
                "uploaded_bytes": 0,
                "elapsed_ms": 0,
            }
            history = await asyncio.to_thread(
                self._state.append_history,
                {
                    "id": uuid.uuid4().hex[:12],
                    "trigger": trigger,
                    "schedule_id": schedule_id,
                    "schedule_name": sched.get("name", ""),
                    "mode": mode,
                    "dry_run": effective_dry_run,
                    "status": "dry_run" if effective_dry_run else "success",
                    **summary,
                    "post_action_deleted": 0,
                    "post_action_moved": 0,
                    "errors": [],
                    "sample_items": [],
                    "ran_at": ran_at,
                },
            )
            updated = await asyncio.to_thread(
                self._state.update_schedule_run_result,
                schedule_id,
                history["status"],
                summary,
                ran_at,
            )
            return {"schedule": updated, "history": history}

        if effective_dry_run:
            t0 = time.time()
            preflight_res = await self._manager.preflight(items, mode=mode)
            elapsed_ms = int((time.time() - t0) * 1000)
            ps = preflight_res["summary"]
            status = "dry_run" if ps["unready"] == 0 else "partial_failed"
            errors = [
                {"key": it["key"], "filename": it["filename"], "error": it["reason"]}
                for it in preflight_res["items"]
                if it["status"] == "unready"
            ]
            samples = [
                {
                    "key": it["key"],
                    "kind": it["kind"],
                    "id": it["id"],
                    "filename": it["filename"],
                    "size": it["file_size"],
                    "status": it["status"],
                    "target_drive_name": it.get("target_drive_name", ""),
                    "reason": it.get("reason", ""),
                }
                for it in preflight_res["items"][:200]
            ]
            summary = {
                "dry_run": True,
                "mode": mode,
                "total": ps["total"],
                "ready": ps["ready"],
                "warning": ps["warning"],
                "unready": ps["unready"],
                "skipped": ps["skip"],
                "success": ps["ready"] + ps["warning"],
                "failed": ps["unready"],
                "uploaded_bytes": ps["ready_bytes"],
                "elapsed_ms": elapsed_ms,
            }
            history = await asyncio.to_thread(
                self._state.append_history,
                {
                    "id": uuid.uuid4().hex[:12],
                    "trigger": trigger,
                    "schedule_id": schedule_id,
                    "schedule_name": sched.get("name", ""),
                    "mode": mode,
                    "dry_run": True,
                    "status": status,
                    **summary,
                    "post_action_deleted": 0,
                    "post_action_moved": 0,
                    "errors": errors,
                    "sample_items": samples,
                    "ran_at": ran_at,
                },
            )
            updated = await asyncio.to_thread(
                self._state.update_schedule_run_result,
                schedule_id,
                status,
                summary,
                ran_at,
            )
            log_fn = self._logger.warning if status != "dry_run" else self._logger.info
            log_fn(
                f"[DeferredReupload] 定时规则「{sched.get('name', '')}」试跑完成({status}): "
                f"就绪 {ps['ready'] + ps['warning']} / 未就绪 {ps['unready']}"
            )
            return {"schedule": updated, "history": history}

        # 真实执行（execute_stream 内部已持久化写入 history.json）
        done_ev: Optional[Dict[str, Any]] = None
        async for ev in self._manager.execute_stream(
            items=items,
            mode=mode,
            concurrency=int(sched.get("concurrency") or 2),
            pause_ms=int(sched.get("pause_ms") if sched.get("pause_ms") is not None else 300),
            trigger=trigger,
            stop_event=self._stop_event,
            schedule_id=schedule_id,
            schedule_name=sched.get("name", ""),
        ):
            if ev.get("type") == "done":
                done_ev = ev

        done_ev = done_ev or {}
        failed = int(done_ev.get("failed", 0))
        success = int(done_ev.get("success", 0))
        if done_ev.get("cancelled"):
            status = "cancelled" if success == 0 else "partial_failed"
        elif failed > 0:
            status = "partial_failed" if success > 0 else "failed"
        else:
            status = "success"

        summary = {
            "dry_run": False,
            "mode": mode,
            "total": int(done_ev.get("total", len(items))),
            "success": success,
            "failed": failed,
            "skipped": int(done_ev.get("skipped", 0)),
            "uploaded_bytes": int(done_ev.get("uploaded_bytes", 0)),
            "post_action_deleted": int(done_ev.get("post_action_deleted", 0)),
            "post_action_moved": int(done_ev.get("post_action_moved", 0)),
            "elapsed_ms": int(done_ev.get("elapsed_ms", 0)),
        }
        updated = await asyncio.to_thread(
            self._state.update_schedule_run_result,
            schedule_id,
            status,
            summary,
            ran_at,
        )
        latest_hist = await asyncio.to_thread(self._state.list_history, 1, 0)
        history = (latest_hist.get("items") or [None])[0]
        log_fn = self._logger.warning if failed > 0 else self._logger.info
        log_fn(
            f"[DeferredReupload] 定时规则「{sched.get('name', '')}」执行完成({status}): "
            f"成功 {success} / 失败 {failed} / 跳过 {summary['skipped']}"
        )
        return {"schedule": updated, "history": history}

    async def close(self) -> None:
        self._stop_event.set()
        for task in list(self._active_runs):
            task.cancel()
        if self._active_runs:
            await asyncio.gather(*list(self._active_runs), return_exceptions=True)
