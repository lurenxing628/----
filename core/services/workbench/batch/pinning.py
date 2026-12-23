"""批次钉死/解钉（单批与批量共用唯一准入、校验与写入入口，只写 Batches.pinned）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from core.models.workbench_batch import object_fields, public_ref
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from data.repositories.operation_execution_progress_repo import OperationExecutionProgressRepository
from data.repositories.workbench_batch_membership_repo import WorkbenchBatchMembershipRepository

_BULK_CONTEXT_REF = "batch:bulk_pin"
MAX_PIN_ACTION_REFS = 100

PIN_BLOCKER_MESSAGES: Mapping[str, str] = {
    "not_in_plan": "不在当前正式计划里，不能钉死。",
    "operation_paused": "该批次有工序处于暂停让机状态，请先取消暂停或复工报工后再钉死。",
}


def pin_blocker(requested_pinned: bool, membership_state: str, has_open_pause: bool) -> Optional[str]:
    """批次钉死/解钉读写共用的纯资格规则。

    请求解钉时允许解钉（含已撤出但仍钉死的批次）；请求钉死时先核当前正式计划成员，再核开放暂停让机。
    """
    if not requested_pinned:
        return None
    if membership_state != "in_plan":
        return "not_in_plan"
    if has_open_pause:
        return "operation_paused"
    return None


def pin_action_eligibility(pinned: bool, membership_state: str, has_open_pause: bool) -> Dict[str, Any]:
    """批次列表与详情投影共用的当前切换动作资格、原因码与可读中文原因。"""
    code = pin_blocker(not pinned, membership_state, has_open_pause)
    return {
        "allowed": code is None,
        "reason_code": code,
        "reason": "" if code is None else PIN_BLOCKER_MESSAGES[code],
    }


@dataclass(frozen=True)
class AdmittedPinBatch:
    """已通过存在性、在用底盘与未关闭暂停校验的批次钉死目标。"""

    ref: str
    batch_id: str
    currently_pinned: bool


def _pinned_flag(value: object) -> bool:
    if type(value) is not bool:
        raise WorkbenchCommandRejected("invalid_input", "钉死状态选择无效，请刷新页面后重试。", 422, fields=("pinned",))
    return value


def normalize_pin_input(ref: object, payload: object) -> Tuple[str, bool]:
    batch_ref = public_ref(ref)
    body = object_fields(payload, ("pinned",), ("pinned",))
    return batch_ref, _pinned_flag(body["pinned"])


def normalize_bulk_pin_input(payload: object) -> Tuple[Tuple[str, ...], bool]:
    body = object_fields(payload, ("refs", "pinned"), ("refs", "pinned"))
    raw_refs = body["refs"]
    if not isinstance(raw_refs, list) or not 1 <= len(raw_refs) <= 5000:
        raise WorkbenchCommandRejected("invalid_input", "请选择 1 到 5000 批。", 400)
    refs = [public_ref(item) for item in raw_refs]
    if len(set(refs)) != len(refs):
        raise WorkbenchCommandRejected("invalid_input", "选中的批次里有重复，请重新选择。", 400)
    return tuple(sorted(refs)), _pinned_flag(body["pinned"])


def normalize_pin_actions_input(payload: object) -> Tuple[str, ...]:
    body = object_fields(payload, ("batch_refs",), ("batch_refs",))
    raw_refs = body["batch_refs"]
    if not isinstance(raw_refs, list) or len(raw_refs) > MAX_PIN_ACTION_REFS:
        raise WorkbenchCommandRejected("invalid_input", f"一次最多查询 {MAX_PIN_ACTION_REFS} 个批次的钉死资格。", 400)
    return tuple(dict.fromkeys(public_ref(item) for item in raw_refs))


class WorkbenchBatchPinService:
    """单批与批量钉死/解钉共用同一套存在性、在用底盘、未关闭暂停核对与 Batches.pinned 写入。"""

    def __init__(self, conn, logger=None):
        self.conn = conn
        self.repo = OperationExecutionProgressRepository(conn, logger=logger)
        self.memberships = WorkbenchBatchMembershipRepository(conn, logger=logger)
        self.commands = WorkbenchCommandService(conn, logger=logger)

    def _guard_targets(self, refs: Sequence[str], *, pinned: bool) -> List[AdmittedPinBatch]:
        rows_by_ref = self.repo.active_batches_by_refs(refs)
        if len(rows_by_ref) != len(refs):
            raise WorkbenchCommandRejected("entity_not_found", "这条记录已经不在了，请刷新后重新选择。", 404)
        targets = [
            AdmittedPinBatch(
                ref=ref,
                batch_id=rows_by_ref[ref]["batch_id"],
                currently_pinned=bool(rows_by_ref[ref]["pinned"]),
            )
            for ref in refs
        ]
        if not pinned:
            return targets

        batch_ids = [target.batch_id for target in targets]
        states = self.memberships.plan_memberships(batch_ids).states
        outside = [
            target
            for target in targets
            if pin_blocker(pinned, states.get(target.batch_id, "not_in_plan"), False) == "not_in_plan"
        ]
        if outside:
            codes = "、".join(target.batch_id for target in outside[:5])
            suffix = "等批次" if len(outside) > 5 else ""
            raise WorkbenchCommandRejected(
                "constraint_conflict",
                f"批次“{codes}”{suffix}不在当前正式计划里，没有可钉死的原安排，不能钉死。",
                409,
                conflicts=[
                    {"entity_ref": target.ref, "business_code": target.batch_id, "code": "not_in_plan"}
                    for target in outside
                ],
            )

        open_pauses = self.repo.open_pauses_in_batches(batch_ids)
        paused_targets = [
            target
            for target in targets
            if pin_blocker(pinned, states[target.batch_id], target.batch_id in open_pauses) == "operation_paused"
        ]
        if paused_targets:
            codes = "、".join(target.batch_id for target in paused_targets[:5])
            suffix = "等批次" if len(paused_targets) > 5 else ""
            raise WorkbenchCommandRejected(
                "constraint_conflict",
                f"批次“{codes}”{suffix}还有未关闭的暂停让机工序，请先取消暂停或复工后再钉死。",
                409,
                conflicts=[
                    {
                        "entity_ref": target.ref,
                        "business_code": target.batch_id,
                        "operation_ref": pause["operation_ref"],
                        "pause_ref": pause["pause_ref"],
                        "code": "operation_paused",
                    }
                    for target in paused_targets
                    for pause in open_pauses[target.batch_id]
                ],
            )
        return targets

    def _apply_targets(self, targets: Sequence[AdmittedPinBatch], *, pinned: bool) -> List[Dict[str, Any]]:
        to_update = [target.batch_id for target in targets if target.currently_pinned != pinned]
        if to_update:
            self.repo.set_batches_pinned(to_update, pinned)
        return [
            {
                "entity_ref": target.ref,
                "business_code": target.batch_id,
                "pinned": pinned,
                "result": "committed" if target.currently_pinned != pinned else "unchanged",
            }
            for target in targets
        ]

    def read_pin_actions(self, payload: Mapping[str, Any]) -> Dict[str, Any]:
        """单快照批量点查活跃批次的钉死状态与操作资格，至多执行 4 条批量 SQL；已删除批次从返回项中缺席。"""
        refs = normalize_pin_actions_input(payload)
        if not refs:
            return {"items": []}
        with candidate_read_snapshot(self.conn):
            rows_by_ref = self.repo.active_batches_by_refs(refs)
            if not rows_by_ref:
                return {"items": []}
            unpinned_ids = [
                rows_by_ref[ref]["batch_id"]
                for ref in refs
                if ref in rows_by_ref and not bool(rows_by_ref[ref]["pinned"])
            ]
            states = self.memberships.plan_memberships(unpinned_ids).states if unpinned_ids else {}
            in_plan_unpinned_ids = [
                batch_id for batch_id in unpinned_ids if states.get(batch_id, "not_in_plan") == "in_plan"
            ]
            open_pauses = self.repo.open_pauses_in_batches(in_plan_unpinned_ids) if in_plan_unpinned_ids else {}
        items = []
        for ref in refs:
            row = rows_by_ref.get(ref)
            if row is None:
                continue
            pinned = bool(row["pinned"])
            batch_id = row["batch_id"]
            membership_state = "not_in_plan" if pinned else states.get(batch_id, "not_in_plan")
            has_open_pause = (not pinned) and (batch_id in open_pauses)
            items.append(
                {
                    "ref": ref,
                    "pinned": pinned,
                    "pin_action": pin_action_eligibility(pinned, membership_state, has_open_pause),
                }
            )
        return {"items": items}

    def set_pin(self, ref: str, payload: Mapping[str, Any], *, request_key: str) -> Dict[str, Any]:
        batch_ref, pinned = normalize_pin_input(ref, payload)

        def mutate(targets: List[AdmittedPinBatch]) -> WorkbenchCommandOutcome:
            item = self._apply_targets(targets, pinned=pinned)[0]
            return WorkbenchCommandOutcome(
                item["result"],
                {
                    "entity_ref": item["entity_ref"],
                    "business_code": item["business_code"],
                    "pinned": item["pinned"],
                },
            )

        return self.commands.execute(
            request_key=request_key,
            action="batch.pin",
            context_ref=batch_ref,
            normalized_input={"pinned": pinned},
            admit_ticket=lambda: None,
            guard=lambda _ticket: self._guard_targets((batch_ref,), pinned=pinned),
            mutate=mutate,
        )

    def bulk_set_pin(self, payload: Mapping[str, Any], *, request_key: str) -> Dict[str, Any]:
        refs, pinned = normalize_bulk_pin_input(payload)

        def mutate(targets: List[AdmittedPinBatch]) -> WorkbenchCommandOutcome:
            items = self._apply_targets(targets, pinned=pinned)
            result = "committed" if any(item["result"] == "committed" for item in items) else "unchanged"
            return WorkbenchCommandOutcome(
                result,
                {"pinned": pinned, "count": len(items), "items": items},
            )

        return self.commands.execute(
            request_key=request_key,
            action="batch.bulk_pin",
            context_ref=_BULK_CONTEXT_REF,
            normalized_input={"refs": list(refs), "pinned": pinned},
            admit_ticket=lambda: None,
            guard=lambda _ticket: self._guard_targets(refs, pinned=pinned),
            mutate=mutate,
        )
