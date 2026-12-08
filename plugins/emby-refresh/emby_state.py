"""
Emby 媒体库自动刷新插件 — SQLite 持久化队列与状态存储（纯标准库实现）。

设计要点：
  1. 沙箱钩子在独立子进程同步执行，通过 capture_hook() 极速写入 inbox 表即刻返回。
  2. 调度器在主进程消费 inbox、校验开关/媒体类型/路径映射并合并写入 batches 队列。
  3. 同一服务器+去重键的未完成批次会自动合并计数与防抖窗口，不重置已失败重试次数。
  4. 单次仅允许一个租约未过期的发送中批次，崩溃/重载后自动恢复过期租约。
"""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence
import uuid

from emby_config import load_config, server_key


RETRY_DELAYS = (30, 120, 600)
MAX_RETRY_ATTEMPTS = 4
HISTORY_RETENTION_SECONDS = 30 * 86400
HISTORY_MAX_ROWS = 5000
SEEN_BATCH_RETENTION_SECONDS = 86400

_SAFE_HOOK_KEYS = (
    "upload_task_id",
    "drive_config_id",
    "drive_name",
    "remote_path",
    "filename",
    "local_path",
    "transfer_task_id",
    "batch_id",
    "sync_rule_id",
    "source_drive_id",
    "source_drive_name",
    "target_drive_id",
    "target_drive_name",
    "target_drive_names",
    "target_type",
    "source_path",
    "target_path",
    "rel_path",
    "origin_label",
    "name",
    "total_files",
    "success_count",
    "failed_count",
    "deferred_count",
)


def _sanitize_hook_data(data: Any) -> Dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    out: Dict[str, Any] = {}
    for key in _SAFE_HOOK_KEYS:
        if key not in data:
            continue
        val = data[key]
        if isinstance(val, (str, int, float, bool)) or val is None:
            out[key] = val
        elif isinstance(val, (list, tuple)):
            out[key] = [
                x for x in val[:50] if isinstance(x, (str, int, float, bool)) or x is None
            ]
    return out


def _merge_samples(raw_json: str, sample_file: str, limit: int = 5) -> str:
    try:
        items = json.loads(raw_json or "[]")
        if not isinstance(items, list):
            items = []
    except json.JSONDecodeError:
        items = []
    cleaned = str(sample_file or "").strip()
    if cleaned and cleaned not in items:
        if len(items) < limit:
            items.append(cleaned)
    return json.dumps(items[:limit], ensure_ascii=False)


class EmbyState:
    """Emby 自动刷新插件状态库。"""

    def __init__(self, directory: Any):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        try:
            self.directory.chmod(0o700)
        except OSError:
            pass
        self.path = self.directory / "state.sqlite3"
        self._init_schema()

    def _init_schema(self) -> None:
        with self.connect(write=True) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise RuntimeError("不支持的 Emby 刷新状态数据库版本")
            statements = [
                "CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
                """CREATE TABLE IF NOT EXISTS server_state (
                    key TEXT PRIMARY KEY,
                    server_url TEXT NOT NULL,
                    paused INTEGER NOT NULL DEFAULT 0,
                    retry_at REAL NOT NULL DEFAULT 0,
                    error TEXT NOT NULL DEFAULT ''
                )""",
                """CREATE TABLE IF NOT EXISTS inbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    hook_name TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    received REAL NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS seen_batches (
                    batch_id INTEGER PRIMARY KEY,
                    hook_name TEXT NOT NULL,
                    seen_at REAL NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS batches (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    server_key TEXT NOT NULL REFERENCES server_state(key),
                    dedup_key TEXT NOT NULL,
                    drive_id INTEGER,
                    drive_name TEXT NOT NULL DEFAULT '',
                    cloud_path TEXT NOT NULL,
                    emby_path TEXT NOT NULL DEFAULT '',
                    library_id TEXT NOT NULL DEFAULT '',
                    library_name TEXT NOT NULL DEFAULT '',
                    refresh_mode TEXT NOT NULL,
                    rule_id TEXT NOT NULL DEFAULT '',
                    rule_name TEXT NOT NULL DEFAULT '',
                    hook_source TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    file_count INTEGER NOT NULL DEFAULT 1,
                    sample_files TEXT NOT NULL DEFAULT '[]',
                    first_at REAL NOT NULL,
                    last_at REAL NOT NULL,
                    due REAL NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    lease TEXT NOT NULL DEFAULT '',
                    lease_until REAL NOT NULL DEFAULT 0,
                    last_request REAL,
                    updated REAL NOT NULL,
                    error TEXT NOT NULL DEFAULT '',
                    http_status INTEGER,
                    manual INTEGER NOT NULL DEFAULT 0
                )""",
                "CREATE INDEX IF NOT EXISTS idx_batches_ready ON batches(server_key, status, due)",
                "CREATE INDEX IF NOT EXISTS idx_batches_dedup ON batches(server_key, dedup_key, status)",
                """CREATE TABLE IF NOT EXISTS history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    server_key TEXT NOT NULL,
                    drive_id INTEGER,
                    drive_name TEXT NOT NULL DEFAULT '',
                    cloud_path TEXT NOT NULL,
                    emby_path TEXT NOT NULL DEFAULT '',
                    library_id TEXT NOT NULL DEFAULT '',
                    library_name TEXT NOT NULL DEFAULT '',
                    refresh_mode TEXT NOT NULL,
                    actual_mode TEXT NOT NULL DEFAULT '',
                    rule_id TEXT NOT NULL DEFAULT '',
                    rule_name TEXT NOT NULL DEFAULT '',
                    hook_source TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    file_count INTEGER NOT NULL DEFAULT 0,
                    sample_files TEXT NOT NULL DEFAULT '[]',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_request REAL,
                    updated REAL NOT NULL,
                    error TEXT NOT NULL DEFAULT '',
                    http_status INTEGER
                )""",
                "CREATE INDEX IF NOT EXISTS idx_history_updated ON history(updated)",
            ]
            for stmt in statements:
                db.execute(stmt)
            db.execute("PRAGMA user_version=1")
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    @contextmanager
    def connect(self, write: bool = False):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA busy_timeout=5000")
            db.execute("PRAGMA synchronous=FULL")
            if write:
                db.execute("BEGIN IMMEDIATE")
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def meta(db: sqlite3.Connection, key: str, default: Any = None) -> Any:
        row = db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    @staticmethod
    def set_meta(db: sqlite3.Connection, key: str, value: Any) -> None:
        db.execute(
            "INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)",
            (key, json.dumps(value, ensure_ascii=False)),
        )

    def bump_counter(self, db: sqlite3.Connection, key: str, delta: int = 1) -> int:
        stats = self.meta(db, "stats", {})
        if not isinstance(stats, dict):
            stats = {}
        new_val = int(stats.get(key) or 0) + int(delta)
        stats[key] = new_val
        self.set_meta(db, "stats", stats)
        return new_val

    def ensure_server_row(self, db: sqlite3.Connection, config: Dict[str, Any]) -> str:
        s_key = server_key(config)
        if not s_key:
            return ""
        db.execute(
            """INSERT INTO server_state(key, server_url) VALUES (?, ?)
               ON CONFLICT(key) DO UPDATE SET server_url=excluded.server_url""",
            (s_key, config.get("server_url") or ""),
        )
        return s_key

    def sync_config(self, db: sqlite3.Connection, config: Dict[str, Any]) -> None:
        previous = self.meta(db, "config", {})
        if not isinstance(previous, dict):
            previous = {}
        s_key = self.ensure_server_row(db, config)
        if (
            previous.get("revision") == config.get("revision")
            and previous.get("auth_revision") == config.get("auth_revision")
            and previous.get("server_key") == s_key
        ):
            return
        now = float(config.get("changed_at") or time.time())
        if s_key and previous.get("auth_revision") != config.get("auth_revision"):
            db.execute("UPDATE server_state SET paused=0, error='' WHERE key=?", (s_key,))
            db.execute(
                """UPDATE batches
                   SET status='waiting', attempts=0, due=?, error='', updated=?
                   WHERE server_key=? AND status='auth'""",
                (now, now, s_key),
            )
        self.set_meta(
            db,
            "config",
            {
                "revision": config.get("revision", 0),
                "auth_revision": config.get("auth_revision", 0),
                "server_key": s_key,
            },
        )

    def current(self, db: sqlite3.Connection) -> Dict[str, Any]:
        config = load_config(self.directory)
        self.sync_config(db, config)
        return config

    def capture_hook(self, hook_name: str, data: Any, now: Optional[float] = None) -> bool:
        """
        沙箱子进程同步入口：仅做轻量校验并将事件安全写入 inbox 表。
        """
        ts = time.time() if now is None else float(now)
        config = load_config(self.directory)
        if not config.get("enabled"):
            return False
        events = config.get("events") or {}
        if hook_name == "after_transfer":
            if not any(
                bool(events.get(k, True))
                for k in ("after_transfer", "after_folder_transfer", "after_sync")
            ):
                return False
        elif hook_name in ("after_upload", "after_folder_transfer", "after_sync"):
            if not events.get(hook_name, True):
                return False
        else:
            return False

        sanitized = _sanitize_hook_data(data)
        with self.connect(write=True) as db:
            db.execute(
                "INSERT INTO inbox(hook_name, payload_json, received) VALUES (?, ?, ?)",
                (hook_name, json.dumps(sanitized, ensure_ascii=False), ts),
            )
        return True

    def take_inbox(self, limit: int = 500) -> List[Dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT id, hook_name, payload_json, received FROM inbox ORDER BY id ASC LIMIT ?",
                (int(limit),),
            ).fetchall()
            out: List[Dict[str, Any]] = []
            for row in rows:
                try:
                    payload = json.loads(row["payload_json"])
                except json.JSONDecodeError:
                    payload = {}
                out.append(
                    {
                        "id": int(row["id"]),
                        "hook_name": row["hook_name"],
                        "payload": payload if isinstance(payload, dict) else {},
                        "received": float(row["received"]),
                    }
                )
            return out

    def delete_inbox_ids(self, ids: Sequence[int]) -> None:
        id_list = [int(i) for i in ids if isinstance(i, int)]
        if not id_list:
            return
        placeholders = ",".join("?" for _ in id_list)
        with self.connect(write=True) as db:
            db.execute(f"DELETE FROM inbox WHERE id IN ({placeholders})", id_list)

    @staticmethod
    def mark_batch_seen(
        db: sqlite3.Connection,
        batch_id: int,
        hook_name: str,
        now: float,
    ) -> None:
        db.execute(
            """INSERT INTO seen_batches(batch_id, hook_name, seen_at)
               VALUES (?, ?, ?)
               ON CONFLICT(batch_id) DO UPDATE SET seen_at=excluded.seen_at""",
            (int(batch_id), str(hook_name), float(now)),
        )

    @staticmethod
    def has_batch_seen(db: sqlite3.Connection, batch_id: int) -> bool:
        row = db.execute(
            "SELECT 1 FROM seen_batches WHERE batch_id=? LIMIT 1",
            (int(batch_id),),
        ).fetchone()
        return row is not None

    def enqueue_batch(
        self,
        db: sqlite3.Connection,
        *,
        s_key: str,
        dedup_key: str,
        drive_id: Optional[int],
        drive_name: str,
        cloud_path: str,
        emby_path: str,
        library_id: str,
        library_name: str,
        refresh_mode: str,
        rule_id: str,
        rule_name: str,
        hook_source: str,
        sample_file: str,
        now: float,
        quiet_seconds: int,
        max_wait_seconds: int,
        manual: bool = False,
    ) -> int:
        if not manual:
            existing = db.execute(
                """SELECT * FROM batches
                   WHERE server_key=? AND dedup_key=? AND status!='sending' AND manual=0
                   ORDER BY id ASC LIMIT 1""",
                (s_key, dedup_key),
            ).fetchone()
            if existing is not None:
                batch_id = int(existing["id"])
                samples = _merge_samples(existing["sample_files"], sample_file)
                if existing["status"] == "waiting":
                    due = min(
                        float(now) + int(quiet_seconds),
                        float(existing["first_at"]) + int(max_wait_seconds),
                    )
                else:
                    # 重试/失败退避或鉴权暂停中的批次合并文件数，但绝不重置退避计时
                    due = float(existing["due"])
                db.execute(
                    """UPDATE batches
                       SET file_count=file_count+1,
                           sample_files=?,
                           last_at=?,
                           due=?,
                           updated=?,
                           drive_name=CASE WHEN ? != '' THEN ? ELSE drive_name END,
                           library_id=CASE WHEN library_id='' AND ? != '' THEN ? ELSE library_id END,
                           library_name=CASE WHEN library_name='' AND ? != '' THEN ? ELSE library_name END
                       WHERE id=?""",
                    (
                        samples,
                        float(now),
                        due,
                        float(now),
                        drive_name,
                        drive_name,
                        library_id,
                        library_id,
                        library_name,
                        library_name,
                        batch_id,
                    ),
                )
                return batch_id

        due = float(now) if manual else float(now) + int(quiet_seconds)
        samples = json.dumps([sample_file], ensure_ascii=False) if sample_file else "[]"
        cursor = db.execute(
            """INSERT INTO batches(
                   server_key, dedup_key, drive_id, drive_name,
                   cloud_path, emby_path, library_id, library_name,
                   refresh_mode, rule_id, rule_name, hook_source,
                   status, file_count, sample_files,
                   first_at, last_at, due, attempts, lease, lease_until,
                   last_request, updated, error, http_status, manual
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'waiting',1,?,?,?,?,0,'',0,NULL,?,'',NULL,?)""",
            (
                s_key,
                dedup_key,
                drive_id,
                str(drive_name or ""),
                cloud_path,
                emby_path,
                library_id,
                library_name,
                refresh_mode,
                rule_id,
                rule_name,
                hook_source,
                samples,
                float(now),
                float(now),
                due,
                float(now),
                1 if manual else 0,
            ),
        )
        return int(cursor.lastrowid)

    def claim(
        self,
        now: float,
        *,
        manual_id: Optional[int] = None,
        blocked_drive_ids: Optional[Iterable[int]] = None,
        block_all: bool = False,
    ) -> Optional[Dict[str, Any]]:
        blocked_set = {int(d) for d in (blocked_drive_ids or ()) if d is not None}
        with self.connect(write=True) as db:
            config = self.current(db)
            s_key = server_key(config)

            if db.execute(
                "SELECT 1 FROM batches WHERE status='sending' AND lease_until>? LIMIT 1",
                (float(now),),
            ).fetchone():
                return None

            db.execute(
                """UPDATE batches
                   SET status=CASE WHEN attempts>=? THEN 'exhausted' ELSE 'retry' END,
                       lease='',
                       lease_until=0,
                       error='请求结果未知，租约已过期',
                       updated=?
                   WHERE status='sending' AND lease_until<=?""",
                (MAX_RETRY_ATTEMPTS, float(now), float(now)),
            )

            if not s_key:
                return None
            if not config.get("enabled") and manual_id is None:
                return None

            srv = db.execute("SELECT * FROM server_state WHERE key=?", (s_key,)).fetchone()
            if srv is None:
                return None
            if float(srv["retry_at"]) > float(now):
                return None
            if srv["paused"] and manual_id is None:
                return None

            chosen = None
            if manual_id is not None:
                chosen = db.execute(
                    """SELECT * FROM batches
                       WHERE id=? AND server_key=? AND status IN ('waiting', 'retry')""",
                    (int(manual_id), s_key),
                ).fetchone()
            else:
                if block_all:
                    return None
                rows = db.execute(
                    """SELECT * FROM batches
                       WHERE server_key=? AND status IN ('waiting', 'retry') AND due<=?
                       ORDER BY due ASC, id ASC""",
                    (s_key, float(now)),
                ).fetchall()
                for candidate in rows:
                    c_drive = candidate["drive_id"]
                    if c_drive is not None and int(c_drive) in blocked_set:
                        continue
                    chosen = candidate
                    break

            if chosen is None:
                return None

            lease = uuid.uuid4().hex
            timeout = int(config.get("timeout_seconds") or 15)
            lease_until = float(now) + timeout * 2 + 30
            db.execute(
                """UPDATE batches
                   SET status='sending',
                       attempts=attempts+1,
                       lease=?,
                       lease_until=?,
                       last_request=?,
                       updated=?
                   WHERE id=?""",
                (lease, lease_until, float(now), float(now), int(chosen["id"])),
            )
            claimed = dict(chosen)
            claimed["lease"] = lease
            claimed["attempts"] = int(chosen["attempts"]) + 1
            claimed["status"] = "sending"
            claimed["config"] = config
            return claimed

    @staticmethod
    def _archive(
        db: sqlite3.Connection,
        row: sqlite3.Row,
        status: str,
        now: float,
        *,
        actual_mode: str = "",
        error: str = "",
        http_status: Optional[int] = None,
    ) -> None:
        db.execute(
            """INSERT INTO history(
                   server_key, drive_id, drive_name,
                   cloud_path, emby_path, library_id, library_name,
                   refresh_mode, actual_mode, rule_id, rule_name, hook_source,
                   status, file_count, sample_files, attempts, last_request,
                   updated, error, http_status
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                row["server_key"],
                row["drive_id"],
                row["drive_name"],
                row["cloud_path"],
                row["emby_path"],
                row["library_id"],
                row["library_name"],
                row["refresh_mode"],
                actual_mode or row["refresh_mode"],
                row["rule_id"],
                row["rule_name"],
                row["hook_source"],
                status,
                int(row["file_count"]),
                row["sample_files"],
                int(row["attempts"]),
                row["last_request"],
                float(now),
                error,
                http_status,
            ),
        )
        db.execute("DELETE FROM batches WHERE id=?", (int(row["id"]),))

    def finish(
        self,
        claimed: Dict[str, Any],
        result: Any,
        now: float,
        actual_mode: str = "",
    ) -> None:
        with self.connect(write=True) as db:
            row = db.execute(
                "SELECT * FROM batches WHERE id=? AND lease=? AND status='sending'",
                (int(claimed["id"]), str(claimed["lease"])),
            ).fetchone()
            if row is None:
                return

            if getattr(result, "ok", False):
                self._archive(
                    db,
                    row,
                    "success",
                    now,
                    actual_mode=actual_mode or row["refresh_mode"],
                    error="",
                    http_status=getattr(result, "http_status", None),
                )
                return

            kind = str(getattr(result, "kind", "") or "")
            retryable = bool(getattr(result, "retryable", False))
            error = str(getattr(result, "error", "") or "刷新失败")
            http_status = getattr(result, "http_status", None)
            retry_at = getattr(result, "retry_at", None)

            status = "failed"
            due = float(now)
            if kind == "auth":
                status = "auth"
                db.execute(
                    "UPDATE server_state SET paused=1, error=? WHERE key=?",
                    (error, row["server_key"]),
                )
            elif retryable:
                attempts = int(row["attempts"])
                status = "retry" if attempts < MAX_RETRY_ATTEMPTS else "exhausted"
                delay = RETRY_DELAYS[min(max(attempts - 1, 0), len(RETRY_DELAYS) - 1)]
                due = max(float(now) + delay, float(retry_at or 0))
                if kind == "rate_limit":
                    db.execute(
                        "UPDATE server_state SET retry_at=MAX(retry_at, ?) WHERE key=?",
                        (due, row["server_key"]),
                    )

            db.execute(
                """UPDATE batches
                   SET status=?,
                       due=?,
                       lease='',
                       lease_until=0,
                       error=?,
                       http_status=?,
                       updated=?
                   WHERE id=?""",
                (status, due, error, http_status, float(now), int(row["id"])),
            )

    def retry(self, batch_id: int, now: float) -> None:
        with self.connect(write=True) as db:
            config = self.current(db)
            s_key = server_key(config)
            row = db.execute("SELECT * FROM batches WHERE id=?", (int(batch_id),)).fetchone()
            if row is None:
                raise KeyError("队列记录不存在")
            if row["server_key"] != s_key or row["status"] == "sending":
                raise ValueError("请恢复对应的 Emby 服务配置，或等待当前请求结束")
            if row["status"] not in ("retry", "exhausted", "failed", "auth"):
                raise ValueError("该记录当前状态无需重试")
            srv = db.execute("SELECT * FROM server_state WHERE key=?", (row["server_key"],)).fetchone()
            if srv is not None and srv["paused"]:
                raise ValueError("请先修改并保存正确的 API Key 以解除鉴权暂停")
            retry_at = float(srv["retry_at"]) if srv is not None else 0.0
            db.execute(
                """UPDATE batches
                   SET status='waiting', attempts=0, due=?, updated=?, error=''
                   WHERE id=?""",
                (max(float(now), retry_at), float(now), int(batch_id)),
            )

    def cancel(self, batch_id: int, now: float) -> None:
        with self.connect(write=True) as db:
            row = db.execute("SELECT * FROM batches WHERE id=?", (int(batch_id),)).fetchone()
            if row is None:
                raise KeyError("队列记录不存在")
            if row["status"] == "sending":
                raise ValueError("请求正在发送中，请等待结果后操作")
            self._archive(db, row, "cancelled", now, error=row["error"])

    def clear_history(self) -> None:
        with self.connect(write=True) as db:
            db.execute("DELETE FROM history")

    def maintain(self, now: float) -> None:
        ts = float(now)
        with self.connect(write=True) as db:
            last_seen_prune = float(self.meta(db, "last_seen_prune", 0) or 0)
            if ts - last_seen_prune >= 300:
                db.execute(
                    "DELETE FROM seen_batches WHERE seen_at < ?",
                    (ts - SEEN_BATCH_RETENTION_SECONDS,),
                )
                self.set_meta(db, "last_seen_prune", ts)

            last_prune = float(self.meta(db, "last_prune", 0) or 0)
            if ts - last_prune >= 86400:
                db.execute(
                    "DELETE FROM history WHERE updated < ?",
                    (ts - HISTORY_RETENTION_SECONDS,),
                )
                db.execute(
                    """DELETE FROM history
                       WHERE id IN (
                           SELECT id FROM history ORDER BY updated DESC, id DESC LIMIT -1 OFFSET ?
                       )""",
                    (HISTORY_MAX_ROWS,),
                )
                self.set_meta(db, "last_prune", ts)

    def diagnostic(self, message: str) -> None:
        with self.connect(write=True) as db:
            self.set_meta(db, "error", str(message or ""))

    @staticmethod
    def _decode_row(row: sqlite3.Row, current_key: str) -> Dict[str, Any]:
        d = dict(row)
        try:
            d["sample_files"] = json.loads(d.get("sample_files") or "[]")
            if not isinstance(d["sample_files"], list):
                d["sample_files"] = []
        except json.JSONDecodeError:
            d["sample_files"] = []
        d["config_changed"] = bool(d.get("server_key") != current_key)
        return d

    def status(self, limit: int = 50, offset: int = 0) -> Dict[str, Any]:
        lim = max(1, min(int(limit), 200))
        off = max(0, int(offset))
        with self.connect(write=True) as db:
            config = self.current(db)
            s_key = server_key(config)
            pending_rows = db.execute(
                "SELECT * FROM batches ORDER BY updated DESC, id DESC LIMIT ? OFFSET ?",
                (lim, off),
            ).fetchall()
            history_rows = db.execute(
                "SELECT * FROM history ORDER BY updated DESC, id DESC LIMIT ? OFFSET ?",
                (lim, off),
            ).fetchall()
            srv = (
                db.execute("SELECT * FROM server_state WHERE key=?", (s_key,)).fetchone()
                if s_key
                else None
            )
            stats = self.meta(db, "stats", {})
            if not isinstance(stats, dict):
                stats = {}
            pending_count = int(db.execute("SELECT COUNT(*) FROM batches").fetchone()[0])
            history_count = int(db.execute("SELECT COUNT(*) FROM history").fetchone()[0])
            inbox_count = int(db.execute("SELECT COUNT(*) FROM inbox").fetchone()[0])
            size_bytes = self.path.stat().st_size if self.path.exists() else 0
            return {
                "rows": [self._decode_row(r, s_key) for r in pending_rows],
                "history": [self._decode_row(r, s_key) for r in history_rows],
                "enabled": bool(config.get("enabled")),
                "server_configured": bool(s_key and config.get("api_key")),
                "paused": bool(srv["paused"]) if srv is not None else False,
                "server_error": str(srv["error"]) if srv is not None else "",
                "retry_at": float(srv["retry_at"]) if srv is not None else 0.0,
                "error": str(self.meta(db, "error", "") or ""),
                "pending_count": pending_count,
                "history_count": history_count,
                "inbox_count": inbox_count,
                "stats": stats,
                "bytes": size_bytes,
            }
