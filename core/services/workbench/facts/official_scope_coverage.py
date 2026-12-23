"""The official operation coverage the archived resource pressure compares, and the official operations a run's
scope leaves out with their reasons, which the preflight warns about and adoption refuses."""

from dataclasses import dataclass
from typing import AbstractSet, Dict, FrozenSet, Iterable, Mapping, Tuple

from core.models.enums import DeferredOperationReason


def official_scope_coverage(official_operations, candidate_operations):
    """Compare operation identities supplied in the caller's identity system: the archived resource pressure compares
    the official plan's operations with the ones a side arranges."""
    official, candidate = set(official_operations), set(candidate_operations)
    if official <= candidate:
        return {
            "covers_official_scope": True,
            "official_operation_count": len(official),
            "covered_official_operation_count": len(official),
            "missing_official_operations": [],
        }
    missing = sorted(official - candidate)
    return {
        "covers_official_scope": False,
        "official_operation_count": len(official),
        "covered_official_operation_count": len(official) - len(missing),
        "missing_official_operations": missing,
    }


#: Each deferral reason told to a planner: (why the operation is not scheduled now, what to do next).
_DEFERRAL_WORDING = (
    (DeferredOperationReason.MATERIAL_NOT_READY.value, "缺料", "补齐物料"),
    (DeferredOperationReason.MATERIAL_AFTER_WINDOW.value, "到料晚于排产日期范围", "调整排产日期范围"),
)


def deferral_wording(reasons: Iterable[str]) -> Tuple[str, str]:
    """(Why, what next) for some deferral reasons (``material_deferred_reasons`` values), each reason that occurs
    paired with its own step: one reason gives its cause and remedy (material not ready asks for the material, arrival
    after the run window for another run date range); both say some operations wait for each and give each kind of
    operation its remedy."""
    present = set(reasons)
    picked = [(cause, remedy) for code, cause, remedy in _DEFERRAL_WORDING if code in present]
    if len(picked) == 1:
        ((cause, remedy),) = picked
        return "因" + cause, remedy
    return (
        "、".join("有的因" + cause for cause, _ in picked),
        "、".join(f"为{cause}的工序{remedy}" for cause, remedy in picked),
    )


@dataclass(frozen=True)
class OfficialScopeGaps:
    """The last official plan's active operations a run's scope cannot schedule (``official_scope_gaps``):
    ``deferred`` maps each one the scope selects but leaves pending for material to its deferral reason,
    ``unselected`` holds each one whose batch the scope does not select. Adoption requires both empty."""

    deferred: Mapping[int, str]
    unselected: FrozenSet[int]

    @property
    def covered(self) -> bool:
        return not self.deferred and not self.unselected

    def wording(self) -> Tuple[str, str]:
        """(What happened, what to do next), naming both kinds when both occur and the deferred ones by their
        reasons (``deferral_wording``); each adoption check adds what its result can and cannot do."""
        happened, steps = [], []
        if self.deferred:
            cause, remedy = deferral_wording(self.deferred.values())
            happened.append(f"上一版正式计划已排的 {len(self.deferred)} 道工序本次{cause}暂未安排")
            steps.append(remedy)
        if self.unselected:
            happened.append(f"上一版正式计划已排的 {len(self.unselected)} 道工序所在的批次没有一起排产")
            steps.append("选全相关批次")
        return "；".join(happened), "，并".join(steps)


def deferred_official_reasons(
    active_official_op_ids: AbstractSet[int], deferred_reasons: Mapping[int, str]
) -> Dict[int, str]:
    """Each operation the last official plan arranged that the run defers for material, op id → deferral reason:
    ``active_official_op_ids`` is the last official plan's active chassis without its closed-out batches
    (``OfficialScopeResult.active_official_op_ids``) and ``deferred_reasons`` the caller's one
    ``material_deferred_reasons`` of the run's dispositions. The preflight, before any schedule exists, warns about
    them by batch; adoption reads them through ``official_scope_gaps``."""
    return {op_id: reason for op_id, reason in deferred_reasons.items() if op_id in active_official_op_ids}


def official_scope_gaps(
    active_official_op_ids: FrozenSet[int], selected_op_ids: AbstractSet[int], deferred_reasons: Mapping[int, str]
) -> OfficialScopeGaps:
    """The official operations an adoption misses: the deferred ones (``deferred_official_reasons``) and the ones
    outside ``selected_op_ids``, every operation of the run's selected batches.

    A run schedules only selected operations it does not defer, and an adoption check has already proven its schedule
    is exactly the selected operations without the deferred and the closed-out ones (none of which the active official
    scope holds), so these two kinds are every official operation the adoption misses."""
    return OfficialScopeGaps(
        deferred=deferred_official_reasons(active_official_op_ids, deferred_reasons),
        unselected=active_official_op_ids.difference(selected_op_ids),
    )
