"""Resource changes prepared once from current rows and explicit relationships."""

from datetime import datetime

from core.errors import BusinessError, ErrorCode
from core.models.resource_capabilities import supports_source
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_resource_action import ResourceColumnRejected
from core.models.workbench_resource_input import normalize_resource_body, normalize_resource_input
from core.services.process.workflow_settlement import settle_part_workflows
from data.repositories.machine_repo import MachineRepository
from data.repositories.op_type_repo import OpTypeRepository
from data.repositories.operator_repo import OperatorRepository
from data.repositories.part_operation_repo import PartOperationRepository
from data.repositories.workbench_identity_repo import WorkbenchIdentityRepository
from data.repositories.workbench_resource_state_repo import WorkbenchResourceStateRepository

from .file_input import admit_imported_relation
from .projection import referenced_delete_message, resource_state_referenced
from .states import ResourceChange


def require_new_resource_code(kind, code, preparation) -> None:
    """表单新增的唯一重复编号守卫；文件新增分支已通过前置 identity 查无排除存在性，不重复查库内记录。"""
    if preparation.raw(kind, code) is None:
        return
    if kind == "supplier":
        raise WorkbenchCommandRejected("constraint_conflict", "供应商编号已经存在，请改用其他编号。")
    raise BusinessError(ErrorCode.DUPLICATE_ENTRY, "资源编号“" + code + "”已存在，请改用其他编号。")


class WorkbenchResourceService:
    def __init__(self, conn, kind, logger=None):
        self.conn, self.kind, self.logger = conn, kind, logger
        self.repo = WorkbenchResourceStateRepository(conn, logger=logger)
        self.identities = WorkbenchIdentityRepository(conn, logger=logger)
        self.rows = {"op_type": OpTypeRepository, "machine": MachineRepository, "operator": OperatorRepository}[kind](
            conn, logger=logger
        )

    def normalize_input(self, action, payload):
        return normalize_resource_input(self.kind, action, payload)

    def normalize_import_body(self, action, payload):
        return normalize_resource_body(self.kind, action, payload)

    def prepare(self, action, payload, checked, preparation):
        identity = None if action == "create" else preparation.identity(self.kind, checked["identity"]["ref"])
        code = payload["business_code"] if identity is None else identity.entity_key
        if action == "delete":
            if resource_state_referenced(self.kind, checked):
                raise WorkbenchCommandRejected("constraint_conflict", referenced_delete_message(self.kind))
            return ResourceChange(action, code, identity, {}, {})
        if action == "create":
            require_new_resource_code(self.kind, code, preparation)
        raw = {} if checked is None else checked["record"]
        fields = dict(payload["fields"])
        if "label" in payload:
            fields["name"] = payload["label"]
        related = {}
        if self.kind == "op_type":
            self._prepare_op_type(action, code, raw, fields, checked, preparation, related)
        elif self.kind == "machine":
            old_group = checked["profile"]["group_id"] if checked is not None and checked["profile"] else None
            group_update, desired_caps = self._resolve_machine_relations(
                payload["relationships"], old_group, preparation
            )
            self._finish_machine(code, old_group, group_update, desired_caps, preparation, related)
        else:
            old_shift = checked["profile"]["shift_profile_id"] if checked is not None and checked["profile"] else None
            shift_update, desired_skills = self._resolve_operator_relations(
                payload["relationships"], old_shift, preparation
            )
            self._finish_operator(
                raw, fields, checked, shift_update, desired_skills, preparation, related, for_import=False
            )
        changes = fields if action == "create" else {key: value for key, value in fields.items() if raw[key] != value}
        return ResourceChange(action, code, identity, changes, related)

    def prepare_import(self, code, identity, payload, checked, preparation, *, related):
        action = "create" if identity is None else "update"
        raw = {} if checked is None else checked["record"]
        fields = dict(payload["fields"])
        if "label" in payload:
            fields["name"] = payload["label"]
        related_changes = {}
        if self.kind == "op_type":
            self._prepare_op_type(action, code, raw, fields, checked, preparation, related_changes)
        elif self.kind == "machine":
            old_group = checked["profile"]["group_id"] if checked is not None and checked["profile"] else None
            group_update, desired_caps = self._import_machine_relations(related)
            self._finish_machine(code, old_group, group_update, desired_caps, preparation, related_changes)
        else:
            shift_update, desired_skills = self._import_operator_relations(related)
            self._finish_operator(
                raw, fields, checked, shift_update, desired_skills, preparation, related_changes, for_import=True
            )
        changes = fields if action == "create" else {key: value for key, value in fields.items() if raw[key] != value}
        return ResourceChange(action, code, identity, changes, related_changes)

    def _prepare_op_type(self, action, code, raw, fields, checked, preparation, related):
        if "name" in fields:
            owner = preparation.name_owner("op_type", fields["name"])
            if owner is not None and owner != code:
                raise BusinessError(
                    ErrorCode.DUPLICATE_ENTRY, "工种名称“" + fields["name"] + "”已存在，请改用其他名称。"
                )
        category = fields.get("category", raw.get("category", "internal"))
        profile = checked["profile"] if checked is not None else None
        if "default_merge_mode" in fields:
            mode = fields.pop("default_merge_mode")
            if mode is not None and not supports_source(category, "external"):
                raise ResourceColumnRejected(
                    "自制工种不能设置外协周期规则，请核对工种归属。",
                    column_field="default_merge_mode",
                )
            if mode != (profile["default_merge_mode"] if profile else None):
                related["policy"] = mode
        elif (
            action != "create"
            and not supports_source(category, "external")
            and profile is not None
            and profile["default_merge_mode"] is not None
        ):
            related["policy"] = None
        if (
            action != "create"
            and category != raw["category"]
            and category != "both"
            and any(checked["dependencies"].values())
        ):
            raise ResourceColumnRejected(
                "还有设备人员或工序在用这个工种，请先解除关联后再修改归属。",
                column_field="category",
            )

    @staticmethod
    def _resolve_machine_relations(relations, old_group, preparation):
        if "group_ref" not in relations:
            group_update = (False, None)
        elif relations["group_ref"] is None:
            group_update = (True, None)
        else:
            identity = preparation.identity("machine_group", relations["group_ref"])
            if identity.entity_key != old_group:
                preparation.selected_record("machine_group", identity)
            group_update = (True, identity.entity_key)
        desired = None
        if "op_type_refs" in relations:
            desired = set()
            for ref in relations["op_type_refs"]:
                identity = preparation.identity("op_type", ref)
                preparation.selected_record("op_type", identity, category="internal")
                desired.add(identity.entity_key)
        return group_update, desired

    @staticmethod
    def _import_machine_relations(related):
        if "group_code" not in related:
            group_update = (False, None)
        elif related["group_code"] is None:
            group_update = (True, None)
        else:
            group_update = (True, admit_imported_relation("machine_group", related["group_code"], field="group_code"))
        desired = None
        if "op_type_codes" in related:
            desired = {
                admit_imported_relation("op_type", item, field="op_type_codes", category="internal")
                for item in related["op_type_codes"]
            }
        return group_update, desired

    @staticmethod
    def _finish_machine(code, old_group, group_update, desired_caps, preparation, related):
        has_group, group = group_update
        if has_group and group != old_group:
            related["group"] = group
        if desired_caps is not None:
            existing = {
                row["op_type_id"] for row in preparation.facts.grouped("machine_capabilities", "machine_id")[code]
            }
            if existing != desired_caps:
                related["capabilities"] = existing, desired_caps

    @staticmethod
    def _resolve_operator_relations(relations, old_shift, preparation):
        if "shift_profile_ref" not in relations:
            shift_update = (False, None)
        elif relations["shift_profile_ref"] is None:
            shift_update = (True, None)
        else:
            identity = preparation.identity("shift_profile", relations["shift_profile_ref"])
            if identity.entity_key != old_shift:
                preparation.selected_record("shift_profile", identity)
            shift_update = (True, identity.entity_key)
        desired = None
        if "skill_refs" in relations:
            desired = set()
            for ref in relations["skill_refs"]:
                identity = preparation.identity("op_type", ref)
                preparation.selected_record("op_type", identity, category="internal")
                desired.add(identity.entity_key)
        return shift_update, desired

    @staticmethod
    def _import_operator_relations(related):
        if "shift_profile_code" not in related:
            shift_update = (False, None)
        elif related["shift_profile_code"] is None:
            shift_update = (True, None)
        else:
            shift_update = (
                True,
                admit_imported_relation("shift_profile", related["shift_profile_code"], field="shift_profile_code"),
            )
        desired = None
        if "skill_codes" in related:
            desired = {
                admit_imported_relation("op_type", item, field="skill_codes", category="internal")
                for item in related["skill_codes"]
            }
        return shift_update, desired

    @staticmethod
    def _finish_operator(raw, fields, checked, shift_update, desired_skills, preparation, related, *, for_import: bool):
        original = checked["profile"] if checked is not None else None
        default = {"shift_profile_id": None, "skills_declared": 0, "inactive_reason": None}
        profile = {key: original[key] for key in default} if original else dict(default)
        previous = dict(profile)
        if "status" in fields:
            requested = fields["status"]
            fields["status"] = "inactive" if requested == "leave" else requested
            profile["inactive_reason"] = {"active": None, "leave": "leave", "inactive": "disabled"}[requested]
            if fields["status"] != raw.get("status"):
                previous["inactive_reason"] = None
        has_shift, shift_id = shift_update
        if has_shift:
            profile["shift_profile_id"] = shift_id
        final_status = fields.get("status", raw.get("status"))
        final_shift_id = profile["shift_profile_id"]
        if final_status == "active" and final_shift_id is not None:
            shift_row = preparation.facts.raw_record("shift_profile", final_shift_id)
            if shift_row["status"] != "active":
                message = "当前绑定的班次已停用，人员不能置为在岗。请先更换为启用的班次，或清除班次绑定。"
                if for_import:
                    raise ResourceColumnRejected(message, column_field="shift_profile_code")
                raise WorkbenchCommandRejected("constraint_conflict", message)
        if desired_skills is not None:
            existing = {row["op_type_id"] for row in checked["skills"]} if checked is not None else set()
            if existing != desired_skills:
                related["skills"] = existing, desired_skills
            profile["skills_declared"] = 1
        if profile != previous or original is None and profile != default:
            related["profile"] = profile

    def _apply_related(self, code: str, related) -> None:
        if "policy" in related:
            self.repo.set_op_type_policy(code, related["policy"])
        if "group" in related:
            self.repo.set_machine_group(code, related["group"])
        if "capabilities" in related:
            self.repo.replace_machine_capabilities(code, *related["capabilities"])
        if "skills" in related:
            self.repo.replace_skills(code, *related["skills"])
        if "profile" in related:
            self.repo.set_operator_profile(code, **related["profile"])

    def apply_prepared_many(self, changes, *, now: datetime):
        """在外层命令事务里写入整批资源变更；工种类别有变时，对用到这些工种的零件用 ``now`` 结算一次工艺确认章。"""
        if not self.conn.in_transaction:
            raise RuntimeError("资源保存必须由工作台最外层事务负责。")
        created_codes = []
        affected_op_types = []
        for change in changes:
            code = change.business_code
            if change.action == "delete":
                self.rows.delete(code)
            elif change.action == "create":
                self.rows.create(code, change.fields)
                created_codes.append(code)
            elif change.fields:
                self.rows.update(code, change.fields)
                if self.kind == "op_type" and "category" in change.fields:
                    affected_op_types.append(code)
            self._apply_related(code, change.related)
        if affected_op_types:
            part_nos = PartOperationRepository(self.conn, logger=self.logger).part_nos_using_op_types(affected_op_types)
            settle_part_workflows(self.conn, part_nos, now=now)
        identities = self.identities.active_map(self.kind, created_codes) if created_codes else {}
        outcomes = []
        for change in changes:
            code = change.business_code
            # 新增在写入后才有身份，取刚生成的；更新和删除用准备时已准入的身份。
            identity = identities[code] if change.identity is None else change.identity
            changed = change.action != "update" or bool(change.fields or change.related)
            outcomes.append(
                WorkbenchCommandOutcome(
                    "committed" if changed else "unchanged",
                    {"entity_ref": identity.ref, "business_code": code},
                )
            )
        return outcomes

    def apply_prepared(self, change, *, now: datetime):
        return self.apply_prepared_many([change], now=now)[0]
