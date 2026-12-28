"""Process review and atomic stage confirmations using PreviewRegistry and part revision checks."""

from typing import Any, Dict, cast

from flask import current_app, g

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_process_commands import normalize_process_input
from core.models.workbench_resource_action import resource_refs
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.process.mutations import WorkbenchProcessMutationService
from core.services.workbench.process.projection import project_group
from core.services.workbench.process.queries import WorkbenchProcessQueryService
from core.services.workbench.process.route_plan import route_ticket
from core.services.workbench.process.scope import check_part_ref
from core.shared.key_sets import keys_conform
from web.api_responses import json_response, query_success
from web.public_token_registry import preview_digest
from web.runtime_host import wall_clock

from .api_responses import api_endpoint, worded_read_endpoint
from .process_action_context import PROCESS_INCOMPLETE, PROCESS_STALE, STAGE_PREVIEW_SCOPE
from .process_json import process_command_body, read_process_json
from .process_reads import part_read
from .request_json import opaque_ref
from .request_params import current_snapshot_time, parse_source_stamp
from .resource_action_context import extract_expected_revision
from .write_context import admit_preview, retain_preview


def reviewed_input(action, normalized):
    """The part of a source or groups confirmation its review binds: a source review leaves out the groups it asks
    to discard."""
    return (
        {key: value for key, value in normalized.items() if key != "discard_group_refs"}
        if action == "source_confirm"
        else normalized
    )


def _stage_preview_digest(action, state, normalized, prepared, affected_groups):
    payload: Dict[str, Any] = {
        "state": state,
        "input": reviewed_input(action, normalized),
        "affected_groups": affected_groups,
    }
    if action == "groups_confirm":
        payload["changes"] = prepared.auxiliary
    else:
        payload["created_groups"] = prepared.created_groups
    return preview_digest(payload)


def _project_affected_groups(action, prepared):
    if action != "source_confirm":
        return []
    affected_issues = cast(Dict[str, Any], prepared.affected_issues)
    return [project_group(group, affected_issues[group["group_id"]]) for group in prepared.affected]


@worded_read_endpoint("归属检查没有完成，工艺资料没有改动。请刷新重试；仍不行请联系维护人员，并告知下方编号。")
def process_stage_preview(ref):
    """Review a stage against ``source_stamp`` and/or ``expected_part_revision`` and retain in ``PreviewRegistry``."""
    body = read_process_json("归属检查", 4 * 1024 * 1024)
    if (
        not keys_conform(body, ("action", "input"), ("source_stamp", "expected_part_revision"))
        or body["action"] not in ("source_confirm", "groups_confirm")
        or ("source_stamp" not in body and "expected_part_revision" not in body)
    ):
        raise WorkbenchCommandRejected(
            "invalid_input", "提交的内容不完整或有多余项，归属没有保存。请刷新页面后重新点「保存归属并继续」。", 400
        )
    check_part_ref(ref)
    expected_stamp = None
    if "source_stamp" in body:
        expected_stamp = parse_source_stamp(
            body["source_stamp"],
            missing_message="归属检查缺少当前零件版本，请刷新页面后重新点「保存归属并继续」。",
        )
    expected_part_revision = None
    if "expected_part_revision" in body:
        expected_part_revision, _ = extract_expected_revision(
            body,
            "expected_part_revision",
            message="归属检查的零件版本格式不正确，请刷新页面后重新点「保存归属并继续」。",
        )
    now = current_snapshot_time()
    domain = WorkbenchProcessMutationService(g.db)
    action = body["action"]
    normalized = normalize_process_input(action, body["input"])
    with part_read(ref, expected_stamp=expected_stamp) as read:
        if expected_part_revision is not None and read.identity.revision != expected_part_revision:
            raise WorkbenchCommandRejected("stale_write", PROCESS_STALE)
        prepared = domain.prepare_review(action, normalized, read.identity, read.scope)
        affected_groups = _project_affected_groups(action, prepared)
        digest = _stage_preview_digest(action, read.state, normalized, prepared, affected_groups)
        preview_ref = retain_preview(
            STAGE_PREVIEW_SCOPE,
            target_identity=("part", ref, read.identity.revision),
            normalized_input={"action": action, "ref": ref, "input": reviewed_input(action, normalized)},
            preview_output_digest=digest,
        )
        data: Dict[str, Any] = {
            "part_ref": ref,
            "action": action,
            "preview_ref": preview_ref,
            "affected_groups": affected_groups,
            "capabilities": {"process." + action: True},
            "blocked_reasons": [],
        }
        if action == "groups_confirm":
            data["changes"] = prepared.auxiliary
        else:
            data["created_groups"] = prepared.created_groups
    return query_success(data, now)


def _admit_stage_preview_input(ref, action, raw_input):
    optional = ("discard_group_refs",) if action in ("route_confirm", "source_confirm") else ()
    if not keys_conform(raw_input, ("preview_ref",), optional):
        raise WorkbenchCommandRejected("invalid_input", PROCESS_INCOMPLETE, 400)
    preview_ref = opaque_ref(raw_input["preview_ref"], PROCESS_STALE)
    record = admit_preview(STAGE_PREVIEW_SCOPE, preview_ref, stale_message=PROCESS_STALE)
    retained = record.normalized_input
    if retained["action"] != action or retained["ref"] != ref:
        raise WorkbenchCommandRejected("stale_write", PROCESS_STALE)
    if action == "groups_confirm":
        return record, retained["input"]
    discarded = sorted(resource_refs(raw_input.get("discard_group_refs", []), allow_empty=True))
    if action == "route_confirm":
        return record, {"route": retained["route"], "discard_group_refs": discarded}
    return record, {**retained["input"], "discard_group_refs": discarded}


@api_endpoint
def process_stage_command(ref, action):
    """Execute one process stage: ``hours_confirm`` checks ``expected_part_revision`` (paradigm 1);
    ``route_confirm`` / ``source_confirm`` / ``groups_confirm`` resolve ``preview_ref`` and re-verify under lock
    (paradigm 3)."""
    if action not in ("route_confirm", "source_confirm", "hours_confirm", "groups_confirm"):
        raise WorkbenchCommandRejected("invalid_input", "这个操作入口不对，工艺资料没有改动。请刷新页面后重试。", 400)
    body = process_command_body("工艺保存", 4 * 1024 * 1024, incomplete=PROCESS_INCOMPLETE)
    domain = WorkbenchProcessMutationService(g.db)
    reader = WorkbenchProcessQueryService(g.db, current_app.logger, part_ref=ref)

    if action == "hours_confirm":
        expected_part_revision, clean_input = extract_expected_revision(
            body["input"],
            "expected_part_revision",
            message="工时保存缺少有效的零件版本信息，工艺资料还没有保存。请刷新页面后重试。",
        )
        normalized = normalize_process_input(action, clean_input)

        def guard():
            with reader.read_snapshot() as scope:
                identity = scope.resolve(ref)
                if identity.revision != expected_part_revision:
                    raise WorkbenchCommandRejected("stale_write", PROCESS_STALE)
                return domain.prepare_checked(action, normalized, identity, scope)

    else:
        record, normalized = _admit_stage_preview_input(ref, action, body["input"])

        def guard():
            with reader.read_snapshot() as scope:
                identity = scope.resolve(ref)
                if ("part", ref, identity.revision) != record.target_identity:
                    raise WorkbenchCommandRejected("stale_write", PROCESS_STALE)
                if action == "route_confirm":
                    prepared = domain.prepare_review(action, normalized, identity, scope)
                    if (
                        not prepared.changes.can_confirm
                        or preview_digest(route_ticket(scope, prepared.changes, normalized["route"]))
                        != record.preview_output_digest
                    ):
                        raise WorkbenchCommandRejected("stale_write", PROCESS_STALE)
                    return domain.admit(prepared, normalized)
                state = scope.state_fingerprint()
                prepared = domain.prepare_review(action, normalized, identity, scope)
                affected_groups = _project_affected_groups(action, prepared)
                if (
                    _stage_preview_digest(action, state, normalized, prepared, affected_groups)
                    != record.preview_output_digest
                ):
                    raise WorkbenchCommandRejected("stale_write", PROCESS_STALE)
                return domain.prepare_checked(action, normalized, identity, scope)

    outcome = WorkbenchCommandService(g.db, current_app.logger).execute(
        action="process." + action,
        guard=guard,
        mutate=lambda prepared: domain.apply_prepared(prepared, now=wall_clock(current_app)()),
    )
    return json_response(outcome)


def register_process_write_routes(bp):
    bp.add_url_rule("/api/workbench/v1/process/<ref>/stage-preview", view_func=process_stage_preview, methods=["POST"])
    bp.add_url_rule("/api/workbench/v1/process/<ref>/<action>", view_func=process_stage_command, methods=["POST"])
