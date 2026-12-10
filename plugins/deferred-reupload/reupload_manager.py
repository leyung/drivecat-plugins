"""
暂缓任务预检与重传执行管理器（纯标准库实现）。

核心能力：
  1. 只读预检（preflight）：检查任务状态、目标/源网盘启用与连通性、本地文件/远端源文件存在性、
     大小变动与归档目录合法性；零数据库写入、零远程目录创建。
  2. 插件直传（direct）：通过 DriveProxy 直接上传（本地上传直传 / 跨盘转存通过插件隔离临时目录
     先下载后上传），支持字节级进度流式推送、并发控制、失败恢复与崩溃恢复（inflight.json）。
  3. 严格执行 WatchRule.post_action（keep / delete / move），具备多目标兄弟任务防护与
     路径越界/文件替换检查。
  4. 重置为 pending（reset_pending）：仅重置任务状态与错误标记，交由 DriveCat 宿主队列调度。
"""

import asyncio
import logging
import os
from pathlib import Path
import shutil
import threading
import time
from typing import Any, AsyncIterator, Callable, Dict, List, Optional, Set, Tuple
import uuid

from reupload_repo import DEFERRED_STATUSES, ReuploadRepository, normalize_posix_path
from reupload_state import ReuploadState


logger = logging.getLogger(__name__)


def _safe_stat_file(path_str: str) -> Tuple[bool, Optional[os.stat_result], str]:
    """检查本地文件路径是否为可读常规文件。"""
    if not path_str:
        return (False, None, "本地文件路径为空")
    p = Path(path_str)
    if not p.exists():
        return (False, None, f"本地文件不存在: {path_str}")
    if not p.is_file():
        return (False, None, f"本地路径不是文件: {path_str}")
    try:
        st = p.stat()
        with open(p, "rb"):
            pass
    except OSError as exc:
        return (False, None, f"本地文件不可读: {exc}")
    return (True, st, "")


class ReuploadManager:
    """暂缓任务预检、直传、重置与并发调度管理器。"""

    def __init__(
        self,
        repo: ReuploadRepository,
        state: ReuploadState,
        drive_getter: Callable[[int], Any],
        work_dir: Any,
        logger_obj: Optional[Any] = None,
    ):
        self._repo = repo
        self._state = state
        self._drive_getter = drive_getter
        self._work_dir = Path(work_dir)
        self._tmp_root = self._work_dir / "tmp"
        self._logger = logger_obj or logger
        self._active_lock = asyncio.Lock()
        self._active_task_keys: Set[str] = set()
        self._active_runs: Dict[str, asyncio.Event] = {}

    def cleanup_orphaned_temp_dirs(self) -> int:
        """清理历史遗留的跨盘转存临时目录。"""
        if not self._tmp_root.exists():
            return 0
        removed = 0
        for child in list(self._tmp_root.iterdir()):
            try:
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)
                removed += 1
            except OSError:
                pass
        return removed

    def recover_inflight_tasks(self) -> int:
        """启动时恢复上次异常中断仍停留在 `running` 的任务，不增加重试计数。"""
        entries = self._state.list_inflight()
        recovered = 0
        for item in entries:
            kind = item.get("kind")
            task_id = item.get("id")
            orig = item.get("original_status") or "quota_pending"
            if kind in ("upload", "transfer") and isinstance(task_id, int):
                try:
                    self._repo.restore_after_failure(
                        kind,
                        task_id,
                        orig,
                        "插件重启恢复：上次重传未完成，已恢复暂缓状态",
                        increment_retry=False,
                    )
                    recovered += 1
                except Exception as exc:
                    self._logger.warning(f"[DeferredReupload] 恢复任务 {kind}:{task_id} 失败: {exc}")
                finally:
                    self._state.clear_inflight(kind, task_id)
        return recovered

    def cancel_run(self, run_id: Optional[str] = None) -> int:
        """取消指定批次或全部正在执行的重传任务。"""
        count = 0
        if run_id:
            ev = self._active_runs.get(run_id)
            if ev is not None:
                ev.set()
                count = 1
            return count
        for ev in list(self._active_runs.values()):
            ev.set()
            count += 1
        return count

    async def cancel_all_and_wait(self) -> None:
        """停机时通知所有进行中的执行批次退出。"""
        self.cancel_run(None)

    async def _probe_drive(
        self,
        drive_id: int,
        drive_cache: Dict[int, Any],
        probe_cache: Dict[int, Tuple[bool, str]],
    ) -> Tuple[bool, Optional[Any], str]:
        if drive_id in probe_cache:
            ok, err = probe_cache[drive_id]
            return (ok, drive_cache.get(drive_id), err)

        try:
            drive = drive_cache.get(drive_id)
            if drive is None:
                drive = await self._drive_getter(drive_id)
                drive_cache[drive_id] = drive
            try:
                await drive.get_quota()
            except (AttributeError, NotImplementedError):
                await drive.list_files("0")
            probe_cache[drive_id] = (True, "")
            return (True, drive, "")
        except Exception as exc:
            err = f"网盘连接校验失败: {exc}"
            probe_cache[drive_id] = (False, err)
            return (False, None, err)

    async def _find_remote_file_id(
        self,
        drive_id: int,
        drive: Any,
        remote_path: str,
        dir_cache: Dict[Tuple[int, str], List[Any]],
        expected_file_id: str = "",
    ) -> Tuple[Optional[str], str]:
        """只读遍历远程目录定位文件 ID；不创建任何远程目录。"""
        norm = normalize_posix_path(remote_path)
        parts = [p for p in norm.split("/") if p]
        if not parts:
            return (None, "源路径为空")

        curr_id = "0"
        for idx, seg in enumerate(parts):
            cache_key = (drive_id, curr_id)
            if cache_key not in dir_cache:
                try:
                    dir_cache[cache_key] = list(await drive.list_files(curr_id))
                except Exception as exc:
                    return (None, f"读取源目录失败: {exc}")

            entries = dir_cache[cache_key]
            is_last = idx == len(parts) - 1
            if is_last:
                if expected_file_id:
                    matched_by_id = next(
                        (f for f in entries if not getattr(f, "is_dir", False) and f.id == expected_file_id),
                        None,
                    )
                    if matched_by_id is not None:
                        return (matched_by_id.id, "")
                matched_by_name = next(
                    (f for f in entries if not getattr(f, "is_dir", False) and f.name == seg),
                    None,
                )
                if matched_by_name is None:
                    return (None, f"远端源文件不存在: {norm}")
                return (matched_by_name.id, "")
            else:
                sub = next(
                    (f for f in entries if getattr(f, "is_dir", False) and f.name == seg),
                    None,
                )
                if sub is None:
                    return (None, f"远端源目录不存在: {norm}")
                curr_id = sub.id

        return (None, f"远端源文件不存在: {norm}")

    async def preflight(
        self,
        items: List[Dict[str, Any]],
        mode: str = "direct",
    ) -> Dict[str, Any]:
        """对选定任务执行零副作用预检。"""
        drive_cache: Dict[int, Any] = {}
        probe_cache: Dict[int, Tuple[bool, str]] = {}
        dir_cache: Dict[Tuple[int, str], List[Any]] = {}

        results: List[Dict[str, Any]] = []
        ready_count = 0
        warning_count = 0
        unready_count = 0
        skip_count = 0
        ready_bytes = 0

        deduped = _dedupe_refs(items)

        for ref in deduped:
            kind = ref["kind"]
            task_id = ref["id"]
            key = f"{kind}:{task_id}"

            snap = await asyncio.to_thread(self._repo.get_task_snapshot, kind, task_id)
            if snap is None:
                skip_count += 1
                results.append({
                    "key": key,
                    "kind": kind,
                    "id": task_id,
                    "filename": "",
                    "file_size": 0,
                    "status": "skip",
                    "checks": ["任务记录已不存在"],
                    "reason": "任务记录已不存在",
                })
                continue

            if snap["status"] not in DEFERRED_STATUSES:
                skip_count += 1
                results.append({
                    "key": key,
                    "kind": kind,
                    "id": task_id,
                    "filename": snap["filename"],
                    "file_size": snap["file_size"],
                    "status": "skip",
                    "checks": [f"当前状态为 {snap['status']}，已跳过"],
                    "reason": f"状态已变更为 {snap['status']}",
                })
                continue

            checks: List[str] = []
            warnings: List[str] = []
            errors: List[str] = []

            target_drive_id = snap.get("target_drive_id")
            if target_drive_id is None:
                errors.append(snap.get("target_resolve_error") or "无法解析目标网盘")
            elif not snap.get("target_drive_active"):
                errors.append(f"目标网盘「{snap.get('target_drive_name') or target_drive_id}」未启用")
            else:
                checks.append(f"目标网盘「{snap.get('target_drive_name') or target_drive_id}」已启用")
                if mode == "direct":
                    ok, _, err = await self._probe_drive(target_drive_id, drive_cache, probe_cache)
                    if ok:
                        checks.append("目标网盘连通正常")
                    else:
                        errors.append(f"目标网盘异常: {err}")

            if kind == "upload":
                ok_file, st, file_err = await asyncio.to_thread(_safe_stat_file, snap["local_path"])
                if not ok_file:
                    if mode == "direct":
                        errors.append(file_err)
                    else:
                        warnings.append(f"{file_err}（重置为 pending 后宿主可能仍会失败）")
                else:
                    checks.append("本地源文件存在且可读")
                    assert st is not None
                    recorded_sz = int(snap.get("file_size") or 0)
                    if recorded_sz > 0 and st.st_size != recorded_sz:
                        warnings.append(f"本地文件大小已变化（记录 {recorded_sz} B，当前 {st.st_size} B）")

                if mode == "direct":
                    post_action = snap.get("post_action") or "keep"
                    if post_action == "move" and not (snap.get("archive_path") or "").strip():
                        warnings.append("规则 post_action=move 但未配置归档目录，上传后将保留源文件")
                    else:
                        checks.append(f"上传后处理：{post_action}")
            else:
                src_drive_id = snap.get("source_drive_id")
                if not src_drive_id:
                    errors.append("缺少源网盘 ID")
                elif not snap.get("source_drive_active"):
                    errors.append(f"源网盘「{snap.get('source_drive_name') or src_drive_id}」未启用")
                else:
                    checks.append(f"源网盘「{snap.get('source_drive_name') or src_drive_id}」已启用")
                    if mode == "direct":
                        ok_src, src_drive, src_err = await self._probe_drive(src_drive_id, drive_cache, probe_cache)
                        if not ok_src or src_drive is None:
                            errors.append(f"源网盘异常: {src_err}")
                        else:
                            fid, walk_err = await self._find_remote_file_id(
                                src_drive_id,
                                src_drive,
                                snap.get("source_path") or "",
                                dir_cache,
                                expected_file_id=snap.get("source_file_id") or "",
                            )
                            if fid:
                                checks.append("远端源文件存在")
                            else:
                                errors.append(walk_err or "远端源文件不存在")

            if errors:
                check_status = "unready"
                unready_count += 1
                reason = "；".join(errors)
            elif warnings:
                check_status = "warning"
                warning_count += 1
                ready_bytes += int(snap.get("file_size") or 0)
                reason = "；".join(warnings)
            else:
                check_status = "ready"
                ready_count += 1
                ready_bytes += int(snap.get("file_size") or 0)
                reason = "就绪"

            results.append({
                "key": key,
                "kind": kind,
                "id": task_id,
                "filename": snap["filename"],
                "file_size": snap["file_size"],
                "target_drive_id": target_drive_id,
                "target_drive_name": snap.get("target_drive_name") or "",
                "status": check_status,
                "checks": checks,
                "warnings": warnings,
                "errors": errors,
                "reason": reason,
            })

        return {
            "mode": mode,
            "summary": {
                "total": len(results),
                "ready": ready_count,
                "warning": warning_count,
                "unready": unready_count,
                "skip": skip_count,
                "ready_bytes": ready_bytes,
            },
            "items": results,
        }

    def _apply_upload_post_action(
        self,
        snap: Dict[str, Any],
        pre_size: int,
        pre_mtime: float,
    ) -> Dict[str, Any]:
        """在确认同一文件的所有启用上传目标都已成功后，严格按 WatchRule.post_action 处理本地文件。"""
        action = str(snap.get("post_action") or "keep")
        if action == "keep":
            return {"action": "keep", "applied": False, "status": "kept", "message": "按规则保留本地源文件"}

        local_path = snap["local_path"]
        can_apply, block_reason = self._repo.can_apply_upload_post_action(
            snap.get("watch_rule_id"),
            local_path,
            snap["id"],
        )
        if not can_apply:
            return {
                "action": action,
                "applied": False,
                "status": "deferred_to_siblings",
                "message": block_reason,
            }

        src = Path(local_path).resolve()
        if not src.exists() or not src.is_file():
            return {
                "action": action,
                "applied": False,
                "status": "skipped",
                "message": "本地源文件已不存在，跳过后处理",
            }

        watch_root_raw = (snap.get("watch_local_root") or "").strip()
        if not watch_root_raw:
            return {
                "action": action,
                "applied": False,
                "status": "blocked",
                "message": "缺少监控根目录，出于安全已跳过本地后处理",
            }

        watch_root = Path(watch_root_raw).resolve()
        if not src.is_relative_to(watch_root):
            return {
                "action": action,
                "applied": False,
                "status": "blocked",
                "message": "本地文件超出监控根目录范围，已阻止删除/移动",
            }

        try:
            st = src.stat()
        except OSError as exc:
            return {
                "action": action,
                "applied": False,
                "status": "warning",
                "message": f"后处理读取文件属性失败: {exc}",
            }

        if st.st_size != pre_size or abs(st.st_mtime - pre_mtime) > 1e-6:
            return {
                "action": action,
                "applied": False,
                "status": "blocked",
                "message": "上传期间本地文件已被修改，已跳过后处理以防误删",
            }

        if action == "delete":
            try:
                src.unlink()
                return {
                    "action": "delete",
                    "applied": True,
                    "status": "deleted",
                    "message": "已按规则删除本地源文件",
                }
            except OSError as exc:
                return {
                    "action": "delete",
                    "applied": False,
                    "status": "warning",
                    "message": f"上传成功，但删除本地文件失败: {exc}",
                }

        if action == "move":
            archive_raw = (snap.get("archive_path") or "").strip()
            if not archive_raw:
                return {
                    "action": "move",
                    "applied": False,
                    "status": "warning",
                    "message": "未配置归档目录 (archive_path)，已保留本地源文件",
                }
            archive_root = Path(archive_raw).resolve()
            rel = src.relative_to(watch_root)
            dest = (archive_root / rel).resolve()
            if not dest.is_relative_to(archive_root) or dest == src:
                return {
                    "action": "move",
                    "applied": False,
                    "status": "blocked",
                    "message": "归档目标路径非法或与源路径相同",
                }
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                if dest.exists():
                    idx = 1
                    while True:
                        candidate = dest.with_name(f"{dest.stem}_{idx}{dest.suffix}")
                        if not candidate.exists():
                            dest = candidate
                            break
                        idx += 1
                shutil.move(str(src), str(dest))
                return {
                    "action": "move",
                    "applied": True,
                    "status": "moved",
                    "dest": str(dest),
                    "message": f"已按规则归档至 {dest}",
                }
            except OSError as exc:
                return {
                    "action": "move",
                    "applied": False,
                    "status": "warning",
                    "message": f"上传成功，但归档本地文件失败: {exc}",
                }

        return {
            "action": action,
            "applied": False,
            "status": "skipped",
            "message": f"不支持的 post_action: {action}",
        }

    async def execute_stream(
        self,
        items: List[Dict[str, Any]],
        mode: str = "direct",
        concurrency: int = 2,
        pause_ms: int = 300,
        trigger: str = "manual",
        run_id: Optional[str] = None,
        stop_event: Optional[asyncio.Event] = None,
        schedule_id: Optional[str] = None,
        schedule_name: Optional[str] = None,
    ) -> AsyncIterator[Dict[str, Any]]:
        """并发执行批量重传（direct 或 reset_pending），实时产出 SSE 进度事件。"""
        if mode not in ("direct", "reset_pending"):
            raise ValueError(f"无效重传模式: {mode}")

        deduped = _dedupe_refs(items)
        actual_run_id = run_id or uuid.uuid4().hex[:12]
        local_stop = stop_event or asyncio.Event()
        self._active_runs[actual_run_id] = local_stop

        started_at = time.time()
        total = len(deduped)
        success_count = 0
        failed_count = 0
        skipped_count = 0
        uploaded_bytes = 0
        post_deleted = 0
        post_moved = 0
        errors: List[Dict[str, Any]] = []
        sample_items: List[Dict[str, Any]] = []

        # 预估总字节数
        est_total_bytes = 0
        for ref in deduped:
            if ref.get("file_size"):
                est_total_bytes += int(ref["file_size"])

        start_event = {
            "type": "start",
            "run_id": actual_run_id,
            "mode": mode,
            "total": total,
            "total_bytes": est_total_bytes,
        }
        yield start_event

        if total == 0:
            done_ev = {
                "type": "done",
                "run_id": actual_run_id,
                "mode": mode,
                "total": 0,
                "success": 0,
                "failed": 0,
                "skipped": 0,
                "uploaded_bytes": 0,
                "post_action_deleted": 0,
                "post_action_moved": 0,
                "cancelled": False,
                "elapsed_ms": int((time.time() - started_at) * 1000),
            }
            self._active_runs.pop(actual_run_id, None)
            await asyncio.to_thread(
                self._state.append_history,
                _build_history_record(
                    actual_run_id, trigger, mode, started_at, done_ev, errors, sample_items,
                    schedule_id=schedule_id, schedule_name=schedule_name,
                ),
            )
            yield done_ev
            return

        loop = asyncio.get_running_loop()
        loop_thread_id = threading.get_ident()
        event_queue: asyncio.Queue = asyncio.Queue()
        work_queue: asyncio.Queue = asyncio.Queue()
        for ref in deduped:
            work_queue.put_nowait(ref)

        def emit_event(ev: Dict[str, Any]) -> None:
            if threading.get_ident() == loop_thread_id:
                event_queue.put_nowait(ev)
            else:
                loop.call_soon_threadsafe(event_queue.put_nowait, ev)

        async def run_one(ref: Dict[str, Any]) -> None:
            kind = ref["kind"]
            task_id = ref["id"]
            key = f"{kind}:{task_id}"

            async with self._active_lock:
                if key in self._active_task_keys:
                    emit_event({
                        "type": "task_done",
                        "key": key,
                        "kind": kind,
                        "id": task_id,
                        "filename": ref.get("filename") or key,
                        "size": int(ref.get("file_size") or 0),
                        "status": "skipped",
                        "mode": mode,
                        "reason": "该任务正在另一重传批次中执行，已跳过",
                    })
                    return
                self._active_task_keys.add(key)

            try:
                snap = await asyncio.to_thread(self._repo.get_task_snapshot, kind, task_id)
                if snap is None:
                    emit_event({
                        "type": "task_done",
                        "key": key,
                        "kind": kind,
                        "id": task_id,
                        "filename": ref.get("filename") or key,
                        "size": int(ref.get("file_size") or 0),
                        "status": "skipped",
                        "mode": mode,
                        "reason": "任务记录已不存在",
                    })
                    return

                filename = snap["filename"]
                file_size = int(snap.get("file_size") or 0)
                emit_event({
                    "type": "task_start",
                    "key": key,
                    "kind": kind,
                    "id": task_id,
                    "filename": filename,
                    "size": file_size,
                    "target_drive_name": snap.get("target_drive_name") or "",
                })

                if mode == "reset_pending":
                    ok, msg = await asyncio.to_thread(self._repo.reset_to_pending, kind, task_id)
                    if ok:
                        emit_event({
                            "type": "task_done",
                            "key": key,
                            "kind": kind,
                            "id": task_id,
                            "filename": filename,
                            "size": file_size,
                            "status": "success",
                            "mode": mode,
                            "target_drive_name": snap.get("target_drive_name") or "",
                            "reason": "已重置为 pending",
                        })
                    else:
                        emit_event({
                            "type": "task_done",
                            "key": key,
                            "kind": kind,
                            "id": task_id,
                            "filename": filename,
                            "size": file_size,
                            "status": "skipped",
                            "mode": mode,
                            "reason": msg,
                        })
                    return

                # ── 插件直传模式（direct） ──
                if snap["status"] not in DEFERRED_STATUSES:
                    emit_event({
                        "type": "task_done",
                        "key": key,
                        "kind": kind,
                        "id": task_id,
                        "filename": filename,
                        "size": file_size,
                        "status": "skipped",
                        "mode": mode,
                        "reason": f"任务状态已变更为 {snap['status']}，已跳过",
                    })
                    return

                target_drive_id = snap.get("target_drive_id")
                if target_drive_id is None:
                    raise RuntimeError(snap.get("target_resolve_error") or "无法解析目标网盘")
                if not snap.get("target_drive_active"):
                    raise RuntimeError(f"目标网盘「{snap.get('target_drive_name') or target_drive_id}」未启用")

                pre_size = file_size
                pre_mtime = 0.0
                if kind == "upload":
                    ok_file, st, file_err = await asyncio.to_thread(_safe_stat_file, snap["local_path"])
                    if not ok_file or st is None:
                        raise FileNotFoundError(file_err)
                    pre_size = st.st_size
                    pre_mtime = st.st_mtime
                else:
                    src_drive_id = snap.get("source_drive_id")
                    if not src_drive_id:
                        raise RuntimeError("缺少源网盘 ID")
                    if not snap.get("source_drive_active"):
                        raise RuntimeError(f"源网盘「{snap.get('source_drive_name') or src_drive_id}」未启用")

                # 认领数据库任务为 running 并记录崩溃恢复日志
                claimed, claim_msg, orig_status = await asyncio.to_thread(
                    self._repo.claim_for_direct_run, kind, task_id
                )
                if not claimed:
                    emit_event({
                        "type": "task_done",
                        "key": key,
                        "kind": kind,
                        "id": task_id,
                        "filename": filename,
                        "size": file_size,
                        "status": "skipped",
                        "mode": mode,
                        "reason": claim_msg,
                    })
                    return

                assert orig_status is not None
                await asyncio.to_thread(self._state.record_inflight, kind, task_id, orig_status)

                upload_succeeded = False
                try:
                    progress_state = {"ts": 0.0, "pct": -1}

                    def progress_cb(uploaded: int, total_b: int) -> None:
                        eff_total = total_b or pre_size or file_size
                        pct = int(min(100, (uploaded * 100) / eff_total)) if eff_total > 0 else 100
                        now_mono = time.monotonic()
                        if (
                            now_mono - progress_state["ts"] >= 0.25
                            or pct >= progress_state["pct"] + 5
                            or (eff_total > 0 and uploaded >= eff_total and progress_state["pct"] < 100)
                        ):
                            progress_state["ts"] = now_mono
                            progress_state["pct"] = pct
                            emit_event({
                                "type": "task_progress",
                                "key": key,
                                "kind": kind,
                                "id": task_id,
                                "filename": filename,
                                "uploaded_bytes": int(uploaded),
                                "total_bytes": int(eff_total),
                                "percent": pct,
                            })

                    dst_drive = await self._drive_getter(target_drive_id)
                    remote_dir = snap["remote_dir"]
                    if remote_dir == "/":
                        remote_parent_id = "0"
                    else:
                        remote_parent_id = await dst_drive.resolve_path(Path(remote_dir))
                    if not remote_parent_id:
                        raise RuntimeError(f"无法创建或定位目标目录: {remote_dir}")

                    if kind == "upload":
                        res = await dst_drive.upload_file(
                            snap["local_path"],
                            remote_parent_id,
                            progress_callback=progress_cb,
                        )
                        if not res:
                            raise RuntimeError("网盘上传返回失败（结果为空）")
                        uploaded_size = pre_size
                    else:
                        src_drive = await self._drive_getter(snap["source_drive_id"])
                        src_fid = snap.get("source_file_id") or ""
                        if not src_fid:
                            found_id, walk_err = await self._find_remote_file_id(
                                snap["source_drive_id"],
                                src_drive,
                                snap.get("source_path") or "",
                                {},
                            )
                            if not found_id:
                                raise FileNotFoundError(walk_err or "无法定位远端源文件")
                            src_fid = found_id

                        tmp_dir = self._tmp_root / f"{actual_run_id}_transfer_{task_id}"
                        tmp_dir.mkdir(parents=True, exist_ok=True)
                        temp_file = tmp_dir / snap["target_filename"]
                        try:
                            dl_ok = await src_drive.download_file(src_fid, str(temp_file))
                            if not dl_ok or not temp_file.is_file():
                                raise RuntimeError("从源网盘下载文件失败")
                            downloaded_size = temp_file.stat().st_size or file_size
                            res = await dst_drive.upload_file(
                                str(temp_file),
                                remote_parent_id,
                                progress_callback=progress_cb,
                            )
                            if not res:
                                raise RuntimeError("向目标网盘上传文件失败（结果为空）")
                            uploaded_size = downloaded_size or file_size
                        finally:
                            shutil.rmtree(tmp_dir, ignore_errors=True)

                    upload_succeeded = True
                    await asyncio.to_thread(
                        self._repo.mark_direct_success,
                        kind,
                        task_id,
                        target_drive_id,
                        uploaded_size,
                    )
                    await asyncio.to_thread(self._state.clear_inflight, kind, task_id)

                    post_res = None
                    if kind == "upload":
                        post_res = await asyncio.to_thread(
                            self._apply_upload_post_action, snap, pre_size, pre_mtime
                        )

                    emit_event({
                        "type": "task_done",
                        "key": key,
                        "kind": kind,
                        "id": task_id,
                        "filename": filename,
                        "size": uploaded_size,
                        "status": "success",
                        "mode": mode,
                        "target_drive_name": snap.get("target_drive_name") or "",
                        "post_action": post_res,
                    })
                except asyncio.CancelledError:
                    if not upload_succeeded:
                        await asyncio.to_thread(
                            self._repo.restore_after_failure,
                            kind,
                            task_id,
                            orig_status,
                            "用户取消重传",
                            False,
                        )
                        await asyncio.to_thread(self._state.clear_inflight, kind, task_id)
                    raise
                except Exception as exc:
                    if not upload_succeeded:
                        await asyncio.to_thread(
                            self._repo.restore_after_failure,
                            kind,
                            task_id,
                            orig_status,
                            str(exc),
                            not local_stop.is_set(),
                        )
                        await asyncio.to_thread(self._state.clear_inflight, kind, task_id)
                    raise
            except asyncio.CancelledError:
                emit_event({
                    "type": "task_done",
                    "key": key,
                    "kind": kind,
                    "id": task_id,
                    "filename": ref.get("filename") or key,
                    "size": int(ref.get("file_size") or 0),
                    "status": "failed",
                    "mode": mode,
                    "error": "任务已取消",
                })
                raise
            except Exception as exc:
                emit_event({
                    "type": "task_done",
                    "key": key,
                    "kind": kind,
                    "id": task_id,
                    "filename": ref.get("filename") or key,
                    "size": int(ref.get("file_size") or 0),
                    "status": "failed",
                    "mode": mode,
                    "error": str(exc),
                })
            finally:
                async with self._active_lock:
                    self._active_task_keys.discard(key)

        async def worker() -> None:
            while not local_stop.is_set():
                try:
                    ref = work_queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                try:
                    await run_one(ref)
                finally:
                    work_queue.task_done()
                if pause_ms > 0 and not work_queue.empty() and not local_stop.is_set():
                    try:
                        await asyncio.wait_for(local_stop.wait(), timeout=pause_ms / 1000.0)
                        return
                    except asyncio.TimeoutError:
                        pass

        worker_count = min(max(1, int(concurrency)), total)
        worker_tasks = [asyncio.create_task(worker()) for _ in range(worker_count)]

        async def coordinator() -> None:
            try:
                await asyncio.gather(*worker_tasks, return_exceptions=True)
            finally:
                await event_queue.put(None)

        coord_task = asyncio.create_task(coordinator())

        try:
            while True:
                ev = await event_queue.get()
                if ev is None:
                    break
                if ev.get("type") == "task_done":
                    st = ev.get("status")
                    if st == "success":
                        success_count += 1
                        uploaded_bytes += int(ev.get("size") or 0)
                        pa = ev.get("post_action") or {}
                        if pa.get("applied"):
                            if pa.get("action") == "delete":
                                post_deleted += 1
                            elif pa.get("action") == "move":
                                post_moved += 1
                    elif st == "failed":
                        failed_count += 1
                        errors.append({
                            "key": ev.get("key", ""),
                            "filename": ev.get("filename", ""),
                            "error": ev.get("error", "重传失败"),
                        })
                    elif st == "skipped":
                        skipped_count += 1

                    if len(sample_items) < 200:
                        sample_items.append({
                            "key": ev.get("key", ""),
                            "kind": ev.get("kind", ""),
                            "id": ev.get("id", 0),
                            "filename": ev.get("filename", ""),
                            "size": ev.get("size", 0),
                            "status": st,
                            "target_drive_name": ev.get("target_drive_name", ""),
                            "post_action": ev.get("post_action"),
                            "error": ev.get("error", ""),
                            "reason": ev.get("reason", ""),
                        })
                yield ev

            done_ev = {
                "type": "done",
                "run_id": actual_run_id,
                "mode": mode,
                "total": total,
                "success": success_count,
                "failed": failed_count,
                "skipped": skipped_count,
                "uploaded_bytes": uploaded_bytes,
                "post_action_deleted": post_deleted,
                "post_action_moved": post_moved,
                "cancelled": local_stop.is_set(),
                "elapsed_ms": int((time.time() - started_at) * 1000),
            }
            yield done_ev
        except (asyncio.CancelledError, GeneratorExit):
            local_stop.set()
            raise
        finally:
            local_stop.set()
            await coord_task
            self._active_runs.pop(actual_run_id, None)
            done_snapshot = {
                "total": total,
                "success": success_count,
                "failed": failed_count,
                "skipped": skipped_count,
                "uploaded_bytes": uploaded_bytes,
                "post_action_deleted": post_deleted,
                "post_action_moved": post_moved,
                "cancelled": local_stop.is_set(),
                "elapsed_ms": int((time.time() - started_at) * 1000),
            }
            await asyncio.to_thread(
                self._state.append_history,
                _build_history_record(
                    actual_run_id,
                    trigger,
                    mode,
                    started_at,
                    done_snapshot,
                    errors,
                    sample_items,
                    schedule_id=schedule_id,
                    schedule_name=schedule_name,
                ),
            )
            log_fn = self._logger.warning if failed_count > 0 else self._logger.info
            log_fn(
                f"[DeferredReupload] 批次完成(mode={mode}, trigger={trigger}): "
                f"成功 {success_count} / 失败 {failed_count} / 跳过 {skipped_count}, "
                f"已传 {uploaded_bytes} bytes"
            )


def _dedupe_refs(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen = set()
    out: List[Dict[str, Any]] = []
    for item in items or []:
        kind = str(item.get("kind") or "")
        try:
            task_id = int(item.get("id"))
        except (TypeError, ValueError):
            continue
        if kind not in ("upload", "transfer") or task_id <= 0:
            continue
        key = (kind, task_id)
        if key in seen:
            continue
        seen.add(key)
        copy = dict(item)
        copy["kind"] = kind
        copy["id"] = task_id
        out.append(copy)
    return out


def _build_history_record(
    run_id: str,
    trigger: str,
    mode: str,
    started_at: float,
    done_ev: Dict[str, Any],
    errors: List[Dict[str, Any]],
    sample_items: List[Dict[str, Any]],
    schedule_id: Optional[str] = None,
    schedule_name: Optional[str] = None,
) -> Dict[str, Any]:
    failed = int(done_ev.get("failed", 0))
    success = int(done_ev.get("success", 0))
    if done_ev.get("cancelled"):
        status = "cancelled" if success == 0 else "partial_failed"
    elif failed > 0:
        status = "partial_failed" if success > 0 else "failed"
    else:
        status = "success"

    return {
        "id": run_id,
        "trigger": trigger,
        "schedule_id": schedule_id,
        "schedule_name": schedule_name or ("仪表盘一键重传" if trigger == "widget" else "手动批量重传"),
        "mode": mode,
        "dry_run": False,
        "status": status,
        "total": int(done_ev.get("total", 0)),
        "success": success,
        "failed": failed,
        "skipped": int(done_ev.get("skipped", 0)),
        "uploaded_bytes": int(done_ev.get("uploaded_bytes", 0)),
        "post_action_deleted": int(done_ev.get("post_action_deleted", 0)),
        "post_action_moved": int(done_ev.get("post_action_moved", 0)),
        "elapsed_ms": int(done_ev.get("elapsed_ms", 0)),
        "errors": errors,
        "sample_items": sample_items,
        "ran_at": started_at,
    }
