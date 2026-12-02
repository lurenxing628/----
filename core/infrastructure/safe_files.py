from __future__ import annotations

import json
import os
import stat
from typing import Any, BinaryIO, NoReturn, Optional, Tuple

from core.shared.strict_json import load_strict_json


class UnsafeFixedFileError(OSError):
    """固定名运行文件的路径被目录、设备等非普通文件占用时抛出。"""


def _ensure_parent(path_s: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path_s)), exist_ok=True)


def stat_regular_file(path: Any) -> os.stat_result:
    path_s = os.fspath(path)
    st = os.stat(path_s)
    if not stat.S_ISREG(st.st_mode):
        raise UnsafeFixedFileError(f"拒绝处理非普通固定文件：{path_s}")
    return st


def read_fixed_bytes(path: Any) -> bytes:
    with open_fixed_file_for_read_binary(path) as stream:
        return stream.read()


def read_fixed_text(path: Any) -> str:
    return read_fixed_bytes(path).decode("utf-8")


def _not_strict_json() -> NoReturn:
    raise ValueError("固定文件不是严格的 JSON。")


def read_fixed_json(path: Any) -> Any:
    return load_strict_json(read_fixed_text(path), on_malformed=_not_strict_json)


def _open_write_fd(path: Any, *, append: bool) -> int:
    path_s = os.fspath(path)
    guard_fixed_file_open_target(path_s)
    return os.open(path_s, os.O_WRONLY | os.O_CREAT | (os.O_APPEND if append else os.O_TRUNC), 0o600)


def open_fixed_file_for_write(path: Any, *, append: bool):
    return os.fdopen(_open_write_fd(path, append=append), "a" if append else "w", encoding="utf-8")


def open_fixed_file_for_write_binary(path: Any, *, append: bool):
    return os.fdopen(_open_write_fd(path, append=append), "ab" if append else "wb")


def write_fixed_text(path: Any, text: str, *, append: bool = False) -> None:
    # 固定运行文件统一以 UTF-8 落盘（open_fixed_file_for_write 内部固定 UTF-8）。
    with open_fixed_file_for_write(path, append=append) as f:
        f.write(text)


def write_fixed_json(path: Any, payload: Any) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n"
    write_fixed_text(path, text)


def guard_fixed_file_open_target(path: Any) -> Optional[os.stat_result]:
    """打开或替换固定名文件前检查槽位：已有普通文件时返回其状态；缺失时建好父目录并返回 None。"""
    path_s = os.fspath(path)
    try:
        return stat_regular_file(path_s)
    except FileNotFoundError:
        _ensure_parent(path_s)
        return None


def create_fixed_file_exclusive(path: Any) -> int:
    path_s = os.fspath(path)
    _ensure_parent(path_s)
    return os.open(path_s, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)


def open_fixed_file_for_read_binary_with_stat(path: Any) -> Tuple[BinaryIO, os.stat_result]:
    path_s = os.fspath(path)
    fd = os.open(path_s, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise UnsafeFixedFileError(f"拒绝处理非普通固定文件：{path_s}")
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, "rb"), st


def open_fixed_file_for_read_binary(path: Any) -> BinaryIO:
    stream, _st = open_fixed_file_for_read_binary_with_stat(path)
    return stream


def remove_fixed_file(path: Any, *, missing_ok: bool = True) -> None:
    path_s = os.fspath(path)
    try:
        stat_regular_file(path_s)
    except FileNotFoundError:
        if missing_ok:
            return
        raise
    os.remove(path_s)
