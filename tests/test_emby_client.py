from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch

PLUGIN_DIR = Path(__file__).resolve().parents[1] / "plugins" / "emby-refresh"
sys.path.insert(0, str(PLUGIN_DIR))

from emby_client import (  # noqa: E402
    build_emby_url,
    list_libraries,
    notify_media_updated,
    parse_retry_after,
    refresh_library,
    test_connection,
)


def make_config(base_url: str, **overrides):
    cfg = {
        "server_url": base_url,
        "api_prefix": "/emby",
        "api_key": "emby-secret-token",
        "auth_mode": "header",
        "verify_ssl": True,
        "timeout_seconds": 5,
        "update_type": "Created",
    }
    cfg.update(overrides)
    return cfg


class TestEmbyClient(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.calls = []
        self.next_status = 200
        self.next_headers = {}
        self.next_body = b"{}"
        self.delay = 0.0
        test_case = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def _handle(self, method: str):
                length = int(self.headers.get("Content-Length") or 0)
                raw_body = self.rfile.read(length) if length > 0 else b""
                test_case.calls.append(
                    {
                        "method": method,
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": raw_body.decode("utf-8", errors="replace"),
                    }
                )
                if test_case.delay > 0:
                    time.sleep(test_case.delay)
                try:
                    self.send_response(test_case.next_status)
                    for k, v in test_case.next_headers.items():
                        self.send_header(k, v)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    if test_case.next_status != 204 and test_case.next_body:
                        self.wfile.write(test_case.next_body)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def test_build_emby_url_prefix_dedup(self):
        self.assertEqual(
            build_emby_url("http://127.0.0.1:8096", "/emby", "/System/Info"),
            "http://127.0.0.1:8096/emby/System/Info",
        )
        self.assertEqual(
            build_emby_url("http://127.0.0.1:8096/emby", "/emby", "/System/Info"),
            "http://127.0.0.1:8096/emby/System/Info",
        )
        self.assertEqual(
            build_emby_url("http://127.0.0.1:8096/sub/emby", "/emby", "/Library/Media/Updated"),
            "http://127.0.0.1:8096/sub/emby/Library/Media/Updated",
        )
        self.assertEqual(
            build_emby_url("http://127.0.0.1:8096/myemby", "/emby", "/System/Info"),
            "http://127.0.0.1:8096/myemby/emby/System/Info",
        )
        self.assertEqual(
            build_emby_url("http://127.0.0.1:8096", "", "/System/Info", {"api_key": "abc"}),
            "http://127.0.0.1:8096/System/Info?api_key=abc",
        )

    async def test_system_info_and_libraries_and_header_vs_query_auth(self):
        self.next_body = json.dumps(
            {"ServerName": "HomeEmby", "Version": "4.8.10.0", "Id": "srv1", "OperatingSystem": "Linux"}
        ).encode("utf-8")
        res = await test_connection(make_config(self.base_url))
        self.assertTrue(res.ok)
        self.assertEqual(res.data["server_name"], "HomeEmby")
        self.assertEqual(res.data["version"], "4.8.10.0")
        self.assertEqual(self.calls[-1]["path"], "/emby/System/Info")
        self.assertEqual(self.calls[-1]["headers"]["x-emby-token"], "emby-secret-token")

        self.next_body = json.dumps(
            [
                {"Name": "剧集", "ItemId": "3", "CollectionType": "tvshows", "Locations": ["/mnt/115/剧集"]},
                {"Name": "电影", "Id": "4", "CollectionType": "movies", "PathInfos": [{"Path": "Z:\\电影"}]},
            ]
        ).encode("utf-8")
        lib_res = await list_libraries(make_config(self.base_url, auth_mode="query", api_prefix=""))
        self.assertTrue(lib_res.ok)
        self.assertEqual(len(lib_res.data), 2)
        self.assertEqual(lib_res.data[0]["id"], "3")
        self.assertEqual(lib_res.data[1]["locations"], ["Z:\\电影"])
        self.assertEqual(self.calls[-1]["path"], "/Library/VirtualFolders?api_key=emby-secret-token")
        self.assertNotIn("x-emby-token", self.calls[-1]["headers"])

    async def test_notify_media_updated_refresh_library_and_no_proxy(self):
        self.next_status = 204
        self.next_body = b""
        with patch.dict(
            os.environ,
            {
                "HTTP_PROXY": "http://127.0.0.1:1",
                "http_proxy": "http://127.0.0.1:1",
                "NO_PROXY": "",
                "no_proxy": "",
            },
        ):
            res = await notify_media_updated(make_config(self.base_url), ["/mnt/115/剧集/某剧"], "Created")
        self.assertTrue(res.ok)
        self.assertEqual(res.http_status, 204)
        self.assertEqual(self.calls[-1]["method"], "POST")
        self.assertEqual(self.calls[-1]["path"], "/emby/Library/Media/Updated")
        self.assertEqual(
            json.loads(self.calls[-1]["body"]),
            {"Updates": [{"Path": "/mnt/115/剧集/某剧", "UpdateType": "Created"}]},
        )

        ref = await refresh_library(make_config(self.base_url), "lib-9")
        self.assertTrue(ref.ok)
        self.assertTrue(self.calls[-1]["path"].startswith("/emby/Items/lib-9/Refresh?"))
        self.assertIn("Recursive=true", self.calls[-1]["path"])

    async def test_http_errors_no_redirect_and_secret_redaction(self):
        cases = [
            (401, "auth", False),
            (403, "auth", False),
            (404, "http", False),
            (429, "rate_limit", True),
            (500, "server", True),
            (503, "server", True),
            (302, "http", False),
        ]
        for code, expected_kind, expected_retry in cases:
            self.next_status = code
            self.next_headers = {"Retry-After": "90", "Location": f"{self.base_url}/redirected"}
            self.next_body = b'{"error":"emby-secret-token"}'
            before = len(self.calls)
            res = await notify_media_updated(make_config(self.base_url), ["/a"])
            self.assertEqual((res.ok, res.kind, res.http_status, res.retryable), (False, expected_kind, code, expected_retry))
            # 302 绝不跟随重定向
            self.assertEqual(len(self.calls), before + 1)
            self.assertNotIn("emby-secret-token", repr(res))
            if code == 429:
                self.assertGreater(res.retry_at, time.time() + 80)

    async def test_timeout_connection_refused_and_retry_after_date(self):
        self.delay = 0.4
        res_timeout = await notify_media_updated(
            make_config(self.base_url, timeout_seconds=0.08),
            ["/mnt/a"],
        )
        self.assertFalse(res_timeout.ok)
        self.assertEqual(res_timeout.kind, "timeout")
        self.assertTrue(res_timeout.retryable)

        self.server.shutdown()
        self.server.server_close()
        res_net = await notify_media_updated(make_config(self.base_url), ["/mnt/a"])
        self.assertFalse(res_net.ok)
        self.assertEqual(res_net.kind, "network")
        self.assertTrue(res_net.retryable)
        self.assertNotIn("emby-secret-token", repr(res_net))

        self.assertEqual(parse_retry_after("Thu, 01 Jan 1970 00:30:00 GMT", 1000.0), 1800.0)
        for bad in ("", "invalid", "nan", "inf"):
            self.assertIsNone(parse_retry_after(bad, 1000.0))


if __name__ == "__main__":
    unittest.main()
