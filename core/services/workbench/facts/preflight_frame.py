"""一帧 ``CMD_PREFLIGHT``：排产检查（含保留种子复核）与跳过工序扩窗诊断共用的目录、视界、资质、停机与内核调用。

两种帧都要建全厂候选池，机台、人员目录是资料目录里的全部设备与人员，并上本帧引用到的键（种子、处置、历史段、范围外占用与
未证集合里可能已删除的设备人员）。工种目录是本帧链路行与种子用到的工种，各按永久键升序编号；视界与日历编码同 ``EvalFrame``
（``KernelFrame``）：视界只由按日历推算的起点 ``forward_from`` 打开。只有真按日历推算的帧才读工作日历与班次；停机只在
本帧有正时长自制占机段（``hold_machine``）时读，交目录机台的全部有效停机行、不按视界裁剪（内核按停机并集核相交，复核提示
要报合并后的完整停机段），所以占机段不打开视界。资质四表与 ``CMD_EVALUATE`` 同口径（``qualification_fields``），纯外协帧不带，也不投影人员资格。

工序表 ``PfOps`` 由 ``op_fields`` 编出：工序永久编号与 ``(批次号, 工序号, 工序主键)`` 各取升序名次，合并外协组按首次出现
编号，直接前道按宿主顺序铺满 ``PfPreds``。链路行的状态与问题位按 ``PF_STATUSES`` / ``issue_bits`` 从任务行归约。
"""

from __future__ import annotations

from functools import cached_property
from typing import Any, Collection, Dict, Hashable, Iterable, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from core.infrastructure import wire_codec
from core.infrastructure.kernel_session import default_kernel_session
from core.infrastructure.wire_codec import (
    PfChainRow,
    PfIndexRow,
    PfOpRow,
    PreflightRequest,
    PreflightResponse,
)

from .calendar_inputs import CAPTURE_CALENDAR_TABLES, directory_downtimes
from .eval_frame import EvalCalendar, KernelFrame, qualification_fields
from .preflight_checks import PreflightChecks
from .preflight_dependencies import is_mandatory_protected

#: 任务行状态在线上的取值；``STATUS_NAMES`` 是它的反查。
PF_STATUSES = {
    "eligible": wire_codec.PF_ELIGIBLE,
    "auto_assign_required": wire_codec.PF_AUTO_ASSIGN_REQUIRED,
    "skipped": wire_codec.PF_SKIPPED,
    "blocked": wire_codec.PF_BLOCKED,
    "protected": wire_codec.PF_PROTECTED,
}
STATUS_NAMES = {value: name for name, value in PF_STATUSES.items()}

# 任务行问题码归约成的问题位：越窗跳过、前道排除与四个资源缺口各一位，其余一律记“其他”。
_ISSUE_BITS = {
    "ready_after_window": wire_codec.PF_ISSUE_WINDOW_SKIP,
    "material_after_window": wire_codec.PF_ISSUE_WINDOW_SKIP,
    "predecessor_excluded": wire_codec.PF_ISSUE_PREDECESSOR_EXCLUDED,
    "machine_missing": wire_codec.PF_ISSUE_MACHINE_MISSING,
    "operator_missing": wire_codec.PF_ISSUE_OPERATOR_MISSING,
    "operator_skill_missing": wire_codec.PF_ISSUE_OPERATOR_SKILL_MISSING,
    "machine_authorization_missing": wire_codec.PF_ISSUE_MACHINE_AUTHORIZATION_MISSING,
}


def issue_bits(codes: Iterable[str]) -> int:
    """一行问题码集合的问题位（``PF_ISSUE_*``）。"""
    bits = 0
    for code in codes:
        bits |= _ISSUE_BITS.get(code, wire_codec.PF_ISSUE_OTHER)
    return bits


class PfOp(NamedTuple):
    """``PfOps`` 的一道工序：``ref`` 是工序永久编号，``group`` 是它所在合并外协组的身份（没有为 None），
    ``predecessors`` 是它的直接前道在本表里的下标（宿主前道列表顺序）。"""

    op_id: int
    seq: int
    ref: str
    batch_id: str
    group: Optional[Hashable]
    predecessors: Sequence[int]


def op_fields(ops: Sequence[PfOp]) -> Dict[str, Any]:
    """``ops`` 的 ``pf_ops`` 与 ``pf_preds``。"""
    positions = range(len(ops))
    ref_rank = {idx: rank for rank, idx in enumerate(sorted(positions, key=lambda idx: ops[idx].ref))}
    order_rank = {
        idx: rank
        for rank, idx in enumerate(sorted(positions, key=lambda idx: (ops[idx].batch_id, ops[idx].seq, ops[idx].op_id)))
    }
    groups: Dict[Hashable, int] = {}
    rows: List[PfOpRow] = []
    preds: List[PfIndexRow] = []
    for idx, op in enumerate(ops):
        group_idx = 0 if op.group is None else groups.setdefault(op.group, len(groups))
        rows.append(
            PfOpRow(
                op.op_id, op.seq, ref_rank[idx], order_rank[idx], op.group is not None, group_idx, len(op.predecessors)
            )
        )
        preds.extend(PfIndexRow(pred) for pred in op.predecessors)
    return {"pf_ops": rows, "pf_preds": preds}


class PreflightFrame(KernelFrame):
    def __init__(
        self,
        mode: int,
        catalogs: Mapping[str, Mapping[str, Any]],
        *,
        machines: Iterable[str],
        operators: Iterable[str],
        work_types: Iterable[str],
    ) -> None:
        """``catalogs`` 是资料目录（``PreflightChecks.catalogs``）；``machines`` / ``operators`` / ``work_types`` 是本帧
        引用到的键。机台、人员目录并上资料目录里的全部设备与人员。"""
        super().__init__((*catalogs["machine"], *machines), (*catalogs["operator"], *operators), work_types)
        self.mode = mode
        #: 本帧有正时长自制占机段（``hold_machine``），要带目录机台的停机。
        self.needs_downtimes = False

    def hold_machine(self) -> None:
        """声明本帧有正时长自制占机段要核停机：带上目录机台的停机。"""
        self.needs_downtimes = True

    @cached_property
    def _resource_keys(self) -> Tuple[Tuple[str, str], ...]:
        """按内核资源号（机台 m 为 m，人员 o 为机台数 + o）排的 ``(资源种类, 永久键)``：只有排产检查报出资源重叠时才读，
        首次读时建。"""
        return (*(("machine_id", key) for key in self.machines), *(("operator_id", key) for key in self.operators))

    @cached_property
    def _work_type_keys(self) -> Tuple[str, ...]:
        """按工种号排的工种永久键：只有排产检查的产能概览报瓶颈工种时才读，首次读时建。"""
        return tuple(self.work_types)

    def resource_key(self, resource_idx: int) -> Tuple[str, str]:
        """内核资源号的 ``(资源种类, 永久键)``。"""
        return self._resource_keys[resource_idx]

    def work_type_key(self, idx: int) -> str:
        return self._work_type_keys[idx]

    def chain_row(
        self,
        row: Mapping[str, Any],
        *,
        external: bool,
        op_type_id: Optional[str],
        machine_id: Optional[str],
        operator_id: Optional[str],
        urgent: bool,
        slot_work_us: int,
        release_us: int,
        ext_cycle_us: int,
        ready_day: Optional[int] = None,
        material_day: Optional[int] = None,
    ) -> PfChainRow:
        """任务行或处置行 ``row`` 的链路行：输入状态、问题位与必出种子取自行本身，外协（``external``）、工种与预设设备
        人员取工序资料；``ready_day`` / ``material_day`` 是核齐套时的有效齐套日与物料到齐日（纪元日）。"""
        return PfChainRow(
            PF_STATUSES[row["status"]],
            issue_bits(item["code"] for item in row["issues"]),
            external,
            urgent,
            is_mandatory_protected(row),
            *self.work_type_ref(op_type_id),
            *self.machine_ref(machine_id),
            *self.operator_ref(operator_id),
            slot_work_us,
            release_us,
            ext_cycle_us,
            ready_day is not None,
            0 if ready_day is None else ready_day,
            material_day is not None,
            0 if material_day is None else material_day,
        )

    def unproven_fields(self, machines: Collection[str], operators: Collection[str]) -> Dict[str, Any]:
        """范围外未证占用区间的设备、人员（``pf_unproven_machines`` / ``pf_unproven_operators``）。"""
        return {
            "pf_unproven_machines": [
                wire_codec.PfUnprovenMachineRow(idx) for idx in sorted(self.machines[key] for key in machines)
            ],
            "pf_unproven_operators": [
                wire_codec.PfUnprovenOperatorRow(idx) for idx in sorted(self.operators[key] for key in operators)
            ],
        }

    def run(
        self,
        facts: Any,
        checks: PreflightChecks,
        *,
        pf_chain: Sequence[PfChainRow],
        **fields: Any,
    ) -> PreflightResponse:
        """一次取齐本帧要的日历表（本帧按日历推算时）与停机表（有正时长自制占机段时，``facts.captured_tables``），连同
        有自制链路行时的资质四表与 ``fields`` 调内核。"""
        names = (
            *(CAPTURE_CALENDAR_TABLES if self.needs_work_calendar else ()),
            *(("MachineDowntimes",) if self.needs_downtimes else ()),
        )
        tables = facts.captured_tables(names)
        request = self.calendar_fields(EvalCalendar(tables.__getitem__, checks.catalogs))
        if self.needs_downtimes:
            request["downtimes"] = directory_downtimes(tables["MachineDowntimes"], self.machines)
        if any(not row.external for row in pf_chain):
            request.update(qualification_fields(checks, self, planned_qual=True))
        return default_kernel_session().preflight(
            PreflightRequest(mode=self.mode, pf_chain=pf_chain, **request, **fields)
        )
