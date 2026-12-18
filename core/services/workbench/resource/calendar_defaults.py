"""Editable factory defaults with the same guarded command and receipt contract."""

from dataclasses import dataclass
from typing import Any, Dict, Optional

from core.errors import ValidationError
from core.infrastructure.transaction import in_transaction_context
from core.models.calendar_periods import (
    BUILTIN_DEFAULT_PERIOD_FACTS,
    PeriodFacts,
    admit_periods,
    decode_period_facts,
)
from core.models.workbench_command import WorkbenchCommandOutcome
from data.repositories.calendar_defaults_repo import CalendarDefaultsRepository


@dataclass(frozen=True)
class AdmittedCalendarDefaults:
    facts: PeriodFacts
    command_input: Dict[str, Any]


@dataclass(frozen=True)
class CalendarDefaultsSnapshot:
    row: Optional[Dict[str, Any]]
    facts: PeriodFacts

    @property
    def write_binding(self) -> Dict[str, Any]:
        return {"row": self.row}


class WorkbenchCalendarDefaultsService:
    def __init__(self, conn):
        self.conn, self.repo = conn, CalendarDefaultsRepository(conn)

    @staticmethod
    def normalize(payload) -> AdmittedCalendarDefaults:
        if type(payload) is not dict or set(payload) != {"periods"}:
            raise ValidationError("请逐段填写默认工作时间。", field="periods")
        facts = admit_periods(payload["periods"])
        if not facts.periods:
            raise ValidationError("默认工作时间至少需要一个工作时段。", field="periods")
        return AdmittedCalendarDefaults(facts=facts, command_input={"periods": facts.period_dicts()})

    def snapshot(self) -> CalendarDefaultsSnapshot:
        """库里没有这一行时用内置默认时段；已存的默认时段由唯一写入口 ``normalize`` 保证至少一段。"""
        row = self.repo.get()
        if row is None:
            return CalendarDefaultsSnapshot(row=None, facts=BUILTIN_DEFAULT_PERIOD_FACTS)
        return CalendarDefaultsSnapshot(row=row, facts=decode_period_facts(row["periods_json"]))

    def apply_checked(self, admitted: AdmittedCalendarDefaults, current: CalendarDefaultsSnapshot):
        if not self.conn.in_transaction or not in_transaction_context(self.conn):
            raise RuntimeError("Default calendar writes require a workbench command transaction.")
        if admitted.facts.periods == current.facts.periods:
            return WorkbenchCommandOutcome("unchanged", {"subject": "calendar-defaults"})
        self.repo.set_periods(admitted.facts.periods_json)
        return WorkbenchCommandOutcome("committed", {"subject": "calendar-defaults"})
