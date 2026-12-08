"""
Emby 媒体库自动刷新插件 — 配置校验、原子持久化与路径映射引擎（纯标准库实现）。

负责：
  1. Emby 连接与认证配置校验（URL、API 前缀、API Key、超时、刷新模式、事件开关）
  2. 网盘目录 ↔ Emby 本地/挂载目录映射规则校验（支持 POSIX、Windows 盘符、UNC 路径）
  3. 原子写入 config.json（临时文件 + fsync + os.replace + 目录 fsync，权限 0600）
  4. 按网盘匹配优先级、最长前缀边界匹配与目录层级折叠计算目标 Emby 路径
  5. 根据 Emby VirtualFolders 路径列表自动反查所属媒体库
"""

import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit
import uuid


DEFAULT_MEDIA_EXTENSIONS: List[str] = [
    "mp4",
    "mkv",
    "avi",
    "mov",
    "wmv",
    "flv",
    "webm",
    "m4v",
    "ts",
    "m2ts",
    "mts",
    "rmvb",
    "rm",
    "mpg",
    "mpeg",
    "vob",
    "3gp",
    "iso",
    "strm",
    "srt",
    "ass",
    "ssa",
    "sub",
    "idx",
    "sup",
    "vtt",
]

REFRESH_MODES: Tuple[str, ...] = ("path_updated", "library_refresh", "path_with_fallback")
RULE_REFRESH_MODES: Tuple[str, ...] = ("inherit", "path_updated", "library_refresh", "path_with_fallback")
PATH_STYLES: Tuple[str, ...] = ("auto", "posix", "windows")
AUTH_MODES: Tuple[str, ...] = ("header", "query")
UPDATE_TYPES: Tuple[str, ...] = ("Created", "Modified")
IDLE_SCOPES: Tuple[str, ...] = ("all", "same_drive")
NOTIFY_TARGETS: Tuple[str, ...] = ("dir", "file")
EVENT_KEYS: Tuple[str, ...] = (
    "after_upload",
    "after_transfer",
    "after_folder_transfer",
    "after_sync",
)

_WINDOWS_DRIVE_RE = re.compile(r"^([A-Za-z]):(?:([\\/])(.*))?$")


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _as_bool(value: Any, default: bool, field_name: str) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
    raise ValueError(f"{field_name} 必须是布尔值")


def _as_int(value: Any, default: int, field_name: str, minimum: int, maximum: int) -> int:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise ValueError(f"{field_name} 必须是整数")
    try:
        num = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field_name} 必须是整数") from None
    if num < minimum or num > maximum:
        raise ValueError(f"{field_name} 必须在 {minimum} 到 {maximum} 之间")
    return num


def default_config() -> Dict[str, Any]:
    """返回默认插件配置。"""
    return {
        "enabled": False,
        "server_url": "",
        "api_key": "",
        "api_prefix": "/emby",
        "auth_mode": "header",
        "verify_ssl": True,
        "timeout_seconds": 15,
        "default_refresh_mode": "path_updated",
        "update_type": "Created",
        "events": {
            "after_upload": True,
            "after_transfer": True,
            "after_folder_transfer": True,
            "after_sync": True,
        },
        "media_filter_enabled": True,
        "media_extensions": list(DEFAULT_MEDIA_EXTENSIONS),
        "quiet_seconds": 15,
        "max_wait_seconds": 120,
        "wait_transfer_idle": False,
        "idle_scope": "all",
        "post_idle_delay_seconds": 5,
        "mappings": [],
        "changed_at": 0.0,
        "revision": 0,
        "auth_revision": 0,
    }


def normalize_cloud_path(value: Any, *, allow_root: bool = True) -> str:
    """规范化网盘路径：统一 POSIX 斜杠、保证前导 `/`、禁止 `..` 与控制字符。"""
    if not isinstance(value, str):
        raise ValueError("云端路径必须是字符串")
    raw = value.strip()
    if not raw:
        raise ValueError("云端路径不能为空")
    if _has_control_chars(raw):
        raise ValueError("云端路径不能包含控制字符")
    normalized = raw.replace("\\", "/")
    raw_parts = [p for p in normalized.split("/") if p != ""]
    if ".." in raw_parts:
        raise ValueError("云端路径不能包含 '..'")
    parts = [p for p in raw_parts if p != "."]
    result = "/" + "/".join(parts) if parts else "/"
    if not allow_root and result == "/":
        raise ValueError("云端路径不能为根目录 '/'")
    return result


def detect_path_style(emby_prefix: str, path_style: str = "auto") -> str:
    """识别或校验 Emby 目标路径风格（posix / windows）。"""
    style = (path_style or "auto").strip().lower()
    if style not in PATH_STYLES:
        raise ValueError(f"不支持的路径风格：{path_style}")
    if style in ("posix", "windows"):
        return style
    raw = str(emby_prefix or "").strip()
    if raw.startswith("\\\\") or _WINDOWS_DRIVE_RE.match(raw):
        return "windows"
    if "\\" in raw and not raw.startswith("/"):
        return "windows"
    return "posix"


def normalize_emby_prefix(value: Any, path_style: str = "auto") -> str:
    """规范化 Emby 本地或挂载目录前缀，支持 POSIX、Windows 盘符与 UNC 路径。"""
    if not isinstance(value, str):
        raise ValueError("Emby 目录路径必须是字符串")
    raw = value.strip()
    if not raw:
        raise ValueError("Emby 目录路径不能为空")
    if _has_control_chars(raw):
        raise ValueError("Emby 目录路径不能包含控制字符")

    style = detect_path_style(raw, path_style)
    if style == "windows":
        win = raw.replace("/", "\\")
        if win.startswith("\\\\"):
            body = win.lstrip("\\")
            segments = [s for s in body.split("\\") if s != ""]
            if len(segments) < 2:
                raise ValueError("Windows UNC 路径格式应为 \\\\服务器\\共享目录")
            if ".." in segments or "." in segments:
                raise ValueError("Emby 路径不能包含 '..' 或 '.' 相对片段")
            return "\\\\" + "\\".join(segments)

        m = _WINDOWS_DRIVE_RE.match(win)
        if m:
            drive = m.group(1)
            rest = m.group(3) or ""
            raw_parts = [p for p in rest.split("\\") if p != ""]
            if ".." in raw_parts:
                raise ValueError("Emby 路径不能包含 '..'")
            parts = [p for p in raw_parts if p != "."]
            if not parts:
                return f"{drive}:\\"
            return f"{drive}:\\" + "\\".join(parts)

        raw_parts = [p for p in win.split("\\") if p != ""]
        if ".." in raw_parts:
            raise ValueError("Emby 路径不能包含 '..'")
        parts = [p for p in raw_parts if p != "."]
        return "\\" + "\\".join(parts) if parts else "\\"

    # POSIX
    if _WINDOWS_DRIVE_RE.match(raw):
        raise ValueError("POSIX 路径风格下不能使用 Windows 盘符")
    posix = raw.replace("\\", "/")
    raw_parts = [p for p in posix.split("/") if p != ""]
    if ".." in raw_parts:
        raise ValueError("Emby 路径不能包含 '..'")
    parts = [p for p in raw_parts if p != "."]
    return "/" + "/".join(parts) if parts else "/"


def validate_server_url(value: Any) -> str:
    """校验 Emby 服务地址（HTTP/HTTPS，禁止嵌入账号密码、查询参数与控制字符）。"""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("Emby 服务地址必须是字符串")
    cleaned = value.strip().rstrip("/")
    if not cleaned:
        return ""
    if _has_control_chars(cleaned):
        raise ValueError("Emby 服务地址不能包含控制字符")
    parsed = urlsplit(cleaned)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("请填写合法的 HTTP(S) Emby 服务地址，API Key 请单独填写")
    try:
        _ = parsed.port
    except ValueError:
        raise ValueError("Emby 服务地址端口无效") from None
    return cleaned


def validate_api_prefix(value: Any) -> str:
    """校验 Emby API 前缀，默认 `/emby`，反代去掉前缀时可填空字符串。"""
    if value is None:
        return "/emby"
    if not isinstance(value, str):
        raise ValueError("API 前缀必须是字符串")
    raw = value.strip()
    if not raw or raw == "/":
        return ""
    if _has_control_chars(raw) or "?" in raw or "#" in raw:
        raise ValueError("API 前缀不能包含控制字符、查询参数或锚点")
    parts = [p for p in raw.replace("\\", "/").split("/") if p != ""]
    if ".." in parts or "." in parts:
        raise ValueError("API 前缀不能包含相对路径片段")
    return "/" + "/".join(parts) if parts else ""


def normalize_extensions(value: Any) -> List[str]:
    """规范化媒体文件扩展名列表（小写、去前导点、去重保序）。"""
    if value is None:
        return list(DEFAULT_MEDIA_EXTENSIONS)
    if isinstance(value, str):
        items = re.split(r"[,;\s]+", value.strip())
    elif isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        raise ValueError("扩展名列表格式无效")

    out: List[str] = []
    seen = set()
    for item in items:
        if not isinstance(item, str):
            raise ValueError("扩展名必须是字符串")
        cleaned = item.strip()
        if not cleaned:
            continue
        if _has_control_chars(cleaned) or "/" in cleaned or "\\" in cleaned:
            raise ValueError(f"无效扩展名：{item}")
        ext = cleaned.lstrip(".").lower()
        if not ext:
            continue
        if ext not in seen:
            seen.add(ext)
            out.append(ext)
    return out


def validate_mapping_rule(
    raw: Any,
    *,
    default_refresh_mode: str = "path_updated",
) -> Dict[str, Any]:
    """校验并规范化单条网盘目录到 Emby 目录映射规则。"""
    if not isinstance(raw, dict):
        raise ValueError("映射规则必须是对象")

    rule_id = str(raw.get("id") or "").strip()
    if not rule_id:
        rule_id = uuid.uuid4().hex[:12]
    if _has_control_chars(rule_id) or len(rule_id) > 64:
        raise ValueError("映射规则 ID 格式无效")

    name = str(raw.get("name") or "").strip()
    if _has_control_chars(name):
        raise ValueError("映射规则名称不能包含控制字符")
    if len(name) > 120:
        raise ValueError("映射规则名称长度不能超过 120 个字符")

    enabled = _as_bool(raw.get("enabled"), True, "规则启用状态")

    raw_drive_id = raw.get("drive_id")
    if raw_drive_id in (None, "", 0, "0"):
        drive_id: Optional[int] = None
    else:
        drive_id = _as_int(raw_drive_id, 0, "网盘 ID", 1, 10**9)

    drive_name = str(raw.get("drive_name") or "").strip()
    if _has_control_chars(drive_name):
        raise ValueError("网盘名称不能包含控制字符")

    cloud_prefix = normalize_cloud_path(raw.get("cloud_prefix") or "/", allow_root=True)

    path_style = str(raw.get("path_style") or "auto").strip().lower()
    if path_style not in PATH_STYLES:
        raise ValueError(f"不支持的路径风格：{path_style}")

    refresh_mode = str(raw.get("refresh_mode") or "inherit").strip()
    if refresh_mode not in RULE_REFRESH_MODES:
        raise ValueError(f"不支持的刷新模式：{refresh_mode}")

    library_id = str(raw.get("library_id") or "").strip()
    library_name = str(raw.get("library_name") or "").strip()
    if _has_control_chars(library_id) or _has_control_chars(library_name):
        raise ValueError("媒体库 ID 或名称不能包含控制字符")

    dir_depth = _as_int(raw.get("dir_depth"), 0, "目录深度折叠", 0, 10)

    notify_target = str(raw.get("notify_target") or "dir").strip()
    if notify_target not in NOTIFY_TARGETS:
        raise ValueError(f"不支持的刷新目标粒度：{notify_target}")

    raw_emby_prefix = raw.get("emby_prefix")
    emby_prefix_str = str(raw_emby_prefix or "").strip()
    effective_mode = default_refresh_mode if refresh_mode == "inherit" else refresh_mode

    if emby_prefix_str:
        emby_prefix = normalize_emby_prefix(emby_prefix_str, path_style)
        resolved_style = detect_path_style(emby_prefix, path_style)
    else:
        if effective_mode == "library_refresh" and library_id:
            emby_prefix = ""
            resolved_style = path_style
        else:
            raise ValueError("请填写 Emby 映射路径，或在仅媒体库刷新模式下指定目标媒体库")

    return {
        "id": rule_id,
        "name": name,
        "enabled": enabled,
        "drive_id": drive_id,
        "drive_name": drive_name,
        "cloud_prefix": cloud_prefix,
        "emby_prefix": emby_prefix,
        "path_style": path_style if path_style != "auto" else ("auto" if not emby_prefix else resolved_style),
        "refresh_mode": refresh_mode,
        "library_id": library_id,
        "library_name": library_name,
        "dir_depth": dir_depth,
        "notify_target": notify_target,
    }


def validate_config_payload(
    raw: Any,
    previous: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """完整校验配置提交载荷并保留未修改的 API Key。"""
    if not isinstance(raw, dict):
        raise ValueError("配置请求体必须是 JSON 对象")

    prev = previous if isinstance(previous, dict) else default_config()

    enabled = _as_bool(raw.get("enabled"), False, "自动刷新总开关")
    server_url = validate_server_url(raw.get("server_url", ""))
    api_prefix = validate_api_prefix(raw.get("api_prefix", "/emby"))

    auth_mode = str(raw.get("auth_mode") or "header").strip().lower()
    if auth_mode not in AUTH_MODES:
        raise ValueError(f"不支持的鉴权方式：{auth_mode}")

    verify_ssl = _as_bool(raw.get("verify_ssl"), True, "校验 HTTPS 证书")
    timeout_seconds = _as_int(raw.get("timeout_seconds"), 15, "请求超时（秒）", 1, 60)

    default_refresh_mode = str(raw.get("default_refresh_mode") or "path_updated").strip()
    if default_refresh_mode not in REFRESH_MODES:
        raise ValueError(f"不支持的默认刷新模式：{default_refresh_mode}")

    update_type = str(raw.get("update_type") or "Created").strip()
    if update_type not in UPDATE_TYPES:
        raise ValueError(f"不支持的变更类型：{update_type}")

    raw_events = raw.get("events")
    if raw_events is None:
        events = {k: True for k in EVENT_KEYS}
    elif isinstance(raw_events, dict):
        events = {k: _as_bool(raw_events.get(k), True, f"事件开关 {k}") for k in EVENT_KEYS}
    else:
        raise ValueError("events 必须是对象")

    media_filter_enabled = _as_bool(raw.get("media_filter_enabled"), True, "媒体文件类型过滤开关")
    media_extensions = normalize_extensions(raw.get("media_extensions"))
    if media_filter_enabled and not media_extensions:
        raise ValueError("启用媒体文件过滤时至少保留一个扩展名")

    quiet_seconds = _as_int(raw.get("quiet_seconds"), 15, "同目录合并等待（秒）", 1, 300)
    max_wait_seconds = _as_int(raw.get("max_wait_seconds"), 120, "最大合并等待（秒）", 1, 1800)
    if max_wait_seconds < quiet_seconds:
        raise ValueError("最大合并等待时间不能小于同目录静默等待时间")

    wait_transfer_idle = _as_bool(raw.get("wait_transfer_idle"), False, "等待传输列表空闲")
    idle_scope = str(raw.get("idle_scope") or "all").strip()
    if idle_scope not in IDLE_SCOPES:
        raise ValueError(f"不支持的空闲等待范围：{idle_scope}")
    post_idle_delay_seconds = _as_int(
        raw.get("post_idle_delay_seconds"),
        5,
        "空闲后额外延迟（秒）",
        0,
        300,
    )

    clear_api_key = _as_bool(raw.get("clear_api_key"), False, "清除 API Key")
    raw_key = raw.get("api_key")
    if raw_key is not None and not isinstance(raw_key, str):
        raise ValueError("API Key 必须是字符串")
    key_input = (raw_key or "").strip()
    if key_input and _has_control_chars(key_input):
        raise ValueError("API Key 不能包含换行或控制字符")

    if clear_api_key:
        api_key = ""
    elif key_input:
        api_key = key_input
    else:
        api_key = str(prev.get("api_key") or "")

    raw_mappings = raw.get("mappings")
    if raw_mappings is None:
        raw_mappings = []
    if not isinstance(raw_mappings, list):
        raise ValueError("mappings 必须是数组")

    mappings: List[Dict[str, Any]] = []
    seen_ids = set()
    for item in raw_mappings:
        rule = validate_mapping_rule(item, default_refresh_mode=default_refresh_mode)
        if rule["id"] in seen_ids:
            rule["id"] = uuid.uuid4().hex[:12]
        seen_ids.add(rule["id"])
        mappings.append(rule)

    if enabled:
        has_enabled_mapping = any(r.get("enabled") for r in mappings)
        if not server_url or not api_key or not has_enabled_mapping:
            raise ValueError("启用自动刷新前，请填写 Emby 服务地址、API Key 并至少启用一条目录映射规则")

    return {
        "enabled": enabled,
        "server_url": server_url,
        "api_key": api_key,
        "api_prefix": api_prefix,
        "auth_mode": auth_mode,
        "verify_ssl": verify_ssl,
        "timeout_seconds": timeout_seconds,
        "default_refresh_mode": default_refresh_mode,
        "update_type": update_type,
        "events": events,
        "media_filter_enabled": media_filter_enabled,
        "media_extensions": media_extensions,
        "quiet_seconds": quiet_seconds,
        "max_wait_seconds": max_wait_seconds,
        "wait_transfer_idle": wait_transfer_idle,
        "idle_scope": idle_scope,
        "post_idle_delay_seconds": post_idle_delay_seconds,
        "mappings": mappings,
        "changed_at": float(prev.get("changed_at") or 0.0),
        "revision": int(prev.get("revision") or 0),
        "auth_revision": int(prev.get("auth_revision") or 0),
    }


def public_config(config: Dict[str, Any]) -> Dict[str, Any]:
    """脱敏对外展示配置（绝不返回 api_key 明文）。"""
    out = {k: v for k, v in config.items() if k != "api_key"}
    out["api_key_set"] = bool(config.get("api_key"))
    return out


def server_key(config: Dict[str, Any]) -> str:
    """生成仅标识当前 Emby 服务端点的哈希键（不含密钥）。"""
    url = str(config.get("server_url") or "").strip()
    if not url:
        return ""
    prefix = str(config.get("api_prefix") if config.get("api_prefix") is not None else "/emby")
    raw = json.dumps([url, prefix], ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def load_config(directory: Any) -> Dict[str, Any]:
    """从插件数据目录加载并补齐默认字段的配置；不存在或损坏时安全回退默认值。"""
    base = default_config()
    path = Path(directory) / "config.json"
    if not path.exists():
        return base
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return base
    if not isinstance(raw, dict):
        return base

    merged = {**base, **raw}
    # 按安全模式回放校验；即使历史文件有部分缺失字段也补齐
    try:
        validated = validate_config_payload(
            {**merged, "enabled": False if not merged.get("server_url") or not merged.get("api_key") else merged.get("enabled")},
            previous=merged,
        )
    except ValueError:
        return base

    validated["changed_at"] = float(raw.get("changed_at") or 0.0)
    validated["revision"] = int(raw.get("revision") or 0)
    validated["auth_revision"] = int(raw.get("auth_revision") or 0)
    return validated


def write_config(directory: Any, config: Dict[str, Any]) -> None:
    """原子写入 config.json 并落实 0700/0600 权限与目录 fsync。"""
    dir_path = Path(directory)
    dir_path.mkdir(parents=True, exist_ok=True)
    try:
        dir_path.chmod(0o700)
    except OSError:
        pass

    tmp_name: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=dir_path,
            prefix=".config.",
            suffix=".tmp",
            delete=False,
        ) as fp:
            tmp_name = fp.name
            json.dump(config, fp, ensure_ascii=False, indent=2)
            fp.flush()
            os.fsync(fp.fileno())
        try:
            os.chmod(tmp_name, 0o600)
        except OSError:
            pass
        os.replace(tmp_name, dir_path / "config.json")
        tmp_name = None
        try:
            dir_fd = os.open(dir_path, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    finally:
        if tmp_name and os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def is_media_file(filename: str, config: Dict[str, Any]) -> bool:
    """判断文件名是否属于配置允许触发刷新的媒体/字幕文件。"""
    if not config.get("media_filter_enabled", True):
        return True
    name = str(filename or "").replace("\\", "/").strip().split("/")[-1]
    if not name or "." not in name or name.startswith(".") and name.count(".") == 1:
        return False
    ext = name.rsplit(".", 1)[-1].lower()
    if not ext:
        return False
    allowed = {str(e).lstrip(".").lower() for e in (config.get("media_extensions") or ())}
    return ext in allowed


def _split_cloud_segments(cloud_path: str) -> List[str]:
    norm = normalize_cloud_path(cloud_path, allow_root=True)
    if norm == "/":
        return []
    return [p for p in norm.split("/") if p]


def _join_emby_path(emby_prefix: str, rel_segments: List[str], style: str) -> str:
    if not emby_prefix:
        return ""
    if style == "windows":
        base = emby_prefix.rstrip("\\")
        if not rel_segments:
            return emby_prefix
        if base.endswith(":"):
            return base + "\\" + "\\".join(rel_segments)
        return base + "\\" + "\\".join(rel_segments)
    # POSIX
    if emby_prefix == "/":
        return "/" + "/".join(rel_segments) if rel_segments else "/"
    base = emby_prefix.rstrip("/")
    return base + "/" + "/".join(rel_segments) if rel_segments else base


def resolve_mapping(
    config: Dict[str, Any],
    drive_id: Optional[int],
    cloud_dir: str,
    filename: str = "",
) -> Optional[Dict[str, Any]]:
    """
    将 (drive_id, cloud_dir, filename) 解析为命中的最佳映射规则与 Emby 目标路径。

    匹配优先级：
      1. 指定具体 drive_id 的规则优先于通配规则（drive_id=None）
      2. 网盘前缀路径分段数越多（更长更具体）越优先
      3. 同分情况下按规则列表顺序取先者
    """
    norm_dir = normalize_cloud_path(cloud_dir or "/", allow_root=True)
    dir_segs = _split_cloud_segments(norm_dir)
    clean_file = str(filename or "").replace("\\", "/").strip().split("/")[-1]
    if clean_file in (".", ".."):
        clean_file = ""

    candidates: List[Tuple[Tuple[int, int, int, int], Dict[str, Any], List[str], List[str]]] = []
    for idx, rule in enumerate(config.get("mappings") or ()):
        if not isinstance(rule, dict) or not rule.get("enabled", True):
            continue
        r_drive = rule.get("drive_id")
        if r_drive is not None and (drive_id is None or int(r_drive) != int(drive_id)):
            continue
        prefix = normalize_cloud_path(rule.get("cloud_prefix") or "/", allow_root=True)
        prefix_segs = _split_cloud_segments(prefix)
        if len(dir_segs) < len(prefix_segs):
            continue
        if dir_segs[: len(prefix_segs)] != prefix_segs:
            continue
        rel_segs = dir_segs[len(prefix_segs) :]
        score = (
            1 if r_drive is not None else 0,
            len(prefix_segs),
            len(prefix),
            -idx,
        )
        candidates.append((score, rule, prefix_segs, rel_segs))

    if not candidates:
        return None

    candidates.sort(key=lambda item: item[0], reverse=True)
    _, rule, prefix_segs, rel_segs = candidates[0]

    depth = int(rule.get("dir_depth") or 0)
    target_rel = rel_segs[:depth] if depth > 0 else list(rel_segs)
    effective_cloud_segs = prefix_segs + target_rel
    effective_cloud_dir = "/" + "/".join(effective_cloud_segs) if effective_cloud_segs else "/"

    emby_prefix = str(rule.get("emby_prefix") or "")
    rule_style = str(rule.get("path_style") or "auto")
    resolved_style = detect_path_style(emby_prefix, rule_style) if emby_prefix else rule_style

    emby_path = ""
    if emby_prefix:
        emby_path = _join_emby_path(emby_prefix, target_rel, resolved_style)
        if rule.get("notify_target") == "file" and clean_file and depth == 0:
            sep = "\\" if resolved_style == "windows" else "/"
            if emby_path.endswith(sep):
                emby_path = emby_path + clean_file
            else:
                emby_path = emby_path + sep + clean_file

    rule_mode = str(rule.get("refresh_mode") or "inherit")
    default_mode = str(config.get("default_refresh_mode") or "path_updated")
    effective_mode = default_mode if rule_mode == "inherit" else rule_mode

    return {
        "rule_id": str(rule.get("id") or ""),
        "rule_name": str(rule.get("name") or ""),
        "drive_id": drive_id,
        "cloud_prefix": normalize_cloud_path(rule.get("cloud_prefix") or "/", allow_root=True),
        "cloud_dir": effective_cloud_dir,
        "raw_cloud_dir": norm_dir,
        "emby_prefix": emby_prefix,
        "emby_path": emby_path,
        "path_style": resolved_style,
        "refresh_mode": effective_mode,
        "library_id": str(rule.get("library_id") or ""),
        "library_name": str(rule.get("library_name") or ""),
        "notify_target": str(rule.get("notify_target") or "dir"),
    }


def _tokenize_emby_path(path: str) -> Optional[Tuple[str, Tuple[str, ...]]]:
    """将 Emby 路径拆为 `(style, segments)` 用于前缀边界匹配。"""
    raw = str(path or "").strip()
    if not raw:
        return None
    style = detect_path_style(raw, "auto")
    try:
        norm = normalize_emby_prefix(raw, style)
    except ValueError:
        return None
    if style == "windows":
        if norm.startswith("\\\\"):
            parts = [p.lower() for p in norm.lstrip("\\").split("\\") if p]
            return ("windows_unc", tuple(parts))
        m = _WINDOWS_DRIVE_RE.match(norm)
        if m:
            drive = m.group(1).lower() + ":"
            rest = [p.lower() for p in (m.group(3) or "").split("\\") if p]
            return ("windows_drive", tuple([drive] + rest))
        parts = [p.lower() for p in norm.split("\\") if p]
        return ("windows_rel", tuple(parts))
    parts = [p for p in norm.split("/") if p]
    return ("posix", tuple(parts))


def match_library_by_path(
    libraries: List[Dict[str, Any]],
    emby_path: str,
) -> Optional[Dict[str, Any]]:
    """根据 Emby VirtualFolders 的 Locations 自动反查包含目标路径的最具体媒体库。"""
    target_tok = _tokenize_emby_path(emby_path)
    if target_tok is None:
        return None
    target_style, target_segs = target_tok

    best: Optional[Tuple[Tuple[int, int], Dict[str, Any]]] = None
    for lib in libraries or ():
        if not isinstance(lib, dict):
            continue
        for loc in lib.get("locations") or ():
            loc_tok = _tokenize_emby_path(str(loc))
            if loc_tok is None:
                continue
            loc_style, loc_segs = loc_tok
            if loc_style != target_style:
                continue
            if len(target_segs) < len(loc_segs):
                continue
            if target_segs[: len(loc_segs)] != loc_segs:
                continue
            score = (len(loc_segs), len(str(loc)))
            if best is None or score > best[0]:
                best = (score, lib)

    return best[1] if best is not None else None
