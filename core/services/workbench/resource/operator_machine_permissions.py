"""人员详情的可操作设备：矩阵候选读取，以及整份清单的预检与原子替换。"""

from core.errors import ValidationError
from core.models.enums import SKILL_LEVEL_VALUES, YESNO_VALUES
from core.models.resource_capabilities import authorization_applies, machine_type_index
from core.models.workbench_action_values import AtomicActionPreview
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_resource_action import resource_refs
from core.models.workbench_resource_query import ResourcePageRequest
from core.services.personnel.operator_machine_changes import LINK_FIELDS, prepare_operator_machine_changes
from core.services.personnel.operator_machine_service import OperatorMachineService
from core.services.personnel.operator_qualification import OperatorQualificationService
from data.repositories.workbench_resource_table_repo import WorkbenchResourceTableRepository

from .queries import WorkbenchResourceQueryService

OPERATION = "operator.machine_permissions"


def permission_row(number, related, diff):
    """授权预检的一行。``related`` 是对面那一端的关联资料（人员侧是设备，设备侧是人员），
    结果、修改前后和改动明细都取共同差异 ``diff``。"""
    return {
        "row": number,
        "entity_ref": related["identity"]["ref"],
        "business_code": related["identity"]["entity_key"],
        "label": related["record"]["name"],
        "result": diff.result,
        "before": diff.before,
        "after": diff.after,
        "changes": diff.changes,
        "errors": [],
    }


def operator_facts(tables, codes):
    """``codes`` 这些人的档案（按工号，没有档案的人不在里面）与技能资格（``OperatorQualificationService.project_facts``：
    未登记技能为 ``None``）。"""
    profiles = {row["operator_id"]: row for row in tables.relation_rows("operator_profiles", (("operator_id", codes),))}
    skills = tables.relation_rows("skills", (("operator_id", codes),))
    return profiles, OperatorQualificationService.project_facts(
        [
            {"operator_id": code, "skills_declared": profiles[code]["skills_declared"] if code in profiles else None}
            for code in codes
        ],
        skills,
    )


class WorkbenchOperatorMachinePermissions:
    def __init__(self, conn, logger=None):
        self.conn, self.logger = conn, logger
        self.reader = WorkbenchResourceQueryService(conn, "operator", logger)
        self.domain = OperatorMachineService(conn, logger=logger)

    def machine_choices(self, operator_ref):
        """矩阵的候选设备：调用方读快照里的全部设备（不分页）及其工种，每台另标这个人在它上面的授权算不算数
        （``authorization_applies``）。已授权的设备都在里面，矩阵按工种分组展示，不会漏掉任何一条授权。"""
        identity, _record = self.reader.resolve_record(operator_ref)
        tables = WorkbenchResourceTableRepository(self.conn, self.logger)
        qualification = operator_facts(tables, [identity.entity_key])[1][identity.entity_key]
        machines, machine_refs = self.reader.repo.toolbar_records(ResourcePageRequest(kind="machine"))
        codes = [row["machine_id"] for row in machines]
        types = machine_type_index(machines, tables.relation_rows("machine_capabilities", (("machine_id", codes),)))
        type_codes = sorted(set().union(*types.values()))
        type_refs = {row["entity_key"]: row["ref"] for row in tables.identities_by_codes("op_type", type_codes)}
        machine_ref = {row["business_code"]: row["ref"] for row in machine_refs}
        return {
            "operator_ref": identity.ref,
            "op_types": [
                {"ref": type_refs[row["op_type_id"]], "business_code": row["op_type_id"], "label": row["name"]}
                for row in tables.raw_rows("op_type", type_codes)
            ],
            "machines": [
                {
                    "machine_ref": machine_ref[row["machine_id"]],
                    "business_code": row["machine_id"],
                    "label": row["name"],
                    "status": row["status"],
                    "op_type_refs": [type_refs[code] for code in sorted(types[row["machine_id"]])],
                    "qualified": authorization_applies(qualification, types[row["machine_id"]]),
                }
                for row in sorted(machines, key=lambda item: item["machine_id"])
            ],
        }

    def preview(self, operator_ref, permissions):
        """Normalize in memory first, then capture the closure inside a read snapshot."""
        requested = self._normalize(permissions)
        with self.reader.read_snapshot(capture_fingerprint=False):
            return self._prepare(operator_ref, requested)[0]

    def _prepare(self, operator_ref, requested):
        """人员是写入主体，所选设备只按永久编号捕获。已授权设备与新选设备是同一份关联资料（``related_fact``）：
        前者已在人员写状态里，后者另记在 ``expected_new_machines``，两者都签进预检文档，确认时整份重算比对。
        整份清单就是请求：列出的设备按所填属性保存，已授权却没列出的设备解除授权。"""
        requested_by_ref = {row["machine_ref"]: row for row in requested}
        preparation = self.reader.preparation(refs=[operator_ref], selected_refs=list(requested_by_ref))
        identity = preparation.identity("operator", operator_ref)
        code = identity.entity_key
        before = preparation.state("operator", code)
        machines = {item["identity"]["ref"]: item for item in before["authorized_machines"]}
        new_machines = {
            ref: preparation.facts.raw_related("machine", preparation.identity("machine", ref).entity_key)
            for ref in sorted(requested_by_ref.keys() - machines.keys())
        }
        machines.update(new_machines)
        refs = sorted(machines)
        keys = {ref: (code, machines[ref]["identity"]["entity_key"]) for ref in refs}
        changes = prepare_operator_machine_changes(
            before["machine_authorizations"],
            {
                keys[ref]: {key: requested_by_ref[ref][key] for key in LINK_FIELDS} if ref in requested_by_ref else None
                for ref in refs
            },
        )
        rows = [permission_row(number, machines[ref], changes.diffs[keys[ref]]) for number, ref in enumerate(refs, 1)]
        request = {
            "operator_ref": operator_ref,
            "machine_permissions": requested,
            "expected_operator": before,
            "expected_new_machines": new_machines,
        }
        return AtomicActionPreview.build(OPERATION, request, rows), changes, identity

    @staticmethod
    def _normalize(permissions):
        """表单只收存储代号；主操是每台设备各自的属性，一个人可以有多台主操设备。"""
        if type(permissions) is not list:
            raise ValidationError("可操作设备必须是完整的关联列表。", field="machine_permissions")
        if any(
            type(row) is not dict or set(row) != {"machine_ref", "skill_level", "is_primary"} for row in permissions
        ):
            raise ValidationError("每台设备需包含设备编号、技能等级和主操标记。", field="machine_permissions")
        resource_refs([row["machine_ref"] for row in permissions], allow_empty=True)
        if any(
            row["skill_level"] not in SKILL_LEVEL_VALUES or row["is_primary"] not in YESNO_VALUES for row in permissions
        ):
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
        return WorkbenchCommandOutcome(
            "committed" if count else "unchanged",
            {
                "entity_ref": identity.ref,
                "business_code": identity.entity_key,
                "permission_count": len(request["machine_permissions"]),
                "changed_count": count,
            },
        )
