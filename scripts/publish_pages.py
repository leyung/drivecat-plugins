"""
本地构建插件产物并更新 gh-pages 分支（不切换当前工作树）。

用途：
  当 GitHub Actions 不可用或希望手工发布静态插件源时，运行本脚本：
    1. 清空旧 dist/ 并调用 scripts/build.py 从所有 git tag 构建全量插件包
    2. 生成 .nojekyll 防止 GitHub Pages 忽略下划线开头资源
    3. 在临时目录打包为孤儿提交并更新本地 gh-pages 分支
    4. 清理工作区 dist/，保持 main 分支干净

后续推送：
  git push -f origin gh-pages
"""

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = Path(__file__).resolve().parent
DIST_DIR = ROOT / "dist"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from build import build  # noqa: E402


def _git_config_or_default(key: str, default: str) -> str:
    res = subprocess.run(
        ["git", "config", "--get", key],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    val = (res.stdout or "").strip()
    return val or default


def publish_local_gh_pages() -> None:
    if DIST_DIR.exists():
        shutil.rmtree(DIST_DIR)

    build()

    index_path = DIST_DIR / "index.json"
    if not index_path.exists():
        raise RuntimeError("build() did not generate dist/index.json")

    (DIST_DIR / ".nojekyll").write_text("", encoding="utf-8")

    user_name = _git_config_or_default("user.name", "drivecat-bot")
    user_email = _git_config_or_default("user.email", "drivecat-bot@users.noreply.github.com")

    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            site_dir = Path(tmpdir) / "site"
            shutil.copytree(DIST_DIR, site_dir)

            subprocess.run(["git", "init", "-b", "gh-pages"], cwd=site_dir, check=True)
            subprocess.run(["git", "config", "user.name", user_name], cwd=site_dir, check=True)
            subprocess.run(["git", "config", "user.email", user_email], cwd=site_dir, check=True)
            subprocess.run(["git", "add", "-A"], cwd=site_dir, check=True)
            subprocess.run(
                ["git", "commit", "-m", "chore(pages): publish built plugins"],
                cwd=site_dir,
                check=True,
            )
            subprocess.run(
                ["git", "fetch", "--force", str(site_dir), "gh-pages:refs/heads/gh-pages"],
                cwd=ROOT,
                check=True,
            )
    finally:
        if DIST_DIR.exists():
            shutil.rmtree(DIST_DIR)

    print("\n Updated local branch 'gh-pages'. Push with:")
    print("   git push -f origin gh-pages")


if __name__ == "__main__":
    publish_local_gh_pages()
