"""Carry the chosen material policy into trial moves and adoption.

Every function reads the run settings the trial's typed source recorded (``TrialSource.settings``): a candidate's
run input, or the material policy an official plan recorded when it was adopted.
"""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

from core.models.workbench_preflight import AdmittedRunInput, RunDates
from core.services.workbench.run.schedule_row_constraints import TrialRowFacts
from core.shared.stored_dates import stored_day


@dataclass(frozen=True)
class ParsedBatchReadyDate:
    """原试调批次齐套日的单次定型结果：供待料窗口、行级时间约束与采用输入共用。"""

    day_text: Optional[str]
    start_at: Optional[datetime]
    invalid: bool

    @property
    def admission_pair(self) -> Tuple[Optional[str], bool]:
        return self.day_text, self.invalid


def parse_batch_ready_date(raw: Any) -> ParsedBatchReadyDate:
    if raw is None:
        return ParsedBatchReadyDate(None, None, False)
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return ParsedBatchReadyDate(raw.isoformat(), datetime(raw.year, raw.month, raw.day), False)
    if type(raw) is str:
        day = stored_day(raw)
        if day is not None:
            return ParsedBatchReadyDate(raw, datetime(day.year, day.month, day.day), False)
    return ParsedBatchReadyDate(None, None, True)


def parse_trial_batch_ready_dates(rows: Sequence[Mapping[str, Any]]) -> Dict[str, ParsedBatchReadyDate]:
    """按原批次编号一次性解析试调各行的齐套日期，同批多工序共用一份定型结果。"""
    parsed: Dict[str, ParsedBatchReadyDate] = {}
    for row in rows:
        batch = row["original"]["batch"]
        batch_id = batch["batch_id"]
        if batch_id not in parsed:
            parsed[batch_id] = parse_batch_ready_date(batch["ready_date"])
    return parsed


def run_window(source):
    """The run dates that left stage work pending, as the source recorded them."""
    settings = source.settings
    # 来源记下的不重排时段随起止日一起带给正式计划；来源没设的不补，按交付设置推算。
    return {"start_date": settings["start_date"], "end_date": settings["end_date"],
            **({"hold_window": settings["hold_window"]} if "hold_window" in settings else {})}


def adoption_input(origin, *, current_bounds: Tuple[datetime, datetime]) -> AdmittedRunInput:
    """The one-run input a trial adoption is rechecked with, built here with its own run dates.

    采用的批次是参与本次试调的来源批次（``TrialOrigin.participating_batch_refs``），整批待料、没有试调行的批次也在内，
    采用后的正式计划照样记下它们的待料工序；建稿时已整批结案、撤出或删除的批次不参与，既不核对物料也不写进新计划。
    它们都出自来源那次已准入的排产输入，批次数不超过公开上限。``current_bounds`` 是各行准入后的最早开始与最晚结束
    （``build_trial_intervals``），起止日取它们所在的日子；每道工序按哪一天判待料与齐套由 ``trial_readiness_end``
    决定，不读这里的止日。评价日期在这里直接定型，规范输入里的日期文本由它格式化。采用沿用来源排产的不重排时段，
    所以三态取来源已定型的 ``hold_spec``，规范输入里不带 ``hold_window``。
    """
    source = origin.source
    first, last = current_bounds[0].date(), current_bounds[1].date()
    settings = {
        "batch_refs": sorted(origin.participating_batch_refs),
        "missing_resource_policy": "auto_assign",
        "completed_policy": "preserve_actuals",
        "ready_check": source.settings["ready_check"],
        "material_strategy": source.settings["material_strategy"],
        "start_date": first.isoformat(),
        "end_date": last.isoformat(),
    }
    return AdmittedRunInput(settings, RunDates(datetime.combine(first, datetime.min.time()), last), source.hold_spec)


def trial_readiness_end(source_end: str, trial_rows: Mapping[str, TrialRowFacts], operation_ref: str) -> str:
    """The end day a trial judges one operation's material and batch readiness by; the only place that decides it.

    An operation a trial row arranges is judged by the day that row's current side ends (``trial_rows``, the rows'
    settled facts by operation ref), so a row moved later to wait for its material or ready day stays arranged.
    Work no row arranges is judged by ``source_end``, the source run's own end day, exactly as that run judged it.
    The draft rows, their split scope and the adoption's classification all read this day; a row's own start is still
    checked against its release and ready day by its caller.
    """
    if operation_ref in trial_rows:
        return trial_rows[operation_ref].current.span[1].date().isoformat()
    return source_end
