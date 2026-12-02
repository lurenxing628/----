"""Explicit scenario adoption routes, using the existing managed adoption gate."""

from flask import current_app, g

from core.models.workbench_command import SHAPE_REJECTED
from core.shared.key_sets import keys_conform
from web.api_responses import json_response, query_success
from web.runtime_host import wall_clock

from .api_responses import api_endpoint
from .read_context import current_snapshot_time, unbound_snapshot
from .request_json import BodyTexts, command_body, read_json_body, rejecter
from .write_context import admit_write_context, issue_write_context


def _service():
    from core.services.workbench.trial.adoption import WorkbenchTrialAdoptionService

    return WorkbenchTrialAdoptionService(g.db,
        integration_enabled=current_app.config.get("WORKBENCH_CANDIDATE_ADOPTION_ENABLED") is True,
        context_factory=issue_write_context, context_admitter=admit_write_context,
        clock=wall_clock(current_app))


_UNREADABLE = "提交的内容格式不正确，试调方案还没有采用。请刷新页面后重新点「确认正式采用」。"
_BODY = BodyTexts(transport=_UNREADABLE, malformed=_UNREADABLE, incomplete=SHAPE_REJECTED)


@api_endpoint
def trial_adopt_preview(scenario_ref):
    if not keys_conform(read_json_body(_BODY), ()):
        rejecter(SHAPE_REJECTED)()
    as_of = current_snapshot_time()
    data = _service().preview(scenario_ref)
    return query_success(data, unbound_snapshot(as_of))


@api_endpoint
def trial_adopt(scenario_ref):
    value = command_body(_BODY, stale="本页数据已过期，试调方案还没有采用。请刷新页面后重新点「确认正式采用」。")
    return json_response(_service().adopt(scenario_ref, value["write_token"], value["request_key"], value["input"]))


def register_trial_adoption_routes(bp):
    base = "/api/workbench/v1/trial/scenarios/<scenario_ref>"
    bp.add_url_rule(base + "/adopt-preview", view_func=trial_adopt_preview, methods=["POST"])
    bp.add_url_rule(base + "/adopt", view_func=trial_adopt, methods=["POST"])
