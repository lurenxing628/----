"""Public execution ledger DTOs. No database keys or internal revision numbers."""

from dataclasses import dataclass, field, fields
from operator import attrgetter
from typing import Any, Dict, FrozenSet, List, Optional

from core.models.hours import Hours

_IMMUTABLE_SCALARS = frozenset((str, int, float, bool, bytes, type(None)))
# The DTO classes below, mapped to (field names, one C-level reader for all of them). ``to_dict`` is the one
# stored form of an execution snapshot: written at run admission and rebuilt for the adoption comparison.
# The DTOs hold net execution facts only; a detail response adds report histories, voided reports and write
# contexts to its own copy of this form.
_DTO_FIELDS: Dict[type, Any] = {}


def _snapshot_value(value: Any) -> Any:
    # Python 3.8 asdict calls deepcopy for every immutable scalar. A ledger read
    # serializes thousands of projections several times for its existing size
    # guards and response; these scalars need no copying. Mutable children still
    # receive independent snapshots.
    # Plain dicts, plain lists and the DTOs here are built in one pass that takes
    # scalar children as they are; unsupported value types are rejected.
    kind = type(value)
    if kind in _IMMUTABLE_SCALARS:
        return value
    if kind is dict:
        return {
            key if type(key) in _IMMUTABLE_SCALARS else _snapshot_value(key): item
            if type(item) in _IMMUTABLE_SCALARS
            else _snapshot_value(item)
            for key, item in value.items()
        }
    if kind is list:
        return [item if type(item) in _IMMUTABLE_SCALARS else _snapshot_value(item) for item in value]
    dto = _DTO_FIELDS.get(kind)
    if dto is not None:
        names, read = dto
        return {
            name: item if type(item) in _IMMUTABLE_SCALARS else _snapshot_value(item)
            for name, item in zip(names, read(value))
        }
    raise TypeError(f"Unsupported execution DTO value: {kind!r}")


@dataclass(frozen=True)
class ProductionReport:
    report_ref: str
    report_no: str
    operation_ref: str
    recorded_against_task_ref: str
    recorded_against_plan_ref: str
    source: str
    actual_start: Optional[str]
    actual_end: Optional[str]
    completed_quantity: Optional[int]
    effective_processing_hours: Optional[Hours]
    actual_machine_ref: Optional[str]
    actual_operator_ref: Optional[str]
    remark: str
    recorded_at: str
    revision_ref: str
    # A one-off cover: the operator's declared skills include the work type, but they hold no authorization for the machine.
    temporary_cover: bool
    local_operator: str = ""
    declared_operator: str = ""
    revision_count: int = 1

    def to_dict(self) -> Dict[str, Any]:
        return _snapshot_value(self)


@dataclass(frozen=True)
class OperationOpenPause:
    pause_ref: str
    paused_at: str
    reason: str

    def to_dict(self) -> Dict[str, Any]:
        return _snapshot_value(self)


@dataclass(frozen=True)
class ExecutionProjection:
    operation_ref: str
    current_task_ref: Optional[str]
    comparison_task_ref: Optional[str]
    plan_identity: Optional[Dict[str, Any]]
    target_quantity: Optional[int]
    target_basis: str
    known_completed_quantity: int
    quantity_complete: bool
    unknown_record_count: int
    records_complete: bool
    first_actual_start: Optional[str]
    confirmed_finish: Optional[str]
    execution_state: str
    completion_basis: Optional[str]
    data_quality: str
    open_pause: Optional[OperationOpenPause]
    finish_estimate: Optional[str]
    has_effective_pause: bool
    reports: List[ProductionReport] = field(default_factory=list)
    remaining_quantity: Optional[int] = None
    data_gaps: List[Dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_cache", {})

    def to_dict(self) -> Dict[str, Any]:
        return _snapshot_value(self)


def _dto_fields(dto: type) -> Any:
    names = tuple(item.name for item in fields(dto))
    return names, attrgetter(*names)


_DTO_FIELDS.update({dto: _dto_fields(dto) for dto in (ProductionReport, OperationOpenPause, ExecutionProjection)})
# The exact key set of each stored snapshot dictionary, from the same field table ``to_dict`` writes.
SNAPSHOT_KEYS: Dict[type, FrozenSet[str]] = {dto: frozenset(names) for dto, (names, _) in _DTO_FIELDS.items()}
