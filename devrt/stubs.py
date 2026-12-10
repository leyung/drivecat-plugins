"""
Plugin Dev Runtime — 插件 SDK 存根。

从 DriveCat app/plugin/base.py 精简提取，零外部依赖（不 import 任何 DriveCat 内部模块）。
插件 main.py 中 `from app.plugin.base import ...` 通过 sys.modules 注入指向本模块。
"""

import hashlib
import shutil
from abc import ABC, abstractmethod
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    from pydantic import BaseModel
except ImportError:  # 允许无 pydantic 环境下复用 MockDb 与模型存根
    class BaseModel:
        def __init__(self, **kwargs):
            for k, v in kwargs.items():
                setattr(self, k, v)


# ── ID 派生 ──


def derive_plugin_id(source_url: str, name: str) -> str:
    """从 source_url + name 派生 plugin_id。"""
    raw = f"{source_url}:{name}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


# ── 数据模型 ──


class PluginUIHook(BaseModel):
    """描述插件在宿主中的一个 UI 挂载点。"""
    position: str
    label: str
    icon: str = ""
    match: Dict[str, Any] = {}
    entry: str = ""  # 可选，覆盖 PluginUIManifest.entry 实现多入口（与宿主一致）


class PluginUIManifest(BaseModel):
    """插件 UI 嵌入声明。"""
    mode: str = "iframe"
    entry: str = "ui/index.html"
    hooks: List[PluginUIHook] = []


class PluginMeta(BaseModel):
    """插件元信息（manifest.json 映射）。"""
    name: str
    version: str = "0.0.0"
    author: str = ""
    description: str = ""
    hooks: List[str] = []
    permissions: List[str] = []
    source: str = "community"
    entry: str = "main.Plugin"
    source_url: str = ""
    plugin_id: str = ""
    icon: str = ""
    ui: Optional[PluginUIManifest] = None


# ── 钩子上下文 ──


class HookContext(BaseModel):
    """传递给钩子 handler 的上下文载体。"""
    model_config = {"arbitrary_types_allowed": True}

    hook_name: str
    data: Dict[str, Any] = {}

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self.data[key] = value


class HookResult(BaseModel):
    """钩子分发的聚合结果。"""
    success: bool = True
    modified: bool = False
    data: Dict[str, Any] = {}
    errors: List[str] = []


# ── 文件信息 ──


class FileInfo:
    """精简版文件信息，兼容 DriveCat drives.base.FileInfo 接口。"""

    def __init__(
        self,
        id: str,
        name: str,
        size: int = 0,
        is_dir: bool = False,
        parent_id: str = "0",
        modified_time: Optional[str] = None,
        mime_type: str = "",
        content_hash: Optional[str] = None,
        download_id: Optional[str] = None,
    ):
        self.id = id
        self.name = name
        self.size = size
        self.is_dir = is_dir
        self.parent_id = parent_id
        self.modified_time = modified_time
        self.modified_at = modified_time
        self.mime_type = mime_type
        # 文件内容 SHA1（小写 40 位十六进制），目录 / 无哈希文件为 None
        self.content_hash = content_hash
        # 下载专用标识（如 115 pickcode），None 时回退到 id
        self.download_id = download_id


# ── FileProxy（完整实现，从 base.py 复制） ──


class FileProxy:
    """
    权限受限的文件系统代理。

    将所有文件操作限制在 plugin_data/{plugin_id}/ 目录内，
    通过 resolve() + is_relative_to 检查防止路径遍历攻击。

    权限：
        fs.read  → read_bytes / read_text / list_dir / exists
        fs.write → write_bytes / write_text / mkdir / delete
    """

    def __init__(self, root_dir: Path, can_read: bool, can_write: bool):
        self._root = root_dir.resolve()
        self._can_read = can_read
        self._can_write = can_write
        self._root.mkdir(parents=True, exist_ok=True)

    def _resolve(self, rel_path: str) -> Path:
        """将相对路径解析为绝对路径，并检查是否在允许的根目录内。"""
        if Path(rel_path).is_absolute():
            raise PermissionError(f"Absolute paths are not allowed: {rel_path}")
        target = (self._root / rel_path).resolve()
        if not target.is_relative_to(self._root):
            raise PermissionError(
                f"Path traversal blocked: '{rel_path}' escapes plugin data directory"
            )
        return target

    @property
    def root(self) -> str:
        """返回插件数据目录的绝对路径（只读）。"""
        return str(self._root)

    # ── 读操作 ──

    def read_bytes(self, path: str) -> bytes:
        if not self._can_read:
            raise PermissionError("Plugin does not have 'fs.read' permission")
        target = self._resolve(path)
        if not target.is_file():
            raise FileNotFoundError(f"File not found: {path}")
        return target.read_bytes()

    def read_text(self, path: str, encoding: str = "utf-8") -> str:
        if not self._can_read:
            raise PermissionError("Plugin does not have 'fs.read' permission")
        target = self._resolve(path)
        if not target.is_file():
            raise FileNotFoundError(f"File not found: {path}")
        return target.read_text(encoding=encoding)

    def list_dir(self, path: str = ".") -> List[str]:
        if not self._can_read:
            raise PermissionError("Plugin does not have 'fs.read' permission")
        target = self._resolve(path)
        if not target.is_dir():
            raise FileNotFoundError(f"Directory not found: {path}")
        return sorted([p.name for p in target.iterdir()])

    def exists(self, path: str) -> bool:
        if not self._can_read:
            raise PermissionError("Plugin does not have 'fs.read' permission")
        return self._resolve(path).exists()

    # ── 写操作 ──

    def write_bytes(self, path: str, data: bytes) -> None:
        if not self._can_write:
            raise PermissionError("Plugin does not have 'fs.write' permission")
        target = self._resolve(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def write_text(self, path: str, data: str, encoding: str = "utf-8") -> None:
        if not self._can_write:
            raise PermissionError("Plugin does not have 'fs.write' permission")
        target = self._resolve(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(data, encoding=encoding)

    def mkdir(self, path: str) -> None:
        if not self._can_write:
            raise PermissionError("Plugin does not have 'fs.write' permission")
        self._resolve(path).mkdir(parents=True, exist_ok=True)

    def delete(self, path: str) -> None:
        if not self._can_write:
            raise PermissionError("Plugin does not have 'fs.write' permission")
        target = self._resolve(path)
        if target.is_dir():
            raise PermissionError("Cannot delete directories via FileProxy. Use delete_dir() instead.")
        if not target.exists():
            raise FileNotFoundError(f"File not found: {path}")
        target.unlink()

    def delete_dir(self, path: str) -> None:
        if not self._can_write:
            raise PermissionError("Plugin does not have 'fs.write' permission")
        target = self._resolve(path)
        if target == self._root:
            raise PermissionError("Cannot delete plugin data root directory")
        if not target.is_dir():
            raise FileNotFoundError(f"Directory not found: {path}")
        shutil.rmtree(target)


# ── 宿主表模型 + 极简查询引擎（DevRT 专用） ──
#
# 生产环境是 SQLAlchemy；DevRT 用一份内存替身，签名兼容到足够插件代码
# 走相同调用路径（query/filter/order_by/all/first），无需为 dev 写分支。


class _ColumnExpr:
    """列引用 + 比较运算符 → 生成谓词。"""

    def __init__(self, name: str):
        self.name = name

    def __eq__(self, other): return _Predicate(self.name, "eq", other)
    def __ne__(self, other): return _Predicate(self.name, "ne", other)
    def __ge__(self, other): return _Predicate(self.name, "ge", other)
    def __gt__(self, other): return _Predicate(self.name, "gt", other)
    def __le__(self, other): return _Predicate(self.name, "le", other)
    def __lt__(self, other): return _Predicate(self.name, "lt", other)
    def in_(self, values): return _Predicate(self.name, "in", set(values))

    def __hash__(self): return hash(self.name)


class _Predicate:
    __slots__ = ("col", "op", "val")

    def __init__(self, col: str, op: str, val: Any):
        self.col, self.op, self.val = col, op, val

    def __call__(self, row: Any) -> bool:
        actual = getattr(row, self.col, None)
        op = self.op
        if op == "eq": return actual == self.val
        if op == "ne": return actual != self.val
        if op == "ge": return actual is not None and actual >= self.val
        if op == "gt": return actual is not None and actual >  self.val
        if op == "le": return actual is not None and actual <= self.val
        if op == "lt": return actual is not None and actual <  self.val
        if op == "in": return actual in self.val
        return False


class _Column:
    """描述符：类上访问 → _ColumnExpr；实例上访问 → 实际值。"""

    def __init__(self, name: str):
        self.name = name

    def __set_name__(self, owner, name: str):
        self.name = name

    def __get__(self, instance, owner):
        if instance is None:
            return _ColumnExpr(self.name)
        return instance.__dict__.get(self.name)

    def __set__(self, instance, value):
        instance.__dict__[self.name] = value


class _ModelBase:
    """所有宿主表模型的基类。__init__ 接受 kwargs 写入实例字典。"""

    def __init__(self, **kwargs):
        for k, v in kwargs.items():
            setattr(self, k, v)

    def __repr__(self):
        keys = [k for k in type(self).__dict__ if isinstance(type(self).__dict__[k], _Column)]
        vals = ", ".join(f"{k}={getattr(self, k)!r}" for k in keys)
        return f"{type(self).__name__}({vals})"


class QuotaUsage(_ModelBase):
    """`quota_usage` 表 — 每盘每日上传统计。"""

    id              = _Column("id")
    drive_config_id = _Column("drive_config_id")
    usage_date      = _Column("usage_date")
    bytes_used      = _Column("bytes_used")
    upload_count    = _Column("upload_count")
    failed_count    = _Column("failed_count")


class UploadTask(_ModelBase):
    """`upload_tasks` 表 — 单次上传任务（DevRT 仅占位，dashboard-stats 不直接用）。"""

    id                = _Column("id")
    watch_rule_id     = _Column("watch_rule_id")
    drive_config_id   = _Column("drive_config_id")
    upload_target_id  = _Column("upload_target_id")
    local_path        = _Column("local_path")
    remote_path       = _Column("remote_path")
    status            = _Column("status")
    file_size         = _Column("file_size")
    file_mtime        = _Column("file_mtime")
    quota_reserved    = _Column("quota_reserved")
    error_message     = _Column("error_message")
    retry_count       = _Column("retry_count")
    origin_type       = _Column("origin_type")
    created_at        = _Column("created_at")
    completed_at      = _Column("completed_at")


class WatchRule(_ModelBase):
    id = _Column("id")
    name = _Column("name")
    local_path = _Column("local_path")
    is_enabled = _Column("is_enabled")
    post_action = _Column("post_action")
    archive_path = _Column("archive_path")


class UploadTarget(_ModelBase):
    id = _Column("id")
    watch_rule_id = _Column("watch_rule_id")
    target_type = _Column("target_type")
    drive_config_id = _Column("drive_config_id")
    balance_rule_id = _Column("balance_rule_id")
    remote_path = _Column("remote_path")
    is_enabled = _Column("is_enabled")


class TransferTask(_ModelBase):
    """`transfer_tasks` 表 — 跨盘转存 / 同步任务。"""

    id = _Column("id")
    source_drive_id = _Column("source_drive_id")
    target_drive_id = _Column("target_drive_id")
    source_path = _Column("source_path")
    target_path = _Column("target_path")
    source_file_id = _Column("source_file_id")
    filename = _Column("filename")
    status = _Column("status")
    file_size = _Column("file_size")
    source_mtime = _Column("source_mtime")
    bytes_transferred = _Column("bytes_transferred")
    quota_reserved = _Column("quota_reserved")
    error_message = _Column("error_message")
    sync_rule_id = _Column("sync_rule_id")
    balance_rule_id = _Column("balance_rule_id")
    origin_type = _Column("origin_type")
    created_at = _Column("created_at")
    completed_at = _Column("completed_at")


class SyncRule(_ModelBase):
    """`sync_rules` 表 — 网盘同步规则。"""

    id = _Column("id")
    name = _Column("name")
    source_drive_id = _Column("source_drive_id")
    target_type = _Column("target_type")
    target_drive_id = _Column("target_drive_id")
    balance_rule_id = _Column("balance_rule_id")
    source_path = _Column("source_path")
    target_path = _Column("target_path")
    sync_direction = _Column("sync_direction")
    sync_scope = _Column("sync_scope")
    conflict_policy = _Column("conflict_policy")
    cron_expr = _Column("cron_expr")
    is_enabled = _Column("is_enabled")
    last_synced_at = _Column("last_synced_at")


class BalanceRule(_ModelBase):
    """`balance_rules` 表 — 负载均衡规则。"""

    id = _Column("id")
    name = _Column("name")
    strategy = _Column("strategy")
    is_enabled = _Column("is_enabled")


class BalanceRuleMember(_ModelBase):
    """`balance_rule_members` 表 — 负载均衡成员。"""

    id = _Column("id")
    balance_rule_id = _Column("balance_rule_id")
    drive_config_id = _Column("drive_config_id")
    weight = _Column("weight")
    is_enabled = _Column("is_enabled")


class _Query:
    """极简链式查询。仅支持 filter / order_by / all / first / count。"""

    def __init__(self, rows: List[Any]):
        self._rows = list(rows)
        self._preds: List[_Predicate] = []
        self._order: Optional[str] = None
        self._limit = None

    def filter(self, *preds: _Predicate) -> "_Query":
        for p in preds:
            if not isinstance(p, _Predicate):
                raise TypeError(
                    f"MockDb filter() got non-predicate {p!r}; only `Column == val` style is supported"
                )
            self._preds.append(p)
        return self

    def order_by(self, expr: _ColumnExpr) -> "_Query":
        if not isinstance(expr, _ColumnExpr):
            raise TypeError(f"order_by expects a column expression, got {expr!r}")
        self._order = expr.name
        return self

    def limit(self, count: int) -> "_Query":
        self._limit = count
        return self

    def _materialize(self) -> List[Any]:
        out = [r for r in self._rows if all(p(r) for p in self._preds)]
        if self._order:
            out.sort(key=lambda r: getattr(r, self._order))
        return out[:self._limit] if self._limit is not None else out

    def all(self) -> List[Any]:
        return self._materialize()

    def first(self) -> Optional[Any]:
        rows = self._materialize()
        return rows[0] if rows else None

    def count(self) -> int:
        return len(self._materialize())


# 表级白名单 — 与生产 DbProxy 行为对齐
_ALLOWED_MODELS = {
    QuotaUsage,
    UploadTask,
    WatchRule,
    UploadTarget,
    TransferTask,
    SyncRule,
    BalanceRule,
    BalanceRuleMember,
}


class MockDb:
    """
    内存替身 DbProxy。

    构造时接受 `{ModelClass: [rows]}` 映射；query(Model) 返回带过滤/排序的 _Query。
    add / commit / rollback / close 为 no-op，足够 dashboard 类只读插件。
    """

    def __init__(self, store: Dict[type, List[Any]], can_read: bool, can_write: bool):
        self._store = store
        self._can_read = can_read
        self._can_write = can_write

    def query(self, model: type) -> _Query:
        if not self._can_read:
            raise PermissionError("Plugin does not have 'db.read' permission")
        if model not in _ALLOWED_MODELS:
            raise PermissionError(
                f"DbProxy table whitelist: {model!r} is not in the allowed model list"
            )
        return _Query(self._store.get(model, []))

    def add(self, instance: Any) -> None:
        if not self._can_write:
            raise PermissionError("Plugin does not have 'db.write' permission")
        model = type(instance)
        if model not in _ALLOWED_MODELS:
            raise PermissionError(f"DbProxy table whitelist: {model!r} is not allowed")
        self._store.setdefault(model, []).append(instance)

    def delete(self, instance: Any) -> None:
        if not self._can_write:
            raise PermissionError("Plugin does not have 'db.write' permission")
        rows = self._store.get(type(instance), [])
        if instance in rows:
            rows.remove(instance)

    def commit(self) -> None:
        if not self._can_write:
            raise PermissionError("Plugin does not have 'db.write' permission")

    def rollback(self) -> None: pass
    def close(self) -> None: pass


# ── 静默钩子分发器 ──


class _SilentHookDispatcher:
    """接受 hook 注册，但不触发任何回调。DevRT 专用。"""

    def register(self, hook_name: str, callback: Any, plugin_id: str = None):
        pass

    def unregister_plugin(self, plugin_id: str):
        pass


# ── 插件上下文（DevRT 版） ──


class PluginContext:
    """
    DevRT 版 PluginContext。

    与生产版行为一致的能力：
        - get_fs()          → 真实 FileProxy 沙箱
        - register_router() → 真实 FastAPI 路由挂载
        - get_drive()       → MockDrive 代理
    不可用的能力：
        - get_db()          → NotImplementedError
        - register_job()    → 静默忽略
    """

    def __init__(
        self,
        plugin_id: str,
        permissions: List[str],
        app: Any,
        data_dir: str,
        logger: Any,
        mock_drive: Any,
        drives: Optional[List[Dict[str, Any]]] = None,
        db_store: Optional[Dict[type, List[Any]]] = None,
    ):
        self.plugin_id = plugin_id
        self.permissions = permissions
        self.logger = logger
        self.hooks = _SilentHookDispatcher()
        self._app = app
        self._data_dir = data_dir
        self._mock_drive = mock_drive
        self._drives = drives or []
        self._db_store = db_store or {}
        self._registered_routers: list = []
        self._registered_jobs: list = []

    def get_fs(self) -> FileProxy:
        """获取权限受限的文件系统代理。"""
        can_read = "fs.read" in self.permissions
        can_write = "fs.write" in self.permissions
        if not can_read and not can_write:
            raise PermissionError("Plugin does not have 'fs.read' or 'fs.write' permission")
        data_dir = Path(self._data_dir) / self.plugin_id
        return FileProxy(data_dir, can_read, can_write)

    def register_router(
        self,
        router: Any,
        prefix: str = "",
        tags: Optional[List[str]] = None,
        *,
        public: bool = False,
    ) -> None:
        """动态注册 API 路由。

        真实宿主默认要求登录（public=True 才免登录）；DevRT 没有鉴权层，不区分 public。
        """
        safe_prefix = f"/api/plugins/{self.plugin_id}{prefix}"
        final_tags = tags or [self.plugin_id]
        self._app.include_router(router, prefix=safe_prefix, tags=final_tags)
        self._registered_routers.append(safe_prefix)
        if self.logger:
            self.logger.info(f"[DevRT] Mounted routes: {safe_prefix}")

    async def get_drive(self, drive_config_id: int) -> Any:
        """返回 MockDrive（不区分 drive_config_id）。"""
        return self._mock_drive

    def list_drives(self) -> List[Dict[str, Any]]:
        """枚举网盘配置（脱敏摘要）。需 `drive.config.list` 权限。"""
        if "drive.config.list" not in self.permissions:
            raise PermissionError("Plugin does not have 'drive.config.list' permission")
        return [dict(d) for d in self._drives]

    def get_db(self) -> Any:
        """返回 MockDb（白名单表 + 极简查询）。需 `db.read` 或 `db.write` 权限。"""
        can_read = "db.read" in self.permissions
        can_write = "db.write" in self.permissions
        if not can_read and not can_write:
            raise PermissionError("Plugin does not have 'db.read' or 'db.write' permission")
        return MockDb(self._db_store, can_read, can_write)

    def register_job(self, *args, **kwargs) -> None:
        """静默忽略定时任务注册。"""
        pass

    def unregister_jobs(self) -> None:
        pass


# ── 插件接口 ──


class PluginInterface(ABC):
    """
    所有插件必须实现的接口。

    生命周期:
        1. __init__()        — 框架实例化
        2. on_load(context)  — 启用时调用，注册钩子
        3. on_unload()       — 禁用/卸载时调用，清理资源
    """

    @abstractmethod
    def get_meta(self) -> PluginMeta:
        """返回插件元信息。"""
        ...

    @abstractmethod
    async def on_load(self, context: PluginContext) -> None:
        """插件启用时调用。在此注册钩子、初始化资源。"""
        ...

    @abstractmethod
    async def on_unload(self) -> None:
        """插件禁用/卸载时调用。在此注销钩子、释放资源。"""
        ...
