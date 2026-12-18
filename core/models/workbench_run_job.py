"""Run identity and the admitted preflight continuation token, separate from plan identity."""

from dataclasses import dataclass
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
    #: 检查时阻断项的身份签名：(阻断代码, 工序永久编号, 批次永久编号)，后两项按阻断项可缺。
    blocker_codes: FrozenSet[Tuple[str, Optional[str], Optional[str]]]
    config_error_code: Optional[str]
    baseline_version: Optional[int]
    chassis_batch_refs: Tuple[str, ...]
    #: 检查时的排产工作范围（``work_freshness.work_scope_text``）：指纹变了、工作范围没变才可免重检续用。
    work_scope: str


def validate_run_ref(value):
    if not is_ref(value):
        raise WorkbenchCommandRejected("invalid_input", "这次排产的编号无效，请回到排产记录重新选择。", 400)
    return value
