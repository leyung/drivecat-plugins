from pathlib import Path
import sys
import tempfile
import types
import unittest

PLUGIN_DIR = Path(__file__).resolve().parents[1] / "plugins" / "emby-refresh"
DEVRT_DIR = Path(__file__).resolve().parents[1] / "devrt"
sys.path.insert(0, str(PLUGIN_DIR))
sys.path.insert(0, str(DEVRT_DIR.parent))

import devrt.stubs as stubs  # noqa: E402
from emby_client import EmbyResult  # noqa: E402
from emby_config import validate_config_payload, write_config  # noqa: E402
from emby_dispatcher import EmbyDispatcher, HostTransferMonitor, extract_event_targets  # noqa: E402
from emby_state import EmbyState  # noqa: E402


def _install_fake_app_models():
    app_mod = types.ModuleType("app")
    app_mod.__path__ = []
    models_mod = types.ModuleType("app.models")
    models_mod.__path__ = []
    watch_mod = types.ModuleType("app.models.watch")
    watch_mod.UploadTask = stubs.UploadTask
    transfer_mod = types.ModuleType("app.models.transfer")
    transfer_mod.TransferTask = stubs.TransferTask
    balance_mod = types.ModuleType("app.models.balance")
    balance_mod.BalanceRuleMember = stubs.BalanceRuleMember
    sys.modules["app"] = app_mod
    sys.modules["app.models"] = models_mod
    sys.modules["app.models.watch"] = watch_mod
    sys.modules["app.models.transfer"] = transfer_mod
    sys.modules["app.models.balance"] = balance_mod


_install_fake_app_models()


class FakeContext:
    def __init__(self, drives=None, db_store=None):
        self._drives = drives or [
            {"id": 1, "name": "115主力", "drive_type": "115", "is_active": True},
            {"id": 2, "name": "115备盘", "drive_type": "115", "is_active": True},
        ]
        self._db_store = db_store if db_store is not None else {}

    def list_drives(self):
        return [dict(d) for d in self._drives]

    def get_db(self):
        return stubs.MockDb(self._db_store, can_read=True, can_write=False)


class TestEmbyDispatcher(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = 1000.0
        self.db_store = {
            stubs.UploadTask: [],
            stubs.TransferTask: [],
            stubs.BalanceRuleMember: [],
        }
        self.ctx = FakeContext(db_store=self.db_store)
        self.cfg = validate_config_payload(
            {
                "enabled": True,
                "server_url": "http://emby:8096",
                "api_key": "secret-k",
                "quiet_seconds": 10,
                "max_wait_seconds": 60,
                "default_refresh_mode": "path_updated",
                "mappings": [
                    {
                        "id": "r1",
                        "name": "主力影视",
                        "enabled": True,
                        "drive_id": 1,
                        "cloud_prefix": "/影视",
                        "emby_prefix": "/mnt/115",
                    },
                    {
                        "id": "r2",
                        "name": "备盘影视",
                        "enabled": True,
                        "drive_id": 2,
                        "cloud_prefix": "/影视",
                        "emby_prefix": "/mnt/115_b",
                    },
                ],
            }
        )
        self.cfg["revision"] = 1
        self.cfg["auth_revision"] = 1
        self.cfg["changed_at"] = 1000.0
        write_config(self.tmp.name, self.cfg)
        self.state = EmbyState(self.tmp.name)

        self.notified = []
        self.refreshed = []
        self.library_calls = 0
        self.next_notify_result = EmbyResult(True, http_status=204)
        self.next_refresh_result = EmbyResult(True, http_status=204)
        self.libraries = [
            {"id": "10", "name": "主力库", "collection_type": "tvshows", "locations": ["/mnt/115"]},
            {"id": "20", "name": "备盘库", "collection_type": "movies", "locations": ["/mnt/115_b"]},
        ]

        async def fake_notify(config, paths, update_type):
            self.notified.append((list(paths), update_type))
            return self.next_notify_result

        async def fake_refresh(config, library_id):
            self.refreshed.append(library_id)
            return self.next_refresh_result

        async def fake_libraries(config):
            self.library_calls += 1
            return EmbyResult(True, http_status=200, data=self.libraries)

        self.dispatcher = EmbyDispatcher(
            self.state,
            HostTransferMonitor(self.ctx),
            notify_fn=fake_notify,
            refresh_fn=fake_refresh,
            libraries_fn=fake_libraries,
            clock=lambda: self.now,
        )

    def _update_cfg(self, **overrides):
        self.cfg = validate_config_payload({**self.cfg, **overrides}, previous=self.cfg)
        self.cfg["revision"] += 1
        self.cfg["changed_at"] = self.now
        write_config(self.tmp.name, self.cfg)

    def test_extract_event_targets_all_four_hooks_and_balance_group(self):
        by_id = {1: "115主力", 2: "115备盘"}
        by_name = {"115主力": 1, "115备盘": 2}

        t_up = extract_event_targets(
            "after_upload",
            {"drive_config_id": 1, "remote_path": "/影视/电影/a.mkv", "filename": "a.mkv"},
            by_id,
            by_name,
        )
        self.assertEqual(t_up[0]["event_key"], "after_upload")
        self.assertEqual(t_up[0]["cloud_dir"], "/影视/电影")
        self.assertEqual(t_up[0]["filename"], "a.mkv")

        t_tr_sync = extract_event_targets(
            "after_transfer",
            {"target_drive_id": 2, "target_path": "/影视/番剧/S01/01.mkv", "sync_rule_id": 7, "batch_id": 55},
            by_id,
            by_name,
        )
        self.assertEqual(t_tr_sync[0]["event_key"], "after_sync")
        self.assertEqual(t_tr_sync[0]["batch_id"], 55)

        # success_count=0 整批跳过
        self.assertEqual(
            extract_event_targets("after_folder_transfer", {"target_path": "/影视/某剧", "success_count": 0}),
            [],
        )

        # 均衡组多网盘拆分
        t_bal = extract_event_targets(
            "after_sync",
            {
                "target_type": "balance_group",
                "target_drive_names": ["115主力", "115备盘"],
                "target_path": "/影视/动漫",
                "success_count": 5,
                "batch_id": 88,
            },
            by_id,
            by_name,
        )
        self.assertEqual([(t["drive_id"], t["cloud_dir"], t["is_dir"]) for t in t_bal], [
            (1, "/影视/动漫", True),
            (2, "/影视/动漫", True),
        ])

    async def test_seen_batches_prevents_double_scan_and_media_filter_bypass(self):
        # 文件夹转存批次 101 只含 nfo/jpg，不应因后续 after_folder_transfer 绕过媒体过滤
        self.state.capture_hook(
            "after_transfer",
            {"batch_id": 101, "target_drive_id": 1, "target_path": "/影视/海报集/poster.jpg"},
            now=1001.0,
        )
        self.state.capture_hook(
            "after_transfer",
            {"batch_id": 101, "target_drive_id": 1, "target_path": "/影视/海报集/info.nfo"},
            now=1002.0,
        )
        await self.dispatcher.run()
        self.state.capture_hook(
            "after_folder_transfer",
            {"batch_id": 101, "target_drive_id": 1, "target_path": "/影视/海报集", "success_count": 2},
            now=1003.0,
        )
        self.now = 1020.0
        await self.dispatcher.run()
        self.assertEqual(self.notified, [])
        self.assertEqual(self.state.status()["stats"]["skipped_non_media"], 2)

        # 含有效视频的子任务与整批事件合并去重，不重复扫描根目录
        self.state.capture_hook(
            "after_transfer",
            {"batch_id": 102, "target_drive_id": 1, "target_path": "/影视/新剧/S01/01.mkv"},
            now=1021.0,
        )
        self.state.capture_hook(
            "after_folder_transfer",
            {"batch_id": 102, "target_drive_id": 1, "target_path": "/影视", "success_count": 1},
            now=1022.0,
        )
        self.now = 1040.0
        await self.dispatcher.run()
        self.assertEqual(self.notified, [(["/mnt/115/新剧/S01"], "Created")])

    async def test_wait_transfer_idle_all_and_same_drive_ignoring_deferred(self):
        self._update_cfg(wait_transfer_idle=True, idle_scope="all", post_idle_delay_seconds=5)
        # quota_pending / deferred / failed 不阻塞刷新，只有 running/pending/downloading/uploading 阻塞
        self.db_store[stubs.UploadTask] = [
            stubs.UploadTask(id=1, drive_config_id=1, status="quota_pending"),
            stubs.UploadTask(id=2, drive_config_id=1, status="running"),
        ]
        self.db_store[stubs.TransferTask] = [
            stubs.TransferTask(id=1, target_drive_id=2, status="deferred"),
        ]

        self.state.capture_hook(
            "after_upload",
            {"drive_config_id": 1, "remote_path": "/影视/电影/A/a.mkv"},
            now=1001.0,
        )
        self.now = 1020.0
        await self.dispatcher.run()
        self.assertEqual(self.notified, [])
        self.assertTrue(self.dispatcher.get_idle_status()["waiting"])

        # running 变成 success -> 进入 5 秒挂载缓冲
        self.db_store[stubs.UploadTask][1].status = "success"
        await self.dispatcher.run()
        self.assertEqual(self.notified, [])
        self.now = 1024.0
        await self.dispatcher.run()
        self.assertEqual(self.notified, [])

        # 缓冲 5 秒到达后放行
        self.now = 1025.0
        await self.dispatcher.run()
        self.assertEqual(self.notified, [(["/mnt/115/电影/A"], "Created")])

        # same_drive 模式：盘2 正在传输中不影响盘1 刷新
        self.notified.clear()
        self._update_cfg(wait_transfer_idle=True, idle_scope="same_drive", post_idle_delay_seconds=5)
        self.db_store[stubs.TransferTask].append(
            stubs.TransferTask(id=2, target_drive_id=2, status="downloading")
        )
        self.state.capture_hook("after_upload", {"drive_config_id": 1, "remote_path": "/影视/电影/B/b.mkv"}, now=1030.0)
        self.state.capture_hook("after_upload", {"drive_config_id": 2, "remote_path": "/影视/电影/C/c.mkv"}, now=1030.0)
        self.now = 1045.0
        await self.dispatcher.run()
        self.assertEqual(self.notified, [])
        self.now = 1050.0
        await self.dispatcher.run()
        # 仅盘1放行，盘2仍被阻塞
        self.assertEqual(self.notified, [(["/mnt/115/电影/B"], "Created")])
        self.assertEqual(self.state.status()["pending_count"], 1)

    async def test_library_refresh_cache_and_path_with_fallback(self):
        self._update_cfg(default_refresh_mode="library_refresh")
        self.state.capture_hook("after_upload", {"drive_config_id": 1, "remote_path": "/影视/电影/X/x.mkv"}, now=1001.0)
        self.state.capture_hook("after_upload", {"drive_config_id": 1, "remote_path": "/影视/电影/Y/y.mkv"}, now=1001.0)
        self.now = 1020.0
        await self.dispatcher.run()
        self.now = 1021.0
        await self.dispatcher.run()
        # 自动查到 library_id=10 并命中 60s 缓存
        self.assertEqual(self.refreshed, ["10", "10"])
        self.assertEqual(self.library_calls, 1)

        # path_with_fallback: 404 回退刷新媒体库；401 / 503 不回退
        self.refreshed.clear()
        self._update_cfg(default_refresh_mode="path_with_fallback")
        self.next_notify_result = EmbyResult(False, kind="http", error="HTTP 404", http_status=404, retryable=False)
        res_404 = await self.dispatcher.test_refresh({"drive_id": 1, "cloud_path": "/影视/剧集/某剧"})
        self.assertTrue(res_404["ok"])
        self.assertEqual(res_404["actual_mode"], "library_refresh_fallback")
        self.assertEqual(self.refreshed, ["10"])

        self.refreshed.clear()
        self.next_notify_result = EmbyResult(False, kind="server", error="HTTP 503", http_status=503, retryable=True)
        res_503 = await self.dispatcher.test_refresh({"drive_id": 1, "cloud_path": "/影视/剧集/某剧"})
        self.assertFalse(res_503["ok"])
        self.assertEqual(self.refreshed, [])

        self.next_notify_result = EmbyResult(False, kind="auth", error="HTTP 401", http_status=401, retryable=False)
        res_401 = await self.dispatcher.test_refresh({"drive_id": 1, "cloud_path": "/影视/剧集/某剧"})
        self.assertFalse(res_401["ok"])
        self.assertEqual(self.refreshed, [])

    async def test_manual_test_refresh_bypasses_idle_and_close_drains(self):
        import asyncio

        self._update_cfg(wait_transfer_idle=True, idle_scope="all", post_idle_delay_seconds=60)
        self.db_store[stubs.UploadTask] = [stubs.UploadTask(id=1, drive_config_id=1, status="running")]
        res = await self.dispatcher.test_refresh({"drive_id": 1, "cloud_path": "/影视/电影/手工", "filename": "m.mkv"})
        self.assertTrue(res["ok"])
        self.assertEqual(self.notified[-1], (["/mnt/115/电影/手工"], "Created"))

        # close() 等待正在进行的请求完成后才返回
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_notify(config, paths, update_type):
            started.set()
            await release.wait()
            return EmbyResult(True, http_status=204)

        self.dispatcher._notify_fn = slow_notify
        self._update_cfg(wait_transfer_idle=False)
        self.state.capture_hook("after_upload", {"drive_config_id": 1, "remote_path": "/影视/剧集/慢/1.mkv"}, now=1100.0)
        self.now = 1120.0
        running = asyncio.create_task(self.dispatcher.run())
        await asyncio.wait_for(started.wait(), timeout=2.0)
        closing = asyncio.create_task(self.dispatcher.close())
        await asyncio.sleep(0)
        self.assertFalse(closing.done())
        release.set()
        await asyncio.wait_for(running, timeout=2.0)
        await asyncio.wait_for(closing, timeout=2.0)
        self.assertIsNone(await self.dispatcher.deliver())


if __name__ == "__main__":
    unittest.main()
