"""人员详情的可操作设备：矩阵候选读取，以及单步稀疏变动对的原子保存。"""

from core.errors import ValidationError
from core.models.enums import SKILL_LEVEL_VALUES, YESNO_VALUES
from core.models.resource_capabilities import authorization_applies, machine_type_index
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_resource_action import resource_refs
from core.models.workbench_resource_query import ResourcePageRequest
from core.models.workbench_resource_status import public_resource_status
from core.services.personnel.operator_machine_changes import LINK_FIELDS, prepare_operator_machine_changes
from core.services.personnel.operator_machine_service import OperatorMachineService
from core.services.personnel.operator_qualification import OperatorQualificationService
from core.shared.key_sets import keys_conform
from data.repositories.workbench_resource_table_repo import WorkbenchResourceTableRepository

from .queries import WorkbenchResourceQueryService

OPERATION = "operator.machine_permissions"
_STALE_MESSAGE = "人员、设备或授权已变化，还没有保存。请刷新页面后重新核对。"


def admit_link_state(value, field):
    if type(value) is not dict or set(value) != set(LINK_FIELDS):
        raise ValidationError("授权属性需包含技能等级和主操标记。", field=field)
    if value["skill_level"] not in SKILL_LEVEL_VALUES or value["is_primary"] not in YESNO_VALUES:
        raise ValidationError("请选择有效的技能等级和主操标记。", field=field)
    return {"skill_level": value["skill_level"], "is_primary": value["is_primary"]}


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

    @staticmethod
    def normalize_changes(changes):
        if type(changes) is not list:
            raise ValidationError("可操作设备变更必须是变动列表。", field="changes")
        normalized = []
        refs = []
        for index, row in enumerate(changes):
            path = f"changes.{index}"
            if not keys_conform(row, ("machine_ref", "op", "before_state", "after_state")):
                raise ValidationError("每条设备授权变更需包含设备编号、操作类型和变更前后状态。", field=path)
            op = row["op"]
            if op not in ("add", "update", "remove"):
                raise ValidationError("不支持的授权变更操作。", field=path + ".op")
            before_raw, after_raw = row["before_state"], row["after_state"]
            if op == "add":
                if before_raw is not None:
                    raise ValidationError("新增授权的变更前状态必须为空。", field=path + ".before_state")
                before_state = None
                after_state = admit_link_state(after_raw, path + ".after_state")
            elif op == "update":
                before_state = admit_link_state(before_raw, path + ".before_state")
                after_state = admit_link_state(after_raw, path + ".after_state")
            else:
                before_state = admit_link_state(before_raw, path + ".before_state")
                if after_raw is not None:
                    raise ValidationError("解除授权的变更后状态必须为空。", field=path + ".after_state")
                after_state = None
            refs.append(row["machine_ref"])
            normalized.append(
                {
                    "machine_ref": row["machine_ref"],
                    "op": op,
                    "before_state": before_state,
                    "after_state": after_state,
                }
            )
        resource_refs(refs, allow_empty=True)
        return sorted(normalized, key=lambda item: item["machine_ref"])

    def apply_changes(self, operator_ref, changes):
        """在写锁内逐对核验 ``before_state``；仅 ``add`` / ``update`` 核人员在岗、设备启用与技能资格，``remove`` 跳过。"""
        if not self.conn.in_transaction:
            raise RuntimeError("设备授权保存必须由工作台命令事务负责。")
        target_refs = [item["machine_ref"] for item in changes]
        try:
            preparation = self.reader.preparation(refs=[operator_ref], selected_refs=target_refs)
            identity = preparation.identity("operator", operator_ref)
            machine_identities = {ref: preparation.identity("machine", ref) for ref in target_refs}
        except WorkbenchCommandRejected as exc:
            raise WorkbenchCommandRejected("stale_write", _STALE_MESSAGE) from exc
        code = identity.entity_key
        before = preparation.state("operator", code)
        current_by_machine = {
            row["machine_id"]: {key: row[key] for key in LINK_FIELDS} for row in before["machine_authorizations"]
        }
        need_qualification = any(item["op"] in ("add", "update") for item in changes)
        qualification = None
        machine_types = {}
        machine_rows = {}
        if need_qualification:
            op_status = public_resource_status("operator", before["record"]["status"], before.get("profile"))
            if op_status != "active":
                raise WorkbenchCommandRejected(
                    "constraint_conflict", "人员当前不在岗或已停用，不能新增或调整设备授权。"
                )
            tables = preparation.facts.repo
            qualification = operator_facts(tables, [code])[1][code]
            checked_codes = sorted(
                {machine_identities[item["machine_ref"]].entity_key for item in changes if item["op"] != "remove"}
            )
            raw_machines = tables.raw_rows("machine", checked_codes)
            machine_rows = {row["machine_id"]: row for row in raw_machines}
            machine_types = machine_type_index(
                raw_machines, tables.relation_rows("machine_capabilities", (("machine_id", checked_codes),))
            )

        requested = {}
        for item in changes:
            machine_code = machine_identities[item["machine_ref"]].entity_key
            if current_by_machine.get(machine_code) != item["before_state"]:
                raise WorkbenchCommandRejected("stale_write", _STALE_MESSAGE)
            if item["op"] in ("add", "update"):
                machine = machine_rows[machine_code]
                if machine["status"] != "active":
                    raise WorkbenchCommandRejected(
                        "constraint_conflict", f"设备“{machine['name']}”当前未启用，不能新增或调整授权。"
                    )
                if not authorization_applies(qualification, machine_types[machine_code]):
                    raise WorkbenchCommandRejected(
                        "constraint_conflict", f"该人员不具备设备“{machine['name']}”所需工种资格，不能新增或调整授权。"
                    )
            requested[(code, machine_code)] = item["after_state"]

        planned = prepare_operator_machine_changes(before["machine_authorizations"], requested)
        self.domain.apply_changes(planned)
        changed_count = sum(diff.result != "unchanged" for diff in planned.diffs.values())
        final_count = len(current_by_machine) + len(planned.added) - len(planned.removed)
        return WorkbenchCommandOutcome(
            "committed" if changed_count else "unchanged",
            {
                "entity_ref": identity.ref,
                "business_code": code,
                "permission_count": final_count,
                "changed_count": changed_count,
            },
        )
