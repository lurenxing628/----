"""Saved scenario adoption has its own identity, never a candidate alias."""

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Dict, Mapping, Optional, Sequence

from core.models.schedule_arrangement import ValidatedSchedulePayload
from core.models.workbench_command import WorkbenchCommandRejected

if TYPE_CHECKING:
    from core.services.workbench.facts.trial_scenario_archive import SavedTrialScenario
    from core.services.workbench.plan.official_persistence import AdoptionLabels
    from core.services.workbench.trial.arrangements import TrialLabels

ADOPT_ACTION = "trial.scenario.adopt"


@dataclass(frozen=True)
class AdoptionConflict:
    """One public reason a saved scenario cannot be adopted.

    It carries only the fields an adoption reason may show: an internal operation id never reaches it.
    """

    code: str
    message: str
    batch_id: Optional[str] = None
    task_ref: Optional[str] = None
    related_task_ref: Optional[str] = None
    operation_ref: Optional[str] = None
    field: Optional[str] = None

    @classmethod
    def of_issue(cls, item: Mapping[str, Any]) -> "AdoptionConflict":
        """A trial validation issue (``workbench_trial.issue``): its locating keys are present only when set."""
        return cls(
            item["code"],
            item["message"],
            batch_id=item.get("batch_id"),
            task_ref=item.get("task_ref"),
            related_task_ref=item.get("related_task_ref"),
            operation_ref=item.get("operation_ref"),
            field=item.get("field"),
        )

    def public(self) -> Dict[str, Any]:
        # Adoption blocks only on blocker issues; warnings are delivered separately on preview.
        result: Dict[str, Any] = {"code": self.code, "message": self.message, "severity": "blocker"}
        for key, value in (
            ("batch_id", self.batch_id),
            ("task_ref", self.task_ref),
            ("related_task_ref", self.related_task_ref),
            ("operation_ref", self.operation_ref),
            ("field", self.field),
        ):
            if value is not None:
                result[key] = value
        return result


_LOCATING_KEYS = frozenset(("batch_id", "task_ref", "related_task_ref", "operation_ref"))


class TrialAdoptionBlocked(WorkbenchCommandRejected):
    """``conflicts`` are every reason shown; none means the rejection's own code and message is the one reason.
    The 409 ``conflicts`` are the reasons that name a batch or task."""

    def __init__(self, code: str, message: str, conflicts: Sequence[AdoptionConflict] = ()):
        self.issues = [item.public() for item in conflicts or (AdoptionConflict(code, message),)]
        super().__init__(code, message, 409, conflicts=[row for row in self.issues if _LOCATING_KEYS & row.keys()])


@dataclass(frozen=True)
class TrialAdoptionEvidence:
    """One saved scenario checked for adoption, read in one short read transaction and checked with no transaction
    open, before the adoption takes its write lock.

    ``scenario`` is the archive that check read and verified; the adoption's history entry digests it as it is,
    without reading the archive again. Its ref and draft are read from it.
    """

    scenario: "SavedTrialScenario"
    baseline: Dict[str, Any]
    snapshot: Dict[str, Any]
    prepared: Any
    payload: ValidatedSchedulePayload
    # The source run's recorded start/end dates (and hold window when set); the new plan repeats them.
    run_window: Dict[str, Any]
    provenance: Dict[str, Any]
    task_snapshots: Dict[int, Dict[str, Any]]
    # The adoption's material-deferred operations, op id to reason, computed once from ``prepared``.
    deferred_reasons: Dict[int, str]
    # Operation names and batch heads for ``official_persistence.prepare_official_plan``.
    adoption_labels: "AdoptionLabels"
    # The scenario's segment-owned names: its frozen actual segments take the draft admission's (``new_slot=False``).
    labels: "TrialLabels"
    # The moment the check read its facts: the adoption's moment.
    evaluated_at: datetime

    @property
    def scenario_ref(self) -> str:
        return self.scenario.saved["scenario_ref"]

    @property
    def draft_ref(self) -> str:
        return self.scenario.head["draft_ref"]
