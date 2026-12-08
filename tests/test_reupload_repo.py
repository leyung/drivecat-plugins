import sys
from datetime import date, datetime, timezone
from pathlib import Path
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
    MockDb,
    QuotaUsage,
    SyncRule,
    TransferTask,
    UploadTarget,
    UploadTask,
    WatchRule,
)
from reupload_repo import HostModels, ReuploadRepository, split_remote_target  # noqa: E402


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


def make_drives():
    return [
        {"id": 1, "name": "GDrive A", "drive_type": "google", "is_active": True},
        {"id": 2, "name": "GDrive B", "drive_type": "google", "is_active": True},
        {"id": 3, "name": "GDrive C (停用)", "drive_type": "google", "is_active": False},
        {"id": 4, "name": "我的 115", "drive_type": "115", "is_active": True},
    ]


class TestReuploadRepo(unittest.TestCase):
    def test_split_remote_target_edge_cases(self):
        self.assertEqual(split_remote_target("/", "ep01.mkv"), ("/", "ep01.mkv"))
        self.assertEqual(split_remote_target("", "ep01.mkv"), ("/", "ep01.mkv"))
        self.assertEqual(split_remote_target("/影视/", "ep01.mkv"), ("/影视", "ep01.mkv"))
        self.assertEqual(
            split_remote_target("/影视", "ep01.mkv", target_base_dir="/影视"),
            ("/影视", "ep01.mkv"),
        )
        self.assertEqual(
            split_remote_target("/影视/剧集/ep01.mkv", "ep01.mkv", target_base_dir="/影视"),
            ("/影视/剧集", "ep01.mkv"),
        )
        self.assertEqual(
            split_remote_target("\\影视\\剧集\\ep01.mkv", "ep01.mkv"),
            ("/影视/剧集", "ep01.mkv"),
        )

    def test_cursor_pagination_over_500_rows(self):
        now = datetime.now(timezone.utc)
        uploads = [
            UploadTask(
                id=i,
                watch_rule_id=1,
                drive_config_id=1,
                upload_target_id=1,
                local_path=f"/watch/f{i}.mkv",
                remote_path=f"/remote/f{i}.mkv",
                status="quota_pending" if i % 2 == 0 else "deferred",
                file_size=1024,
                file_mtime=1700000000,
                quota_reserved=False,
                retry_count=0,
                origin_type="watcher",
                created_at=now,
            )
            for i in range(1, 581)
        ]
        uploads.append(
            UploadTask(
                id=999,
                watch_rule_id=1,
                drive_config_id=1,
                upload_target_id=1,
                local_path="/watch/done.mkv",
                remote_path="/remote/done.mkv",
                status="success",
                file_size=9999,
                created_at=now,
            )
        )
        transfers = [
            TransferTask(
                id=i,
                source_drive_id=4,
                target_drive_id=2,
                source_path=f"/src/t{i}.mkv",
                target_path=f"/dst/t{i}.mkv",
                filename=f"t{i}.mkv",
                status="deferred",
                file_size=2048,
                bytes_transferred=0,
                quota_reserved=False,
                created_at=now,
            )
            for i in range(1, 41)
        ]

        store = {
            WatchRule: [WatchRule(id=1, name="规则1", local_path="/watch", is_enabled=True, post_action="keep")],
            UploadTarget: [UploadTarget(id=1, watch_rule_id=1, drive_config_id=1, remote_path="/remote", is_enabled=True)],
            UploadTask: uploads,
            TransferTask: transfers,
        }
        repo = ReuploadRepository(
            db_getter=lambda: MockDb(store, can_read=True, can_write=True),
            drives_lister=make_drives,
            models=MODELS,
        )

        res = repo.list_deferred_tasks(limit=50, offset=0)
        self.assertEqual(res["total"], 620)
        self.assertEqual(len(res["items"]), 50)
        self.assertEqual(res["summary"]["upload_count"], 580)
        self.assertEqual(res["summary"]["transfer_count"], 40)
        self.assertEqual(res["summary"]["total_bytes"], 580 * 1024 + 40 * 2048)

        page_tail = repo.list_deferred_tasks(limit=100, offset=600)
        self.assertEqual(len(page_tail["items"]), 20)

    def test_filters_and_balance_rule_strategies(self):
        now = datetime.now(timezone.utc)
        today = date.today()
        store = {
            WatchRule: [WatchRule(id=1, name="动漫目录", local_path="/watch", is_enabled=True, post_action="delete")],
            UploadTarget: [
                UploadTarget(id=1, watch_rule_id=1, target_type="balance_group", balance_rule_id=1, remote_path="/up", is_enabled=True),
            ],
            BalanceRule: [
                BalanceRule(id=1, name="配额优先组", strategy="quota_first", is_enabled=True),
                BalanceRule(id=2, name="权重轮询组", strategy="weighted", is_enabled=True),
                BalanceRule(id=3, name="停用均衡组", strategy="round_robin", is_enabled=False),
            ],
            BalanceRuleMember: [
                BalanceRuleMember(id=1, balance_rule_id=1, drive_config_id=1, weight=1.0, is_enabled=True),
                BalanceRuleMember(id=2, balance_rule_id=1, drive_config_id=2, weight=1.0, is_enabled=True),
                BalanceRuleMember(id=3, balance_rule_id=2, drive_config_id=1, weight=3.0, is_enabled=True),
                BalanceRuleMember(id=4, balance_rule_id=2, drive_config_id=2, weight=1.0, is_enabled=True),
            ],
            QuotaUsage: [
                QuotaUsage(id=1, drive_config_id=1, usage_date=today, bytes_used=500_000_000, upload_count=5, failed_count=0),
                QuotaUsage(id=2, drive_config_id=2, usage_date=today, bytes_used=100_000_000, upload_count=1, failed_count=0),
            ],
            SyncRule: [
                SyncRule(id=1, name="影视同步", source_drive_id=4, target_type="balance_group", balance_rule_id=2, source_path="/", target_path="/sync", is_enabled=True),
            ],
            UploadTask: [
                UploadTask(id=10, watch_rule_id=1, drive_config_id=None, upload_target_id=1,
                           local_path="/watch/a.mkv", remote_path="/up/a.mkv", status="quota_pending",
                           file_size=100, created_at=now),
            ],
            TransferTask: [
                TransferTask(id=20, source_drive_id=4, target_drive_id=None, sync_rule_id=1, balance_rule_id=2,
                             source_path="/src/b.mkv", target_path="/sync/b.mkv", filename="b.mkv",
                             status="deferred", file_size=200, created_at=now),
                TransferTask(id=21, source_drive_id=4, target_drive_id=None, balance_rule_id=3,
                             source_path="/src/c.mkv", target_path="/sync/c.mkv", filename="c.mkv",
                             status="deferred", file_size=300, created_at=now),
            ],
        }
        repo = ReuploadRepository(
            db_getter=lambda: MockDb(store, can_read=True, can_write=True),
            drives_lister=make_drives,
            models=MODELS,
        )

        all_res = repo.list_deferred_tasks()
        by_key = {it["key"]: it for it in all_res["items"]}
        # quota_first 应优先选当日用量更小的 Drive 2
        self.assertEqual(by_key["upload:10"]["target_drive_id"], 2)
        self.assertEqual(by_key["upload:10"]["target_drive_resolved_via"], "balance_group")
        # weighted 应优先选权重更高的 Drive 1
        self.assertEqual(by_key["transfer:20"]["target_drive_id"], 1)
        # 停用均衡组应报未解析错误
        self.assertIsNone(by_key["transfer:21"]["target_drive_id"])
        self.assertIn("已禁用", by_key["transfer:21"]["target_resolve_error"])

        # 按类型/状态/关键词/网盘筛选
        up_only = repo.list_deferred_tasks(kinds=["upload"])
        self.assertEqual([i["key"] for i in up_only["items"]], ["upload:10"])

        def_only = repo.list_deferred_tasks(statuses=["deferred"], drive_ids=[1])
        self.assertEqual([i["key"] for i in def_only["items"]], ["transfer:20"])

        kw_only = repo.list_deferred_tasks(search="a.mkv")
        self.assertEqual([i["key"] for i in kw_only["items"]], ["upload:10"])

    def test_optimistic_guards_and_multi_target_post_action_safety(self):
        now = datetime.now(timezone.utc)
        t1 = UploadTask(
            id=1, watch_rule_id=1, drive_config_id=1, upload_target_id=1,
            local_path="/watch/movie.mkv", remote_path="/d1/movie.mkv",
            status="quota_pending", file_size=500, retry_count=1, created_at=now,
        )
        t2 = UploadTask(
            id=2, watch_rule_id=1, drive_config_id=2, upload_target_id=2,
            local_path="/watch/movie.mkv", remote_path="/d2/movie.mkv",
            status="quota_pending", file_size=500, retry_count=0, created_at=now,
        )
        tr = TransferTask(
            id=11, source_drive_id=4, target_drive_id=None,
            source_path="/a.mkv", target_path="/dst/a.mkv", filename="a.mkv",
            status="deferred", file_size=800, bytes_transferred=100, quota_reserved=True, created_at=now,
        )
        store = {
            WatchRule: [WatchRule(id=1, name="多目标规则", local_path="/watch", is_enabled=True, post_action="delete")],
            UploadTarget: [
                UploadTarget(id=1, watch_rule_id=1, drive_config_id=1, remote_path="/d1", is_enabled=True),
                UploadTarget(id=2, watch_rule_id=1, drive_config_id=2, remote_path="/d2", is_enabled=True),
            ],
            UploadTask: [t1, t2],
            TransferTask: [tr],
        }
        repo = ReuploadRepository(
            db_getter=lambda: MockDb(store, can_read=True, can_write=True),
            drives_lister=make_drives,
            models=MODELS,
        )

        # 认领 t1 -> 成功
        ok, _, orig = repo.claim_for_direct_run("upload", 1)
        self.assertTrue(ok)
        self.assertEqual(orig, "quota_pending")
        self.assertEqual(t1.status, "running")

        # 重复认领处于 running 的 t1 -> 被拒绝
        ok2, msg2, _ = repo.claim_for_direct_run("upload", 1)
        self.assertFalse(ok2)
        self.assertIn("running", msg2)

        # 模拟失败回滚
        repo.restore_after_failure("upload", 1, "quota_pending", "quota exceeded")
        self.assertEqual(t1.status, "quota_pending")
        self.assertEqual(t1.retry_count, 2)
        self.assertEqual(t1.error_message, "quota exceeded")

        # 再次认领并标记成功 -> 由于 target 2 仍未完成，不允许执行 post_action
        repo.claim_for_direct_run("upload", 1)
        repo.mark_direct_success("upload", 1, 1, 500)
        self.assertEqual(t1.status, "success")
        can_del, reason = repo.can_apply_upload_post_action(1, "/watch/movie.mkv", 1)
        self.assertFalse(can_del)
        self.assertIn("未完成", reason)

        # target 2 也完成后，允许执行 post_action
        repo.claim_for_direct_run("upload", 2)
        repo.mark_direct_success("upload", 2, 2, 500)
        can_del2, _ = repo.can_apply_upload_post_action(1, "/watch/movie.mkv", 2)
        self.assertTrue(can_del2)

        # 重置 transfer 为 pending
        ok_reset, _ = repo.reset_to_pending("transfer", 11)
        self.assertTrue(ok_reset)
        self.assertEqual(tr.status, "pending")
        self.assertEqual(tr.bytes_transferred, 0)
        self.assertFalse(tr.quota_reserved)
        self.assertIsNone(tr.error_message)


if __name__ == "__main__":
    unittest.main()
