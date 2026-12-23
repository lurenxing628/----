"""Strict patches: absent means preserve; explicit null is never a default fill."""

import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Dict, List, Tuple

from core.errors import ValidationError
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_dashboard import HANDLING_FIELDS, STATUS_LABELS, STATUSES
from core.shared.key_sets import keys_conform

_STATE_FIELDS = tuple(key for key in HANDLING_FIELDS if key != "remark")
_FOLLOW_REQUIRED = ("owner", "deadline", "action")
_CLOSE_REQUIRED = ("completed_at", "completion_evidence", "evidence_reference_text")
_REQUIRED_BY_TARGET: Dict[str, Tuple[str, ...]] = {
    "new": (),
    "following": _FOLLOW_REQUIRED,
    "awaiting_verification": _FOLLOW_REQUIRED,
    "closed": _FOLLOW_REQUIRED + _CLOSE_REQUIRED,
}

# 唯一的状态转移与目标必填规格：读侧下发 transition_rules 与写侧事务校验共用此表。
_TRANSITION_SPEC: Dict[str, Dict[str, Any]] = {
    before: (
        {"reopen": {"required_fields": ("reason",)}, "transitions": {}}
        if before == "closed"
        else {
            "reopen": None,
            "transitions": {
                target: {
                    "backward": STATUSES.index(target) < STATUSES.index(before),
                    "required_fields": _REQUIRED_BY_TARGET[target]
                    + (("remark",) if STATUSES.index(target) < STATUSES.index(before) else ()),
                }
                for target in STATUSES
            },
        }
    )
    for before in STATUSES
}


def transition_rules(before_status: str) -> Dict[str, Any]:
    """当前处置状态下各合法动作的退回标记与必填项规则，随条目直接交付前端表单消费。"""
    spec = _TRANSITION_SPEC[before_status]
    return {
        "reopen": None if spec["reopen"] is None else {"required_fields": list(spec["reopen"]["required_fields"])},
        "transitions": {
            target: {
                "backward": rule["backward"],
                "required_fields": list(rule["required_fields"]),
            }
            for target, rule in spec["transitions"].items()
        },
    }


@dataclass(frozen=True)
class HandlingAction:
    """一次值班台处置动作的结果：变更后的处置状态与是否实际发生变更。

    ``changed`` 为 False 时保持原状态、不写历史；``changed`` 为 True 时本次动作说明已写入
    ``handling["remark"]``，作为处置状态与历史 ``reason`` 列的唯一来源。"""

    handling: Dict[str, Any]
    changed: bool


def invalid(field, message):
    raise ValidationError(message, field=field)


def _reject_missing(fields: List[str], message: str) -> None:
    if len(fields) == 1:
        invalid(fields[0], message)
    raise WorkbenchCommandRejected("invalid_input", message, 422, fields=fields)


def _text(key, value, required):
    if value is None and key not in required:
        return None
    if type(value) is not str or "\x00" in value or len(value) > (200 if key == "owner" else 4000):
        invalid(key, "请填写文字内容。")
    return value.strip() or None


def normalize_input(action, payload):
    if type(payload) is not dict:
        raise WorkbenchCommandRejected("invalid_input", "提交内容格式不对，这次处置没有保存。请刷新页面后重试。", 400)
    allowed = {"reason"} if action == "reopen" else set(HANDLING_FIELDS) | {"target_status"}
    required = {"reason"} if action == "reopen" else {"target_status"}
    if not keys_conform(payload, required, allowed):
        raise WorkbenchCommandRejected(
            "invalid_input", "处置内容缺少必填项或含有多余项，这次处置没有保存。请刷新页面后重试。", 400
        )
    result = {key: _text(key, value, required) for key, value in payload.items()}
    for key in required:
        if not result[key]:
            invalid(key, "请填写重开原因。" if key == "reason" else "请选择处置状态。")
    if action == "transition" and result["target_status"] not in STATUSES:
        invalid("target_status", "请选择有效的处置状态。")
    if result.get("evidence_ref") is not None:
        invalid("evidence_ref", "附件关联尚未开通，请把凭据写在文字里。")
    return result


def _dates(value, now):
    deadline = value["deadline"]
    if deadline is not None:
        try:
            if date.fromisoformat(deadline).isoformat() != deadline:
                raise ValueError()
        except (ValueError, TypeError):
            invalid("deadline", "责任期限必须是有效的 YYYY-MM-DD 日期。")
    completed = value["completed_at"]
    if completed is not None:
        try:
            if (
                re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]", completed)
                is None
            ):
                raise ValueError()
            parsed = datetime.fromisoformat(completed)
            if parsed > now:
                raise ValueError()
        except (TypeError, ValueError):
            invalid("completed_at", "完成时间格式不对，请按 2026-09-13 08:30:00 这样填写，而且不能晚于当前时间。")


def _missing_message(missing: List[str], status: str) -> str:
    if missing == ["remark"]:
        return "退回到更早的处置状态必须填写退回原因。"
    if status == "closed":
        if all(key in _CLOSE_REQUIRED for key in missing):
            return "关闭必须填写完成时间、具体完成结果和可核对凭据。"
        if all(key in _FOLLOW_REQUIRED for key in missing):
            return "跟进、待验证或关闭必须填写责任人、期限和处置动作。"
        return "关闭必须填写责任人、期限、处置动作、完成时间、具体完成结果和可核对凭据。"
    if "remark" in missing:
        return "退回处置必须填写退回原因及目标状态的必填项。"
    return "跟进、待验证或关闭必须填写责任人、期限和处置动作。"


def validate_handling(value, now, *, required_fields):
    missing = [key for key in required_fields if not value[key]]
    if missing:
        _reject_missing(missing, _missing_message(missing, value["status"]))
    _dates(value, now)
    if value["status"] == "closed":
        if re.fullmatch(
            r"(已处理|已完成|完成|已核实|已关闭|关闭|ok|done)[。.!！\s]*", value["completion_evidence"], re.IGNORECASE
        ):
            invalid("completion_evidence", "请填写具体完成结果，不能只写已处理或已完成。")


def _default_reason(before_status, after_status) -> str:
    if after_status == "closed":
        return "关闭处置"
    if after_status != before_status:
        return "推进处置为" + STATUS_LABELS[after_status]
    return "更新处置内容"


def next_handling(action, before, payload, now) -> HandlingAction:
    spec = _TRANSITION_SPEC[before["status"]]
    if action == "reopen":
        if spec["reopen"] is None:
            raise WorkbenchCommandRejected("constraint_conflict", "只有已关闭条目可以重开。")
        reason = payload["reason"]
        after: Dict[str, Any] = dict(before, status="following", remark=reason)
        for key in ("completed_at", "completion_evidence", "evidence_reference_text", "evidence_ref"):
            after[key] = None
        validate_handling(after, now, required_fields=_REQUIRED_BY_TARGET["following"])
        return HandlingAction(handling=after, changed=True)
    target_status = payload["target_status"]
    rule = spec["transitions"].get(target_status)
    if rule is None:
        raise WorkbenchCommandRejected("constraint_conflict", "已关闭条目只读，请通过独立重开动作填写原因。")
    after = dict(before, status=target_status)
    after.update({key: value for key, value in payload.items() if key in _STATE_FIELDS})
    submitted_reason = payload.get("remark")
    # 退回到更早的状态是推翻已登记的进展，必须填写本次退回原因，不能借用条目上保留的上一次说明；
    # 合并值上按同一转移规格单次完整校验全部必填项。
    validate_handling(dict(after, remark=submitted_reason), now, required_fields=rule["required_fields"])
    state_changed = after["status"] != before["status"] or any(after[key] != before[key] for key in _STATE_FIELDS)
    if not state_changed and (submitted_reason is None or submitted_reason == before["remark"]):
        return HandlingAction(handling=before, changed=False)
    reason = submitted_reason if submitted_reason is not None else _default_reason(before["status"], after["status"])
    after["remark"] = reason
    return HandlingAction(handling=after, changed=True)
