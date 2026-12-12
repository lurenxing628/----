"""Raw SQLite facts and complete content bound to an in-process read snapshot."""

from contextlib import contextmanager, nullcontext
from functools import cached_property
from typing import TYPE_CHECKING, AbstractSet, Any, Dict, FrozenSet, Iterator, Optional

from core.errors import ValidationError
from core.models.content import content_text
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.execution.ledger_reader import AdmittedExecutionProjections
from core.services.scheduler.calendar.engine import CalendarEngine
from core.services.scheduler.config.config_snapshot import build_schedule_config_snapshot
from core.services.scheduler.execution.execution_ledger_adapter import ledger_read_snapshot
from core.services.workbench.facts.archived_capture import ArchivedFactsCapture
from core.services.workbench.facts.archived_ledger_reader import archived_ledger_snapshot
from core.services.workbench.facts.calendar_inputs import calendar_inputs_from_capture
from core.services.workbench.facts.preflight_checks import ExternalContextVerdicts, PreflightChecks
from core.services.workbench.facts.production_capture import ProductionFactsCapture
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot

if TYPE_CHECKING:
    from core.models.schedule_config_runtime_snapshot import ScheduleConfigSnapshot

#: 预检、受理与排产计算按名读取的业务表（经共享捕获，按其绑定的活跃闭包读取）。身份经捕获的有效身份索引
#: （``refs`` / ``operation_refs``），正式版本的文档经 ``official_source``，排程行经在用底盘与版本归档，都不在这里。
PREFLIGHT_TABLES = ("Batches", "BatchOperations", "BatchExternalContexts", "BatchMaterials",
                    "BatchMaterialStages", "BatchMaterialArrivals", "Machines", "MachineOpTypes", "Operators",
                    "OperatorMachine", "OperatorSkill", "OpTypes", "Suppliers", "WorkbenchSupplierOpTypes",
                    "WorkbenchOperatorProfiles", "ScheduleConfig")


#: 归责工序即现场可处置活工序的阻断码：由 ``public_issue`` 在源头统一交出 ``disposition_target``。
_FIELD_SELF_DISPOSITION_CODES = frozenset({
    "wip_eta_expired",
    "paused_remaining_quantity_unknown",
    "execution_review_required",
})


class SelectedBatchMissing(WorkbenchCommandRejected):
    """排产输入里指定的永久批次编号在当前快照已失效（已被删除或同号重建）。"""

    def __init__(self) -> None:
        super().__init__("entity_not_found", "选中批次已失效，请刷新列表后重新选择。", 404)


class PreflightFacts:
    config_snapshot: Optional["ScheduleConfigSnapshot"]
    _config_error: Optional["ValidationError"]

    def __init__(
        self,
        conn=None,
        *,
        ledger: Any,
        capture=None,
    ):
        self.conn = conn
        self.ledger: Any = ledger
        self.capture: Any = capture if capture is not None else ProductionFactsCapture(conn)
        self._fingerprint: Optional[str] = None
        self._tables: Any = None
        self.execution_projections = {}
        self._admitted_execution: Optional[AdmittedExecutionProjections] = None
        self.outside_execution = {}
        self.resource_execution = {}
        self.external_groups = {}
        self._checks = None
        self._calendars: Dict[FrozenSet[str], CalendarEngine] = {}
        self._official_sources: Dict[Any, Any] = {}
        self._configuration_ready = False
        self.config_snapshot, self._config_error = None, None

    @classmethod
    @contextmanager
    def open(cls, source, *, capture=None) -> Iterator["PreflightFacts"]:
        if isinstance(source, ArchivedFactsCapture):
            with archived_ledger_snapshot(source) as ledger:
                yield cls(None, ledger=ledger, capture=source)
            return
        with candidate_read_snapshot(source), ledger_read_snapshot(source) as ledger:
            yield cls(source, ledger=ledger, capture=capture)

    def read_snapshot(self):
        """在线读源进入只读快照，归档读源已是隔离内存副本、无需打开 SQLite 连接。"""
        return nullcontext() if self.conn is None else candidate_read_snapshot(self.conn)

    def fingerprint(self) -> str:
        if self._fingerprint is None:
            self._fingerprint = content_text(["preflight-v2", self.capture.revisions])
        return self._fingerprint

    @property
    def tables(self):
        if self._tables is None:
            self._tables = {name: self.capture.business_table(name) for name in PREFLIGHT_TABLES}
        return self._tables

    # 读身份之前调用方已给共享捕获绑定活跃闭包（``bind_scope``）；身份都经捕获的有效身份索引（只认有效行）。
    @property
    def refs(self):
        return self.capture.entity_refs

    @property
    def entity_keys_by_ref(self):
        """``refs`` 的反查：``(kind, 永久编号)`` → 业务键（``ProductionFactsCapture.entity_keys_by_ref``）。"""
        return self.capture.entity_keys_by_ref

    @property
    def operation_refs(self):
        return self.capture.operation_refs

    @property
    def operation_ids_by_ref(self):
        """``operation_refs`` 的反查：工序永久编号 → 当前工序主键（``ProductionFactsCapture.operation_ids_by_ref``）。"""
        return self.capture.operation_ids_by_ref

    def selected(self, refs):
        """所选永久编号的 Batches 行（带 ``ref``），已失效的编号拒绝。有效批次身份与批次行由身份触发器
        （``wb_ref_batch_*``）同生同灭，又随同一份闭包读进，所以按身份的批次号直接取行。"""
        identities = self.capture.batch_ids_by_ref
        batches = {row["batch_id"]: row for row in self.capture.business_table("Batches")}
        result = []
        for ref in refs:
            key = identities.get(ref)
            if key is None:
                raise SelectedBatchMissing()
            result.append({**batches[key], "ref": ref})
        return result

    def active_chassis_scope(self, version: int):
        return self.capture.active_chassis_scope(version)

    def bind_execution_projections(self, projections: AdmittedExecutionProjections) -> None:
        self._admitted_execution = projections
        self.execution_projections = projections.by_ref

    def project_execution(self, refs: AbstractSet[str]) -> AdmittedExecutionProjections:
        """``refs`` 的执行投影，按工序编号排序交出，共用本快照唯一的 ``plan_identity``。

        这份快照还没投影过的工序补读一次并记进 ``execution_projections``，每道只投影一次；已投影的（含试调已绑定的
        更大集合）直接复用。补读时换一份新映射，不改写已交出或已绑定的那份。"""
        missing = sorted(refs - self.execution_projections.keys())
        if missing:
            loaded = self.ledger.reader.project_operation_map(self.ledger, missing).by_ref
            self.execution_projections = {**self.execution_projections, **loaded}
        return AdmittedExecutionProjections(
            by_ref={ref: self.execution_projections[ref] for ref in sorted(refs)},
            plan_identity=self.ledger.reader.current_plan(self.ledger),
        )

    def admitted_execution(self) -> AdmittedExecutionProjections:
        """这份快照的整份执行范围：试调绑定的那份，否则是已投影的全部工序。"""
        if self._admitted_execution is not None:
            return self._admitted_execution
        return AdmittedExecutionProjections(
            by_ref=self.execution_projections,
            plan_identity=self.ledger.reader.current_plan(self.ledger),
        )

    @cached_property
    def external_contexts(self):
        """``BatchExternalContexts`` by operation id, indexed once for this snapshot's checks, external cycles and
        closeout judgement. It reads the one table, the rows ``tables`` holds, so a stale-baseline adoption's split
        check does not load every preflight table."""
        return {row["operation_id"]: row for row in self.capture.business_table("BatchExternalContexts")}

    @cached_property
    def context_verdicts(self) -> ExternalContextVerdicts:
        """这份快照每道外协工序冻结周期记录本身的结论：结案判定的分裂核对、外协组索引与受理核对（``checks``）共用。
        它只读 ``external_contexts`` 这一张表，过期基准的分裂核对同样不加载全部预检表。"""
        return ExternalContextVerdicts(self.external_contexts)

    def checks(self):
        if self._checks is None:
            self._checks = PreflightChecks(self.tables, self.context_verdicts)
        return self._checks

    def calendar(self, operator_ids: AbstractSet[str]) -> CalendarEngine:
        scoped = frozenset(operator_ids)
        engine = self._calendars.get(scoped)
        if engine is None:
            for existing_scope, existing_engine in self._calendars.items():
                if scoped <= existing_scope:
                    return existing_engine
            inputs = calendar_inputs_from_capture(self.capture, operator_ids=scoped)
            engine = self._calendars[scoped] = CalendarEngine(inputs)
        return engine

    def _ensure_configuration(self) -> None:
        if not self._configuration_ready:
            try:
                self.config_snapshot = build_schedule_config_snapshot(rows=self.capture.business_table("ScheduleConfig"))
            except ValidationError as exc:
                self._config_error = exc
            self._configuration_ready = True

    def configuration(self):
        self._ensure_configuration()
        if self._config_error is not None:
            raise self._config_error.with_traceback(None)
        return self.config_snapshot

    def official_source(self, version):
        """One saved-source preparation over the version's ScheduleHistory documents, shared with every other reader of
        this capture (``history_documents``)."""
        if version not in self._official_sources:
            history = next(
                (row for row in self.capture.table("ScheduleHistory") if row["version"] == version),
                None,
            )
            self._official_sources[version] = (
                None if history is None else {"documents": self.capture.history_documents(history)}
            )
        return self._official_sources[version]

    def _op_identity(self, op):
        return {
            "operation_ref": self.operation_refs[op["id"]],
            "operation_code": op["op_code"],
            "batch_ref": self.refs.get(("batch", op["batch_id"])),
            "batch_id": op["batch_id"],
        }

    def public_issue(self, item, op, *, disposition_op=None):
        """预检原因只带永久编号与业务编码：内部工序 id 换成工序、批次编号，页面据此标出是哪批哪道。

        存在需要去现场记录处置的在制活工序（``disposition_op``）或自处置阻断码
        （``_FIELD_SELF_DISPOSITION_CODES``）时，一并定型交出 ``disposition_target``，
        使归责工序（``operation_ref``）与现场可处置目标分离。
        """
        result = {key: value for key in item if key != "op_id" for value in (item[key],)}
        identity = self._op_identity(op)
        result.update(identity)
        if disposition_op is None and item["code"] in _FIELD_SELF_DISPOSITION_CODES:
            disposition_op = op
        if disposition_op is not None:
            result["disposition_target"] = identity if disposition_op is op else self._op_identity(disposition_op)
        return result
