"""
网盘目录扫描与流式清理执行器（纯标准库实现）。

功能：
  - 递归并发扫描指定目录，按 CleanRuleConfig 评估每个文件
  - 精确识别可安全清理的空子目录（绝不删除用户指定的目标根目录）
  - 通过无屏障 worker 池流控执行删除，严格校验 drive.delete() 返回值
  - 支持扫描及执行过程中的 stop_event 中断信号
"""

import asyncio
from dataclasses import asdict, dataclass, field
import logging
import time
from typing import Any, AsyncGenerator, Dict, List, Optional, Sequence, Set, Tuple

from cleaner_engine import CleanRuleConfig, evaluate_file


logger = logging.getLogger(__name__)


@dataclass
class TargetDir:
    """待扫描的目标目录。"""

    id: str
    name: str
    path: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ScannedFile:
    """扫描出的单个文件及其判定结果。"""

    id: str
    name: str
    parent_id: str
    path: str
    size: int
    extension: str
    should_delete: bool
    reason: str
    category: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class EmptyDirCandidate:
    """候选空子目录（子树内无保留文件）。"""

    id: str
    name: str
    parent_id: str
    path: str
    depth: int
    subtree_delete_file_ids: List[str] = field(default_factory=list)
    child_dir_ids: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ScanResult:
    """完整扫描汇总。"""

    scanned_dirs: int = 0
    scanned_files: int = 0
    kept_files_count: int = 0
    kept_bytes: int = 0
    matched_files: List[ScannedFile] = field(default_factory=list)
    matched_bytes: int = 0
    kept_samples: List[ScannedFile] = field(default_factory=list)
    empty_dirs: List[EmptyDirCandidate] = field(default_factory=list)
    extension_stats: Dict[str, Dict[str, int]] = field(default_factory=dict)
    scan_errors: List[Dict[str, str]] = field(default_factory=list)
    truncated: bool = False
    elapsed_ms: int = 0

    def to_payload(self) -> Dict[str, Any]:
        """转换为适合接口返回与 SSE result 事件的字典。"""
        return {
            "summary": {
                "scanned_dirs": self.scanned_dirs,
                "scanned_files": self.scanned_files,
                "kept_files_count": self.kept_files_count,
                "kept_bytes": self.kept_bytes,
                "matched_files_count": len(self.matched_files),
                "matched_bytes": self.matched_bytes,
                "empty_dirs_count": len(self.empty_dirs),
                "scan_errors_count": len(self.scan_errors),
                "truncated": self.truncated,
                "elapsed_ms": self.elapsed_ms,
            },
            "matched_files": [f.to_dict() for f in self.matched_files],
            "kept_samples": [f.to_dict() for f in self.kept_samples],
            "empty_dirs": [d.to_dict() for d in self.empty_dirs],
            "extension_stats": self.extension_stats,
            "scan_errors": self.scan_errors,
            "truncated": self.truncated,
        }


def _join_path(base: str, name: str) -> str:
    clean_base = (base or "").rstrip("/")
    clean_name = (name or "").lstrip("/")
    if not clean_base or clean_base == "/":
        return f"/{clean_name}"
    return f"{clean_base}/{clean_name}"


def _rel_path(full_path: str, root_path: str) -> str:
    fp = full_path.lstrip("/")
    rp = root_path.lstrip("/")
    if not rp:
        return fp
    prefix = rp.rstrip("/") + "/"
    if fp.startswith(prefix):
        return fp[len(prefix):]
    if fp == rp:
        return ""
    return fp


def _normalize_target(t: Any) -> TargetDir:
    if isinstance(t, TargetDir):
        tid = str(t.id)
        name = str(t.name or ("根目录" if tid == "0" else tid))
        path = t.path or ("/" if tid == "0" else f"/{name}")
        return TargetDir(id=tid, name=name, path=path)
    if isinstance(t, dict):
        tid = str(t.get("id", "0"))
        name = str(t.get("name") or ("根目录" if tid == "0" else tid))
        path = str(t.get("path") or ("/" if tid == "0" else f"/{name}"))
        return TargetDir(id=tid, name=name, path=path)
    raise ValueError(f"Invalid target dir: {t!r}")


def _item_attr(item: Any, key: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(key, default)
    return getattr(item, key, default)


class CleanerManager:
    """网盘目录递归扫描与清理管理器。"""

    @staticmethod
    async def scan_stream(
        drive: Any,
        targets: Sequence[Any],
        config: CleanRuleConfig,
        scan_concurrency: int = 3,
        scan_pause_ms: int = 150,
        max_items: int = 20000,
        stop_event: Optional[asyncio.Event] = None,
        logger_obj: Optional[Any] = None,
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """
        递归遍历目标目录并流式输出进度，最后输出完整扫描结果。

        事件格式：
          {"type": "scanning", "scanned_dirs": N, "scanned_files": M, "matched_files": K, "matched_bytes": B, "current_path": "..."}
          {"type": "result", "summary": {...}, "matched_files": [...], ...}
        """
        log = logger_obj or logger
        started = time.monotonic()
        concurrency = max(1, min(20, int(scan_concurrency)))
        pause_sec = max(0, int(scan_pause_ms)) / 1000.0
        item_limit = max(1, int(max_items))

        norm_targets = [_normalize_target(t) for t in targets]
        dir_queue: asyncio.Queue = asyncio.Queue()
        event_queue: asyncio.Queue = asyncio.Queue()

        visited_dirs: Set[str] = set()
        dir_nodes: Dict[str, Dict[str, Any]] = {}
        matched_files: List[ScannedFile] = []
        kept_samples: List[ScannedFile] = []
        extension_stats: Dict[str, Dict[str, int]] = {}
        scan_errors: List[Dict[str, str]] = []

        scanned_dirs = 0
        scanned_files = 0
        kept_files_count = 0
        kept_bytes = 0
        matched_bytes = 0
        total_seen_items = 0
        truncated = False
        pending_dirs = 0
        last_progress_ts = 0.0

        for target in norm_targets:
            if target.id in visited_dirs:
                continue
            visited_dirs.add(target.id)
            dir_queue.put_nowait(
                (target.id, target.name, "0", target.path, target.path, 0, True)
            )
            pending_dirs += 1

        if pending_dirs == 0:
            res = ScanResult(elapsed_ms=int((time.monotonic() - started) * 1000))
            yield {"type": "result", **res.to_payload()}
            return

        worker_count = max(1, concurrency)

        def _push_done_signals() -> None:
            for _ in range(worker_count):
                dir_queue.put_nowait(None)
            event_queue.put_nowait({"type": "_done"})

        async def worker() -> None:
            nonlocal scanned_dirs, scanned_files, kept_files_count, kept_bytes
            nonlocal matched_bytes, total_seen_items, truncated, pending_dirs, last_progress_ts

            while True:
                item = await dir_queue.get()
                if item is None:
                    dir_queue.task_done()
                    return

                dir_id, dir_name, parent_id, dir_path, root_path, depth, is_root = item
                node = {
                    "id": dir_id,
                    "name": dir_name,
                    "parent_id": parent_id,
                    "path": dir_path,
                    "depth": depth,
                    "is_root": is_root,
                    "child_dir_ids": [],
                    "direct_delete_file_ids": [],
                    "direct_kept_count": 0,
                    "errored": False,
                    "incomplete": False,
                }
                dir_nodes[dir_id] = node

                try:
                    if (stop_event and stop_event.is_set()) or truncated or total_seen_items >= item_limit:
                        node["incomplete"] = True
                        if total_seen_items >= item_limit:
                            truncated = True
                    else:
                        try:
                            entries = await drive.list_files(dir_id)
                        except Exception as exc:
                            log.warning(f"[Cleaner] list_files failed for {dir_path} ({dir_id}): {exc}")
                            node["errored"] = True
                            scan_errors.append({
                                "dir_id": dir_id,
                                "path": dir_path,
                                "error": str(exc),
                            })
                            entries = []

                        if not node["errored"]:
                            scanned_dirs += 1

                        for entry in entries or []:
                            if stop_event and stop_event.is_set():
                                node["incomplete"] = True
                                break
                            if total_seen_items >= item_limit:
                                truncated = True
                                node["incomplete"] = True
                                break

                            entry_id = str(getattr(entry, "id", ""))
                            entry_name = str(getattr(entry, "name", ""))
                            is_dir = bool(getattr(entry, "is_dir", False))
                            size = max(0, int(getattr(entry, "size", 0) or 0))
                            entry_path = _join_path(dir_path, entry_name)
                            total_seen_items += 1

                            if is_dir:
                                node["child_dir_ids"].append(entry_id)
                                if config.recursive and depth < config.max_depth:
                                    if entry_id not in visited_dirs:
                                        visited_dirs.add(entry_id)
                                        dir_queue.put_nowait(
                                            (entry_id, entry_name, dir_id, entry_path, root_path, depth + 1, False)
                                        )
                                        pending_dirs += 1
                                    else:
                                        # 已访问过（同次选择嵌套目标或潜在目录循环），保守阻止父级误删
                                        node["incomplete"] = True
                                else:
                                    # 达到最大递归深度或关闭递归，未展开子目录内容，不能视为空目录
                                    node["incomplete"] = True
                            else:
                                scanned_files += 1
                                rel = _rel_path(entry_path, root_path)
                                decision = evaluate_file(entry_name, size, rel, config)

                                if decision.should_delete:
                                    sf = ScannedFile(
                                        id=entry_id,
                                        name=entry_name,
                                        parent_id=dir_id,
                                        path=entry_path,
                                        size=size,
                                        extension=decision.extension,
                                        should_delete=True,
                                        reason=decision.reason,
                                        category=decision.category,
                                    )
                                    matched_files.append(sf)
                                    matched_bytes += size
                                    node["direct_delete_file_ids"].append(entry_id)

                                    ext_key = decision.extension or "(无扩展名)"
                                    stat = extension_stats.setdefault(ext_key, {"count": 0, "bytes": 0})
                                    stat["count"] += 1
                                    stat["bytes"] += size
                                else:
                                    kept_files_count += 1
                                    kept_bytes += size
                                    node["direct_kept_count"] += 1
                                    if len(kept_samples) < 200:
                                        kept_samples.append(
                                            ScannedFile(
                                                id=entry_id,
                                                name=entry_name,
                                                parent_id=dir_id,
                                                path=entry_path,
                                                size=size,
                                                extension=decision.extension,
                                                should_delete=False,
                                                reason=decision.reason,
                                                category=decision.category,
                                            )
                                        )

                        now = time.monotonic()
                        if now - last_progress_ts >= 0.15 or scanned_dirs <= 1:
                            last_progress_ts = now
                            event_queue.put_nowait({
                                "type": "scanning",
                                "scanned_dirs": scanned_dirs,
                                "scanned_files": scanned_files,
                                "matched_files": len(matched_files),
                                "matched_bytes": matched_bytes,
                                "current_path": dir_path,
                            })
                finally:
                    pending_dirs -= 1
                    dir_queue.task_done()
                    should_sleep = pending_dirs > 0 and pause_sec > 0 and not (stop_event and stop_event.is_set())
                    if pending_dirs == 0:
                        _push_done_signals()

                if should_sleep:
                    await asyncio.sleep(pause_sec)

        workers = [asyncio.create_task(worker()) for _ in range(worker_count)]

        try:
            while True:
                ev = await event_queue.get()
                if ev.get("type") == "_done":
                    break
                yield ev
            await asyncio.gather(*workers)
        except Exception:
            for w in workers:
                w.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            raise

        # ── 自底向上计算可安全清理的空子目录 ──
        memo: Dict[str, Optional[List[str]]] = {}

        def eval_empty_subtree(did: str, visiting: Set[str]) -> Optional[List[str]]:
            if did in memo:
                return memo[did]
            if did in visiting:
                return None
            node = dir_nodes.get(did)
            if node is None:
                return None
            if node["errored"] or node["incomplete"] or node["direct_kept_count"] > 0:
                memo[did] = None
                return None

            visiting.add(did)
            subtree_ids = list(node["direct_delete_file_ids"])
            for cid in node["child_dir_ids"]:
                child_sub = eval_empty_subtree(cid, visiting)
                if child_sub is None:
                    visiting.remove(did)
                    memo[did] = None
                    return None
                subtree_ids.extend(child_sub)
            visiting.remove(did)
            memo[did] = subtree_ids
            return subtree_ids

        empty_dirs: List[EmptyDirCandidate] = []
        for did, node in dir_nodes.items():
            # 绝不删除用户选择的根目录或网盘根目录 "0"
            if node["is_root"] or did == "0":
                continue
            subtree_ids = eval_empty_subtree(did, set())
            if subtree_ids is not None:
                empty_dirs.append(
                    EmptyDirCandidate(
                        id=did,
                        name=node["name"],
                        parent_id=node["parent_id"],
                        path=node["path"],
                        depth=node["depth"],
                        subtree_delete_file_ids=subtree_ids,
                        child_dir_ids=list(node["child_dir_ids"]),
                    )
                )

        # 按深度降序排列（最深子目录最先删除）
        empty_dirs.sort(key=lambda d: (-d.depth, d.path))

        # 扩展名统计按字节降序排序
        sorted_stats = dict(
            sorted(
                extension_stats.items(),
                key=lambda kv: (-kv[1]["bytes"], -kv[1]["count"], kv[0]),
            )
        )

        result = ScanResult(
            scanned_dirs=scanned_dirs,
            scanned_files=scanned_files,
            kept_files_count=kept_files_count,
            kept_bytes=kept_bytes,
            matched_files=matched_files,
            matched_bytes=matched_bytes,
            kept_samples=kept_samples,
            empty_dirs=empty_dirs,
            extension_stats=sorted_stats,
            scan_errors=scan_errors,
            truncated=truncated,
            elapsed_ms=int((time.monotonic() - started) * 1000),
        )
        yield {"type": "result", **result.to_payload()}
        log.info(
            f"[Cleaner] Scan done: {scanned_dirs} dirs, {scanned_files} files, "
            f"{len(matched_files)} matched ({matched_bytes} bytes), {len(empty_dirs)} empty dirs"
        )

    @staticmethod
    async def scan(
        drive: Any,
        targets: Sequence[Any],
        config: CleanRuleConfig,
        scan_concurrency: int = 3,
        scan_pause_ms: int = 150,
        max_items: int = 20000,
        stop_event: Optional[asyncio.Event] = None,
        logger_obj: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """非流式扫描封装，直接返回最终结果载荷。"""
        final_payload: Dict[str, Any] = ScanResult().to_payload()
        async for ev in CleanerManager.scan_stream(
            drive=drive,
            targets=targets,
            config=config,
            scan_concurrency=scan_concurrency,
            scan_pause_ms=scan_pause_ms,
            max_items=max_items,
            stop_event=stop_event,
            logger_obj=logger_obj,
        ):
            if ev.get("type") == "result":
                final_payload = {k: v for k, v in ev.items() if k != "type"}
        return final_payload

    @staticmethod
    async def execute_stream(
        drive: Any,
        file_items: Sequence[Any],
        empty_dirs: Optional[Sequence[Any]] = None,
        delete_empty_dirs: bool = False,
        concurrency: int = 3,
        pause_ms: int = 500,
        stop_event: Optional[asyncio.Event] = None,
        logger_obj: Optional[Any] = None,
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """
        流式并发执行文件删除，并在全部校验通过后自底向上清理空子目录。

        事件格式：
          {"type": "start", "total": N, "file_total": F, "dir_total": D}
          {"type": "progress", "kind": "file"|"dir", "index": i, "file_id": "...", "name": "...", "path": "...", "size": S, "status": "success|failed|skipped", "error": "..."}
          {"type": "done", "total": N, "success": S, "failed": F, "skipped": K, "deleted_files": DF, "deleted_dirs": DD, "freed_bytes": B, "elapsed_ms": E, "rate": R}
        """
        log = logger_obj or logger
        worker_n = max(1, min(20, int(concurrency)))
        pause_sec = max(0, int(pause_ms)) / 1000.0

        # 去重文件列表，保持输入顺序
        seen_fids: Set[str] = set()
        norm_files: List[Dict[str, Any]] = []
        for item in file_items:
            fid = str(_item_attr(item, "id", "") or _item_attr(item, "file_id", ""))
            if not fid or fid in seen_fids:
                continue
            seen_fids.add(fid)
            name = str(_item_attr(item, "name", fid))
            path = str(_item_attr(item, "path", f"/{name}"))
            size = max(0, int(_item_attr(item, "size", 0) or 0))
            norm_files.append({"id": fid, "name": name, "path": path, "size": size})

        norm_dirs: List[Dict[str, Any]] = []
        if delete_empty_dirs and empty_dirs:
            seen_dids: Set[str] = set()
            for d in empty_dirs:
                did = str(_item_attr(d, "id", ""))
                if not did or did == "0" or did in seen_dids:
                    continue
                seen_dids.add(did)
                norm_dirs.append({
                    "id": did,
                    "name": str(_item_attr(d, "name", did)),
                    "path": str(_item_attr(d, "path", f"/{did}")),
                    "depth": int(_item_attr(d, "depth", 0) or 0),
                    "subtree_delete_file_ids": [
                        str(x) for x in (_item_attr(d, "subtree_delete_file_ids", []) or [])
                    ],
                    "child_dir_ids": [
                        str(x) for x in (_item_attr(d, "child_dir_ids", []) or [])
                    ],
                })
            # 确保最深目录优先删除
            norm_dirs.sort(key=lambda x: (-x["depth"], x["path"]))

        file_total = len(norm_files)
        dir_total = len(norm_dirs)
        total = file_total + dir_total
        yield {
            "type": "start",
            "total": total,
            "file_total": file_total,
            "dir_total": dir_total,
        }

        started = time.monotonic()
        success = 0
        failed = 0
        skipped = 0
        deleted_files = 0
        deleted_dirs = 0
        freed_bytes = 0
        succeeded_file_ids: Set[str] = set()
        blocked_dir_ids: Set[str] = set()

        # ── Phase 1: 无屏障 worker 池并发删除文件 ──
        if file_total > 0:
            work_q: asyncio.Queue = asyncio.Queue()
            event_q: asyncio.Queue = asyncio.Queue()
            for idx, fitem in enumerate(norm_files):
                work_q.put_nowait((idx, fitem))

            async def delete_one_file(idx: int, fitem: Dict[str, Any]) -> Dict[str, Any]:
                nonlocal success, failed, skipped, deleted_files, freed_bytes
                fid = fitem["id"]
                name = fitem["name"]
                path = fitem["path"]
                size = fitem["size"]

                if stop_event and stop_event.is_set():
                    skipped += 1
                    return {
                        "type": "progress",
                        "kind": "file",
                        "index": idx,
                        "file_id": fid,
                        "name": name,
                        "path": path,
                        "size": size,
                        "status": "skipped",
                        "error": "任务已停止",
                    }

                try:
                    ok = await drive.delete(fid)
                except Exception as exc:
                    failed += 1
                    log.warning(f"[Cleaner] Failed to delete file {path} ({fid}): {exc}")
                    return {
                        "type": "progress",
                        "kind": "file",
                        "index": idx,
                        "file_id": fid,
                        "name": name,
                        "path": path,
                        "size": size,
                        "status": "failed",
                        "error": str(exc),
                    }

                if not ok:
                    failed += 1
                    log.warning(f"[Cleaner] Delete {path} ({fid}): drive returned falsy")
                    return {
                        "type": "progress",
                        "kind": "file",
                        "index": idx,
                        "file_id": fid,
                        "name": name,
                        "path": path,
                        "size": size,
                        "status": "failed",
                        "error": "驱动未确认删除成功（可能超时），请核对网盘实际状态",
                    }

                success += 1
                deleted_files += 1
                freed_bytes += size
                succeeded_file_ids.add(fid)
                return {
                    "type": "progress",
                    "kind": "file",
                    "index": idx,
                    "file_id": fid,
                    "name": name,
                    "path": path,
                    "size": size,
                    "status": "success",
                }

            async def worker() -> None:
                while True:
                    try:
                        idx, fitem = work_q.get_nowait()
                    except asyncio.QueueEmpty:
                        return
                    ev = await delete_one_file(idx, fitem)
                    await event_q.put(ev)
                    if pause_sec > 0 and not work_q.empty() and not (stop_event and stop_event.is_set()):
                        await asyncio.sleep(pause_sec)

            workers = [
                asyncio.create_task(worker())
                for _ in range(min(worker_n, file_total))
            ]
            remaining = file_total
            try:
                while remaining > 0:
                    yield await event_q.get()
                    remaining -= 1
                await asyncio.gather(*workers)
            except Exception:
                for w in workers:
                    w.cancel()
                await asyncio.gather(*workers, return_exceptions=True)
                raise

        # ── Phase 2: 自底向上安全删除空子目录 ──
        for d_idx, d in enumerate(norm_dirs):
            did = d["id"]
            dname = d["name"]
            dpath = d["path"]
            idx = file_total + d_idx

            if stop_event and stop_event.is_set():
                skipped += 1
                blocked_dir_ids.add(did)
                yield {
                    "type": "progress",
                    "kind": "dir",
                    "index": idx,
                    "file_id": did,
                    "name": dname,
                    "path": dpath,
                    "size": 0,
                    "status": "skipped",
                    "error": "任务已停止",
                }
                continue

            missing_files = [
                fid for fid in d["subtree_delete_file_ids"]
                if fid not in succeeded_file_ids
            ]
            blocked_children = [
                cid for cid in d["child_dir_ids"]
                if cid in blocked_dir_ids
            ]

            if missing_files or blocked_children:
                skipped += 1
                blocked_dir_ids.add(did)
                reason = "子目录仍有未删除的文件或子目录，已安全跳过"
                yield {
                    "type": "progress",
                    "kind": "dir",
                    "index": idx,
                    "file_id": did,
                    "name": dname,
                    "path": dpath,
                    "size": 0,
                    "status": "skipped",
                    "error": reason,
                }
                continue

            try:
                ok = await drive.delete(did)
            except Exception as exc:
                failed += 1
                blocked_dir_ids.add(did)
                log.warning(f"[Cleaner] Failed to delete empty dir {dpath} ({did}): {exc}")
                yield {
                    "type": "progress",
                    "kind": "dir",
                    "index": idx,
                    "file_id": did,
                    "name": dname,
                    "path": dpath,
                    "size": 0,
                    "status": "failed",
                    "error": str(exc),
                }
            else:
                if not ok:
                    failed += 1
                    blocked_dir_ids.add(did)
                    log.warning(f"[Cleaner] Delete dir {dpath} ({did}): drive returned falsy")
                    yield {
                        "type": "progress",
                        "kind": "dir",
                        "index": idx,
                        "file_id": did,
                        "name": dname,
                        "path": dpath,
                        "size": 0,
                        "status": "failed",
                        "error": "驱动未确认删除成功（可能超时），请核对网盘实际状态",
                    }
                else:
                    success += 1
                    deleted_dirs += 1
                    yield {
                        "type": "progress",
                        "kind": "dir",
                        "index": idx,
                        "file_id": did,
                        "name": dname,
                        "path": dpath,
                        "size": 0,
                        "status": "success",
                    }

            if pause_sec > 0 and d_idx + 1 < dir_total:
                await asyncio.sleep(pause_sec)

        elapsed = time.monotonic() - started
        rate = round(total / elapsed, 2) if elapsed > 0 and total > 0 else 0.0
        yield {
            "type": "done",
            "total": total,
            "success": success,
            "failed": failed,
            "skipped": skipped,
            "deleted_files": deleted_files,
            "deleted_dirs": deleted_dirs,
            "freed_bytes": freed_bytes,
            "elapsed_ms": int(elapsed * 1000),
            "rate": rate,
        }

        log.info(
            f"[Cleaner] Done: {deleted_files} files, {deleted_dirs} dirs deleted, "
            f"{failed} failed, {skipped} skipped, freed {freed_bytes} bytes in {elapsed:.1f}s"
        )
