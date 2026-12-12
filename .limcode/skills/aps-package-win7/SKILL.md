---
name: aps-package-win7
description: 按明确的 APS Win7 打包或交付验收请求，构建含主程序与 Chrome109 的绿色便携 ZIP 并验证产物。仅讨论 Win7、浏览器版本或交付口径不触发构建。
---

# APS 打包（Win7 绿色便携版 + 冷启动验收）

## Quick start

- 一键打包：`build_win7_portable.bat`，或 `powershell -NoProfile -ExecutionPolicy Bypass -File .limcode/skills/aps-package-win7/scripts/package_win7.ps1`
- 唯一正式产物：`dist/APS_Portable_Win7_x64.zip`
- `build_win7_portable.bat` 与 `package_win7.ps1` 均不接受任何命令行参数，误传参数直接报错并返回退出码 `2`。

## 适用范围

用户明确要求 APS 打包、出包或交付验收时使用；只读检查交付配置时只读取相关文件，不运行构建。本仓仅保留绿色便携版唯一交付路线。已授权的打包与必要验收连续完成，不另行增加固定确认。

## 硬性前置条件（必须检查）

- 主程序前置：Win7 SP1 x64、Python 3.8 x64、PyInstaller 4.10、Windows PowerShell 5.1；构建依赖使用 `requirements-win7-build.txt` 单独锁定，不安装 `requirements-dev.txt`。联网准备机执行 `python scripts/prepare_win7_offline.py download`（离线材料含 SQLite 官方 3.35.5 x64 DLL 包），将 `offline/win7/` 和源码一起带到现场，执行 `setup_win7_build.bat`。
- SQLite 必须带 JSON1：Python 3.8.10 Windows 安装器自带的 SQLite 缺 JSON1。`setup_win7_build.bat` 用 `prepare_win7_offline.py stage-sqlite` 把官方 `sqlite3.dll` 与基础 `_sqlite3.pyd` 装进 `.venv-win7-build\DLLs\`；`check_win7_build.py` 实跑 `json_each` / `json_extract` 探针，并核对构建解释器是该隔离环境、两个 SQLite 二进制都从它加载。构建入口一律按绝对路径使用 `.venv-win7-build\Scripts\python.exe`。
- 离线 Chrome109 前置（便携版硬依赖，更换浏览器来源时先核对解压目录内 `chrome.exe` 与 `locales/zh-CN.pak`、`locales/en-US.pak` 结构完整）：
  - 优先：`tools/Chrome.109.0.5414.120.x64/chrome.exe` 已存在
  - 或：`tools/ungoogled-chromium_109*.zip` 已存在（`scripts/package_win7.ps1` 会自动解压并整理到上述路径）
- Windows PowerShell 5.1 编码：Windows PowerShell 5.1 对 UTF-8 无 BOM + 非 ASCII 脚本会报 `ParserError`；`scripts/package_win7.ps1` 保持 **ASCII-only** 与 LF，控制台和原生命令输出明确指定 UTF-8，含空格参数显式带引号。禁止用升级 PowerShell 7 解决本项目兼容问题。
- 版本与参数守卫：脚本不写 `#Requires`，入口第一句用 PowerShell 2.0 也能解析的写法检查 `$PSVersionTable.PSVersion`，低于 5.1 时写 stderr 并返回 `2`；紧接着检查 `$args.Count -gt 0`，拒绝任意多余参数并返回 `2`。`build_win7_portable.bat` 用 `-Command` 包装透传真实退出码。验收以退出码和当次生成的 ZIP 为准。

## 工作流（给 Agent 的执行指引）

### 0) 端口与环境变量

- 默认优先用 5000；如出现 `WinError 10013` 或现场端口冲突，改用其它端口
- 通过环境变量覆盖：`APS_HOST` / `APS_PORT`

### 1) 构建绿色便携版（唯一打包链路）

按以下固定顺序执行：

- 准备离线 Chrome109 源目录（`Initialize-OfflineChrome109`）
- 调用 `build_win7_onedir.bat` 构建裸 `onedir`（含 PyInstaller 打包与 SQLite JSON1 核验）
- 将裁剪后的 Chrome109 载荷复制到 `dist/<主程序目录>/tools/chrome109`（`New-ChromeRuntimePayload`，仅保留 `zh-CN.pak`/`en-US.pak`，剔除 PWA/通知/更新辅助程序）
- 调用 `scripts/portable_release.py prepare` 统一投放便携启动器（`启动_排产系统_Chrome.bat`、`aps-launcher.ps1`）、带 BOM 的中文说明（`README_PORTABLE.txt`、`WIN7_ACCEPTANCE.txt`）与便携标记 `aps-portable.txt`
- 运行 `validate_dist_exe.py`，确认数据库和日志都在当前便携目录的 `user-data/`，并实读一次值班台接口
- 在含中文、空格路径的临时目录执行浏览器最小冒烟（`Invoke-ChromeRuntimeSmoke`）
- 调用 `scripts/portable_release.py archive` 生成 `dist/APS_Portable_Win7_x64.zip` 并校验完整性；拒绝夹带任何业务库、日志、备份或浏览器配置
- 没有 Windows 真机证据时，只能报告实际完成的静态或局部验证，不能写 EXE / PowerShell 5.1 已通过

### 2) 交付口径

- 对外正式交付：`APS_Portable_Win7_x64.zip`（以及基于同一准备载荷生成的 80 MB 标准分包与直解分包）；解压到可写本机目录后双击启动，无需管理员权限或系统级配置。
- 便携标记 `aps-portable.txt` 必须保留；全部持久数据固定位于 `user-data/`，外部 `APS_*` 环境变量不得改写便携数据位置。程序只接收与自己同一数据库结构版本（`core/infrastructure/migration_state.py` 的 `CURRENT_SCHEMA_VERSION`，交付说明不手抄版本号）且结构一致的库与备份（启动阶段直连旧版或新版库拒绝启动，主程序退出码 `14`、便携启动器 BAT/`Start.cmd` 返回 `6`，并在 `launcher.log` 与 `aps_launch_error.txt` 直接写出 `SchemaVersion` 版本不兼容提示；系统管理 → 备份恢复选入旧版或新版备份时原数据库没有改动，软件不停机，界面返回 409 `backup_version_incompatible` 并直接展示写明两边版本号的中文提示，详细 `SchemaVersion` 原因写入服务端日志；无法读取、文件损坏或结构不完整仍返回 409 `backup_integrity_failed`）；换新版本程序时旧目录原样保留备查，新便携包首次启动建立空库、不自动迁移或清理旧数据，版本不同时按说明书「换到新库」列导入资料，用户步骤以 `assets/README_PORTABLE.txt` 为准。
- 开发用裸 `onedir`：仅 `build_win7_onedir.bat` 产物，用于主 EXE 与 `validate_dist_exe.py` 冷启动验收，不含便携启动器与内置浏览器运行时。

### 3) 冷启动验收（强制）

- 运行：`.venv-win7-build\Scripts\python.exe validate_dist_exe.py "<dist 下主 exe 路径>"`
- 目标：能启动 + 关键页面 200 + `GET /api/workbench/v1/dashboard` 真实读出业务数据（分析无错误、六类分类齐全）
- 备注：该验收只验证主程序，不依赖浏览器进程

## 额外资料

- 当前便携交付、分包方式、编码文档来源和真机验收见仓库根目录 `DELIVERY_WIN7.md`。
