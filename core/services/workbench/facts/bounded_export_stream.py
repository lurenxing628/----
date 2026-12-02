"""Bounded temporary export stream that aborts immediately when actual file length exceeds budget."""

from __future__ import annotations

import codecs
import csv
import io
import itertools
from contextlib import contextmanager, suppress
from tempfile import SpooledTemporaryFile
from typing import Any, BinaryIO, Iterable, Iterator, Sequence, cast
from zipfile import ZIP_DEFLATED, ZipFile

from core.models.workbench_command import WorkbenchCommandRejected


class BoundedExportStream:
    """Wrap a seekable binary temporary file and enforce a strict upper bound on actual file end offset.

    ZIP writers (such as openpyxl's write-only Workbook) seek back to patch local headers before seeking back
    to the end of the archive, so capacity is measured by ``tell() + nbytes`` on each write rather than cumulative
    bytes passed to ``write()``.
    """

    def __init__(
        self,
        raw_file: BinaryIO,
        *,
        max_bytes: int,
        error_code: str,
        error_message: str,
    ) -> None:
        self._file = raw_file
        self._max_bytes = max_bytes
        self._error_code = error_code
        self._error_message = error_message

    def write(self, data: bytes) -> int:
        nbytes = memoryview(data).nbytes
        if self.tell() + nbytes > self._max_bytes:
            raise WorkbenchCommandRejected(self._error_code, self._error_message, 413)
        return self._file.write(data)

    def seek(self, offset: int, whence: int = 0) -> int:
        return self._file.seek(offset, whence)

    def tell(self) -> int:
        return self._file.tell()

    def flush(self) -> None:
        self._file.flush()

    def read_bytes(self) -> bytes:
        self._file.flush()
        self._file.seek(0)
        return self._file.read()


def save_workbook_archive(wb: Any, stream: Any) -> None:
    """Save a write-only openpyxl workbook into ``stream`` and detach ``ZipFile.fp`` on abort before ``stream`` closes."""
    # openpyxl 只在真正写 XLSX 时才导入，不进软件启动的导入链。
    from openpyxl.writer.excel import ExcelWriter

    archive = ZipFile(cast(BinaryIO, stream), "w", ZIP_DEFLATED, allowZip64=True)
    try:
        ExcelWriter(wb, archive).save()
    except BaseException:
        archive.fp = None
        raise


def save_bounded_workbook(wb: Any, stream: BoundedExportStream) -> bytes:
    save_workbook_archive(wb, stream)
    return stream.read_bytes()


def save_workbook_bytes(wb: Any, *, spool_max_size: int = 4 * 1024 * 1024) -> bytes:
    """Save ``wb`` into a spooled temporary buffer, detaching ``ZipFile.fp`` on failure before closing ``buffer``."""
    buffer = SpooledTemporaryFile(max_size=spool_max_size, mode="w+b")
    try:
        save_workbook_archive(wb, buffer)
        buffer.flush()
        buffer.seek(0)
        return buffer.read()
    finally:
        with suppress(OSError):
            buffer.close()


def write_utf8_csv_rows(
    stream: BoundedExportStream,
    header: Sequence[Any],
    rows: Iterable[Sequence[Any]],
) -> bytes:
    text = io.StringIO()
    writer = csv.writer(text, lineterminator="\r\n")
    stream.write(codecs.BOM_UTF8)
    for row in itertools.chain((header,), rows):
        writer.writerow(row)
        stream.write(text.getvalue().encode("utf-8"))
        text.seek(0)
        text.truncate()
    return stream.read_bytes()


@contextmanager
def bounded_export_stream(
    *,
    max_bytes: int,
    error_code: str,
    error_message: str,
    spool_max_size: int = 4 * 1024 * 1024,
) -> Iterator[BoundedExportStream]:
    with SpooledTemporaryFile(max_size=spool_max_size, mode="w+b") as raw_file:
        yield BoundedExportStream(
            cast(BinaryIO, raw_file),
            max_bytes=max_bytes,
            error_code=error_code,
            error_message=error_message,
        )
