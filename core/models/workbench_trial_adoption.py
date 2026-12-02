"""Saved scenario adoption has its own identity, never a candidate alias."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Dict, Mapping, Optional, Sequence

from core.models.workbench_command import WorkbenchCommandRejected

if TYPE_CHECKING:
    from core.services.workbench.facts.trial_scenario_archive import SavedTrialScenario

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
            field=item.get("field"),
        )

    def public(self) -> Dict[str, Any]:
        # A draft warning can prohibit formal adoption. Describe that decision as a blocker without changing the
        # saved draft's warning severity.
        result: Dict[str, Any] = {"code": self.code, "message": self.message, "severity": "blocker"}
        for key, value in (("batch_id", self.batch_id), ("task_ref", self.task_ref),
                           ("related_task_ref", self.related_task_ref), ("field", self.field)):
            if value is not None:
                result[key] = value
        return result


_LOCATING_KEYS = frozenset(("batch_id", "task_ref", "related_task_ref"))


class TrialAdoptionBlocked(WorkbenchCommandRejected):
    """``conflicts`` are every reason shown; none means the rejection's own code and message is the one reason.
    The 409 ``conflicts`` are the reasons that name a batch or task."""

    def __init__(self, code: str, message: str, conflicts: Sequence[AdoptionConflict] = ()):
        self.issues = [item.public() for item in conflicts or (AdoptionConflict(code, message),)]
        super().__init__(code, message, 409, conflicts=[row for row in self.issues if _LOCATING_KEYS & row.keys()])


@dataclass(frozen=True)
class TrialAdoptionEvidence:
    """One saved scenario checked for adoption in the adoption's write transaction.

    ``scenario`` is the archive that check read and verified; the adoption's history entry digests it as it is,
    without reading the archive again. Its ref, draft and task count are read from it.
    """

    scenario: "SavedTrialScenario"
    baseline: Dict[str, Any]
    snapshot: Dict[str, Any]
    prepared: Any
    outcome: Any
    # The source run's recorded start/end dates (and hold window when set); the new plan repeats them.
    run_window: Dict[str, Any]
    provenance: Dict[str, Any]
    task_snapshots: Dict[int, Dict[str, Any]]

    @property
    def scenario_ref(self) -> str:
        return self.scenario.saved["scenario_ref"]

    @property
    def draft_ref(self) -> str:
        return self.scenario.head["draft_ref"]

    @property
    def scenario_task_count(self) -> int:
        return len(self.scenario.rows)
