"""Explicit coordinator registration only; ordinary candidate GETs stay read-only."""

from flask import current_app, g

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_run_job import validate_run_ref
from core.services.workbench.run.candidate_adoption import WorkbenchRunCandidateAdoptionService
from core.shared.key_sets import keys_conform
from web.api_responses import json_response, query_success
from web.public_token_registry import PreviewRecord, get_preview_registry, preview_digest
from web.runtime_host import wall_clock

from .api_responses import api_endpoint
from .request_json import BodyTexts, command_body, opaque_ref, read_json_body, rejecter
from .request_params import current_snapshot_time

_PREVIEW_SCOPE = "scheduling.candidate.adopt"
_REJECTED = "提交的内容不完整或有多余项，还没有采用。请刷新页面后重新点「确认正式采用」。"
_STALE = "本页数据已过期，还没有采用。请刷新页面后重新点「确认正式采用」。"
_BODY = BodyTexts(transport=_REJECTED, malformed=_REJECTED, incomplete=_REJECTED)


def _service(clock):
    return WorkbenchRunCandidateAdoptionService(
        g.db,
        integration_enabled=current_app.config.get("WORKBENCH_CANDIDATE_ADOPTION_ENABLED"),
        clock=clock,
    )


@api_endpoint
def run_candidate_adopt_preview(candidate_ref):
    if not keys_conform(read_json_body(_BODY), ()):
        rejecter(_REJECTED)()
    as_of = current_snapshot_time()
    data = _service(lambda: as_of).preview(candidate_ref)
    if data["validation"]["can_adopt"]:
        preview_ref = get_preview_registry(current_app).register(
            PreviewRecord(
                scope=_PREVIEW_SCOPE,
                target_identity=candidate_ref,
                normalized_input={
                    "candidate_ref": candidate_ref,
                    "run_ref": data["run_ref"],
                    "baseline_ref": data["baseline"]["plan_ref"],
                    "baseline_version": data["baseline"]["version"],
                },
                preview_output_digest=preview_digest(data),
            )
        )
        data = {**data, "preview_ref": preview_ref}
    else:
        data = {**data, "preview_ref": None}
    return query_success(data, as_of)


@api_endpoint
def run_candidate_adopt(candidate_ref):
    body = command_body(_BODY)
    validate_run_ref(candidate_ref)
    raw_input = body["input"]
    if type(raw_input) is not dict or "preview_ref" not in raw_input:
        rejecter(_REJECTED)()
    preview_ref = opaque_ref(raw_input["preview_ref"], _STALE)
    registry = get_preview_registry(current_app)
    record = registry.resolve(_PREVIEW_SCOPE, preview_ref, stale_message=_STALE)
    if record.target_identity != candidate_ref:
        raise WorkbenchCommandRejected("stale_write", _STALE)
    user_input = {key: value for key, value in raw_input.items() if key != "preview_ref"}

    def _confirm_preview() -> None:
        registry.resolve(_PREVIEW_SCOPE, preview_ref, stale_message=_STALE)

    result = _service(wall_clock(current_app)).adopt(
        candidate_ref,
        body["request_key"],
        user_input,
        expected_snapshot=record.normalized_input,
        expected_preview_digest=record.preview_output_digest,
        confirm_in_lock=_confirm_preview,
    )
    return json_response(result)


def register_run_candidate_adoption_routes(bp):
    base = "/api/workbench/v1/scheduling/candidates/<candidate_ref>"
    bp.add_url_rule(base + "/adopt-preview", view_func=run_candidate_adopt_preview, methods=["POST"])
    bp.add_url_rule(base + "/adopt", view_func=run_candidate_adopt, methods=["POST"])
