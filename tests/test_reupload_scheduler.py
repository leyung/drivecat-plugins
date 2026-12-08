import asyncio
from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "plugins" / "deferred-reupload"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from devrt.stubs import FileInfo, MockDb, TransferTask, UploadTarget, UploadTask, WatchRule  # noqa: E402
from reupload_manager import ReuploadManager  # noqa: E402
from reupload_repo import HostModels, ReuploadRepository  # noqa: E402
from reupload_scheduler import ReuploadScheduler  # noqa: E402
from reupload_state import ReuploadState  # noqa: E402


MODELS = HostModels(
    UploadTask=UploadTask,
    WatchRule=WatchRule,
    UploadTarget=UploadTarget,
    TransferTask=TransferTask,
    SyncRule=None,
)


class FakeDrive:
    def __init__(self):
        self.files = []

    async def get_quota(self):
        return {"used": 0, "total": 1000}

    async def list_files(self, parent_id="0"):
        return []

    async def resolve_path(self, remote_path):
        return "dir1"

    async def upload_file(self, local_path, remote_parent_id="0", progress_callback=None):
        p = Path(local_path)
        size = p.stat().st_size if p.is_file() else 0
        if progress_callback:
            progress_callback(size, size)
        return FileInfo(id="f_up", name=p.name, size=size, is_dir=False, parent_id=remote_parent_id)


class TestReuploadScheduler(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = ReuploadState(self.root / "plugin_data")

    def test_is_schedule_due_interval_and_daily(self):
        base = datetime(2026, 12, 8, 10, 0, 0).timestamp()
        s_int = {"enabled": True, "schedule_type": "interval", "interval_minutes": 30, "last_run_at": None}
        self.assertTrue(ReuploadScheduler.is_schedule_due(s_int, now_ts=base))
        s_int["last_run_at"] = base - 600
        self.assertFalse(ReuploadScheduler.is_schedule_due(s_int, now_ts=base))
        s_int["last_run_at"] = base - 1800
        self.assertTrue(ReuploadScheduler.is_schedule_due(s_int, now_ts=base))

        before_target = datetime(2026, 12, 8, 0, 4, 0).timestamp()
        after_target = datetime(2026, 12, 8, 0, 6, 0).timestamp()
        yesterday_run = datetime(2026, 12, 7, 1, 0, 0).timestamp()
        today_run = datetime(2026, 12, 8, 0, 5, 30).timestamp()

        s_daily = {"enabled": True, "schedule_type": "daily", "daily_time": "00:05", "last_run_at": None}
        self.assertFalse(ReuploadScheduler.is_schedule_due(s_daily, now_ts=before_target))
        self.assertTrue(ReuploadScheduler.is_schedule_due(s_daily, now_ts=after_target))
        s_daily["last_run_at"] = yesterday_run
        self.assertTrue(ReuploadScheduler.is_schedule_due(s_daily, now_ts=after_target))
        s_daily["last_run_at"] = today_run
        self.assertFalse(ReuploadScheduler.is_schedule_due(s_daily, now_ts=after_target + 300))

    async def test_scheduler_dry_run_real_run_cap_and_anti_reentrancy(self):
        watch_dir = self.root / "watch"
        watch_dir.mkdir()
        f1 = watch_dir / "a.mkv"
        f2 = watch_dir / "b.mkv"
        f1.write_bytes(b"aaa")
        f2.write_bytes(b"bbb")

        now_dt = datetime.now(timezone.utc)
        t1 = UploadTask(
            id=1, watch_rule_id=1, drive_config_id=1, upload_target_id=1,
            local_path=str(f1), remote_path="/up/a.mkv",
            status="quota_pending", file_size=3, created_at=now_dt,
        )
        t2 = UploadTask(
            id=2, watch_rule_id=1, drive_config_id=1, upload_target_id=1,
            local_path=str(f2), remote_path="/up/b.mkv",
            status="quota_pending", file_size=3, created_at=now_dt,
        )
        store = {
            WatchRule: [WatchRule(id=1, name="r1", local_path=str(watch_dir), is_enabled=True, post_action="keep")],
            UploadTarget: [UploadTarget(id=1, watch_rule_id=1, drive_config_id=1, remote_path="/up", is_enabled=True)],
            UploadTask: [t1, t2],
            TransferTask: [],
        }
        repo = ReuploadRepository(
            db_getter=lambda: MockDb(store, can_read=True, can_write=True),
            drives_lister=lambda: [{"id": 1, "name": "GDrive", "drive_type": "google", "is_active": True}],
            models=MODELS,
        )
        fake_drive = FakeDrive()

        async def get_drive(did):
            return fake_drive

        mgr = ReuploadManager(repo=repo, state=self.state, drive_getter=get_drive, work_dir=self.root / "plugin_data")
        scheduler = ReuploadScheduler(repo=repo, state=self.state, manager=mgr)

        sched = self.state.upsert_schedule({
            "name": "每日续传",
            "enabled": True,
            "task_types": ["upload"],
            "statuses": ["quota_pending"],
            "mode": "direct",
            "schedule_type": "interval",
            "interval_minutes": 10,
            "dry_run": True,
            "max_tasks_per_run": 1,
        })

        # 1. Dry-run 试跑（受 max_tasks_per_run=1 限制，不改 DB 状态）
        res_dry = await scheduler.run_schedule(sched["id"])
        self.assertEqual(res_dry["history"]["status"], "dry_run")
        self.assertEqual(res_dry["history"]["total"], 1)
        self.assertEqual(t1.status, "quota_pending")
        self.assertEqual(t2.status, "quota_pending")

        # 2. 防重入验证
        scheduler._running_ids.add(sched["id"])
        with self.assertRaises(RuntimeError):
            await scheduler.run_schedule(sched["id"])
        scheduler._running_ids.discard(sched["id"])

        # 3. 关闭 dry_run 后，真实定时 tick 执行（同样限 1 条 -> 只上传 t1）
        self.state.upsert_schedule({**sched, "dry_run": False})
        started = await scheduler.tick(now_ts=datetime.now().timestamp() + 1000)
        self.assertEqual(started, [sched["id"]])
        await scheduler.wait_idle()
        self.assertEqual(t1.status, "success")
        self.assertEqual(t2.status, "quota_pending")

        hist = self.state.list_history()
        self.assertGreaterEqual(hist["total"], 2)


if __name__ == "__main__":
    unittest.main()
