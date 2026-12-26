"""Package a prepared Win7 application and one initial database as ready-to-extract ZIPs.

Run with ``python -m scripts.ready_portable_delivery PAYLOAD DATABASE README OUTPUT``.
"""

from __future__ import annotations

import argparse
import sqlite3
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path
from typing import List, Sequence, Tuple

from core.infrastructure.backup import admit_backup, copy_database_snapshot
from core.infrastructure.sqlite_integrity import BackupIntegrityError
from scripts.portable_release import (
    ACCEPTANCE,
    DELIVERY_MAX_BYTES,
    LAUNCHER,
    README,
    admit_delivery_max_bytes,
    admit_delivery_name,
    admit_portable_payload,
    delivery_zip_names,
    require_output_outside_payload,
)

ARCHIVE_ROOT = "APS"
PayloadFile = Tuple[Path, str]
RENAMED_FILES = {"排产系统.exe": "APS.exe", LAUNCHER: "Start.cmd"}
OLD_DELIVERY_FILES = {"install.cmd", "install.ps1", "sampleon.cmd", "sampleoff.cmd", "7z.exe", "7za.exe"}


def write_archive(output: Path, files: Sequence[PayloadFile], maximum_bytes: int) -> int:
    """Write a normal Deflate ZIP and enforce the exclusive limit on its actual bytes."""
    with zipfile.ZipFile(
        str(output), "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=False
    ) as archive:
        for source, relative in files:
            archive.write(str(source), relative)
    size = output.stat().st_size
    if size >= maximum_bytes:
        raise ValueError("ZIP reaches or exceeds the byte limit: " + str(output))
    return size


def delivery_files(payload: Path) -> List[PayloadFile]:
    """Keep the existing pure-program boundary; only the admitted database snapshot crosses it."""
    files = admit_portable_payload(payload)
    result = []
    names = set()
    for source in files:
        relative = source.relative_to(payload).as_posix()
        if relative in (README, ACCEPTANCE):
            continue
        if source.name.lower() in OLD_DELIVERY_FILES or any(suffix.lower() == ".7z" for suffix in source.suffixes):
            raise ValueError("Portable payload contains an old installation/sample entry: " + relative)
        relative = ARCHIVE_ROOT + "/" + RENAMED_FILES.get(relative, relative)
        if not relative.isascii():
            raise ValueError("ZIP entry is not ASCII for the Win7 built-in extractor: " + relative)
        if relative.lower() in names:
            raise ValueError("Portable entry name collides after mapping: " + relative)
        names.add(relative.lower())
        result.append((source, relative))
    return result


def _split_index_by_raw_size(group: Sequence[PayloadFile]) -> int:
    sizes = [source.stat().st_size for source, _ in group]
    total = sum(sizes)
    if total <= 0:
        return len(group) // 2
    half = total / 2
    running = 0
    for index, size in enumerate(sizes):
        running += size
        if running >= half:
            return 1 if index == 0 else index
    return len(group) // 2


def _write_bounded_archives(
    entries: Sequence[PayloadFile],
    prepared: Path,
    delivery_name: str,
    maximum_bytes: int,
) -> List[Path]:
    """Write final ZIPs by group directly, splitting a group only when its real compressed size hits the limit."""
    pending: List[List[PayloadFile]] = [sorted(entries, key=lambda entry: entry[1])]
    archives: List[Path] = []
    while pending:
        group = pending.pop(0)
        zip_name = delivery_zip_names(delivery_name, len(archives) + 1)[-1]
        path = prepared / zip_name
        try:
            write_archive(path, group, maximum_bytes)
        except (ValueError, zipfile.LargeZipFile) as exc:
            if path.exists():
                path.unlink()
            if len(group) == 1:
                raise ValueError("A single file could not be packaged: " + group[0][1] + ": " + str(exc)) from exc
            split_at = _split_index_by_raw_size(group)
            pending.insert(0, group[split_at:])
            pending.insert(0, group[:split_at])
            continue
        with zipfile.ZipFile(str(path)) as built:
            failed = built.testzip()
        if failed is not None:
            raise ValueError("ZIP integrity check failed: " + zip_name + ": " + failed)
        archives.append(path)
    return archives


def write_ready_portable_delivery(
    payload: Path,
    database: Path,
    readme: Path,
    output: Path,
    name: str = "APS_Win7_x64",
    maximum_bytes: int = DELIVERY_MAX_BYTES,
) -> List[Path]:
    """Produce all ordinary ZIP parts and their common Win7-readable instructions."""
    payload, database, readme, output = (path.resolve() for path in (payload, database, readme, output))
    maximum_bytes = admit_delivery_max_bytes(maximum_bytes)
    delivery_name = admit_delivery_name(name)
    require_output_outside_payload(payload, output)
    if output.exists():
        raise ValueError("Delivery output already exists: " + str(output))
    text = readme.read_text(encoding="utf-8-sig")
    if not text.strip():
        raise ValueError("Ready-to-extract instructions are empty: " + str(readme))
    readme_bytes = text.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8-sig")
    files = delivery_files(payload)
    if any(relative.lower() == ARCHIVE_ROOT.lower() + "/readme.txt" for _, relative in files):
        raise ValueError("The payload already contains README.txt; supply only the independent instructions")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="aps_ready_delivery_", dir=str(output.parent)) as temp_name:
        temporary = Path(temp_name)
        snapshot_db = temporary / "aps.db"
        with closing(admit_backup(str(database)).connection) as source_conn:
            copy_database_snapshot(source_conn, str(snapshot_db))
        prepared = temporary / "delivery"
        prepared.mkdir()
        instructions = prepared / "README.txt"
        instructions.write_bytes(readme_bytes)
        entries = [
            *files,
            (snapshot_db, ARCHIVE_ROOT + "/user-data/db/aps.db"),
            (instructions, ARCHIVE_ROOT + "/README.txt"),
        ]
        archives = _write_bounded_archives(entries, prepared, delivery_name, maximum_bytes)
        # Publish the completed set together; a failed compression or check leaves no partial delivery.
        prepared.rename(output)
    return [output / path.name for path in archives]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("payload", type=Path)
    parser.add_argument("database", type=Path)
    parser.add_argument("readme", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--name", default="APS_Win7_x64")
    parser.add_argument("--maximum-bytes", type=int, default=DELIVERY_MAX_BYTES)
    args = parser.parse_args()
    try:
        archives = write_ready_portable_delivery(
            args.payload, args.database, args.readme, args.output, args.name, args.maximum_bytes
        )
    except (BackupIntegrityError, OSError, sqlite3.Error, ValueError, zipfile.LargeZipFile) as exc:
        parser.exit(1, "[ready portable] " + str(exc) + "\n")
    for path in archives:
        print(str(path) + " (" + str(path.stat().st_size) + " bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
