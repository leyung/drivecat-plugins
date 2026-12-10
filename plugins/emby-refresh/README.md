# Emby 媒体库自动刷新 (`emby-refresh`)

在 DriveCat 传输列表任务（本地监控上传、单文件跨盘转存、文件夹批量转存、网盘同步）完成后，自动将网盘路径映射为 Emby 侧本地/挂载目录，并通知 Emby 刷新对应目录或所属媒体库。

## 核心特性

- **覆盖全部传输来源**：支持 `after_upload`（本地监控上传）、`after_transfer`（单文件转存）、`after_folder_transfer`（文件夹转存）、`after_sync`（网盘同步），可在配置页独立开关。
- **灵活路径映射**：支持多条映射规则、按指定网盘优先 + 云端前缀最长匹配，兼容 POSIX（`/mnt/115/...`）、Windows 盘符（`Z:\115\...`）与 UNC（`\\nas\media`）。
- **双刷新模式 + 自动回退**：
  - `path_updated`（默认）：调用 `POST /Library/Media/Updated` 精准增量刷新目标路径，避免全库扫描；
  - `library_refresh`：调用 `POST /Items/{Id}/Refresh` 刷新所属 Emby 媒体库（支持自动通过 `/Library/VirtualFolders` 反查媒体库 ID）；
  - `path_with_fallback`：优先路径通知，若 Emby 接口返回 `404/405` 自动回退刷新所属媒体库。
- **批量传输保护机制**：
  - **媒体文件过滤**：默认仅在视频/STRM/字幕文件传完时触发，忽略海报/NFO等杂项抖动；
  - **目录合并与深度折叠**：支持同目录静默等待防抖合并（含最长等待上限），并支持 `dir_depth` 将多季子目录折叠为剧集主目录；
  - **可选等待传输列表空闲**：开启后仅当宿主 `upload_tasks` 与 `transfer_tasks` 无进行中/排队任务且额外缓冲期过后才向 Emby 发送刷新，兼容 CD2 / rclone / STRM 挂载同步延迟。
- **持久化队列与可靠重试**：沙箱子进程极速写入 SQLite `inbox`，主进程调度合并、租约保护、429 `Retry-After` 限流退避、401/403 鉴权暂停保护及历史记录追溯。

## 常见配置示例

### 1. 获取 Emby API Key
在 Emby 后台进入 **控制台 → 高级 → API 密钥 → 新建 API 密钥**，复制生成的密钥填入插件配置即可。

### 2. 网盘挂载路径映射（CD2 / rclone / STRM）
假设 DriveCat 将文件上传到 115 网盘 `/影视/剧集/某剧/Season 1/S01E01.mkv`：

- **Linux / Docker（CD2 或 rclone 挂载到 `/mnt/115`）**：
  - DriveCat 云端前缀：`/影视/剧集`
  - Emby 映射前缀：`/mnt/115/剧集`
  - 最终通知 Emby 路径：`/mnt/115/剧集/某剧/Season 1`
- **Windows Emby 服务端（盘符或 SMB UNC）**：
  - DriveCat 云端前缀：`/影视/电影`
  - Emby 映射前缀：`Z:\115\电影`（或 `\\192.168.1.10\media\电影`）
  - 最终通知 Emby 路径：`Z:\115\电影\某电影`

> **提示**：请确保映射后的路径与 Emby 媒体库内看到的实际路径完全一致（区分容器内外路径映射）。可在插件「服务与映射」页面点击「拉取 Emby 媒体库」，一键将媒体库路径填入规则。

### 3. Docker 网络注意事项
如果 DriveCat 与 Emby 运行在同一台宿主机的不同 Docker 容器中，`http://localhost:8096` 在 DriveCat 容器内指向 DriveCat 自身，请使用宿主机局域网 IP（如 `http://192.168.1.10:8096`）或 Docker 容器服务名。

### 4. 等待传输列表空闲开关
- **关闭（默认）**：每个目录在 `quiet_seconds`（默认 15 秒）内无新文件完成即立刻刷新 Emby。
- **开启**：只要宿主传输列表中仍有 `pending`/`running`/`downloading`/`uploading` 活跃任务（不包含 `quota_pending` 配额暂缓与 `deferred` 顺延任务），就会推迟刷新直到队列清空并额外等待 `post_idle_delay_seconds`（默认 5 秒）。

### 5. 鉴权、令牌续期与插件日志
- **路由鉴权**：所有接口均挂载登录校验（同时兼容新旧版 DriveCat 宿主）。
- **令牌自动续期**：前端所有请求统一经 `DriveCat.fetch` 发出，页面打开超过 30 分钟可自动向宿主续期令牌，无需重新打开页面。
- **插件日志**：沙箱钩子事件交接失败经 `ctx.logger` 上报错误类型，派发成功/失败与异常经 `context.logger` 输出（已脱敏，不含 API Key），可在 DriveCat「插件管理 → 日志」查看。
