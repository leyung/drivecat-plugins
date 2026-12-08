import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

PLUGIN_DIR = Path(__file__).resolve().parents[1] / "plugins" / "emby-refresh"
sys.path.insert(0, str(PLUGIN_DIR))

from emby_config import (  # noqa: E402
    DEFAULT_MEDIA_EXTENSIONS,
    default_config,
    is_media_file,
    load_config,
    match_library_by_path,
    normalize_cloud_path,
    normalize_emby_prefix,
    public_config,
    resolve_mapping,
    validate_config_payload,
    write_config,
)


def make_rule(**overrides):
    base = {
        "id": "r1",
        "name": "规则1",
        "enabled": True,
        "drive_id": 1,
        "drive_name": "我的115",
        "cloud_prefix": "/影视/剧集",
        "emby_prefix": "/mnt/115/剧集",
        "path_style": "auto",
        "refresh_mode": "inherit",
        "library_id": "",
        "library_name": "",
        "dir_depth": 0,
        "notify_target": "dir",
    }
    base.update(overrides)
    return base


class TestEmbyConfig(unittest.TestCase):
    def test_url_prefix_key_and_payload_validation(self):
        cfg = validate_config_payload(
            {
                "enabled": True,
                "server_url": "http://192.168.1.10:8096/",
                "api_key": "secret-123",
                "api_prefix": "emby/",
                "quiet_seconds": 10,
                "max_wait_seconds": 60,
                "mappings": [make_rule()],
            }
        )
        self.assertEqual(cfg["server_url"], "http://192.168.1.10:8096")
        self.assertEqual(cfg["api_prefix"], "/emby")
        self.assertEqual(cfg["api_key"], "secret-123")
        self.assertIn("strm", cfg["media_extensions"])

        # 无效输入全部拒绝
        invalid_payloads = [
            {"server_url": "ftp://192.168.1.10:8096"},
            {"server_url": "http://user:pass@192.168.1.10:8096"},
            {"server_url": "http://192.168.1.10:8096?x=1"},
            {"server_url": "http://192.168.1.10:99999"},
            {"server_url": "http://192.168.1.10:8096", "api_key": "bad\nkey"},
            {"server_url": "http://192.168.1.10:8096", "api_prefix": "/emby?x=1"},
            {"quiet_seconds": 60, "max_wait_seconds": 30},
            {"enabled": True, "server_url": "http://192.168.1.10:8096", "api_key": "k", "mappings": []},
            {"enabled": True, "server_url": "", "api_key": "k", "mappings": [make_rule()]},
            {"enabled": True, "server_url": "http://192.168.1.10:8096", "api_key": "", "mappings": [make_rule()]},
        ]
        for bad in invalid_payloads:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_config_payload(bad)

        # 未修改 api_key 时保留旧值，勾选 clear_api_key 时清空
        kept = validate_config_payload(
            {
                "enabled": False,
                "server_url": "http://192.168.1.10:8096",
                "api_key": "",
                "mappings": [],
            },
            previous=cfg,
        )
        self.assertEqual(kept["api_key"], "secret-123")
        self.assertNotIn("secret-123", json.dumps(public_config(kept)))
        self.assertTrue(public_config(kept)["api_key_set"])

        cleared = validate_config_payload(
            {
                "enabled": False,
                "server_url": "http://192.168.1.10:8096",
                "clear_api_key": True,
                "mappings": [],
            },
            previous=cfg,
        )
        self.assertEqual(cleared["api_key"], "")
        self.assertFalse(public_config(cleared)["api_key_set"])

    def test_atomic_write_permissions_and_rollback_safety(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = validate_config_payload(
                {
                    "enabled": True,
                    "server_url": "http://emby:8096",
                    "api_key": "top-secret",
                    "mappings": [make_rule()],
                }
            )
            write_config(tmp, cfg)
            cfg_file = Path(tmp) / "config.json"
            self.assertEqual(cfg_file.stat().st_mode & 0o777, 0o600)
            self.assertEqual(Path(tmp).stat().st_mode & 0o777, 0o700)
            self.assertEqual(load_config(tmp)["api_key"], "top-secret")

            with patch("emby_config.os.replace", side_effect=OSError("disk error")):
                with self.assertRaises(OSError):
                    write_config(tmp, {**cfg, "api_key": "new-secret"})
            self.assertEqual(load_config(tmp)["api_key"], "top-secret")
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["config.json"])

    def test_path_normalization_posix_windows_unc(self):
        self.assertEqual(normalize_cloud_path("影视/剧集/"), "/影视/剧集")
        self.assertEqual(normalize_cloud_path("/"), "/")
        with self.assertRaises(ValueError):
            normalize_cloud_path("/影视/../密码")

        self.assertEqual(normalize_emby_prefix("/mnt/115/剧集/"), "/mnt/115/剧集")
        self.assertEqual(normalize_emby_prefix("Z:\\115\\剧集\\"), "Z:\\115\\剧集")
        self.assertEqual(normalize_emby_prefix("Z:/"), "Z:\\")
        self.assertEqual(normalize_emby_prefix("\\\\nas\\media\\movies\\"), "\\\\nas\\media\\movies")
        with self.assertRaises(ValueError):
            normalize_emby_prefix("\\\\nas")
        with self.assertRaises(ValueError):
            normalize_emby_prefix("/mnt/115/../etc")

    def test_resolve_mapping_priority_segment_boundary_depth_and_file(self):
        cfg = default_config()
        cfg["default_refresh_mode"] = "path_updated"
        cfg["mappings"] = [
            make_rule(id="wild_root", drive_id=None, cloud_prefix="/影视", emby_prefix="/mnt/all/media"),
            make_rule(id="d1_parent", drive_id=1, cloud_prefix="/影视", emby_prefix="/mnt/115"),
            make_rule(id="d1_tv", drive_id=1, cloud_prefix="/影视/剧集", emby_prefix="/mnt/115/剧集", dir_depth=1),
            make_rule(
                id="d1_movie_win",
                drive_id=1,
                cloud_prefix="/影视/电影",
                emby_prefix="Z:\\115\\电影",
                notify_target="file",
                dir_depth=0,
                refresh_mode="path_with_fallback",
            ),
        ]

        # 精确命中最长前缀 + 深度折叠=1（季目录合并为剧集主目录）
        m1 = resolve_mapping(cfg, 1, "/影视/剧集/某剧/Season 1", "S01E01.mkv")
        self.assertEqual(m1["rule_id"], "d1_tv")
        self.assertEqual(m1["cloud_dir"], "/影视/剧集/某剧")
        self.assertEqual(m1["emby_path"], "/mnt/115/剧集/某剧")
        self.assertEqual(m1["refresh_mode"], "path_updated")

        # 网盘1的 /影视 优先于通配规则；段边界保护 /影视备份 不命中 /影视
        m2 = resolve_mapping(cfg, 1, "/影视/纪录片/自然", "ep1.mp4")
        self.assertEqual(m2["rule_id"], "d1_parent")
        self.assertEqual(m2["emby_path"], "/mnt/115/纪录片/自然")
        self.assertIsNone(resolve_mapping(cfg, 1, "/影视备份/剧集/a", "a.mkv"))

        # 网盘2命中通配规则
        m3 = resolve_mapping(cfg, 2, "/影视/剧集/a", "a.mkv")
        self.assertEqual(m3["rule_id"], "wild_root")
        self.assertEqual(m3["emby_path"], "/mnt/all/media/剧集/a")

        # Windows 路径 + notify_target=file（dir_depth=0 时拼接文件名）
        m4 = resolve_mapping(cfg, 1, "/影视/电影/流浪地球", "流浪地球.mkv")
        self.assertEqual(m4["rule_id"], "d1_movie_win")
        self.assertEqual(m4["emby_path"], "Z:\\115\\电影\\流浪地球\\流浪地球.mkv")
        self.assertEqual(m4["refresh_mode"], "path_with_fallback")

    def test_media_filter_and_virtual_folder_matching(self):
        cfg = default_config()
        self.assertEqual(cfg["media_extensions"], DEFAULT_MEDIA_EXTENSIONS)
        for name in ("a.mkv", "b.MP4", "c.strm", "d.ass", "sub.SRT"):
            self.assertTrue(is_media_file(name, cfg))
        for name in ("poster.jpg", "movie.nfo", "README", ".DS_Store", "sample."):
            self.assertFalse(is_media_file(name, cfg))

        cfg_off = {**cfg, "media_filter_enabled": False}
        self.assertTrue(is_media_file("movie.nfo", cfg_off))

        libs = [
            {"id": "1", "name": "综合媒体", "locations": ["/mnt/115"]},
            {"id": "2", "name": "剧集库", "locations": ["/mnt/115/剧集"]},
            {"id": "3", "name": "电影库", "locations": ["Z:\\115\\电影"]},
        ]
        # 选最具体的 /mnt/115/剧集 而不是 /mnt/115；段边界避免 /mnt/115/剧集备份 误命中剧集库
        self.assertEqual(match_library_by_path(libs, "/mnt/115/剧集/某剧/S01")["id"], "2")
        self.assertEqual(match_library_by_path(libs, "/mnt/115/剧集备份/某剧")["id"], "1")
        # Windows 大小写不敏感匹配
        self.assertEqual(match_library_by_path(libs, "z:\\115\\电影\\某片\\movie.mkv")["id"], "3")
        self.assertIsNone(match_library_by_path(libs, "/other/path"))


if __name__ == "__main__":
    unittest.main()
