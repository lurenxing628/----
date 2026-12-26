"""Strict, JSON-shaped inputs for process-stage saves."""

from __future__ import annotations

from typing import Dict, Optional, Union

from core.errors import ValidationError
from core.models.duration import admit_external_cycle_us, admit_work_us
from core.models.enums import SOURCE_TYPE_VALUES
from core.models.workbench_command import SHAPE_REJECTED, WorkbenchCommandRejected
from core.models.workbench_process_route import (
    ProcessRoutePreviewInput,
    matches_admitted_route,
    normalize_route_preview_input,
)
from core.shared.key_sets import keys_conform
from core.shared.refs import is_ref

PROCESS_ACTIONS = ("route_confirm", "source_confirm", "hours_confirm", "groups_confirm")
MAX_STAGE_ITEMS = 10000


def process_object(value, keys):
    if not keys_conform(value, keys):
        raise WorkbenchCommandRejected("invalid_input", SHAPE_REJECTED, 400)
    return value


def process_ref(value):
    if not is_ref(value):
        raise WorkbenchCommandRejected("invalid_input", "所选记录已失效，请刷新后重新选择。", 422)
    return value


def process_number(value, path, label):
    """Template hours (setup / unit) in hours, admitted as integer microseconds; a rejection names ``path``."""
    if type(value) not in (int, float):
        raise ValidationError("请输入有效的工时，不能留空。", field=path)
    return admit_work_us(value, field=path, label=label)


def process_days(value, path):
    """An operation's own external cycle or a merged group's cycle in natural days, admitted as integer
    microseconds; a rejection names ``path``."""
    if type(value) not in (int, float):
        raise ValidationError("外协周期必须填数字。", field=path)
    return admit_external_cycle_us(value, field=path)


def process_list(value):
    if type(value) is not list:
        raise WorkbenchCommandRejected("invalid_input", "必须提交完整的列表。", 422)
    if len(value) > MAX_STAGE_ITEMS:
        raise WorkbenchCommandRejected("stage_too_large", "一次最多 10000 条，这次没有提交。请缩小范围后重试。", 413)
    return value


def process_unique(rows, *, refs_only=False):
    refs = [process_ref(row) for row in rows] if refs_only else [row["ref"] for row in rows]
    if len(refs) != len(set(refs)):
        raise WorkbenchCommandRejected("invalid_input", "同一记录不能重复提交。", 422)
    return sorted(rows, key=(lambda row: row) if refs_only else (lambda row: row["ref"]))


def _source_operations(rows):
    result = []
    for row in process_list(rows):
        process_object(row, {"ref", "source", "op_type_ref", "supplier_ref"})
        process_ref(row["ref"])
        if type(row["source"]) is not str or row["source"] not in SOURCE_TYPE_VALUES:
            raise WorkbenchCommandRejected("invalid_input", "每道工序都需要选定归属。", 422)
        process_ref(row["op_type_ref"])
        if row["source"] == "internal":
            if row["supplier_ref"] is not None:
                raise WorkbenchCommandRejected("invalid_input", "自制工序不能选择供应商。", 422)
        else:
            process_ref(row["supplier_ref"])
        result.append(row)
    return process_unique(result)


def _hours_operations(rows):
    """Each operation's submitted hours as the columns they are written to: an outsourced operation's own cycle
    (``ext_us``, ``None`` when left blank) or an in-house operation's setup and unit hours."""
    result = []
    for row in process_list(rows):
        if type(row) is not dict:
            raise WorkbenchCommandRejected("invalid_input", "工序工时的填写格式不对。", 400)
        external = "external_days" in row
        process_object(row, {"ref", "external_days"} if external else {"ref", "setup_hours", "unit_hours"})
        ref = process_ref(row["ref"])
        path = "operations." + ref + "."
        normalized: Dict[str, Optional[Union[str, int]]] = {"ref": ref}
        if external:
            value = row["external_days"]
            normalized["ext_us"] = None if value is None else process_days(value, path + "external_days")
        else:
            normalized["setup_us"] = process_number(row["setup_hours"], path + "setup_hours", "换型工时")
            normalized["unit_us"] = process_number(row["unit_hours"], path + "unit_hours", "单件工时")
        result.append(normalized)
    return process_unique(result)


def _normalize_group_input(payload):
    process_object(payload, {"groups", "discard_group_refs"})
    discarded = process_unique(process_list(payload["discard_group_refs"]), refs_only=True)
    discarded_set = set(discarded)
    groups, existing, members = [], set(), set()
    # New groups have no ref and the rows are sorted below: the submitted position is the only identity a cycle
    # rejection can point back at.
    for index, row in enumerate(process_list(payload["groups"])):
        process_object(row, {"ref", "operation_refs", "supplier_ref", "total_days"})
        ref = None if row["ref"] is None else process_ref(row["ref"])
        refs = process_unique(process_list(row["operation_refs"]), refs_only=True)
        if len(refs) < 2:
            raise WorkbenchCommandRejected("invalid_input", "合并外协组至少要包含 2 道连续外协工序。", 422)
        if members.intersection(refs) or ref is not None and (ref in existing or ref in discarded_set):
            raise WorkbenchCommandRejected(
                "invalid_input", "工序不能同时属于两个合并外协组；同一个组不能同时修改和解除。", 422
            )
        members.update(refs)
        if ref is not None:
            existing.add(ref)
        groups.append(
            {
                "ref": ref,
                "operation_refs": refs,
                "supplier_ref": process_ref(row["supplier_ref"]),
                "total_us": process_days(row["total_days"], "groups." + str(index) + ".total_days"),
            }
        )
    if len(members) > 10000:
        raise WorkbenchCommandRejected("stage_too_large", "一次最多维护 10000 道工序，请缩小范围后重试。", 413)
    return {
        "groups": sorted(groups, key=lambda row: (row["ref"] or "", row["operation_refs"])),
        "discard_group_refs": discarded,
    }


def normalize_process_input(action, payload, *, admitted_route: Optional[ProcessRoutePreviewInput] = None):
    if type(action) is not str or action not in PROCESS_ACTIONS:
        raise WorkbenchCommandRejected("invalid_input", "不支持的工艺阶段操作。", 400)
    if action == "groups_confirm":
        return _normalize_group_input(payload)
    if action == "hours_confirm":
        process_object(payload, {"operations", "groups"})
        operations = _hours_operations(payload["operations"])
        groups = []
        for row in process_list(payload["groups"]):
            process_object(row, {"ref", "total_days"})
            ref = process_ref(row["ref"])
            groups.append({"ref": ref, "total_us": process_days(row["total_days"], "groups." + ref + ".total_days")})
        return {"operations": operations, "groups": process_unique(groups)}
    field = "route" if action == "route_confirm" else "operations"
    if not keys_conform(payload, (field,), ("discard_group_refs",)):
        raise WorkbenchCommandRejected("invalid_input", SHAPE_REJECTED, 400)
    discarded = process_unique(process_list(payload.get("discard_group_refs", [])), refs_only=True)
    if action == "source_confirm":
        return {field: _source_operations(payload[field]), "discard_group_refs": discarded}
    raw_route = payload[field]
    route = (
        admitted_route
        if admitted_route is not None and matches_admitted_route(admitted_route, raw_route)
        else normalize_route_preview_input(raw_route)
    )
    return {field: route, "discard_group_refs": discarded}
