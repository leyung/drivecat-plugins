"""
Emby 媒体库自动刷新插件 — 事件归一化、传输空闲监控与派发调度器（纯标准库实现）。

核心职责：
  1. 消费 inbox 中的 DriveCat 钩子事件，识别上传/单文件转存/文件夹转存/同步四类来源
  2. 利用 seen_batches 防止同一批文件夹转存或同步触发整批根目录重复扫描与媒体过滤绕过
  3. 对单文件事件执行媒体扩展名过滤，并按规则引擎映射网盘路径到 Emby 路径/媒体库
  4. 可选监控宿主 UploadTask / TransferTask 活跃任务状态，在传输列表空闲并等待缓冲后派发刷新
  5. 派发 Emby HTTP 刷新请求（支持路径通知 / 媒体库刷新 / 自动回退，媒体库列表带 60s 缓存）
"""

import asyncio
import contextlib
from pathlib import PurePosixPath
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from emby_client import EmbyResult, list_libraries, notify_media_updated, refresh_library
from emby_config import (
    detect_path_style,
    is_media_file,
    match_library_by_path,
    normalize_cloud_path,
    normalize_emby_prefix,
    resolve_mapping,
    server_key,
)
from emby_state import EmbyState


ACTIVE_UPLOAD_STATUSES: Tuple[str, ...] = ("pending", "running")
ACTIVE_TRANSFER_STATUSES: Tuple[str, ...] = ("pending", "running", "downloading", "uploading")
_LIBRARY_CACHE_TTL = 60.0
_FALLBACK_HTTP_STATUSES = (404, 405)


def _positive_int(val: Any) -> Optional[int]:
    if isinstance(val, bool) or val is None:
        return None
    try:
        num = int(val)
        return num if num > 0 else None
    except (TypeError, ValueError):
        return None


def _basename(path_val: Any) -> str:
    text = str(path_val or "").replace("\\", "/").strip()
    if not text:
        return ""
    part = text.rstrip("/").split("/")[-1]
    return "" if part in ("", ".", "..") else part


def _split_cloud_file_path(
    raw_path: Any,
    filename_hint: Any = None,
    rel_path: Any = None,
    fallback_local: Any = None,
) -> Tuple[str, str]:
    """将事件里的远端路径拆解为 `(云端父目录, 文件名)`。"""
    raw = str(raw_path or "").replace("\\", "/").strip()
    hint = _basename(filename_hint) or _basename(fallback_local)
    rel = str(rel_path or "").replace("\\", "/").strip().strip("/")

    if not raw:
        if rel:
            norm_rel = normalize_cloud_path("/" + rel, allow_root=True)
            p = PurePosixPath(norm_rel)
            parent = str(p.parent) if str(p.parent) not in ("", ".") else "/"
            return (parent, p.name or hint)
        return ("/", hint)

    explicit_dir = raw.endswith("/")
    norm = normalize_cloud_path(raw, allow_root=True)

    if explicit_dir or norm == "/":
        if rel:
            joined = normalize_cloud_path((norm.rstrip("/") or "") + "/" + rel, allow_root=True)
            p = PurePosixPath(joined)
            parent = str(p.parent) if str(p.parent) not in ("", ".") else "/"
            return (parent, p.name or hint)
        return (norm, hint)

    if rel:
        rel_norm = "/".join(p for p in rel.split("/") if p and p not in (".", ".."))
        if rel_norm and not norm.endswith("/" + rel_norm) and norm != "/" + rel_norm:
            joined = normalize_cloud_path(norm + "/" + rel_norm, allow_root=True)
            p = PurePosixPath(joined)
            parent = str(p.parent) if str(p.parent) not in ("", ".") else "/"
            return (parent, p.name or hint)

    p = PurePosixPath(norm)
    parent = str(p.parent) if str(p.parent) not in ("", ".") else "/"
    name = p.name or hint
    return (parent, name)


def extract_event_targets(
    hook_name: str,
    data: Dict[str, Any],
    drives_by_id: Optional[Dict[int, str]] = None,
    drives_by_name: Optional[Dict[str, int]] = None,
) -> List[Dict[str, Any]]:
    """
    将宿主钩子载荷归一化为 0~N 条待处理目标。

    每条目标包含：
      event_key, hook_source, batch_id, drive_id, drive_name,
      cloud_dir, filename, is_dir
    """
    if not isinstance(data, dict):
        return []
    by_id = drives_by_id or {}
    by_name = drives_by_name or {}

    if hook_name == "after_upload":
        d_id = _positive_int(data.get("drive_config_id"))
        d_name = str(data.get("drive_name") or "").strip()
        if d_id is None and d_name and d_name in by_name:
            d_id = by_name[d_name]
        if not d_name and d_id is not None:
            d_name = by_id.get(d_id, "")
        cloud_dir, filename = _split_cloud_file_path(
            data.get("remote_path"),
            filename_hint=data.get("filename"),
            fallback_local=data.get("local_path"),
        )
        return [
            {
                "event_key": "after_upload",
                "hook_source": "after_upload",
                "batch_id": None,
                "drive_id": d_id,
                "drive_name": d_name,
                "cloud_dir": cloud_dir,
                "filename": filename,
                "is_dir": False,
            }
        ]

    if hook_name == "after_transfer":
        batch_id = _positive_int(data.get("batch_id"))
        if data.get("sync_rule_id") is not None:
            event_key = "after_sync"
        elif batch_id is not None:
            event_key = "after_folder_transfer"
        else:
            event_key = "after_transfer"

        d_id = _positive_int(data.get("target_drive_id"))
        d_name = str(data.get("target_drive_name") or "").strip()
        if d_id is None and d_name and d_name in by_name:
            d_id = by_name[d_name]
        if not d_name and d_id is not None:
            d_name = by_id.get(d_id, "")

        cloud_dir, filename = _split_cloud_file_path(
            data.get("target_path"),
            filename_hint=data.get("filename"),
            rel_path=data.get("rel_path"),
        )
        return [
            {
                "event_key": event_key,
                "hook_source": "after_transfer",
                "batch_id": batch_id,
                "drive_id": d_id,
                "drive_name": d_name,
                "cloud_dir": cloud_dir,
                "filename": filename,
                "is_dir": False,
            }
        ]

    if hook_name in ("after_folder_transfer", "after_sync"):
        raw_success = data.get("success_count")
        if raw_success is not None:
            try:
                if int(raw_success) <= 0:
                    return []
            except (TypeError, ValueError):
                pass
        raw_target_path = str(data.get("target_path") or "").strip()
        if not raw_target_path:
            return []
        try:
            cloud_dir = normalize_cloud_path(raw_target_path, allow_root=True)
        except ValueError:
            return []

        batch_id = _positive_int(data.get("batch_id"))
        event_key = "after_sync" if hook_name == "after_sync" else "after_folder_transfer"

        t_type = str(data.get("target_type") or "").strip()
        t_drive_id = _positive_int(data.get("target_drive_id"))
        t_drive_name = str(data.get("target_drive_name") or "").strip()
        t_drive_names = data.get("target_drive_names")

        targets: List[Tuple[Optional[int], str]] = []
        if t_type == "balance_group" or (
            t_drive_id is None and isinstance(t_drive_names, (list, tuple)) and len(t_drive_names) > 0
        ):
            seen: Set[Tuple[Optional[int], str]] = set()
            if isinstance(t_drive_names, (list, tuple)):
                for raw_name in t_drive_names:
                    name = str(raw_name or "").strip()
                    if not name:
                        continue
                    did = by_name.get(name)
                    pair = (did, name)
                    if pair not in seen:
                        seen.add(pair)
                        targets.append(pair)
            if not targets:
                targets.append((None, ""))
        else:
            if t_drive_id is None and t_drive_name and t_drive_name in by_name:
                t_drive_id = by_name[t_drive_name]
            if not t_drive_name and t_drive_id is not None:
                t_drive_name = by_id.get(t_drive_id, "")
            targets.append((t_drive_id, t_drive_name))

        out: List[Dict[str, Any]] = []
        for did, dname in targets:
            out.append(
                {
                    "event_key": event_key,
                    "hook_source": hook_name,
                    "batch_id": batch_id,
                    "drive_id": did,
                    "drive_name": dname,
                    "cloud_dir": cloud_dir,
                    "filename": "",
                    "is_dir": True,
                }
            )
        return out

    return []


class HostTransferMonitor:
    """读取宿主网盘清单与传输列表活跃任务状态（兼容真实 SQLAlchemy 与 DevRT MockDb）。"""

    def __init__(self, context: Any):
        self._context = context

    def list_drives(self) -> List[Dict[str, Any]]:
        if self._context is None:
            return []
        try:
            drives = self._context.list_drives()
            return list(drives or [])
        except Exception:
            return []

    @staticmethod
    def _query_status_rows(db: Any, model: Any, statuses: Tuple[str, ...]) -> List[Any]:
        rows: List[Any] = []
        for st in statuses:
            last_id = 0
            while True:
                batch = (
                    db.query(model)
                    .filter(model.status == st, model.id > last_id)
                    .order_by(model.id)
                    .limit(500)
                    .all()
                )
                if not batch:
                    break
                rows.extend(batch)
                if len(batch) < 500:
                    break
                last_id = int(getattr(batch[-1], "id"))
        return rows

    def active_counts(self) -> Dict[str, Any]:
        """统计真正排队/传输中的任务（排除 quota_pending / deferred / failed / skipped / success）。"""
        from app.models.transfer import TransferTask
        from app.models.watch import UploadTask

        try:
            from app.models.balance import BalanceRuleMember
        except ImportError:
            BalanceRuleMember = None

        db = self._context.get_db()
        try:
            upload_rows = self._query_status_rows(db, UploadTask, ACTIVE_UPLOAD_STATUSES)
            transfer_rows = self._query_status_rows(db, TransferTask, ACTIVE_TRANSFER_STATUSES)

            by_drive: Dict[int, int] = {}
            for row in upload_rows:
                did = _positive_int(getattr(row, "drive_config_id", None))
                if did is not None:
                    by_drive[did] = by_drive.get(did, 0) + 1

            balance_members_cache: Dict[int, List[int]] = {}
            for row in transfer_rows:
                did = _positive_int(getattr(row, "target_drive_id", None))
                if did is not None:
                    by_drive[did] = by_drive.get(did, 0) + 1
                    continue
                bid = _positive_int(getattr(row, "balance_rule_id", None))
                if bid is not None and BalanceRuleMember is not None:
                    if bid not in balance_members_cache:
                        members = (
                            db.query(BalanceRuleMember)
                            .filter(BalanceRuleMember.balance_rule_id == bid)
                            .all()
                        )
                        balance_members_cache[bid] = [
                            int(m.drive_config_id)
                            for m in members
                            if getattr(m, "is_enabled", True)
                            and _positive_int(getattr(m, "drive_config_id", None)) is not None
                        ]
                    for m_did in balance_members_cache[bid]:
                        by_drive[m_did] = by_drive.get(m_did, 0) + 1

            u_cnt = len(upload_rows)
            t_cnt = len(transfer_rows)
            return {
                "total": u_cnt + t_cnt,
                "upload": u_cnt,
                "transfer": t_cnt,
                "by_drive": by_drive,
            }
        finally:
            db.close()


class EmbyDispatcher:
    """消费 inbox 队列、管理传输空闲门控、合并去重并派发 Emby 刷新请求。"""

    def __init__(
        self,
        state: EmbyState,
        monitor: HostTransferMonitor,
        *,
        notify_fn: Callable[..., Any] = notify_media_updated,
        refresh_fn: Callable[..., Any] = refresh_library,
        libraries_fn: Callable[..., Any] = list_libraries,
        clock: Callable[[], float] = time.time,
        logger_obj: Optional[Any] = None,
    ):
        self.state = state
        self.monitor = monitor
        self._notify_fn = notify_fn
        self._refresh_fn = refresh_fn
        self._libraries_fn = libraries_fn
        self._clock = clock
        self._logger = logger_obj
        self.lock = asyncio.Lock()
        self.stopped = False

        self._idle_since_all: Optional[float] = None
        self._idle_since_by_drive: Dict[int, float] = {}
        self._last_idle_status: Dict[str, Any] = {
            "waiting": False,
            "active_total": 0,
            "reason": "",
        }
        self._lib_cache: Optional[Tuple[str, int, float, List[Dict[str, Any]]]] = None

    def get_idle_status(self) -> Dict[str, Any]:
        return dict(self._last_idle_status)

    def _log(self, level: str, msg: str) -> None:
        if self._logger is None:
            return
        with contextlib.suppress(Exception):
            fn = getattr(self._logger, level, None)
            if fn is not None:
                fn(msg)

    def _drive_maps(self) -> Tuple[Dict[int, str], Dict[str, int]]:
        drives = self.monitor.list_drives()
        by_id: Dict[int, str] = {}
        by_name: Dict[str, int] = {}
        for d in drives:
            did = _positive_int(d.get("id"))
            name = str(d.get("name") or "").strip()
            if did is not None:
                by_id[did] = name
                if name:
                    by_name[name] = did
        return by_id, by_name

    def prepare(self) -> None:
        now = float(self._clock())
        self.state.maintain(now)

        with self.state.connect(write=True) as db:
            config = self.state.current(db)
        if not config.get("enabled"):
            return

        s_key = server_key(config)
        if not s_key or not config.get("api_key"):
            return

        self.state.diagnostic("")
        clues = self.state.take_inbox(limit=500)
        if not clues:
            return

        drives_by_id, drives_by_name = self._drive_maps()
        events_cfg = config.get("events") or {}
        quiet_sec = int(config.get("quiet_seconds") or 15)
        max_wait_sec = int(config.get("max_wait_seconds") or 120)

        consumed_ids: List[int] = []
        with self.state.connect(write=True) as db:
            config = self.state.current(db)
            s_key = server_key(config)
            if not config.get("enabled") or not s_key:
                return

            for clue in clues:
                event_ts = min(float(clue["received"]), now)
                targets = extract_event_targets(
                    clue["hook_name"],
                    clue["payload"],
                    drives_by_id=drives_by_id,
                    drives_by_name=drives_by_name,
                )
                for target in targets:
                    event_key = target["event_key"]
                    batch_id = target["batch_id"]

                    # 必须在媒体过滤与映射之前记录 seen_batches，避免目录内全是
                    # 非媒体文件或未命中映射时，后续整批钩子绕过过滤强扫根目录。
                    if target["hook_source"] == "after_transfer" and batch_id is not None:
                        self.state.mark_batch_seen(db, batch_id, event_key, event_ts)

                    if not events_cfg.get(event_key, True):
                        continue

                    if (
                        target["hook_source"] in ("after_folder_transfer", "after_sync")
                        and batch_id is not None
                        and self.state.has_batch_seen(db, batch_id)
                    ):
                        continue

                    if not target["is_dir"] and target["filename"]:
                        if not is_media_file(target["filename"], config):
                            self.state.bump_counter(db, "skipped_non_media", 1)
                            continue

                    resolved = resolve_mapping(
                        config,
                        target["drive_id"],
                        target["cloud_dir"],
                        target["filename"],
                    )
                    if resolved is None:
                        self.state.bump_counter(db, "skipped_unmapped", 1)
                        continue

                    mode = resolved["refresh_mode"]
                    if mode == "library_refresh":
                        dedup_key = f"lib:{resolved['library_id'] or resolved['emby_path']}"
                    else:
                        dedup_key = f"path:{resolved['emby_path']}"

                    sample = target["filename"] or target["cloud_dir"]
                    self.state.enqueue_batch(
                        db,
                        s_key=s_key,
                        dedup_key=dedup_key,
                        drive_id=target["drive_id"],
                        drive_name=target["drive_name"],
                        cloud_path=resolved["cloud_dir"],
                        emby_path=resolved["emby_path"],
                        library_id=resolved["library_id"],
                        library_name=resolved["library_name"],
                        refresh_mode=mode,
                        rule_id=resolved["rule_id"],
                        rule_name=resolved["rule_name"],
                        hook_source=event_key,
                        sample_file=sample,
                        now=event_ts,
                        quiet_seconds=quiet_sec,
                        max_wait_seconds=max_wait_sec,
                        manual=False,
                    )
                consumed_ids.append(clue["id"])

            if consumed_ids:
                placeholders = ",".join("?" for _ in consumed_ids)
                db.execute(f"DELETE FROM inbox WHERE id IN ({placeholders})", consumed_ids)

    def _pending_drive_ids(self, s_key: str) -> Set[int]:
        if not s_key:
            return set()
        with self.state.connect() as db:
            rows = db.execute(
                """SELECT DISTINCT drive_id FROM batches
                   WHERE server_key=? AND status IN ('waiting', 'retry') AND drive_id IS NOT NULL""",
                (s_key,),
            ).fetchall()
        return {int(r["drive_id"]) for r in rows if r["drive_id"] is not None}

    def check_idle_gate(self, config: Dict[str, Any], now: float) -> Dict[str, Any]:
        """根据 wait_transfer_idle 配置检查宿主传输队列是否空闲且满足缓冲延迟。"""
        if not config.get("wait_transfer_idle"):
            self._idle_since_all = None
            self._idle_since_by_drive.clear()
            status = {"waiting": False, "block_all": False, "blocked_drive_ids": set(), "active_total": 0, "reason": ""}
            self._last_idle_status = {"waiting": False, "active_total": 0, "reason": ""}
            return status

        counts = self.monitor.active_counts()
        delay = int(config.get("post_idle_delay_seconds") or 0)
        scope = str(config.get("idle_scope") or "all")
        active_total = int(counts.get("total") or 0)

        if scope == "all":
            if active_total > 0:
                self._idle_since_all = None
                reason = f"等待传输列表空闲（当前进行中/排队任务 {active_total} 个）"
                self._last_idle_status = {"waiting": True, "active_total": active_total, "reason": reason}
                return {"waiting": True, "block_all": True, "blocked_drive_ids": set(), "active_total": active_total, "reason": reason}
            if self._idle_since_all is None:
                self._idle_since_all = now
            elapsed = now - self._idle_since_all
            if elapsed < delay:
                rem = max(1, int(round(delay - elapsed)))
                reason = f"传输列表已空闲，等待挂载同步缓冲（约 {rem} 秒）"
                self._last_idle_status = {"waiting": True, "active_total": 0, "reason": reason}
                return {"waiting": True, "block_all": True, "blocked_drive_ids": set(), "active_total": 0, "reason": reason}
            self._last_idle_status = {"waiting": False, "active_total": 0, "reason": ""}
            return {"waiting": False, "block_all": False, "blocked_drive_ids": set(), "active_total": 0, "reason": ""}

        # scope == "same_drive"
        by_drive = counts.get("by_drive") or {}
        relevant_drives = set(by_drive.keys()) | self._pending_drive_ids(server_key(config)) | set(self._idle_since_by_drive.keys())
        blocked: Set[int] = set()
        for did in relevant_drives:
            if int(by_drive.get(did, 0)) > 0:
                self._idle_since_by_drive.pop(did, None)
                blocked.add(did)
            else:
                if did not in self._idle_since_by_drive:
                    self._idle_since_by_drive[did] = now
                if now - self._idle_since_by_drive[did] < delay:
                    blocked.add(did)

        if blocked:
            reason = f"按网盘等待传输空闲/同步缓冲（受阻网盘 {len(blocked)} 个）"
        else:
            reason = ""
        self._last_idle_status = {"waiting": bool(blocked), "active_total": active_total, "reason": reason}
        return {
            "waiting": bool(blocked),
            "block_all": False,
            "blocked_drive_ids": blocked,
            "active_total": active_total,
            "reason": reason,
        }

    async def _get_libraries_cached(self, config: Dict[str, Any]) -> Tuple[Optional[EmbyResult], List[Dict[str, Any]]]:
        s_key = server_key(config)
        auth_rev = int(config.get("auth_revision") or 0)
        now = float(self._clock())
        if self._lib_cache is not None:
            c_key, c_auth, c_ts, c_libs = self._lib_cache
            if c_key == s_key and c_auth == auth_rev and (now - c_ts) < _LIBRARY_CACHE_TTL:
                return None, c_libs

        res = await self._libraries_fn(config)
        if not res.ok:
            return res, []
        libs = res.data if isinstance(res.data, list) else []
        self._lib_cache = (s_key, auth_rev, now, libs)
        return None, libs

    async def _execute_batch(self, claimed: Dict[str, Any]) -> Tuple[EmbyResult, str]:
        config = claimed["config"]
        mode = str(claimed.get("refresh_mode") or config.get("default_refresh_mode") or "path_updated")
        emby_path = str(claimed.get("emby_path") or "")
        library_id = str(claimed.get("library_id") or "")
        update_type = str(config.get("update_type") or "Created")

        if mode == "path_updated":
            if not emby_path:
                return EmbyResult(False, kind="configuration", error="缺少 Emby 刷新路径"), "path_updated"
            res = await self._notify_fn(config, [emby_path], update_type)
            return res, "path_updated"

        if mode == "library_refresh":
            if not library_id:
                err_res, libs = await self._get_libraries_cached(config)
                if err_res is not None:
                    return err_res, "library_refresh"
                matched = match_library_by_path(libs, emby_path)
                if matched is None or not matched.get("id"):
                    return (
                        EmbyResult(
                            False,
                            kind="configuration",
                            error=f"未找到与路径 {emby_path} 匹配的 Emby 媒体库",
                        ),
                        "library_refresh",
                    )
                library_id = str(matched["id"])
            res = await self._refresh_fn(config, library_id)
            return res, "library_refresh"

        # path_with_fallback
        if emby_path:
            path_res = await self._notify_fn(config, [emby_path], update_type)
            if path_res.ok:
                return path_res, "path_updated"
            if path_res.http_status not in _FALLBACK_HTTP_STATUSES:
                return path_res, "path_updated"
        else:
            path_res = EmbyResult(False, kind="configuration", error="缺少 Emby 刷新路径")

        # 仅在 404/405（或未配置 emby_path 且已有 library_id）时回退刷新媒体库
        if not library_id and emby_path:
            err_res, libs = await self._get_libraries_cached(config)
            if err_res is not None:
                return err_res, "library_refresh_fallback"
            matched = match_library_by_path(libs, emby_path)
            if matched and matched.get("id"):
                library_id = str(matched["id"])

        if not library_id:
            return path_res, "path_updated"

        fb_res = await self._refresh_fn(config, library_id)
        return fb_res, "library_refresh_fallback"

    async def deliver(self, manual_id: Optional[int] = None) -> Optional[Tuple[EmbyResult, str]]:
        if self.stopped:
            return None

        block_all = False
        blocked_drives: Set[int] = set()
        if manual_id is None:
            with self.state.connect() as db:
                config = self.state.current(db)
            if config.get("enabled"):
                try:
                    gate = await asyncio.to_thread(self.check_idle_gate, config, float(self._clock()))
                    block_all = bool(gate["block_all"])
                    blocked_drives = set(gate["blocked_drive_ids"])
                except Exception:
                    await asyncio.to_thread(
                        self.state.diagnostic,
                        "查询宿主传输列表状态失败，暂停等待空闲门控恢复",
                    )
                    return None

        claimed = await asyncio.to_thread(
            self.state.claim,
            float(self._clock()),
            manual_id=manual_id,
            blocked_drive_ids=blocked_drives,
            block_all=block_all,
        )
        if claimed is None:
            return None

        result, actual_mode = await self._execute_batch(claimed)
        await asyncio.to_thread(
            self.state.finish,
            claimed,
            result,
            float(self._clock()),
            actual_mode,
        )
        target_desc = (
            claimed.get("emby_path")
            or claimed.get("library_name")
            or claimed.get("library_id")
            or claimed.get("cloud_path", "")
        )
        if result.ok:
            self._log(
                "info",
                f"[EmbyRefresh] 刷新完成({actual_mode}): {target_desc} -> HTTP {result.http_status or 200}",
            )
        else:
            self._log(
                "warning",
                f"[EmbyRefresh] 刷新未成功({actual_mode}, status={result.http_status or 0}): {result.error}",
            )
        return result, actual_mode

    async def run(self) -> None:
        if self.stopped or self.lock.locked():
            return
        async with self.lock:
            if self.stopped:
                return
            try:
                await asyncio.to_thread(self.prepare)
            except Exception as exc:
                self._log("warning", f"[EmbyRefresh] prepare 异常({type(exc).__name__})")
                await asyncio.to_thread(
                    self.state.diagnostic,
                    "处理传输事件失败，请检查配置或数据库状态",
                )
            try:
                await self.deliver()
            except Exception as exc:
                self._log("warning", f"[EmbyRefresh] deliver 异常({type(exc).__name__})")
                await asyncio.to_thread(
                    self.state.diagnostic,
                    "Emby 刷新派发异常，已保存任务将在租约过期后恢复",
                )

    async def close(self) -> None:
        self.stopped = True
        async with self.lock:
            pass

    async def test_refresh(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """手工立即测试一次 Emby 刷新（绕过传输空闲门控与防抖，复用持久化队列与历史）。"""
        async with self.lock:
            if self.stopped:
                raise ValueError("插件正在停止")

            with self.state.connect(write=True) as db:
                config = self.state.current(db)
            s_key = server_key(config)
            if not s_key or not config.get("api_key"):
                raise ValueError("请先填写并保存 Emby 服务地址与 API Key")

            cloud_path_raw = str(payload.get("cloud_path") or "").strip()
            emby_path_raw = str(payload.get("emby_path") or "").strip()
            library_id = str(payload.get("library_id") or "").strip()
            library_name = str(payload.get("library_name") or "").strip()
            filename = str(payload.get("filename") or "").strip()
            drive_id = _positive_int(payload.get("drive_id"))
            req_mode = str(payload.get("refresh_mode") or "").strip()

            drives_by_id, _ = self._drive_maps()
            drive_name = drives_by_id.get(drive_id, "") if drive_id else ""

            if cloud_path_raw:
                norm_cloud = normalize_cloud_path(cloud_path_raw, allow_root=True)
                resolved = resolve_mapping(config, drive_id, norm_cloud, filename)
                if resolved is None:
                    raise ValueError("该网盘和云端目录未命中任何已启用的映射规则")
                target_cloud = resolved["cloud_dir"]
                target_emby = resolved["emby_path"]
                target_lib_id = library_id or resolved["library_id"]
                target_lib_name = library_name or resolved["library_name"]
                target_mode = req_mode or resolved["refresh_mode"]
                rule_id = resolved["rule_id"]
                rule_name = resolved["rule_name"]
            elif emby_path_raw or library_id:
                target_cloud = "(手动指定)"
                if emby_path_raw:
                    style = detect_path_style(emby_path_raw, "auto")
                    target_emby = normalize_emby_prefix(emby_path_raw, style)
                else:
                    target_emby = ""
                target_lib_id = library_id
                target_lib_name = library_name
                target_mode = req_mode or (
                    "library_refresh" if (library_id and not target_emby) else config.get("default_refresh_mode", "path_updated")
                )
                rule_id = "manual"
                rule_name = "手动测试"
            else:
                raise ValueError("请填写云端路径，或直接指定 Emby 路径 / 媒体库")

            dedup_key = f"manual:{target_lib_id or target_emby}:{time.time()}"

            def _enqueue():
                with self.state.connect(write=True) as db:
                    return self.state.enqueue_batch(
                        db,
                        s_key=s_key,
                        dedup_key=dedup_key,
                        drive_id=drive_id,
                        drive_name=drive_name,
                        cloud_path=target_cloud,
                        emby_path=target_emby,
                        library_id=target_lib_id,
                        library_name=target_lib_name,
                        refresh_mode=target_mode,
                        rule_id=rule_id,
                        rule_name=rule_name,
                        hook_source="manual",
                        sample_file=filename or target_cloud,
                        now=float(self._clock()),
                        quiet_seconds=0,
                        max_wait_seconds=0,
                        manual=True,
                    )

            batch_id = await asyncio.to_thread(_enqueue)
            delivered = await self.deliver(manual_id=batch_id)
            if delivered is None:
                return {
                    "ok": False,
                    "queued": True,
                    "actual_mode": target_mode,
                    "message": "当前已有刷新请求正在发送，已加入待处理队列",
                }
            res, actual_mode = delivered
            return {
                "ok": bool(res.ok),
                "queued": False,
                "actual_mode": actual_mode,
                "http_status": res.http_status,
                "emby_path": target_emby,
                "library_id": target_lib_id,
                "message": "刷新通知已发送至 Emby" if res.ok else res.error,
            }
