"""Linear snapshot indexing and whole-file validation for sparse hours edits.

Hours judge only the closure's template rows and their persisted confirmations: no reference catalog, supplier or
external-group diagnosis is read."""

from collections import defaultdict

from core.errors import ValidationError
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_resource_action import action_row, reject_action_row

from .file_hours_values import HOURS_FIELDS, assertions, flat_hours, hours_values
from .template_facts import ProcessRawFacts, part_workflows
from .zero_hours import zero_confirmation_required


class HoursFilePreview:
    def __init__(self, raw: ProcessRawFacts, target_ref):
        self.workflow, self.target_ref = part_workflows(raw), target_ref
        self.parts = {row["part_no"]: row for row in raw.parts}
        self.groups = {row["group_id"]: row for row in raw.groups}
        # PartOperations is unique on (part_no, seq).
        self.operations = {(row["part_no"], row["seq"]): row for row in raw.operations}
        self.members = defaultdict(list)
        for row in raw.operations:
            if row["status"] == "active" and row["ext_group_id"] is not None:
                self.members[row["ext_group_id"]].append(row)

    def resolve(self, code, sequence):
        """The row's part ref and operation."""
        part = self.parts.get(code)
        if part is None:
            if self.target_ref is not None:
                raise ValidationError("这一行不属于当前零件。请只导入当前零件的工序。", field="business_code")
            raise ValidationError("这个图号不存在，工时导入不会新增零件。请先到基础资料新增零件。", field="business_code")
        operation = self.operations.get((code, sequence))
        if operation is None or operation["status"] != "active":
            raise ValidationError("这道工序不存在或已停用。请到基础资料核对工序。", field="sequence")
        return part["ref"], operation

    def group(self, operation):
        """The stored group ``operation`` names, ``None`` when it names none; the composite foreign key keeps it in the
        operation's own part's closure."""
        key = operation["ext_group_id"]
        return None if key is None else self.groups[key]

    def _is_source_ready(self, operation):
        route = self.workflow.parts[operation["part_no"]].workflow["route"]
        return route["state"] == "confirmed" and self.workflow.confirmation(operation)["source"]["state"] == "confirmed"

    def source_ready(self, operation):
        if not self._is_source_ready(operation):
            raise WorkbenchCommandRejected("stage_not_ready", "目标工序的归属尚未确认或已过期，请先核对归属。", 422)

    def row(self, decoded):
        """The preview row of ``decoded``, plus the operation and external group it revises (``None`` when unlocated)."""
        row = action_row(decoded["row"], action="update")
        row.update(errors=list(decoded["errors"]), route_summary=None)
        values = decoded["values"]
        if "business_code" not in values or "sequence" not in values:
            # 解码层已报过这一格的错；认不出是哪道工序，后面的判定都跑不起来。工序确认同样先认编号再判工时。
            return row, None, None
        operation = group = None
        try:
            code, sequence = values["business_code"], values["sequence"]
            row.update(business_code=code, sequence=sequence)
            part_ref, operation = self.resolve(code, sequence)
            group = self.group(operation)
            row.update(entity_ref=part_ref, before=flat_hours(operation, group))
            assertions(values, operation, group)
            updates = hours_values(values, operation, group)
            # 归属确认过期只挡真正改工时的行；原样导回的行判不变。
            if any(updates[key] != row["before"][key] for key in updates):
                self.source_ready(operation)
            row["input"] = {"values": values, "hours": updates}
        except ValidationError as exc:
            # 认工序、核对列与工时取值的每个拒绝点都指明了字段。
            reject_action_row(row, exc.message, field=exc.field)
        except WorkbenchCommandRejected as exc:
            if exc.status >= 500:
                raise
            # A field rejection (the stage-input hours/cycle rules) points at its columns, a whole-row one at input.
            for field in exc.fields or ("input",):
                reject_action_row(row, str(exc), field=field, code=exc.code)
        return row, operation, group

    def group_values(self, located):
        entries, proposals, group_updates = defaultdict(list), {}, []
        for row, _operation, group in located:
            if group is not None:
                entries[group["group_id"]].append(row)
        for key, related in entries.items():
            supplied = [row["input"]["hours"]["group_total_days"] for row in related
                        if row["input"] and "group_total_days" in row["input"]["hours"]]
            if not supplied:
                continue
            if any(value != supplied[0] for value in supplied[1:]):
                for row in related:
                    reject_action_row(row, "同一个合并组的周期在文件中不一致，这批不能写入。请统一后重新导入。",
                                      field="group_total_days", code="group_value_conflict")
                continue
            group = self.groups[key]
            if not self.valid_members(group):
                for row in related:
                    reject_action_row(row, "合并组里有不合法的成员，工时导入不能改它的关系。请到基础资料核对外协组。", code="group_invalid")
                continue
            changed = supplied[0] != group["total_days"]
            if changed and not all(self._is_source_ready(member) for member in self.members[key]):
                for row in related:
                    reject_action_row(row, "目标工序的归属尚未确认或已过期，请先核对归属。", code="stage_not_ready")
                continue
            proposals[key] = supplied[0]
            if changed:
                group_updates.append((group, supplied[0]))
        return proposals, group_updates

    def valid_members(self, group):
        return all(member["source"] == "external" and group["start_seq"] <= member["seq"] <= group["end_seq"]
                   for member in self.members[group["group_id"]])

    def finish(self, row, operation, group, proposals):
        if row["input"] is None:
            return
        updates = row["input"]["hours"]
        after = dict(row["before"])
        after.update(updates)
        if group is not None and group["group_id"] in proposals:
            after["group_total_days"] = proposals[group["group_id"]]
        row["after"] = after
        row["changes"] = {key: {"before": row["before"][key], "after": after[key]} for key in HOURS_FIELDS
                          if row["before"][key] != after[key]}
        if row["errors"]:
            return
        row["result"] = "update" if row["changes"] else "unchanged"
        confirmation = self.workflow.confirmation(operation)
        row["requires_confirmation"] = bool(row["changes"]) and zero_confirmation_required(
            row["before"], after, confirmation
        )
        if row["requires_confirmation"]:
            row["warnings"] = [{"row": row["row"], "field": "unit_hours", "code": "zero_unit_hours_review",
                                "message": "单件工时为 0，排产只计算换型工时，数量增加不会增加加工时长。"}]

    def build(self, decoded_rows):
        """The preview rows, the public extra, and ``(located_operations, group_updates)`` for ``apply_rows``."""
        located = [self.row(decoded) for decoded in decoded_rows]
        rows = [row for row, _operation, _group in located]
        proposals, group_updates = self.group_values(located)
        for row, operation, group in located:
            self.finish(row, operation, group, proposals)
        extra = {"affected_groups": [], "zero_review_required": any(row["requires_confirmation"] for row in rows)}
        return rows, extra, ([(row, operation) for row, operation, _group in located], group_updates)
