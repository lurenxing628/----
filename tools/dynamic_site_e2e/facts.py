"""What the probe changed on the field, carried from stage C to every later check."""

from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, NamedTuple, Set, Tuple, Union


class ClosedFieldFact(NamedTuple):
    """One closed production report this probe submitted on a v1 task."""

    kind: str  # complete / continuation / paused / other_machine
    label: str
    task_ref: str
    operation_ref: str
    batch_id: str
    report_ref: str
    actual_start: datetime
    actual_end: datetime
    quantity: int
    effective_hours: Decimal
    machine_ref: str
    operator_ref: str


class OpenTailFieldFact(NamedTuple):
    """The open continuation-tail production report submitted on a v1 task."""

    kind: str  # continuation_open_tail
    label: str
    task_ref: str
    operation_ref: str
    batch_id: str
    report_ref: str
    actual_start: datetime
    machine_ref: str
    operator_ref: str
    actual_end: None = None
    quantity: None = None
    effective_hours: None = None


FieldFact = Union[ClosedFieldFact, OpenTailFieldFact]


class FieldChanges(NamedTuple):
    """The four closed reports plus one open continuation tail, the continuation's finish estimate,
    the pause instant with the free stretch where the paused remainder resumes, and the urgent batch."""

    closed_facts: Tuple[ClosedFieldFact, ...]
    open_tail_fact: OpenTailFieldFact
    finish_estimate: datetime
    pause_ref: str
    paused_at: datetime
    resume_at: datetime
    urgent: Dict[str, Any]

    @property
    def facts(self) -> Tuple[FieldFact, ...]:
        return (*self.closed_facts, self.open_tail_fact)

    def fact(self, kind: str) -> ClosedFieldFact:
        return next(fact for fact in self.closed_facts if fact.kind == kind)

    @property
    def reported_operation_refs(self) -> Set[str]:
        return {fact.operation_ref for fact in self.facts}

    @property
    def pause_release_at(self) -> datetime:
        """The earliest instant the paused remainder may resume: the pause or the end of its reported history."""
        return max(self.paused_at, self.fact("paused").actual_end)
