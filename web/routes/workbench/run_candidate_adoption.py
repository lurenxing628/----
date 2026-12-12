"""Explicit coordinator registration only; ordinary candidate GETs stay read-only."""

from flask import current_app, g

from core.shared.key_sets import keys_conform
from web.api_responses import json_response, query_success
from web.runtime_host import wall_clock

from .api_responses import api_endpoint
from .read_context import current_snapshot_time, unbound_snapshot
from .request_json import BodyTexts, command_body, read_json_body, rejecter
from .write_context import admit_write_context, issue_write_context


def _service(clock):
    from core.services.workbench.run.candidate_adoption import WorkbenchRunCandidateAdoptionService

    return WorkbenchRunCandidateAdoptionService(
        g.db,
        integration_enabled=current_app.config.get("WORKBENCH_CANDIDATE_ADOPTION_ENABLED"),
        context_factory=issue_write_context,
        context_admitter=admit_write_context,
        clock=clock,
    )


_REJECTED = "提交的内容不完整或有多余项，还没有采用。请刷新页面后重新点「确认正式采用」。"
_BODY = BodyTexts(transport=_REJECTED, malformed=_REJECTED, incomplete=_REJECTED)


@api_endpoint
def run_candidate_adopt_preview(candidate_ref):
    if not keys_conform(read_json_body(_BODY), ()):
        rejecter(_REJECTED)()
    as_of = current_snapshot_time()
    data = _service(lambda: as_of).preview(candidate_ref)
    return query_success(data, unbound_snapshot(as_of))


@api_endpoint
def run_candidate_adopt(candidate_ref):
    value = command_body(_BODY, stale="本页数据已过期，还没有采用。请刷新页面后重新点「确认正式采用」。")
    result = _service(wall_clock(current_app)).adopt(
        candidate_ref, value["write_token"], value["request_key"], value["input"]
    )
    return json_response(result)


def register_run_candidate_adoption_routes(bp):
    base = "/api/workbench/v1/scheduling/candidates/<candidate_ref>"
    bp.add_url_rule(base + "/adopt-preview", view_func=run_candidate_adopt_preview, methods=["POST"])
    bp.add_url_rule(base + "/adopt", view_func=run_candidate_adopt, methods=["POST"])
