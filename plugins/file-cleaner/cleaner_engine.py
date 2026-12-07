"""
清理规则引擎：纯标准库实现，负责扩展名/大小/通配符评估与预设定义。
"""

from dataclasses import asdict, dataclass, field
import fnmatch
from typing import Any, Dict, Iterable, List, Optional


VIDEO_EXTENSIONS: List[str] = [
    "mp4", "mkv", "avi", "mov", "wmv", "flv", "webm", "m4v",
    "ts", "m2ts", "mts", "rmvb", "rm", "mpg", "mpeg", "vob", "3gp", "iso",
]

SUBTITLE_EXTENSIONS: List[str] = [
    "srt", "ass", "ssa", "sub", "idx", "sup", "vtt", "lrc",
]

IMAGE_EXTENSIONS: List[str] = [
    "jpg", "jpeg", "png", "gif", "webp", "bmp", "tiff", "tif", "ico", "svg", "heic",
]

JUNK_EXTENSIONS: List[str] = IMAGE_EXTENSIONS + [
    "nfo", "txt", "url", "lnk", "html", "htm", "xml", "json",
    "torrent", "md", "log", "sfv", "md5", "sha1", "db", "ini", "rtf",
]

_VIDEO_SET = set(VIDEO_EXTENSIONS)
_SUBTITLE_SET = set(SUBTITLE_EXTENSIONS)
_IMAGE_SET = set(IMAGE_EXTENSIONS)
_JUNK_SET = set(JUNK_EXTENSIONS)


def _normalize_str_list(raw: Any, strip_dot: bool = False, lowercase: bool = False) -> List[str]:
    """将列表或逗号/换行/空格分隔字符串规范化为去重后的列表。"""
    if raw is None:
        return []
    items: Iterable[str]
    if isinstance(raw, str):
        items = raw.replace("\r", "\n").replace("\n", ",").replace(" ", ",").split(",")
    elif isinstance(raw, (list, tuple, set)):
        items = (str(x) for x in raw if x is not None)
    else:
        return []

    seen = set()
    result: List[str] = []
    for item in items:
        val = item.strip()
        if strip_dot:
            val = val.lstrip(".")
        if lowercase:
            val = val.lower()
        if not val or val in seen:
            continue
        seen.add(val)
        result.append(val)
    return result


def _non_negative_int(value: Any, default: int = 0) -> int:
    """将输入转换为非负整数。"""
    if value is None or value == "":
        return default
    try:
        num = int(value)
    except (TypeError, ValueError):
        return default
    return max(0, num)


def extract_extension(filename: str) -> str:
    """
    提取文件小写扩展名（不含点号）。

    特殊情况：
      - 无扩展名 ("README") -> ""
      - 点文件 (".DS_Store") -> ""
      - 结尾是点 ("file.") -> ""
      - 多段扩展名 ("Movie.2024.MKV") -> "mkv"
    """
    name = (filename or "").strip()
    if not name:
        return ""
    dot_idx = name.rfind(".")
    if dot_idx <= 0 or dot_idx == len(name) - 1:
        return ""
    return name[dot_idx + 1:].lower()


def classify_extension(ext: str) -> str:
    """根据扩展名返回粗略分类标签。"""
    if not ext:
        return "none"
    low = ext.lower()
    if low in _VIDEO_SET:
        return "video"
    if low in _SUBTITLE_SET:
        return "subtitle"
    if low in _IMAGE_SET:
        return "image"
    if low in _JUNK_SET:
        return "junk"
    return "other"


def format_size(size_bytes: int) -> str:
    """将字节数格式化为可读字符串。"""
    if not size_bytes or size_bytes <= 0:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB"]
    idx = 0
    val = float(size_bytes)
    while val >= 1024.0 and idx < len(units) - 1:
        val /= 1024.0
        idx += 1
    if idx == 0:
        return f"{int(val)} B"
    return f"{val:.2f}".rstrip("0").rstrip(".") + f" {units[idx]}"


def matches_any_pattern(name: str, rel_path: str, patterns: List[str]) -> Optional[str]:
    """不区分大小写地匹配文件名或相对路径，命中则返回首条规则。"""
    if not patterns:
        return None
    low_name = (name or "").lower()
    low_path = (rel_path or "").lstrip("/").lower()
    for pat in patterns:
        p = pat.strip().lower()
        if not p:
            continue
        if fnmatch.fnmatchcase(low_name, p) or (low_path and fnmatch.fnmatchcase(low_path, p)):
            return pat
    return None


@dataclass
class CleanRuleConfig:
    """文件清理规则配置。"""

    mode: str = "keep_only"
    keep_extensions: List[str] = field(default_factory=lambda: list(VIDEO_EXTENSIONS))
    exempt_extensions: List[str] = field(default_factory=list)
    delete_extensions: List[str] = field(default_factory=list)
    delete_no_extension: bool = False
    min_keep_size_bytes: int = 0
    max_keep_size_bytes: int = 0
    delete_smaller_than_bytes: int = 0
    delete_larger_than_bytes: int = 0
    match_logic: str = "any"
    protect_patterns: List[str] = field(default_factory=list)
    force_delete_patterns: List[str] = field(default_factory=list)
    recursive: bool = True
    max_depth: int = 20
    delete_empty_dirs: bool = False

    def __post_init__(self) -> None:
        if self.mode not in ("keep_only", "delete_matched"):
            raise ValueError(f"Unsupported clean mode: {self.mode}")
        if self.match_logic not in ("any", "all"):
            raise ValueError(f"Unsupported match_logic: {self.match_logic}")
        self.keep_extensions = _normalize_str_list(self.keep_extensions, strip_dot=True, lowercase=True)
        self.exempt_extensions = _normalize_str_list(self.exempt_extensions, strip_dot=True, lowercase=True)
        self.delete_extensions = _normalize_str_list(self.delete_extensions, strip_dot=True, lowercase=True)
        self.protect_patterns = _normalize_str_list(self.protect_patterns, strip_dot=False, lowercase=False)
        self.force_delete_patterns = _normalize_str_list(self.force_delete_patterns, strip_dot=False, lowercase=False)
        self.delete_no_extension = bool(self.delete_no_extension)
        self.min_keep_size_bytes = _non_negative_int(self.min_keep_size_bytes, 0)
        self.max_keep_size_bytes = _non_negative_int(self.max_keep_size_bytes, 0)
        self.delete_smaller_than_bytes = _non_negative_int(self.delete_smaller_than_bytes, 0)
        self.delete_larger_than_bytes = _non_negative_int(self.delete_larger_than_bytes, 0)
        self.recursive = bool(self.recursive)
        self.max_depth = max(0, min(100, _non_negative_int(self.max_depth, 20)))
        self.delete_empty_dirs = bool(self.delete_empty_dirs)

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "CleanRuleConfig":
        """从字典构建并规范化 CleanRuleConfig。"""
        if not data:
            return cls()
        if not isinstance(data, dict):
            raise ValueError("Rule config must be a dictionary")

        mode = data.get("mode", "keep_only")
        if mode not in ("keep_only", "delete_matched"):
            raise ValueError(f"不支持的清理模式: {mode}")

        match_logic = data.get("match_logic", "any")
        if match_logic not in ("any", "all"):
            raise ValueError(f"不支持的条件组合逻辑: {match_logic}")

        # 仅在未显式传入 keep_extensions 时，keep_only 才回退默认视频列表
        if "keep_extensions" in data:
            keep_exts = _normalize_str_list(data.get("keep_extensions"), strip_dot=True, lowercase=True)
        else:
            keep_exts = list(VIDEO_EXTENSIONS)

        return cls(
            mode=mode,
            keep_extensions=keep_exts,
            exempt_extensions=_normalize_str_list(data.get("exempt_extensions"), strip_dot=True, lowercase=True),
            delete_extensions=_normalize_str_list(data.get("delete_extensions"), strip_dot=True, lowercase=True),
            delete_no_extension=bool(data.get("delete_no_extension", False)),
            min_keep_size_bytes=_non_negative_int(data.get("min_keep_size_bytes"), 0),
            max_keep_size_bytes=_non_negative_int(data.get("max_keep_size_bytes"), 0),
            delete_smaller_than_bytes=_non_negative_int(data.get("delete_smaller_than_bytes"), 0),
            delete_larger_than_bytes=_non_negative_int(data.get("delete_larger_than_bytes"), 0),
            match_logic=match_logic,
            protect_patterns=_normalize_str_list(data.get("protect_patterns")),
            force_delete_patterns=_normalize_str_list(data.get("force_delete_patterns")),
            recursive=bool(data.get("recursive", True)),
            max_depth=max(0, min(100, _non_negative_int(data.get("max_depth"), 20))),
            delete_empty_dirs=bool(data.get("delete_empty_dirs", False)),
        )

    def to_dict(self) -> Dict[str, Any]:
        """转换为纯字典（用于 JSON 序列化）。"""
        return asdict(self)


@dataclass
class FileDecision:
    """单文件规则评估结果。"""

    should_delete: bool
    reason: str
    extension: str
    category: str


def evaluate_file(
    name: str,
    size: int,
    rel_path: str,
    config: CleanRuleConfig,
) -> FileDecision:
    """
    评估单个文件是否应当被清理。

    优先级：
      1. protect_patterns 命中 -> 保留
      2. force_delete_patterns 命中 -> 删除
      3. exempt_extensions 命中 -> 保留（不受体积限制影响）
      4. mode == "keep_only" -> 仅保留满足扩展名与体积范围的文件
      5. mode == "delete_matched" -> 按 any/all 组合删除命中条件的文件（空条件集默认保留）
    """
    ext = extract_extension(name)
    category = classify_extension(ext)
    safe_size = max(0, int(size or 0))

    # 1. 保护通配符
    protect_hit = matches_any_pattern(name, rel_path, config.protect_patterns)
    if protect_hit:
        return FileDecision(
            should_delete=False,
            reason=f"命中保护规则: {protect_hit}",
            extension=ext,
            category=category,
        )

    # 2. 强制删除通配符
    force_hit = matches_any_pattern(name, rel_path, config.force_delete_patterns)
    if force_hit:
        return FileDecision(
            should_delete=True,
            reason=f"命中强制删除规则: {force_hit}",
            extension=ext,
            category=category,
        )

    # 3. 豁免扩展名（不受体积阈值限制）
    if ext and ext in set(config.exempt_extensions):
        return FileDecision(
            should_delete=False,
            reason=f"豁免保留类型 (.{ext})",
            extension=ext,
            category=category,
        )

    # 4. 白名单模式：仅保留指定类型与体积范围
    if config.mode == "keep_only":
        keep_set = set(config.keep_extensions)
        if not ext:
            return FileDecision(
                should_delete=True,
                reason="无扩展名文件",
                extension=ext,
                category=category,
            )
        if ext not in keep_set:
            return FileDecision(
                should_delete=True,
                reason=f"非保留类型 (.{ext})",
                extension=ext,
                category=category,
            )
        if config.min_keep_size_bytes > 0 and safe_size < config.min_keep_size_bytes:
            return FileDecision(
                should_delete=True,
                reason=f"文件体积小于保留阈值 (< {format_size(config.min_keep_size_bytes)})",
                extension=ext,
                category=category,
            )
        if config.max_keep_size_bytes > 0 and safe_size > config.max_keep_size_bytes:
            return FileDecision(
                should_delete=True,
                reason=f"文件体积大于保留阈值 (> {format_size(config.max_keep_size_bytes)})",
                extension=ext,
                category=category,
            )
        return FileDecision(
            should_delete=False,
            reason="符合保留条件",
            extension=ext,
            category=category,
        )

    # 5. 黑名单模式：按条件删除
    delete_set = set(config.delete_extensions)
    checks: List[tuple] = []

    if delete_set or config.delete_no_extension:
        if ext and ext in delete_set:
            checks.append((True, f"命中删除类型 (.{ext})"))
        elif not ext and config.delete_no_extension:
            checks.append((True, "命中无扩展名删除规则"))
        else:
            checks.append((False, ""))

    if config.delete_smaller_than_bytes > 0:
        matched = safe_size < config.delete_smaller_than_bytes
        checks.append((matched, f"体积小于 {format_size(config.delete_smaller_than_bytes)}"))

    if config.delete_larger_than_bytes > 0:
        matched = safe_size > config.delete_larger_than_bytes
        checks.append((matched, f"体积大于 {format_size(config.delete_larger_than_bytes)}"))

    if not checks:
        return FileDecision(
            should_delete=False,
            reason="未配置删除条件，默认保留",
            extension=ext,
            category=category,
        )

    if config.match_logic == "all":
        if all(matched for matched, _ in checks):
            return FileDecision(
                should_delete=True,
                reason="；".join(reason for _, reason in checks),
                extension=ext,
                category=category,
            )
        return FileDecision(
            should_delete=False,
            reason="未同时满足全部删除条件",
            extension=ext,
            category=category,
        )

    matched_reasons = [reason for matched, reason in checks if matched]
    if matched_reasons:
        return FileDecision(
            should_delete=True,
            reason="；".join(matched_reasons),
            extension=ext,
            category=category,
        )
    return FileDecision(
        should_delete=False,
        reason="未命中删除条件",
        extension=ext,
        category=category,
    )


PRESETS: Dict[str, Dict[str, Any]] = {
    "video_only": {
        "id": "video_only",
        "name": "仅保留视频",
        "description": "保留所有常见视频文件，自动清理图片、NFO、字幕、文本等其他文件",
        "rules": CleanRuleConfig(
            mode="keep_only",
            keep_extensions=list(VIDEO_EXTENSIONS),
            exempt_extensions=[],
            min_keep_size_bytes=0,
            delete_empty_dirs=False,
            recursive=True,
        ).to_dict(),
    },
    "video_and_subtitles": {
        "id": "video_and_subtitles",
        "name": "保留视频 + 字幕",
        "description": "保留视频与外挂字幕文件（字幕豁免体积限制），清理图片、NFO 等杂项",
        "rules": CleanRuleConfig(
            mode="keep_only",
            keep_extensions=list(VIDEO_EXTENSIONS),
            exempt_extensions=list(SUBTITLE_EXTENSIONS),
            min_keep_size_bytes=0,
            delete_empty_dirs=False,
            recursive=True,
        ).to_dict(),
    },
    "video_min_50mb": {
        "id": "video_min_50mb",
        "name": "仅保留 ≥50MB 视频",
        "description": "过滤小于 50MB 的广告/试看小视频及所有非视频杂项，并清理空子目录",
        "rules": CleanRuleConfig(
            mode="keep_only",
            keep_extensions=list(VIDEO_EXTENSIONS),
            exempt_extensions=[],
            min_keep_size_bytes=50 * 1024 * 1024,
            delete_empty_dirs=True,
            recursive=True,
        ).to_dict(),
    },
    "delete_junk": {
        "id": "delete_junk",
        "name": "仅清理常见杂项",
        "description": "黑名单模式：删除图片、NFO、URL、TXT 等杂项，保留视频、字幕及其他未知类型",
        "rules": CleanRuleConfig(
            mode="delete_matched",
            delete_extensions=list(JUNK_EXTENSIONS),
            exempt_extensions=list(VIDEO_EXTENSIONS) + list(SUBTITLE_EXTENSIONS),
            match_logic="any",
            recursive=True,
        ).to_dict(),
    },
}


def list_presets() -> List[Dict[str, Any]]:
    """返回顺序固定的预设列表。"""
    order = ["video_only", "video_and_subtitles", "video_min_50mb", "delete_junk"]
    return [PRESETS[k] for k in order]
