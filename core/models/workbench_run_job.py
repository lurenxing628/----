"""Run identity and strict durable artifact serialization, separate from plan identity."""

import math
from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum
from typing import Any, FrozenSet, Mapping, Optional, Tuple

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_preflight import AdmittedRunInput
from core.shared.refs import is_ref, new_ref

PROCESS_EXECUTOR_REF = new_ref()


@dataclass(frozen=True)
class AdmittedPreflightInput:
    """纯内存一次性准入的排产检查续读令牌：携带已解析的绑定内容与注册表绝对到期时间戳。"""

    input_ref: str
    run_input: AdmittedRunInput
    fingerprint: str
    expires_at: float
    disposition_semantics: Mapping[str, Any]
    blocker_codes: FrozenSet[str]
    config_error_code: Optional[str]
    baseline_version: Optional[int]
    chassis_batch_refs: Tuple[str, ...]


def validate_run_ref(value):
    if not is_ref(value):
        raise WorkbenchCommandRejected("invalid_input", "这次排产的编号无效，请回到排产记录重新选择。", 400)
    return value


def _durable_mapping(value):
    keys = [key.value if isinstance(key, Enum) else key for key in value]
    if any(not isinstance(key, (str, int)) for key in keys):
        raise TypeError("Candidate artifact keys must be text or integer")
    text_keys = [str(key) for key in keys]
    if len(set(text_keys)) != len(text_keys):
        raise ValueError("Candidate artifact keys collide after JSON conversion")
    return {text_key: durable_value(item) for text_key, item in zip(text_keys, value.values())}


def _durable_container(value):
    if isinstance(value, dict):
        return _durable_mapping(value)
    if isinstance(value, (list, tuple)):
        return [durable_value(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return [durable_value(item) for item in sorted(value)]
    raise TypeError("Unsupported candidate artifact type: " + type(value).__name__)


def durable_value(value: Any) -> Any:
    """Retain every supported artifact value; unsupported objects fail, never stringify.

    A dataclass is unsupported: its owner serializes it first (a key table such as facts/candidate_artifact,
    or its ``to_dict``).
    """
    if value is None or type(value) in (bool, int, str):
        return value
    if isinstance(value, Enum):
        return durable_value(value.value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Nonfinite candidate artifact")
        return value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return _durable_container(value)
