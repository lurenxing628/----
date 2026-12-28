"""The actual machine and operator of a report, checked against today's capabilities under the outer command lock.

The order is the machine's work type, then the operator's declared skills, then the operator's authorization for
the machine. An operator whose declared skills include the work type but who holds no authorization for the machine
may record the report as a one-off cover, or have the authorization added with it; an operator with no declared
skills and no authorization is refused outright. A cover records that the operator held no authorization when the
work was done, so a cover report keeps it for its own operator and machine even after the authorization is added.

The resources a batch names are preloaded by ref; their operators' skills and authorizations are read on first use, or
all at once (``read_operator_facts``) by a batch validated after its read snapshot closes.
"""

from typing import Any, Collection, Mapping, Optional, Set, Tuple

from core.models.resource_capabilities import has_work_type_qualification
from core.models.workbench_execution_input import EXTERNAL_EXCLUDED_FIELDS, reject
from core.models.workbench_identity import WorkbenchEntityIdentity
from core.models.workbench_resource_status import is_recordable_now, public_resource_status, table_status_label
from core.models.workbench_terms import MAINTENANCE_ENTRY_PATHS
from core.services.personnel.operator_qualification import OperatorQualificationService, has_machine_authorization
from data.repositories.operator_machine_repo import OperatorMachineRepository
from data.repositories.operator_qualification_repo import OperatorQualificationRepository
from data.repositories.workbench_report_validation_repo import WorkbenchReportValidationRepository

_ACTUAL_PAIR = ("actual_machine_ref", "actual_operator_ref")
# The fields an existing report keeps as evidence of its original actual resources and start.
_ACTUAL_EVIDENCE = _ACTUAL_PAIR + ("actual_start",)
MachineGrant = Tuple[str, str]


def keeps_actual_pair(values, previous) -> bool:
    """``values`` keep the actual machine and operator of ``previous``, the report's latest revision."""
    return all(values[key] == previous["values"][key] for key in _ACTUAL_PAIR)


def reject_external_inapplicable(
    operation, values, *, temporary_cover: bool, grant_permission: bool, from_file: bool
) -> None:
    """外协工序不占本厂设备人员、也不填有效工时，自然也没有临时顶班和设备授权可言；排产守卫也按这条拒绝设备人员。"""
    if operation["source"] == "external" and (
        any(values[key] is not None for key in EXTERNAL_EXCLUDED_FIELDS) or temporary_cover or grant_permission
    ):
        message = (
            "外协工序不填有效工时、实际设备和实际人员，请清除这几格后重新预检。"
            if from_file
            else "外协工序不填设备、人员和有效工时，跟进人请填经办人。"
        )
        reject(message, "constraint_conflict", 409)


class ReportResourceValidator:
    def __init__(self, conn):
        self.repo = WorkbenchReportValidationRepository(conn)
        self.authorizations = OperatorMachineRepository(conn)
        self.skill_facts = OperatorQualificationRepository(conn)
        self.entities = {}
        self.recordable_now = {}
        self.public_statuses = {}
        self.checked = set()
        self.machine_types = {}
        self.operator_qualifications = {}
        self._skill_profiles = {}
        self._skill_rows = {}
        self._skills_loaded = set()
        self._authorized_pairs = set()
        self._authorizations_loaded = set()
        self._qualification_refs: Set[str] = set()

    def preload(self, refs: Collection[str], *, qualification_refs: Collection[str]) -> None:
        qual_refs = set(qualification_refs)
        self._qualification_refs.update(qual_refs)
        for row in self.repo.entity_rows_with_machine_type(refs, qualification_refs=qual_refs):
            entity = WorkbenchEntityIdentity.from_row(row)
            ref = row["ref"]
            self.entities[ref] = entity
            self.recordable_now[ref] = is_recordable_now(entity.active, row["stored_status"])
            if entity.active and row["stored_status"] is not None:
                profile = {"inactive_reason": row["inactive_reason"]} if entity.kind == "operator" else None
                self.public_statuses[ref] = public_resource_status(entity.kind, row["stored_status"], profile)
            if row["kind"] == "machine" and ref in qual_refs:
                self.machine_types[row["entity_key"]] = set(row["op_type_ids"])

    def _pending_operators(self, loaded):
        """The preloaded active operators requiring qualification checks whose facts ``loaded`` does not hold yet."""
        return {
            entity.entity_key
            for ref, entity in self.entities.items()
            if ref in self._qualification_refs
            and entity.kind == "operator"
            and entity.active
            and entity.entity_key not in loaded
        }

    def _read_skills(self, operators):
        profiles, skills = self.skill_facts.read_skill_facts(operators)
        for row in profiles:
            self._skill_profiles.setdefault(row["operator_id"], []).append(row)
        for row in skills:
            self._skill_rows.setdefault(row["operator_id"], []).append(row)
        self._skills_loaded.update(operators)

    def _read_authorizations(self, operators):
        for row in self.authorizations.list_simple_rows_for_operators(operators):
            self._authorized_pairs.add((row["operator_id"], row["machine_id"]))
        self._authorizations_loaded.update(operators)

    def read_operator_facts(self):
        """Read now, inside the read snapshot, the skills and authorizations of every preloaded active operator:
        everything ``validate`` can look up afterwards."""
        skills = sorted(self._pending_operators(self._skills_loaded))
        if skills:
            self._read_skills(skills)
        authorizations = sorted(self._pending_operators(self._authorizations_loaded))
        if authorizations:
            self._read_authorizations(authorizations)

    def _qualification(self, operator_id):
        """The operator's projected skills (``OperatorQualificationService.project_facts``): ``None`` when undeclared.
        Every pending operator's skill facts are read in one batch the first time one of them is checked."""
        if operator_id not in self.operator_qualifications:
            if operator_id not in self._skills_loaded:
                self._read_skills(sorted(self._pending_operators(self._skills_loaded) | {operator_id}))
            self.operator_qualifications.update(
                OperatorQualificationService.project_facts(
                    self._skill_profiles[operator_id], self._skill_rows.get(operator_id, [])
                )
            )
        return self.operator_qualifications[operator_id]

    def _authorized_pairs_for(self, operator_id):
        """Every pending operator's authorizations, read in one batch the first time one of them is checked."""
        if operator_id not in self._authorizations_loaded:
            self._read_authorizations(sorted(self._pending_operators(self._authorizations_loaded) | {operator_id}))
        return self._authorized_pairs

    def resolve(self, ref, kind, *, require_recordable_now: bool = False):
        if ref is None:
            return None
        entity = self.entities.get(ref)
        if entity is None or not entity.active or entity.kind != kind:
            reject("设备或人员已失效，请刷新重选。", "constraint_conflict", 409)
        if require_recordable_now and not self.recordable_now[ref]:
            status_label = table_status_label(kind, self.public_statuses[ref])
            if kind == "machine":
                reject(
                    f"设备“{entity.entity_key}”当前状态为{status_label}，不能新记入报工实绩。"
                    f"请改选当前可用设备，或先到「{MAINTENANCE_ENTRY_PATHS['machine']}」核对状态。",
                    "constraint_conflict",
                    409,
                    fields=("actual_machine_ref",),
                )
            reject(
                f"人员“{entity.entity_key}”当前状态为{status_label}，不能新记入报工实绩。"
                f"请改选当前在岗人员，或先到「{MAINTENANCE_ENTRY_PATHS['operator']}」核对状态。",
                "constraint_conflict",
                409,
                fields=("actual_operator_ref",),
            )
        return entity.entity_key

    def validate(
        self,
        operation,
        values,
        *,
        temporary_cover: bool,
        grant_permission: bool,
        previous: Optional[Mapping[str, Any]],
        from_file: bool,
    ) -> Optional[MachineGrant]:
        """Check a report's ``values`` and its ``temporary_cover`` flag; ``previous`` is the report's latest revision
        for a supplement or correction, None for a new report.

        Returns the ``(operator, machine)`` pair to authorize with this report when ``grant_permission`` asks for it
        and the operator qualifies only by skill; the pair has no authorization row in this transaction. A pair that
        passes by its authorization is remembered for the rest of the batch; a cover or a requested authorization is
        not, so a later row of the same pair without either is checked again. A cover is refused as stale once the
        operator holds the authorization, except on a cover report that keeps its own operator and machine."""
        # An existing report is evidence for its original actual resources, start and cover. Completing or
        # adjusting end/quantity/hours/remark must retain their permanent identities, but must not reapply
        # today's capabilities, current active status, or permissions.
        if (
            previous is not None
            and temporary_cover == previous["temporary_cover"]
            and all(values[field] == previous["values"][field] for field in _ACTUAL_EVIDENCE)
        ):
            self.resolve(values["actual_machine_ref"], "machine")
            self.resolve(values["actual_operator_ref"], "operator")
            return None  # Historical validation never fills the current-qualification cache.
        machine_changed = previous is None or values["actual_machine_ref"] != previous["values"]["actual_machine_ref"]
        operator_changed = (
            previous is None or values["actual_operator_ref"] != previous["values"]["actual_operator_ref"]
        )
        machine = self.resolve(values["actual_machine_ref"], "machine", require_recordable_now=machine_changed)
        operator = self.resolve(values["actual_operator_ref"], "operator", require_recordable_now=operator_changed)
        key = (
            operation["source"],
            operation["op_type_id"],
            values["actual_machine_ref"],
            values["actual_operator_ref"],
            temporary_cover,
        )
        if key in self.checked:
            return None
        work_type = operation["op_type_id"]
        if machine is not None and (not work_type or work_type not in self.machine_types[machine]):
            reject("填的设备工种和这道工序对不上。请到资料总览核对设备工种。", "constraint_conflict", 409)
        skills = None if operator is None else self._qualification(operator)
        if operator is not None and not has_work_type_qualification(skills, work_type):
            reject(
                f"人员“{operator}”登记的技能里没有这道工序的工种“{work_type or '未填写'}”。请换人，或先核对技能登记。",
                "constraint_conflict",
                409,
            )
        if (
            operator is not None
            and machine is not None
            and not has_machine_authorization(self._authorized_pairs_for(operator), operator, machine)
        ):
            if skills is None:
                reject(
                    f"人员“{operator}”还没有设备“{machine}”的操作授权，也没有登记技能。"
                    "请先在人员或设备资料里维护技能或授权，再来报工。",
                    "constraint_conflict",
                    409,
                )
            if temporary_cover:
                return None
            if grant_permission:
                return operator, machine
            guidance = (
                "请到「现场记录」逐条报工时选择「仅本次临时顶班」或「永久加入授权并提交」，或先到人员或设备资料里维护授权后再重新预检。"
                if from_file
                else "可以选择「仅本次临时顶班」，或「永久加入授权并提交」；也可以先到人员或设备资料里加授权。"
            )
            reject(
                f"人员“{operator}”的技能能做这道工序，但还没有设备“{machine}”的操作授权。" + guidance,
                "operator_machine_not_authorized",
                409,
                fields=("actual_operator_ref", "actual_machine_ref"),
            )
        if temporary_cover:
            # 顶班记的是当时缺授权临时顶的班：原顶班报工没换设备人员，之后加了授权也还是那次顶班，不进缓存。
            if previous is not None and previous["temporary_cover"] and keeps_actual_pair(values, previous):
                return None
            # 新报工或换了设备人员还按顶班登记，这个人却已有这台设备的授权（或没填设备人员）：按顶班登记的依据已变。
            reject("这个人现在已经可以正常操作这台设备，不用再按临时顶班登记。请刷新后重新提交。", "stale_write", 409)
        self.checked.add(key)
        return None
