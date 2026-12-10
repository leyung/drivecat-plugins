"""
暂缓传输一键重传插件入口。

API 端点（挂载于 /api/plugins/{plugin_id}/reupload）：
  GET    /summary                       — 暂缓汇总统计与前 4 条预览（仪表盘卡片使用）
  GET    /tasks                         — 分页查询暂缓（quota_pending / deferred）任务列表
  POST   /preflight                     — 只读预检任务就绪状态
  POST   /execute                       — SSE 流式执行重传（direct 直传 / reset_pending 重置）
  POST   /cancel                        — 取消正在执行的重传批次
  GET    /schedules                     — 列出定时重传规则
  POST   /schedules                     — 新建或更新定时重传规则
  POST   /schedules/{schedule_id}/toggle— 启用/停用定时重传规则
  POST   /schedules/{schedule_id}/run   — 立即触发定时规则（支持 dry_run 试跑）
  DELETE /schedules/{schedule_id}       — 删除定时重传规则
  GET    /history                       — 分页查询执行历史
  POST   /history/clear                 — 清空执行历史
"""

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

_plugin_dir = Path(__file__).resolve().parent
if str(_plugin_dir) not in sys.path:
    sys.path.insert(0, str(_plugin_dir))

# 热重载时清理本插件旧模块缓存，防止更新后仍运行旧代码
for _name, _module in list(sys.modules.items()):
    _file = getattr(_module, "__file__", None)
    if _name.startswith("reupload_") and _file and Path(_file).resolve().parent == _plugin_dir:
        sys.modules.pop(_name, None)

from app.plugin.base import PluginContext, PluginInterface, PluginMeta  # noqa: E402
from reupload_manager import ReuploadManager  # noqa: E402
from reupload_repo import DEFERRED_STATUSES, TASK_KINDS, ReuploadRepository  # noqa: E402
from reupload_scheduler import ReuploadScheduler  # noqa: E402
from reupload_state import ReuploadState  # noqa: E402


# APScheduler 持久化引用：必须是模块顶层函数，不能绑定插件实例
_active_scheduler: Optional[ReuploadScheduler] = None


async def scheduled_tick() -> None:
    scheduler = _active_scheduler
    if scheduler is not None:
        await scheduler.tick()


def _auth_dependencies():
    """插件接口的登录校验（插件页面里 SDK 自动带上只能访问本插件的 token）。

    新版宿主在 register_router 时已统一加上同样的校验，这里再挂一次，保证旧版宿主上也不会
    免登录可访问（同一请求里 FastAPI 只执行一次）。DevRT / 单元测试注入的桩宿主没有鉴权层，
    此时不加；真实宿主里导入失败则直接报错，绝不悄悄放开。
    """
    try:
        from app.auth.deps import get_current_user
    except ImportError:
        base = sys.modules.get("app.plugin.base")
        if base is not None and getattr(base, "__name__", "") != "app.plugin.base":
            return []
        raise
    return [Depends(get_current_user)]


# ── API 请求模型 ──


class TaskRef(BaseModel):
    kind: Literal["upload", "transfer"]
    id: int = Field(..., gt=0)


class PreflightRequest(BaseModel):
    items: Optional[List[TaskRef]] = None
    kind: Literal["all", "upload", "transfer"] = "all"
    status: Literal["all", "quota_pending", "deferred"] = "all"
    drive_id: Optional[int] = None
    search: str = ""
    mode: Literal["direct", "reset_pending"] = "direct"


class ExecuteRequest(BaseModel):
    items: Optional[List[TaskRef]] = None
    all_deferred: bool = False
    kind: Literal["all", "upload", "transfer"] = "all"
    status: Literal["all", "quota_pending", "deferred"] = "all"
    drive_id: Optional[int] = None
    search: str = ""
    mode: Literal["direct", "reset_pending"] = "direct"
    concurrency: int = Field(default=2, ge=1, le=10)
    pause_ms: int = Field(default=300, ge=0, le=60000)
    trigger: Literal["manual", "widget"] = "manual"


class CancelRequest(BaseModel):
    run_id: Optional[str] = None


class ScheduleUpsertRequest(BaseModel):
    id: Optional[str] = None
    name: str = Field(..., min_length=1, max_length=120)
    enabled: bool = True
    task_types: List[Literal["upload", "transfer"]] = Field(
        default_factory=lambda: ["upload", "transfer"],
        min_length=1,
    )
    statuses: List[Literal["quota_pending", "deferred"]] = Field(
        default_factory=lambda: ["quota_pending", "deferred"],
        min_length=1,
    )
    drive_ids: List[int] = Field(default_factory=list)
    mode: Literal["direct", "reset_pending"] = "direct"
    schedule_type: Literal["daily", "interval"] = "daily"
    interval_minutes: int = Field(default=60, ge=10, le=43200)
    daily_time: str = Field(default="00:05", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    dry_run: bool = False
    max_tasks_per_run: int = Field(default=0, ge=0, le=10000)
    concurrency: int = Field(default=2, ge=1, le=10)
    pause_ms: int = Field(default=300, ge=0, le=60000)


class ScheduleToggleRequest(BaseModel):
    enabled: Optional[bool] = None


class ScheduleRunRequest(BaseModel):
    dry_run: Optional[bool] = None


def _kinds_filter(kind: str) -> List[str]:
    return list(TASK_KINDS) if kind == "all" else [kind]


def _statuses_filter(status: str) -> List[str]:
    return list(DEFERRED_STATUSES) if status == "all" else [status]


# ── 插件主体 ──


class DeferredReuploadPlugin(PluginInterface):
    """暂缓传输一键重传插件。"""

    def __init__(self):
        manifest = json.loads((_plugin_dir / "manifest.json").read_text(encoding="utf-8"))
        manifest.setdefault("version", "0.0.0")
        self._meta = PluginMeta(**manifest)
        self._context: Optional[PluginContext] = None
        self._state: Optional[ReuploadState] = None
        self._repo: Optional[ReuploadRepository] = None
        self._manager: Optional[ReuploadManager] = None
        self._scheduler: Optional[ReuploadScheduler] = None

    def get_meta(self) -> PluginMeta:
        return self._meta

    async def on_load(self, context: PluginContext) -> None:
        global _active_scheduler
        self._context = context

        fs = context.get_fs()
        state = await asyncio.to_thread(ReuploadState, fs.root, logger_obj=context.logger)
        repo = ReuploadRepository(
            db_getter=context.get_db,
            drives_lister=context.list_drives,
        )
        manager = ReuploadManager(
            repo=repo,
            state=state,
            drive_getter=context.get_drive,
            work_dir=fs.root,
            logger_obj=context.logger,
        )
        scheduler = ReuploadScheduler(
            repo=repo,
            state=state,
            manager=manager,
            logger=context.logger,
        )

        self._state = state
        self._repo = repo
        self._manager = manager
        self._scheduler = scheduler
        _active_scheduler = scheduler

        # 启动维护：清理残留临时目录与上次中断的运行中任务，失败不阻断路由挂载
        try:
            await asyncio.to_thread(manager.cleanup_orphaned_temp_dirs)
            recovered = await asyncio.to_thread(manager.recover_inflight_tasks)
            if recovered:
                context.logger.info(f"[DeferredReupload] 启动恢复 {recovered} 条中断任务")
        except Exception as exc:
            context.logger.warning(f"[DeferredReupload] 启动恢复维护异常（已跳过）: {exc}")

        router = APIRouter(dependencies=_auth_dependencies())

        @router.get("/summary")
        async def get_summary():
            data = await asyncio.to_thread(
                repo.list_deferred_tasks,
                limit=4,
                offset=0,
            )
            return {
                "summary": data["summary"],
                "preview_items": data["items"],
                "drives": data["drives"],
            }

        @router.get("/tasks")
        async def list_tasks(
            kind: Literal["all", "upload", "transfer"] = Query("all"),
            status: Literal["all", "quota_pending", "deferred"] = Query("all"),
            drive_id: Optional[int] = Query(None),
            search: str = Query(""),
            limit: int = Query(200, ge=1, le=1000),
            offset: int = Query(0, ge=0),
            sort_order: Literal["asc", "desc"] = Query("asc"),
        ):
            drive_ids = [drive_id] if drive_id is not None and drive_id > 0 else None
            return await asyncio.to_thread(
                repo.list_deferred_tasks,
                kinds=_kinds_filter(kind),
                statuses=_statuses_filter(status),
                drive_ids=drive_ids,
                search=search,
                limit=limit,
                offset=offset,
                sort_order=sort_order,
            )

        async def _resolve_target_items(
            items: Optional[List[TaskRef]],
            all_deferred: bool,
            kind: str,
            status: str,
            drive_id: Optional[int],
            search: str,
        ) -> List[Dict[str, Any]]:
            if items is not None and not all_deferred:
                return [item.model_dump() for item in items]
            drive_ids = [drive_id] if drive_id is not None and drive_id > 0 else None
            data = await asyncio.to_thread(
                repo.list_deferred_tasks,
                kinds=_kinds_filter(kind),
                statuses=_statuses_filter(status),
                drive_ids=drive_ids,
                search=search,
                limit=10000,
                offset=0,
            )
            return data["items"]

        @router.post("/preflight")
        async def preflight(req: PreflightRequest):
            target_items = await _resolve_target_items(
                req.items,
                req.items is None,
                req.kind,
                req.status,
                req.drive_id,
                req.search,
            )
            return await manager.preflight(target_items, mode=req.mode)

        @router.post("/execute")
        async def execute(req: ExecuteRequest):
            target_items = await _resolve_target_items(
                req.items,
                req.all_deferred or req.items is None,
                req.kind,
                req.status,
                req.drive_id,
                req.search,
            )

            async def sse():
                async for ev in manager.execute_stream(
                    items=target_items,
                    mode=req.mode,
                    concurrency=req.concurrency,
                    pause_ms=req.pause_ms,
                    trigger=req.trigger,
                ):
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"

            return StreamingResponse(
                sse(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        @router.post("/cancel")
        async def cancel(body: Optional[CancelRequest] = None):
            count = manager.cancel_run(body.run_id if body else None)
            return {"ok": True, "cancelled": count}

        # ── 定时任务 CRUD 与执行 ──

        @router.get("/schedules")
        async def list_schedules():
            schedules = await asyncio.to_thread(state.list_schedules)
            for s in schedules:
                s["running"] = scheduler.is_running(s["id"])
            return {"schedules": schedules}

        @router.post("/schedules")
        async def save_schedule(req: ScheduleUpsertRequest):
            try:
                saved = await asyncio.to_thread(state.upsert_schedule, req.model_dump())
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
            saved["running"] = scheduler.is_running(saved["id"])
            return {"ok": True, "schedule": saved}

        @router.post("/schedules/{schedule_id}/toggle")
        async def toggle_schedule(schedule_id: str, body: Optional[ScheduleToggleRequest] = None):
            enabled = body.enabled if body else None
            updated = await asyncio.to_thread(state.toggle_schedule, schedule_id, enabled)
            if updated is None:
                raise HTTPException(404, "定时任务不存在")
            updated["running"] = scheduler.is_running(schedule_id)
            return {"ok": True, "schedule": updated}

        @router.post("/schedules/{schedule_id}/run")
        async def run_schedule(schedule_id: str, body: Optional[ScheduleRunRequest] = None):
            dry_run = body.dry_run if body else None
            try:
                res = await scheduler.run_schedule(
                    schedule_id,
                    trigger="manual_schedule",
                    dry_run_override=dry_run,
                )
            except KeyError:
                raise HTTPException(404, "定时任务不存在") from None
            except RuntimeError as exc:
                raise HTTPException(409, str(exc)) from None
            return {"ok": True, **res}

        @router.delete("/schedules/{schedule_id}")
        async def delete_schedule(schedule_id: str):
            if scheduler.is_running(schedule_id):
                raise HTTPException(409, "定时任务正在执行中，无法删除")
            removed = await asyncio.to_thread(state.delete_schedule, schedule_id)
            if not removed:
                raise HTTPException(404, "定时任务不存在")
            return {"ok": True}

        # ── 执行历史 ──

        @router.get("/history")
        async def get_history(limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
            return await asyncio.to_thread(state.list_history, limit, offset)

        @router.post("/history/clear")
        async def clear_history():
            await asyncio.to_thread(state.clear_history)
            return {"ok": True}

        context.register_router(router, prefix="/reupload", tags=["暂缓重传"])
        context.register_job(
            "auto_reupload",
            scheduled_tick,
            trigger_type="interval",
            trigger_args={"seconds": 60},
            name="暂缓传输定时自动重传",
        )
        context.logger.info("[DeferredReuploadPlugin] Loaded")

    async def on_unload(self) -> None:
        global _active_scheduler
        if _active_scheduler is self._scheduler:
            _active_scheduler = None
        if self._scheduler is not None:
            await self._scheduler.close()
        if self._manager is not None:
            await self._manager.cancel_all_and_wait()
        if self._context:
            self._context.logger.info("[DeferredReuploadPlugin] Unloaded")
        self._context = None
        self._scheduler = None
        self._manager = None
        self._repo = None
        self._state = None
