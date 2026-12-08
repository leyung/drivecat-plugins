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

from devrt.stubs import (  # noqa: E402
    BalanceRule,
    BalanceRuleMember,
    FileInfo,
    MockDb,
    QuotaUsage,
    SyncRule,
    TransferTask,
    UploadTarget,
    UploadTask,
    WatchRule,
)
from reupload_manager import ReuploadManager  # noqa: E402
from reupload_repo import HostModels, ReuploadRepository  # noqa: E402
from reupload_state import ReuploadState  # noqa: E402


MODELS = HostModels(
    UploadTask=UploadTask,
    WatchRule=WatchRule,
    UploadTarget=UploadTarget,
    TransferTask=TransferTask,
    SyncRule=SyncRule,
    BalanceRule=BalanceRule,
    BalanceRuleMember=BalanceRuleMember,
    QuotaUsage=QuotaUsage,
)


class FakeDrive:
    def __init__(self, files=None, quota_fail=False, upload_fail=False, upload_return_none=False, download_fail=False):
        self.files = list(files or [])
        self.quota_fail = quota_fail
        self.upload_fail = upload_fail
        self.upload_return_none = upload_return_none
        self.download_fail = download_fail
        self.resolved_paths = []
        self.uploaded = []
        self.downloaded = []

    async def get_quota(self):
        if self.quota_fail:
            raise RuntimeError("quota api down")
        return {"used": 100, "total": 1000}

    async def list_files(self, parent_id="0"):
        return [f for f in self.files if f.parent_id == parent_id]

    async def resolve_path(self, remote_path):
        self.resolved_paths.append(str(remote_path))
        return "dir_resolved"

    async def upload_file(self, local_path, remote_parent_id="0", progress_callback=None):
        p = Path(local_path)
        size = p.stat().st_size if p.is_file() else 0
        if progress_callback:
            progress_callback(max(1, size // 2), size)
            progress_callback(size, size)
        if self.upload_fail:
            raise RuntimeError("upload network timeout")
        if self.upload_return_none:
            return None
        info = FileInfo(id=f"up_{len(self.uploaded) + 1}", name=p.name, size=size, is_dir=False, parent_id=remote_parent_id)
        self.uploaded.append((str(local_path), remote_parent_id, p.name, size))
        self.files.append(info)
        return info

    async def download_file(self, file_id, local_path):
        self.downloaded.append((file_id, str(local_path)))
        if self.download_fail:
            return False
        f = next((x for x in self.files if x.id == file_id and not x.is_dir), None)
        if f is None:
            return False
        dst = Path(local_path)
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(b"remote-video-payload")
        return True


def make_drives():
    return [
        {"id": 1, "name": "GDrive A", "drive_type": "google", "is_active": True},
        {"id": 2, "name": "GDrive B", "drive_type": "google", "is_active": True},
        {"id": 3, "name": "停用盘", "drive_type": "google", "is_active": False},
        {"id": 4, "name": "我的 115", "drive_type": "115", "is_active": True},
    ]


class TestReuploadManager(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.watch_dir = self.root / "watch"
        self.archive_dir = self.root / "archive"
        self.outside_dir = self.root / "outside"
        self.plugin_dir = self.root / "plugin_data"
        self.watch_dir.mkdir(parents=True)
        self.archive_dir.mkdir(parents=True)
        self.outside_dir.mkdir(parents=True)
        self.state = ReuploadState(self.plugin_dir)

    def make_env(self, store, drives_map):
        repo = ReuploadRepository(
            db_getter=lambda: MockDb(store, can_read=True, can_write=True),
            drives_lister=make_drives,
            models=MODELS,
        )

        async def get_drive(did):
            if did not in drives_map:
                raise RuntimeError(f"drive {did} not configured")
            return drives_map[did]

        mgr = ReuploadManager(
            repo=repo,
            state=self.state,
            drive_getter=get_drive,
            work_dir=self.plugin_dir,
        )
        return repo, mgr

    async def test_preflight_is_readonly_and_catches_issues(self):
        local_ok = self.watch_dir / "ok.mkv"
        local_ok.write_bytes(b"123456")

        now = datetime.now(timezone.utc)
        t_ok = UploadTask(
            id=1, watch_rule_id=1, drive_config_id=1, upload_target_id=1,
            local_path=str(local_ok), remote_path="/up/ok.mkv",
            status="quota_pending", file_size=999, created_at=now,
        )
        t_missing = UploadTask(
            id=2, watch_rule_id=2, drive_config_id=1, upload_target_id=2,
            local_path=str(self.watch_dir / "gone.mkv"), remote_path="/up/gone.mkv",
            status="quota_pending", file_size=100, created_at=now,
        )
        t_move_no_arch = UploadTask(
            id=3, watch_rule_id=3, drive_config_id=1, upload_target_id=3,
            local_path=str(local_ok), remote_path="/up/ok2.mkv",
            status="quota_pending", file_size=6, created_at=now,
        )
        tr_missing_src = TransferTask(
            id=4, source_drive_id=4, target_drive_id=1,
            source_path="/动漫/missing.mkv", target_path="/up/missing.mkv",
            filename="missing.mkv", status="deferred", file_size=100, created_at=now,
        )
        tr_inactive_dst = TransferTask(
            id=5, source_drive_id=4, target_drive_id=3,
            source_path="/动漫/exists.mkv", target_path="/up/exists.mkv",
            filename="exists.mkv", status="deferred", file_size=100, created_at=now,
        )
        store = {
            WatchRule: [
                WatchRule(id=1, name="r1", local_path=str(self.watch_dir), is_enabled=True, post_action="keep"),
                WatchRule(id=2, name="r2", local_path=str(self.watch_dir), is_enabled=True, post_action="delete"),
                WatchRule(id=3, name="r3", local_path=str(self.watch_dir), is_enabled=True, post_action="move", archive_path=""),
            ],
            UploadTarget: [
                UploadTarget(id=1, watch_rule_id=1, drive_config_id=1, remote_path="/up", is_enabled=True),
                UploadTarget(id=2, watch_rule_id=2, drive_config_id=1, remote_path="/up", is_enabled=True),
                UploadTarget(id=3, watch_rule_id=3, drive_config_id=1, remote_path="/up", is_enabled=True),
            ],
            UploadTask: [t_ok, t_missing, t_move_no_arch],
            TransferTask: [tr_missing_src, tr_inactive_dst],
        }
        d1 = FakeDrive()
        d4 = FakeDrive(files=[
            FileInfo(id="d_anime", name="动漫", is_dir=True, parent_id="0"),
            FileInfo(id="f_ex", name="exists.mkv", size=100, is_dir=False, parent_id="d_anime"),
        ])
        _, mgr = self.make_env(store, {1: d1, 4: d4})

        res = await mgr.preflight(
            [
                {"kind": "upload", "id": 1},
                {"kind": "upload", "id": 2},
                {"kind": "upload", "id": 3},
                {"kind": "transfer", "id": 4},
                {"kind": "transfer", "id": 5},
            ],
            mode="direct",
        )
        by_key = {it["key"]: it for it in res["items"]}
        self.assertEqual(by_key["upload:1"]["status"], "warning")  # size mismatch
        self.assertEqual(by_key["upload:2"]["status"], "unready")  # missing local file
        self.assertEqual(by_key["upload:3"]["status"], "warning")  # move without archive_path
        self.assertEqual(by_key["transfer:4"]["status"], "unready")  # missing remote source
        self.assertEqual(by_key["transfer:5"]["status"], "unready")  # inactive target drive
        # 验证绝对没有调用 resolve_path 且数据库状态未修改
        self.assertEqual(d1.resolved_paths, [])
        self.assertEqual(t_ok.status, "quota_pending")

    async def test_direct_upload_post_action_delete_and_multitarget_guard(self):
        sub = self.watch_dir / "sub"
        sub.mkdir()
        media = sub / "ep01.mkv"
        media.write_bytes(b"video-bytes")
        outside_file = self.outside_dir / "leak.mkv"
        outside_file.write_bytes(b"do-not-delete")

        now = datetime.now(timezone.utc)
        t1 = UploadTask(
            id=1, watch_rule_id=1, drive_config_id=1, upload_target_id=1,
            local_path=str(media), remote_path="/d1/sub/ep01.mkv",
            status="quota_pending", file_size=len(b"video-bytes"), created_at=now,
        )
        t2 = UploadTask(
            id=2, watch_rule_id=1, drive_config_id=2, upload_target_id=2,
            local_path=str(media), remote_path="/d2/sub/ep01.mkv",
            status="quota_pending", file_size=len(b"video-bytes"), created_at=now,
        )
        t_outside = UploadTask(
            id=3, watch_rule_id=1, drive_config_id=1, upload_target_id=1,
            local_path=str(outside_file), remote_path="/d1/leak.mkv",
            status="quota_pending", file_size=len(b"do-not-delete"), created_at=now,
        )
        store = {
            WatchRule: [WatchRule(id=1, name="del-rule", local_path=str(self.watch_dir), is_enabled=True, post_action="delete")],
            UploadTarget: [
                UploadTarget(id=1, watch_rule_id=1, drive_config_id=1, remote_path="/d1", is_enabled=True),
                UploadTarget(id=2, watch_rule_id=1, drive_config_id=2, remote_path="/d2", is_enabled=True),
            ],
            UploadTask: [t1, t2, t_outside],
            TransferTask: [],
        }
        d1, d2 = FakeDrive(), FakeDrive()
        _, mgr = self.make_env(store, {1: d1, 2: d2})

        # 仅执行 t1：因 t2 仍为 quota_pending，本地文件必须保留
        events1 = [ev async for ev in mgr.execute_stream([{"kind": "upload", "id": 1}], mode="direct")]
        done1 = events1[-1]
        self.assertEqual(done1["success"], 1)
        self.assertEqual(done1["post_action_deleted"], 0)
        self.assertTrue(media.exists())
        self.assertEqual(t1.status, "success")
        self.assertTrue(any(ev["type"] == "task_progress" for ev in events1))

        # 执行 t2：两个目标都完成，此时应自动删除本地文件
        events2 = [ev async for ev in mgr.execute_stream([{"kind": "upload", "id": 2}], mode="direct")]
        done2 = events2[-1]
        self.assertEqual(done2["success"], 1)
        self.assertEqual(done2["post_action_deleted"], 1)
        self.assertFalse(media.exists())

        # 超出 watch_rule.local_path 范围的文件上传可成功，但绝不会被删
        events3 = [ev async for ev in mgr.execute_stream([{"kind": "upload", "id": 3}], mode="direct")]
        self.assertEqual(events3[-1]["success"], 1)
        self.assertEqual(events3[-1]["post_action_deleted"], 0)
        self.assertTrue(outside_file.exists())

    async def test_direct_upload_post_action_move_and_collision(self):
        sub = self.watch_dir / "剧集"
        sub.mkdir()
        src = sub / "s01e01.mkv"
        src.write_bytes(b"new-ep")
        # 归档目录预先存在同名文件以测试冲突防覆盖
        conflict_dir = self.archive_dir / "剧集"
        conflict_dir.mkdir(parents=True)
        (conflict_dir / "s01e01.mkv").write_bytes(b"existing-old")

        now = datetime.now(timezone.utc)
        t_move = UploadTask(
            id=1, watch_rule_id=1, drive_config_id=1, upload_target_id=1,
            local_path=str(src), remote_path="/up/剧集/s01e01.mkv",
            status="quota_pending", file_size=len(b"new-ep"), created_at=now,
        )
        store = {
            WatchRule: [WatchRule(id=1, name="move-rule", local_path=str(self.watch_dir),
                                  is_enabled=True, post_action="move", archive_path=str(self.archive_dir))],
            UploadTarget: [UploadTarget(id=1, watch_rule_id=1, drive_config_id=1, remote_path="/up", is_enabled=True)],
            UploadTask: [t_move],
            TransferTask: [],
        }
        d1 = FakeDrive()
        _, mgr = self.make_env(store, {1: d1})

        events = [ev async for ev in mgr.execute_stream([{"kind": "upload", "id": 1}], mode="direct")]
        self.assertEqual(events[-1]["post_action_moved"], 1)
        self.assertFalse(src.exists())
        self.assertEqual((conflict_dir / "s01e01.mkv").read_bytes(), b"existing-old")
        self.assertEqual((conflict_dir / "s01e01_1.mkv").read_bytes(), b"new-ep")

    async def test_direct_transfer_and_temp_cleanup_on_success_and_failure(self):
        now = datetime.now(timezone.utc)
        tr_ok = TransferTask(
            id=10, source_drive_id=4, target_drive_id=1,
            source_path="/动漫/ep01.mkv", target_path="/同步/动漫/ep01.mkv",
            source_file_id="f1", filename="ep01.mkv", status="deferred",
            file_size=20, bytes_transferred=0, quota_reserved=True, created_at=now,
        )
        tr_fail = TransferTask(
            id=11, source_drive_id=4, target_drive_id=2,
            source_path="/动漫/ep01.mkv", target_path="/同步/动漫/ep01.mkv",
            source_file_id="f1", filename="ep01.mkv", status="quota_pending",
            file_size=20, bytes_transferred=0, quota_reserved=True, created_at=now,
        )
        store = {
            WatchRule: [], UploadTarget: [], SyncRule: [], UploadTask: [],
            TransferTask: [tr_ok, tr_fail],
        }
        d1 = FakeDrive()
        d2 = FakeDrive(upload_fail=True)
        d4 = FakeDrive(files=[
            FileInfo(id="d_a", name="动漫", is_dir=True, parent_id="0"),
            FileInfo(id="f1", name="ep01.mkv", size=20, is_dir=False, parent_id="d_a"),
        ])
        _, mgr = self.make_env(store, {1: d1, 2: d2, 4: d4})

        events = [
            ev async for ev in mgr.execute_stream(
                [{"kind": "transfer", "id": 10}, {"kind": "transfer", "id": 11}],
                mode="direct",
                concurrency=1,
                pause_ms=0,
            )
        ]
        done = events[-1]
        self.assertEqual(done["success"], 1)
        self.assertEqual(done["failed"], 1)
        self.assertEqual(tr_ok.status, "success")
        self.assertEqual(tr_ok.bytes_transferred, 20)
        self.assertEqual(d1.uploaded[0][2], "ep01.mkv")

        # 失败任务恢复为原状态
        self.assertEqual(tr_fail.status, "quota_pending")
        self.assertIn("timeout", tr_fail.error_message)

        # 成功和失败的临时目录均已清理干净
        tmp_dir = self.plugin_dir / "tmp"
        leftover = list(tmp_dir.iterdir()) if tmp_dir.exists() else []
        self.assertEqual(leftover, [])

    async def test_crash_recovery_reset_pending_and_dedup(self):
        now = datetime.now(timezone.utc)
        t_running = UploadTask(
            id=1, watch_rule_id=1, drive_config_id=1, upload_target_id=1,
            local_path="/watch/interrupted.mkv", remote_path="/up/interrupted.mkv",
            status="running", file_size=100, retry_count=2, created_at=now,
        )
        t_reset = UploadTask(
            id=2, watch_rule_id=1, drive_config_id=1, upload_target_id=1,
            local_path="/watch/reset.mkv", remote_path="/up/reset.mkv",
            status="quota_pending", file_size=100, error_message="quota", quota_reserved=True, created_at=now,
        )
        store = {
            WatchRule: [], UploadTarget: [], UploadTask: [t_running, t_reset], TransferTask: [],
        }
        _, mgr = self.make_env(store, {1: FakeDrive()})

        self.state.record_inflight("upload", 1, "deferred")
        recovered = mgr.recover_inflight_tasks()
        self.assertEqual(recovered, 1)
        self.assertEqual(t_running.status, "deferred")
        self.assertEqual(t_running.retry_count, 2)  # 崩溃恢复不增加 retry_count
        self.assertEqual(self.state.list_inflight(), [])

        # reset_pending 模式
        events = [ev async for ev in mgr.execute_stream([{"kind": "upload", "id": 2}], mode="reset_pending")]
        self.assertEqual(events[-1]["success"], 1)
        self.assertEqual(t_reset.status, "pending")
        self.assertIsNone(t_reset.error_message)
        self.assertFalse(t_reset.quota_reserved)

        # 进行中任务防重复锁测试
        mgr._active_task_keys.add("upload:2")
        events_dup = [ev async for ev in mgr.execute_stream([{"kind": "upload", "id": 2}], mode="reset_pending")]
        self.assertEqual(events_dup[-1]["skipped"], 1)
        mgr._active_task_keys.discard("upload:2")

    async def test_upload_failure_restores_status_and_stop_event_cancels_remaining(self):
        f1 = self.watch_dir / "fail.mkv"
        f2 = self.watch_dir / "stop.mkv"
        f1.write_bytes(b"fail-data")
        f2.write_bytes(b"stop-data")
        now = datetime.now(timezone.utc)
        t_none = UploadTask(
            id=1, watch_rule_id=1, drive_config_id=1, upload_target_id=1,
            local_path=str(f1), remote_path="/up/fail.mkv",
            status="quota_pending", file_size=9, retry_count=0, created_at=now,
        )
        t_stop = UploadTask(
            id=2, watch_rule_id=1, drive_config_id=2, upload_target_id=2,
            local_path=str(f2), remote_path="/up/stop.mkv",
            status="deferred", file_size=9, retry_count=0, created_at=now,
        )
        store = {
            WatchRule: [WatchRule(id=1, name="r", local_path=str(self.watch_dir), is_enabled=True, post_action="delete")],
            UploadTarget: [
                UploadTarget(id=1, watch_rule_id=1, drive_config_id=1, remote_path="/up", is_enabled=True),
                UploadTarget(id=2, watch_rule_id=1, drive_config_id=2, remote_path="/up", is_enabled=True),
            ],
            UploadTask: [t_none, t_stop],
            TransferTask: [],
        }
        d1 = FakeDrive(upload_return_none=True)
        d2 = FakeDrive()
        _, mgr = self.make_env(store, {1: d1, 2: d2})

        stop_ev = asyncio.Event()
        collected = []
        async for ev in mgr.execute_stream(
            [{"kind": "upload", "id": 1}, {"kind": "upload", "id": 2}],
            mode="direct",
            concurrency=1,
            pause_ms=200,
            stop_event=stop_ev,
        ):
            collected.append(ev)
            if ev.get("type") == "task_done" and ev.get("id") == 1:
                stop_ev.set()

        self.assertEqual(t_none.status, "quota_pending")
        self.assertEqual(t_none.retry_count, 1)
        self.assertIn("空", t_none.error_message)
        # 第二条任务因在任务间隔期收到 stop_ev 应保持原状态不被执行
        self.assertEqual(t_stop.status, "deferred")
        self.assertEqual(collected[-1]["cancelled"], True)

    async def test_inplace_modification_during_upload_blocks_post_action_delete(self):
        target_file = self.watch_dir / "mutated.mkv"
        target_file.write_bytes(b"original-content")
        now = datetime.now(timezone.utc)
        t_mut = UploadTask(
            id=1, watch_rule_id=1, drive_config_id=1, upload_target_id=1,
            local_path=str(target_file), remote_path="/up/mutated.mkv",
            status="quota_pending", file_size=len(b"original-content"), created_at=now,
        )
        store = {
            WatchRule: [WatchRule(id=1, name="del", local_path=str(self.watch_dir), is_enabled=True, post_action="delete")],
            UploadTarget: [UploadTarget(id=1, watch_rule_id=1, drive_config_id=1, remote_path="/up", is_enabled=True)],
            UploadTask: [t_mut],
            TransferTask: [],
        }

        class MutatingDrive(FakeDrive):
            async def upload_file(self, local_path, remote_parent_id="0", progress_callback=None):
                res = await super().upload_file(local_path, remote_parent_id, progress_callback)
                Path(local_path).write_bytes(b"replaced-new-content-longer")
                return res

        _, mgr = self.make_env(store, {1: MutatingDrive()})
        events = [ev async for ev in mgr.execute_stream([{"kind": "upload", "id": 1}], mode="direct")]
        done = events[-1]
        self.assertEqual(done["success"], 1)
        self.assertEqual(done["post_action_deleted"], 0)
        self.assertTrue(target_file.exists())
        task_done = next(ev for ev in events if ev.get("type") == "task_done")
        self.assertEqual(task_done["post_action"]["status"], "blocked")


if __name__ == "__main__":
    unittest.main()
