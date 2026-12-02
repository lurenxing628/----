from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Tuple

from core.infrastructure.safe_files import read_fixed_text
from core.shared.strict_parse import PORT_MAX, parse_bounded_positive_int

from .launcher_observability import launcher_log_warning
from .launcher_paths import state_contract_paths

ENDPOINT_STATUS_MISSING = "missing"
ENDPOINT_STATUS_VALID = "valid"
ENDPOINT_STATUS_INVALID = "invalid"
ENDPOINT_STATUS_UNREADABLE = "unreadable"
ENDPOINT_STATUS_EMPTY = "empty"


@dataclass(frozen=True)
class RuntimeEndpointReadResult:
    host: str
    port: int
    host_status: str
    port_status: str

    @property
    def host_present(self) -> bool:
        return self.host_status != ENDPOINT_STATUS_MISSING

    @property
    def port_present(self) -> bool:
        return self.port_status != ENDPOINT_STATUS_MISSING

    @property
    def incomplete(self) -> bool:
        return self.host_present != self.port_present

    @property
    def uncertain(self) -> bool:
        uncertain_statuses = {
            ENDPOINT_STATUS_EMPTY,
            ENDPOINT_STATUS_INVALID,
            ENDPOINT_STATUS_UNREADABLE,
        }
        return (
            self.incomplete
            or self.host_status in uncertain_statuses
            or self.port_status in uncertain_statuses
        )

def read_runtime_endpoint_files_result(state_dir: str) -> RuntimeEndpointReadResult:
    host_path, port_path, _db_path, _contract_path = state_contract_paths(state_dir)
    host, host_status = _read_host_file(host_path)
    port, port_status = _read_port_file(port_path)
    return RuntimeEndpointReadResult(host=host, port=port, host_status=host_status, port_status=port_status)


def _read_host_file(path: str) -> Tuple[str, str]:
    value, status = _read_endpoint_text(path)
    if status != ENDPOINT_STATUS_VALID:
        return "", status
    if not value:
        return "", ENDPOINT_STATUS_EMPTY
    return value, ENDPOINT_STATUS_VALID


def _read_port_file(path: str) -> Tuple[int, str]:
    value, status = _read_endpoint_text(path)
    if status != ENDPOINT_STATUS_VALID:
        return 0, status
    if not value:
        launcher_log_warning(None, "运行时端口文件为空：path=%s", path, state_dir=os.path.dirname(path))
        return 0, ENDPOINT_STATUS_EMPTY
    port = parse_bounded_positive_int(value, max_value=PORT_MAX)
    if port is None:
        if not (value.isascii() and value.isdigit()):
            reason = "port_not_integer"
        elif not value.lstrip("0"):
            reason = "port_not_positive"
        elif value[0] == "0":
            reason = "port_not_integer"
        else:
            reason = "port_out_of_range"
        launcher_log_warning(
            None,
            "运行时端口文件内容非法：path=%s value=%r reason=%s",
            path,
            value[:32],
            reason,
            state_dir=os.path.dirname(path),
        )
        return 0, ENDPOINT_STATUS_INVALID
    return port, ENDPOINT_STATUS_VALID


def _read_endpoint_text(path: str) -> Tuple[str, str]:
    """返回 (去首尾空白的文本, 读取状态)：文件不在为 missing，读不出来为 unreadable（这里记一次日志），否则为 valid。"""
    try:
        return read_fixed_text(path).strip(), ENDPOINT_STATUS_VALID
    except FileNotFoundError:
        return "", ENDPOINT_STATUS_MISSING
    except (OSError, UnicodeError) as exc:
        launcher_log_warning(None, "读取运行时端点文件失败：path=%s error=%s", path, exc, state_dir=os.path.dirname(path))
        return "", ENDPOINT_STATUS_UNREADABLE
