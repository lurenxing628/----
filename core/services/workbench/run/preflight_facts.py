"""Raw SQLite facts and complete content bound to an in-process read snapshot."""

from contextlib import contextmanager
from functools import cached_property
from typing import TYPE_CHECKING, AbstractSet, Any, Dict, FrozenSet, Iterator, List, Optional

from core.errors import ValidationError
from core.models.content import content_text
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.execution.ledger_reader import AdmittedExecutionProjections, ExecutionLedgerReadScope
from core.services.scheduler.calendar.engine import CalendarEngine
from core.services.scheduler.config.config_snapshot import build_schedule_config_snapshot
from core.services.scheduler.execution.execution_ledger_adapter import ledger_read_snapshot
from core.services.workbench.facts.calendar_inputs import calendar_inputs_from_capture
from core.services.workbench.facts.history_documents import HistoryDocuments
from core.services.workbench.facts.preflight_checks import ExternalContextVerdicts, PreflightChecks
from core.services.workbench.facts.production_capture import ProductionFactsCapture
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.facts.zero_duration import schedule_row_point_evidence

if TYPE_CHECKING:
    from core.models.schedule_config_runtime_snapshot import ScheduleConfigSnapshot

#: 预检、受理与排产计算按名读取的业务表（经共享捕获，按其绑定的活跃闭包读取）。
PREFLIGHT_TABLES = ("Batches", "BatchOperations", "BatchExternalContexts", "BatchMaterials",
                    "BatchMaterialStages", "BatchMaterialArrivals", "Machines", "MachineOpTypes", "Operators",
                    "OperatorMachine", "OperatorSkill", "OpTypes", "Suppliers", "WorkbenchSupplierOpTypes",
                    "WorkbenchOperatorProfiles", "Schedule", "WorkbenchEntityRefs", "WorkbenchPlanSourceRefs",
                    "ScheduleConfig")


def _official_point_work_for_rows(rows: List[Dict[str, Any]]) -> Dict[int, Dict[str, Any]]:
    result: Dict[int, Dict[str, Any]] = {}
    for row in rows:
        witness = schedule_row_point_evidence(row)
        if witness is not None:
            result[row["op_id"]] = {"witness": witness}
    return result


class PreflightFacts:
    config_snapshot: Optional["ScheduleConfigSnapshot"]
    _config_error: Optional["ValidationError"]

    def __init__(
        self,
        conn,
        *,
        ledger: ExecutionLedgerReadScope,
        capture=None,
        operation_refs: Optional[Dict[int, str]] = None,
    ):
        self.conn = conn
        self.ledger: ExecutionLedgerReadScope = ledger
        self.capture: Any = capture if capture is not None else ProductionFactsCapture(conn)
        self._fingerprint: Optional[str] = None
        self._tables: Any = None
        self._refs: Any = None
        self._operation_refs: Any = operation_refs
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
    def open(cls, conn, *, capture=None) -> Iterator["PreflightFacts"]:
        with candidate_read_snapshot(conn), ledger_read_snapshot(conn) as ledger:
            yield cls(conn, ledger=ledger, capture=capture)

    def fingerprint(self) -> str:
        if self._fingerprint is None:
            self._fingerprint = content_text(["preflight-v2", self.capture.revisions])
        return self._fingerprint

    # 读身份之前调用方已给共享捕获绑定活跃闭包（``bind_scope``），两张身份表只交出有效行（``SCOPED_TABLE_PREDICATES``）。
    def _ensure_refs(self):
        if self._refs is None:
            self._refs = {
                (row["kind"], row["entity_key"]): row["ref"]
                for row in self.capture.table("WorkbenchEntityRefs")
            }

    def _ensure_operation_refs(self):
        if self._operation_refs is None:
            self._operation_refs = {
                int(row["source_key"]): row["ref"]
                for row in self.capture.table("WorkbenchPlanSourceRefs")
            }

    def _ensure_tables(self):
        if self._tables is None:
            self._ensure_refs()
            self._ensure_operation_refs()
            self._tables = {name: self.capture.business_table(name) for name in PREFLIGHT_TABLES}

    @property
    def tables(self):
        self._ensure_tables()
        return self._tables

    @property
    def refs(self):
        self._ensure_refs()
        return self._refs

    @property
    def operation_refs(self):
        self._ensure_operation_refs()
        return self._operation_refs

    def selected(self, refs):
        identities = {ref: key for (kind, key), ref in self.refs.items() if kind == "batch"}
        batches = {row["batch_id"]: row for row in self.capture.business_table("Batches")}
        result = []
        for ref in refs:
            key = identities.get(ref)
            if key is None:
                raise WorkbenchCommandRejected("entity_not_found", "选中批次已失效，请刷新列表后重新选择。", 404)
            if key not in batches:
                raise WorkbenchCommandRejected("storage_failure", "批次编号和原记录对不上，检查没有继续。请刷新重试；仍不行请联系维护人员。", 500)
            result.append({**batches[key], "ref": ref})
        return result

    def latest_plan_rows(self, version):
        return self.capture.latest_plan_rows(version)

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
        """One saved-source preparation over ScheduleHistory and Schedule."""
        if version not in self._official_sources:
            history = next(
                (row for row in self.capture.table("ScheduleHistory") if row["version"] == version),
                None,
            )
            if history is None:
                self._official_sources[version] = None
            else:
                version_rows = [row for row in self.tables["Schedule"] if row["version"] == version]
                self._official_sources[version] = {
                    "documents": HistoryDocuments(history),
                    "point_work": lambda rows=version_rows: _official_point_work_for_rows(rows),
                }
        return self._official_sources[version]

    def public_issue(self, item, op):
        """预检原因只带永久编号与业务编码：内部工序 id 换成工序、批次编号，页面据此标出是哪批哪道。"""
        result = {key: value for key in item if key != "op_id" for value in (item[key],)}
        result.update(
            operation_ref=self.operation_refs[op["id"]],
            operation_code=op["op_code"],
            batch_ref=self.refs.get(("batch", op["batch_id"])),
            batch_id=op["batch_id"],
        )
        return result
