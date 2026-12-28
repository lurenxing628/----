"""Split one verified portable ZIP into self-contained Win7 delivery ZIPs below a byte limit."""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import tempfile
import zipfile
from pathlib import Path
from typing import BinaryIO, Dict, List, Optional, Sequence, Tuple

from scripts.portable_release import (
    ACCEPTANCE,
    ARCHIVE_ROOT,
    DELIVERY_MAX_BYTES,
    LAUNCHER,
    MARKER,
    README,
    REQUIRED_FILES,
    admit_delivery_max_bytes,
    admit_delivery_name,
    delivery_zip_names,
    is_forbidden_runtime_path,
    require_output_outside_payload,
)

REPO = Path(__file__).resolve().parents[1]
DEFAULT_CHUNK_CAP = 74_000_000
META_RESERVE_BYTES = 8_192
STREAM_BUFFER_BYTES = 1024 * 1024
SEVENZIP_FILES = ("x64/7za.exe", "License.txt", "readme.txt")
WIN7_BOOTSTRAP_SCRIPTS = ("Install.cmd", "Install.ps1", "Start.cmd", "Start.ps1", "SampleOn.cmd", "SampleOff.cmd")

README_TEXT = """APS 排产系统 · 离线分卷交付包

使用步骤（无需另装解压软件）：
1. 把全部编号 ZIP 保存到同一个本机文件夹，保持文件名不变。
2. 只需用 Windows 自带“全部提取”解压 01.zip。
3. 在解压出的文件夹内双击 Install.cmd。它会自动找到旁边的后续 ZIP，校验并完整解压。
   也可以先把全部 ZIP 解压到同一文件夹，再运行 Install.cmd。
4. 完成后双击 Application\\Start.cmd。

程序版本、目标运行环境及验收结果见交付人员提供的本次交付记录。
请完整下载全部 ZIP；任何文件缺失或校验失败都会停止，不会覆盖旧程序或旧数据。
请在当前账户可读写的本机目录部署，预留解压后程序所需空间，不要直接在 ZIP 内运行。

数据：
首次启动建立空库，业务数据位于 Application\\APS_Portable\\user-data。
若随包附带同版初始备份（aps_backup_*.db），Install.cmd 会自动将其放入
Application\\APS_Portable\\user-data\\backups；也可以在页面“系统管理 → 备份恢复”中直接导入。
复杂排产样例默认关闭。双击 Application\\SampleOn.cmd 启用并打开样例，
首次会在独立 sample-context\\user-data 中注入 100 批次、约 5000 道工序并实际排产，需要等待几分钟。
生成完成后，点击页面右上角“刷新”，查看已采用计划及样例。
双击 Application\\SampleOff.cmd 停用并返回原业务数据。
日常 Start.cmd 会打开当前选定的数据；样例页面标有“复杂样例 · 独立数据”。
程序唯一位于 Application\\APS_Portable，样例独立数据位于 Application\\sample-context\\user-data，
不复制程序也不覆盖正式 user-data；再次启用可回读。
Excel 模板从各业务页的导入窗口下载，不要求目标机安装 Microsoft Office。
正常退出时，在唯一程序目录 Application\\APS_Portable 按住 Shift 并右键单击空白处，
选择“在此处打开命令窗口”，逐行执行：
  start /wait "" ".\\排产系统.exe" --runtime-stop ".\\user-data\\logs" --stop-aps-chrome
  echo %ERRORLEVEL%
若需停止正在运行的样例实例，请将 --runtime-stop 后的路径改为 "..\\sample-context\\user-data\\logs"。
显示 0 后，可复制或迁移目录；非 0 时保留提示并联系交付人员。
备份在页面的“系统管理 → 备份恢复”里操作（支持新建、导入本地备份与恢复）。
数据库版本、换新版本程序和迁移电脑的做法，见解压后的 Application\\APS_Portable\\README_PORTABLE.txt；
换新版本时请部署到新的空目录，不要覆盖旧程序目录。专用浏览器用于本机 APS 页面。
仅关闭浏览器窗口不代表后台服务已停止；再次启动会复用健康的本机实例。

遇到启动问题，保留 user-data\\logs\\launcher.log 和 aps_launch_error.txt 联系交付人员。
请不要删除运行锁来强行启动多个实例，也不要在同一份数据上同时运行多个用户。

本交付附带独立解压工具，工具版本、许可及说明位于 tools 目录。
压缩内容使用 ZIP 自带的 CRC 完整性检查，解压后按文件清单核对大小。
7-Zip 官方许可、源码及下载：https://www.7-zip.org/ 。
"""


def zip_stored_framing_bytes(arcnames: Sequence[str]) -> int:
    """Return exact non-ZIP64 ZIP_STORED framing overhead (LFH + CDH + EOCD) in bytes."""
    return 22 + sum(76 + 2 * len(name.encode("utf-8")) for name in arcnames)


def record(file: Path, relative: str) -> dict:
    return {"Path": relative, "Bytes": file.stat().st_size}


def csv_file(file: Path, rows: List[dict]) -> None:
    with file.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def _admit_sevenzip_dir(sevenzip: Path) -> None:
    for rel in SEVENZIP_FILES:
        path = sevenzip / rel
        if not path.is_file():
            raise FileNotFoundError(str(path))
        if path.stat().st_size == 0:
            raise ValueError(f"Empty 7-Zip support file: {path}")
    extractor = sevenzip / "x64/7za.exe"
    with extractor.open("rb") as stream:
        if stream.read(2) != b"MZ":
            raise ValueError(f"Invalid Windows 7-Zip extractor (missing MZ header): {extractor}")


def _admit_portable_archive(archive_zip: Path) -> List[dict]:
    if not archive_zip.is_file():
        raise FileNotFoundError(str(archive_zip))
    if archive_zip.stat().st_size == 0:
        raise ValueError("Portable archive is empty: " + str(archive_zip))
    expected_schema = (REPO / "schema.sql").read_bytes().replace(b"\r\n", b"\n")
    seen_files: Dict[str, zipfile.ZipInfo] = {}
    with zipfile.ZipFile(str(archive_zip)) as source:
        failed = source.testzip()
        if failed is not None:
            raise ValueError("Portable archive integrity check failed: " + failed)
        for info in source.infolist():
            raw_name = info.filename
            if "\\" in raw_name:
                raise ValueError("Portable archive contains backslash path: " + raw_name)
            is_dir = raw_name.endswith("/")
            check_path = raw_name.rstrip("/") if is_dir else raw_name
            if (
                not check_path
                or check_path.startswith("/")
                or ":" in check_path
                or any(seg in ("", ".", "..") for seg in check_path.split("/"))
            ):
                raise ValueError("Portable archive contains an unsafe entry path: " + raw_name)
            if is_dir:
                if check_path == ARCHIVE_ROOT:
                    continue
                if not check_path.startswith(ARCHIVE_ROOT + "/"):
                    raise ValueError("Portable archive must contain a single APS_Portable root: " + raw_name)
                rel_dir = check_path[len(ARCHIVE_ROOT) + 1 :]
                if is_forbidden_runtime_path(rel_dir):
                    raise ValueError("Portable archive contains runtime/user data: " + rel_dir)
                continue
            if not raw_name.startswith(ARCHIVE_ROOT + "/"):
                raise ValueError("Portable archive must contain a single APS_Portable root: " + raw_name)
            rel_file = raw_name[len(ARCHIVE_ROOT) + 1 :]
            if is_forbidden_runtime_path(rel_file):
                raise ValueError("Portable archive contains runtime/user data: " + rel_file)
            if rel_file in seen_files:
                raise ValueError("Portable archive contains duplicate entry: " + raw_name)
            seen_files[rel_file] = info

        for required in (*REQUIRED_FILES, MARKER, README, ACCEPTANCE):
            info = seen_files.get(required)
            if info is None or info.file_size == 0:
                raise ValueError("Missing or empty portable payload entry: " + required)

        schema_bytes = source.read(seen_files["schema.sql"]).replace(b"\r\n", b"\n")
        if schema_bytes != expected_schema:
            raise ValueError("Portable archive schema.sql does not match current repository schema.sql")

    top_level_files = [rel for rel in seen_files if "/" not in rel]
    top_level_bats = sorted(rel for rel in top_level_files if rel.lower().endswith(".bat"))
    if top_level_bats != [LAUNCHER]:
        raise ValueError(
            "Portable archive must contain exclusively the canonical top-level launcher .bat: "
            + ", ".join(top_level_bats)
        )
    top_level_app_exes = sorted(
        rel for rel in top_level_files if rel.lower().endswith(".exe") and rel.lower() != "chrome.exe"
    )
    if len(top_level_app_exes) != 1:
        raise ValueError(
            "Portable archive must contain exactly one top-level application .exe: " + ", ".join(top_level_app_exes)
        )

    return [{"Path": rel, "Bytes": seen_files[rel].file_size} for rel in sorted(seen_files)]


def _stream_zip_member(
    target: zipfile.ZipFile,
    arcname: str,
    source_stream: BinaryIO,
    byte_count: int,
) -> None:
    info = zipfile.ZipInfo(arcname)
    info.compress_type = zipfile.ZIP_STORED
    remaining = byte_count
    with target.open(info, "w") as dest:
        while remaining > 0:
            chunk = source_stream.read(min(STREAM_BUFFER_BYTES, remaining))
            if not chunk:
                raise ValueError("Unexpected EOF while streaming payload part: " + arcname)
            dest.write(chunk)
            remaining -= len(chunk)


def _write_verified_volume_zip(
    output: Path,
    maximum_bytes: int,
    *,
    file_entries: Sequence[Tuple[Path, str]],
    stream_entry: Tuple[str, BinaryIO, int],
) -> dict:
    stream_arcname, source_stream, stream_bytes = stream_entry
    with zipfile.ZipFile(str(output), "x", compression=zipfile.ZIP_STORED, allowZip64=False) as target:
        written_stream = False
        for source_path, arcname in file_entries:
            if not written_stream and stream_arcname < arcname:
                _stream_zip_member(target, stream_arcname, source_stream, stream_bytes)
                written_stream = True
            target.write(str(source_path), arcname)
        if not written_stream:
            _stream_zip_member(target, stream_arcname, source_stream, stream_bytes)
    archive_record = record(output, output.name)
    if archive_record["Bytes"] >= maximum_bytes:
        raise ValueError("ZIP reaches or exceeds the byte limit: " + str(output))
    with zipfile.ZipFile(str(output)) as target:
        if target.testzip() is not None:
            raise ValueError("ZIP integrity failure: " + str(output))
    return archive_record


def _plan_part_sizes(total_bytes: int, chunk_bytes: int) -> List[int]:
    part_count = (total_bytes + chunk_bytes - 1) // chunk_bytes
    sizes: List[int] = []
    remaining = total_bytes
    for _ in range(part_count):
        piece = min(chunk_bytes, remaining)
        sizes.append(piece)
        remaining -= piece
    return sizes


def write_portable_delivery(
    archive_zip: Path,
    sevenzip: Path,
    output: Path,
    *,
    name: str = "APS_Win7_x64",
    maximum_bytes: int = DELIVERY_MAX_BYTES,
) -> List[dict]:
    """Stream one verified portable ZIP into bounded Win7 delivery ZIPs with zero extra payload copies."""
    archive_zip = Path(archive_zip).resolve()
    sevenzip = Path(sevenzip).resolve()
    output = Path(output).resolve()
    maximum_bytes = admit_delivery_max_bytes(maximum_bytes)
    delivery_name = admit_delivery_name(name)
    require_output_outside_payload(archive_zip, output)
    require_output_outside_payload(sevenzip, output)
    if output.exists():
        raise FileExistsError(str(output))

    _admit_sevenzip_dir(sevenzip)
    file_records = _admit_portable_archive(archive_zip)
    archive_bytes = archive_zip.stat().st_size
    readme_bytes = README_TEXT.replace("\n", "\r\n").encode("utf-8-sig")

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="aps_portable_delivery_", dir=str(output.parent)) as temp_name:
        temporary = Path(temp_name)
        bootstrap = temporary / "bootstrap"
        prepared = temporary / "prepared"
        staged_tools = bootstrap / "tools"
        staged_tools.mkdir(parents=True)
        prepared.mkdir()

        for rel in SEVENZIP_FILES:
            shutil.copyfile(str(sevenzip / rel), str(staged_tools / Path(rel).name))
        csv_file(bootstrap / "files.csv", file_records)
        for script_name in WIN7_BOOTSTRAP_SCRIPTS:
            text = (REPO / "packaging/win7" / script_name).read_text(encoding="ascii")
            (bootstrap / script_name).write_bytes(text.replace("\n", "\r\n").encode("ascii"))
        (bootstrap / "README.txt").write_bytes(readme_bytes)

        fixed_entries = [
            (file, file.relative_to(bootstrap).as_posix()) for file in sorted(bootstrap.rglob("*")) if file.is_file()
        ]
        support_bytes = sum(file.stat().st_size for file, _ in fixed_entries)
        first_arcnames = [
            *(arcname for _, arcname in fixed_entries),
            "parts.csv",
            "support.csv",
            "payload/APS_Portable.zip.001",
        ]
        first_framing_bytes = zip_stored_framing_bytes(first_arcnames)
        safe_chunk_bytes = maximum_bytes - support_bytes - first_framing_bytes - META_RESERVE_BYTES
        if safe_chunk_bytes <= 0:
            raise ValueError("ZIP byte limit is too small for bootstrap support files")
        chunk_bytes = min(DEFAULT_CHUNK_CAP, safe_chunk_bytes)

        part_sizes = _plan_part_sizes(archive_bytes, chunk_bytes)
        zip_names = delivery_zip_names(delivery_name, len(part_sizes))

        part_rows: List[dict] = []
        checks: List[dict] = []
        with archive_zip.open("rb") as archive_stream:
            part_rows.append(
                {
                    "Path": "payload/APS_Portable.zip.001",
                    "Bytes": part_sizes[0],
                    "Zip": "",
                    "ZipBytes": "",
                }
            )
            archive_stream.seek(part_sizes[0])
            for index in range(2, len(part_sizes) + 1):
                part_arcname = f"payload/APS_Portable.zip.{index:03d}"
                part_size = part_sizes[index - 1]
                part_output = prepared / zip_names[index - 1]
                archive_record = _write_verified_volume_zip(
                    part_output,
                    maximum_bytes,
                    file_entries=(),
                    stream_entry=(part_arcname, archive_stream, part_size),
                )
                checks.append(archive_record)
                part_rows.append(
                    {
                        "Path": part_arcname,
                        "Bytes": part_size,
                        "Zip": part_output.name,
                        "ZipBytes": archive_record["Bytes"],
                    }
                )

            parts_csv = bootstrap / "parts.csv"
            csv_file(parts_csv, part_rows)
            support_entries = sorted([*fixed_entries, (parts_csv, "parts.csv")], key=lambda item: item[1])
            support_records = [record(file, arcname) for file, arcname in support_entries]
            support_csv = bootstrap / "support.csv"
            csv_file(support_csv, support_records)
            first_file_entries = sorted([*support_entries, (support_csv, "support.csv")], key=lambda item: item[1])

            archive_stream.seek(0)
            first_output = prepared / zip_names[0]
            first_record = _write_verified_volume_zip(
                first_output,
                maximum_bytes,
                file_entries=first_file_entries,
                stream_entry=("payload/APS_Portable.zip.001", archive_stream, part_sizes[0]),
            )
            checks.insert(0, first_record)

        (prepared / "README.txt").write_bytes(readme_bytes)
        (prepared / "delivery.json").write_text(
            json.dumps(
                {
                    "maximum_bytes_exclusive": maximum_bytes,
                    "original_payload_files": len(file_records),
                    "original_payload_bytes": sum(item["Bytes"] for item in file_records),
                    "integrity": "ZIP native CRC check and extracted file-size list",
                    "archives": checks,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        prepared.rename(output)
    return checks


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive_zip", type=Path)
    parser.add_argument("sevenzip", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--name", default="APS_Win7_x64")
    parser.add_argument("--maximum-bytes", type=int, default=DELIVERY_MAX_BYTES)
    args = parser.parse_args(argv)
    checks = write_portable_delivery(
        args.archive_zip,
        args.sevenzip,
        args.output,
        name=args.name,
        maximum_bytes=args.maximum_bytes,
    )
    print(json.dumps(checks))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
