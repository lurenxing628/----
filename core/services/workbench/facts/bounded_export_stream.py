"""Spooled temporary export streams with optional strict byte ceiling and safe cleanup."""

from __future__ import annotations

import codecs
import csv
import io
from contextlib import suppress
from tempfile import SpooledTemporaryFile
from typing import Any, BinaryIO, Iterable, Literal, Optional, Sequence, Tuple, Union, cast
from zipfile import ZIP_DEFLATED, ZipFile

from core.models.workbench_command import WorkbenchCommandRejected

DEFAULT_SPOOL_MAX_BYTES = 4 * 1024 * 1024
_CsvQuoting = Literal[0, 1, 2, 3]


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


def save_workbook_archive(wb: Any, stream: Union[BoundedExportStream, BinaryIO]) -> None:
    """Save a write-only openpyxl workbook into ``stream`` and detach ``ZipFile.fp`` on abort before ``stream`` closes."""
    # openpyxl 只在真正写 XLSX 时才导入，不进软件启动的导入链。
    from openpyxl.writer.excel import ExcelWriter

    archive = ZipFile(cast(BinaryIO, stream), "w", ZIP_DEFLATED, allowZip64=True)
    try:
        ExcelWriter(wb, archive).save()
    except BaseException:
        archive.fp = None
        raise


def save_workbook_stream(
    wb: Any,
    *,
    max_bytes: Optional[int] = None,
    error_code: str = "export_too_large",
    error_message: str = "",
    spool_max_size: int = DEFAULT_SPOOL_MAX_BYTES,
) -> BinaryIO:
    """Save ``wb`` into an open seeked-to-0 spooled temporary stream; close on error, caller owns close on success."""
    raw = cast(BinaryIO, SpooledTemporaryFile(max_size=spool_max_size, mode="w+b"))
    target: Union[BoundedExportStream, BinaryIO] = (
        BoundedExportStream(raw, max_bytes=max_bytes, error_code=error_code, error_message=error_message)
        if max_bytes is not None
        else raw
    )
    try:
        save_workbook_archive(wb, target)
        raw.seek(0)
        return raw
    except BaseException:
        with suppress(OSError):
            raw.close()
        raise


def save_workbook_bytes(wb: Any, *, spool_max_size: int = DEFAULT_SPOOL_MAX_BYTES) -> bytes:
    """Save ``wb`` into a spooled temporary buffer and return its bytes after closing the temporary file."""
    stream = save_workbook_stream(wb, spool_max_size=spool_max_size)
    try:
        return stream.read()
    finally:
        with suppress(OSError):
            stream.close()


def spooled_csv_stream_with_count(
    header: Sequence[Any],
    rows: Iterable[Sequence[Any]],
    *,
    max_bytes: Optional[int] = None,
    error_code: str = "export_too_large",
    error_message: str = "",
    spool_max_size: int = DEFAULT_SPOOL_MAX_BYTES,
    quoting: _CsvQuoting = csv.QUOTE_MINIMAL,
) -> Tuple[BinaryIO, int]:
    """Encode UTF-8-BOM CSV row by row into an open seeked-to-0 spooled stream; close on error."""
    raw = cast(BinaryIO, SpooledTemporaryFile(max_size=spool_max_size, mode="w+b"))
    target: Union[BoundedExportStream, BinaryIO] = (
        BoundedExportStream(raw, max_bytes=max_bytes, error_code=error_code, error_message=error_message)
        if max_bytes is not None
        else raw
    )
    try:
        text = io.StringIO(newline="")
        writer = csv.writer(text, lineterminator="\r\n", quoting=quoting)
        target.write(codecs.BOM_UTF8)
        writer.writerow(header)
        target.write(text.getvalue().encode("utf-8"))
        text.seek(0)
        text.truncate()
        count = 0
        for row in rows:
            writer.writerow(row)
            target.write(text.getvalue().encode("utf-8"))
            text.seek(0)
            text.truncate()
            count += 1
        target.flush()
        raw.seek(0)
        return raw, count
    except BaseException:
        with suppress(OSError):
            raw.close()
        raise


def spooled_csv_stream(
    header: Sequence[Any],
    rows: Iterable[Sequence[Any]],
    *,
    max_bytes: Optional[int] = None,
    error_code: str = "export_too_large",
    error_message: str = "",
    spool_max_size: int = DEFAULT_SPOOL_MAX_BYTES,
    quoting: _CsvQuoting = csv.QUOTE_MINIMAL,
) -> BinaryIO:
    """Encode UTF-8-BOM CSV row by row into an open seeked-to-0 spooled stream; close on error."""
    stream, _ = spooled_csv_stream_with_count(
        header,
        rows,
        max_bytes=max_bytes,
        error_code=error_code,
        error_message=error_message,
        spool_max_size=spool_max_size,
        quoting=quoting,
    )
    return stream


def spooled_csv_bytes_with_count(
    header: Sequence[Any],
    rows: Iterable[Sequence[Any]],
    *,
    max_bytes: Optional[int] = None,
    error_code: str = "export_too_large",
    error_message: str = "",
    spool_max_size: int = DEFAULT_SPOOL_MAX_BYTES,
    quoting: _CsvQuoting = csv.QUOTE_MINIMAL,
) -> Tuple[bytes, int]:
    """Encode UTF-8-BOM CSV row by row into a spooled temp file and return ``(content, data_row_count)``."""
    stream, count = spooled_csv_stream_with_count(
        header,
        rows,
        max_bytes=max_bytes,
        error_code=error_code,
        error_message=error_message,
        spool_max_size=spool_max_size,
        quoting=quoting,
    )
    try:
        return stream.read(), count
    finally:
        with suppress(OSError):
            stream.close()


def spooled_csv_bytes(
    header: Sequence[Any],
    rows: Iterable[Sequence[Any]],
    *,
    max_bytes: Optional[int] = None,
    error_code: str = "export_too_large",
    error_message: str = "",
    spool_max_size: int = DEFAULT_SPOOL_MAX_BYTES,
    quoting: _CsvQuoting = csv.QUOTE_MINIMAL,
) -> bytes:
    content, _ = spooled_csv_bytes_with_count(
        header,
        rows,
        max_bytes=max_bytes,
        error_code=error_code,
        error_message=error_message,
        spool_max_size=spool_max_size,
        quoting=quoting,
    )
    return content
