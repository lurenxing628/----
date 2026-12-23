"""设备详情的可操作人员：授权区读取，以及这台设备整份人员清单的预检与原子替换。

与人员详情的可操作设备是同一张授权表的另一端，走同一份差异原语：勾上的人保留原有技能等级和主操，
新勾的人按普通、非主操新增，取消勾选即解除。写入不核人员是否停用、技能是否匹配（与人员侧、文件一致）；
“只列启用且合格的人”只约束可新增的候选展示。
"""

from core.models.resource_capabilities import authorization_applies
from core.models.workbench_action_values import AtomicActionPreview
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_resource_action import resource_refs
from core.models.workbench_resource_query import ResourcePageRequest
from core.models.workbench_resource_status import public_resource_status
from core.services.personnel.operator_machine_changes import prepare_operator_machine_changes
from core.services.personnel.operator_machine_service import OperatorMachineService

from .operator_machine_permissions import operator_facts, permission_row
from .queries import WorkbenchResourceQueryService

OPERATION = "machine.operator_permissions"


def _current(preparation, code):
    """写票与预检签入的这台设备的事实：设备写状态（身份修订随它的任何授权变化推进），
    以及现有每条授权连同人员的关联资料（``related_fact``）。"""
    return {
        "machine": preparation.state("machine", code),
        "authorizations": [
            {
                "operator": preparation.facts.raw_related("operator", row["operator_id"]),
                "skill_level": row["skill_level"],
                "is_primary": row["is_primary"],
            }
            for row in preparation.authorizations("machine", code)
        ],
    }


class WorkbenchMachineOperatorPermissions:
    def __init__(self, conn, logger=None):
        self.conn = conn
        self.reader = WorkbenchResourceQueryService(conn, "machine", logger)
        self.domain = OperatorMachineService(conn, logger=logger)

    def snapshot(self, machine_ref):
        """授权区的一次读取（在调用方的读快照里）：写票要绑定的当前事实，以及面板列出的人员——
        这台设备现有的全部授权人员（含停用、技能已不匹配的），加上启用且合格、尚未授权的可新增人员。"""
        preparation = self.reader.preparation(refs=[machine_ref], machine_authorizations=True)
        code = preparation.identity("machine", machine_ref).entity_key
        current = _current(preparation, code)
        types = {item["identity"]["entity_key"] for item in current["machine"]["op_types"]}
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
        return current, rows

    def preview(self, machine_ref, operator_refs):
        """Normalize in memory first, then capture the closure inside a read snapshot."""
        requested = sorted(resource_refs(operator_refs, allow_empty=True))
        with self.reader.read_snapshot(capture_fingerprint=False):
            return self._prepare(machine_ref, requested)[0]

    def _prepare(self, machine_ref, requested):
        """设备是写入主体。整份人员清单就是请求：列出的人保留或新增授权，已授权却没列出的人解除授权。
        已授权人员与新选人员签同一份关联资料，前者在 ``expected_machine`` 里，后者另记在 ``expected_new_operators``。"""
        preparation = self.reader.preparation(refs=[machine_ref], selected_refs=requested, machine_authorizations=True)
        identity = preparation.identity("machine", machine_ref)
        code = identity.entity_key
        current = _current(preparation, code)
        operators = {item["operator"]["identity"]["ref"]: item["operator"] for item in current["authorizations"]}
        new_operators = {
            ref: preparation.facts.raw_related("operator", preparation.identity("operator", ref).entity_key)
            for ref in sorted(set(requested) - operators.keys())
        }
        operators.update(new_operators)
        refs, selected = sorted(operators), set(requested)
        keys = {ref: (operators[ref]["identity"]["entity_key"], code) for ref in refs}
        changes = prepare_operator_machine_changes(
            preparation.authorizations("machine", code), {keys[ref]: {} if ref in selected else None for ref in refs}
        )
        rows = [permission_row(number, operators[ref], changes.diffs[keys[ref]]) for number, ref in enumerate(refs, 1)]
        request = {
            "machine_ref": machine_ref,
            "operator_refs": requested,
            "expected_machine": current,
            "expected_new_operators": new_operators,
        }
        return AtomicActionPreview.build(OPERATION, request, rows), changes, identity

    def confirm(self, preview):
        if not self.conn.in_transaction:
            raise RuntimeError("设备授权保存必须由工作台命令事务负责。")
        request = preview.as_dict()["request"]
        try:
            current, changes, identity = self._prepare(request["machine_ref"], request["operator_refs"])
        except WorkbenchCommandRejected as exc:
            raise WorkbenchCommandRejected("stale_write", "设备、人员或关联已变化，请重新预检。") from exc
        rows = preview.check_current(current)["rows"]
        self.domain.apply_changes(changes)
        count = sum(row["result"] != "unchanged" for row in rows)
        return WorkbenchCommandOutcome(
            "committed" if count else "unchanged",
            {
                "entity_ref": identity.ref,
                "business_code": identity.entity_key,
                "permission_count": len(request["operator_refs"]),
                "changed_count": count,
            },
        )
