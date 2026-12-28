"""Equipment groups and rotating shifts use the shared prepared-change write path."""

from datetime import datetime

from core.errors import ValidationError
from core.models.calendar_periods import shift_pattern_fields
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_resource_input import normalize_resource_input
from data.repositories.workbench_identity_repo import WorkbenchIdentityRepository
from data.repositories.workbench_resource_state_repo import WorkbenchResourceStateRepository

from .projection import referenced_delete_message, resource_state_referenced
from .states import ResourceChange

_KIND_NAMES = {"machine_group": "设备组", "shift_profile": "班次档"}


class WorkbenchResourceCatalogService:
    def __init__(self, conn, kind, logger=None):
        self.conn, self.kind = conn, kind
        self.repo = WorkbenchResourceStateRepository(conn, logger=logger)
        self.identities = WorkbenchIdentityRepository(conn, logger=logger)

    def normalize_input(self, action, payload):
        return normalize_resource_input(self.kind, action, payload)

    def prepare(self, action, payload, checked, preparation):
        identity = None if action == "create" else preparation.identity(self.kind, checked["identity"]["ref"])
        code = payload["business_code"] if identity is None else identity.entity_key
        if action == "delete":
            if resource_state_referenced(self.kind, checked):
                raise WorkbenchCommandRejected("constraint_conflict", referenced_delete_message(self.kind))
            return ResourceChange(action, code, identity, {}, {})
        if action == "create" and preparation.raw(self.kind, code) is not None:
            raise WorkbenchCommandRejected(
                "constraint_conflict", "这个" + _KIND_NAMES[self.kind] + "编号已经存在，请换一个编号。"
            )
        fields = dict(payload["fields"])
        pattern = fields.pop("pattern", None)
        if "label" in payload:
            fields["name"] = payload["label"]
            owner = preparation.name_owner(self.kind, fields["name"])
            if owner is not None and owner != code:
                raise WorkbenchCommandRejected("constraint_conflict", "这个名称已经被占用，请换一个名称。")
        raw = checked["record"] if checked is not None else {}
        old_pattern = checked.get("pattern", []) if checked is not None else []
        desired = {**raw, **fields}
        if (
            self.kind == "shift_profile"
            and action == "update"
            and raw["status"] == "active"
            and desired["status"] != "active"
            and preparation.facts.repo.has_active_shift_operators(code)
        ):
            raise WorkbenchCommandRejected(
                "constraint_conflict",
                "还有在岗人员正在使用这个班次，不能停用。请先在人员资料中为在岗人员更换班次或解除班次绑定后再停用。",
            )
        if self.kind == "shift_profile" and desired["cycle_days"] != len(
            pattern if pattern is not None else old_pattern
        ):
            raise ValidationError("轮换周期与逐日规则条数不一致，请补齐每一天。", field="fields.pattern")
        related = {}
        if pattern is not None and (
            len(pattern) != len(old_pattern)
            or any(new != shift_pattern_fields(old) for new, old in zip(pattern, old_pattern))
        ):
            related["pattern"] = pattern
        changes = (
            {"status": "active", **fields}
            if action == "create"
            else {key: value for key, value in fields.items() if raw[key] != value}
        )
        return ResourceChange(action, code, identity, changes, related)

    def apply_prepared(self, change, *, now: datetime):
        """与工种、设备、人员、供应商的写口同一协议：``now`` 是命令的应用墙钟时刻；班次与设备组不影响工艺资料是否
        齐全，目录写入不结算工艺确认章，不使用它。"""
        if not self.conn.in_transaction:
            raise RuntimeError("资源目录写入必须由外层工作台事务负责。")
        code = change.business_code
        if change.action == "delete":
            self.repo.delete_catalog(self.kind, code)
        elif change.action == "create":
            self.repo.insert_catalog(self.kind, code, change.fields)
        elif change.fields:
            self.repo.update_catalog(self.kind, code, change.fields)
        if "pattern" in change.related:
            self.repo.set_pattern(code, change.related["pattern"])
        # 新建没有预检身份：插入触发器在同一事务里登记了唯一的在用永久编号，按编号取回。
        identity = self.identities.active_map(self.kind, [code])[code] if change.identity is None else change.identity
        changed = change.action != "update" or bool(change.fields or change.related)
        return WorkbenchCommandOutcome(
            "committed" if changed else "unchanged",
            {"entity_ref": identity.ref, "business_code": code},
        )
