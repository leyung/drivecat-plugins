"""
Plugin Dev Runtime — Mock Drive。

内存中的虚拟文件系统，支持 list_files / rename / mkdir / delete。
rename 与 delete 后内存中真正生效，使预览和执行结果一致。
"""

from typing import List, Optional

from devrt.stubs import FileInfo


# ── 默认文件列表 ──

DEFAULT_FILES = [
    # 根目录下的文件夹
    FileInfo(id="d1", name="动漫", size=0, is_dir=True, parent_id="0"),
    FileInfo(id="d2", name="电影", size=0, is_dir=True, parent_id="0"),

    # 动漫目录下的子目录与文件
    FileInfo(id="d1_sub1", name="灼眼的夏娜", size=0, is_dir=True, parent_id="d1"),
    FileInfo(id="d1_sub2", name="杂项资源包", size=0, is_dir=True, parent_id="d1"),
    FileInfo(id="d1_empty", name="空目录示例", size=0, is_dir=True, parent_id="d1"),

    FileInfo(id="f1", name="[BDMV] 灼眼的夏娜 S01E01.mkv", size=1_500_000_000, is_dir=False, parent_id="d1_sub1"),
    FileInfo(id="f2", name="[BDMV] 灼眼的夏娜 S01E02.mkv", size=1_400_000_000, is_dir=False, parent_id="d1_sub1"),
    FileInfo(id="f3", name="[BDMV] 灼眼的夏娜 S01E01.sc.ass", size=128_000, is_dir=False, parent_id="d1_sub1"),
    FileInfo(id="f4", name="poster.jpg", size=350_000, is_dir=False, parent_id="d1_sub1"),
    FileInfo(id="f5", name="tvshow.nfo", size=4_096, is_dir=False, parent_id="d1_sub1"),

    # 纯杂项子目录（清理后将变为空目录）
    FileInfo(id="f6", name="fanart.png", size=1_200_000, is_dir=False, parent_id="d1_sub2"),
    FileInfo(id="f7", name="推广.url", size=256, is_dir=False, parent_id="d1_sub2"),
    FileInfo(id="f8", name="Thumbs.db", size=16_384, is_dir=False, parent_id="d1_sub2"),

    # 动漫根目录下的散落文件
    FileInfo(id="f9", name="[SubGroup] 进击的巨人 EP01 [1080p].mp4", size=800_000_000, is_dir=False, parent_id="d1"),
    FileInfo(id="f10", name="sample_ad.mp4", size=2 * 1024 * 1024, is_dir=False, parent_id="d1"),

    # 电影目录下的子目录与文件
    FileInfo(id="d2_sub1", name="星际穿越 (2014)", size=0, is_dir=True, parent_id="d2"),
    FileInfo(id="d2_sub2", name="海报与剧照", size=0, is_dir=True, parent_id="d2_sub1"),

    FileInfo(id="f11", name="星际穿越.2014.BluRay.1080p.mkv", size=4_200_000_000, is_dir=False, parent_id="d2_sub1"),
    FileInfo(id="f12", name="星际穿越.2014.BluRay.1080p.srt", size=95_000, is_dir=False, parent_id="d2_sub1"),
    FileInfo(id="f13", name="movie.nfo", size=6_144, is_dir=False, parent_id="d2_sub1"),
    FileInfo(id="f14", name="banner.jpg", size=540_000, is_dir=False, parent_id="d2_sub2"),
    FileInfo(id="f15", name="clearart.png", size=420_000, is_dir=False, parent_id="d2_sub2"),
    FileInfo(id="f16", name="盗梦空间.2010.BluRay.1080p.mkv", size=3_800_000_000, is_dir=False, parent_id="d2"),

    # 根目录下的零散文件
    FileInfo(id="f17", name="README.txt", size=1024, is_dir=False, parent_id="0"),
    FileInfo(id="f18", name="notes.md", size=2048, is_dir=False, parent_id="0"),
]


class MockDrive:
    """
    内存虚拟文件系统。

    提供 list_files / rename / mkdir / delete 方法，兼容 DriveCat DriveProxy 接口。
    """

    def __init__(
        self,
        files: Optional[List[FileInfo]] = None,
        quota: Optional[dict] = None,
    ):
        # 深拷贝默认列表，防止跨测试污染
        if files is not None:
            self._files = list(files)
        else:
            self._files = [
                FileInfo(
                    id=f.id, name=f.name, size=f.size,
                    is_dir=f.is_dir, parent_id=f.parent_id,
                    modified_time=f.modified_time, mime_type=f.mime_type,
                )
                for f in DEFAULT_FILES
            ]
        self._quota = quota or {"used": 4_500_000_000_000, "total": 15_000_000_000_000}

    async def get_quota(self) -> dict:
        """返回 `{used, total}` 配额快照。"""
        return dict(self._quota)

    async def list_files(self, parent_id: str) -> List[FileInfo]:
        """列出指定目录下的文件和文件夹。"""
        return [f for f in self._files if f.parent_id == parent_id]

    async def rename(self, file_id: str, new_name: str) -> bool:
        """重命名文件（内存中真正改名）。"""
        f = next((f for f in self._files if f.id == file_id), None)
        if f is None:
            return False
        f.name = new_name
        return True

    async def mkdir(self, parent_id: str, name: str) -> FileInfo:
        """创建目录。"""
        new_id = f"d{len([f for f in self._files if f.is_dir]) + 1}"
        new_dir = FileInfo(id=new_id, name=name, size=0, is_dir=True, parent_id=parent_id)
        self._files.append(new_dir)
        return new_dir

    async def delete(self, file_id: str) -> bool:
        """删除文件或目录；若为目录则递归移除其自身及后代条目。"""
        target = self.get_file(file_id)
        if target is None:
            return False
        to_remove = {file_id}
        if target.is_dir:
            queue = [file_id]
            while queue:
                curr = queue.pop(0)
                for f in self._files:
                    if f.parent_id == curr and f.id not in to_remove:
                        to_remove.add(f.id)
                        if f.is_dir:
                            queue.append(f.id)
        self._files = [f for f in self._files if f.id not in to_remove]
        return True

    def get_file(self, file_id: str) -> Optional[FileInfo]:
        """按 ID 获取文件信息。"""
        return next((f for f in self._files if f.id == file_id), None)

    def to_dict_list(self, parent_id: str) -> list:
        """返回适合 JSON 序列化的文件列表。"""
        return [
            {
                "id": f.id,
                "name": f.name,
                "size": f.size,
                "is_dir": f.is_dir,
            }
            for f in self._files
            if f.parent_id == parent_id
        ]
