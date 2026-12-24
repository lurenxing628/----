"""Sparse file values to existing domain DTOs, with explicit code resolution."""

from typing import Any, Dict, Optional

from core.errors import ValidationError
from core.models.duration import admit_external_cycle_us, us_to_days
from core.models.enums import OPERATOR_MAX_CONCURRENT_MACHINES_MAX
from core.models.resource_capabilities import supports_source
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_resource_action import ResourceColumnRejected
from core.models.workbench_resource_file import (
    MULTI_CODES,
    RELATIONS,
    WRITABLE,
    column_label,
)
from core.models.workbench_resource_input import (
    PYTHON38_ISSPACE_CHARS,
    admit_op_type_import_label,
    has_surrounding_py_space,
    normalize_resource_fields_and_relations,
)
from core.models.workbench_terms import MAINTENANCE_ENTRY_PATHS
from core.shared.strict_parse import parse_required_int


def _selected_record_violation(kind, raw, *, category) -> Optional[str]:
    if kind != "op_type" and raw["status"] != "active":
        return "选中的关联资源已经停用，没有保存。请重新选择一个在用的。"
    if category is not None and not supports_source(raw["category"], category):
        return "选中工种的自制或外协归属和当前资源不匹配，没有保存。请换一个工种。"
    return None


def check_selected_record(kind, raw, *, category) -> None:
    message = _selected_record_violation(kind, raw, category=category)
    if message is not None:
        raise WorkbenchCommandRejected("constraint_conflict", message)


def admit_imported_relation(kind, item, *, field: str, category=None) -> str:
    message = _selected_record_violation(kind, item["record"], category=category)
    if message is not None:
        raise ResourceColumnRejected(message, column_field=field)
    return item["identity"]["entity_key"]


def _column(kind, field):
    """提示里按文件表头上的中文列名称呼这一列。"""
    return "「" + column_label(kind, field) + "」这一列"


def same_value(left, right):
    return type(left) is type(right) and left == right


def _same_column(field, value, previous):
    if field in MULTI_CODES and type(value) is list and type(previous) is list:
        return sorted(value) == sorted(previous)
    return same_value(value, previous)


class ResourceFileInput:
    def __init__(self, reader, preparation):
        self.reader, self.preparation, self.kind = reader, preparation, reader.kind

    def normalize(
        self,
        action,
        code,
        values,
        before,
        category,
        *,
        stored,
        errored_fields,
        stripped_label: Optional[str],
    ):
        """``before`` 是原记录的文件列写法（新编号为 None），``stored`` 是原记录本身（新编号为 None）。"""
        changes = self._changes(values, before, stored, category)
        payload: Dict[str, Any] = {"fields": {}}
        relationships: Dict[str, Any] = {}
        related = {}
        if action == "create":
            self._new_fields(changes, category, errored_fields)
        for key, value in changes.items():
            if key == "label":
                payload["label"] = value
            elif key in RELATIONS[self.kind]:
                target, target_kind, target_category = RELATIONS[self.kind][key]
                selected, evidence = self._relation(value, key, target_kind, target_category)
                relationships[target] = selected
                related[key] = evidence
            else:
                payload["fields"][key] = value
        if self.kind == "op_type":
            normalized: Dict[str, Any] = {}
            if action == "create" or "label" in payload:
                normalized["label"] = admit_op_type_import_label(payload.get("label"), stripped_label)
            normalized.update(normalize_resource_fields_and_relations("op_type", action, payload))
        else:
            normalized = self.reader.domain.normalize_import_body(action, payload)
            if self.kind != "supplier" or relationships:
                normalized["relationships"] = relationships
        if action == "create":
            normalized["business_code"] = code
        return normalized, related

    def _changes(self, values, before, stored, category):
        if self.kind == "op_type" and "category" in values and not supports_source(values["category"], category):
            raise ValidationError(
                "文件里的归属和这次导入选的归属不一样，这一行没有导入。请分开导入自制和外协工种。", field="category"
            )
        # 状态在解码时已换成代号（页面叫法「在岗」「启用」也一样），和原值一样就是没改。
        changes = {}
        for key, value in values.items():
            if key not in WRITABLE[self.kind] or key == "business_code":
                continue
            if key == "default_days":
                # 供应商默认周期（天）的格子原值在这里一次准入成整数微秒，拒绝指向这一列；和原记录的整数微秒比较，
                # 准入好的微秒交给供应商规范化。不可清空列的“清除”已在解码层拦截。
                cycle_us = admit_external_cycle_us(value, field=key, label=column_label(self.kind, key))
                if stored is None or cycle_us != stored["default_ext_us"]:
                    changes["default_ext_us"] = cycle_us
            elif key == "max_concurrent_machines":
                # 同时看机上限先精确准入为 1..16 的整数，再与原记录比较，防止布尔或非法值绕过校验。
                # 不可清空列的“清除”已在解码层拦截。
                try:
                    limit = parse_required_int(
                        value,
                        field=key,
                        min_value=1,
                        max_value=OPERATOR_MAX_CONCURRENT_MACHINES_MAX,
                        reject_integer_float=True,
                    )
                except ValidationError:
                    label = column_label(self.kind, key)
                    raise ValidationError(
                        f"「{label}」这一列必须填 1 至 {OPERATOR_MAX_CONCURRENT_MACHINES_MAX} 的整数，这一行没有导入。",
                        field=key,
                    ) from None
                if stored is None or limit != stored["max_concurrent_machines"]:
                    changes[key] = limit
            elif before is None or not _same_column(key, value, before[key]):
                changes[key] = value
        return changes

    def _new_fields(self, changes, category, errored_fields):
        if self.kind == "op_type":
            changes.setdefault("category", category)
        elif "status" not in changes and "status" not in errored_fields:
            raise ValidationError(
                "新增的记录必须填状态，这一行没有导入。请在" + _column(self.kind, "status") + "里填好状态。",
                field="status",
            )
        if self.kind == "operator" and "max_concurrent_machines" not in errored_fields:
            changes.setdefault("max_concurrent_machines", 1)

    def _relation(self, value, field, kind, target_category):
        """文件里选的关联编号对应的永久编号，以及签进预检的关联资料（``related_fact``）。"""
        multiple = field in MULTI_CODES
        if not multiple and value is None:
            return None, None
        if not multiple:
            fact = self._selected_code(value, kind, field, target_category)
            return fact["identity"]["ref"], fact
        evidence = [self._selected_code(code, kind, field, target_category) for code in value]
        return sorted(item["identity"]["ref"] for item in evidence), evidence

    def _selected_code(self, code, kind, field, target_category):
        if not code.strip(PYTHON38_ISSPACE_CHARS):
            raise ValidationError(
                _column(self.kind, field) + "要填准确的编号，不能填空格或名称，这一行没有导入。请改填编号。",
                field=field,
            )
        identity = self.preparation.find_identity(kind, code)
        if identity is None:
            if has_surrounding_py_space(code):
                raise ValidationError(
                    _column(self.kind, field) + "要填准确的编号，不能填空格或名称，这一行没有导入。请改填编号。",
                    field=field,
                )
            path_key = f"op_type_{target_category}" if kind == "op_type" else kind
            entry_path = MAINTENANCE_ENTRY_PATHS[path_key]
            raise ValidationError(
                _column(self.kind, field)
                + "里的编号 "
                + code
                + " 在资料里找不到，这一行没有导入。请先在「"
                + entry_path
                + "」新增它，或者改填已有编号。",
                field=field,
            )
        return self.preparation.facts.raw_related(kind, identity.entity_key)


def proposed_fields(kind, code, before, payload, related):
    """预检对比用的写入后整行，文件列口径：准入成整数微秒的供应商默认周期按天写回 ``default_days``。"""
    after = dict(before or {"business_code": code})
    fields = dict(payload["fields"])
    if "default_ext_us" in fields:
        fields["default_days"] = us_to_days(fields.pop("default_ext_us"))
    after.update(fields)
    if "label" in payload:
        after["label"] = payload["label"]
    for field, facts in related.items():
        if type(facts) is list:
            after[field] = sorted(item["identity"]["entity_key"] for item in facts)
        else:
            after[field] = facts["identity"]["entity_key"] if facts else None
    if (
        kind == "op_type"
        and not supports_source(after["category"], "external")
        and "default_merge_mode" not in payload["fields"]
    ):
        after["default_merge_mode"] = None
    if before is None:
        if kind == "operator":
            after["skills_declared"] = "skill_codes" in related
    else:
        # Server-generated timestamp and changed relation provenance are not known until commit.
        after.pop("updated_at", None)
        if "skill_codes" in related:
            after["skills_declared"] = True
            after.pop("skill_details", None)
        if "status" in payload["fields"] and kind in ("operator", "supplier"):
            status = payload["fields"]["status"]
            after["inactive_reason"] = {"active": None, "inactive": "disabled"}.get(status, status)
    return after
