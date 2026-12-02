"""Preview and atomically replace one operator's explicit machine permissions."""

from core.errors import ValidationError
from core.models.enums import SKILL_LEVEL_VALUES, YESNO_VALUES
from core.models.operator_machine import OperatorMachine
from core.models.workbench_action_values import AtomicActionPreview
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_resource_action import resource_refs
from core.services.personnel.operator_machine_service import OperatorMachineService

from .projection import permission_rows
from .queries import WorkbenchResourceQueryService

OPERATION = "operator.machine_permissions"


def _row_result(old, target):
    return "new" if old is None else "delete" if target is None else "unchanged" if old == target else "update"


def _field_changes(old, target):
    result = {}
    for key in ("skill_level", "is_primary"):
        before = old[key] if old is not None else None
        after = target[key] if target is not None else None
        if before != after:
            result[key] = [before, after]
    return result


def _permission_row(number, machine, previous, target):
    """``machine`` 是这台设备的关联资料（``related_fact``），行里显示它的编号与名称。"""
    old = {key: previous[key] for key in ("machine_ref", "skill_level", "is_primary")} if previous else None
    return {"row": number, "entity_ref": machine["identity"]["ref"], "business_code": machine["identity"]["entity_key"],
            "label": machine["record"]["name"], "result": _row_result(old, target), "before": old, "after": target,
            "changes": _field_changes(old, target), "errors": []}


class WorkbenchOperatorMachinePermissions:
    def __init__(self, conn, logger=None):
        self.conn = conn
        self.reader = WorkbenchResourceQueryService(conn, "operator", logger)
        self.domain = OperatorMachineService(conn, logger=logger)

    def preview(self, operator_ref, permissions):
        """Normalize in memory first, then capture the closure inside a read snapshot."""
        requested = self._normalize(permissions)
        with self.reader.read_snapshot(capture_fingerprint=False):
            return self._prepare(operator_ref, requested)[0]

    def _prepare(self, operator_ref, requested):
        """人员是写入主体，所选设备只按永久编号捕获。已授权设备与新选设备是同一份关联资料（``related_fact``）：
        前者已在人员写状态里，后者另记在 ``expected_new_machines``，两者都签进预检文档，确认时整份重算比对。"""
        requested_by_ref = {row["machine_ref"]: row for row in requested}
        preparation = self.reader.preparation(refs=[operator_ref], selected_refs=list(requested_by_ref))
        identity = preparation.identity("operator", operator_ref)
        code = identity.entity_key
        before = preparation.state("operator", code)
        old_rows = {row["machine_ref"]: row for row in permission_rows(before)}
        new_machines = {ref: preparation.facts.raw_related("machine", preparation.identity("machine", ref).entity_key)
                        for ref in sorted(requested_by_ref.keys() - old_rows.keys())}
        machines = {item["identity"]["ref"]: item for item in before["authorized_machines"]}
        machines.update(new_machines)
        rows = [_permission_row(number, machines[ref], old_rows.get(ref), requested_by_ref.get(ref))
                for number, ref in enumerate(sorted(machines), 1)]
        request = {"operator_ref": operator_ref, "machine_permissions": requested,
                   "expected_operator": before, "expected_new_machines": new_machines}
        targets = [OperatorMachine(code, row["business_code"], row["after"]["skill_level"],
                                   row["after"]["is_primary"])
                   for row in rows if row["result"] in ("new", "update")]
        removed = [(code, row["business_code"]) for row in rows if row["result"] == "delete"]
        changes = self.domain.prepare_changes(preparation.authorizations("operator", code), targets, removed=removed)
        return AtomicActionPreview.build(OPERATION, request, rows), changes, identity

    @staticmethod
    def _normalize(permissions):
        """表单只收存储代号；主操是每台设备各自的属性，一个人可以有多台主操设备。"""
        if type(permissions) is not list:
            raise ValidationError("可操作设备必须是完整的关联列表。", field="machine_permissions")
        if any(type(row) is not dict or set(row) != {"machine_ref", "skill_level", "is_primary"} for row in permissions):
            raise ValidationError("每台设备需包含设备编号、技能等级和主操标记。", field="machine_permissions")
        resource_refs([row["machine_ref"] for row in permissions], allow_empty=True)
        if any(row["skill_level"] not in SKILL_LEVEL_VALUES or row["is_primary"] not in YESNO_VALUES for row in permissions):
            raise ValidationError("请选择有效的技能等级和主操标记。", field="machine_permissions")
        return sorted(permissions, key=lambda row: row["machine_ref"])

    def confirm(self, preview):
        if not self.conn.in_transaction:
            raise RuntimeError("设备授权保存必须由工作台命令事务负责。")
        request = preview.as_dict()["request"]
        try:
            current, changes, identity = self._prepare(request["operator_ref"], request["machine_permissions"])
        except WorkbenchCommandRejected as exc:
            raise WorkbenchCommandRejected("stale_write", "人员、设备或关联已变化，请重新预检。") from exc
        rows = preview.check_current(current)["rows"]
        self.domain.apply_changes(changes)
        count = sum(row["result"] != "unchanged" for row in rows)
        return WorkbenchCommandOutcome("committed" if count else "unchanged",
                                       {"entity_ref": identity.ref, "business_code": identity.entity_key,
                                        "permission_count": len(request["machine_permissions"]), "changed_count": count})
