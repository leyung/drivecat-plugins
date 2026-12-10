"""
Emby 媒体库自动刷新插件入口。

监听钩子（沙箱子进程同步执行）：
  after_upload           — 本地监控上传完成
  after_transfer         — 跨盘转存单文件完成（含文件夹转存/同步子任务）
  after_folder_transfer  — 文件夹转存整批完成
  after_sync             — 网盘同步一轮完成

API 端点（挂载于 /api/plugins/{plugin_id}/emby-refresh）：
  GET    /config            — 读取脱敏配置与宿主网盘列表
  POST   /config            — 校验并原子保存配置与映射规则
  POST   /test-connection   — 测试 Emby 服务连通性与 API Key
  POST   /libraries         — 拉取 Emby 媒体库列表及物理路径
  POST   /preview-mapping   — 预览网盘目录到 Emby 路径/媒体库映射结果
  POST   /test-refresh      — 手工立即触发一次 Emby 刷新
  GET    /status            — 查询待处理队列、历史、传输活跃状态与诊断信息
  POST   /retry/{batch_id}  — 重试队列中的异常/退避批次
  POST   /cancel/{batch_id} — 取消待处理批次并归档历史
  POST   /history/clear     — 清空已完成刷新历史
"""

import asyncio
import contextlib
import functools
import json
import logging
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

_plugin_dir = Path(__file__).resolve().parent
_plugin_dir_str = str(_plugin_dir)
if _plugin_dir_str not in sys.path:
    sys.path.insert(0, _plugin_dir_str)

# 热重载时清理本插件旧模块缓存，防止更新后仍运行旧代码
for _name, _module in list(sys.modules.items()):
    _file = getattr(_module, "__file__", None)
    if _name.startswith("emby_") and _file and Path(_file).resolve().parent == _plugin_dir:
        sys.modules.pop(_name, None)

from app.plugin.base import PluginContext, PluginInterface, PluginMeta  # noqa: E402
from emby_client import list_libraries, test_connection  # noqa: E402
from emby_config import (  # noqa: E402
    is_media_file,
    load_config,
    normalize_cloud_path,
    public_config,
    resolve_mapping,
    validate_api_prefix,
    validate_config_payload,
    validate_server_url,
    write_config,
)
from emby_dispatcher import EmbyDispatcher, HostTransferMonitor  # noqa: E402
from emby_state import EmbyState  # noqa: E402


HOOKS = ("after_upload", "after_transfer", "after_folder_transfer", "after_sync")

_active_dispatcher: Optional[EmbyDispatcher] = None


def hook_log(ctx: Any) -> Any:
    """沙箱钩子日志：新版宿主提供 ctx.logger，旧版及本地 DevRT 回退标准库 logging。"""
    return getattr(ctx, "logger", None) or logging.getLogger(__name__)


def capture_hook_event(directory: str, hook_name: str, ctx: Any) -> None:
    """沙箱子进程同步可 pickle 钩子入口：异常全部隔离，绝不阻断宿主传输主流程。"""
    try:
        if _plugin_dir_str not in sys.path:
            sys.path.insert(0, _plugin_dir_str)
        from emby_state import EmbyState as _State

        _State(directory).capture_hook(hook_name, ctx.data if ctx else {})
    except Exception as exc:
        # 只记钩子名和异常类型，避免原始异常中夹带敏感路径或库记录内容
        with contextlib.suppress(Exception):
            hook_log(ctx).warning(
                f"[EmbyRefresh] 事件交接失败（{hook_name}: {type(exc).__name__}），本次传输事件不会触发刷新"
            )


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


async def scheduled_poll() -> None:
    dispatcher = _active_dispatcher
    if dispatcher is not None:
        await dispatcher.run()


def _merge_probe_config(body: Dict[str, Any], saved: Dict[str, Any]) -> Dict[str, Any]:
    """合并未保存的表单连接参数与已保存的 API Key（用于测试连接/拉取媒体库）。"""
    if not isinstance(body, dict):
        raise ValueError("请求体必须是 JSON 对象")

    server_url = validate_server_url(
        body.get("server_url") if body.get("server_url") is not None else saved.get("server_url", "")
    )
    api_prefix = validate_api_prefix(
        body.get("api_prefix") if "api_prefix" in body else saved.get("api_prefix", "/emby")
    )
    auth_mode = str(body.get("auth_mode") or saved.get("auth_mode") or "header").strip().lower()
    if auth_mode not in ("header", "query"):
        raise ValueError("不支持的鉴权方式")

    verify_ssl = bool(body.get("verify_ssl")) if "verify_ssl" in body else bool(saved.get("verify_ssl", True))
    try:
        timeout = int(body.get("timeout_seconds") or saved.get("timeout_seconds") or 15)
    except (TypeError, ValueError):
        raise ValueError("请求超时必须是整数") from None
    timeout = max(1, min(timeout, 60))

    clear_key = bool(body.get("clear_api_key", False))
    raw_key = body.get("api_key")
    if raw_key is not None and not isinstance(raw_key, str):
        raise ValueError("API Key 必须是字符串")
    key_str = (raw_key or "").strip()
    if key_str and any(ord(c) < 32 or ord(c) == 127 for c in key_str):
        raise ValueError("API Key 不能包含控制字符")

    if clear_key:
        api_key = ""
    elif key_str:
        api_key = key_str
    else:
        api_key = str(saved.get("api_key") or "")

    return {
        "server_url": server_url,
        "api_prefix": api_prefix,
        "api_key": api_key,
        "auth_mode": auth_mode,
        "verify_ssl": verify_ssl,
        "timeout_seconds": timeout,
    }


def _save_settings(state: EmbyState, body: Dict[str, Any], now: float) -> Dict[str, Any]:
    with state.connect(write=True) as db:
        previous = state.current(db)
        if now < float(previous.get("changed_at") or 0.0):
            raise ValueError("系统时间发生回退，请恢复时间后再保存配置")
        validated = validate_config_payload(body, previous=previous)
        auth_changed = (
            validated["api_key"],
            validated["auth_mode"],
            validated["server_url"],
            validated["api_prefix"],
        ) != (
            previous.get("api_key", ""),
            previous.get("auth_mode", "header"),
            previous.get("server_url", ""),
            previous.get("api_prefix", "/emby"),
        )
        validated["changed_at"] = now
        validated["revision"] = int(previous.get("revision") or 0) + 1
        validated["auth_revision"] = int(previous.get("auth_revision") or 0) + int(auth_changed)
        write_config(state.directory, validated)
        state.sync_config(db, validated)
        return public_config(validated)


class EmbyRefreshPlugin(PluginInterface):
    """Emby 媒体库自动刷新插件。"""

    def __init__(self):
        manifest = json.loads((_plugin_dir / "manifest.json").read_text(encoding="utf-8"))
        manifest.setdefault("version", "0.0.0")
        self._meta = PluginMeta(**manifest)
        self._context: Optional[PluginContext] = None
        self._state: Optional[EmbyState] = None
        self._dispatcher: Optional[EmbyDispatcher] = None
        self._monitor: Optional[HostTransferMonitor] = None

    def get_meta(self) -> PluginMeta:
        return self._meta

    async def on_load(self, context: PluginContext) -> None:
        global _active_dispatcher
        self._context = context

        directory = context.get_fs().root
        state = await asyncio.to_thread(EmbyState, directory)
        monitor = HostTransferMonitor(context)
        dispatcher = EmbyDispatcher(
            state=state,
            monitor=monitor,
            logger_obj=context.logger,
        )
        self._state = state
        self._monitor = monitor
        self._dispatcher = dispatcher
        _active_dispatcher = dispatcher

        for hook_name in HOOKS:
            context.hooks.register(
                hook_name,
                functools.partial(capture_hook_event, str(directory), hook_name),
                plugin_id=context.plugin_id,
            )

        router = APIRouter(dependencies=_auth_dependencies())

        @router.get("/config")
        async def get_config():
            cfg = await asyncio.to_thread(load_config, directory)
            drives = await asyncio.to_thread(monitor.list_drives)
            return {"config": public_config(cfg), "drives": drives}

        @router.post("/config")
        async def save_config(body: Dict[str, Any]):
            async with dispatcher.lock:
                try:
                    saved = await asyncio.to_thread(_save_settings, state, body, time.time())
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from None
                dispatcher._lib_cache = None
            return {"ok": True, "config": saved}

        @router.post("/test-connection")
        async def api_test_connection(body: Dict[str, Any]):
            saved = await asyncio.to_thread(load_config, directory)
            try:
                probe_cfg = _merge_probe_config(body, saved)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
            if not probe_cfg["server_url"] or not probe_cfg["api_key"]:
                raise HTTPException(422, "请先填写 Emby 服务地址与 API Key")
            res = await test_connection(probe_cfg)
            return {
                "ok": bool(res.ok),
                "info": res.data if isinstance(res.data, dict) else {},
                "http_status": res.http_status,
                "error": res.error,
            }

        @router.post("/libraries")
        async def api_libraries(body: Dict[str, Any]):
            saved = await asyncio.to_thread(load_config, directory)
            try:
                probe_cfg = _merge_probe_config(body, saved)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
            if not probe_cfg["server_url"] or not probe_cfg["api_key"]:
                raise HTTPException(422, "请先填写 Emby 服务地址与 API Key")
            res = await list_libraries(probe_cfg)
            return {
                "ok": bool(res.ok),
                "libraries": res.data if isinstance(res.data, list) else [],
                "http_status": res.http_status,
                "error": res.error,
            }

        @router.post("/preview-mapping")
        async def api_preview_mapping(body: Dict[str, Any]):
            saved = await asyncio.to_thread(load_config, directory)
            try:
                raw_cfg = body.get("config")
                if isinstance(raw_cfg, dict):
                    preview_cfg = validate_config_payload(
                        {**raw_cfg, "enabled": False},
                        previous=saved,
                    )
                else:
                    preview_cfg = saved
                raw_drive = body.get("drive_id")
                drive_id = int(raw_drive) if raw_drive not in (None, "", 0, "0") else None
                cloud_dir = normalize_cloud_path(body.get("cloud_path") or "/", allow_root=True)
                filename = str(body.get("filename") or "").strip()
            except (TypeError, ValueError) as exc:
                raise HTTPException(422, str(exc)) from None

            media_ok = is_media_file(filename, preview_cfg) if filename else True
            matched = resolve_mapping(preview_cfg, drive_id, cloud_dir, filename)
            return {
                "ok": True,
                "media_ok": media_ok,
                "matched": matched,
            }

        @router.post("/test-refresh")
        async def api_test_refresh(body: Dict[str, Any]):
            try:
                return await dispatcher.test_refresh(body)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None

        @router.get("/status")
        async def api_status(
            limit: int = Query(50, ge=1, le=200),
            offset: int = Query(0, ge=0),
        ):
            data = await asyncio.to_thread(state.status, limit, offset)
            data["idle"] = dispatcher.get_idle_status()
            try:
                data["transfer_active"] = await asyncio.to_thread(monitor.active_counts)
            except Exception:
                data["transfer_active"] = {"total": 0, "upload": 0, "transfer": 0, "by_drive": {}}
            return data

        @router.post("/retry/{batch_id}")
        async def api_retry(batch_id: int):
            try:
                await asyncio.to_thread(state.retry, batch_id, time.time())
            except KeyError:
                raise HTTPException(404, "队列记录不存在") from None
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from None
            return {"ok": True}

        @router.post("/cancel/{batch_id}")
        async def api_cancel(batch_id: int):
            try:
                await asyncio.to_thread(state.cancel, batch_id, time.time())
            except KeyError:
                raise HTTPException(404, "队列记录不存在") from None
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from None
            return {"ok": True}

        @router.post("/history/clear")
        async def api_clear_history():
            await asyncio.to_thread(state.clear_history)
            return {"ok": True}

        context.register_router(router, prefix="/emby-refresh", tags=["Emby 媒体库自动刷新"])
        context.register_job(
            "dispatch",
            scheduled_poll,
            trigger_type="interval",
            trigger_args={"seconds": 2},
            name="Emby 媒体库自动刷新",
        )
        context.logger.info("[EmbyRefreshPlugin] Loaded")

    async def on_unload(self) -> None:
        global _active_dispatcher
        if _active_dispatcher is self._dispatcher:
            _active_dispatcher = None
        if self._dispatcher is not None:
            await self._dispatcher.close()
        if self._context:
            self._context.logger.info("[EmbyRefreshPlugin] Unloaded")
        self._context = None
        self._dispatcher = None
        self._monitor = None
        self._state = None
