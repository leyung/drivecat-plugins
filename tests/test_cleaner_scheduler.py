"""持久化状态与定时调度器单元测试（cleaner_state.py & cleaner_scheduler.py）。"""

import asyncio
from dataclasses import dataclass
from datetime import datetime
import sys
import tempfile
import unittest
from pathlib import Path
from typing import List

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugins" / "file-cleaner"))

from cleaner_engine import PRESETS  # noqa: E402
from cleaner_scheduler import CleanerScheduler  # noqa: E402
from cleaner_state import CleanerState, MAX_HISTORY_RECORDS  # noqa: E402


@dataclass
class FakeItem:
    id: str
    name: str
    size: int = 0
    is_dir: bool = False
    parent_id: str = "0"


class FakeDrive:
    def __init__(self, items: List[FakeItem], delete_delay: float = 0.0):
        self.items = list(items)
        self.delete_delay = delete_delay
        self.deleted_ids: List[str] = []

    async def list_files(self, parent_id: str) -> List[FakeItem]:
        return [x for x in self.items if x.parent_id == parent_id]

    async def delete(self, file_id: str) -> bool:
        if self.delete_delay:
            await asyncio.sleep(self.delete_delay)
        self.deleted_ids.append(file_id)
        self.items = [x for x in self.items if x.id != file_id]
        return True


class TestCleanerStateAndScheduler(unittest.TestCase):
    def test_state_templates_tasks_and_history_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = CleanerState(Path(tmp))

            # Templates CRUD + overwrite
            state.save_template("仅视频", PRESETS["video_only"]["rules"])
            state.save_template("仅视频", PRESETS["video_and_subtitles"]["rules"])
            tpls = state.list_templates()
            self.assertEqual(len(tpls), 1)
            self.assertIn("srt", tpls[0]["rules"]["exempt_extensions"])
            self.assertTrue(state.delete_template("仅视频"))
            self.assertEqual(state.list_templates(), [])

            # Tasks CRUD
            task = state.upsert_task({
                "name": "测试任务",
                "drive_config_id": 1,
                "drive_name": "我的115",
                "targets": [{"id": "d1", "name": "动漫", "path": "/动漫"}],
                "rules": PRESETS["video_only"]["rules"],
                "schedule_type": "daily",
                "daily_time": "04:30",
                "dry_run": True,
            })
            self.assertEqual(len(state.list_tasks()), 1)
            toggled = state.toggle_task(task["id"], False)
            self.assertFalse(toggled["enabled"])
            self.assertTrue(state.delete_task(task["id"]))
            self.assertEqual(state.list_tasks(), [])

            # History cap at MAX_HISTORY_RECORDS
            for i in range(MAX_HISTORY_RECORDS + 15):
                state.append_history({"task_name": f"run-{i}", "ran_at": float(i)})
            hist = state.list_history(limit=200, offset=0)
            self.assertEqual(hist["total"], MAX_HISTORY_RECORDS)
            self.assertEqual(hist["items"][0]["task_name"], f"run-{MAX_HISTORY_RECORDS + 14}")
            state.clear_history()
            self.assertEqual(state.list_history()["total"], 0)

    def test_is_task_due_interval_and_daily(self):
        base = datetime(2026, 12, 7, 10, 0, 0).timestamp()

        # Disabled task never due
        self.assertFalse(CleanerScheduler.is_task_due({"enabled": False, "schedule_type": "interval"}, base))

        # Interval
        t_int = {"enabled": True, "schedule_type": "interval", "interval_minutes": 60, "last_run_at": None}
        self.assertTrue(CleanerScheduler.is_task_due(t_int, base))
        t_int["last_run_at"] = base - 1800
        self.assertFalse(CleanerScheduler.is_task_due(t_int, base))
        t_int["last_run_at"] = base - 3600
        self.assertTrue(CleanerScheduler.is_task_due(t_int, base))

        # Daily at 09:30
        t_daily = {"enabled": True, "schedule_type": "daily", "daily_time": "09:30", "last_run_at": None}
        before_target = datetime(2026, 12, 7, 9, 29, 0).timestamp()
        after_target = datetime(2026, 12, 7, 9, 31, 0).timestamp()
        yesterday_run = datetime(2026, 12, 6, 9, 35, 0).timestamp()

        self.assertFalse(CleanerScheduler.is_task_due(t_daily, before_target))
        self.assertTrue(CleanerScheduler.is_task_due(t_daily, after_target))
        t_daily["last_run_at"] = yesterday_run
        self.assertTrue(CleanerScheduler.is_task_due(t_daily, after_target))
        # 今日已跑过
        t_daily["last_run_at"] = datetime(2026, 12, 7, 9, 30, 5).timestamp()
        self.assertFalse(CleanerScheduler.is_task_due(t_daily, after_target))

    def test_dry_run_vs_live_execution_and_reentry_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = CleanerState(Path(tmp))
            items = [
                FakeItem(id="d1", name="动漫", is_dir=True, parent_id="0"),
                FakeItem(id="f_vid", name="ep01.mkv", size=1_000_000_000, parent_id="d1"),
                FakeItem(id="f_jpg", name="cover.jpg", size=200_000, parent_id="d1"),
                FakeItem(id="f_nfo", name="tv.nfo", size=1024, parent_id="d1"),
            ]
            drive = FakeDrive(items, delete_delay=0.05)

            task = state.upsert_task({
                "name": "动漫自动清理",
                "enabled": True,
                "drive_config_id": 1,
                "drive_name": "我的115",
                "targets": [{"id": "d1", "name": "动漫", "path": "/动漫"}],
                "rules": PRESETS["video_only"]["rules"],
                "schedule_type": "interval",
                "interval_minutes": 60,
                "dry_run": True,
                "concurrency": 2,
                "pause_ms": 0,
            })

            async def get_drive(did: int):
                return drive

            def list_drives():
                return [{"id": 1, "name": "我的115", "drive_type": "115", "is_active": True}]

            scheduler = CleanerScheduler(state=state, drive_getter=get_drive, drives_lister=list_drives)

            # 1. Dry-Run 不调用 delete
            res_dry = asyncio.run(scheduler.run_task(task["id"]))
            self.assertEqual(res_dry["history"]["status"], "dry_run")
            self.assertEqual(res_dry["history"]["matched_files"], 2)
            self.assertEqual(res_dry["history"]["deleted_files"], 0)
            self.assertEqual(drive.deleted_ids, [])

            # 2. 强制正式执行 -> 删除 f_jpg 与 f_nfo，保留 f_vid
            res_live = asyncio.run(scheduler.run_task(task["id"], dry_run_override=False))
            self.assertEqual(res_live["history"]["status"], "success")
            self.assertEqual(res_live["history"]["deleted_files"], 2)
            self.assertEqual(set(drive.deleted_ids), {"f_jpg", "f_nfo"})
            self.assertEqual([x.id for x in drive.items if not x.is_dir], ["f_vid"])

            # 3. 并发防重入校验
            drive2 = FakeDrive([
                FakeItem(id="d1", name="动漫", is_dir=True, parent_id="0"),
                FakeItem(id="f_slow", name="slow.txt", size=100, parent_id="d1"),
            ], delete_delay=0.15)

            async def get_drive2(did: int):
                return drive2

            scheduler2 = CleanerScheduler(state=state, drive_getter=get_drive2, drives_lister=list_drives)

            async def _check_reentry():
                t1 = asyncio.create_task(scheduler2.run_task(task["id"], dry_run_override=False))
                await asyncio.sleep(0.02)
                with self.assertRaises(RuntimeError):
                    await scheduler2.run_task(task["id"], dry_run_override=False)
                await t1

            asyncio.run(_check_reentry())

            # 4. 网盘禁用时失败并写入 failed 历史
            scheduler_disabled = CleanerScheduler(
                state=state,
                drive_getter=get_drive2,
                drives_lister=lambda: [{"id": 1, "name": "我的115", "drive_type": "115", "is_active": False}],
            )
            res_fail = asyncio.run(scheduler_disabled.run_task(task["id"], dry_run_override=False))
            self.assertEqual(res_fail["history"]["status"], "failed")
            self.assertTrue(len(res_fail["history"]["errors"]) >= 1)


if __name__ == "__main__":
    unittest.main()
