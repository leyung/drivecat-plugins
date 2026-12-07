"""递归扫描与流式删除执行器单元测试（cleaner_manager.py）。"""

import asyncio
from dataclasses import dataclass
import sys
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugins" / "file-cleaner"))

from cleaner_engine import CleanRuleConfig, PRESETS  # noqa: E402
from cleaner_manager import CleanerManager, TargetDir  # noqa: E402


@dataclass
class FakeItem:
    id: str
    name: str
    size: int = 0
    is_dir: bool = False
    parent_id: str = "0"


class FakeDrive:
    def __init__(
        self,
        items: List[FakeItem],
        list_errors: Optional[Dict[str, Exception]] = None,
        delete_behavior: Optional[Dict[str, tuple]] = None,
    ):
        self.items = list(items)
        self.list_errors = list_errors or {}
        self.delete_behavior = delete_behavior or {}
        self.deleted_calls: List[str] = []

    async def list_files(self, parent_id: str) -> List[FakeItem]:
        if parent_id in self.list_errors:
            raise self.list_errors[parent_id]
        return [x for x in self.items if x.parent_id == parent_id]

    async def delete(self, file_id: str) -> Any:
        delay, outcome = self.delete_behavior.get(file_id, (0, True))
        if delay:
            await asyncio.sleep(delay)
        self.deleted_calls.append(file_id)
        if isinstance(outcome, Exception):
            raise outcome
        if outcome:
            self.items = [x for x in self.items if x.id != file_id]
        return outcome


def _build_nested_items() -> List[FakeItem]:
    return [
        FakeItem(id="root_media", name="影视", is_dir=True, parent_id="0"),
        # 混合视频和杂项目录（不能标为空目录）
        FakeItem(id="d_movie", name="电影", is_dir=True, parent_id="root_media"),
        FakeItem(id="f_mkv", name="movie.mkv", size=2_000_000_000, parent_id="d_movie"),
        FakeItem(id="f_nfo", name="movie.nfo", size=2048, parent_id="d_movie"),
        # 电影下的纯杂项子目录 d_art -> d_art_deep（多层空目录）
        FakeItem(id="d_art", name="海报", is_dir=True, parent_id="d_movie"),
        FakeItem(id="f_jpg", name="poster.jpg", size=500_000, parent_id="d_art"),
        FakeItem(id="d_art_deep", name="缩略图", is_dir=True, parent_id="d_art"),
        FakeItem(id="f_png", name="thumb.png", size=120_000, parent_id="d_art_deep"),
        # 本身就空的子目录
        FakeItem(id="d_empty", name="空文件夹", is_dir=True, parent_id="root_media"),
    ]


class TestCleanerManager(unittest.TestCase):
    def test_recursive_scan_and_bottom_up_empty_dirs(self):
        drive = FakeDrive(_build_nested_items())
        cfg = CleanRuleConfig.from_dict({**PRESETS["video_only"]["rules"], "delete_empty_dirs": True})
        target = TargetDir(id="root_media", name="影视", path="/影视")

        res = asyncio.run(CleanerManager.scan(drive, [target], cfg, scan_pause_ms=0))
        summary = res["summary"]
        self.assertEqual(summary["scanned_dirs"], 5)
        self.assertEqual(summary["scanned_files"], 4)
        self.assertEqual(summary["kept_files_count"], 1)
        self.assertEqual(summary["matched_files_count"], 3)

        matched_ids = {f["id"] for f in res["matched_files"]}
        self.assertEqual(matched_ids, {"f_nfo", "f_jpg", "f_png"})

        # d_art_deep (depth=3) 必须排在 d_art (depth=2) 之前；root_media 绝不能出现
        empty_ids = [d["id"] for d in res["empty_dirs"]]
        self.assertNotIn("root_media", empty_ids)
        self.assertNotIn("d_movie", empty_ids)
        self.assertIn("d_art_deep", empty_ids)
        self.assertIn("d_art", empty_ids)
        self.assertIn("d_empty", empty_ids)
        self.assertLess(empty_ids.index("d_art_deep"), empty_ids.index("d_art"))

    def test_root_target_never_in_empty_dirs_even_if_all_files_deleted(self):
        items = [
            FakeItem(id="d_target", name="全杂项目录", is_dir=True, parent_id="0"),
            FakeItem(id="f1", name="a.txt", size=100, parent_id="d_target"),
            FakeItem(id="d_sub", name="sub", is_dir=True, parent_id="d_target"),
            FakeItem(id="f2", name="b.nfo", size=200, parent_id="d_sub"),
        ]
        drive = FakeDrive(items)
        cfg = CleanRuleConfig.from_dict({**PRESETS["video_only"]["rules"], "delete_empty_dirs": True})
        res = asyncio.run(
            CleanerManager.scan(drive, [TargetDir(id="d_target", name="全杂项目录", path="/全杂项目录")], cfg, scan_pause_ms=0)
        )
        empty_ids = [d["id"] for d in res["empty_dirs"]]
        self.assertEqual(empty_ids, ["d_sub"])

    def test_non_recursive_and_max_depth_protect_unscanned_dirs(self):
        drive = FakeDrive(_build_nested_items())
        # recursive=False 时，root_media 包含未扫描子目录，绝不能误判为空
        cfg_flat = CleanRuleConfig(mode="keep_only", keep_extensions=["mkv"], recursive=False, delete_empty_dirs=True)
        res_flat = asyncio.run(
            CleanerManager.scan(drive, [TargetDir(id="root_media", name="影视", path="/影视")], cfg_flat, scan_pause_ms=0)
        )
        self.assertEqual(res_flat["summary"]["scanned_dirs"], 1)
        self.assertEqual(res_flat["empty_dirs"], [])

        # max_depth=1：d_movie(depth=1) 下有未扫描的 d_art(depth=2)，d_movie 不标空
        cfg_d1 = CleanRuleConfig(mode="keep_only", keep_extensions=["mkv"], recursive=True, max_depth=1, delete_empty_dirs=True)
        res_d1 = asyncio.run(
            CleanerManager.scan(drive, [TargetDir(id="root_media", name="影视", path="/影视")], cfg_d1, scan_pause_ms=0)
        )
        empty_ids = [d["id"] for d in res_d1["empty_dirs"]]
        self.assertNotIn("d_movie", empty_ids)

    def test_cycle_and_partial_list_error_safety(self):
        items = [
            FakeItem(id="d_root", name="root", is_dir=True, parent_id="0"),
            FakeItem(id="d_err", name="broken", is_dir=True, parent_id="d_root"),
            FakeItem(id="d_ok", name="ok", is_dir=True, parent_id="d_root"),
            FakeItem(id="f_ok", name="junk.txt", size=50, parent_id="d_ok"),
            # 目录环引用 d_root -> d_cycle -> d_root
            FakeItem(id="d_root", name="cycle_link", is_dir=True, parent_id="d_ok"),
        ]
        drive = FakeDrive(items, list_errors={"d_err": RuntimeError("network timeout")})
        cfg = CleanRuleConfig(mode="keep_only", keep_extensions=["mkv"], delete_empty_dirs=True)
        res = asyncio.run(
            CleanerManager.scan(drive, [TargetDir(id="d_root", name="root", path="/root")], cfg, scan_pause_ms=0)
        )
        self.assertEqual(len(res["scan_errors"]), 1)
        self.assertEqual(res["scan_errors"][0]["dir_id"], "d_err")
        # 出错目录与含环引用目录均不可标为空目录
        empty_ids = [d["id"] for d in res["empty_dirs"]]
        self.assertNotIn("d_err", empty_ids)
        self.assertNotIn("d_ok", empty_ids)
        self.assertEqual([f["id"] for f in res["matched_files"]], ["f_ok"])

    def test_execute_falsy_exception_and_empty_dir_parent_guard(self):
        drive = FakeDrive(
            _build_nested_items(),
            delete_behavior={
                # f_png 返回 False 模拟驱动超时未确认
                "f_png": (0, False),
            },
        )
        cfg = CleanRuleConfig.from_dict({**PRESETS["video_only"]["rules"], "delete_empty_dirs": True})
        scan_res = asyncio.run(
            CleanerManager.scan(drive, [TargetDir(id="root_media", name="影视", path="/影视")], cfg, scan_pause_ms=0)
        )

        async def _run_exec():
            evs = []
            async for ev in CleanerManager.execute_stream(
                drive,
                scan_res["matched_files"],
                empty_dirs=scan_res["empty_dirs"],
                delete_empty_dirs=True,
                concurrency=2,
                pause_ms=0,
            ):
                evs.append(ev)
            return evs

        events = asyncio.run(_run_exec())
        by_id = {e["file_id"]: e for e in events if e["type"] == "progress"}
        done = next(e for e in events if e["type"] == "done")

        self.assertEqual(by_id["f_png"]["status"], "failed")
        self.assertIn("驱动未确认", by_id["f_png"]["error"])
        self.assertEqual(by_id["f_nfo"]["status"], "success")
        self.assertEqual(by_id["f_jpg"]["status"], "success")

        # f_png 失败，因此 d_art_deep 与父目录 d_art 都必须 skipped（绝不可删）
        self.assertEqual(by_id["d_art_deep"]["status"], "skipped")
        self.assertEqual(by_id["d_art"]["status"], "skipped")
        # d_empty 本身无阻挡，应成功删除
        self.assertEqual(by_id["d_empty"]["status"], "success")

        self.assertEqual(done["deleted_files"], 2)
        self.assertEqual(done["deleted_dirs"], 1)
        self.assertEqual(done["failed"], 1)
        self.assertEqual(done["skipped"], 2)

    def test_execute_unselected_child_file_blocks_parent_empty_dir(self):
        drive = FakeDrive(_build_nested_items())
        cfg = CleanRuleConfig.from_dict({**PRESETS["video_only"]["rules"], "delete_empty_dirs": True})
        scan_res = asyncio.run(
            CleanerManager.scan(drive, [TargetDir(id="root_media", name="影视", path="/影视")], cfg, scan_pause_ms=0)
        )
        # 用户取消勾选 f_png，只传入 f_nfo 与 f_jpg
        selected = [f for f in scan_res["matched_files"] if f["id"] != "f_png"]

        async def _run():
            evs = []
            async for ev in CleanerManager.execute_stream(
                drive,
                selected,
                empty_dirs=scan_res["empty_dirs"],
                delete_empty_dirs=True,
                concurrency=2,
                pause_ms=0,
            ):
                evs.append(ev)
            return evs

        events = asyncio.run(_run())
        by_id = {e["file_id"]: e for e in events if e["type"] == "progress"}
        self.assertEqual(by_id["d_art_deep"]["status"], "skipped")
        self.assertEqual(by_id["d_art"]["status"], "skipped")
        self.assertEqual(by_id["d_empty"]["status"], "success")

    def test_worker_pool_no_batch_barrier_and_stop_event(self):
        items = [FakeItem(id=f"f{i}", name=f"a{i}.txt", size=100, parent_id="0") for i in range(12)]
        drive = FakeDrive(items, delete_behavior={"f0": (0.25, True)})

        async def _run_pool():
            evs = []
            async for ev in CleanerManager.execute_stream(drive, items, concurrency=6, pause_ms=0):
                evs.append(ev)
            return evs

        events = asyncio.run(_run_pool())
        order = [e["file_id"] for e in events if e["type"] == "progress"]
        self.assertLess(order.index("f11"), order.index("f0"))

        # stop_event 立即跳过尚未执行的任务
        stop = asyncio.Event()
        stop.set()
        drive2 = FakeDrive(items)

        async def _run_stopped():
            evs = []
            async for ev in CleanerManager.execute_stream(drive2, items, concurrency=2, pause_ms=0, stop_event=stop):
                evs.append(ev)
            return evs

        stopped_events = asyncio.run(_run_stopped())
        done = next(e for e in stopped_events if e["type"] == "done")
        self.assertEqual(done["deleted_files"], 0)
        self.assertEqual(done["skipped"], 12)
        self.assertEqual(drive2.deleted_calls, [])


if __name__ == "__main__":
    unittest.main()
