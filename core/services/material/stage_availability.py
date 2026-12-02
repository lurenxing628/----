"""Read-only release dates shared by preview and candidate input admission."""

import hashlib
import sys
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, cast

from core.models.workbench_command import WorkbenchCommandRejected
from core.shared.stored_dates import accumulate_arrival_day, stored_day
from core.shared.strict_json import canonical_json


def covers_quantity(available, required):
    """Compare REAL-backed amounts, allowing only binary64 representation noise.

    Positive arrival sums and proportional splits can differ by a final bit on
    their separate SQLite/JSON round trips. Never round stored stock or treat a
    missing whole unit as available; two epsilons cover these round trips.
    """
    if available >= required:
        return True
    if available == available.to_integral_value() and required == required.to_integral_value():
        return False
    return required - available <= max(abs(available), abs(required)) * Decimal(str(sys.float_info.epsilon)) * 2


def _requirement_state(available, required, problems, *, ready, status):
    """One requirement's admitted quantities, defects, readiness flag and public status."""
    return {
        "available": available,
        "required": required,
        "problems": problems,
        "ready": ready,
        "status": status,
    }


def arrival_day(value):
    if stored_day(value) is None:
        raise WorkbenchCommandRejected("material_unknown", "到料日期无效，请先核对物料需求。")
    return value


@dataclass(frozen=True)
class StageTargetProblem:
    """分阶段用料目标工序的归属异常结论：排产检查、批次关联、物料保存、批量复制与详情投影共用同一事实源。"""

    code: str
    label: str
    message: str

    def issue(self, *, field: Optional[str] = None) -> Dict[str, str]:
        result = {"code": self.code, "message": self.message}
        if field is not None:
            result["field"] = field
        return result


_STAGE_TARGET_PROBLEMS = {
    "foreign": StageTargetProblem(
        code="material_stage_invalid",
        label="使用工序归属异常",
        message="使用工序不属于当前批次，请重新选择本批工序或改为开工前用料。",
    ),
    "piece": StageTargetProblem(
        code="material_stage_invalid",
        label="使用工序为单件分支",
        message="分阶段用料请选择整批工序，单件分支须先合并核对。",
    ),
}


def classify_stage_target(
    batch_id: str, target_operation: Optional[Mapping[str, Any]]
) -> Tuple[bool, Optional[StageTargetProblem]]:
    """唯一共享的分阶段用料目标工序归属判定：返回 ``(是否属于本批, 归属异常结论)``。"""
    if target_operation is None or target_operation["batch_id"] != batch_id:
        return False, _STAGE_TARGET_PROBLEMS["foreign"]
    if target_operation["piece_id"] is not None:
        return True, _STAGE_TARGET_PROBLEMS["piece"]
    return True, None


def stage_target_problem(batch_id: str, target_operation: Optional[Mapping[str, Any]]) -> Optional[StageTargetProblem]:
    """唯一共享的分阶段用料目标工序归属判定：目标必须存在、属于本批且为整批工序（piece_id 为空）。"""
    return classify_stage_target(batch_id, target_operation)[1]


_MATERIAL_REVIEW_MESSAGE = "批次数量或用料口径尚未核对，请在物料需求中核对并保存后再排产或拆批。"


def row_review_required(row: Mapping[str, Any]) -> bool:
    """一条需求行是否处于改量待复核态 ``(NULL, 1)``。"""
    return row["quantity_review_required"] == 1


def row_reviewed(row: Mapping[str, Any]) -> bool:
    """一条需求行是否已完成数量核对 ``(N, 0)``（DDL 约束保证与 ``quantity_review_required=1`` 互斥）。"""
    return row["reviewed_batch_quantity"] is not None


def _update_arrival_revision(hasher: Any, arr_id: int, arrival_date: Any, quantity: Any) -> None:
    hasher.update(canonical_json([arr_id, arrival_date, quantity]).encode("utf-8"))
    hasher.update(b"\n")


def fold_batch_arrivals(
    requirements: Sequence[Mapping[str, Any]],
    arrival_rows: Iterable[Tuple[int, int, Any, Any]],
    day: str,
) -> Tuple[Dict[int, Optional[Decimal]], Dict[int, str]]:
    """单遍流式归约一批物料的到料行：已复核需求按 ``<= day`` 精确累加（日期非法记 ``None``），全部需求按 ``id`` 顺序算 16 字节修订摘要。"""
    hashers = {row["id"]: hashlib.blake2b(digest_size=16) for row in requirements}
    totals: Dict[int, Optional[Decimal]] = {
        row["id"]: Decimal(0) for row in requirements if row_reviewed(row)
    }
    for req_id, arr_id, raw_date, qty in arrival_rows:
        _update_arrival_revision(hashers[req_id], arr_id, raw_date, qty)
        if req_id in totals:
            totals[req_id] = accumulate_arrival_day(totals[req_id], raw_date, qty, day)
    return totals, {req_id: hasher.hexdigest() for req_id, hasher in hashers.items()}


def _reduce_batch_status(
    batch_ready_status: Optional[str],
    *,
    in_review_mode: bool,
    has_unknown: bool,
    has_rows: bool,
    all_ready: bool,
    any_positive: bool,
) -> Optional[str]:
    """唯一共享的批级有效齐套状态裁决规则（轻量状态与完整诊断共用）。"""
    if has_unknown:
        return None
    if not in_review_mode and (batch_ready_status != "yes" or not has_rows):
        return batch_ready_status
    if all_ready:
        return "yes"
    return "partial" if any_positive else "no"


class MaterialReadiness:
    """Readiness and release dates of one captured, read-only set of requirements and arrivals.

    Callers create a new instance after material facts change. Preparations stay lazy so
    later-stage arrivals are checked only when consumed.
    """

    def __init__(
        self,
        *,
        requirements,
        arrivals=(),
        day_arrival_totals: Optional[Mapping[int, Optional[Decimal]]] = None,
        arrival_revisions: Optional[Mapping[int, str]] = None,
    ):
        self.requirements = defaultdict(list)
        self.arrivals = defaultdict(list)
        self._day_arrival_totals = day_arrival_totals
        self._arrival_revisions = arrival_revisions
        self._amounts = {}
        self._arrival_data = {}
        self._release_dates = {}
        self._batch_review: Dict[str, Tuple[bool, bool, bool]] = {}
        self._readiness = {}
        for row in requirements:
            self.requirements[row["batch_id"]].append(row)
        for row in arrivals:
            self.arrivals[row["requirement_id"]].append(row)

    @classmethod
    def from_tables(cls, tables):
        return cls(
            requirements=tables["BatchMaterials"],
            arrivals=tables["BatchMaterialArrivals"],
        )

    def _review_state(self, batch_id: str) -> Tuple[bool, bool, bool]:
        """同一快照内单次归约一批物料的三态：``(in_review_mode, has_pending_review, all_reviewed)``。"""
        cached = self._batch_review.get(batch_id)
        if cached is None:
            rows = self.requirements[batch_id]
            has_pending = False
            reviewed_count = 0
            for row in rows:
                if row_review_required(row):
                    has_pending = True
                elif row_reviewed(row):
                    reviewed_count += 1
            cached = self._batch_review[batch_id] = (
                has_pending or reviewed_count > 0,
                has_pending,
                reviewed_count == len(rows),
            )
        return cached

    def uses_review_mode(self, batch_id: str) -> bool:
        return self._review_state(batch_id)[0]

    def amount(self, requirement, field):
        key = requirement["id"], field
        if key not in self._amounts:
            self._amounts[key] = Decimal(str(requirement[field]))
        return self._amounts[key]

    def _prepared_arrivals(self, requirement):
        requirement_id = requirement["id"]
        if requirement_id not in self._arrival_data:
            entries = tuple(
                sorted(
                    (arrival_day(row["arrival_date"]), Decimal(str(row["quantity"])))
                    for row in self.arrivals[requirement_id]
                )
            )
            days = []
            prefix = [Decimal(0)]
            for day, amount in entries:
                days.append(day)
                prefix.append(prefix[-1] + amount)
            self._arrival_data[requirement_id] = entries, days, prefix
        return self._arrival_data[requirement_id]

    def arrival_entries(self, requirement):
        return self._prepared_arrivals(requirement)[0]

    def arrival_revision(self, requirement_id: int) -> str:
        if self._arrival_revisions is not None:
            return self._arrival_revisions[requirement_id]
        hasher = hashlib.blake2b(digest_size=16)
        if requirement_id in self.arrivals:
            for row in self.arrivals[requirement_id]:
                _update_arrival_revision(hasher, row["id"], row["arrival_date"], row["quantity"])
        return hasher.hexdigest()

    def available(self, requirement, day):
        available = self.amount(requirement, "available_qty")
        if self._day_arrival_totals is not None:
            total = self._day_arrival_totals[requirement["id"]]
            if total is None:
                raise WorkbenchCommandRejected("material_unknown", "到料日期无效，请先核对物料需求。")
            return available + total
        _entries, days, prefix = self._prepared_arrivals(requirement)
        return available + prefix[bisect_right(days, day)]

    def release(self, requirement):
        key = requirement["id"]
        if key not in self._release_dates:
            self._release_dates[key] = self._release(requirement)
        return self._release_dates[key]

    def _release(self, requirement):
        needed = self.amount(requirement, "required_qty")
        available = self.amount(requirement, "available_qty")
        reviewed = row_reviewed(requirement)
        if covers_quantity(available, needed):
            # 上游 operation_release 已通过 verify_review 挡住待复核行。
            return "1900-01-01" if reviewed or requirement["ready_status"] == "yes" else None
        if not reviewed:
            return None
        _entries, days, prefix = self._prepared_arrivals(requirement)
        if not days or not covers_quantity(available + prefix[-1], needed):
            return None
        lo, hi = 1, len(days)
        while lo < hi:
            mid = (lo + hi) // 2
            if covers_quantity(available + prefix[mid], needed):
                hi = mid
            else:
                lo = mid + 1
        return days[lo - 1]

    def verify_review(self, batch, *, required=False):
        _in_mode, has_pending, all_reviewed = self._review_state(batch["batch_id"])
        if has_pending or (required and not all_reviewed):
            raise WorkbenchCommandRejected("material_review_required", _MATERIAL_REVIEW_MESSAGE)

    def readiness_state(self, batch, day):
        diagnosis = self.readiness_diagnostics(batch, day)
        problems = diagnosis["batch_problems"] + [problem for row in diagnosis["requirements"].values()
                                                   for problem in row["problems"]]
        return diagnosis["status"], problems

    def _unreviewed_coverage(self, row: Mapping[str, Any]) -> Tuple[Decimal, Decimal, bool]:
        available = self.amount(row, "available_qty")
        required = self.amount(row, "required_qty")
        return available, required, row["ready_status"] == "yes" and covers_quantity(available, required)

    def _evaluate_row_coverage(
        self, row: Mapping[str, Any], day: str
    ) -> Tuple[Optional[Decimal], Decimal, bool, Optional[WorkbenchCommandRejected]]:
        if row_reviewed(row):
            required = self.amount(row, "required_qty")
            try:
                available = self.available(row, day)
            except WorkbenchCommandRejected as exc:
                return None, required, False, exc
            return available, required, covers_quantity(available, required), None
        available, required, covered = self._unreviewed_coverage(row)
        return available, required, covered, None

    def batch_status(self, batch, day) -> Optional[str]:
        """Lightweight effective readiness status without allocating per-requirement diagnostic dicts."""
        batch_id = batch["batch_id"]
        batch_ready = batch["ready_status"]
        key = batch_id, batch_ready, day
        if key in self._readiness:
            return self._readiness[key]["status"]
        rows = self.requirements[batch_id] if batch_id in self.requirements else ()
        in_review_mode, has_pending, _all_reviewed = self._review_state(batch_id)
        if has_pending or (not in_review_mode and (batch_ready != "yes" or not rows)):
            return _reduce_batch_status(
                batch_ready,
                in_review_mode=in_review_mode,
                has_unknown=has_pending,
                has_rows=bool(rows),
                all_ready=True,
                any_positive=False,
            )
        all_ready = True
        any_positive = False
        for row in rows:
            available, _required, covered, error = self._evaluate_row_coverage(row, day)
            if error is not None:
                return None
            if not covered:
                all_ready = False
            if cast(Decimal, available) > 0:
                any_positive = True
        return _reduce_batch_status(
            batch_ready,
            in_review_mode=in_review_mode,
            has_unknown=False,
            has_rows=True,
            all_ready=all_ready,
            any_positive=any_positive,
        )

    def readiness_diagnostics(self, batch, day):
        """Keep requirement defects separate from shared batch evidence.

        This is a display/preflight assessment, independent of the lazy release
        checks: inspecting a later requirement must not block an earlier stage.
        Unreviewed requirements retain the original batch readiness mark; an
        invalid arrival date makes effective readiness unknown.
        """
        batch_id = batch["batch_id"]
        batch_ready = batch["ready_status"]
        key = batch_id, batch_ready, day
        if key in self._readiness:
            return self._readiness[key]
        rows = self.requirements[batch_id]
        in_review_mode, has_pending, _all_reviewed = self._review_state(batch_id)
        batch_problems = (
            [{"code": "material_review_required", "message": _MATERIAL_REVIEW_MESSAGE}]
            if has_pending
            else []
        )
        requirements = {}
        has_unknown = has_pending
        all_ready = True
        any_positive = False
        for row in rows:
            if row_review_required(row):
                all_ready = False
                row_state = _requirement_state(
                    None, self.amount(row, "required_qty"), [], ready=False, status=None
                )
            else:
                available, required, covered, error = self._evaluate_row_coverage(row, day)
                if error is not None:
                    has_unknown = True
                    all_ready = False
                    row_state = _requirement_state(
                        None,
                        required,
                        [{"code": error.code, "message": str(error), "field": "arrivals"}],
                        ready=False,
                        status=None,
                    )
                else:
                    if not covered:
                        all_ready = False
                    if cast(Decimal, available) > 0:
                        any_positive = True
                    row_state = _requirement_state(
                        available,
                        required,
                        [],
                        ready=covered,
                        status=("yes" if covered else "no") if row_reviewed(row) else row["ready_status"],
                    )
            requirements[row["id"]] = row_state
        status = _reduce_batch_status(
            batch_ready,
            in_review_mode=in_review_mode,
            has_unknown=has_unknown,
            has_rows=bool(rows),
            all_ready=all_ready,
            any_positive=any_positive,
        )
        result = {"status": status, "batch_problems": batch_problems, "requirements": requirements}
        self._readiness[key] = result
        return result

    def reasons_from_diagnostics(self, batch, diagnosis):
        if self.uses_review_mode(batch["batch_id"]):
            problems = diagnosis["batch_problems"] + [
                problem for row in diagnosis["requirements"].values() for problem in row["problems"]
            ]
            return [{"code": problem["code"], "message": problem["message"]} for problem in problems] or (
                [] if diagnosis["status"] == "yes" else [{"code": "material_not_ready", "message": "按当前日期的到料，物料尚未全部齐套。"}]
            )
        return self._unreviewed_reasons_from_states(batch, diagnosis["requirements"].values())

    def readiness_reasons(self, batch, day):
        """批级未就绪原因（排产检查与看板齐套共用唯一规则）。
        已复核的批次按 day 当天的到料判定；未复核的批次只看保存的数量和齐套标记。"""
        return self.reasons_from_diagnostics(batch, self.readiness_diagnostics(batch, day))

    def unreviewed_reasons(self, batch):
        """未复核批次的批级未就绪原因（不依赖到料日期）。"""
        return self._unreviewed_reasons_from_states(batch, self.unreviewed_requirements(batch).values())

    @staticmethod
    def _unreviewed_reasons_from_states(batch, states):
        reasons = []
        if batch["ready_status"] != "yes":
            reasons.append({"code": "batch_not_ready", "message": "这批还没确认齐套。请到批次管理确认齐套状态。"})
        for requirement in states:
            if not requirement["ready"]:
                reasons.append({"code": "material_not_ready", "message": "这批的物料还没到齐。请到批次管理核对物料需求。"})
        return reasons

    def unreviewed_requirements(self, batch):
        """Requirement states of a batch none of whose rows is reviewed.

        Without a review only the stored amounts and readiness marks count, so no arrival day enters.
        """
        return {row["id"]: self._unreviewed_requirement_state(row) for row in self.requirements[batch["batch_id"]]}

    def _unreviewed_requirement_state(self, row):
        available, required, covered = self._unreviewed_coverage(row)
        return _requirement_state(
            available,
            required,
            [],
            ready=covered,
            status=row["ready_status"],
        )


class MaterialRelease:
    """Stage-aware release on one readiness index: which requirements an operation waits for.

    Use operations come from the material stages; a merged external group's members share
    their group's sequence span.
    """

    def __init__(self, readiness, *, stages, operations, contexts):
        self.readiness = readiness
        self.stages = {row["requirement_id"]: row["operation_id"] for row in stages}
        self.operations = {row["id"]: row for row in operations}
        self.operations_by_batch = defaultdict(list)
        self.contexts = {row["operation_id"]: row for row in contexts}
        self._stage_problems: Dict[str, Tuple[Dict[str, str], ...]] = {}
        self._verified_targets: Dict[str, Tuple[Tuple[Mapping[str, Any], Optional[Mapping[str, Any]]], ...]] = {}
        self._group_sequences = {}
        self._strict_releases = {}
        self._stage_releases = {}
        for row in self.operations.values():
            self.operations_by_batch[row["batch_id"]].append(row)

    @classmethod
    def from_tables(cls, readiness, tables):
        return cls(readiness, stages=tables["BatchMaterialStages"], operations=tables["BatchOperations"],
                   contexts=tables["BatchExternalContexts"])

    def _inspect_stage_target(
        self, batch_id: str, requirement: Mapping[str, Any]
    ) -> Tuple[Optional[Mapping[str, Any]], Optional[StageTargetProblem]]:
        op_id = self.stages.get(requirement["id"])
        if op_id is None:
            return None, None
        op = self.operations.get(op_id)
        return op, stage_target_problem(batch_id, op)

    def _ensure_valid_stages(
        self, batch_id: str
    ) -> Tuple[Tuple[Mapping[str, Any], Optional[Mapping[str, Any]]], ...]:
        if batch_id in self._verified_targets:
            return self._verified_targets[batch_id]
        if batch_id in self._stage_problems:
            first = self._stage_problems[batch_id][0]
            raise WorkbenchCommandRejected(first["code"], first["message"])
        verified: List[Tuple[Mapping[str, Any], Optional[Mapping[str, Any]]]] = []
        for row in self.readiness.requirements[batch_id]:
            op, problem = self._inspect_stage_target(batch_id, row)
            if problem is not None:
                raise WorkbenchCommandRejected(problem.code, problem.message)
            verified.append((row, op))
        targets = self._verified_targets[batch_id] = tuple(verified)
        self._stage_problems[batch_id] = ()
        return targets

    def stage_problems(self, batch_id: str) -> Tuple[Dict[str, str], ...]:
        cached = self._stage_problems.get(batch_id)
        if cached is None:
            seen = set()
            problems = []
            verified: List[Tuple[Mapping[str, Any], Optional[Mapping[str, Any]]]] = []
            for row in self.readiness.requirements[batch_id]:
                op, problem = self._inspect_stage_target(batch_id, row)
                if problem is not None:
                    key = (problem.code, problem.message)
                    if key not in seen:
                        seen.add(key)
                        problems.append(problem.issue())
                elif not problems:
                    verified.append((row, op))
            cached = self._stage_problems[batch_id] = tuple(problems)
            if not problems:
                self._verified_targets[batch_id] = tuple(verified)
        return cached

    def _group_bounds(self, batch_id):
        if batch_id not in self._group_sequences:
            lows, highs, keys = {}, {}, {}
            for item in self.operations_by_batch[batch_id]:
                member_context = self.contexts.get(item["id"])
                if member_context is not None and member_context["merge_mode"] == "merged":
                    key = member_context["group_ref"]
                    keys[item["id"]] = key
                    lows[key] = min(lows.get(key, item["seq"]), item["seq"])
                    piece_key = item["piece_id"], key
                    highs[piece_key] = max(highs.get(piece_key, item["seq"]), item["seq"])
            self._group_sequences[batch_id] = lows, highs, keys
        return self._group_sequences[batch_id]

    def _target_use_sequence(self, batch_id: str, op: Optional[Mapping[str, Any]]) -> int:
        if op is None:
            return 0
        op_id = op["id"]
        context = self.contexts.get(op_id)
        if context and context["merge_mode"] == "merged":
            lows, _highs, keys = self._group_bounds(batch_id)
            return lows[keys[op_id]]
        return op["seq"]

    def operation_release(self, batch, operation, strategy):
        self.readiness.verify_review(batch)
        batch_id = batch["batch_id"]
        if strategy == "stage":
            op_id = operation["id"]
            context = self.contexts.get(op_id)
            seq = operation["seq"]
            if context and context["merge_mode"] == "merged":
                _lows, highs, keys = self._group_bounds(batch_id)
                seq = highs[(operation["piece_id"], keys[op_id])]
            return self._stage_release(batch_id, seq)
        if batch_id not in self._strict_releases:
            rows = self.readiness.requirements[batch_id]
            self._ensure_valid_stages(batch_id)
            result = "1900-01-01"
            for row in rows:
                day = self.readiness.release(row)
                result = None if result is None or day is None else max(result, day)
            self._strict_releases[batch_id] = result
        return self._strict_releases[batch_id]

    def _stage_release(self, batch_id, sequence):
        if batch_id not in self._stage_releases:
            targets = self._ensure_valid_stages(batch_id)
            ordered = sorted(
                ((self._target_use_sequence(batch_id, op), row) for row, op in targets),
                key=lambda item: item[0],
            )
            self._stage_releases[batch_id] = (
                [row for _seq, row in ordered],
                [seq for seq, _row in ordered],
                ["1900-01-01"],
            )
        rows, sequences, prefix = self._stage_releases[batch_id]
        count = bisect_right(sequences, sequence)
        for index in range(len(prefix) - 1, count):
            day = self.readiness.release(rows[index])
            previous = prefix[-1]
            prefix.append(None if previous is None or day is None else max(previous, day))
        return prefix[count]

    def splittable_quantity(self, batch, day):
        readiness = self.readiness
        readiness.verify_review(batch, required=True)
        rows = readiness.requirements[batch["batch_id"]]
        if not rows:
            raise WorkbenchCommandRejected("material_requirements_missing", "请先登记物料需求，再预览可开工数量。")
        total = Decimal(batch["quantity"])
        self._ensure_valid_stages(batch["batch_id"])
        amounts = [(readiness.available(row, day), readiness.amount(row, "required_qty")) for row in rows]
        maximum = min(available * total / required for available, required in amounts)
        count = min(int(total), int(maximum.to_integral_value(rounding=ROUND_FLOOR)))
        if count < total and all(covers_quantity(available, required * (count + 1) / total)
                                 for available, required in amounts):
            count += 1
        return count
