"""Bulk unbound op-type matching: the targets' rows are read in the caller's read snapshot (``read_preview`` /
``read_confirm``), planned after it closes with no connection (``plan_preview`` / ``check_confirm``), and applied in
the command's write transaction (``apply_confirm``).

All three route-binding entries (route file re-import, single-part route save, and this bulk match)
plan through ``plan_route(..., rewrite_synonymous_raw=False)`` reading stored active ``(seq, op_type_name)``
directly without re-tokenizing compact text, apply through ``apply_route_plan``, and settle workflow
stamps once via ``settle_part_workflows``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional, Tuple, Union

from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_identity import WorkbenchEntityIdentity
from core.models.workbench_process_op_type_match import (
    MATCH_OP_TYPES_OPERATION,
    OpTypeMatchPreview,
    normalize_match_op_types_input,
)
from core.models.workbench_process_table_query import (
    ProcessTablePageRequest,
    process_scope_request,
    wire_process_scope,
)
from core.services.process.workflow_settlement import settle_part_workflows
from core.services.workbench.facts.source_revisions import PROCESS_OP_TYPE_MATCH_SOURCE_KEYS
from data.repositories.workbench_identity_repo import WorkbenchIdentityRepository

from .queries import WorkbenchProcessQueryService
from .route_facts import ProcessRouteFacts
from .route_plan import RoutePlan, apply_route_plan, plan_route, route_references
from .route_preview import ProcessRoutePreviewService
from .scope import ProcessFactScope, ProcessRouteReads


@dataclass(frozen=True)
class _PlannedPartMatch:
    part_no: str
    plan: RoutePlan


@dataclass(frozen=True)
class _PreparedOpTypeMatch:
    targets: Tuple[_PlannedPartMatch, ...]


@dataclass(frozen=True)
class _ChosenMatchReads:
    """Explicitly chosen parts, read in the snapshot: each ref's active part identity (``None``: no active part) and
    the closure of the parts they name."""

    request: Dict[str, Any]
    part_identities: Dict[str, Optional[WorkbenchEntityIdentity]]
    routes: ProcessRouteReads


@dataclass(frozen=True)
class _ScopeMatchReads:
    """Every part the viewed list scope matches, read in the snapshot: the template and dictionary revisions the match
    binds (``state``) and the closure of the parts with an unbound operation (``None``: none has one)."""

    request: Dict[str, Any]
    state: str
    routes: Optional[ProcessRouteReads]


_MatchReads = Union[_ChosenMatchReads, _ScopeMatchReads]


def _active_part_identity(
    identities: Mapping[str, WorkbenchEntityIdentity], ref: str
) -> Optional[WorkbenchEntityIdentity]:
    identity = identities.get(ref)
    return identity if identity is not None and identity.kind == "part" and identity.active else None


_MISSING_PART_DISPLAY = dict.fromkeys(
    (
        "business_code",
        "label",
        "sequence",
        "op_type_name",
        "resolved_source",
        "supplier_label",
        "external_days",
    )
)


def _missing_part_row(row_number: int, ref: str) -> Dict[str, Any]:
    return {
        "row": row_number,
        "entity_ref": ref,
        **_MISSING_PART_DISPLAY,
        "result": "rejected",
        "reason": "零件已不存在，请返回列表重新选择。",
    }


def _match_row(
    row_number: int,
    ref: str,
    part: Mapping[str, Any],
    *,
    sequence: int,
    op_type_name: str,
    resolved_source: Optional[str],
    supplier_label: Optional[str],
    external_days: Any,
    result: str,
    reason: str,
) -> Dict[str, Any]:
    return {
        "row": row_number,
        "entity_ref": ref,
        "business_code": part["part_no"],
        "label": part["part_name"],
        "sequence": sequence,
        "op_type_name": op_type_name,
        "resolved_source": resolved_source,
        "supplier_label": supplier_label,
        "external_days": external_days,
        "result": result,
        "reason": reason,
    }


class WorkbenchProcessOpTypeMatchService:
    def __init__(self, conn):
        self.conn = conn

    def _require_transaction(self) -> None:
        if not self.conn.in_transaction:
            raise RuntimeError("批量匹配已登记工种的预检和确认必须在外层工作台事务中执行。")

    def read_preview(self, refs: Any, *, scope: ProcessTablePageRequest, read_scope: ProcessFactScope) -> _MatchReads:
        """The preview's rows, read in ``read_scope``'s snapshot; ``plan_preview`` plans them after it closes."""
        self._require_transaction()
        admitted = normalize_match_op_types_input(refs)
        request = {
            "refs": list(admitted.refs),
            "scope": wire_process_scope(scope),
        }
        return self._read_match(request, read_scope=read_scope, page_request=None if admitted.refs else scope)

    def plan_preview(self, reads: _MatchReads) -> OpTypeMatchPreview:
        return self._plan_match(reads)[0]

    def read_confirm(self, preview: OpTypeMatchPreview) -> _MatchReads:
        """The rows to re-check ``preview`` against, read in the caller's read transaction; empty-refs full-scope
        confirms verify the lightweight revision fingerprint before scanning parts so stale tickets fail immediately."""
        self._require_transaction()
        stored_request = preview.as_dict()["request"]
        base_request = {key: stored_request[key] for key in ("refs", "scope")}
        expected_empty_state = None if base_request["refs"] else stored_request["state"]
        page_request = None if base_request["refs"] else process_scope_request(base_request["scope"])
        with WorkbenchProcessQueryService(self.conn).read_snapshot() as read_scope:
            return self._read_match(
                base_request,
                read_scope=read_scope,
                page_request=page_request,
                expected_empty_state=expected_empty_state,
            )

    def check_confirm(
        self, preview: OpTypeMatchPreview, reads: _MatchReads
    ) -> Tuple[Dict[str, int], _PreparedOpTypeMatch]:
        """Re-check ``preview`` against the plans of ``reads``; returns the checked preview's summary counts, which the
        receipt carries, with the planned targets."""
        current, prepared = self._plan_match(reads)
        return preview.check_current(current)["summary"], prepared

    def apply_confirm(
        self,
        summary: Dict[str, int],
        prepared: _PreparedOpTypeMatch,
        *,
        now: datetime,
    ) -> WorkbenchCommandOutcome:
        """The first response, the stored receipt and every replay carry the same scalar facts: the preview summary
        counts and how many parts and operations were bound."""
        self._require_transaction()
        for target in prepared.targets:
            apply_route_plan(self.conn, target.part_no, target.plan, part_fields={})
        settle_part_workflows(self.conn, [target.part_no for target in prepared.targets], now=now)

        # 预检汇总与 ``prepared`` 出自同一次规划：``update`` 行恰是本次补绑的工序。
        updated_operation_count = summary["update"]
        data = {
            "summary": summary,
            "updated_part_count": len(prepared.targets),
            "updated_operation_count": updated_operation_count,
        }
        return WorkbenchCommandOutcome("committed" if updated_operation_count else "unchanged", data)

    def _read_match(
        self,
        request: Dict[str, Any],
        *,
        read_scope: ProcessFactScope,
        page_request: Optional[ProcessTablePageRequest],
        expected_empty_state: Optional[str] = None,
    ) -> _MatchReads:
        refs: List[str] = request["refs"]
        if refs:
            identities = WorkbenchIdentityRepository(self.conn).map_by_refs(refs)
            part_identities = {ref: _active_part_identity(identities, ref) for ref in refs}
            codes = sorted({identity.entity_key for identity in part_identities.values() if identity is not None})
            return _ChosenMatchReads(request, part_identities, read_scope.route_reads(tuple(codes)))
        state = read_scope.state_fingerprint(revision_keys=PROCESS_OP_TYPE_MATCH_SOURCE_KEYS)
        if expected_empty_state is not None and state != expected_empty_state:
            raise WorkbenchCommandRejected("stale_write", OpTypeMatchPreview.stale_message)
        unbound_codes = read_scope.repo.part_codes_with_unbound_ops(read_scope.matching_part_codes(page_request))
        routes = read_scope.route_reads(tuple(unbound_codes)) if unbound_codes else None
        return _ScopeMatchReads(request, state, routes)

    def _plan_match(self, reads: _MatchReads) -> Tuple[OpTypeMatchPreview, _PreparedOpTypeMatch]:
        rows: List[Dict[str, Any]] = []
        targets: List[_PlannedPartMatch] = []
        if isinstance(reads, _ChosenMatchReads):
            route_facts = reads.routes.route_facts()
            parts_by_code = {row["part_no"]: row for row in reads.routes.raw.parts}
            parser = ProcessRoutePreviewService(facts=route_facts)
            plans: List[RoutePlan] = []
            for ref, identity in reads.part_identities.items():
                if identity is None:
                    rows.append(_missing_part_row(len(rows) + 1, ref))
                    continue
                part = parts_by_code[identity.entity_key]
                planned = self._plan_part(parser, route_facts, part, ref, rows)
                if planned is not None:
                    targets.append(planned)
                    plans.append(planned.plan)
            shared = route_references(route_facts, plans) if plans else False
            state = reads.routes.state_fingerprint(shared_references=shared)
        else:
            state = reads.state
            if reads.routes is not None:
                route_facts = reads.routes.route_facts()
                parser = ProcessRoutePreviewService(facts=route_facts)
                for part in reads.routes.raw.parts:
                    planned = self._plan_part(parser, route_facts, part, part["ref"], rows)
                    if planned is not None:
                        targets.append(planned)

        bound_request = {**reads.request, "state": state}
        return (
            OpTypeMatchPreview.build(MATCH_OP_TYPES_OPERATION, bound_request, rows),
            _PreparedOpTypeMatch(tuple(targets)),
        )

    @staticmethod
    def _plan_part(
        parser: ProcessRoutePreviewService,
        route_facts: ProcessRouteFacts,
        part: Dict[str, Any],
        part_ref: str,
        rows: List[Dict[str, Any]],
    ) -> Optional[_PlannedPartMatch]:
        if part["route_parsed"] != "yes":
            return None
        operations, groups = route_facts.template(part["part_no"])
        unbound_seqs = {op["seq"] for op in operations if op["status"] == "active" and op["op_type_id"] is None}
        if not unbound_seqs:
            return None
        plan = plan_route(parser, None, part=part, operations=operations, groups=groups, rewrite_synonymous_raw=False)
        bound_seqs = {seq for seq, _action, _values in plan.steps}
        for op_preview in plan.preview["operations"]:
            seq = op_preview["sequence"]
            if seq not in unbound_seqs:
                continue
            if seq in bound_seqs:
                rows.append(
                    _match_row(
                        len(rows) + 1,
                        part_ref,
                        part,
                        sequence=seq,
                        op_type_name=op_preview["op_type_name"],
                        resolved_source=op_preview["source_suggestion"],
                        supplier_label=op_preview["supplier_label"],
                        external_days=op_preview["external_days"],
                        result="update",
                        reason=op_preview["basis"],
                    )
                )
            else:
                rows.append(
                    _match_row(
                        len(rows) + 1,
                        part_ref,
                        part,
                        sequence=seq,
                        op_type_name=op_preview["op_type_name"],
                        resolved_source=None,
                        supplier_label=None,
                        external_days=None,
                        result="unchanged",
                        reason=f"工种「{op_preview['op_type_name']}」尚未在基础资料中登记，暂不匹配。",
                    )
                )
        if not plan.binds_unbound:
            return None
        return _PlannedPartMatch(part["part_no"], plan)
