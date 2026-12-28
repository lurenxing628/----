# Win7 离线交付

默认交付 `dist/APS_Portable_Win7_x64.zip`。将整个 `APS_Portable/` 解压到本机可写的新目录，双击 `启动_排产系统_Chrome.bat`。目标机无需安装 Python、Go 或浏览器。操作说明见[随包说明](assets/README_PORTABLE.txt)。

## 从源码打包

1. 联网准备机用 Python 3.8 或以上版本依次运行 `python scripts/prepare_win7_offline.py download` 和 `python scripts/prepare_win7_offline.py verify`。把源码与整个 `offline/win7/` 按原目录关系带到打包机。材料见[离线清单](packaging/win7/offline-manifest.json)。
2. **另备兼容 Win7 的 Go 1.27 工具链**。在打包机把 `APS_GO_WIN7_BIN` 指向它的 `go.exe`。未指定时脚本从 PATH 查找，须确认实际选中的工具链支持 Win7。
3. 打包机使用 Win7 SP1 x64、Windows PowerShell 5.1 和 Python 3.8.10 x64。可用 `offline\win7\installers\python-3.8.10-amd64.exe` 安装 Python。新开命令窗口，进入源码根目录。
4. 执行 `setup_win7_build.bat`，成功后执行 `build_win7_portable.bat`。前者创建 `.venv-win7-build`，离线安装依赖并装配带 JSON1 的 SQLite 3.35.5。后者重建构建目录，组装浏览器、求解器和启动器，冷启动检查后生成 ZIP。

只跑 `build_win7_onedir.bat` 会缺少便携启动器和内置浏览器。交付前确认成品内含 `aps-portable.txt`、`aps-launcher.ps1`、`tools/chrome109/`、`tools/solver/aps-solver.exe`。默认包不能混入运行数据。中文文件名乱码时用 PowerShell 5.1 的 `Expand-Archive` 重新解压到空目录。

## 单个交付文件须小于 80,000,000 字节时

- **单源流式双卷切包**。直接以空白便携包 `dist/APS_Portable_Win7_x64.zip` 为唯一输入，执行 `python -m scripts.portable_delivery dist/APS_Portable_Win7_x64.zip SEVENZIP OUTPUT`，依次传入空白便携 ZIP、含 `x64/7za.exe`、`License.txt` 和 `readme.txt` 的 7-Zip 工具目录，以及尚未创建的输出目录。脚本按精确帧长流式切分为多个小于 `80,000,000` 字节的编号 ZIP（默认 2 卷）。目标机把全部编号 ZIP 放在同一目录，解压第 1 卷后双击 `Install.cmd`，完成后运行 `Application/Start.cmd`。
- **预置或迁移同版现场业务库**。导出同版本无 WAL 单文件快照 `aps_backup_*.db`：既可随分卷 ZIP 放在同一目录，由 `Install.cmd` 识别 SQLite 文件头并核对复制长度后自动拷入 `Application/APS_Portable/user-data/backups/`（文件完整性、数据库版本与表结构核验在「备份恢复」执行恢复或通过「导入本地备份」上传时进行）；也可在软件启动后打开工作台「系统管理 → 备份恢复」，点击「导入本地备份」上传 `.db` 文件，通过完整性、版本与表结构核验后选中恢复并点击一键重启服务重新进入。

## 停机、换版与恢复

便携数据随目录走。正式数据库在 `user-data/db/aps.db`，备份在 `user-data/backups/`。搬迁前在 `APS_Portable` 目录打开 cmd，停机前先确认当前运行的是正式数据还是分卷部署的复杂样例：

- **正式数据实例**（单包便携或分卷正式模式）：执行以下命令（`--runtime-stop` 后的路径也可用 `".\user-data\logs"`）：

```bat
start /wait "" ".\排产系统.exe" --runtime-stop . --stop-aps-chrome
echo %ERRORLEVEL%
```

- **分卷部署的复杂样例模式**：停机搬迁时直接将上面命令中 `--runtime-stop` 后的路径改为 `"..\sample-context\user-data\logs"`（否则 `--runtime-stop .` 返回 `0` 时独立样例实例仍在运行）；若先运行了上级 `SampleOff.cmd`，它会切回并自动启动正式数据实例，搬迁前仍须再执行一次正式实例的 `--runtime-stop . --stop-aps-chrome` 并确认 `ERRORLEVEL` 为 `0`。

确认目标实例的 `ERRORLEVEL` 为 `0` 后再复制目录：单包部署或仅迁移正式程序与正式数据时，复制整个 `APS_Portable` 目录；分卷部署如需连同外层启动脚本及 `sample-context` 样例数据一并保留，复制整个外层 `Application` 目录。

升级时保留旧目录，新包在新目录首次启动。数据库版本以 `core/infrastructure/migration_state.py` 为准。

- **同版本且结构一致**。将原名为 `aps_backup_*.db` 的备份随分卷放置，由 `Install.cmd` 识别 SQLite 文件头并核对复制长度后自动拷入，或在「系统管理 → 备份恢复」页点击「导入本地备份」上传（若手工复制到 `user-data/backups/` 后刷新，须保持小写标准文件名 `aps_backup_*.db`，已改名或大写后缀的 `.db` 文件请直接用页面「导入本地备份」上传）；文件完整性、数据库版本与表结构核验在恢复或上传时进行，通过后选中并恢复。恢复成功或已回滚到保护副本后，直接点击页面「立即重启服务并重新进入」（或双击 `Start.cmd` 自动重启重进）。
- **版本不同**。保留旧程序查历史。按[说明书](static/docs/scheduler_manual.md)中“换到新库”一列导出可转移的资料，在新库导入。正式计划、运行记录、报工和外协登记留在旧库。不要覆盖新包数据目录，程序不自动迁移。
- **恢复被拒绝**。`backup_version_incompatible` 表示版本不符，`backup_integrity_failed` 表示文件损坏、不可读或结构不符。两种情况都不覆盖当前库。

## 实机验收

启动失败先看 `user-data/logs/launcher.log` 和同目录的 `aps_launch_error.txt`。保留运行锁。按[验收表](assets/WIN7_ACCEPTANCE.txt)在未装 Python 的 Win7 目标机断网测试中文和空格路径、重复启动、排产与采用、甘特图、报工、导出、恢复、停机和整目录搬迁。记录当前成品实测结果。
