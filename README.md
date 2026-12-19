# Fn资料云备份（FnCloudBackup）

飞牛 fnOS 上的全类型文件云端增量备份应用。NAS 硬盘可能突然故障——照片、文档、合同、家庭影像等重要文件一旦丢失往往无法挽回；本软件的核心价值就是把 NAS 上的重要文件持续、增量地备份到云端，避免硬盘突然损坏导致数据丢失。通过 OpenList（WebDAV）把本地目录每天自动备份到云端，并提供一个网页控制面板实时查看进度、速度与历史记录。

## 环境要求

安装与使用前请确认：

1. **OpenList（或其它 rclone 支持的存储）**：需在 NAS 上安装并运行 OpenList（Docker 容器或应用中心安装），并在 OpenList 中添加至少一个存储（如天翼云盘、WebDAV 等）。如果你使用其它 rclone 支持的存储（S3、WebDAV 等），需要自行准备 rclone remote 配置。
2. **rclone remote 配置**：数据目录 `/vol1/1000/dockers/rclone-photo-backup/rclone.conf` 中需配置好对应 remote（OpenList 场景默认 remote 名为 `openlist`，类型为 WebDAV，指向 OpenList 服务）。
3. **首次配置目录映射**：软件默认不预置任何备份目录映射，首次使用必须打开控制面板「配置」添加「本地目录 → 云端目录」映射并保存；未配置映射前不会执行备份，也不会触发定时任务。
4. **环境自检提示**：控制面板会自动检测 OpenList 是否安装、是否运行以及是否已配置存储——未安装 OpenList、OpenList 未运行、已安装但尚未配置存储时都会在首页与配置弹窗给出对应提示。
5. **安装界面说明**：FPK 安装向导（`wizard/install`）会明确列出上述环境要求，需勾选确认后才能继续安装。

## 功能特性

- **多条目录映射**：可配置多组「本地目录 → 云端目录」，逐条启用/停用，备份时按顺序执行。
- **定时 + 手动备份**：每天指定时间（北京时间）自动执行，也可在面板一键「立即备份」。
- **全类型文件备份**：照片、视频、文档、压缩包等所有文件均可备份，不限文件类型；采用增量且只增不删策略（`rclone copy --size-only`），只上传新增或大小变化的文件，不删除云端已有文件，即使 NAS 硬盘突然损坏也能从云端找回重要资料。
- **断点续传**：暂停/停止会优雅中止当前 rclone 进程（SIGINT），已传完的文件下次自动跳过。
- **实时面板**：本次进度、剩余文件数与大小、实时速率、预计剩余时间、上传速度趋势图、最近备份记录与运行日志。
- **企微通知**：可配置企业微信机器人 Webhook，备份失败/完成时推送提醒。
- **软件更新**：每次打开软件时检测一次 GitHub Release，发现新版本后自动下载 `.fpk`、校验 `.sha256`，在空闲时通过 fnOS 应用中心接口完成升级（不会打断正在进行的备份）；版本号与检测结果显示在首页右上角「配置」按钮左侧。
- **目录选择器**：本地与云端目录均在弹窗内可视化选择，无需手输路径。

## 安装

从 [Releases](https://github.com/xandy0209/FnCloudBackup/releases) 下载最新的 `FnCloudBackup-<版本>.fpk`，在 fnOS 应用中心选择「手动安装」安装；或在 NAS 宿主机上执行：

```bash
/usr/trim/bin/appcenter-cli install-fpk /path/to/FnCloudBackup-1.3.0.fpk
```

> 从旧版 `fnphoto-backup`（≤ v1.2.2）迁移：应用标识已更名为 `FnCloudBackup`，需先卸载旧应用再安装本版本。数据目录 `/vol1/1000/dockers/rclone-photo-backup` 会保留，已有目录映射、已同步清单与备份记录不受影响。

应用数据保存在 `/vol1/1000/dockers/rclone-photo-backup`（可在启动参数 `--data-dir` 中修改）：

| 文件/目录 | 说明 |
| --- | --- |
| `app-config.json` | 应用配置（目录映射、定时、并发、Webhook、自动更新开关等） |
| `pb.db` | SQLite 数据库（已同步清单、备份记录、速率采样） |
| `rclone.conf` | 云端 remote 配置（OpenList WebDAV 或其他 rclone 支持的存储），需用户自行准备 |
| `logs/` | 运行日志 |
| `updates/` | 自动更新下载的安装包与安装日志 |
| `update-state.json` | 最近检查/安装记录 |
| `update-pending.json` | 升级进行中的标记文件，新版本启动后据此确认升级结果 |

## 使用

打开桌面图标进入控制面板：

- 顶部：状态胶囊、`立即备份` / `暂停` / `停止`、版本号与更新检测结果、`配置`。
- 首页：传输概览、上传速度趋势、正在传输、最近备份记录、运行日志。
- `配置` 弹窗内分三个区域，各自独立保存：
  1. **备份目录映射**：首次使用默认为空，需添加/保存映射后才能开始备份；支持添加/删除/启用多条映射，配置本地目录与云端目录。
  2. **定时与设置**：每日定时开关与时间、并发传输数、失败通知 Webhook。
  3. **软件更新**：自动更新开关、当前版本、`检查更新`、新版本说明、`立即更新`、上次检查/安装结果。

## 软件更新说明

- 每次打开软件（加载控制面板）时检测一次 `https://api.github.com/repos/xandy0209/FnCloudBackup/releases/latest`，不再在后台每 6 小时轮询；配置弹窗内仍可随时手动点击「检查更新」。
- 首页顶部「配置」按钮左侧显示当前版本号，自动检测结果（`检测更新中…` / `已是最新版本` / `发现新版本 vX.Y.Z` / `检测更新失败`）也显示在该处，点击可打开配置弹窗查看更新详情。
- 仅当 Release 标签（`vX.Y.Z`）高于当前版本、且同时包含 `FnCloudBackup-<版本>.fpk` 与对应的 `.sha256` 文件时才会安装。
- 下载后校验 sha256，校验失败不会执行安装；安装前会等待备份任务空闲。
- 通过 fnOS 应用中心守护进程的本地 RPC（unix socket `/run/com.trim.app.center.sock`）升级：`/rpc/v1/download/task` 解包本地 `.fpk` → `/rpc/v1/update/info` 校验升级信息 → `/rpc/v1/update/task` 启动升级（携带 `packageVerification.fingerprint` 作为 `signatureConfirmation`）。应用中心会停止旧版本并启动新版本；新版本启动时根据 `update-pending.json` 确认升级结果并写入历史记录。
- 注：`appcenter-cli install-fpk` 只能全新安装，对已安装应用会返回 code `10236`，无法用于升级。
- 可在配置弹窗关闭「自动更新」，关闭后仍可手动点击「检查更新」。安装过程中应用会重启。
- 更新失败会回写错误原因并自动退避重试；手动更新可随时重试。

### 发布新版本（维护者）

1. 修改 `src/backend/pb_server.py` 的 `APP_VERSION`，构建安装包：
   ```bash
   python3 tools/build_fpk.py X.Y.Z
   ```
2. 生成 `dist/FnCloudBackup-X.Y.Z.fpk` 与 `dist/FnCloudBackup-X.Y.Z.fpk.sha256`。
3. 创建 GitHub Release，标签为 `vX.Y.Z`，上传上述两个文件作为 Release Assets（文件名必须与版本号一致）。

## 环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `PB_UPDATE_REPO` | `xandy0209/FnCloudBackup` | 检查更新的 GitHub 仓库 |
| `PB_UPDATE_API_BASE` | `https://api.github.com` | GitHub API 地址（可指向镜像/代理） |
| `PB_APPCENTER_SOCK` | `/run/com.trim.app.center.sock` | fnOS 应用中心守护进程 unix socket（本地 fpk 升级 RPC） |
| `PB_UPDATE_RESTART_WAIT` | `30` | 升级任务提交后等待应用被重启的时间（秒） |
| `PB_UPDATE_RPC_TIMEOUT` | `15` | 单次应用中心 RPC 请求超时（秒） |
| `PB_UPDATE_PREPARE_TIMEOUT` | `180` | 应用中心解包本地 `.fpk` 的等待超时（秒） |
| `PB_OPENLIST_HTTP_PORT` | `5244` | 检测 OpenList 服务时探测的本机端口 |
| `PB_ENV_CHECK_SECS` | `10` | OpenList 环境自检结果缓存时间（秒） |
| `PB_SCHEDULER_TICK_SECS` | `10` | 定时任务检查间隔（秒） |
| `PB_DOCKER_BIN` | 自动查找 `docker` | 指定 docker 可执行文件路径（测试/自定义环境） |

## 开发与测试

纯 Python 3 标准库实现，无第三方运行时依赖。

```bash
python3 tests/test_backend.py    # 后端端到端（mock rclone）
python3 tests/test_misc.py       # 定时/暂停/优雅退出
python3 tests/test_mappings.py   # 多目录映射
python3 tests/test_update.py     # 自动更新（mock GitHub + 假 fnOS 应用中心 RPC）
python3 tests/test_env.py        # 默认空映射、环境自检（假 docker / OpenList）与调度保护
python3 tests/visual_maps.py     # UI 端到端（Playwright）
```

## 目录结构

```
src/backend/pb_server.py    后端服务（rclone 调度、扫描、sqlite、HTTP API、软件更新）
src/backend/panel.html      控制面板单页
src/ui/gw_proxy.py          面板反向代理
src/cmd/                    应用生命周期脚本（main/install/upgrade/...）
src/config/                 权限与资源配置
src/wizard/                 安装向导（install：环境要求与使用说明）
tools/build_fpk.py          fpk 打包脚本
tests/                      自动化测试
```
