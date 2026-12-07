"""规则引擎单元测试（cleaner_engine.py）。"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugins" / "file-cleaner"))

from cleaner_engine import (  # noqa: E402
    CleanRuleConfig,
    PRESETS,
    evaluate_file,
    extract_extension,
    format_size,
)


class TestCleanerEngine(unittest.TestCase):
    def test_extract_extension_edge_cases(self):
        self.assertEqual(extract_extension("Movie.2024.MKV"), "mkv")
        self.assertEqual(extract_extension("  ep01.mp4  "), "mp4")
        self.assertEqual(extract_extension(".DS_Store"), "")
        self.assertEqual(extract_extension("README"), "")
        self.assertEqual(extract_extension("broken."), "")
        self.assertEqual(extract_extension(".hidden.ass"), "ass")

    def test_format_size(self):
        self.assertEqual(format_size(0), "0 B")
        self.assertEqual(format_size(512), "512 B")
        self.assertEqual(format_size(1024), "1 KB")
        self.assertEqual(format_size(50 * 1024 * 1024), "50 MB")

    def test_default_video_only_preset(self):
        cfg = CleanRuleConfig.from_dict(PRESETS["video_only"]["rules"])

        self.assertFalse(evaluate_file("Movie.2024.MKV", 2_000_000_000, "Movie.2024.MKV", cfg).should_delete)
        self.assertFalse(evaluate_file("clip.mp4", 1_000_000, "sub/clip.mp4", cfg).should_delete)

        for junk in ("poster.jpg", "movie.nfo", "README.txt", "sub.srt", ".DS_Store", "README"):
            dec = evaluate_file(junk, 1024, junk, cfg)
            self.assertTrue(dec.should_delete, f"Expected delete for {junk}")

    def test_video_and_subtitles_exempt_ignores_min_size(self):
        rules = dict(PRESETS["video_and_subtitles"]["rules"])
        rules["min_keep_size_bytes"] = 50 * 1024 * 1024
        cfg = CleanRuleConfig.from_dict(rules)

        # 正常大视频保留
        self.assertFalse(evaluate_file("ep01.mkv", 800 * 1024 * 1024, "ep01.mkv", cfg).should_delete)
        # 50MB 以下广告视频被删除
        small_vid = evaluate_file("ad_sample.mp4", 2 * 1024 * 1024, "ad_sample.mp4", cfg)
        self.assertTrue(small_vid.should_delete)
        self.assertIn("小于保留阈值", small_vid.reason)
        # 极小字幕文件因豁免规则不受 50MB 限制，必须保留
        sub = evaluate_file("ep01.sc.ass", 85 * 1024, "ep01.sc.ass", cfg)
        self.assertFalse(sub.should_delete)
        self.assertIn("豁免", sub.reason)

    def test_max_keep_size(self):
        cfg = CleanRuleConfig(
            mode="keep_only",
            keep_extensions=["mp4"],
            max_keep_size_bytes=100 * 1024 * 1024,
        )
        self.assertFalse(evaluate_file("ok.mp4", 50 * 1024 * 1024, "ok.mp4", cfg).should_delete)
        self.assertTrue(evaluate_file("huge.mp4", 150 * 1024 * 1024, "huge.mp4", cfg).should_delete)

    def test_delete_matched_any_vs_all(self):
        cfg_any = CleanRuleConfig(
            mode="delete_matched",
            delete_extensions=["nfo", "jpg"],
            delete_smaller_than_bytes=10 * 1024,
            match_logic="any",
        )
        # 命中扩展名即删（即使体积大于 10KB）
        self.assertTrue(evaluate_file("poster.jpg", 500_000, "poster.jpg", cfg_any).should_delete)
        # 仅命中体积小于 10KB 也删
        self.assertTrue(evaluate_file("tiny.bin", 100, "tiny.bin", cfg_any).should_delete)
        # 都不命中则保留
        self.assertFalse(evaluate_file("movie.mkv", 1_000_000_000, "movie.mkv", cfg_any).should_delete)

        cfg_all = CleanRuleConfig(
            mode="delete_matched",
            delete_extensions=["mp4"],
            delete_smaller_than_bytes=20 * 1024 * 1024,
            match_logic="all",
        )
        # 仅当是 mp4 且小于 20MB 时才删
        self.assertTrue(evaluate_file("ad.mp4", 5 * 1024 * 1024, "ad.mp4", cfg_all).should_delete)
        self.assertFalse(evaluate_file("movie.mp4", 1_000_000_000, "movie.mp4", cfg_all).should_delete)
        self.assertFalse(evaluate_file("note.txt", 500, "note.txt", cfg_all).should_delete)

    def test_empty_blacklist_keeps_everything_safely(self):
        cfg = CleanRuleConfig(mode="delete_matched")
        self.assertFalse(evaluate_file("anything.txt", 10, "anything.txt", cfg).should_delete)
        self.assertFalse(evaluate_file("noext", 10, "noext", cfg).should_delete)

    def test_pattern_precedence(self):
        cfg = CleanRuleConfig(
            mode="keep_only",
            keep_extensions=["mkv"],
            exempt_extensions=["srt"],
            protect_patterns=["*特典*", "*sample_keep*"],
            force_delete_patterns=["*sample*", "*.srt"],
        )
        # protect_patterns 优先级高于 force_delete_patterns
        self.assertFalse(evaluate_file("sample_keep.jpg", 100, "sample_keep.jpg", cfg).should_delete)
        self.assertFalse(evaluate_file("特典.nfo", 100, "特典/特典.nfo", cfg).should_delete)
        # force_delete_patterns 优先级高于 keep_extensions 与 exempt_extensions
        self.assertTrue(evaluate_file("sample_ad.mkv", 100_000_000, "sample_ad.mkv", cfg).should_delete)
        self.assertTrue(evaluate_file("ep01.srt", 1024, "ep01.srt", cfg).should_delete)

    def test_config_normalization_and_validation(self):
        cfg = CleanRuleConfig.from_dict({
            "mode": "keep_only",
            "keep_extensions": [".MKV", " mp4 ", "mkv", ""],
            "min_keep_size_bytes": -500,
        })
        self.assertEqual(cfg.keep_extensions, ["mkv", "mp4"])
        self.assertEqual(cfg.min_keep_size_bytes, 0)

        with self.assertRaises(ValueError):
            CleanRuleConfig.from_dict({"mode": "invalid_mode"})
        with self.assertRaises(ValueError):
            CleanRuleConfig.from_dict({"match_logic": "xor"})


if __name__ == "__main__":
    unittest.main()
