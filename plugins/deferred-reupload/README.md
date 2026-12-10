# 暂缓传输一键重传 (`deferred-reupload`)

一键扫描、预检并重新上传 DriveCat 传输列表中的暂缓数据（`quota_pending` 配额暂缓与 `deferred` 顺延），同时支持 **本地监控上传（`upload_tasks`）** 与 **跨盘转存 / 同步（`transfer_tasks`）**。

## 核心能力

- **全量暂缓任务视图**：分页拉取宿主 `upload_tasks` 与 `transfer_tasks` 中的 `quota_pending` / `deferred` 任务，支持按任务类型、暂缓状态、目标网盘和关键词筛选。
- **双模式重传**：
  - **插件直传（默认 `direct`）**：插件通过 `DriveProxy` 直接上传到目标网盘（本地监控任务直接上传；跨盘转存任务通过插件私有沙箱临时目录 `tmp/` 流转下载并按原文件名上传），支持 SSE 实时进度与字节级上传进度，完成后回写宿主任务状态为 `success` 与 `completed_at`。
  - **仅重置为 `pending`（`reset_pending`）**：不占用插件带宽，将选中任务重置为 `pending`、清空 `error_message` 与 `quota_reserved`，交由 DriveCat 宿主队列重新调度。
- **严格执行 `WatchRule.post_action`**：插件直传完成本地监控任务后，自动按关联监控规则的 `post_action` 处理本地源文件（`keep` 保留 / `delete` 删除 / `move` 归档至 `archive_path`），并具备多目标安全校验——同一文件若有其他启用目标或兄弟任务尚未完成，绝不会提前删除或移动本地文件。
- **只读预检 / 试跑（`preflight`）**：零副作用校验目标/源网盘启用与连通性、本地源文件存在性与体积变化、归档目录配置及远端源文件存在性。
- **仪表盘快捷卡片（`dashboard.widget`）**：在 DriveCat 首页仪表盘展示当前暂缓总条数、待传总体积、任务分布与预览，支持直接一键重传全部暂缓任务。
- **定时自动重传**：支持按每日定点（默认 `00:05`）或固定间隔自动巡检重传暂缓任务，支持 `dry_run` 仅试跑、单轮最大条数上限及防重入锁。
- **鉴权、令牌续期与插件日志**：所有路由均要求登录（兼容新旧版宿主）；前端统一通过 `DriveCat.api` / `DriveCat.fetch` 发起请求，页面打开超过 30 分钟可自动续期插件令牌；批次结果与调度告警通过 `context.logger` 上报，可在 DriveCat「插件管理 → 日志」查看。

## 权限清单

| 权限 | 用途 |
|---|---|
| `db.read` / `db.write` | 查询与更新 `upload_tasks` / `transfer_tasks`，只读关联 `watch_rules` / `upload_targets` / `sync_rules` / `balance_rules` / `quota_usage` |
| `drive.config.list` | 获取脱敏网盘配置列表 |
| `drive.list` | 预检校验远端目录与源文件存在性 |
| `drive.upload` | 插件直传调用 `resolve_path` 与 `upload_file` |
| `drive.download` | 跨盘转存时从源网盘下载文件至插件临时目录 |
| `fs.read` / `fs.write` | 在 `plugin_data/{plugin_id}/` 持久化定时规则、执行历史、崩溃恢复日志与转存临时文件 |

## 本地开发调试

```bash
python3 devrt/server.py plugins/deferred-reupload
# 浏览器打开 http://127.0.0.1:9000 可切换「独立入口」与「仪表盘卡片」模式
```
