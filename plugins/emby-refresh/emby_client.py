"""
Emby 媒体库自动刷新插件 — Emby REST API 客户端（纯标准库实现）。

特点：
  - 仅使用 urllib + asyncio.to_thread，零第三方 HTTP 依赖
  - 禁用环境变量代理（ProxyHandler({})）与 HTTP 重定向（避免泄露 X-Emby-Token / api_key）
  - 响应体与错误文本绝不回显 API Key
"""

import asyncio
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
import json
import math
import socket
import ssl
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union
import urllib.error
import urllib.parse
import urllib.request
from urllib.parse import urlsplit, urlunsplit

from emby_config import validate_api_prefix


@dataclass(frozen=True)
class EmbyResult:
    """Emby API 调用统一结果。"""

    ok: bool
    kind: str = ""
    error: str = ""
    http_status: Optional[int] = None
    retryable: bool = False
    retry_at: Optional[float] = None
    data: Any = None


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """禁止自动跟随 3xx 重定向，防止把认证 Header/Query 转发给第三方。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def parse_retry_after(value: Optional[str], now: float) -> Optional[float]:
    """解析 HTTP Retry-After（秒数或 HTTP-date），返回绝对时间戳；无效时返回 None。"""
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        delay = float(text)
        return now + max(0.0, delay) if math.isfinite(delay) else None
    except ValueError:
        try:
            dt = parsedate_to_datetime(text)
            if dt is None:
                return None
            return max(now, dt.timestamp())
        except (ValueError, TypeError, OverflowError):
            return None


def build_emby_url(
    server_url: str,
    api_prefix: Optional[str],
    endpoint_path: str,
    query: Optional[Dict[str, str]] = None,
) -> str:
    """拼接 Emby 请求 URL，自动避免重复拼接 `/emby` 前缀。"""
    cleaned = str(server_url or "").strip().rstrip("/")
    if not cleaned:
        raise ValueError("Emby 服务地址不能为空")
    parsed = urlsplit(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Emby 服务地址必须是有效的 HTTP(S) URL")

    prefix = validate_api_prefix("/emby" if api_prefix is None else api_prefix)
    base_path = parsed.path.rstrip("/")
    if prefix and not (base_path == prefix or base_path.endswith(prefix)):
        base_path = f"{base_path}{prefix}"

    ep = "/" + str(endpoint_path or "").lstrip("/")
    full_path = f"{base_path}{ep}"

    query_pairs: List[Tuple[str, str]] = []
    if parsed.query:
        query_pairs.extend(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
    if query:
        for k, v in query.items():
            query_pairs.append((str(k), str(v)))
    encoded_query = urllib.parse.urlencode(query_pairs)
    return urlunsplit((parsed.scheme, parsed.netloc, full_path, encoded_query, ""))


def _sanitize_error(text: str, api_key: str) -> str:
    cleaned = str(text or "")
    if api_key:
        cleaned = cleaned.replace(api_key, "***")
    return cleaned[:240]


def _build_ssl_context(verify_ssl: bool) -> ssl.SSLContext:
    if verify_ssl:
        return ssl.create_default_context()
    return ssl._create_unverified_context()


def _sync_request(
    *,
    config: Dict[str, Any],
    method: str,
    endpoint_path: str,
    query: Optional[Dict[str, str]] = None,
    json_body: Any = None,
    empty_body: bool = False,
) -> Tuple[int, Dict[str, str], bytes]:
    server_url = str(config.get("server_url") or "").strip()
    api_key = str(config.get("api_key") or "").strip()
    if not server_url or not api_key:
        raise ValueError("请先填写 Emby 服务地址与 API Key")

    auth_mode = str(config.get("auth_mode") or "header").lower()
    req_query = dict(query or {})
    headers: Dict[str, str] = {"Accept": "application/json"}
    if auth_mode == "query":
        req_query["api_key"] = api_key
    else:
        headers["X-Emby-Token"] = api_key

    url = build_emby_url(server_url, config.get("api_prefix", "/emby"), endpoint_path, req_query)

    data: Optional[bytes] = None
    if json_body is not None:
        data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif empty_body:
        data = b""

    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    timeout = float(config.get("timeout_seconds") or 15)
    ssl_ctx = _build_ssl_context(bool(config.get("verify_ssl", True)))

    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirectHandler(),
        urllib.request.HTTPSHandler(context=ssl_ctx),
    )

    try:
        with opener.open(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", None) or resp.getcode())
            resp_headers = {k.lower(): v for k, v in resp.headers.items()} if resp.headers else {}
            body = resp.read()
            return status, resp_headers, body
    finally:
        opener.close()


async def _request(
    *,
    config: Dict[str, Any],
    method: str,
    endpoint_path: str,
    query: Optional[Dict[str, str]] = None,
    json_body: Any = None,
    empty_body: bool = False,
    parse_json: bool = False,
) -> EmbyResult:
    api_key = str(config.get("api_key") or "").strip()
    try:
        status, headers, body = await asyncio.to_thread(
            _sync_request,
            config=config,
            method=method,
            endpoint_path=endpoint_path,
            query=query,
            json_body=json_body,
            empty_body=empty_body,
        )
        if 200 <= status < 300:
            parsed: Any = None
            if parse_json and body:
                try:
                    parsed = json.loads(body.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    return EmbyResult(
                        False,
                        kind="http",
                        error="Emby 返回了非 JSON 响应",
                        http_status=status,
                        retryable=False,
                    )
            return EmbyResult(True, http_status=status, data=parsed)
        return EmbyResult(
            False,
            kind="http",
            error=f"Emby HTTP {status}",
            http_status=status,
            retryable=False,
        )
    except asyncio.CancelledError:
        raise
    except ValueError as exc:
        return EmbyResult(False, kind="configuration", error=_sanitize_error(str(exc), api_key))
    except urllib.error.HTTPError as exc:
        code = int(exc.code)
        resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        try:
            exc.close()
        except Exception:
            pass
        if code in (401, 403):
            return EmbyResult(
                False,
                kind="auth",
                error=f"Emby 鉴权失败 (HTTP {code})",
                http_status=code,
                retryable=False,
            )
        if code == 429:
            retry_at = parse_retry_after(resp_headers.get("retry-after"), time.time())
            return EmbyResult(
                False,
                kind="rate_limit",
                error="Emby 请求限流 (HTTP 429)",
                http_status=429,
                retryable=True,
                retry_at=retry_at,
            )
        if code >= 500:
            return EmbyResult(
                False,
                kind="server",
                error=f"Emby 服务端错误 (HTTP {code})",
                http_status=code,
                retryable=True,
            )
        return EmbyResult(
            False,
            kind="http",
            error=f"Emby HTTP {code}",
            http_status=code,
            retryable=False,
        )
    except (socket.timeout, TimeoutError):
        return EmbyResult(False, kind="timeout", error="Emby 请求超时", retryable=True)
    except ssl.SSLError:
        return EmbyResult(False, kind="tls", error="Emby TLS/SSL 证书校验失败", retryable=False)
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, ssl.SSLError):
            return EmbyResult(False, kind="tls", error="Emby TLS/SSL 证书校验失败", retryable=False)
        if isinstance(reason, (socket.timeout, TimeoutError)):
            return EmbyResult(False, kind="timeout", error="Emby 请求超时", retryable=True)
        return EmbyResult(
            False,
            kind="network",
            error=_sanitize_error(f"Emby 网络连接失败: {reason}", api_key),
            retryable=True,
        )
    except OSError as exc:
        return EmbyResult(
            False,
            kind="network",
            error=_sanitize_error(f"Emby 网络异常: {exc}", api_key),
            retryable=True,
        )


async def test_connection(config: Dict[str, Any]) -> EmbyResult:
    """调用 `/System/Info` 测试 Emby 连接与 API Key 有效性。"""
    res = await _request(
        config=config,
        method="GET",
        endpoint_path="/System/Info",
        parse_json=True,
    )
    if not res.ok:
        return res
    raw = res.data if isinstance(res.data, dict) else {}
    info = {
        "server_name": str(raw.get("ServerName") or ""),
        "version": str(raw.get("Version") or ""),
        "id": str(raw.get("Id") or ""),
        "operating_system": str(raw.get("OperatingSystem") or ""),
    }
    return EmbyResult(True, http_status=res.http_status, data=info)


async def list_libraries(config: Dict[str, Any]) -> EmbyResult:
    """调用 `/Library/VirtualFolders` 获取 Emby 媒体库列表及物理路径。"""
    res = await _request(
        config=config,
        method="GET",
        endpoint_path="/Library/VirtualFolders",
        parse_json=True,
    )
    if not res.ok:
        return res
    raw_list = res.data if isinstance(res.data, list) else []
    libraries: List[Dict[str, Any]] = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        lib_id = str(item.get("ItemId") or item.get("Id") or "").strip()
        name = str(item.get("Name") or "").strip()
        collection_type = str(item.get("CollectionType") or "").strip()
        locations: List[str] = []
        for loc in item.get("Locations") or ():
            if isinstance(loc, str) and loc.strip():
                locations.append(loc.strip())
        if not locations:
            for pinfo in item.get("PathInfos") or ():
                if isinstance(pinfo, dict):
                    p = pinfo.get("Path")
                    if isinstance(p, str) and p.strip():
                        locations.append(p.strip())
        libraries.append(
            {
                "id": lib_id,
                "name": name,
                "collection_type": collection_type,
                "locations": locations,
            }
        )
    return EmbyResult(True, http_status=res.http_status, data=libraries)


async def notify_media_updated(
    config: Dict[str, Any],
    paths: Union[str, Sequence[str]],
    update_type: Optional[str] = None,
) -> EmbyResult:
    """调用 `POST /Library/Media/Updated` 通知 Emby 精准增量扫描指定路径。"""
    if isinstance(paths, str):
        path_list = [paths.strip()] if paths.strip() else []
    else:
        path_list = [str(p).strip() for p in (paths or ()) if str(p or "").strip()]
    if not path_list:
        return EmbyResult(False, kind="configuration", error="通知路径不能为空")

    u_type = str(update_type or config.get("update_type") or "Created").strip()
    if u_type not in ("Created", "Modified"):
        u_type = "Created"

    payload = {
        "Updates": [{"Path": p, "UpdateType": u_type} for p in path_list],
    }
    return await _request(
        config=config,
        method="POST",
        endpoint_path="/Library/Media/Updated",
        json_body=payload,
        parse_json=False,
    )


async def refresh_library(config: Dict[str, Any], library_id: str) -> EmbyResult:
    """调用 `POST /Items/{Id}/Refresh` 触发指定 Emby 媒体库扫描。"""
    lib_id = str(library_id or "").strip()
    if not lib_id:
        return EmbyResult(False, kind="configuration", error="缺少 Emby 媒体库 ID")

    encoded_id = urllib.parse.quote(lib_id, safe="")
    return await _request(
        config=config,
        method="POST",
        endpoint_path=f"/Items/{encoded_id}/Refresh",
        query={
            "Recursive": "true",
            "ImageRefreshMode": "Default",
            "MetadataRefreshMode": "Default",
            "ReplaceAllMetadata": "false",
            "ReplaceAllImages": "false",
        },
        empty_body=True,
        parse_json=False,
    )
