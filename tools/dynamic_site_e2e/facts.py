"""What the probe changed on the field, carried from stage C to every later check."""

from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, NamedTuple


class FieldFact(NamedTuple):
    """One production report this probe submitted on a v1 task."""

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


class FieldChanges(NamedTuple):
    """The four reports, the continuation's finish estimate, the pause instant with the free stretch where the paused
    remainder resumes, and the urgent batch."""

    facts: List[FieldFact]
    finish_estimate: datetime
    pause_ref: str
    paused_at: datetime
    resume_at: datetime
    urgent: Dict[str, Any]

    def fact(self, kind: str) -> FieldFact:
        return next(fact for fact in self.facts if fact.kind == kind)

    @property
    def pause_release_at(self) -> datetime:
        """The earliest instant the paused remainder may resume: the pause or the end of its reported history."""
        return max(self.paused_at, self.fact("paused").actual_end)
