"""Sparse file values to existing domain DTOs, with explicit code resolution."""

import math
from typing import Any, Dict, Optional

from core.errors import ValidationError
from core.models.resource_capabilities import supports_source
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_resource_file import (
    MULTI_CODES,
    NULLABLE,
    NUMERIC_FIELDS,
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


def check_selected_record(kind, raw, *, category=None) -> None:
    if kind != "op_type" and raw["status"] != "active":
        raise WorkbenchCommandRejected("constraint_conflict", "选中的关联资源已经停用，没有保存。请重新选择一个在用的。")
    if category is not None and not supports_source(raw["category"], category):
        raise WorkbenchCommandRejected("constraint_conflict", "选中工种的自制或外协归属和当前资源不匹配，没有保存。请换一个工种。")


def _column(kind, field):
    """提示里按文件表头上的中文列名称呼这一列。"""
    return "「" + column_label(kind, field) + "」这一列"


def same_value(left, right, field):
    if field in NUMERIC_FIELDS and type(left) in (int, float) and type(right) in (int, float):
        return math.isfinite(left) and math.isfinite(right) and left == right
    return type(left) is type(right) and left == right


def _same_column(field, value, previous):
    if field in MULTI_CODES and type(value) is list and type(previous) is list:
        return sorted(value) == sorted(previous)
    return same_value(value, previous, field)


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
        errored_fields,
        stripped_label: Optional[str],
    ):
        changes = self._changes(values, before, category)
        self._clear_fields(changes)
        payload: Dict[str, Any] = {"fields": {}}
        relationships: Dict[str, Any] = {}
        related = {}
        if action == "create":
            self._new_fields(changes, category, errored_fields)
        for key, value in changes.items():
            if key == "label":
                payload["label"] = value
            elif key in RELATIONS[self.kind]:
                target, target_kind, _ = RELATIONS[self.kind][key]
                selected, evidence = self._relation(value, key, target_kind)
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

    def _changes(self, values, before, category):
        if self.kind == "op_type" and "category" in values and not supports_source(values["category"], category):
            raise ValidationError("文件里的归属和这次导入选的归属不一样，这一行没有导入。请分开导入自制和外协工种。", field="category")
        # 状态在解码时已换成代号（页面叫法「在岗」「启用」也一样），和原值一样就是没改。
        changes = {key: value for key, value in values.items() if key in WRITABLE[self.kind]
                   and key != "business_code" and (before is None or not _same_column(key, value, before[key]))}
        if self._declares_empty_skills(values, before):
            changes["skill_codes"] = []
        return changes

    def _declares_empty_skills(self, values, before):
        # An exported provenance column keeps an unchanged empty skill list unchanged.
        # A bare writable [] remains an explicit request to declare no skills.
        return (self.kind == "operator" and before is not None and not before["skills_declared"]
                and values.get("skill_codes") == [] and "skills_declared" not in values)

    def _new_fields(self, changes, category, errored_fields):
        if self.kind == "op_type":
            changes.setdefault("category", category)
        elif "status" not in changes and "status" not in errored_fields:
            raise ValidationError("新增的记录必须填状态，这一行没有导入。请在" + _column(self.kind, "status") + "里填好状态。", field="status")

    def _clear_fields(self, changes):
        for key, value in changes.items():
            if value is None and key not in NULLABLE:
                raise ValidationError(_column(self.kind, key) + "不能用 \\N 清除，这一行没有导入。"
                                      + ("要移除全部工种，请填‘清除’。" if key in MULTI_CODES else ""), field=key)

    def _relation(self, value, field, kind):
        """文件里选的关联编号对应的永久编号，以及签进预检的关联资料（``related_fact``）。"""
        multiple = field in MULTI_CODES
        if not multiple and value is None:
            return None, None
        if not multiple:
            fact = self._selected_code(value, kind, field)
            return fact["identity"]["ref"], fact
        evidence = [self._selected_code(code, kind, field) for code in value]
        return sorted(item["identity"]["ref"] for item in evidence), evidence

    def _selected_code(self, code, kind, field):
        if type(code) is not str or not code.strip(PYTHON38_ISSPACE_CHARS):
            raise ValidationError(_column(self.kind, field) + "要填准确的编号，不能填空格或名称，这一行没有导入。请改填编号。", field=field)
        identity = self.preparation.find_identity(kind, code)
        if identity is None:
            if has_surrounding_py_space(code):
                raise ValidationError(_column(self.kind, field) + "要填准确的编号，不能填空格或名称，这一行没有导入。请改填编号。", field=field)
            raise ValidationError(_column(self.kind, field) + "里的编号 " + code + " 在资料里找不到，这一行没有导入。请先在资料总览新增它，或者改填已有编号。", field=field)
        return self.preparation.facts.raw_related(kind, identity.entity_key)


def proposed_fields(kind, code, before, payload, related):
    after = dict(before or {"business_code": code})
    after.update(payload["fields"])
    if "label" in payload:
        after["label"] = payload["label"]
    for field, facts in related.items():
        if type(facts) is list:
            after[field] = sorted(item["identity"]["entity_key"] for item in facts)
        else:
            after[field] = facts["identity"]["entity_key"] if facts else None
    if kind == "op_type" and not supports_source(after["category"], "external") and "default_merge_mode" not in payload["fields"]:
        after["default_merge_mode"] = None
    if before is not None:
        # Server-generated timestamp and changed relation provenance are not known until commit.
        after.pop("updated_at", None)
        if "skill_codes" in related:
            after["skills_declared"] = True
            after.pop("skill_details", None)
        if "status" in payload["fields"] and kind in ("operator", "supplier"):
            status = payload["fields"]["status"]
            after["inactive_reason"] = {"active": None, "inactive": "disabled"}.get(status, status)
    return after
