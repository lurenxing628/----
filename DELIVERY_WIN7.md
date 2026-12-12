# Win7 绿色便携版交付

默认交付 `APS_Portable_Win7_x64.zip`：完整解压后，双击 `启动_排产系统_Chrome.bat` 即可使用。主程序、Python 运行时和 APS 专用 Chrome109 都在包内，目标机不需要安装这些组件，也不需要管理员安装或区分本地账户与域账户。

需要每个交付文件都小于 80 MB（严格小于 80,000,000 字节）时，有两条互相独立的分包交付链，按载荷选用：

- **标准分包（含 Chrome109，`scripts/portable_delivery.py`）**：内置 Chrome109 的 `chrome.dll` 单独 ZIP 压缩后仍约 85.3 MB，超过上限，所以先**新建一个全新的空输出目录**，用 7-Zip 把便携目录压成连续分卷 `APS_Portable.7z.001`、`APS_Portable.7z.002`…（严禁复用留有旧分卷的目录，避免上次构建残留尾卷混入本次打包），再由脚本先执行与单 ZIP/直解分包同源的便携目录准入（含当前程序的 `schema.sql`、`aps-portable.txt` 便携标记、禁带运行态根目录含 `user-data` 与 `sample-context`），并核验 7z 归档头与真实解压结果（拦截尾卷/尾随数据告警，核对 `APS_Portable/` 的目录集合、相对路径与逐文件字节同源一致、拦截空 `user-data/` 等违规目录）后，才封装成编号外层 ZIP：第 1 包带部署脚本（`Install.cmd` / `Install.ps1`）、随包 `7za.exe` 和文件清单，其后每包装一个分卷。目标机把全部编号 ZIP 放在同一目录，只解压第 1 包并运行其中的 `Install.cmd`（调用现行 `Install.ps1`，兼容 Win7 自带 PowerShell 2.0；下文 PowerShell 5.1 要求适用于原构建流水线）：
  1. **前置目录与归档准入**：`-VerifyOnly` 与正式安装均先检查 `support.csv` / `parts.csv`、从编号外层 ZIP 补齐缺失的后续 `.7z.00N` 分卷（在安装根目录 `_p.<8hex>` 暂存目录通过 `7za.exe x` 解压校验 CRC 并核对分卷字节数后移入），并校验 `files.csv` 清单合法性（必含 `aps-portable.txt` / `schema.sql` / `aps-launcher.ps1` 与唯一顶层启动 `.bat`，并拦截违规运行态目录）；在此之上，`-VerifyOnly` 校验模式豁免对已存在目标目录的限制，专门执行 `7za.exe l -slt -sccUTF-8` 核验归档目录与文件清单匹配 `files.csv` 并执行 `7za.exe t` 完整归档完整性测试（两者均拦截 `WARNINGS:` / `There are data after the end of archive` 尾卷告警；该 `7za l` / `7za t` 仅属 `-VerifyOnly` 校验模式，非正式安装共用步骤），正式安装则要求目标目录不存在（全新空目录，已存在目录一律拒绝且不覆写），随后直接进入同卷暂存解压并逐项核验落盘文件；
  2. **同卷暂存解压与原子迁入**：正式安装先在目标目录同卷建立 `_i.<8hex>` 独立暂存目录，在 `7za.exe x` 解压过程中完成全归档 CRC 校验并拦截 `WARNINGS:` / `There are data after the end of archive` 尾卷告警（拒绝混入清单外的残留分卷），再对落盘目录与文件逐项核验（匹配 `files.csv`、拒绝符号链接与违规运行态目录），全部通过后再原子移入新的 `Application` 目录（中途失败不留半截 `Application`，支持原地重试；清理 `_p.<8hex>` / `_i.<8hex>` 暂存目录若遇文件占用或权限异常，会输出 `Cleanup warning` 告警供人工清理，而非无条件静默完成；安装后拉起 Explorer 失败仅作非致命提示，不改写安装成功结果）；
  3. **启动与数据**：部署完成后运行 `Application/Start.cmd`。首次启动建立空库；需要带同一数据库版本的业务数据时，按下文「升级、搬迁与旧安装数据」处理。
- **直解分包带初始库（`scripts/ready_portable_delivery.py`）**：`python -m scripts.ready_portable_delivery PAYLOAD DATABASE README OUTPUT`（`assets/README_READY.txt` 专用于五分厂演示数据集，含 93 批、858 道工序；交付空库或其他业务库时须传入与实际数据一致的说明文件）生成普通 Deflate 编号 ZIP 组，不带 `Install.cmd`、`7za.exe`，载荷里出现这类旧部署文件或 `.7z` 分卷即拒绝。每个原文件先单独压缩实测，任何一个达到上限就拒绝出包；标准 Chrome109 的 `chrome.dll` 过不了这一关，所以这条链只适用于每个文件单独压缩后都小于上限的载荷。包内根目录是 `APS/`，主程序改名为 `APS.exe`，启动入口改名为 `Start.cmd`，初始库放在 `APS/user-data/db/aps.db`。目标机把全部编号 ZIP 直接解压到同一目录，再运行 `APS/Start.cmd`。

两个脚本的 `--name` 都在读取载荷之前，按生成的编号 ZIP 名（`<name>_01.zip` 起）核对 Win32 合法性：拒绝控制字符、`<>:"/\|?*`，以及第一个点之前的主名是 `CON`、`PRN`、`AUX`、`NUL`、`COM1`～`COM9`、`LPT1`～`LPT9` 的名字（例如 `CON.v1` 被拒，`CON` 生成 `CON_01.zip` 可用）。`ready_portable_delivery.py` 随包的初始库按系统维护恢复同一条准入（`admit_backup`）只读核验，必须是当前数据库结构版本且结构完整的库（无表、0 字节、版本不同或结构残缺的无效库直接拒绝出包；已初始化且结构完整的当前版本空业务库允许通过），核验通过后从该只读连接复制一份一致的 SQLite 快照打入压缩包。

> **历史基线归档说明**：[2026-09-28 用户交付记录](.codestable/audits/2026-09-28-win7-user-delivery.md)、[2026-10-07 用户交付记录](.codestable/audits/2026-10-07-win7-user-delivery.md) 及 [2026-10-07 实机验收](.codestable/audits/2026-10-07-win7-latest-native-acceptance.md) 属于旧版 Schema 与旧版打包/安装脚本阶段的历史实机基线归档，仅作演进备查，**不代表**当前交付包与现行 `Install.ps1`（前置目录与归档准入 + 同卷暂存原子迁入）的实机终验结果。

## 使用与数据位置

解压到当前账户可读写的本机目录，例如 `D:\APS`。不要在 ZIP 内直接启动，也不要放到当前账户不可写的 `Program Files`。Windows 文件夹权限仍然生效；同一目录供其他账户使用时，也须允许其读写。

也可以直接把完整便携构建流程（`build_win7_portable.bat`）装配完成的整个 `dist/排产系统/` 便携产物目录复制到目标机，确保其中已包含 `tools/chrome109/`、便携启动器（`启动_排产系统_Chrome.bat`、`aps-launcher.ps1`）与 `aps-portable.txt` 便携标记；仅执行 `build_win7_onedir.bat` 得到的裸主程序目录不含便携启动器和内置浏览器，不能直接当作便携包交付。

如果解压后的中文文件名异常，可在 ZIP 所在目录打开 Windows PowerShell 5.1，解压到一个新的可写目录：

```powershell
Expand-Archive -LiteralPath '.\APS_Portable_Win7_x64.zip' -DestinationPath 'D:\APS_new'
```

本包采用 ZIP 标准的 UTF-8 文件名；PowerShell 5.1 的解压接口支持该编码。微软曾记录 Win7 自带解压组件的文件名乱码问题，因此不能把旧系统解压器的行为当作已验收。[Expand-Archive 5.1](https://learn.microsoft.com/en-us/powershell/module/microsoft.powershell.archive/expand-archive?view=powershell-5.1) · [Win7 解压组件问题](https://support.microsoft.com/en-us/topic/japanese-characters-in-file-names-are-displayed-as-garbled-text-after-you-decompress-a-zip-file-in-windows-7-or-in-windows-server-2008-r2-a8dab642-4dc7-0872-4ee7-86cfd430a929)

```text
APS_Portable/
  启动_排产系统_Chrome.bat    日常启动入口
  aps-launcher.ps1           启动控制脚本，与 BAT 一起保留
  排产系统.exe              后台服务
  aps-portable.txt           便携标记，必须保留
  README_PORTABLE.txt        随包使用说明
  WIN7_ACCEPTANCE.txt        实机逐项验收及结果记录表
  tools/chrome109/           专用浏览器
  static/、templates/…      程序资源
  user-data/                首次启动自动生成
    db/aps.db               业务数据库
    backups/                备份
    logs/                   日志、密钥和运行状态
    templates_excel/        运行时的 Excel 目录（随包不带示例，模板由工作台现生成）
    chrome109_profile/      APS 浏览器配置
```

程序检测到 `aps-portable.txt` 后，数据库、日志、备份、模板和浏览器配置固定随目录走。旧安装注册表、`ProgramData`、`LOCALAPPDATA` 及 `APS_*` 数据路径覆盖不会把便携版引向其他目录；启动器只使用包内浏览器。路径不可写时明确失败，不换地方建库。

同一份数据一次只允许一个实例使用；重复启动和另一账户占用时仍执行现有的运行锁保护。正常退出时，在当前运行实例的便携目录打开命令窗口执行停机命令——单 ZIP 与标准分包执行 `start /wait "" ".\排产系统.exe" --runtime-stop . --stop-aps-chrome`，直解分包执行 `start /wait "" ".\APS.exe" --runtime-stop . --stop-aps-chrome`——并确认 `%ERRORLEVEL%` 为 `0` 后，再复制、移动、升级或拔出存储设备（只关闭浏览器窗口不代表后台服务已退出）。专用浏览器只用于本机 APS 页面。

启动 BAT 只调用一次 Windows PowerShell；日志、实例身份核对和健康轮询都在该进程内完成。就绪等待按实际经过时间限制为 45 秒，`launcher.log` 中的 `elapsed_ms` 可用于区分服务就绪与浏览器打开阶段。更新启动器时必须同时替换 BAT 和 `aps-launcher.ps1`，不能只拷贝其中一个。日志仍为 UTF-8，运行目录可含中文、空格和 `!`。

## 构建

打包机基线：**Win7 SP1 x64、Python 3.8.x x64、PyInstaller 4.10、Windows PowerShell 5.1**。目标机按本次确认的 Windows PowerShell 5.1 环境使用，不依赖 PowerShell 7。

### 联网准备机

先用 Python 3.8 或以上版本执行 `python scripts/prepare_win7_offline.py download`，再执行 `python scripts/prepare_win7_offline.py verify`。支持在 Windows / macOS / Linux 准备材料，下载不会安装或执行第三方程序。

文件保存到 `offline/win7/`，包括 Python 3.8.10 x64 离线安装器、22 个运行及打包 wheel、ungoogled-chromium 109.0.5414.120-1.1 x64 ZIP，以及 SQLite 官方 3.35.5 x64 DLL 包 `sqlite-dll-win64-x64-3350500.zip`。下载器通过 HTTPS 获取，校验清单相对路径和输出目录边界，逐文件检查普通文件、符号链接状态及清单记录的大小；已有文件通过检查后直接复用，检查失败时停止并保留原文件。完整版本、路径和来源见 [`packaging/win7/offline-manifest.json`](packaging/win7/offline-manifest.json)。

来源：[Python 官方发行页](https://www.python.org/downloads/release/python-3810/)、[PyInstaller 4.10 / PyPI](https://pypi.org/project/pyinstaller/4.10/)、[Chromium 发布仓库](https://github.com/ungoogled-software/ungoogled-chromium-windows/releases/tag/109.0.5414.120-1.1)、[SQLite 3.35.5 官方下载](https://www.sqlite.org/2021/sqlite-dll-win64-x64-3350500.zip)。运行依赖沿用当前项目版本，完整构建依赖固定在 `requirements-win7-build.txt`，仍须经 Win7 冷启动验收。

将源码和整个 `offline/win7/` 一起带到现场，保持目录关系。大型第三方文件不进 Git；只拿 GitHub 源码不能离线打包。**这些是构建材料，不是已经完成的便携 EXE。**

### Win7 打包机

先确认 Win7 SP1 x64 和 PowerShell 5.1 已就绪。没有 Python 时，用 `offline\win7\installers\python-3.8.10-amd64.exe` 安装到打包机，确保新命令窗口的 `python` 指向 3.8 x64。脚本不会代装系统更新或修改全局安全策略。

```bat
setup_win7_build.bat
```

该命令核验全部材料，创建 `.venv-win7-build`，离线安装锁定依赖，执行 `prepare_win7_offline.py stage-sqlite` 装配 SQLite，再跑构建预检和 `pip check`，最后把已核验浏览器 ZIP 放到 `tools/`。绿色构建与 onedir 入口都按绝对路径使用此环境的 `python.exe`。不要往这里安装 `requirements-dev.txt`；开发检查继续使用原有 `.venv`。

**SQLite 必须带 JSON1。** 产品 SQL 用 `json_each` 展开编号集合，查询与约束用 `json_extract`；Python 3.8.10 Windows 安装器自带的 SQLite 版本虽是 3.35.5，却没有编译 JSON1。`stage-sqlite` 把官方 DLL 包里的 `sqlite3.dll` 与基础解释器的 `_sqlite3.pyd` 复制到 `.venv-win7-build\DLLs\`，并写入 `_win7_sqlite.pth` 让该目录排在 `sys.path` 最前；PyInstaller 因此把这对文件冻结进成品。不安装、不替换系统或基础 Python 的任何文件。

手工维护时的安装命令：`".venv-win7-build\Scripts\python.exe" -m pip install --no-index --find-links offline\win7\wheels -r requirements-win7-build.txt`。

- 浏览器源目录：`tools\Chrome.109.0.5414.120.x64\chrome.exe`，或离线 `tools\ungoogled-chromium_109*.zip`。
- 默认图分析需要 `networkx==3.1`：由 `setup_win7_build.bat` 离线安装到 `.venv-win7-build`，`build_win7_onedir.bat` 在构建前经 `check_win7_build.py` 核对版本及 `vendor/wheels` 离线轮子，并将其随包打入 `onedir`。
- 不需要 Inno Setup、注册表写入或安装器权限配置。
- 构建预检核对 Win7 SP1、Python 3.8 x64 和全部锁定依赖，在内存库实跑 `json_each` 与 `json_extract` 两个 JSON1 探针函数，并核对当前解释器确是隔离构建环境、`_sqlite3.pyd` 与进程实际加载的 `sqlite3.dll` 都来自该环境的 `DLLs\`；不符合时在清理 `build/dist` 前停止。onedir 完成后再确认 `dist\排产系统\` 里有 `sqlite3.dll` 和 `_sqlite3.pyd`。
- 程序每个进程首次打开数据库前也跑同一 JSON1 探针，缺失时直接拒绝启动服务，不会先建出空库文件。
- 静态资源已经提交，打包不要求 Node.js。已有浏览器源目录优先于 ZIP；验证固定材料时请使用新的源码目录。

仓库根目录执行：

```bat
build_win7_portable.bat
```

在 Windows PowerShell 5.1 里的等价命令（脚本只使用 `.venv-win7-build\Scripts\python.exe`，缺失时提示先运行 `setup_win7_build.bat` 并返回 1）：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .limcode/skills/aps-package-win7/scripts/package_win7.ps1
```

`build_win7_portable.bat` 不接受参数，向调用方原样返回脚本退出码：成功为 0，构建失败为 1，PowerShell 低于 5.1 时打印原因并返回 2（例如 Win7 自带的 2.0）。判断本次是否出包看退出码和当次生成的 ZIP，不能只看目录里有没有同名旧文件。

流程会核对工具链和浏览器源，重新生成 `build/`、`dist/` 中的构建产物，复制裁剪后的 Chrome109、启动器、使用说明和便携标记；随后执行主程序冷启动（`validate_dist_exe.py` 会自行清理本次冷启探针生成的临时运行数据），再在独立临时目录运行浏览器最小冒烟，最后生成 ZIP 并检查完整性（归档阶段若发现任何混入的用户或运行数据会直接拒绝出包，而非冒烟后再统一清理）。不要把生产数据保存在仓库的构建目录里。

输出：`dist/APS_Portable_Win7_x64.zip`。压缩包必须包含一个完整的 `APS_Portable/` 目录。打包器发现数据库、日志、备份或浏览器用户数据混入时会拒绝出包，不会静默删掉这些数据。

单独执行 `build_win7_onedir.bat` 仅生成开发用主程序目录（含 PyInstaller 冻结与 SQLite JSON1 核验，供主程序 EXE 与 `validate_dist_exe.py` 冷启验收使用，不拷贝浏览器启动器）；便携启动器（`启动_排产系统_Chrome.bat`、`aps-launcher.ps1`）、使用说明、验收记录表与 `aps-portable.txt` 统一由 `scripts/portable_release.py prepare` 在便携包组装阶段投放。

## PowerShell 5.1 与中文路径

微软说明：Windows PowerShell 可能把无 BOM 的非 ASCII 脚本按旧 ANSI 代码页解析；5.1 的文件编码默认值也不统一。[字符编码文档](https://learn.microsoft.com/zh-cn/powershell/module/microsoft.powershell.core/about/about_character_encoding?view=powershell-7.5)

- 打包脚本 `package_win7.ps1` 保持纯 ASCII 与 LF。它不写 `#Requires`：PowerShell 2.0 遇到 `#Requires -Version 5.1` 会拒绝执行脚本体，而调用方曾因此收到 0。现在入口第一句用 2.0 也能解析的写法检查 `$PSVersionTable.PSVersion`，低于 5.1 时写出原因并返回 2；BAT 用 `-Command` 包装调用，脚本解析失败也返回非零。不使用 `utf8NoBOM` 编码参数、PowerShell 7 语法或要求升级到 7 的回退方案。
- 控制台、PowerShell 原生命令管道与 Python 输出显式设置 UTF-8；设置作用于本次进程，不改机器或账户的全局配置。
- 启动 `.bat` 保持 ASCII 内容与 CRLF，关闭延迟展开；`aps-launcher.ps1` 保持 ASCII 源码并兼容 Windows PowerShell 2.0，中文路径与 UTF-8 日志在同一 PowerShell 进程内处理。中文使用说明在出包时写成 UTF-8 带 BOM，供 Win7 记事本读取。
- `.gitattributes` 为启动和构建 BAT（含 `setup_win7_build.bat`、`build_win7_onedir.bat`、`build_win7_portable.bat`）固定 `text eol=crlf`，为打包与启动器 PS1 固定 `text eol=lf`，避免 Windows 的 `core.autocrlf` 改变各自的换行约定；不更改用户全局 Git 设置。[Git 换行属性文档](https://git-scm.com/docs/gitattributes)
- 浏览器验收对路径参数显式加双引号，并在含中文、空格的临时目录里执行。微软说明 `Start-Process` 会把参数数组拼为字符串，外层字符串引号不会自动传给子进程。[Start-Process 5.1 文档](https://learn.microsoft.com/en-us/powershell/module/microsoft.powershell.management/start-process?view=powershell-5.1)

5.1 是本次现场基线，不能仅凭“Win7”推断版本；微软将其作为 WMF 5.1 更新提供给 Win7。[微软 WMF 5.1 发布说明](https://devblogs.microsoft.com/powershell/windows-management-framework-wmf-5-1-released/)

## 升级、搬迁与旧安装数据

当前程序的数据库结构版本以 `core/infrastructure/migration_state.py` 的 `CURRENT_SCHEMA_VERSION` 为准，交付文档不手抄版本号。程序启动与系统维护的备份恢复只接收**同一数据库结构版本且同 Schema 结构**（表、列、索引与触发器集合与当前声明完全一致）的库，不执行自动升级迁移：启动阶段直连旧版本库（或更高版本的库）会拒绝启动（主程序退出码 `14`，便携启动器 BAT/`Start.cmd` 返回 `6`），并在启动日志 `launcher.log` 与 `aps_launch_error.txt` 直接写出明确的 `SchemaVersion` 版本不兼容提示；系统管理 → 备份恢复选入旧版或新版备份时原数据库没有改动，软件不停机，界面返回 409 `backup_version_incompatible` 并直接展示写明备份与当前程序各是第几版的中文提示（旧版备份与启动直连旧库共用同一句下一步引导 `migration_state.OLDER_VERSION_GUIDANCE`），详细 `SchemaVersion` 原因写入服务端日志；无法读取、文件损坏、空文件或 Schema 结构（含触发器集合）不一致/不完整仍返回 409 `backup_integrity_failed`。

现场换新版本程序的用户步骤以随包 [`README_PORTABLE.txt`](assets/README_PORTABLE.txt) 为准，要点如下：

- **旧版目录原样保留**：将新 ZIP 解压到新的空目录首次启动建立空库；新包不自动读取、迁移或清理旧安装数据，也不要覆盖旧程序目录。
- **拿不准是否同一数据库版本**：把旧版 `user-data/backups/` 里的一个 `aps_backup_*.db`（不改名）复制到新目录的 `user-data/backups/`，在新程序的系统管理 → 备份恢复刷新清单后试恢复。程序先检查备份文件完整性、数据库版本及表结构（表、列、索引与触发器）是否与当前程序完全匹配：版本不同返回 409 `backup_version_incompatible` 并提示两边版本号，文件损坏或结构不完整返回 409 `backup_integrity_failed`，这两种情况新库均不改动、软件照常可用；通过检查才进入恢复，界面提示恢复成功后关闭整个软件再启动（恢复失败、已自动还原到保护副本时同样要重启）。
- **同一数据库版本且表结构未变的补丁包**：也可以按上文 `--runtime-stop` 正常退出新旧程序后，用旧版同版本同表结构的 `user-data/` 替换新目录的 `user-data/` 再启动；仍保留旧目录作为副本，避免边运行边覆盖程序文件。
- **数据库版本不同**：**不要**把旧版 `user-data/` 复制到新包，也恢复不了旧版备份；按使用说明书 1.0「工作台能导入导出的表」的「换到新库」列（由各表描述的 `carry_over` 生成）在旧版程序导出资料表再导入新库。正式计划和排产记录、现场报工、外协登记、批次的物料需求和到料登记等不在导入表里，不跨库导入，留在旧版目录备查；报工文件只能导回仍保有对应计划任务的原库。
- **换目录或电脑**：正常退出后，复制整个 `APS_Portable/` 目录。
- **移除便携版**：正常退出并确认业务数据已备份后，删除其整个目录即可。

## 验收与排障

- `validate_dist_exe.py` 核对实际数据库路径、运行时身份、HTTP 页面与静态载荷，并实读一次值班台接口 `GET /api/workbench/v1/dashboard`：要求 200、分析无错误、六类分类计数齐全（页面壳 200 不能单独证明仓储查询与业务读路径正常；缺少 JSON1 时进程在首次触库前即直接拒绝启动，不会进入页面）。绿色版应生成 `user-data/logs/` 和 `user-data/db/aps.db`。
- 浏览器最小冒烟只证明 APS 专用浏览器可以拉起并短时存活；不能代替目标机完整使用验收。
- **当前版本实机验收范围**：Win7 / PowerShell 5.1 现场须针对当前成品及现行 `Install.ps1`（前置目录与归档准入 + 同卷暂存原子迁入）执行验证：中文＋空格目录解压/部署、双击启动、再次启动、正常退出、备份恢复、关闭后整目录搬迁、存在旧安装记录及切换账户后的路径隔离。
- **历史基线与专项实测归档（勿与当前版本全量实机验收混同）**：
  - `2026-09-28` 与 `2026-10-07` 的 Win7 交付及实机审计记录（`.codestable/audits/2026-09-28-win7-user-delivery.md`、`2026-10-07-win7-user-delivery.md`、`2026-10-07-win7-latest-native-acceptance.md`）属于旧版 Schema 与旧版安装脚本阶段的历史基线归档。
  - `2026-11-18` 修复版 Win7 SP1 x64 专项实测仅验证当时启动器行为：5000 被占用时改用 5705，两个并发 BAT 复用同一后台，放回旧契约后新实例正常打开 Chrome（2026-11-18 Win7 原生验收修复版现场实测记录）。复测当前及后续版本时，须重新核对实际监听、运行契约、启动日志与完整验收表；Windows 专属自动化及其余边界见 `开发文档/技术债务治理台账.md` 的 `risk:launcher-bind-host-port-win7`。
- 启动失败先看 `user-data/logs/launcher.log`，再看同目录 `aps_launch_error.txt`；不要通过删除运行锁来强行开启第二个实例。
- macOS 上的路径、打包合同、静态编码测试不等于 Windows EXE 或 PowerShell 5.1 真机通过。

现场按随包 [`WIN7_ACCEPTANCE.txt`](assets/WIN7_ACCEPTANCE.txt) 填写，覆盖离线启动、资料导入导出、排产和采用、甘特图、报工、报表打印、备份恢复、搬迁及账户占用。用 `TEST-W7` 前缀的样例，只操作测试目录，未测项如实保留。

若同一台 Win7 先安装 Python 用于打包，再运行成品，只能据此记录该环境的功能结果；“目标机无需安装 Python”须另在未安装 Python 的 Win7 环境验收，并在记录表中注明。

打包人员提供源码提交号和打包日志。交付前解压 ZIP，核对 `APS_Portable/` 目录及必需文件，确认包内包含完整程序和 Chrome109，且业务数据库、日志、备份及浏览器用户数据留在包外。源码版本用 `git rev-parse HEAD` 记录；源码归档使用提供方附带的提交号。

失败时保留时间、截图、复现步骤、脱敏输入及错误日志片段。不要将整个 `user-data`、业务备份或含密钥的日志目录提交到公开 GitHub。
