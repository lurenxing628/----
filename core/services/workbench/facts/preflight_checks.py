"""Field/resource checks preserve NULL; exclusion never masks required fields.

They check live rows and a trial draft's original rows alike. Numeric, enum and microsecond-interval domains
(including batch quantity, operation sequence and ``internal`` / ``external`` source) are held by table ``CHECK``
constraints on write and captured verbatim in the read transaction; archive readers verify structure, column sets,
row widths and revisions (``production_capture.validate_production_archive`` / ``trial_policy.admit_draft_header``).
"""

from collections import defaultdict
from functools import cached_property
from typing import Any, Dict, List, Mapping, Tuple, Union

from core.models.resource_capabilities import (
    has_work_type_qualification,
    machine_type_index,
    supports_source,
)
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_preflight import issue
from core.services.material.stage_availability import MaterialReadiness, MaterialRelease
from core.services.personnel.operator_qualification import (
    OperatorQualificationService,
    has_machine_authorization,
)
from core.services.scheduler.contracts.external_context import (
    SUPPLIER_CONFLICT,
    context_problem,
    merged_supplier_problem,
)

# 一道外协工序冻结周期记录的核对结论：成立是 ``(已核对的记录行, None)``，不成立是 ``(None, 问题)``。
# 已核对的行里未分组记录的分组列全为空，合并组的永久身份就是 ``group_ref``。
ContextVerdict = Union[Tuple[Mapping[str, Any], None], Tuple[None, str]]


class ExternalContextVerdicts:
    """一份事实快照里外协工序冻结周期记录本身成不成立的结论（与零件号、工序号对得上，模板工序与外协分组记录完整）。

    ``external_contexts`` 是这份快照按工序编号建好的 ``BatchExternalContexts`` 索引（``PreflightFacts``、
    ``GenerationFacts`` 或批次事实快照）。结论按工序编号、零件号与工序号只核对一次：结案判定的合并外协周期分裂
    （``plan_closeout.split_merged_external_cycles``）、外协组索引（``input_external.execution_groups``）、受理核对
    （``PreflightChecks.external_context``）、批次工序检查与编辑核对（``batch.projection`` / ``batch.operations``）及
    试调基准的原始外协关系核对（``trial.base``）共用这一份。"""

    def __init__(self, external_contexts):
        self.external_contexts = external_contexts
        self._verdicts = {}

    def verdict(self, op_id, *, part_no, sequence) -> ContextVerdict:
        key = (op_id, part_no, sequence)
        verdict = self._verdicts.get(key)
        if verdict is None:
            context = self.external_contexts.get(op_id)
            problem = context_problem(context, operation_id=op_id, part_no=part_no, sequence=sequence)
            verdict = (None, problem) if problem else (context, None)
            self._verdicts[key] = verdict
        return verdict

    def merged_members(self, operations, batch_part_nos):
        """单次遍历构建合并外协段成员结论（``(batch_id, group_ref, piece_id)`` -> ``{supplier_id, problem}``），
        按批次真实 ``part_no`` 核对并写入 ``verdict`` 缓存供后续 ``supplier_verdict`` 直接命中。"""
        groups, invalid = {}, set()
        for op in operations:
            row = self.external_contexts.get(op["id"])
            if row is None or row["merge_mode"] != "merged":
                continue
            key = (op["batch_id"], row["group_ref"], op["piece_id"])
            if self.verdict(op["id"], part_no=batch_part_nos[op["batch_id"]], sequence=op["seq"])[1] is not None:
                invalid.add(key)
                continue
            check = groups.setdefault(key, {"supplier_id": op["supplier_id"], "problem": None})
            if (
                check["supplier_id"] != op["supplier_id"]
                or row["supplier_id"] is not None and row["supplier_id"] != op["supplier_id"]
            ):
                check["problem"] = SUPPLIER_CONFLICT
        for key, check in groups.items():
            if key in invalid:
                check["problem"] = "合并外协段有成员的周期记录不完整，请先核对整个批次。"
        return groups

    def supplier_verdict(
        self, members, op_id, *, part_no, sequence, supplier_id, batch_id, piece_id
    ) -> ContextVerdict:
        """在记录本身的结论（``verdict``）上再核对合并外协段的供应商。``members`` 是同一份记录按组建一次的合并外协
        成员索引（``merged_members``）。"""
        result = self.verdict(op_id, part_no=part_no, sequence=sequence)
        if result[1] is not None:
            return result
        context = result[0]
        problem = merged_supplier_problem(context, supplier_id, members.get((batch_id, context["group_ref"], piece_id)))
        return (None, problem) if problem is not None else result


class PreflightChecks:
    def __init__(self, tables, context_verdicts: ExternalContextVerdicts):
        """``context_verdicts`` judges ``tables``' ``BatchExternalContexts`` (``PreflightFacts.context_verdicts``)."""
        self.catalogs = {kind: {row[key]: row for row in tables[table]} for kind, table, key in (
            ("machine", "Machines", "machine_id"), ("operator", "Operators", "operator_id"),
            ("supplier", "Suppliers", "supplier_id"), ("op_type", "OpTypes", "op_type_id"))}
        self.machine_types = machine_type_index(tables["Machines"], tables["MachineOpTypes"])
        self._operator_machines = tables["OperatorMachine"]
        self.links = {(row["operator_id"], row["machine_id"]) for row in self._operator_machines}
        profiles = {row["operator_id"]: row["skills_declared"] for row in tables["WorkbenchOperatorProfiles"]}
        self.qualifications = OperatorQualificationService.project_facts(
            [{"operator_id": oid, "skills_declared": profiles.get(oid)} for oid in self.catalogs["operator"]],
            tables["OperatorSkill"],
        )
        # 供应商能做的外协工种只存在 WorkbenchSupplierOpTypes；它的外键保证所登记的供应商在 Suppliers 里，供应商是否
        # 启用由 _external_fields 另行核对。
        self.supplier_skills = defaultdict(set)
        for row in tables["WorkbenchSupplierOpTypes"]:
            self.supplier_skills[row["supplier_id"]].add(row["op_type_id"])
        self.context_verdicts = context_verdicts
        self.external_contexts = context_verdicts.external_contexts
        self.external_members = context_verdicts.merged_members(
            tables["BatchOperations"],
            {row["batch_id"]: row["part_no"] for row in tables["Batches"]},
        )
        self._external_verdicts = {}
        self._external_days_cache = {}
        self._external_fields_cache: Dict[Any, Tuple[Dict[str, str], ...]] = {}
        self.availability = MaterialReadiness.from_tables(tables)
        self.release = MaterialRelease.from_tables(self.availability, tables)
        # 未复核批次的批级齐套与日期无关，按批次和它的齐套标记算一次，同批每道工序复用。
        self._unreviewed_readiness = {}

    def fields(self, batch, op):
        gaps = []
        work_type = self.catalogs["op_type"].get(op["op_type_id"])
        if work_type is None:
            gaps.append(issue("op_type_missing", "这道工序的工种没有登记。请到资料总览补登工种。"))
        elif not supports_source(work_type["category"], op["source"]):
            gaps.append(issue("source_category_mismatch", "该工种不支持本序所选的自制或外协归属，请先核对工艺。"))
        if op["source"] == "internal":
            for key, label in (("setup_hours", "换型工时"), ("unit_hours", "单件工时")):
                if op[key] is None:
                    gaps.append(issue("hours_missing", label + "未填写；填 0 和不填不是一回事。请到基础资料补填。"))
        else:
            gaps.extend(self._external_fields(batch, op))
        return gaps

    def external_days(self, op):
        """与排产输入同口径的外协周期（自然日）：合并外协组按整组周期，其余按本道外协周期；没设周期是 None。"""
        key = (op["id"], op["ext_days"])
        if key not in self._external_days_cache:
            context = self.external_contexts.get(op["id"])
            self._external_days_cache[key] = (
                context["total_days"] if context and context["merge_mode"] == "merged" else op["ext_days"]
            )
        return self._external_days_cache[key]

    def _external_fields(self, batch, op) -> Tuple[Dict[str, str], ...]:
        key = (
            op["id"],
            batch["part_no"],
            op["seq"],
            op["batch_id"],
            op["piece_id"],
            op["supplier_id"],
            op["op_type_id"],
            op["ext_days"],
        )
        cached = self._external_fields_cache.get(key)
        if cached is not None:
            return cached
        gaps = []
        supplier = self.catalogs["supplier"].get(op["supplier_id"])
        if not supplier or supplier["status"] != "active":
            gaps.append(issue("supplier_missing", "外协供应商没填或已停用。请到资料总览核对供应商。"))
        elif op["op_type_id"] not in self.supplier_skills[op["supplier_id"]]:
            gaps.append(issue("supplier_skill_missing", "这家供应商没有登记该外协工种。请到资料总览补登。"))
        _context, problem = self.external_context(op["id"], part_no=batch["part_no"], sequence=op["seq"],
                                                  supplier_id=op["supplier_id"], batch_id=op["batch_id"],
                                                  piece_id=op["piece_id"])
        if problem:
            gaps.append(issue("external_context_invalid", problem))
        # The schema bounds stored cycle days to (0, 36500]; the only gap left is an unset cycle.
        if self.external_days(op) is None:
            gaps.append(issue("external_days_missing", "外协周期没填，缺设备人员时的规则也补不上。请到基础资料补填周期。"))
        result = tuple(gaps)
        self._external_fields_cache[key] = result
        return result

    def external_context(
        self, op_id, *, part_no, sequence, supplier_id, batch_id, piece_id
    ) -> ContextVerdict:
        """一道外协工序的冻结周期记录核对（``ContextVerdict``）。

        即这份快照的 ``context_verdicts.supplier_verdict``（成员索引取 ``external_members``）。结论由工序编号与传入的
        零件号、工序号、供应商、批次、分件决定，按它们在这份快照里只核对一次：排产检查逐行核对的结论就是受理组装排产输入
        （``input_external.verified_external_contexts``）拿到的冻结记录；试调草稿的原始行与现场行不同时各有各的结论。"""
        key = (op_id, part_no, sequence, supplier_id, batch_id, piece_id)
        verdict = self._external_verdicts.get(key)
        if verdict is None:
            verdict = self._external_verdicts[key] = self.context_verdicts.supplier_verdict(
                self.external_members, op_id, part_no=part_no, sequence=sequence, supplier_id=supplier_id,
                batch_id=batch_id, piece_id=piece_id,
            )
        return verdict

    def machine_fits(self, op_type_id, machine_id) -> bool:
        """Whether ``machine_id`` is registered, active and capable of ``op_type_id``."""
        machine = self.catalogs["machine"].get(machine_id)
        return (
            machine is not None
            and machine["status"] == "active"
            and op_type_id in self.machine_types[machine_id]
        )

    @cached_property
    def _eligible_machines_by_op_type(self) -> Dict[str, Tuple[str, ...]]:
        """Active machine IDs by the work type they can do, in ``Machines`` table order: only a trial's resource
        options read it (``eligible_machines``), built on their first read."""
        eligible_by_op_type: Dict[str, List[str]] = defaultdict(list)
        for machine_id, machine in self.catalogs["machine"].items():
            if machine["status"] == "active":
                for op_type_id in self.machine_types[machine_id]:
                    eligible_by_op_type[op_type_id].append(machine_id)
        return {op_type_id: tuple(machine_ids) for op_type_id, machine_ids in eligible_by_op_type.items()}

    @cached_property
    def _authorized_ops_by_machine(self) -> Dict[str, Tuple[str, ...]]:
        """Operator IDs authorized on each machine, in ``Operators`` table order: only a trial's resource options read
        it (``authorized_operators_for_machine``), built on their first read."""
        machines_by_operator: Dict[str, List[str]] = defaultdict(list)
        for row in self._operator_machines:
            machines_by_operator[row["operator_id"]].append(row["machine_id"])
        authorized_by_machine: Dict[str, List[str]] = defaultdict(list)
        for operator_id in self.catalogs["operator"]:
            for machine_id in machines_by_operator.get(operator_id, ()):
                authorized_by_machine[machine_id].append(operator_id)
        return {machine_id: tuple(op_ids) for machine_id, op_ids in authorized_by_machine.items()}

    def eligible_machines(self, op_type_id: str) -> Tuple[str, ...]:
        """Return active machine IDs capable of ``op_type_id``, in ``Machines`` table order."""
        return self._eligible_machines_by_op_type.get(op_type_id, ())

    def authorized_operators_for_machine(self, machine_id: str) -> Tuple[str, ...]:
        """Return operator IDs authorized on ``machine_id``, in ``Operators`` table order."""
        return self._authorized_ops_by_machine.get(machine_id, ())

    def operator_fits_authorized_machine(self, op_type_id: str, operator_id: str) -> bool:
        """Whether cataloged ``operator_id`` (already authorized on the machine) is active and qualified for ``op_type_id``."""
        return (
            self.catalogs["operator"][operator_id]["status"] == "active"
            and has_work_type_qualification(self.qualifications[operator_id], op_type_id)
        )

    def resources(self, op):
        if op["source"] != "internal":
            return []
        missing = []
        op_type_id, machine_id, operator_id = op["op_type_id"], op["machine_id"], op["operator_id"]
        machine_ok = self.machine_fits(op_type_id, machine_id)
        if not machine_ok:
            missing.append(issue("machine_missing", "设备没填、已停用，或者工种对不上。请改派设备，或到资料总览核对。"))
        operator = self.catalogs["operator"].get(operator_id)
        if operator is None or operator["status"] != "active":
            missing.append(issue("operator_missing", "人员没填或不在岗。请改派人员，或到资料总览核对。"))
        else:
            cataloged_id: str = operator["operator_id"]
            if not has_work_type_qualification(self.qualifications[cataloged_id], op_type_id):
                missing.append(issue("operator_skill_missing", "这个人员没有该工种的资格。请改派人员，或到资料总览补资格。"))
            if machine_ok and not has_machine_authorization(self.links, cataloged_id, machine_id):
                missing.append(issue("machine_authorization_missing", "这个人员没有该设备的操作授权。请改派人员，或到资料总览补授权。"))
        return missing

    def protected_resources(self, op):
        """Actual history needs surviving identities, not today's qualifications.

        Call only after the execution guard has proven this exact arrangement
        or its shared actual external cycle. Ordinary locked plans use resources.
        """
        gaps = []
        if op["op_type_id"] not in self.catalogs["op_type"]:
            gaps.append(issue("op_type_missing", "实际工序的原工种身份缺失，请核对历史记录。"))
        kinds = ("supplier",) if op["source"] == "external" else ("machine", "operator")
        for kind in kinds:
            if op[kind + "_id"] not in self.catalogs[kind]:
                gaps.append(issue(kind + "_identity_missing", "实际记录的原设备、人员或供应商身份缺失，请核对历史记录。"))
        return gaps

    def readiness(self, batch, day):
        """批级齐套原因：已复核的批次按 day 当天的到料判定，未复核的批次只看保存的数量和齐套标记。"""
        if self.availability.uses_review_mode(batch["batch_id"]):
            return self.availability.readiness_reasons(batch, day)
        return self._unreviewed_reasons(batch)

    def _unreviewed_reasons(self, batch):
        key = batch["batch_id"], batch["ready_status"]
        reasons = self._unreviewed_readiness.get(key)
        if reasons is None:
            reasons = self._unreviewed_readiness[key] = self.availability.unreviewed_reasons(batch)
        return reasons

    def stage_problems(self, batch_id: str) -> Tuple[Dict[str, str], ...]:
        return self.release.stage_problems(batch_id)

    def operation_readiness(self, batch, op, settings):
        if not settings["ready_check"]:
            return [], None
        problems = self.stage_problems(batch["batch_id"])
        if problems:
            return problems, None
        if not self.availability.uses_review_mode(batch["batch_id"]):
            return self._unreviewed_reasons(batch), None
        try:
            day = self.release.operation_release(batch, op, settings["material_strategy"])
        except WorkbenchCommandRejected as exc:
            return [issue(exc.code, str(exc))], None
        if day is None:
            return [issue("material_not_ready", "本序或前序所需物料未到齐，也没有足够的分次到料记录；本序及后序暂不排产。")], None
        if day > settings["end_date"]:
            return [issue("material_after_window", f"本序物料 {day} 到齐，晚于本序最晚排到的日期 {settings['end_date']}。")], day
        return [], day
