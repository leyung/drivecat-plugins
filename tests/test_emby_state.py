from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import tempfile
import unittest

PLUGIN_DIR = Path(__file__).resolve().parents[1] / "plugins" / "emby-refresh"
sys.path.insert(0, str(PLUGIN_DIR))

from emby_client import EmbyResult  # noqa: E402
from emby_config import server_key, validate_config_payload, write_config  # noqa: E402
from emby_state import EmbyState  # noqa: E402


def make_cfg(**overrides):
    base = {
        "enabled": True,
        "server_url": "http://emby:8096",
        "api_key": "secret-k",
        "api_prefix": "/emby",
        "mappings": [
            {
                "id": "r1",
                "name": "剧集",
                "enabled": True,
                "drive_id": 1,
                "cloud_prefix": "/影视",
                "emby_prefix": "/mnt/115",
            }
        ],
    }
    base.update(overrides)
    cfg = validate_config_payload(base)
    cfg["changed_at"] = float(overrides.get("changed_at", 1000.0))
    cfg["revision"] = int(overrides.get("revision", 1))
    cfg["auth_revision"] = int(overrides.get("auth_revision", 1))
    return cfg


class TestEmbyState(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = make_cfg()
        write_config(self.tmp.name, self.cfg)
        self.state = EmbyState(self.tmp.name)
        self.s_key = server_key(self.cfg)
        self.state.status()

    def _update_cfg(self, now: float, **overrides):
        self.cfg = make_cfg(
            changed_at=now,
            revision=self.cfg["revision"] + 1,
            auth_revision=overrides.pop("auth_revision", self.cfg["auth_revision"]),
            **overrides,
        )
        write_config(self.tmp.name, self.cfg)
        self.state.status()

    def _enqueue(self, dedup_key="path:/mnt/115/剧集/A", now=1001.0, sample="01.mkv", drive_id=1):
        with self.state.connect(write=True) as db:
            return self.state.enqueue_batch(
                db,
                s_key=self.s_key,
                dedup_key=dedup_key,
                drive_id=drive_id,
                drive_name="我的115",
                cloud_path="/影视/剧集/A",
                emby_path="/mnt/115/剧集/A",
                library_id="",
                library_name="",
                refresh_mode="path_updated",
                rule_id="r1",
                rule_name="剧集",
                hook_source="after_upload",
                sample_file=sample,
                now=now,
                quiet_seconds=10,
                max_wait_seconds=60,
            )

    def test_concurrent_capture_hook_and_permissions(self):
        self.assertEqual(self.state.path.stat().st_mode & 0o777, 0o600)

        def worker(i):
            return EmbyState(self.tmp.name).capture_hook(
                "after_upload",
                {"drive_config_id": 1, "remote_path": f"/影视/剧集/A/{i}.mkv"},
                now=1000.0 + i,
            )

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(worker, range(12)))
        self.assertTrue(all(results))
        clues = self.state.take_inbox()
        self.assertEqual(len(clues), 12)
        self.state.delete_inbox_ids([c["id"] for c in clues[:5]])
        self.assertEqual(len(self.state.take_inbox()), 7)

        # 关闭总开关时拒绝接收事件
        self._update_cfg(1050.0, enabled=False)
        self.assertFalse(
            self.state.capture_hook("after_upload", {"drive_config_id": 1, "remote_path": "/影视/a.mkv"})
        )

    def test_quiet_window_max_wait_and_inflight_isolation(self):
        # 持续每 5 秒来一个文件：窗口最多等待 first_at + 60
        for i in range(0, 15):
            bid = self._enqueue(now=1000.0 + i * 5, sample=f"{i}.mkv")
        st = self.state.status()
        self.assertEqual(st["pending_count"], 1)
        self.assertEqual(st["rows"][0]["file_count"], 15)
        self.assertEqual(st["rows"][0]["due"], 1060.0)
        self.assertIsNone(self.state.claim(1059.0))

        first = self.state.claim(1060.0)
        self.assertIsNotNone(first)
        self.assertEqual(first["id"], bid)
        # 发送中时禁止其他 claim 并发发出，同时新事件生成独立新批次
        self.assertIsNone(self.state.claim(1061.0))
        second_bid = self._enqueue(now=1061.0, sample="new.mkv")
        self.assertNotEqual(second_bid, bid)

        self.state.finish(first, EmbyResult(True, http_status=204), 1062.0, "path_updated")
        st_after = self.state.status()
        self.assertEqual(st_after["pending_count"], 1)
        self.assertEqual(st_after["history_count"], 1)
        self.assertEqual(st_after["history"][0]["file_count"], 15)

        self.assertIsNone(self.state.claim(1070.0))
        second = self.state.claim(1071.0)
        self.assertEqual(second["id"], second_bid)

    def test_retry_backoff_exhausted_and_manual_retry(self):
        bid = self._enqueue(now=1000.0)
        due = 1010.0
        for attempt, delay in enumerate((30, 120, 600, 600), start=1):
            claimed = self.state.claim(due)
            self.assertIsNotNone(claimed)
            self.assertEqual(claimed["attempts"], attempt)
            self.state.finish(
                claimed,
                EmbyResult(False, kind="server", error="HTTP 503", http_status=503, retryable=True),
                due,
            )
            # 新文件合入退避中的批次，绝不重置重试次数或退避时间
            self._enqueue(now=due + 1, sample=f"extra-{attempt}.mkv")
            row = self.state.status()["rows"][0]
            self.assertEqual(row["attempts"], attempt)
            due += delay

        row = self.state.status()["rows"][0]
        self.assertEqual(row["status"], "exhausted")
        self.assertIsNone(self.state.claim(due + 5000))

        self.state.retry(bid, due + 5001)
        reclaimed = self.state.claim(due + 5001)
        self.assertIsNotNone(reclaimed)
        self.assertEqual(reclaimed["attempts"], 1)

    def test_auth_pause_auto_resume_rate_limit_and_lease_recovery(self):
        bid = self._enqueue(now=1000.0)
        first = self.state.claim(1010.0)
        self.state.finish(first, EmbyResult(False, kind="auth", error="HTTP 401", http_status=401), 1011.0)
        self.assertTrue(self.state.status()["paused"])
        self.assertIsNone(self.state.claim(1050.0))

        # 更新 API Key（auth_revision 递增）后自动解除暂停并重回 waiting
        self._update_cfg(1051.0, api_key="new-secret", auth_revision=2)
        self.assertFalse(self.state.status()["paused"])
        resumed = self.state.claim(1052.0)
        self.assertEqual(resumed["id"], bid)

        # 429 触发全服 rate_limit 退避
        self.state.finish(
            resumed,
            EmbyResult(False, kind="rate_limit", error="HTTP 429", http_status=429, retryable=True, retry_at=2000.0),
            1053.0,
        )
        self._enqueue(dedup_key="path:/mnt/115/剧集/B", now=1054.0)
        self.assertIsNone(self.state.claim(1999.0))
        second = self.state.claim(2000.0)
        self.assertIsNotNone(second)

        # 租约过期自动恢复，且旧租约结果无法 finish 新尝试
        self.assertIsNone(self.state.claim(2059.0))
        third = self.state.claim(2065.0)
        self.assertIsNotNone(third)
        self.assertNotEqual(third["lease"], second["lease"])
        self.state.finish(second, EmbyResult(True, http_status=204), 2066.0)
        # 陈旧 finish 被忽略，当前 sending 仍存在
        self.assertEqual(self.state.status()["rows"][0]["status"], "sending")
        self.state.finish(third, EmbyResult(True, http_status=204), 2067.0)
        self.assertEqual(self.state.status()["pending_count"], 1)

    def test_config_switch_isolation_and_history_maintenance(self):
        bid = self._enqueue(now=1000.0)
        self._update_cfg(1005.0, server_url="http://emby-2:8096", auth_revision=2)
        self.assertIsNone(self.state.claim(1020.0))
        self.assertTrue(self.state.status()["rows"][0]["config_changed"])
        with self.assertRaises(ValueError):
            self.state.retry(bid, 1020.0)

        # 插入超过 30 天与超过 5000 条历史，验证维护保留最新 5000 条且不影响待处理队列
        with self.state.connect(write=True) as db:
            sql = """INSERT INTO history(
                server_key, drive_id, drive_name, cloud_path, emby_path,
                library_id, library_name, refresh_mode, actual_mode, rule_id, rule_name,
                hook_source, status, file_count, sample_files, attempts, last_request,
                updated, error, http_status
            ) VALUES (?,1,'115','/a','/mnt/a','','','path_updated','path_updated','r1','剧集',
                'after_upload','success',1,'[]',1,1000,?,'',204)"""
            db.execute(sql, (self.s_key, 10.0))
            db.executemany(sql, [(self.s_key, 5_000_000.0 + i) for i in range(5003)])
        self.state.maintain(5_020_000.0)
        self.assertEqual(self.state.status()["history_count"], 5000)
        self.assertEqual(self.state.status()["pending_count"], 1)

        self.state.clear_history()
        self.assertEqual(self.state.status()["history_count"], 0)
        self.assertEqual(self.state.status()["pending_count"], 1)


if __name__ == "__main__":
    unittest.main()
