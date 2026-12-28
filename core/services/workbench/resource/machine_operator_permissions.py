"""设备详情的可操作人员：授权区读取，以及单步稀疏变动对的原子保存。

与人员详情的可操作设备是同一张授权表的另一端，走同一份差异原语。
仅 ``add`` 核设备启用、人员在岗启用及技能资格；``remove`` 跳过在岗/启用/资格校验，无条件允许解除历史授权。
"""

from core.errors import ValidationError
from core.models.resource_capabilities import authorization_applies
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_resource_action import resource_refs
from core.models.workbench_resource_query import ResourcePageRequest
from core.models.workbench_resource_status import public_resource_status
from core.services.personnel.operator_machine_changes import LINK_FIELDS, NEW_LINK, prepare_operator_machine_changes
from core.services.personnel.operator_machine_service import OperatorMachineService
from core.shared.key_sets import keys_conform

from .operator_machine_permissions import admit_link_state, operator_facts
from .queries import WorkbenchResourceQueryService

OPERATION = "machine.operator_permissions"
_STALE_MESSAGE = "设备、人员或授权已变化，还没有保存。请刷新页面后重新核对。"


class WorkbenchMachineOperatorPermissions:
    def __init__(self, conn, logger=None):
        self.conn = conn
        self.reader = WorkbenchResourceQueryService(conn, "machine", logger)
        self.domain = OperatorMachineService(conn, logger=logger)

    def snapshot(self, machine_ref):
        """授权区的一次读取（在调用方的读快照里）：列出这台设备现有的全部授权人员（含停用、技能已不匹配的），
        加上启用且合格、尚未授权的可新增人员。"""
        preparation = self.reader.preparation(refs=[machine_ref], machine_authorizations=True)
        code = preparation.identity("machine", machine_ref).entity_key
        machine_state = preparation.state("machine", code)
        types = {item["identity"]["entity_key"] for item in machine_state["op_types"]}
        links = {row["operator_id"]: row for row in preparation.authorizations("machine", code)}
        operators, operator_refs = self.reader.repo.toolbar_records(ResourcePageRequest(kind="operator"))
        profiles, qualifications = operator_facts(preparation.facts.repo, [row["operator_id"] for row in operators])
        refs = {row["business_code"]: row["ref"] for row in operator_refs}
        rows = []
        for record in sorted(operators, key=lambda item: item["operator_id"]):
            operator = record["operator_id"]
            status = public_resource_status("operator", record["status"], profiles.get(operator))
            qualified = authorization_applies(qualifications[operator], types)
            link = links.get(operator)
            if link is None and not (status == "active" and qualified):
                continue
            rows.append(
                {
                    "operator_ref": refs[operator],
                    "business_code": operator,
                    "label": record["name"],
                    "status": status,
                    "qualified": qualified,
                    "authorization": None
                    if link is None
                    else {"skill_level": link["skill_level"], "is_primary": link["is_primary"]},
                }
            )
        return rows

    @staticmethod
    def normalize_changes(changes):
        if type(changes) is not list:
            raise ValidationError("可操作人员变更必须是变动列表。", field="changes")
        normalized = []
        refs = []
        for index, row in enumerate(changes):
            path = f"changes.{index}"
            if not keys_conform(row, ("operator_ref", "op", "before_state", "after_state")):
                raise ValidationError("每条人员授权变更需包含人员编号、操作类型和变更前后状态。", field=path)
            op = row["op"]
            if op not in ("add", "remove"):
                raise ValidationError("设备侧授权只支持新增或解除人员。", field=path + ".op")
            before_raw, after_raw = row["before_state"], row["after_state"]
            if op == "add":
                if before_raw is not None:
                    raise ValidationError("新增授权的变更前状态必须为空。", field=path + ".before_state")
                before_state = None
                if after_raw == {}:
                    after_state = dict(NEW_LINK)
                else:
                    after_state = admit_link_state(after_raw, path + ".after_state")
            else:
                before_state = admit_link_state(before_raw, path + ".before_state")
                if after_raw is not None:
                    raise ValidationError("解除授权的变更后状态必须为空。", field=path + ".after_state")
                after_state = None
            refs.append(row["operator_ref"])
            normalized.append(
                {
                    "operator_ref": row["operator_ref"],
                    "op": op,
                    "before_state": before_state,
                    "after_state": after_state,
                }
            )
        resource_refs(refs, allow_empty=True)
        return sorted(normalized, key=lambda item: item["operator_ref"])

    def apply_changes(self, machine_ref, changes):
        """在写锁内逐对核验 ``before_state``；仅 ``add`` 核设备启用、人员在岗与技能资格，``remove`` 跳过。"""
        if not self.conn.in_transaction:
            raise RuntimeError("设备授权保存必须由工作台命令事务负责。")
        target_refs = [item["operator_ref"] for item in changes]
        try:
            preparation = self.reader.preparation(
                refs=[machine_ref], selected_refs=target_refs, machine_authorizations=True
            )
            identity = preparation.identity("machine", machine_ref)
            operator_identities = {ref: preparation.identity("operator", ref) for ref in target_refs}
        except WorkbenchCommandRejected as exc:
            raise WorkbenchCommandRejected("stale_write", _STALE_MESSAGE) from exc
        code = identity.entity_key
        machine_state = preparation.state("machine", code)
        existing_rows = preparation.authorizations("machine", code)
        current_by_operator = {row["operator_id"]: {key: row[key] for key in LINK_FIELDS} for row in existing_rows}

        add_codes = sorted(
            {operator_identities[item["operator_ref"]].entity_key for item in changes if item["op"] == "add"}
        )
        profiles = {}
        qualifications = {}
        operator_rows = {}
        machine_op_types = set()
        if add_codes:
            if machine_state["record"]["status"] != "active":
                raise WorkbenchCommandRejected("constraint_conflict", "这台设备当前未启用，不能新增授权人员。")
            machine_op_types = {item["identity"]["entity_key"] for item in machine_state["op_types"]}
            tables = preparation.facts.repo
            operator_rows = {row["operator_id"]: row for row in tables.raw_rows("operator", add_codes)}
            profiles, qualifications = operator_facts(tables, add_codes)

        requested = {}
        for item in changes:
            op_code = operator_identities[item["operator_ref"]].entity_key
            if current_by_operator.get(op_code) != item["before_state"]:
                raise WorkbenchCommandRejected("stale_write", _STALE_MESSAGE)
            if item["op"] == "add":
                op_row = operator_rows[op_code]
                op_status = public_resource_status("operator", op_row["status"], profiles.get(op_code))
                if op_status != "active":
                    raise WorkbenchCommandRejected(
                        "constraint_conflict", f"人员“{op_row['name']}”当前不在岗或已停用，不能新增授权。"
                    )
                if not authorization_applies(qualifications[op_code], machine_op_types):
                    raise WorkbenchCommandRejected(
                        "constraint_conflict", f"人员“{op_row['name']}”不具备这台设备所需工种资格，不能新增授权。"
                    )
            requested[(op_code, code)] = item["after_state"]

        planned = prepare_operator_machine_changes(existing_rows, requested)
        self.domain.apply_changes(planned)
        changed_count = sum(diff.result != "unchanged" for diff in planned.diffs.values())
        final_count = len(current_by_operator) + len(planned.added) - len(planned.removed)
        return WorkbenchCommandOutcome(
            "committed" if changed_count else "unchanged",
            {
                "entity_ref": identity.ref,
                "business_code": code,
                "permission_count": final_count,
                "changed_count": changed_count,
            },
        )
