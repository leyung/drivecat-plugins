# DriveCat 个人插件源 (`leyung/drivecat-plugins`)

参考 [DriveCat 官方插件仓库](https://github.com/Bespertrijun/drivecat-official-plugins) 结构构建的个人插件源。

## 在 DriveCat 中添加此插件源

插件源地址（GitHub Pages）：

```text
https://leyung.github.io/drivecat-plugins
```

备用静态源地址（直接读取 `gh-pages` 分支构建产物）：

```text
https://raw.githubusercontent.com/leyung/drivecat-plugins/gh-pages
https://cdn.jsdelivr.net/gh/leyung/drivecat-plugins@gh-pages
```

在 DriveCat 插件市场中添加上述任一源地址，即可搜索并安装本仓库维护的插件。

## 已收录插件

| 插件目录 | 名称 | 说明 |
|---|---|---|
| [`plugins/file-cleaner`](plugins/file-cleaner/README.md) | **网盘文件自动清理** | 递归遍历指定网盘目录，按扩展名白名单/黑名单、文件大小维度自动扫描预览并清理图片、NFO、广告小视频等无用文件，支持空子目录清理与定时自动巡检。 |
| [`plugins/deferred-reupload`](plugins/deferred-reupload/README.md) | **暂缓传输一键重传** | 一键扫描、预检并重新上传 `upload_tasks` 与 `transfer_tasks` 中的 `quota_pending` / `deferred` 暂缓任务，支持插件直传（严格执行 `post_action`）、重置 `pending`、仪表盘卡片与定时自动重传。 |
| [`plugins/emby-refresh`](plugins/emby-refresh/README.md) | **Emby 媒体库自动刷新** | 监听本地监控上传、跨盘转存、文件夹转存与网盘同步完成事件，自动将网盘目录映射为 Emby 路径并触发精准增量通知或媒体库刷新，支持同目录防抖合并与等待传输列表空闲。 |

## 本地开发与调试

```bash
# 1. 安装开发依赖（宿主运行环境已内置）
pip install -r requirements.txt

# 2. 启动本地 Plugin Dev Runtime
python devrt/server.py plugins/file-cleaner
# 或调试暂缓传输重传插件：
python devrt/server.py plugins/deferred-reupload
# 或调试 Emby 媒体库自动刷新插件：
python devrt/server.py plugins/emby-refresh
# → http://127.0.0.1:9000
```

## 运行测试

```bash
# Python 单元测试（仅依赖标准库）
python3 -m unittest discover -s tests -v

# 前端 UI 测试（Node.js 内置 test runner）
node --test tests/test_cleaner_ui.cjs tests/test_reupload_ui.cjs tests/test_emby_ui.cjs
```

## 打包与发布流程

版本号由 Git Tag 驱动，格式为 `{插件目录名}/v{semver}`（`manifest.json` 内无需手写 `version`）：

```bash
# 本地验证打包产物
python3 scripts/build.py

# 提交代码并打 tag 自动触发 GitHub Pages 部署（需账号启用 Actions）
git tag file-cleaner/v1.0.0
git push origin main --tags

# 若使用 gh-pages 分支发布静态产物（不依赖 Actions）：
python3 scripts/publish_pages.py
git push -f origin gh-pages
```
