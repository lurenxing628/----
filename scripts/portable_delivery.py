"""Wrap verified portable 7z volumes in self-contained ZIPs below a byte limit."""

from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import subprocess
import tempfile
import zipfile
import zlib
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from scripts.portable_release import (
    ARCHIVE_ROOT,
    DELIVERY_MAX_BYTES,
    admit_delivery_max_bytes,
    admit_delivery_name,
    admit_portable_payload_tree,
    delivery_zip_names,
    require_output_outside_payload,
)

REPO = Path(__file__).resolve().parents[1]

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
复杂排产样例默认关闭。双击 Application\\SampleOn.cmd 启用并打开样例，
首次会在独立 sample-context 中注入 100 批次、约 5000 道工序并实际排产，需要等待几分钟。
生成完成后，点击页面右上角“刷新”，查看已采用计划及样例。
双击 Application\\SampleOff.cmd 停用并返回原业务数据。
日常 Start.cmd 会打开当前选定的数据；样例页面标有“复杂样例 · 独立数据”。
样例数据保留在独立 sample-context 中，不复制或覆盖正式 user-data；再次启用可回读。
Excel 模板从各业务页的导入窗口下载，不要求目标机安装 Microsoft Office。
正常退出时，在当前运行实例的程序目录按住 Shift 并右键单击空白处，
选择“在此处打开命令窗口”，逐行执行：
  start /wait "" ".\\排产系统.exe" --runtime-stop . --stop-aps-chrome
  echo %ERRORLEVEL%
显示 0 后，可复制或迁移目录；非 0 时保留提示并联系交付人员。
正式程序目录为 Application\\APS_Portable，样例为 Application\\sample-context\\APS_Portable。
备份在页面的“系统管理 → 备份恢复”里操作。
数据库版本、换新版本程序和迁移电脑的做法，见解压后的 Application\\APS_Portable\\README_PORTABLE.txt；
换新版本时请部署到新的空目录，不要覆盖旧程序目录。专用浏览器用于本机 APS 页面。
仅关闭浏览器窗口不代表后台服务已停止；再次启动会复用健康的本机实例。

遇到启动问题，保留 user-data\\logs\\launcher.log 和 aps_launch_error.txt 联系交付人员。
请不要删除运行锁来强行启动多个实例，也不要在同一份数据上同时运行多个用户。

本交付附带独立解压工具，工具版本、许可及说明位于 tools 目录。
压缩内容使用 ZIP/7z 自带的 CRC 完整性检查，解压后按文件清单核对大小。
7-Zip 官方许可、源码及下载：https://www.7-zip.org/ 。
"""


def record(file: Path, relative: str) -> dict:
    return {"Path": relative, "Bytes": file.stat().st_size}


def csv_file(file: Path, rows: list) -> None:
    with file.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def archive(output: Path, files: list, maximum_bytes: int) -> dict:
    with zipfile.ZipFile(str(output), "x", compression=zipfile.ZIP_STORED) as target:
        for source, relative in files:
            target.write(str(source), relative)
    archive_record = record(output, output.name)
    if archive_record["Bytes"] >= maximum_bytes:
        raise ValueError("ZIP reaches or exceeds the byte limit: " + str(output))
    with zipfile.ZipFile(str(output)) as target:
        if target.testzip():
            raise ValueError("ZIP integrity failure")
    return archive_record


def _resolve_sevenzip_extractor(staged_tools_dir: Path) -> str:
    if os.name == "nt":
        bundled = staged_tools_dir / "7za.exe"
        with bundled.open("rb") as stream:
            if stream.read(2) != b"MZ":
                raise ValueError(f"Invalid Windows 7-Zip extractor (missing MZ header): {bundled}")
        return str(bundled)
    extractor = shutil.which("7zz") or shutil.which("7za") or shutil.which("7z")
    if not extractor:
        raise ValueError("missing host 7-Zip extractor (7zz/7za/7z) to verify portable volumes")
    return extractor


_CRC_CHUNK_SIZE = 65536
_SEVENZIP_WARNING_MARKERS = (
    "warnings:",
    "archives with warnings:",
    "there are data after the end of archive",
    "tail size =",
)
_SEVENZIP_SUMMARY_WARNING_MARKERS = (
    "warnings:",
    "archives with warnings:",
    "there are data after the end of archive",
)


def _file_crc32(path: Path) -> int:
    crc = 0
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(_CRC_CHUNK_SIZE)
            if not chunk:
                return crc & 0xFFFFFFFF
            crc = zlib.crc32(chunk, crc)


def _assert_no_sevenzip_warnings(lines: List[str], action: str) -> None:
    for raw_line in lines:
        normalized = raw_line.strip().lower()
        if normalized.startswith(_SEVENZIP_WARNING_MARKERS):
            raise ValueError(f"Portable volumes reported archive warnings during {action}: {raw_line.strip()}")


def _parse_archive_listing(
    extractor: str, volumes: List[Path], expected_total_size: int
) -> Tuple[Dict[str, Tuple[int, int]], Set[str]]:
    result = subprocess.run(
        [extractor, "l", "-slt", "-sccUTF-8", str(volumes[0])],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    output = result.stdout.decode("utf-8", "replace")
    if result.returncode != 0:
        raise ValueError("Failed to inspect portable volumes: " + (output.strip() or str(result.returncode)))
    header_lines: List[str] = []
    in_entries = False
    split_volumes: Optional[int] = None
    split_total_size: Optional[int] = None
    archive_physical_size: Optional[int] = None
    current_type = ""
    actual_files: Dict[str, Tuple[int, int]] = {}
    actual_dirs: Set[str] = set()
    entry_path = ""
    entry_size = ""
    entry_attrs = ""
    entry_folder = ""
    entry_crc = ""

    def _flush_entry() -> None:
        nonlocal entry_path, entry_size, entry_attrs, entry_folder, entry_crc
        if not entry_path:
            return
        raw_path = entry_path
        norm = raw_path.replace("\\", "/")
        win_attrs = entry_attrs.split(" ", 1)[0] if entry_attrs else ""
        is_dir = (entry_folder == "+") or ("D" in win_attrs)
        check_path = norm.rstrip("/") if is_dir else norm
        if (
            not check_path
            or check_path.startswith("/")
            or ":" in check_path
            or any(seg in ("", ".", "..") for seg in check_path.split("/"))
        ):
            raise ValueError("Portable volumes contain an unsafe archive path: " + raw_path)
        if is_dir:
            if check_path == ARCHIVE_ROOT:
                pass
            elif check_path.startswith(ARCHIVE_ROOT + "/"):
                rel_dir = check_path[len(ARCHIVE_ROOT) + 1 :]
                if rel_dir in actual_dirs:
                    raise ValueError("Portable volumes contain a duplicate directory entry: " + raw_path)
                actual_dirs.add(rel_dir)
            else:
                raise ValueError("Portable volumes must contain a single APS_Portable root directory: " + raw_path)
        else:
            if not norm.startswith(ARCHIVE_ROOT + "/"):
                raise ValueError("Portable volumes must contain a single APS_Portable root directory: " + raw_path)
            rel_file = norm[len(ARCHIVE_ROOT) + 1 :]
            if rel_file in actual_files:
                raise ValueError("Portable volumes contain a duplicate file entry: " + raw_path)
            try:
                size = int(entry_size)
            except ValueError as exc:
                raise ValueError("Portable volumes contain an invalid file size: " + raw_path) from exc
            if size < 0:
                raise ValueError("Portable volumes contain a negative file size: " + raw_path)
            crc_text = entry_crc.strip()
            if size == 0:
                if crc_text:
                    try:
                        crc_val = int(crc_text, 16)
                    except ValueError as exc:
                        raise ValueError("Portable volumes contain an invalid CRC: " + raw_path) from exc
                    if crc_val != 0:
                        raise ValueError("Portable volumes contain a non-zero CRC for an empty file: " + raw_path)
                crc_int = 0
            else:
                if not crc_text:
                    raise ValueError("Portable volumes missing native CRC for non-empty file: " + raw_path)
                try:
                    crc_int = int(crc_text, 16)
                except ValueError as exc:
                    raise ValueError("Portable volumes contain an invalid CRC: " + raw_path) from exc
            actual_files[rel_file] = (size, crc_int)
        entry_path = ""
        entry_size = ""
        entry_attrs = ""
        entry_folder = ""
        entry_crc = ""

    for raw_line in output.splitlines() + [""]:
        line = raw_line.strip()
        if not in_entries:
            if line == "----------":
                in_entries = True
                continue
            header_lines.append(raw_line)
            if line == "--":
                current_type = ""
                continue
            if line.startswith("Type = "):
                current_type = line.split("=", 1)[1].strip()
            elif current_type == "Split" and line.startswith("Volumes = "):
                split_volumes = int(line.split("=", 1)[1].strip())
            elif current_type == "Split" and line.startswith("Total Physical Size = "):
                split_total_size = int(line.split("=", 1)[1].strip())
            elif current_type == "7z" and line.startswith("Physical Size = "):
                archive_physical_size = int(line.split("=", 1)[1].strip())
            continue
        if not raw_line.startswith("Path = ") and line.lower().startswith(_SEVENZIP_SUMMARY_WARNING_MARKERS):
            raise ValueError(f"Portable volumes reported archive warnings during listing: {line}")
        if raw_line == "":
            _flush_entry()
            continue
        if raw_line.startswith("Path = "):
            entry_path = raw_line[7:]
        elif raw_line.startswith("Size = "):
            entry_size = raw_line[7:].strip()
        elif raw_line.startswith("Attributes = "):
            entry_attrs = raw_line[13:].strip()
        elif raw_line.startswith("Folder = "):
            entry_folder = raw_line[9:].strip()
        elif raw_line.startswith("CRC = "):
            entry_crc = raw_line[6:].strip()

    _assert_no_sevenzip_warnings(header_lines, "listing")
    if (
        not in_entries
        or split_volumes != len(volumes)
        or split_total_size != expected_total_size
        or archive_physical_size != expected_total_size
    ):
        raise ValueError(
            "Portable volume count or size does not match 7z archive header: "
            f"files={len(volumes)} header_volumes={split_volumes} "
            f"files_bytes={expected_total_size} split_bytes={split_total_size} archive_bytes={archive_physical_size}"
        )
    return actual_files, actual_dirs


def _verify_volumes_match_payload(
    extractor: str,
    volumes: List[Path],
    expected_volume_bytes: int,
    payload: Path,
    admitted_files: List[Path],
    admitted_dirs: Set[str],
) -> None:
    actual_files, actual_dirs = _parse_archive_listing(extractor, volumes, expected_volume_bytes)
    expected_map = {path.relative_to(payload).as_posix(): path for path in admitted_files}
    if actual_dirs != admitted_dirs or set(actual_files) != set(expected_map):
        raise ValueError("portable volumes do not match admitted payload")
    for relative, expected_path in expected_map.items():
        actual_size, actual_crc = actual_files[relative]
        expected_size = expected_path.stat().st_size
        if actual_size != expected_size:
            raise ValueError("portable volumes do not match admitted payload: " + relative)
        if expected_size > 0 and actual_crc != _file_crc32(expected_path):
            raise ValueError("portable volumes CRC mismatch with admitted payload: " + relative)
    test_result = subprocess.run(
        [extractor, "t", str(volumes[0]), "-bsp0"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    test_output = test_result.stdout.decode("utf-8", "replace")
    if test_result.returncode != 0:
        detail = test_output.strip()
        raise ValueError("Portable volumes failed integrity check: " + (detail or str(test_result.returncode)))
    _assert_no_sevenzip_warnings(test_output.splitlines(), "integrity check")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("payload", type=Path)
    parser.add_argument("volumes", type=Path)
    parser.add_argument("sevenzip", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--name", default="APS_Win7_x64")
    parser.add_argument("--maximum-bytes", type=int, default=DELIVERY_MAX_BYTES)
    args = parser.parse_args()
    payload = args.payload.resolve()
    output = args.output.resolve()
    maximum_bytes = admit_delivery_max_bytes(args.maximum_bytes)
    delivery_name = admit_delivery_name(args.name)
    require_output_outside_payload(payload, output)
    if output.exists():
        raise FileExistsError(str(output))
    files, admitted_dirs = admit_portable_payload_tree(payload)
    sevenzip_files = ("x64/7za.exe", "License.txt", "readme.txt")
    for name in sevenzip_files:
        path = args.sevenzip / name
        if not path.is_file():
            raise FileNotFoundError(str(path))
        if path.stat().st_size == 0:
            raise ValueError(f"Empty 7-Zip support file: {path}")
    volumes = sorted(args.volumes.glob("APS_Portable.7z.*"))
    if (
        not volumes
        or [file.name for file in volumes] != [f"APS_Portable.7z.{i + 1:03d}" for i in range(len(volumes))]
        or not all(file.is_file() for file in volumes)
    ):
        raise ValueError("Missing or non-contiguous payload volumes")
    volume_records = [record(file, "payload/" + file.name) for file in volumes]
    if any(item["Bytes"] == 0 for item in volume_records):
        raise ValueError("Missing or non-contiguous payload volumes")
    zip_names = delivery_zip_names(delivery_name, len(volumes))
    file_records = [record(file, file.relative_to(payload).as_posix()) for file in files]
    readme_bytes = README_TEXT.replace("\n", "\r\n").encode("utf-8-sig")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="aps_portable_delivery_", dir=str(output.parent)) as temp_name:
        temporary = Path(temp_name)
        bootstrap = temporary / "bootstrap"
        prepared = temporary / "prepared"
        staged_tools = bootstrap / "tools"
        staged_tools.mkdir(parents=True)
        for name in sevenzip_files:
            shutil.copyfile(str(args.sevenzip / name), str(staged_tools / Path(name).name))
        extractor = _resolve_sevenzip_extractor(staged_tools)
        expected_volume_bytes = sum(item["Bytes"] for item in volume_records)
        _verify_volumes_match_payload(extractor, volumes, expected_volume_bytes, payload, files, admitted_dirs)
        (bootstrap / "payload").mkdir()
        prepared.mkdir()
        csv_file(bootstrap / "files.csv", file_records)
        for name in ("Install.cmd", "Install.ps1", "Start.cmd", "Start.ps1", "SampleOn.cmd", "SampleOff.cmd"):
            text = (REPO / "packaging/win7" / name).read_text(encoding="ascii")
            (bootstrap / name).write_bytes(text.replace("\n", "\r\n").encode("ascii"))
        rows, checks = [], []
        for index, (volume, vol_rec, zip_name) in enumerate(zip(volumes, volume_records, zip_names), 1):
            relative = vol_rec["Path"]
            row = dict(vol_rec, Zip="", ZipBytes="")
            if index == 1:
                shutil.copyfile(str(volume), str(bootstrap / relative))
            else:
                part_output = prepared / zip_name
                archive_record = archive(part_output, [(volume, relative)], maximum_bytes)
                checks.append(archive_record)
                row.update(Zip=part_output.name, ZipBytes=archive_record["Bytes"])
            rows.append(row)
        csv_file(bootstrap / "parts.csv", rows)
        (bootstrap / "README.txt").write_bytes(readme_bytes)
        bootstrap_entries = [
            (file, file.relative_to(bootstrap).as_posix()) for file in sorted(bootstrap.rglob("*")) if file.is_file()
        ]
        support_records = [
            record(file, relative) for file, relative in bootstrap_entries if not relative.startswith("payload/")
        ]
        support_csv = bootstrap / "support.csv"
        csv_file(support_csv, support_records)
        first_entries = sorted(bootstrap_entries + [(support_csv, "support.csv")], key=lambda item: item[1])
        first = prepared / zip_names[0]
        first_record = archive(first, first_entries, maximum_bytes)
        checks.insert(0, first_record)
        (prepared / "README.txt").write_bytes(readme_bytes)
        (prepared / "delivery.json").write_text(
            json.dumps(
                {
                    "maximum_bytes_exclusive": maximum_bytes,
                    "original_payload_files": len(file_records),
                    "original_payload_bytes": sum(item["Bytes"] for item in file_records),
                    "integrity": "ZIP/7z native archive check and extracted file-size list",
                    "archives": checks,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        prepared.rename(output)
    print(json.dumps(checks))


if __name__ == "__main__":
    main()
