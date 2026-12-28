"""工种切换扫描（``BIT_CHANGEOVERS``）：一侧完整的设备占用在一个窗口与一组范围工序下的切换事实。

切换、冲突、缺口与未知工作的规则只在 aps-solver 内核里实现一次（``solver_go/internal/project/changeovers.go``）；
这里只把一侧的安排按列交给内核（``ChangeoverInput``，安排对象在明细需要时才按下标物化）、组帧，并把结果组装成
公开字段（``ChangeoverScan``）。一个请求的扫描先在读快照内登记到它的批量器（``ChangeoverScans.register``，纯内存），
第一次取结果时在事务外把尚未计算的扫描组成一帧（超出帧预算才按来源分帧）发给内核，结果按登记句柄留存。
"""

from dataclasses import dataclass
from datetime import datetime
from functools import cached_property
from itertools import islice
from typing import (
    AbstractSet,
    Any,
    Callable,
    Dict,
    FrozenSet,
    Hashable,
    Iterator,
    List,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
)

from core.infrastructure.wire_codec import (
    BIT_CHANGEOVERS,
    CHG_ARRANGEMENT_BACKGROUND,
    CHG_ARRANGEMENT_RESERVATION,
    CHG_ARRANGEMENT_ROW_ACTUAL,
    CHG_CONFLICT_CONFIRMED,
    CHG_CONFLICT_EXCLUDED,
    CHG_CONFLICT_UNKNOWN,
    CHG_SCAN_COMPLETE,
    CHG_SCAN_PARTIAL,
    CHG_SCAN_UNAVAILABLE,
    ChgArrangementRow,
    ChgConflictRow,
    ChgEventRow,
    ChgGapRow,
    ChgScanResultRow,
    ChgScanRow,
    ChgScopeOperationRow,
    ChgSourceRow,
)
from core.models.workbench_changeover import (
    ARRANGEMENT_CONFLICT_CODE,
    ARRANGEMENT_CONFLICT_MESSAGE,
    ARRANGEMENTS_UNAVAILABLE_MESSAGE,
    CHANGEOVER_METRIC_VERSION,
    MACHINE_GAP,
    TYPE_GAP,
    ChangeoverArrangement,
    ChangeoverPhysicalKey,
    physical_key,
)
from core.shared.local_datetime import datetime_to_us

from .project_frame import ProjectFrame

_STATES = {CHG_SCAN_COMPLETE: "complete", CHG_SCAN_PARTIAL: "partial", CHG_SCAN_UNAVAILABLE: "unavailable"}
_CONFLICTS = {CHG_CONFLICT_EXCLUDED: False, CHG_CONFLICT_CONFIRMED: True, CHG_CONFLICT_UNKNOWN: None}
#: 每帧安排行与范围工序行合计的上限：一行至多 35 字节，整帧远低于 64 MiB 的请求体上限；一侧的安排受窗口工序上限约束，
#: 单个来源远小于它。
_FRAME_ROWS = 1_000_000


def arrangement_kind(row_ref: Optional[str], segment_index: Optional[int]) -> int:
    """一条安排的种类：没有保存行持有的历史段、保存行持有的报工实占段、保存行的整段安排。"""
    if row_ref is None:
        return CHG_ARRANGEMENT_BACKGROUND
    return CHG_ARRANGEMENT_RESERVATION if segment_index is None else CHG_ARRANGEMENT_ROW_ACTUAL


class ChangeoverInput(NamedTuple):
    """一侧完整的设备占用安排，按内核读的列给出：起止微秒、工序、设备（无设备为 None）、工种（缺为 None）、种类
    （``arrangement_kind``）与同设备同起止时定先后的 ``sort_key``；``arrangement(i)`` 在明细需要时物化第 i 条。"""

    start_us: Sequence[int]
    end_us: Sequence[int]
    operation_refs: Sequence[str]
    machine_refs: Sequence[Optional[str]]
    type_refs: Sequence[Optional[str]]
    kinds: Sequence[int]
    sort_keys: Sequence[Tuple[Any, ...]]
    arrangement: Callable[[int], ChangeoverArrangement]


def changeover_input(arrangements: Sequence[ChangeoverArrangement]) -> ChangeoverInput:
    """已经物化的一组安排（试调两侧）按列交给内核。"""
    return ChangeoverInput(
        start_us=[datetime_to_us(item.start) for item in arrangements],
        end_us=[datetime_to_us(item.end) for item in arrangements],
        operation_refs=[item.operation_ref for item in arrangements],
        machine_refs=[item.machine_ref for item in arrangements],
        type_refs=[item.type_ref for item in arrangements],
        kinds=[arrangement_kind(item.row_ref, item.segment_index) for item in arrangements],
        sort_keys=[item.sort_key for item in arrangements],
        arrangement=arrangements.__getitem__,
    )


def _ends(previous: ChangeoverArrangement, current: ChangeoverArrangement) -> Dict[str, Any]:
    """一次切换或一条重叠指名的设备与两端安排：各自的工序、行、报工段、导航段与实际起止。"""
    return {
        "machine_ref": current.machine_ref,
        "machine_label": current.machine_label,
        "previous_operation_ref": previous.operation_ref,
        "next_operation_ref": current.operation_ref,
        "previous_operation_label": previous.operation_label,
        "next_operation_label": current.operation_label,
        "previous_row_ref": previous.row_ref,
        "next_row_ref": current.row_ref,
        "previous_segment_index": previous.segment_index,
        "next_segment_index": current.segment_index,
        "previous_display_segment_index": previous.display_segment_index,
        "next_display_segment_index": current.display_segment_index,
        "previous_start": previous.start.isoformat(),
        "previous_end": previous.end.isoformat(),
        "next_start": current.start.isoformat(),
        "next_end": current.end.isoformat(),
    }


def _gap_rules(gap: ChgGapRow) -> Tuple[Tuple[str, str, str], ...]:
    return ((MACHINE_GAP,) if gap.missing_machine else ()) + ((TYPE_GAP,) if gap.missing_type else ())


@dataclass(frozen=True)
class ChangeoverScan:
    """一侧在一个窗口里的切换（内核的一次扫描）：各读者共用的计数、它咨询过的物理占用里有哪些实绩，以及只有
    ``details`` 才展开的事实。``known_count`` 只在一侧没有保存安排时为 None；计数未知时 ``reason`` 把每类问题各说一次。
    ``consulted_row_actuals`` 表示咨询过保存行持有的报工段，``consulted_background`` 表示咨询过没有保存行持有的历史段：
    已保存的来源从哪里读出这个计数（含 0 次）。"""

    count: Optional[int]
    known_count: Optional[int]
    changed_machine_count: Optional[int]
    known_changed_machine_count: Optional[int]
    state: str
    unknown_count: int
    covered_operation_refs: Tuple[str, ...]
    conflict: Optional[bool]
    conflict_count: Optional[int]
    reason: Optional[str]
    consulted_row_actuals: bool
    consulted_background: bool
    metric_version: str
    _arrangement: Callable[[int], ChangeoverArrangement]
    _events: Tuple[ChgEventRow, ...]
    _gaps: Tuple[ChgGapRow, ...]
    _conflicts: Tuple[ChgConflictRow, ...]
    _consulted: Tuple[int, ...]
    _machine_refs: Sequence[Optional[str]] = ()
    _operation_refs: Sequence[str] = ()
    _start_us: Sequence[int] = ()

    @classmethod
    def of(
        cls,
        row: ChgScanResultRow,
        arrangement: Callable[[int], ChangeoverArrangement],
        *,
        covered: Tuple[str, ...],
        events: Tuple[ChgEventRow, ...],
        gaps: Tuple[ChgGapRow, ...],
        conflicts: Tuple[ChgConflictRow, ...],
        consulted: Tuple[int, ...],
        machine_refs: Sequence[Optional[str]] = (),
        operation_refs: Sequence[str] = (),
        start_us: Sequence[int] = (),
    ) -> "ChangeoverScan":
        complete = row.state == CHG_SCAN_COMPLETE
        messages = [message for gap in gaps for _field, _code, message in _gap_rules(gap)]
        if conflicts:
            messages.append(ARRANGEMENT_CONFLICT_MESSAGE)
        return cls(
            count=row.event_count if complete else None,
            known_count=row.event_count,
            changed_machine_count=row.changed_machine_count if complete else None,
            known_changed_machine_count=row.changed_machine_count,
            state=_STATES[row.state],
            unknown_count=row.unknown_count,
            covered_operation_refs=covered,
            conflict=_CONFLICTS[row.conflict_state],
            conflict_count=row.conflict_count,
            reason="；".join(dict.fromkeys(messages)) or None,
            consulted_row_actuals=row.consulted_row_actuals,
            consulted_background=row.consulted_background,
            metric_version=CHANGEOVER_METRIC_VERSION,
            _arrangement=arrangement,
            _events=events,
            _gaps=gaps,
            _conflicts=conflicts,
            _consulted=consulted,
            _machine_refs=machine_refs,
            _operation_refs=operation_refs,
            _start_us=start_us,
        )

    def raw_events(self) -> Tuple[ChgEventRow, ...]:
        """Raw kernel event index rows for compact filtering and pagination before materializing endpoints."""
        return self._events

    def event_machine_ref(self, event: ChgEventRow) -> Optional[str]:
        return self._machine_refs[event.current_idx]

    def event_machine_label(self, event: ChgEventRow) -> Optional[str]:
        return self._arrangement(event.current_idx).machine_label

    def event_next_operation_ref(self, event: ChgEventRow) -> str:
        return self._operation_refs[event.current_idx]

    def event_next_start_us(self, event: ChgEventRow) -> int:
        return self._start_us[event.current_idx]

    def materialize_event(self, event: ChgEventRow) -> Dict[str, Any]:
        """Materialize one confirmed changeover event dict from its raw index row."""
        previous, current = self._arrangement(event.previous_idx), self._arrangement(event.current_idx)
        return {
            **_ends(previous, current),
            "previous_type_ref": previous.type_ref,
            "next_type_ref": current.type_ref,
            "previous_type": previous.type_label,
            "next_type": current.type_label,
            "sequence": event.sequence,
            "overlap": previous.end > current.start,
            "conflict": event.conflict,
            "state": "partial" if event.conflict else "complete",
        }

    @cached_property
    def consulted_keys(self) -> FrozenSet[ChangeoverPhysicalKey]:
        """扫描咨询过的每个物理占用，首次读取时物化：只有生产条件读它。"""
        return frozenset(physical_key(self._arrangement(index)) for index in self._consulted)

    def summary(self) -> Dict[str, Any]:
        """只有计数与成员，各计数读者都这样取（``build_changeover_metrics``）。"""
        return {
            "count": self.count,
            "known_count": self.known_count,
            "changed_machine_count": self.changed_machine_count,
            "known_changed_machine_count": self.known_changed_machine_count,
            "state": self.state,
            "unknown_count": self.unknown_count,
            "covered_operation_refs": list(self.covered_operation_refs),
            "metric_version": self.metric_version,
        }

    def events(self) -> List[Dict[str, Any]]:
        """已确认的切换，按后段起点、设备与机内位置排序。"""
        return [self.materialize_event(event) for event in self._events]

    def issues(self) -> List[Dict[str, Any]]:
        """窗口计数读到的每项缺失事实与冲突，或为什么一条安排也读不到。"""
        if self.known_count is None:
            return [{"code": "arrangements_unavailable", "message": ARRANGEMENTS_UNAVAILABLE_MESSAGE}]
        issues = []
        for gap in self._gaps:
            row = self._arrangement(gap.arrangement_idx)
            located = {"machine_ref": row.machine_ref} if row.machine_ref is not None else {}
            issues.extend(
                {
                    "code": code,
                    "message": message,
                    "field": field,
                    **located,
                    "operation_ref": row.operation_ref,
                    "row_ref": row.row_ref,
                }
                for field, code, message in _gap_rules(gap)
            )
        issues.extend(
            {
                "code": ARRANGEMENT_CONFLICT_CODE,
                "message": ARRANGEMENT_CONFLICT_MESSAGE,
                **_ends(self._arrangement(item.previous_idx), self._arrangement(item.current_idx)),
            }
            for item in self._conflicts
        )
        return issues

    def details(self) -> Dict[str, Any]:
        """已确认的切换与全部问题：事件明细展示的内容。"""
        return {
            "events": self.events(),
            "count": self.count,
            "known_count": self.known_count,
            "changed_machine_count": self.changed_machine_count,
            "known_changed_machine_count": self.known_changed_machine_count,
            "state": self.state,
            "unknown_count": self.unknown_count,
            "covered_operation_refs": list(self.covered_operation_refs),
            "conflict": self.conflict,
            "conflict_count": self.conflict_count,
            "issues": self.issues(),
            "metric_version": self.metric_version,
            "source": "saved_arrangement_sequence",
        }


#: 没有保存安排的一侧：计数始终未知，绝不是 0。
UNAVAILABLE_CHANGEOVER_SCAN = ChangeoverScan(
    count=None,
    known_count=None,
    changed_machine_count=None,
    known_changed_machine_count=None,
    state="unavailable",
    unknown_count=1,
    covered_operation_refs=(),
    conflict=None,
    conflict_count=None,
    reason=ARRANGEMENTS_UNAVAILABLE_MESSAGE,
    consulted_row_actuals=False,
    consulted_background=False,
    metric_version=CHANGEOVER_METRIC_VERSION,
    _arrangement=().__getitem__,
    _events=(),
    _gaps=(),
    _conflicts=(),
    _consulted=(),
)

#: 一次扫描：来源在帧内的下标、范围工序、半开窗口的起止微秒（None 读整条序列）。
_Scan = Tuple[int, FrozenSet[str], Optional[Tuple[int, int]]]


def _project(inputs: Sequence[ChangeoverInput], scans: Sequence[_Scan]) -> List[ChangeoverScan]:
    """一帧：全部来源共用按永久编号升序的工序与设备目录（于是内核按下标排出的成员与事件次序就是按编号的次序），
    工种只比相等；排序名次是来源内按 ``sort_key`` 的稳定名次。"""
    operations = sorted({ref for item in inputs for ref in item.operation_refs})
    operation_index = {ref: index for index, ref in enumerate(operations)}
    frame = ProjectFrame((ref for item in inputs for ref in item.machine_refs if ref is not None), ())
    types: Dict[str, int] = {}
    arrangements: List[ChgArrangementRow] = []
    for item in inputs:
        ranks = [0] * len(item.sort_keys)
        for rank, index in enumerate(sorted(range(len(item.sort_keys)), key=item.sort_keys.__getitem__)):
            ranks[index] = rank
        for index, machine_ref in enumerate(item.machine_refs):
            type_ref = item.type_refs[index]
            arrangements.append(
                ChgArrangementRow(
                    item.start_us[index],
                    item.end_us[index],
                    ranks[index],
                    operation_index[item.operation_refs[index]],
                    machine_ref is not None,
                    0 if machine_ref is None else frame.machines[machine_ref],
                    type_ref is not None,
                    0 if type_ref is None else types.setdefault(type_ref, len(types)),
                    item.kinds[index],
                )
            )
    scan_rows: List[ChgScanRow] = []
    scope_rows: List[ChgScopeOperationRow] = []
    for source, scope, window in scans:
        members = sorted(operation_index[ref] for ref in scope if ref in operation_index)
        scan_rows.append(
            ChgScanRow(source, window is not None, 0 if window is None else frame.window(*window), len(members))
        )
        scope_rows.extend(ChgScopeOperationRow(op) for op in members)
    frame.add(
        BIT_CHANGEOVERS,
        chg_operation_count=len(operations),
        chg_sources=[ChgSourceRow(len(item.start_us)) for item in inputs],
        chg_arrangements=arrangements,
        chg_scans=scan_rows,
        chg_scope_operations=scope_rows,
    )
    response = frame.run()
    covered, events, gaps = iter(response.chg_covered), iter(response.chg_events), iter(response.chg_gaps)
    conflicts, consulted = iter(response.chg_conflicts), iter(response.chg_consulted)
    return [
        ChangeoverScan.of(
            row,
            inputs[source].arrangement,
            covered=tuple(operations[item.operation_idx] for item in islice(covered, row.covered_count)),
            events=tuple(islice(events, row.event_count)),
            gaps=tuple(islice(gaps, row.gap_count)),
            conflicts=tuple(islice(conflicts, row.conflict_count)),
            consulted=tuple(item.arrangement_idx for item in islice(consulted, row.consulted_count)),
            machine_refs=inputs[source].machine_refs,
            operation_refs=inputs[source].operation_refs,
            start_us=inputs[source].start_us,
        )
        for (source, _scope, _window), row in zip(scans, response.chg_scan_results)
    ]


def _frames(inputs: Sequence[ChangeoverInput], scans: Sequence[_Scan]) -> Iterator[Tuple[List[int], List[int]]]:
    """按来源顺序把扫描装进帧：每帧是 (来源下标, 扫描下标)；加入下一个来源会让安排行与范围工序行超过 ``_FRAME_ROWS``
    时另起一帧。"""
    by_source: Dict[int, List[int]] = {}
    for index, (source, _scope, _window) in enumerate(scans):
        by_source.setdefault(source, []).append(index)
    sources: List[int] = []
    members: List[int] = []
    rows = 0
    for source, indexes in by_source.items():
        size = len(inputs[source].start_us) + sum(len(scans[index][1]) for index in indexes)
        if sources and rows + size > _FRAME_ROWS:
            yield sources, members
            sources, members, rows = [], [], 0
        sources.append(source)
        members.extend(indexes)
        rows += size
    if sources:
        yield sources, members


def _scan_all(inputs: Sequence[ChangeoverInput], scans: Sequence[_Scan]) -> List[ChangeoverScan]:
    """全部扫描的结果，与 ``scans`` 同序。"""
    results: Dict[int, ChangeoverScan] = {}
    for sources, members in _frames(inputs, scans):
        local = {source: position for position, source in enumerate(sources)}
        projected = _project(
            [inputs[source] for source in sources],
            [(local[scans[index][0]], scans[index][1], scans[index][2]) for index in members],
        )
        results.update(zip(members, projected))
    return [results[index] for index in range(len(scans))]


def scan_changeover_inputs(requests: Sequence[Tuple[ChangeoverInput, AbstractSet[str]]]) -> List[ChangeoverScan]:
    """每个来源整条序列的一次扫描，范围是各自的工序：试调两侧在一帧里扫完。"""
    return _scan_all(
        [item for item, _scope in requests],
        [(index, frozenset(scope), None) for index, (_item, scope) in enumerate(requests)],
    )


class ChangeoverScans:
    """一个请求的换型扫描批量器。``register`` 在读快照内登记一次扫描（来源按 ``source_key`` 只读一次），返回句柄；
    ``scan`` 第一次取某个句柄时，在事务外把全部已登记、尚未计算的扫描一起交给内核。"""

    def __init__(self) -> None:
        self._sources: Dict[Hashable, int] = {}
        self._inputs: List[ChangeoverInput] = []
        self._handles: Dict[_Scan, int] = {}
        self._scans: List[_Scan] = []
        self._results: Dict[int, ChangeoverScan] = {}

    def register(
        self,
        source_key: Hashable,
        load: Callable[[], ChangeoverInput],
        *,
        scope: AbstractSet[str],
        window: Optional[Tuple[datetime, datetime]],
    ) -> int:
        """登记来源 ``source_key``（首次登记时用 ``load`` 读出它的安排）在半开窗口 ``window``（None 读整条序列）里、
        以 ``scope`` 为范围工序的一次扫描；同一来源、范围与窗口只算一次。"""
        if source_key not in self._sources:
            self._sources[source_key] = len(self._inputs)
            self._inputs.append(load())
        bounds = None if window is None else (datetime_to_us(window[0]), datetime_to_us(window[1]))
        scan = (self._sources[source_key], frozenset(scope), bounds)
        if scan not in self._handles:
            self._handles[scan] = len(self._scans)
            self._scans.append(scan)
        return self._handles[scan]

    def scan(self, handle: int) -> ChangeoverScan:
        if handle not in self._results:
            pending = [index for index in range(len(self._scans)) if index not in self._results]
            for index, scan in zip(pending, _scan_all(self._inputs, [self._scans[index] for index in pending])):
                self._results[index] = scan
        return self._results[handle]
