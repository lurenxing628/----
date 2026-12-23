"""Process review and atomic stage confirmations using the shared receipt protocol."""

from typing import Any, Dict, cast

from flask import current_app, g

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_process_commands import normalize_process_input
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.process.mutations import WorkbenchProcessMutationService
from core.services.workbench.process.projection import project_group
from core.services.workbench.process.queries import WorkbenchProcessQueryService
from core.services.workbench.process.route_plan import route_ticket
from core.shared.key_sets import keys_conform
from web.api_responses import json_response, query_success
from web.runtime_host import wall_clock

from .api_responses import api_endpoint, worded_read_endpoint
from .process_action_context import PROCESS_INCOMPLETE, PROCESS_STALE
from .process_json import process_command_body, read_process_json
from .process_reads import admit_part_read, part_read
from .read_context import current_snapshot_time, unbound_snapshot
from .write_context import admit_write_context, issue_write_context, live_write_context


def reviewed_input(action, normalized):
    """The part of a source or groups confirmation its review binds: a source review leaves out the groups it asks
    to discard."""
    return (
        {key: value for key, value in normalized.items() if key != "discard_group_refs"}
        if action == "source_confirm"
        else normalized
    )


@worded_read_endpoint("归属检查没有完成，工艺资料没有改动。请刷新重试；仍不行请联系维护人员，并告知下方编号。")
def process_stage_preview(ref):
    """Review a stage against the detail read ``snapshot_ref`` names; a missing, foreign or stale read is rejected.

    The read is admitted before anything else, so a bad token reads nothing; the fingerprint is compared once the
    closure is read, before the part is resolved."""
    body = read_process_json("归属检查", 4 * 1024 * 1024)
    if not keys_conform(body, ("action", "input", "snapshot_ref")) or body["action"] not in (
        "source_confirm",
        "groups_confirm",
    ):
        raise WorkbenchCommandRejected(
            "invalid_input", "提交的内容不完整或有多余项，归属没有保存。请刷新页面后重新点「保存归属并继续」。", 400
        )
    read_binding = admit_part_read(ref, body["snapshot_ref"], bound=True)
    now = current_snapshot_time()
    domain = WorkbenchProcessMutationService(g.db)
    normalized = normalize_process_input(body["action"], body["input"])
    with part_read(ref, body["snapshot_ref"], read_binding) as read:
        action = body["action"]
        prepared = domain.prepare_review(action, normalized, read.identity, read.scope)
        if action == "source_confirm":
            affected_issues = cast(Dict[str, Any], prepared.affected_issues)
            affected_groups = [project_group(group, affected_issues[group["group_id"]]) for group in prepared.affected]
        else:
            affected_groups = []
        binding = {"state": read.state, "input": reviewed_input(action, normalized)}
        data = {
            "part_ref": ref,
            "action": action,
            "affected_groups": affected_groups,
            "write_context": issue_write_context(ref, ["process." + action], binding),
        }
        if action == "groups_confirm":
            data["changes"] = prepared.auxiliary
        else:
            data["created_groups"] = prepared.created_groups
    return query_success(data, unbound_snapshot(now))


@api_endpoint
def process_stage_command(ref, action):
    """Every stage admits its ticket in Step 0 before taking the write lock or reading anything. A route confirmation
    then plans its route again under the write lock and checks the ticket against that plan (``route_ticket``); every
    other stage checks it against the part's closure before preparing."""
    if action not in ("route_confirm", "source_confirm", "hours_confirm", "groups_confirm"):
        raise WorkbenchCommandRejected("invalid_input", "这个操作入口不对，工艺资料没有改动。请刷新页面后重试。", 400)
    body = process_command_body("工艺保存", 4 * 1024 * 1024, incomplete=PROCESS_INCOMPLETE, stale=PROCESS_STALE)
    domain = WorkbenchProcessMutationService(g.db)
    admitted_ticket = (
        live_write_context(body["write_token"], ref, "process.route_confirm") if action == "route_confirm" else None
    )
    admitted_route = None if admitted_ticket is None else admitted_ticket.binding.admitted_payload
    normalized = normalize_process_input(action, body["input"], admitted_route=admitted_route)
    reader = WorkbenchProcessQueryService(g.db, current_app.logger, part_ref=ref)

    def guard(ticket):
        with reader.read_snapshot() as scope:
            identity = scope.resolve(ref)
            if action == "route_confirm":
                ticket.confirm_live()
                prepared = domain.prepare_review(action, normalized, identity, scope)
                ticket.confirm_snapshot(route_ticket(scope, prepared.changes, normalized["route"]))
                return domain.admit(prepared, normalized)
            state = scope.state_fingerprint()
            ticket.confirm(
                state if action == "hours_confirm" else {"state": state, "input": reviewed_input(action, normalized)}
            )
            return domain.prepare_checked(action, normalized, identity, scope)

    outcome = WorkbenchCommandService(g.db, current_app.logger).execute(
        request_key=body["request_key"],
        action="process." + action,
        context_ref=ref,
        normalized_input=normalized,
        admit_ticket=(
            (lambda: admitted_ticket)
            if admitted_ticket is not None
            else (lambda: admit_write_context(body["write_token"], ref, "process." + action))
        ),
        guard=guard,
        mutate=lambda prepared: domain.apply_prepared(prepared, now=wall_clock(current_app)()),
    )
    return json_response(outcome)


def register_process_write_routes(bp):
    bp.add_url_rule("/api/workbench/v1/process/<ref>/stage-preview", view_func=process_stage_preview, methods=["POST"])
    bp.add_url_rule("/api/workbench/v1/process/<ref>/<action>", view_func=process_stage_command, methods=["POST"])
