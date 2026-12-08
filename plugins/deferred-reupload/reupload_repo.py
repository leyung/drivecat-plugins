"""
宿主传输任务仓库与路径/目标网盘解析（纯标准库实现）。

兼容真实 DriveCat SQLAlchemy 会话与 DevRT MockDb：
  - 所有数据库查询均使用简单的等值/范围谓词 + 按主键分页（limit=500），
    不依赖 SQLAlchemy 高级运算符（如 or_、desc 等）。
  - 每次读写均使用短会话并在 finally 中关闭。
"""

from dataclasses import dataclass
from datetime import date, datetime, timezone
import logging
from pathlib import PurePosixPath
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple


logger = logging.getLogger(__name__)

DEFERRED_STATUSES: Tuple[str, ...] = ("quota_pending", "deferred")
TASK_KINDS: Tuple[str, ...] = ("upload", "transfer")
PAGE_SIZE = 500
ACTIVE_SIBLING_STATUSES = ("pending", "running", "quota_pending", "deferred", "failed")


@dataclass
class HostModels:
    """宿主白名单 ORM 模型集合（测试可注入假模型）。"""

    UploadTask: Any
    WatchRule: Any
    UploadTarget: Any
    TransferTask: Any
    SyncRule: Any
    BalanceRule: Any = None
    BalanceRuleMember: Any = None
    QuotaUsage: Any = None


def load_host_models() -> HostModels:
    """延迟加载 DriveCat 宿主表模型（或 DevRT 注入的替身模型）。"""
    from app.models.watch import UploadTarget, UploadTask, WatchRule
    from app.models.transfer import TransferTask
    from app.models.sync import SyncRule

    try:
        from app.models.balance import BalanceRule, BalanceRuleMember
    except ImportError:
        BalanceRule = None
        BalanceRuleMember = None

    try:
        from app.models.quota import QuotaUsage
    except ImportError:
        QuotaUsage = None

    return HostModels(
        UploadTask=UploadTask,
        WatchRule=WatchRule,
        UploadTarget=UploadTarget,
        TransferTask=TransferTask,
        SyncRule=SyncRule,
        BalanceRule=BalanceRule,
        BalanceRuleMember=BalanceRuleMember,
        QuotaUsage=QuotaUsage,
    )


def normalize_posix_path(raw: Optional[str]) -> str:
    """规范化远程 POSIX 路径（统一斜杠、去重、保证前导 `/`）。"""
    text = str(raw or "").replace("\\", "/").strip()
    if not text:
        return "/"
    parts = [p for p in text.split("/") if p and p != "."]
    return "/" + "/".join(parts) if parts else "/"


def _safe_filename(name: Optional[str]) -> str:
    text = str(name or "").replace("\\", "/").strip().split("/")[-1]
    if text in ("", ".", ".."):
        return "unnamed"
    return text


def split_remote_target(
    remote_path: Optional[str],
    filename_hint: Optional[str],
    target_base_dir: Optional[str] = None,
) -> Tuple[str, str]:
    """
    将任务记录中的远程路径拆分为 `(远程父目录, 目标文件名)`。

    兼容两类存储格式：
      1. 完整文件远程路径，如 `/影视/剧集/S01E01.mkv`
      2. 仅目录路径（如 `/`、`/影视/` 或与规则 `target_base_dir` 完全一致）
    """
    hint = _safe_filename(filename_hint)
    raw = str(remote_path or "").replace("\\", "/").strip()
    if not raw:
        return ("/", hint)

    explicit_dir = raw.endswith("/")
    norm = normalize_posix_path(raw)
    if norm == "/":
        return ("/", hint)
    if explicit_dir:
        return (norm, hint)
    if target_base_dir is not None and norm == normalize_posix_path(target_base_dir):
        return (norm, hint)

    p = PurePosixPath(norm)
    parent = str(p.parent)
    if parent in ("", "."):
        parent = "/"
    name = _safe_filename(p.name) if p.name else hint
    return (parent, name)


def timestamp_from_value(val: Any) -> Optional[float]:
    """把 datetime / int / float / ISO 字符串转为 Unix 时间戳。"""
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, datetime):
        if val.tzinfo is None:
            return val.replace(tzinfo=timezone.utc).timestamp()
        return val.timestamp()
    if isinstance(val, str):
        try:
            dt = datetime.fromisoformat(val)
            return timestamp_from_value(dt)
        except ValueError:
            return None
    return None


def now_matching_column_type(sample_val: Any) -> Any:
    """生成与宿主列值类型一致的当前时间（兼容 Unix 秒数、naive/aware datetime）。"""
    if isinstance(sample_val, (int, float)):
        return time.time()
    if isinstance(sample_val, datetime):
        if sample_val.tzinfo is None:
            return datetime.now(timezone.utc).replace(tzinfo=None)
        return datetime.now(timezone.utc)
    return datetime.now(timezone.utc)


def _paginate_rows(db: Any, model: Any, *predicates: Any) -> List[Any]:
    """按主键升序分页拉取所有匹配记录，避免单次全表查询丢行或超时。"""
    if model is None:
        return []
    out: List[Any] = []
    cursor = 0
    while True:
        rows = (
            db.query(model)
            .filter(*predicates, model.id > cursor)
            .order_by(model.id)
            .limit(PAGE_SIZE)
            .all()
        )
        if not rows:
            break
        out.extend(rows)
        last_id = getattr(rows[-1], "id", None)
        if last_id is None or last_id <= cursor:
            break
        cursor = last_id
    return out


class ReuploadRepository:
    """封装对宿主上传/转存任务及关联规则的读写操作。"""

    def __init__(
        self,
        db_getter: Callable[[], Any],
        drives_lister: Callable[[], List[Dict[str, Any]]],
        models: Optional[HostModels] = None,
    ):
        self._db_getter = db_getter
        self._drives_lister = drives_lister
        self._models = models
        self._lock = threading.RLock()
        self._rr_counters: Dict[int, int] = {}
        self._weight_picks: Dict[Tuple[int, int], int] = {}

    @property
    def models(self) -> HostModels:
        if self._models is None:
            self._models = load_host_models()
        return self._models

    def list_drives(self) -> List[Dict[str, Any]]:
        """返回脱敏网盘摘要列表。"""
        drives = self._drives_lister() or []
        return [dict(d) for d in drives]

    def _load_reference_maps(
        self,
        db: Any,
        load_quota: bool = True,
    ) -> Dict[str, Any]:
        m = self.models
        watch_rules = {r.id: r for r in _paginate_rows(db, m.WatchRule)}
        upload_targets = {t.id: t for t in _paginate_rows(db, m.UploadTarget)}
        sync_rules = {s.id: s for s in _paginate_rows(db, m.SyncRule)}
        balance_rules = {b.id: b for b in _paginate_rows(db, m.BalanceRule)}
        members_by_rule: Dict[int, List[Any]] = {}
        for mem in _paginate_rows(db, m.BalanceRuleMember):
            members_by_rule.setdefault(mem.balance_rule_id, []).append(mem)

        quota_by_drive: Dict[int, int] = {}
        if load_quota and m.QuotaUsage is not None:
            today = date.today()
            for q in db.query(m.QuotaUsage).filter(m.QuotaUsage.usage_date == today).all():
                did = getattr(q, "drive_config_id", None)
                if did is not None:
                    quota_by_drive[did] = quota_by_drive.get(did, 0) + int(getattr(q, "bytes_used", 0) or 0)

        drives_list = self.list_drives()
        drives_map = {d["id"]: d for d in drives_list if "id" in d}

        return {
            "watch_rules": watch_rules,
            "upload_targets": upload_targets,
            "sync_rules": sync_rules,
            "balance_rules": balance_rules,
            "members_by_rule": members_by_rule,
            "quota_by_drive": quota_by_drive,
            "drives_list": drives_list,
            "drives_map": drives_map,
        }

    def _pick_balance_drive(
        self,
        balance_rule_id: Optional[int],
        refs: Dict[str, Any],
        ephemeral_rr: Optional[Dict[int, int]] = None,
        ephemeral_weights: Optional[Dict[Tuple[int, int], int]] = None,
    ) -> Tuple[Optional[int], str]:
        """根据均衡组策略解析可用目标网盘；返回 `(drive_id, error_reason)`。"""
        if not balance_rule_id:
            return (None, "未配置目标网盘或均衡组")

        rule = refs["balance_rules"].get(balance_rule_id)
        if rule is None:
            return (None, f"均衡组 #{balance_rule_id} 不存在")
        if not getattr(rule, "is_enabled", True):
            return (None, f"均衡组「{getattr(rule, 'name', balance_rule_id)}」已禁用")

        members = refs["members_by_rule"].get(balance_rule_id, [])
        drives_map = refs["drives_map"]
        active_members = [
            mem
            for mem in members
            if getattr(mem, "is_enabled", True)
            and drives_map.get(mem.drive_config_id, {}).get("is_active")
        ]
        if not active_members:
            return (None, f"均衡组「{getattr(rule, 'name', balance_rule_id)}」无可用已启用网盘成员")

        strategy = str(getattr(rule, "strategy", "round_robin") or "round_robin")
        rr_store = ephemeral_rr if ephemeral_rr is not None else self._rr_counters
        weight_store = ephemeral_weights if ephemeral_weights is not None else self._weight_picks

        if strategy == "quota_first":
            quota_map = refs["quota_by_drive"]
            chosen = min(
                active_members,
                key=lambda mem: (quota_map.get(mem.drive_config_id, 0), mem.id),
            )
            return (chosen.drive_config_id, "")

        if strategy == "weighted":
            def _score(mem: Any) -> Tuple[float, int]:
                w = float(getattr(mem, "weight", 1.0) or 1.0)
                if w <= 0:
                    w = 0.01
                used_picks = weight_store.get((balance_rule_id, mem.drive_config_id), 0)
                return (w / (1 + used_picks), -mem.id)

            chosen = max(active_members, key=_score)
            key = (balance_rule_id, chosen.drive_config_id)
            weight_store[key] = weight_store.get(key, 0) + 1
            return (chosen.drive_config_id, "")

        # 默认 round_robin
        idx = rr_store.get(balance_rule_id, 0) % len(active_members)
        rr_store[balance_rule_id] = rr_store.get(balance_rule_id, 0) + 1
        return (active_members[idx].drive_config_id, "")

    def _enrich_upload_row(
        self,
        row: Any,
        refs: Dict[str, Any],
        ephemeral_rr: Optional[Dict[int, int]] = None,
        ephemeral_weights: Optional[Dict[Tuple[int, int], int]] = None,
    ) -> Dict[str, Any]:
        watch_rule = refs["watch_rules"].get(getattr(row, "watch_rule_id", None))
        target = refs["upload_targets"].get(getattr(row, "upload_target_id", None))
        drives_map = refs["drives_map"]

        balance_rule_id = getattr(target, "balance_rule_id", None) if target is not None else None
        balance_rule = refs["balance_rules"].get(balance_rule_id) if balance_rule_id else None

        direct_drive_id = getattr(row, "drive_config_id", None)
        target_drive_id: Optional[int] = direct_drive_id
        resolved_via = "direct" if direct_drive_id else "unresolved"
        resolve_error = ""

        if target_drive_id is None and target is not None:
            if getattr(target, "drive_config_id", None):
                target_drive_id = target.drive_config_id
                resolved_via = "target"
            elif balance_rule_id:
                target_drive_id, resolve_error = self._pick_balance_drive(
                    balance_rule_id, refs, ephemeral_rr, ephemeral_weights
                )
                if target_drive_id is not None:
                    resolved_via = "balance_group"

        drive_info = drives_map.get(target_drive_id) if target_drive_id is not None else None
        local_path = str(getattr(row, "local_path", "") or "")
        filename = _safe_filename(local_path)
        target_base_dir = getattr(target, "remote_path", None) if target is not None else None
        remote_dir, target_filename = split_remote_target(
            getattr(row, "remote_path", ""),
            filename,
            target_base_dir=target_base_dir,
        )

        return {
            "key": f"upload:{row.id}",
            "kind": "upload",
            "id": row.id,
            "status": str(getattr(row, "status", "") or ""),
            "filename": filename,
            "file_size": int(getattr(row, "file_size", 0) or 0),
            "retry_count": int(getattr(row, "retry_count", 0) or 0),
            "error_message": getattr(row, "error_message", None) or "",
            "origin_type": str(getattr(row, "origin_type", "") or "watcher"),
            "created_at": timestamp_from_value(getattr(row, "created_at", None)),
            "quota_reserved": bool(getattr(row, "quota_reserved", False)),
            "watch_rule_id": getattr(row, "watch_rule_id", None),
            "watch_rule_name": getattr(watch_rule, "name", "") if watch_rule else "",
            "watch_local_root": getattr(watch_rule, "local_path", "") if watch_rule else "",
            "post_action": str(getattr(watch_rule, "post_action", "keep") or "keep") if watch_rule else "keep",
            "archive_path": getattr(watch_rule, "archive_path", None) or "" if watch_rule else "",
            "upload_target_id": getattr(row, "upload_target_id", None),
            "local_path": local_path,
            "remote_path": str(getattr(row, "remote_path", "") or ""),
            "remote_dir": remote_dir,
            "target_filename": target_filename,
            "target_base_dir": target_base_dir or "",
            "target_drive_id": target_drive_id,
            "target_drive_name": drive_info.get("name", "") if drive_info else "",
            "target_drive_type": drive_info.get("drive_type", "") if drive_info else "",
            "target_drive_active": bool(drive_info.get("is_active", False)) if drive_info else False,
            "target_drive_resolved_via": resolved_via,
            "target_resolve_error": resolve_error,
            "balance_rule_id": balance_rule_id,
            "balance_rule_name": getattr(balance_rule, "name", "") if balance_rule else "",
            "file_mtime": getattr(row, "file_mtime", None),
        }

    def _enrich_transfer_row(
        self,
        row: Any,
        refs: Dict[str, Any],
        ephemeral_rr: Optional[Dict[int, int]] = None,
        ephemeral_weights: Optional[Dict[Tuple[int, int], int]] = None,
    ) -> Dict[str, Any]:
        sync_rule = refs["sync_rules"].get(getattr(row, "sync_rule_id", None))
        drives_map = refs["drives_map"]

        balance_rule_id = getattr(row, "balance_rule_id", None) or (
            getattr(sync_rule, "balance_rule_id", None) if sync_rule else None
        )
        balance_rule = refs["balance_rules"].get(balance_rule_id) if balance_rule_id else None

        direct_target_id = getattr(row, "target_drive_id", None)
        target_drive_id: Optional[int] = direct_target_id
        resolved_via = "direct" if direct_target_id else "unresolved"
        resolve_error = ""

        if target_drive_id is None:
            if sync_rule is not None and getattr(sync_rule, "target_drive_id", None) and getattr(sync_rule, "target_type", "drive") != "balance_group":
                target_drive_id = sync_rule.target_drive_id
                resolved_via = "sync_rule"
            elif balance_rule_id:
                target_drive_id, resolve_error = self._pick_balance_drive(
                    balance_rule_id, refs, ephemeral_rr, ephemeral_weights
                )
                if target_drive_id is not None:
                    resolved_via = "balance_group"

        source_drive_id = getattr(row, "source_drive_id", None)
        src_drive = drives_map.get(source_drive_id) if source_drive_id is not None else None
        dst_drive = drives_map.get(target_drive_id) if target_drive_id is not None else None

        filename = _safe_filename(getattr(row, "filename", None) or getattr(row, "source_path", ""))
        target_base_dir = getattr(sync_rule, "target_path", None) if sync_rule is not None else None
        remote_dir, target_filename = split_remote_target(
            getattr(row, "target_path", ""),
            filename,
            target_base_dir=target_base_dir,
        )

        return {
            "key": f"transfer:{row.id}",
            "kind": "transfer",
            "id": row.id,
            "status": str(getattr(row, "status", "") or ""),
            "filename": filename,
            "file_size": int(getattr(row, "file_size", 0) or 0),
            "retry_count": 0,
            "error_message": getattr(row, "error_message", None) or "",
            "origin_type": str(getattr(row, "origin_type", "") or "manual"),
            "created_at": timestamp_from_value(getattr(row, "created_at", None)),
            "quota_reserved": bool(getattr(row, "quota_reserved", False)),
            "source_drive_id": source_drive_id,
            "source_drive_name": src_drive.get("name", "") if src_drive else "",
            "source_drive_type": src_drive.get("drive_type", "") if src_drive else "",
            "source_drive_active": bool(src_drive.get("is_active", False)) if src_drive else False,
            "source_path": normalize_posix_path(getattr(row, "source_path", "")),
            "source_file_id": getattr(row, "source_file_id", None) or "",
            "target_drive_id": target_drive_id,
            "target_drive_name": dst_drive.get("name", "") if dst_drive else "",
            "target_drive_type": dst_drive.get("drive_type", "") if dst_drive else "",
            "target_drive_active": bool(dst_drive.get("is_active", False)) if dst_drive else False,
            "target_drive_resolved_via": resolved_via,
            "target_resolve_error": resolve_error,
            "target_path": str(getattr(row, "target_path", "") or ""),
            "remote_dir": remote_dir,
            "target_filename": target_filename,
            "target_base_dir": target_base_dir or "",
            "sync_rule_id": getattr(row, "sync_rule_id", None),
            "sync_rule_name": getattr(sync_rule, "name", "") if sync_rule else "",
            "balance_rule_id": balance_rule_id,
            "balance_rule_name": getattr(balance_rule, "name", "") if balance_rule else "",
            "bytes_transferred": int(getattr(row, "bytes_transferred", 0) or 0),
        }

    def list_deferred_tasks(
        self,
        kinds: Optional[Iterable[str]] = None,
        statuses: Optional[Iterable[str]] = None,
        drive_ids: Optional[Iterable[int]] = None,
        search: str = "",
        limit: int = 200,
        offset: int = 0,
        sort_order: str = "asc",
    ) -> Dict[str, Any]:
        """查询当前所有暂缓（quota_pending / deferred）任务列表与统计摘要。"""
        req_kinds = [k for k in (kinds or TASK_KINDS) if k in TASK_KINDS] or list(TASK_KINDS)
        req_statuses = [s for s in (statuses or DEFERRED_STATUSES) if s in DEFERRED_STATUSES] or list(DEFERRED_STATUSES)
        drive_filter = {int(d) for d in drive_ids if d is not None} if drive_ids else None
        kw = (search or "").strip().lower()

        ephemeral_rr: Dict[int, int] = {}
        ephemeral_weights: Dict[Tuple[int, int], int] = {}

        db = self._db_getter()
        try:
            refs = self._load_reference_maps(db, load_quota=True)
            all_items: List[Dict[str, Any]] = []
            m = self.models

            if "upload" in req_kinds:
                for st in req_statuses:
                    rows = _paginate_rows(db, m.UploadTask, m.UploadTask.status == st)
                    for row in rows:
                        all_items.append(self._enrich_upload_row(row, refs, ephemeral_rr, ephemeral_weights))

            if "transfer" in req_kinds:
                for st in req_statuses:
                    rows = _paginate_rows(db, m.TransferTask, m.TransferTask.status == st)
                    for row in rows:
                        all_items.append(self._enrich_transfer_row(row, refs, ephemeral_rr, ephemeral_weights))
        finally:
            db.close()

        filtered: List[Dict[str, Any]] = []
        for item in all_items:
            if drive_filter is not None and item.get("target_drive_id") not in drive_filter:
                continue
            if kw:
                haystack = " ".join(
                    str(item.get(k) or "")
                    for k in (
                        "filename",
                        "local_path",
                        "source_path",
                        "remote_path",
                        "target_path",
                        "watch_rule_name",
                        "sync_rule_name",
                        "balance_rule_name",
                        "target_drive_name",
                        "source_drive_name",
                        "error_message",
                    )
                ).lower()
                if kw not in haystack:
                    continue
            filtered.append(item)

        reverse = sort_order == "desc"
        filtered.sort(
            key=lambda x: (
                x.get("created_at") or 0.0,
                0 if x["kind"] == "upload" else 1,
                x["id"],
            ),
            reverse=reverse,
        )

        # 汇总统计
        by_drive_map: Dict[str, Dict[str, Any]] = {}
        total_bytes = 0
        upload_count = 0
        transfer_count = 0
        quota_pending_count = 0
        deferred_count = 0

        for item in filtered:
            sz = int(item.get("file_size") or 0)
            total_bytes += sz
            if item["kind"] == "upload":
                upload_count += 1
            else:
                transfer_count += 1
            if item["status"] == "quota_pending":
                quota_pending_count += 1
            elif item["status"] == "deferred":
                deferred_count += 1

            did = item.get("target_drive_id")
            dkey = str(did) if did is not None else "unresolved"
            if dkey not in by_drive_map:
                by_drive_map[dkey] = {
                    "drive_id": did,
                    "drive_name": item.get("target_drive_name") or ("未分配网盘" if did is None else f"网盘 #{did}"),
                    "count": 0,
                    "bytes": 0,
                }
            by_drive_map[dkey]["count"] += 1
            by_drive_map[dkey]["bytes"] += sz

        summary = {
            "total_count": len(filtered),
            "total_bytes": total_bytes,
            "upload_count": upload_count,
            "transfer_count": transfer_count,
            "quota_pending_count": quota_pending_count,
            "deferred_count": deferred_count,
            "by_drive": list(by_drive_map.values()),
        }

        safe_offset = max(0, int(offset))
        safe_limit = max(0, int(limit))
        page_items = filtered[safe_offset:safe_offset + safe_limit] if safe_limit > 0 else []

        return {
            "summary": summary,
            "items": page_items,
            "total": len(filtered),
            "drives": refs["drives_list"],
        }

    def get_task_snapshot(self, kind: str, task_id: int) -> Optional[Dict[str, Any]]:
        """按类型与 ID 重新读取单条任务的最新宿主快照。"""
        if kind not in TASK_KINDS:
            return None
        m = self.models
        model = m.UploadTask if kind == "upload" else m.TransferTask
        db = self._db_getter()
        try:
            row = db.query(model).filter(model.id == task_id).first()
            if row is None:
                return None
            refs = self._load_reference_maps(db, load_quota=True)
            with self._lock:
                if kind == "upload":
                    return self._enrich_upload_row(row, refs)
                return self._enrich_transfer_row(row, refs)
        finally:
            db.close()

    def claim_for_direct_run(self, kind: str, task_id: int) -> Tuple[bool, str, Optional[str]]:
        """乐观校验任务仍处于暂缓态，并将其原子标记为 `running`。"""
        m = self.models
        model = m.UploadTask if kind == "upload" else m.TransferTask
        db = self._db_getter()
        try:
            row = db.query(model).filter(model.id == task_id).first()
            if row is None:
                return (False, "任务记录已不存在", None)
            original_status = str(getattr(row, "status", "") or "")
            if original_status not in DEFERRED_STATUSES:
                return (False, f"任务状态已变更为 {original_status}，已跳过", original_status)
            row.status = "running"
            row.error_message = None
            db.commit()
            return (True, "", original_status)
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def mark_direct_success(
        self,
        kind: str,
        task_id: int,
        resolved_drive_id: Optional[int],
        uploaded_size: int,
    ) -> None:
        """插件直传成功后，将宿主任务更新为 `success` 并记录完成时间。"""
        m = self.models
        model = m.UploadTask if kind == "upload" else m.TransferTask
        db = self._db_getter()
        try:
            row = db.query(model).filter(model.id == task_id).first()
            if row is None:
                return
            sample_time = getattr(row, "completed_at", None)
            if sample_time is None:
                sample_time = getattr(row, "created_at", None)
            row.status = "success"
            row.error_message = None
            row.quota_reserved = False
            row.completed_at = now_matching_column_type(sample_time)

            if kind == "upload":
                if getattr(row, "drive_config_id", None) is None and resolved_drive_id is not None:
                    row.drive_config_id = resolved_drive_id
            else:
                if getattr(row, "target_drive_id", None) is None and resolved_drive_id is not None:
                    row.target_drive_id = resolved_drive_id
                row.bytes_transferred = int(uploaded_size or getattr(row, "file_size", 0) or 0)

            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def restore_after_failure(
        self,
        kind: str,
        task_id: int,
        original_status: str,
        error_message: str,
        increment_retry: bool = True,
    ) -> None:
        """直传失败或中断后恢复原暂缓状态并记录错误详情。"""
        m = self.models
        model = m.UploadTask if kind == "upload" else m.TransferTask
        restore_status = original_status if original_status in DEFERRED_STATUSES else "quota_pending"
        msg = (error_message or "重传失败")[:1000]
        db = self._db_getter()
        try:
            row = db.query(model).filter(model.id == task_id).first()
            if row is None:
                return
            if getattr(row, "status", None) == "running":
                row.status = restore_status
            row.error_message = msg
            if kind == "upload" and increment_retry:
                row.retry_count = int(getattr(row, "retry_count", 0) or 0) + 1
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def reset_to_pending(self, kind: str, task_id: int) -> Tuple[bool, str]:
        """将暂缓任务重置为 `pending` 并清空错误与配额预扣标记，交由宿主调度上传。"""
        m = self.models
        model = m.UploadTask if kind == "upload" else m.TransferTask
        db = self._db_getter()
        try:
            row = db.query(model).filter(model.id == task_id).first()
            if row is None:
                return (False, "任务记录已不存在")
            cur_status = str(getattr(row, "status", "") or "")
            if cur_status not in DEFERRED_STATUSES:
                return (False, f"任务状态已变更为 {cur_status}，已跳过")
            row.status = "pending"
            row.error_message = None
            row.quota_reserved = False
            if kind == "transfer":
                row.bytes_transferred = 0
            db.commit()
            return (True, "")
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def can_apply_upload_post_action(
        self,
        watch_rule_id: Optional[int],
        local_path: str,
        completed_task_id: int,
    ) -> Tuple[bool, str]:
        """
        多目标安全校验：同一监控规则下同一本地文件仍有其他未成功目标或进行中兄弟任务时，
        绝不删除或移动本地源文件。
        """
        if not watch_rule_id:
            return (False, "缺少关联监控规则 ID，跳过本地后处理")

        m = self.models
        db = self._db_getter()
        try:
            targets = _paginate_rows(
                db,
                m.UploadTarget,
                m.UploadTarget.watch_rule_id == watch_rule_id,
            )
            enabled_target_ids = {
                t.id for t in targets if getattr(t, "is_enabled", True)
            }

            rule_tasks = _paginate_rows(
                db,
                m.UploadTask,
                m.UploadTask.watch_rule_id == watch_rule_id,
            )
            siblings = [
                t for t in rule_tasks if str(getattr(t, "local_path", "") or "") == local_path
            ]

            current_row = next((t for t in siblings if t.id == completed_task_id), None)
            if current_row is None or getattr(current_row, "status", None) != "success":
                return (False, "当前任务状态非 success，跳过本地后处理")

            # 按 upload_target_id 取最新一条任务判断各目标最新状态
            latest_by_target: Dict[int, Any] = {}
            untargeted_active = False
            for t in siblings:
                tid = getattr(t, "upload_target_id", None)
                if tid is None:
                    if t.id != completed_task_id and getattr(t, "status", None) in ACTIVE_SIBLING_STATUSES:
                        untargeted_active = True
                    continue
                prev = latest_by_target.get(tid)
                if prev is None or t.id > prev.id:
                    latest_by_target[tid] = t

            if untargeted_active:
                return (False, "同文件存在未完成兄弟上传任务，保留本地文件")

            for target_id in enabled_target_ids:
                latest = latest_by_target.get(target_id)
                if latest is None or getattr(latest, "status", None) != "success":
                    return (False, f"同文件仍有启用上传目标 #{target_id} 未完成，保留本地文件")

            for tid, latest in latest_by_target.items():
                if getattr(latest, "status", None) in ACTIVE_SIBLING_STATUSES:
                    return (False, f"同文件在目标 #{tid} 仍有未完成任务，保留本地文件")

            return (True, "")
        finally:
            db.close()
