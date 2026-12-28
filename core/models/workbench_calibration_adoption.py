"""Inputs and evidence for adopting one real D05 template recommendation."""

import re
from dataclasses import dataclass, field
from typing import Any, Dict, Tuple

from core.models.workbench_command import WorkbenchCommandRejected
from core.shared.filled_text import is_filled_text
from core.shared.key_sets import keys_conform
from core.shared.strict_json import canonical_json

ADOPT_ACTION = "calibration.adopt"
MAX_EVIDENCE_BYTES = 8 * 1024 * 1024
_PREVIEW_REF_RE = re.compile(r"[A-Za-z0-9_-]{32}")


def adoption_input(value) -> Tuple[str, Dict[str, str]]:
    """The adoption request's preview_ref, declared operator (required) and reason (optional).

    Preview takes no input, so editing operator or reason never stales a preview. An omitted reason becomes the
    default note, which also satisfies the audit row's non-blank reason.
    """
    if not keys_conform(value, ("preview_ref", "declared_operator"), ("reason",)):
        raise WorkbenchCommandRejected(
            "invalid_input", "采用只收预检编号、经办人和选填的采用原因，不要带其他内容。", 400
        )
    preview_ref = value["preview_ref"]
    if type(preview_ref) is not str or _PREVIEW_REF_RE.fullmatch(preview_ref) is None:
        raise WorkbenchCommandRejected("stale_write", "预检结果已过期，还没有采用。请重新预检。")
    result = {"reason": "采用实绩中位数校准定额"}
    for key, limit in (("reason", 2000), ("declared_operator", 100)):
        if key not in value:  # 只有原因可以省略，经办人已由键集保证必有。
            continue
        text = value[key]
        if not is_filled_text(text, limit):
            raise WorkbenchCommandRejected(
                "invalid_input",
                "请填写经办人（最多 100 字）；采用原因可以不填，填写时最多 2000 字。",
                422,
                fields=(key,),
            )
        result[key] = text.strip()
    return preview_ref, result


@dataclass(frozen=True)
class CalibrationAdoptionEvidence:
    """一次采用的依据，按规范 JSON 存进 ``evidence_json``：``snapshot`` 是预检摘要绑定的建议快照（定额是整数微秒），
    ``samples`` 是入选样本（单件工时是整数微秒 ``unit_us``）；公开出口才换算成小时。"""

    template: Dict[str, Any]
    suggestion: Dict[str, Any]
    samples: list
    snapshot: Dict[str, Any]
    generated_at: str
    blockers: list
    _audit_json: str = field(default="", init=False, repr=False, compare=False)

    def __post_init__(self):
        # The snapshot owns the recommendation; samples stay at their durable
        # location consumed by report-void dependency checks, including old audits.
        object.__setattr__(self, "_audit_json", canonical_json({"snapshot": self.snapshot, "samples": self.samples}))

    def audit_document(self) -> str:
        return self._audit_json

    def require_adoptable(self):
        if self.blockers:
            first = self.blockers[0]
            raise WorkbenchCommandRejected(first["code"], first["message"])


def adoption_policy(reasons) -> Dict[str, Any]:
    return {"capabilities": {ADOPT_ACTION: not reasons}, "blocked_reasons": reasons}
