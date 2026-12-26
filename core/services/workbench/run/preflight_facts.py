"""A schedule run's facts over one read source, split by what that source may read.

``LivePreflightFacts`` reads production in a read transaction (Phase 1), sealed when that transaction ends however
it ends, and reads anything more only at that transaction's write stamp (``read_at_stamp``). ``ArchivedPreflightFacts`` is an admitted run archive in
memory: it has no connection, no stamp and nothing to read later. Both share the read-only views of
``PreflightFactsView``.
"""

from contextlib import contextmanager
from functools import cached_property, partial
from typing import (
    AbstractSet,
    Any,
    Callable,
    Dict,
    Iterable,
    Iterator,
    Mapping,
    Optional,
    Tuple,
    TypeVar,
)

from core.models.content import content_text
from core.models.schedule_config_runtime_snapshot import (
    ScheduleConfigSnapshot,
    build_schedule_config_snapshot,
    default_schedule_config_snapshot,
)
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.execution.ledger_reader import (
    AdmittedExecutionProjections,
    ExecutionLedgerReadScope,
    active_report_resource_refs,
)
from core.services.execution.plan_identity import official_plan_identity
from core.services.scheduler.execution.execution_ledger_adapter import ledger_read_snapshot
from core.services.workbench.command_prefetch import DomainRevisionStamp, read_at_stamp, revision_stamp
from core.services.workbench.facts.archived_capture import ArchivedFactsCapture
from core.services.workbench.facts.archived_ledger_reader import ArchivedLedgerReadScope, archived_ledger_snapshot
from core.services.workbench.facts.history_documents import HistoryDocuments
from core.services.workbench.facts.preflight_checks import ExternalContextVerdicts, PreflightChecks
from core.services.workbench.facts.production_capture import CaptureScope, ProductionFactsCapture, ReadSeal
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.facts.source_revisions import PREFLIGHT_SOURCE_KEYS

from .reported_execution import load_execution

_ReadT = TypeVar("_ReadT")

#: 预检、受理与排产计算经 ``tables`` 按名读取的业务表（经共享捕获，按其绑定的活跃闭包读取）。身份经捕获的有效身份索引
#: （``refs`` / ``operation_refs``），排程行经在用底盘与版本归档，正式版本计划头行的文档经 ``saved_history_documents`` /
#: ``LivePreflightFacts.history_documents``，都不在这里。
PREFLIGHT_TABLES = (
    "Batches",
    "BatchOperations",
    "BatchExternalContexts",
    "BatchMaterials",
    "BatchMaterialStages",
    "BatchMaterialArrivals",
    "Machines",
    "MachineOpTypes",
    "Operators",
    "OperatorMachine",
    "OperatorSkill",
    "OpTypes",
    "Suppliers",
    "WorkbenchSupplierOpTypes",
    "WorkbenchOperatorProfiles",
)


#: 归责工序即现场可处置活工序的阻断码：由 ``public_issue`` 在源头统一交出 ``disposition_target``。
_FIELD_SELF_DISPOSITION_CODES = frozenset(
    {
        "wip_eta_expired",
        "paused_remaining_quantity_unknown",
        "execution_review_required",
        "execution_ledger_requires_reconciliation",
    }
)


class SelectedBatchMissing(WorkbenchCommandRejected):
    """排产输入里指定的永久批次编号在当前快照已失效（已被删除或同号重建）。"""

    def __init__(self) -> None:
        super().__init__("entity_not_found", "选中批次已失效，请刷新列表后重新选择。", 404)


def _read_at(
    conn, stamp: DomainRevisionStamp, seal: ReadSeal, ledger: ExecutionLedgerReadScope, reader: Callable[[], _ReadT]
) -> _ReadT:
    """Run ``reader`` in a short read transaction that still sees the database at ``stamp`` (``command_prefetch.
    read_at_stamp``, ``FactsChanged`` once it moved on), the sealed capture and ledger scope reading again inside it."""

    def resumed() -> _ReadT:
        with candidate_read_snapshot(conn), seal.resumed(), ledger.reader.resumed(ledger):
            return reader()

    return read_at_stamp(conn, stamp, resumed)


def _read_column_at(
    read_at: Callable[[Callable[[], Optional[str]]], Optional[str]],
    read_column: Callable[[str], Optional[str]],
    column: str,
) -> Optional[str]:
    return read_at(partial(read_column, column))


class PreflightFactsView:
    """A run's facts over one read source (``capture``) and its ledger scope (``ledger``), read-only: indexes,
    identities, the bound execution scope, checks and configuration. ``LivePreflightFacts`` and
    ``ArchivedPreflightFacts`` say how the tables the computation goes on to need are read (``captured_tables``)."""

    def __init__(self, *, ledger: Any, capture: Any):
        self.ledger: Any = ledger
        self.capture: Any = capture
        self._fingerprint: Optional[str] = None
        self._tables: Any = None
        self._execution: Optional[AdmittedExecutionProjections] = None
        self.outside_execution = {}
        self.resource_execution = {}
        self.external_groups = {}
        self._checks = None

    def captured_tables(self, names: Tuple[str, ...]) -> Dict[str, Any]:
        """The capture's tables ``names`` (name to rows), each read once the computation needs it."""
        raise NotImplementedError

    def fingerprint(self) -> str:
        if self._fingerprint is None:
            self._fingerprint = content_text(["preflight-v2", self.capture.revisions])
        return self._fingerprint

    @property
    def tables(self):
        if self._tables is None:
            self._tables = {name: self.capture.table(name) for name in PREFLIGHT_TABLES}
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
        batches = self.capture.index("Batches", "batch_id")
        result = []
        for ref in refs:
            key = identities.get(ref)
            if key is None:
                raise SelectedBatchMissing()
            result.append({**batches[key], "ref": ref})
        return result

    def active_chassis_scope(self, version: int):
        return self.capture.active_chassis_scope(version)

    def bind_execution(self, projections: AdmittedExecutionProjections) -> None:
        """绑定这份快照的执行范围：读事务结束后从原始台账事实投影出的那一份（``project_loaded_fact_map``）。排产检查先绑
        整批结案闭包，按算出的下界并入范围外报工后再绑受理的整份范围。"""
        self._execution = projections

    @property
    def execution(self) -> AdmittedExecutionProjections:
        """这份快照绑定的执行范围（``bind_execution``），按工序编号索引，共用一份 ``plan_identity``。"""
        if self._execution is None:
            raise RuntimeError(
                "Bind this snapshot's execution projections (bind_execution) after its read transaction, "
                "projected from the ledger facts it read, before reading them"
            )
        return self._execution

    def execution_slice(self, refs: AbstractSet[str]) -> AdmittedExecutionProjections:
        """已绑定执行范围里 ``refs`` 的那部分，按工序编号排序，共用同一 ``plan_identity``。"""
        bound = self.execution
        return AdmittedExecutionProjections(
            by_ref={ref: bound.by_ref[ref] for ref in sorted(refs)}, plan_identity=bound.plan_identity
        )

    @property
    def external_contexts(self):
        """``BatchExternalContexts`` by operation id: the capture's one index of it (``FactsCaptureBase.index``), shared
        by this snapshot's checks, external cycles, closeout judgement and solve request, the same read-source view
        ``GenerationFacts.external_contexts`` gives over a run archive. It reads the one table, so a stale-baseline
        adoption's split check does not load every preflight table."""
        return self.capture.index("BatchExternalContexts", "operation_id")

    @cached_property
    def context_verdicts(self) -> ExternalContextVerdicts:
        """这份快照每道外协工序冻结周期记录本身的结论：结案判定的分裂核对、外协组索引与受理核对（``checks``）共用。
        它只读 ``external_contexts`` 这一张表，过期基准的分裂核对同样不加载全部预检表。"""
        return ExternalContextVerdicts(self.external_contexts)

    def checks(self):
        if self._checks is None:
            self._checks = PreflightChecks(
                self.tables, self.context_verdicts, self.capture.resource_facts, index=self.capture.index
            )
        return self._checks

    def configuration(self) -> ScheduleConfigSnapshot:
        """The scheduling configuration snapshot for this read source."""
        raise NotImplementedError

    def saved_history_documents(self, version: int) -> Optional[HistoryDocuments]:
        """正式版本 ``version`` 的文档，只在捕获已持有的计划头行里找（``FactsCaptureBase.saved_history_documents``），
        不读库；不在这份事实闭包里的版本为 None。"""
        return self.capture.saved_history_documents(version)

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


class ArchivedPreflightFacts(PreflightFactsView):
    """The facts of an admitted run archive (``ArchivedFactsCapture``) in memory, for background computation: no
    connection, no write stamp and no later read; every table is the archive's own."""

    def __init__(self, *, ledger: ArchivedLedgerReadScope, capture: ArchivedFactsCapture):
        super().__init__(ledger=ledger, capture=capture)
        self._config_snapshot: Optional[ScheduleConfigSnapshot] = None

    @classmethod
    @contextmanager
    def open(cls, capture: ArchivedFactsCapture) -> Iterator["ArchivedPreflightFacts"]:
        """The archive's facts under a connection-free ledger scope (``archived_ledger_snapshot``); no SQLite
        transaction is opened."""
        with archived_ledger_snapshot(capture) as ledger:
            yield cls(ledger=ledger, capture=capture)

    def captured_tables(self, names: Tuple[str, ...]) -> Dict[str, Any]:
        return {name: self.capture.table(name) for name in names}

    def configuration(self) -> ScheduleConfigSnapshot:
        if self._config_snapshot is None:
            self._config_snapshot = build_schedule_config_snapshot(self.capture.archive["schedule_config"])
        return self._config_snapshot


class LivePreflightFacts(PreflightFactsView):
    """Production facts read in one read transaction (Phase 1, ``open``), sealed when it ends however it ends; computing
    on them (Phase 2) reads anything more only at that transaction's write stamp (``read_at_stamp``)."""

    def __init__(self, conn, *, ledger: ExecutionLedgerReadScope, capture: ProductionFactsCapture):
        super().__init__(ledger=ledger, capture=capture)
        self.conn = conn
        #: 第一阶段读事务正常读完时的域修订标记（``open``）；读事务还开着或没有正常读完时为 None。
        self._stamp: Optional[DomainRevisionStamp] = None
        self._history_documents: Dict[int, HistoryDocuments] = {}

    @classmethod
    @contextmanager
    def open(
        cls,
        conn,
        *,
        capture: Optional[ProductionFactsCapture] = None,
        stamp_keys: Tuple[str, ...] = PREFLIGHT_SOURCE_KEYS,
        stamp_revisions: Optional[Mapping[str, int]] = None,
    ) -> Iterator["LivePreflightFacts"]:
        """在一个读事务里读第一阶段的事实（``capture`` 缺省时新建这次事务的捕获）。无论怎样退出，捕获都随读事务封存
        （台账读作用域随它的读快照退出封存）；正常读完时还在读事务里记下这份事实所在的域修订标记（``stamp``），之后只用已读的
        事实计算，依赖计算结果的补读经 ``read_at_stamp``。"""
        with candidate_read_snapshot(conn), ledger_read_snapshot(conn) as ledger:
            facts = cls(conn, ledger=ledger, capture=ProductionFactsCapture(conn) if capture is None else capture)
            try:
                yield facts
                revisions = stamp_revisions
                if revisions is None and stamp_keys == PREFLIGHT_SOURCE_KEYS:
                    revisions = facts.capture.revisions
                stamp = revision_stamp(conn, stamp_keys, revisions=revisions)
            finally:
                facts.capture.seal()
        facts._stamp = stamp

    def bind_scope(self, scope: CaptureScope) -> CaptureScope:
        """第一阶段：给共享捕获绑定这次读快照的最终活跃闭包（``ProductionFactsCapture.bind_scope``），并把闭包所在读快照
        点查到的正式头（``CaptureScope.official_head``）注入台账读作用域作当前正式计划（``bind_current_plan``，还没有
        正式计划时为 None），台账不再另查。每个在线读快照只对最终闭包调这一次；为窄读先行的中间绑定只绑捕获
        （``capture.bind_scope``）。交回 ``scope``。"""
        self.capture.bind_scope(scope)
        head = scope.official_head
        self.ledger.bind_current_plan(None if head["version"] is None else official_plan_identity(head))
        return scope

    @property
    def stamp(self) -> DomainRevisionStamp:
        if self._stamp is None:
            raise RuntimeError(
                "Live preflight facts read at their domain revision stamp only once their read transaction (open) "
                "has read them through; read what Phase 1 needs in that transaction instead"
            )
        return self._stamp

    def read_at_stamp(self, reader: Callable[[], _ReadT]) -> _ReadT:
        """补读依赖计算结果的事实（范围外实占按算出的下界、真要建日历时的日历表、设备时段要核的停机、受理归档按算出的忙工序、
        真要比对时的正式版本文档单列）：封存后在域修订仍停在 ``stamp`` 的短读事务里读进同一份捕获与台账
        （``command_prefetch.read_at_stamp``，域事实已变即抛 ``FactsChanged``）。读事务还没正常读完（没有 ``stamp``）时调用即拒绝。"""
        return _read_at(self.conn, self.stamp, self.capture.read_seal, self.ledger, reader)

    def captured_tables(self, names: Tuple[str, ...]) -> Dict[str, Any]:
        """捕获的 ``names`` 这几张表：都已持有（已读过，或从仍与现场吻合的已准入归档整表取，``holds``）时不开事务；
        否则按算出的需要在 ``stamp`` 上一次补读齐（``read_at_stamp``）。"""
        capture = self.capture
        if not all(capture.holds(name) for name in names):
            self.read_at_stamp(lambda: capture.materialize(names))
        return {name: capture.table(name) for name in names}

    def configuration(self) -> ScheduleConfigSnapshot:
        return default_schedule_config_snapshot()

    def materialize_preflight(self) -> None:
        """第一阶段：在读事务里读完检查与采用复核按名读的表（``PREFLIGHT_TABLES``）、闭包各正式版本的计划头行（排产的正式
        基准与各版文档读它们）与来源修订；捕获与台账已按这次排产的活跃闭包绑定（``bind_scope``）。按算出的结果才读的事实
        （真要建日历时的日历表、设备时段的停机、受理归档）在第二阶段经 ``read_at_stamp`` 补读。"""
        self.capture.materialize((*PREFLIGHT_TABLES, "ScheduleHistory"))
        self.fingerprint()

    def materialize_execution(self, refs: Iterable[str]) -> Dict[str, Any]:
        """第一阶段：在读事务里读出 ``refs`` 的原始台账事实（``reported_execution.load_execution``，同时读进它们的台账工序行
        与当前正式计划），连同在它们上面计算还要从台账读的各报工设备人员（按原始有效报工行）；投影在读事务结束后做
        （``ledger_reader.project_loaded_fact_map``）。"""
        loaded = load_execution(self.ledger, refs)
        self.ledger.reader.resources(self.ledger, active_report_resource_refs(loaded))
        return loaded

    def materialize_ledger_facts(self, *, operation_refs: Iterable[str], resource_refs: Iterable[str]) -> None:
        """第一阶段：在读事务里，为不经这份台账装载得来的执行事实（已准入归档里的执行投影）读完在它们上面计算还要从台账读的
        事实：``resource_refs`` 这些报工设备人员，以及 ``operation_refs`` 里不在这份捕获闭包中的工序行（范围外实占按它们判
        来源与工种）；当前正式计划已随闭包注入（``bind_scope``）。"""
        ledger = self.ledger
        ledger.reader.resources(ledger, resource_refs)
        outside = [ref for ref in operation_refs if ref not in self.operation_ids_by_ref]
        if outside:
            ledger.reader.operation_rows(ledger, outside)

    def history_documents(self, version: int) -> HistoryDocuments:
        """正式版本 ``version`` 的计划头行文档，这份事实的读者共用一份：捕获持有这一版头行时就是它的
        （``saved_history_documents``），不读库；否则读者访问哪份文档，才在 ``stamp`` 的短读事务里只取那一列原文
        （``read_at_stamp``），退出读事务后再解码。按需读取只持有连接、写入标记、封存态与台账作用域，不持有这份事实或捕获。"""
        documents = self.saved_history_documents(version)
        if documents is not None:
            return documents
        if version not in self._history_documents:
            read_at = partial(_read_at, self.conn, self.stamp, self.capture.read_seal, self.ledger)
            self._history_documents[version] = HistoryDocuments(
                partial(_read_column_at, read_at, self.capture.history_column_reader(version))
            )
        return self._history_documents[version]
