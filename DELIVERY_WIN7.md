# Win7 离线交付

默认交付 `dist/APS_Portable_Win7_x64.zip`。将整个 `APS_Portable/` 解压到本机可写的新目录，双击 `启动_排产系统_Chrome.bat`。目标机无需安装 Python、Go 或浏览器。操作说明见[随包说明](assets/README_PORTABLE.txt)。

## 从源码打包

1. 联网准备机用 Python 3.8 或以上版本依次运行 `python scripts/prepare_win7_offline.py download` 和 `python scripts/prepare_win7_offline.py verify`。把源码与整个 `offline/win7/` 按原目录关系带到打包机。材料见[离线清单](packaging/win7/offline-manifest.json)。
2. **另备兼容 Win7 的 Go 1.27 工具链**。在打包机把 `APS_GO_WIN7_BIN` 指向它的 `go.exe`。未指定时脚本从 PATH 查找，须确认实际选中的工具链支持 Win7。
3. 打包机使用 Win7 SP1 x64、Windows PowerShell 5.1 和 Python 3.8.10 x64。可用 `offline\win7\installers\python-3.8.10-amd64.exe` 安装 Python。新开命令窗口，进入源码根目录。
4. 执行 `setup_win7_build.bat`，成功后执行 `build_win7_portable.bat`。前者创建 `.venv-win7-build`，离线安装依赖并装配带 JSON1 的 SQLite 3.35.5。后者重建构建目录，组装浏览器、求解器和启动器，冷启动检查后生成 ZIP。

只跑 `build_win7_onedir.bat` 会缺少便携启动器和内置浏览器。交付前确认成品内含 `aps-portable.txt`、`aps-launcher.ps1`、`tools/chrome109/`、`tools/solver/aps-solver.exe`。默认包不能混入运行数据。中文文件名乱码时用 PowerShell 5.1 的 `Expand-Archive` 重新解压到空目录。

## 单个交付文件须小于 80,000,000 字节时

- **含标准 Chrome 109**。在新空目录用 7-Zip 将 `APS_Portable/` 制成连续的 `APS_Portable.7z.001` 等分卷。执行 `python -m scripts.portable_delivery PAYLOAD VOLUMES SEVENZIP OUTPUT`，依次传入便携目录、分卷目录、含 `x64/7za.exe`、`License.txt` 和 `readme.txt` 的 7-Zip 工具目录，以及尚未创建的输出目录。目标机把全部编号 ZIP 放在一起，只解压第一个，执行 `Install.cmd`，完成后运行 `Application/Start.cmd`。
- **直接解压并带初始库**。执行 `python -m scripts.ready_portable_delivery PAYLOAD DATABASE README OUTPUT`。每个原文件单独压缩后都必须低于上限，标准 Chrome 的 `chrome.dll` 超限，应走上面的分卷方式。初始库须通过 `admit_backup`。说明文件要与数据一致，[演示说明](assets/README_READY.txt)只适用于五分厂演示库。将全部 ZIP 解压到同一目录，运行 `APS/Start.cmd`。

## 停机、换版与恢复

便携数据随目录走。数据库在 `user-data/db/aps.db`，备份在 `user-data/backups/`。搬迁前在运行目录打开 cmd，执行以下命令，确认 `ERRORLEVEL` 为 0 后再复制整个目录。直解带库版把程序名换成 `APS.exe`。

```bat
start /wait "" ".\排产系统.exe" --runtime-stop . --stop-aps-chrome
echo %ERRORLEVEL%
```

升级时保留旧目录，新包在新目录首次启动。数据库版本以 `core/infrastructure/migration_state.py` 为准。

- **同版本且结构一致**。把原名为 `aps_backup_*.db` 的备份复制到新包备份目录，在系统管理的备份恢复页刷新、选中并恢复。成功或已回滚到保护副本后，按提示退出整个软件再启动。
- **版本不同**。保留旧程序查历史。按[说明书](static/docs/scheduler_manual.md)中“换到新库”一列导出可转移的资料，在新库导入。正式计划、运行记录、报工和外协登记留在旧库。不要覆盖新包数据目录，程序不自动迁移。
- **恢复被拒绝**。`backup_version_incompatible` 表示版本不符，`backup_integrity_failed` 表示文件损坏、不可读或结构不符。两种情况都不覆盖当前库。

## 实机验收

启动失败先看 `user-data/logs/launcher.log` 和同目录的 `aps_launch_error.txt`。保留运行锁。按[验收表](assets/WIN7_ACCEPTANCE.txt)在未装 Python 的 Win7 目标机断网测试中文和空格路径、重复启动、排产与采用、甘特图、报工、导出、恢复、停机和整目录搬迁。记录当前成品实测结果。
