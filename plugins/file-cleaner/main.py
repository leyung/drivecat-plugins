"""
网盘文件自动清理插件入口。

API 端点（挂载于 /api/plugins/{plugin_id}/cleaner）：
  GET    /drives                 — 列出已启用网盘
  GET    /files                  — 列出指定网盘目录内容
  GET    /presets                — 获取内置清理预设
  POST   /scan                   — 同步扫描并返回清理预览清单
  POST   /scan-stream            — SSE 流式扫描预览
  POST   /execute                — SSE 流式执行删除并记录清理历史
  GET    /templates              — 列出规则模板
  POST   /templates              — 保存/覆盖规则模板
  DELETE /templates/{name:path}  — 删除规则模板
  GET    /tasks                  — 列出定时清理任务
  POST   /tasks                  — 新建或更新定时清理任务
  POST   /tasks/{task_id}/toggle — 启用/停用定时任务
  POST   /tasks/{task_id}/run    — 立即执行（支持 dry_run 模拟试跑）
  DELETE /tasks/{task_id}        — 删除定时任务
  GET    /history                — 分页查询清理历史
  POST   /history/clear          — 清空清理历史
"""

import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

_plugin_dir = Path(__file__).resolve().parent
if str(_plugin_dir) not in sys.path:
    sys.path.insert(0, str(_plugin_dir))

# 热重载时清理本插件旧模块缓存，防止更新后仍运行旧代码
for _name, _module in list(sys.modules.items()):
    _file = getattr(_module, "__file__", None)
    if _name.startswith("cleaner_") and _file and Path(_file).resolve().parent == _plugin_dir:
        sys.modules.pop(_name, None)

from app.plugin.base import PluginContext, PluginInterface, PluginMeta  # noqa: E402
from cleaner_engine import CleanRuleConfig, list_presets  # noqa: E402
from cleaner_manager import CleanerManager  # noqa: E402
from cleaner_scheduler import CleanerScheduler  # noqa: E402
from cleaner_state import CleanerState  # noqa: E402


# APScheduler 持久化任务引用：必须是模块顶层函数，不能绑定插件实例
_active_scheduler: Optional[CleanerScheduler] = None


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


class TargetDirModel(BaseModel):
    id: str
    name: str = ""
    path: str = ""


class ScanRequest(BaseModel):
    drive_config_id: int = Field(..., gt=0)
    targets: List[TargetDirModel] = Field(..., min_length=1)
    rules: Dict[str, Any] = Field(default_factory=dict)
    scan_concurrency: int = Field(default=3, ge=1, le=20)
    scan_pause_ms: int = Field(default=150, ge=0, le=60000)
    max_items: int = Field(default=20000, ge=1, le=100000)


class FileItemModel(BaseModel):
    id: str
    name: str = ""
    path: str = ""
    size: int = Field(default=0, ge=0)


class EmptyDirModel(BaseModel):
    id: str
    name: str = ""
    path: str = ""
    depth: int = 0
    subtree_delete_file_ids: List[str] = Field(default_factory=list)
    child_dir_ids: List[str] = Field(default_factory=list)


class ExecuteRequest(BaseModel):
    drive_config_id: int = Field(..., gt=0)
    drive_name: str = ""
    targets: List[TargetDirModel] = Field(default_factory=list)
    items: List[FileItemModel] = Field(default_factory=list)
    empty_dirs: List[EmptyDirModel] = Field(default_factory=list)
    delete_empty_dirs: bool = False
    concurrency: int = Field(default=3, ge=1, le=20)
    pause_ms: int = Field(default=500, ge=0, le=60000)


class TemplateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    rules: Dict[str, Any] = Field(default_factory=dict)


class TaskUpsertRequest(BaseModel):
    id: Optional[str] = None
    name: str = Field(..., min_length=1, max_length=120)
    enabled: bool = True
    drive_config_id: int = Field(..., gt=0)
    drive_name: str = ""
    targets: List[TargetDirModel] = Field(..., min_length=1)
    rules: Dict[str, Any] = Field(default_factory=dict)
    schedule_type: Literal["interval", "daily"] = "interval"
    interval_minutes: int = Field(default=1440, ge=10, le=43200)
    daily_time: str = Field(default="03:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    dry_run: bool = True
    concurrency: int = Field(default=3, ge=1, le=20)
    pause_ms: int = Field(default=500, ge=0, le=60000)


class TaskToggleRequest(BaseModel):
    enabled: Optional[bool] = None


class TaskRunRequest(BaseModel):
    dry_run: Optional[bool] = None


def _parse_rules_or_422(raw_rules: Dict[str, Any]) -> CleanRuleConfig:
    try:
        return CleanRuleConfig.from_dict(raw_rules)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


# ── 插件主体 ──


class FileCleanerPlugin(PluginInterface):
    """网盘文件自动清理插件。"""

    def __init__(self):
        manifest = json.loads((_plugin_dir / "manifest.json").read_text(encoding="utf-8"))
        manifest.setdefault("version", "0.0.0")
        self._meta = PluginMeta(**manifest)
        self._context: Optional[PluginContext] = None
        self._state: Optional[CleanerState] = None
        self._scheduler: Optional[CleanerScheduler] = None

    def get_meta(self) -> PluginMeta:
        return self._meta

    async def on_load(self, context: PluginContext) -> None:
        global _active_scheduler
        self._context = context

        fs = context.get_fs()
        state = await asyncio.to_thread(CleanerState, fs.root, logger_obj=context.logger)
        scheduler = CleanerScheduler(
            state=state,
            drive_getter=context.get_drive,
            drives_lister=context.list_drives,
            logger=context.logger,
        )
        self._state = state
        self._scheduler = scheduler
        _active_scheduler = scheduler

        router = APIRouter(dependencies=_auth_dependencies())

        # ── 网盘与目录浏览 ──

        @router.get("/drives")
        async def list_drives():
            drives = await asyncio.to_thread(context.list_drives)
            return {"drives": [d for d in drives if d.get("is_active")]}

        @router.get("/files")
        async def list_files(drive_config_id: int, parent_id: str = "0"):
            drive = await context.get_drive(drive_config_id)
            files = await drive.list_files(parent_id)
            return {
                "files": [
                    {
                        "id": f.id,
                        "name": f.name,
                        "is_dir": f.is_dir,
                        "size": getattr(f, "size", 0) or 0,
                    }
                    for f in files
                ]
            }

        @router.get("/presets")
        async def get_presets():
            return {"presets": list_presets()}

        # ── 扫描预览 ──

        @router.post("/scan")
        async def scan_sync(req: ScanRequest):
            config = _parse_rules_or_422(req.rules)
            drive = await context.get_drive(req.drive_config_id)
            targets = [t.model_dump() for t in req.targets]
            return await CleanerManager.scan(
                drive=drive,
                targets=targets,
                config=config,
                scan_concurrency=req.scan_concurrency,
                scan_pause_ms=req.scan_pause_ms,
                max_items=req.max_items,
                logger_obj=context.logger,
            )

        @router.post("/scan-stream")
        async def scan_stream(req: ScanRequest):
            config = _parse_rules_or_422(req.rules)
            drive = await context.get_drive(req.drive_config_id)
            targets = [t.model_dump() for t in req.targets]

            async def sse():
                async for ev in CleanerManager.scan_stream(
                    drive=drive,
                    targets=targets,
                    config=config,
                    scan_concurrency=req.scan_concurrency,
                    scan_pause_ms=req.scan_pause_ms,
                    max_items=req.max_items,
                    logger_obj=context.logger,
                ):
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"

            return StreamingResponse(
                sse(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        # ── 执行清理（SSE + 历史记录） ──

        @router.post("/execute")
        async def execute(req: ExecuteRequest):
            drive = await context.get_drive(req.drive_config_id)
            file_items = [item.model_dump() for item in req.items]
            empty_dirs = [d.model_dump() for d in req.empty_dirs]
            targets = [t.model_dump() for t in req.targets]

            drive_name = req.drive_name
            if not drive_name:
                try:
                    drives = await asyncio.to_thread(context.list_drives)
                    matched = next((d for d in drives if d.get("id") == req.drive_config_id), None)
                    if matched:
                        drive_name = matched.get("name", "")
                except Exception:
                    pass

            async def sse():
                started_at = time.time()
                deleted_files = 0
                deleted_dirs = 0
                failed = 0
                skipped = 0
                freed_bytes = 0
                elapsed_ms = 0
                errors: List[Dict[str, Any]] = []
                sample_items: List[Dict[str, Any]] = []
                seen_start = False
                done_received = False

                try:
                    async for ev in CleanerManager.execute_stream(
                        drive=drive,
                        file_items=file_items,
                        empty_dirs=empty_dirs,
                        delete_empty_dirs=req.delete_empty_dirs,
                        concurrency=req.concurrency,
                        pause_ms=req.pause_ms,
                        logger_obj=context.logger,
                    ):
                        etype = ev.get("type")
                        if etype == "start":
                            seen_start = True
                        elif etype == "progress":
                            st = ev.get("status", "")
                            if st == "success":
                                if ev.get("kind") == "dir":
                                    deleted_dirs += 1
                                else:
                                    deleted_files += 1
                                    freed_bytes += int(ev.get("size") or 0)
                            elif st == "failed":
                                failed += 1
                                errors.append({
                                    "path": ev.get("path", ""),
                                    "error": ev.get("error", "删除失败"),
                                })
                            elif st == "skipped":
                                skipped += 1
                            if len(sample_items) < 200:
                                sample_items.append({
                                    "kind": ev.get("kind", "file"),
                                    "name": ev.get("name", ""),
                                    "path": ev.get("path", ""),
                                    "size": ev.get("size", 0),
                                    "status": st,
                                    "error": ev.get("error", ""),
                                })
                        elif etype == "done":
                            done_received = True
                            deleted_files = ev.get("deleted_files", deleted_files)
                            deleted_dirs = ev.get("deleted_dirs", deleted_dirs)
                            failed = ev.get("failed", failed)
                            skipped = ev.get("skipped", skipped)
                            freed_bytes = ev.get("freed_bytes", freed_bytes)
                            elapsed_ms = ev.get("elapsed_ms", 0)

                        yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                    yield "data: [DONE]\n\n"
                finally:
                    if seen_start:
                        if not done_received:
                            elapsed_ms = int((time.time() - started_at) * 1000)
                        if failed > 0:
                            status = (
                                "partial_failed"
                                if (deleted_files > 0 or deleted_dirs > 0)
                                else "failed"
                            )
                        else:
                            status = "success"
                        await asyncio.to_thread(
                            state.append_history,
                            {
                                "task_id": None,
                                "task_name": "手动清理",
                                "trigger": "manual",
                                "drive_config_id": req.drive_config_id,
                                "drive_name": drive_name or f"网盘 #{req.drive_config_id}",
                                "targets": targets,
                                "dry_run": False,
                                "status": status,
                                "scanned_files": len(file_items),
                                "matched_files": len(file_items),
                                "deleted_files": deleted_files,
                                "deleted_dirs": deleted_dirs,
                                "failed": failed,
                                "skipped": skipped,
                                "freed_bytes": freed_bytes,
                                "elapsed_ms": elapsed_ms,
                                "errors": errors,
                                "sample_items": sample_items,
                                "ran_at": started_at,
                            },
                        )

            return StreamingResponse(
                sse(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        # ── 模板 CRUD ──

        @router.get("/templates")
        async def list_templates():
            templates = await asyncio.to_thread(state.list_templates)
            return {"templates": templates}

        @router.post("/templates")
        async def save_template(req: TemplateRequest):
            try:
                saved = await asyncio.to_thread(state.save_template, req.name, req.rules)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
            return {"ok": True, "template": saved}

        @router.delete("/templates/{name:path}")
        async def delete_template(name: str):
            await asyncio.to_thread(state.delete_template, name)
            return {"ok": True}

        # ── 定时任务 CRUD 与执行 ──

        @router.get("/tasks")
        async def list_tasks():
            tasks = await asyncio.to_thread(state.list_tasks)
            for t in tasks:
                t["running"] = scheduler.is_running(t["id"])
            return {"tasks": tasks}

        @router.post("/tasks")
        async def save_task(req: TaskUpsertRequest):
            payload = req.model_dump()
            if not payload.get("drive_name"):
                try:
                    drives = await asyncio.to_thread(context.list_drives)
                    matched = next(
                        (d for d in drives if d.get("id") == req.drive_config_id),
                        None,
                    )
                    if matched:
                        payload["drive_name"] = matched.get("name", "")
                except Exception:
                    pass
            try:
                task = await asyncio.to_thread(state.upsert_task, payload)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
            task["running"] = scheduler.is_running(task["id"])
            return {"ok": True, "task": task}

        @router.post("/tasks/{task_id}/toggle")
        async def toggle_task(task_id: str, body: Optional[TaskToggleRequest] = None):
            enabled = body.enabled if body else None
            updated = await asyncio.to_thread(state.toggle_task, task_id, enabled)
            if updated is None:
                raise HTTPException(404, "定时任务不存在")
            updated["running"] = scheduler.is_running(task_id)
            return {"ok": True, "task": updated}

        @router.post("/tasks/{task_id}/run")
        async def run_task(task_id: str, body: Optional[TaskRunRequest] = None):
            dry_run = body.dry_run if body else None
            try:
                result = await scheduler.run_task(
                    task_id, trigger="manual_task", dry_run_override=dry_run
                )
            except KeyError:
                raise HTTPException(404, "定时任务不存在") from None
            except RuntimeError as exc:
                raise HTTPException(409, str(exc)) from None
            return {"ok": True, **result}

        @router.delete("/tasks/{task_id}")
        async def delete_task(task_id: str):
            if scheduler.is_running(task_id):
                raise HTTPException(409, "任务正在执行中，无法删除")
            removed = await asyncio.to_thread(state.delete_task, task_id)
            if not removed:
                raise HTTPException(404, "定时任务不存在")
            return {"ok": True}

        # ── 清理历史 ──

        @router.get("/history")
        async def get_history(limit: int = 50, offset: int = 0):
            return await asyncio.to_thread(state.list_history, limit, offset)

        @router.post("/history/clear")
        async def clear_history():
            await asyncio.to_thread(state.clear_history)
            return {"ok": True}

        context.register_router(router, prefix="/cleaner", tags=["文件清理"])
        context.register_job(
            "auto_clean",
            scheduled_tick,
            trigger_type="interval",
            trigger_args={"seconds": 60},
            name="网盘文件定时自动清理",
        )
        context.logger.info("[FileCleanerPlugin] Loaded")

    async def on_unload(self) -> None:
        global _active_scheduler
        if _active_scheduler is self._scheduler:
            _active_scheduler = None
        if self._scheduler is not None:
            await self._scheduler.close()
        if self._context:
            self._context.logger.info("[FileCleanerPlugin] Unloaded")
        self._context = None
        self._scheduler = None
        self._state = None
