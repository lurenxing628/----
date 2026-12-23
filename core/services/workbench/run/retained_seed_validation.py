"""保留安排（钉死批次、不重排时段、A 卡底盘保留）的一处逐行约束复核：内核按同一优先链判定（``model.HeldProblem``），
两条命令都交出保留原安排问题行，文案在这里按判定码复原。

两条命令共有的判定码由纯复原函数 ``held_problem`` 写成原文案：排产检查把种子编进它唯一的一帧（``PreflightModeEvaluate``），
种子编码与预检专属判定码（合并外协周期不一致、按输入状态被跳过）由 ``RetainedSeedCheck`` 承担；求解的 A 卡底盘候选 S0
问题由 ``solve_selection`` 直接交给 ``held_problem``。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Iterable, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple, Union

from core.infrastructure import wire_codec
from core.infrastructure.wire_codec import HeldIssueRow, PfCycleRow, PfSeedRow
from core.models.batch import RUSH_BATCH_PRIORITIES
from core.models.duration import DAY_US
from core.models.enums import SourceType
from core.models.workbench_preflight import issue, window_label
from core.services.workbench.facts.calendar_days import epoch_day
from core.services.workbench.facts.preflight_frame import PreflightFrame
from core.shared.local_datetime import datetime_to_us, us_to_datetime

from .baseline_retention_seeds import BASELINE_FILL_SEED_SOURCE, BATCH_PINNED_SEED_SOURCE, FREEZE_WINDOW_SEED_SOURCE
from .solve_outcome_types import SolveSeedIssue

KEEP_MESSAGE = "排产会原样保留这个安排，排出的方案都不能采用。"
SOFT_KEEP_MESSAGE = "A 方案无法沿用这个原安排，其他方案可重新排这道工序。"
SHORTEN_HOLD_HINT = "到排产检查把不重排时段改短或不设"

# 自制原安排设备人员的资格问题逐项说清楚（按内核判定码升序，即 ``PreflightChecks.resources`` 报的先后）。
_RESOURCE_REASONS = (
    (wire_codec.VIOLATION_MACHINE_MISSING, "设备已停用或不再做这个工种"),
    (wire_codec.VIOLATION_OPERATOR_MISSING, "人员已停用或不在岗"),
    (wire_codec.VIOLATION_OPERATOR_SKILL_MISSING, "人员没有这个工种的资格"),
    (wire_codec.VIOLATION_MACHINE_AUTHORIZATION_MISSING, "人员没有这台设备的操作授权"),
)

_SEED_SOURCES = {
    BATCH_PINNED_SEED_SOURCE: wire_codec.PF_SEED_BATCH_PINNED,
    FREEZE_WINDOW_SEED_SOURCE: wire_codec.PF_SEED_FREEZE_WINDOW,
}


def format_held_time(value):
    return value.isoformat(sep=" ")


class HeldSeedLabel:
    """一条保留安排在提示里的说法和出路（钉死批次 / 不重排时段 / 底盘保留共用）。"""

    def __init__(self, seed, window):
        self.seed = seed
        span = f"{format_held_time(seed['start_time'])} 至 {format_held_time(seed['end_time'])}"
        seed_source = seed["seed_source"]
        if seed_source == BATCH_PINNED_SEED_SOURCE:
            self.text = f"这道工序在正式计划里排在 {span}，因所在批次已钉死保持原安排"
            self.release_hint = "先解除该批次钉死"
        elif seed_source == BASELINE_FILL_SEED_SOURCE:
            self.text = f"这道工序在正式计划里排在 {span}，因沿用原计划保持原安排"
            self.release_hint = "改选其他方案"
        else:
            self.text = f"这道工序在正式计划里排在 {span}，因不重排时段（{window_label(window)}）保持原安排"
            self.release_hint = SHORTEN_HOLD_HINT
        self.is_soft = seed_source == BASELINE_FILL_SEED_SOURCE
        self.keep_message = SOFT_KEEP_MESSAGE if self.is_soft else KEEP_MESSAGE
        self.downtime_message = (
            SOFT_KEEP_MESSAGE if self.is_soft else "保留的安排排产时原样保留、不会避开停机，排出的方案都不能采用。"
        )

    def action(self, fix):
        return f"请{fix}，或{self.release_hint}。"

    def calendar_unproven(self):
        """按现在的日历算不出这条自制保留安排的完工时间（班次里找不到可排时间或超出工时范围）。"""
        return issue(
            "locked_calendar_unproven",
            f"{self.text}，但按现在的工作日历、个人日历和班次算不出这道工序的完工时间。"
            + self.keep_message
            + self.action("核对相关的工作日历、个人日历或班次"),
        )


def cycle_rows(cycles: Mapping[int, Tuple[datetime, datetime]], op_index: Mapping[int, int]) -> List[PfCycleRow]:
    """所选工序的合并外协推导周期 ``cycles``（成员都在本帧工序表上），按工序表下标升序。"""
    return sorted(
        PfCycleRow(op_index[op_id], datetime_to_us(start), datetime_to_us(end))
        for op_id, (start, end) in cycles.items()
    )


class SeedCheckFacts(NamedTuple):
    """一条待复核种子所在工序按现在资料已算好的事实：工序资料的具体缺口原文（``PreflightChecks.fields``，不含批次齐套
    日期格式；没有缺口为空），本序齐套或到料有没有阻断与物料到齐日（``PreflightChecks.operation_readiness``），核齐套时
    批次的有效齐套日。排产检查在分类保留种子所在工序时当场采集。"""

    field_messages: Tuple[str, ...]
    material_blocked: bool
    material_day: Optional[str]
    ready_day: Optional[str]


#: 合并外协派生成员的种子事实：内核对它们只核与实际周期一致（``model.HeldProblem``），不读工序资料、齐套、工时与日历。
_CYCLE_MEMBER_FACTS = SeedCheckFacts(field_messages=(), material_blocked=False, material_day=None, ready_day=None)


class _Seed(NamedTuple):
    seed: Mapping[str, Any]
    op: Mapping[str, Any]
    batch: Mapping[str, Any]
    #: 合并外协派生成员所在组的实际周期 (开始, 结束)；其余种子为 None。
    cycle: Optional[Tuple[datetime, datetime]]
    facts: SeedCheckFacts
    work_us: int


class RetainedSeedCheck:
    """一组保留种子逐行复核的 Python 一半：按工序现在的资料定下每条种子的线上事实（``rows``），再把内核的判定复原成
    原文案（``issues``）。``ops_by_id`` / ``batches_by_id`` 是原始 ``BatchOperations`` / ``Batches`` 行；``cycles`` 是
    合并外协组未报工派生成员的实际周期，``seed_facts_by_op`` 是其余每条种子所在工序的 ``SeedCheckFacts``。"""

    def __init__(
        self,
        checks,
        seeds,
        *,
        ops_by_id,
        batches_by_id,
        seed_facts_by_op: Mapping[int, SeedCheckFacts],
        cycles: Mapping[int, Tuple[datetime, datetime]],
        hold_window,
        start: datetime,
    ):
        self.seeds = seeds
        self.start = start
        self._checks = checks
        self._hold_window = hold_window
        self._items = [
            self._seed(checks, seed, ops_by_id, batches_by_id, seed_facts_by_op, cycles.get(seed["op_id"]))
            for seed in seeds
        ]

    @staticmethod
    def _seed(checks, seed, ops_by_id, batches_by_id, seed_facts_by_op, cycle) -> _Seed:
        op = ops_by_id[seed["op_id"]]
        batch = batches_by_id[op["batch_id"]]
        if cycle is not None:
            return _Seed(seed, op, batch, cycle, _CYCLE_MEMBER_FACTS, work_us=0)
        facts = seed_facts_by_op[seed["op_id"]]
        # 外协原安排内核只核到齐套，不读工时；自制原安排所在批次在正式计划里、工序资料改不动，资料不会有缺口。
        work_us = 0 if seed["source"] != SourceType.INTERNAL.value else checks.internal_work_us(op, batch["quantity"])
        return _Seed(seed, op, batch, None, facts, work_us=work_us)

    @property
    def machines(self) -> Set[str]:
        return {seed["machine_id"] for seed in self.seeds if seed["machine_id"] is not None}

    @property
    def operators(self) -> Set[str]:
        return {seed["operator_id"] for seed in self.seeds if seed["operator_id"] is not None}

    def rows(self, frame: PreflightFrame, op_index: Mapping[int, int], *, window_start_us: int) -> List[PfSeedRow]:
        """``pf_seeds``：自制原安排要从开工时刻按日历推算，其中正时长占机的要核停机；合并外协派生成员只核周期。

        内核的种子优先链（``model.HeldProblem``）先核起日前未报工（``window_start_us`` 是本帧排产起点）、
        资料缺口、物料与齐套，再核停机与日历；宿主已知命中其中一条的自制种子必被拒在停机与日历之前，不为它打开日历视界与
        停机表（自制种子不会有资料缺口，见 ``_seed``）。日期文本与同帧链路行共用一次解析（``PreflightChecks.iso_date``）。"""

        def day(value: Optional[str]) -> int:
            return 0 if value is None else epoch_day(self._checks.iso_date(value))

        rows = []
        for item in self._items:
            seed, facts = item.seed, item.facts
            start_us, end_us = datetime_to_us(seed["start_time"]), datetime_to_us(seed["end_time"])
            external = seed["source"] != SourceType.INTERNAL.value
            material_day, ready_day = day(facts.material_day), day(facts.ready_day)
            # 合并外协派生成员都是外协工序；自制原安排都带设备人员（正式发布与协议准入保证）。
            if not external and not (
                (seed["seed_source"] != FREEZE_WINDOW_SEED_SOURCE and start_us < window_start_us)
                or facts.material_blocked
                or (facts.material_day is not None and start_us < material_day * DAY_US)
                or (facts.ready_day is not None and start_us < ready_day * DAY_US)
            ):
                frame.forward_from(start_us)
                if start_us < end_us:
                    frame.hold_machine()
            rows.append(
                PfSeedRow(
                    op_index[seed["op_id"]],
                    _SEED_SOURCES[seed["seed_source"]],
                    start_us,
                    end_us,
                    external,
                    *frame.work_type_ref(item.op["op_type_id"]),
                    *frame.machine_ref(seed["machine_id"]),
                    *frame.operator_ref(seed["operator_id"]),
                    bool(facts.field_messages),
                    facts.material_blocked,
                    facts.material_day is not None,
                    material_day,
                    facts.ready_day is not None,
                    ready_day,
                    item.batch["priority"] in RUSH_BATCH_PRIORITIES,
                    item.work_us,
                )
            )
        return rows

    def issues(self, rows: Iterable[HeldIssueRow], *, ops: Sequence[Mapping[str, Any]], facts) -> List[Dict[str, Any]]:
        """内核的保留原安排问题行按原文案复原成公开问题（``facts.public_issue``，落在种子所在工序上）：``row.held_idx`` 是
        ``seeds`` 的下标，``row.related_op_idx`` 是 ``ops`` 的下标。预检专属的合并外协周期不一致与按输入状态被跳过在这里
        复原，其余判定码交 ``held_problem``。"""
        problems = []
        for row in rows:
            item = self._items[row.held_idx]
            problems.append(facts.public_issue(self._problem(item, row, ops), item.op))
        return problems

    def _problem(self, item: _Seed, row: HeldIssueRow, ops: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
        held, code = HeldSeedLabel(item.seed, self._hold_window), row.code
        if code == wire_codec.PF_SEED_CYCLE_CONFLICT:
            return _cycle_problem(held, item.cycle)
        if code == wire_codec.PF_SEED_OPERATION_EXCLUDED:
            return issue(
                "locked_operation_excluded",
                f"{held.text}，但这道工序按当前齐套、资源或前道条件本次被跳过，无法保留原安排。"
                + KEEP_MESSAGE
                + held.action("核对该批次齐套、资源设置和前道状态"),
            )
        facts = item.facts
        return held_problem(
            held,
            row,
            start=self.start,
            pred=ops[row.related_op_idx] if code == wire_codec.PF_SEED_PREDECESSOR_FINISH else None,
            material_day=facts.material_day,
            ready_day=facts.ready_day,
            field_messages=facts.field_messages,
        )


def held_problem(
    held: HeldSeedLabel,
    row: Union[HeldIssueRow, SolveSeedIssue],
    *,
    start: datetime,
    pred: Optional[Mapping[str, Any]],
    material_day: Optional[str],
    ready_day: Optional[str],
    field_messages: Tuple[str, ...],
) -> Dict[str, Any]:
    """一条保留原安排的种子判定（``CMD_PREFLIGHT`` 的保留种子与 ``CMD_SOLVE`` 的 A 卡底盘候选 S0 共有的判定码）复原成
    原文案。``start`` 是本次排产起点；``pred`` 是前道完工冲突的前道原始工序行，其余判定码为 None；``material_day`` 是本序
    物料到齐日，``ready_day`` 是核齐套时批次的有效齐套日；``field_messages`` 是工序现在资料的具体缺口原文。"""
    code = row.code
    if code == wire_codec.PF_SEED_BEFORE_RUN_START:
        return issue(
            "locked_before_run_start",
            f"{held.text}，但这道工序尚未报工且原开工早于本次排产起日（{format_held_time(start)}）。"
            + held.keep_message
            + held.action("到现场记录补齐报工，或把排产开始日期调早"),
        )
    if code == wire_codec.PF_SEED_PREDECESSOR_FINISH:
        assert pred is not None
        return _predecessor_problem(held, pred, us_to_datetime(row.at_us), pred_basis=row.pred_basis)
    if code == wire_codec.PF_SEED_RESOURCE_INVALID:
        return _resource_problem(held, row.gaps, field_messages=field_messages)
    if code == wire_codec.PF_SEED_BEFORE_READY_DATE:
        return issue(
            "locked_before_ready_date",
            f"{held.text}，但这批的齐套日期是 {ready_day}，比原安排晚。"
            + held.keep_message
            + held.action("到批次管理核对齐套日期"),
        )
    if code == wire_codec.PF_SEED_MATERIAL_LATE:
        late = f"本序物料要到 {material_day} 才到齐" if material_day else "本序物料还没到齐"
        return issue(
            "locked_material_late",
            f"{held.text}，但{late}。" + held.keep_message + held.action("到批次管理核对物料到料"),
        )
    return _timing_problem(held, row)


def _resource_problem(held: HeldSeedLabel, gaps: int, *, field_messages: Tuple[str, ...]):
    """原安排按工序现在的资料不成立。外协原安排（只有排产检查的保留种子会是外协）不占本厂设备人员，只因工序资料缺口
    （``field_messages``，每条都是自带处置指引、以句号结尾的整句，如供应商停用、供应商没登记该工种、冻结周期记录失效）
    不成立；自制原安排所在批次在正式计划里、工序资料不会有缺口，只因所用设备人员的资格问题（``gaps``）不成立。"""
    seed = held.seed
    if seed["source"] != SourceType.INTERNAL.value:
        return issue(
            "locked_resource_invalid",
            f"{held.text}，但{''.join(field_messages)}"
            + held.keep_message
            + f"若暂不调整资料，可{held.release_hint}。",
        )
    reasons = [reason for code, reason in _RESOURCE_REASONS if gaps & (1 << code)]
    return issue(
        "locked_resource_invalid",
        f"{held.text}，用的是设备 {seed['machine_id']}、人员 {seed['operator_id']}，但{'、'.join(reasons)}。"
        + held.keep_message
        + held.action("到资料总览核对设备、人员和工种"),
    )


def _predecessor_problem(held: HeldSeedLabel, pred, finish: datetime, *, pred_basis: int):
    """前道完工下界晚于保留安排开工：按内核交出的前道完工依据（``PfFinishBasis``）说清前道为什么至 ``finish`` 才完工。"""
    tail = f"。{SOFT_KEEP_MESSAGE}" if held.is_soft else "，排产会被拦下。"
    pred_seq, pred_name = pred["seq"], pred["op_type_name"]
    if pred_basis == wire_codec.PF_FINISH_CONTINUATION:
        return issue(
            "locked_predecessor_finish_conflict",
            f"{held.text}，但同批前道第 {pred_seq} 道（{pred_name}）正在加工，"
            f"预计 {format_held_time(finish)} 才完工，晚于这个安排的开工{tail}"
            + held.action("到现场记录核对前道的预计完工时间"),
        )
    if pred_basis == wire_codec.PF_FINISH_MERGED_EXTERNAL:
        return issue(
            "locked_predecessor_finish_conflict",
            f"{held.text}，但同批前道第 {pred_seq} 道（{pred_name}）所在合并外协组已按同组报工确认实际周期，"
            f"至 {format_held_time(finish)} 才完工，晚于这个安排的开工{tail}"
            + held.action("到现场记录核对同组外协报工时间"),
        )
    assert pred_basis == wire_codec.PF_FINISH_COMPLETED, pred_basis
    return issue(
        "locked_predecessor_finish_conflict",
        f"{held.text}，但同批前道第 {pred_seq} 道（{pred_name}）实际 {format_held_time(finish)} 才完工，"
        f"晚于这个安排的开工{tail}" + held.action("到现场记录核对前道的实际完工时间"),
    )


def _timing_problem(held: HeldSeedLabel, row: Union[HeldIssueRow, SolveSeedIssue]):
    """自制原安排按停机、零工时点与日历重算的判定。"""
    seed, code = held.seed, row.code
    if code == wire_codec.PF_SEED_DOWNTIME_CONFLICT:
        # 保留的原安排排产时原样保留、不会避开停机：计划占设备的正时长安排压上停机，硬保留阻断整轮、软底盘令 A 不可行。
        return issue(
            "locked_downtime_conflict",
            f"{held.text}（设备 {seed['machine_id']}），但这台设备在 {format_held_time(us_to_datetime(row.at_us))} 至 "
            f"{format_held_time(us_to_datetime(row.until_us))} 有停机。"
            + held.downtime_message
            + held.action("到工作日历核对这条停机"),
        )
    if code == wire_codec.PF_SEED_POINT_CONFLICT:
        # 零工时安排与采用同口径：按现在的班次和效率，这个时刻本身要成立。
        return issue(
            "locked_point_conflict",
            f"{held.text}，原安排是开工即完工的零工时安排，但按现在的工作日历，这一刻不能开工，最早要到 "
            f"{format_held_time(us_to_datetime(row.at_us))}。"
            + held.keep_message
            + held.action("到工作日历或个人日历核对这一天的班次与可工作时段"),
        )
    if code == wire_codec.PF_SEED_CALENDAR_UNPROVEN:
        return held.calendar_unproven()
    assert code == wire_codec.PF_SEED_CALENDAR_CONFLICT, code
    return issue(
        "locked_calendar_conflict",
        f"{held.text}（设备 {seed['machine_id']}、人员 {seed['operator_id']}），但按现在的工作日历、个人日历和效率重算，"
        "这道工序的开工、完工时间和这段安排对不上（例如其间改了班表、改成了休息或请假，或效率改过）。"
        + held.keep_message
        + held.action("到工作日历或这个人的个人日历核对这几天"),
    )


def _cycle_problem(held: HeldSeedLabel, cycle):
    """合并外协组已有实际周期 ``cycle``（开始, 结束）时，同组未报工成员的保留安排必须与它一致，否则排产会拒绝整次计算。
    只有排产检查的钉死批次与不重排时段种子会落在派生周期里（底盘保留的可释放工序上游已剔除派生周期成员）。"""
    start, end = cycle
    return issue(
        "external_cycle_locked_conflict",
        f"合并外协组已按报工确认实际周期 {format_held_time(start)} 至 {format_held_time(end)}，但同组"
        + held.text
        + "，排产会原样保留它，和实际周期对不上，排产会被拦下。"
        + f"请到现场记录核对同组报工的实际时间；报工无误时，请{held.release_hint}。",
    )
