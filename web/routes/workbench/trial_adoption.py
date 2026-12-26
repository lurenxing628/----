"""Explicit scenario adoption routes, using the existing managed adoption gate."""

from flask import current_app, g

from core.models.workbench_command import SHAPE_REJECTED
from core.models.workbench_trial import expected_revision_input
from core.services.workbench.trial.adoption import (
    WorkbenchTrialAdoptionService,
    WorkbenchTrialSaveAndAdoptService,
    read_trial_scenario_adoption,
)
from core.shared.key_sets import keys_conform
from web.api_responses import json_response, query_success
from web.runtime_host import wall_clock

from .api_responses import api_endpoint
from .read_context import current_snapshot_time, unbound_snapshot
from .request_json import BodyTexts, command_body, read_json_body, rejecter, single_value_arguments
from .write_context import admit_write_context, issue_write_context


def _service(clock):
    return WorkbenchTrialAdoptionService(
        g.db,
        integration_enabled=current_app.config.get("WORKBENCH_CANDIDATE_ADOPTION_ENABLED"),
        context_factory=issue_write_context,
        context_admitter=admit_write_context,
        clock=clock,
    )


def _save_and_adopt_service(clock):
    return WorkbenchTrialSaveAndAdoptService(
        g.db,
        integration_enabled=current_app.config.get("WORKBENCH_CANDIDATE_ADOPTION_ENABLED"),
        context_factory=issue_write_context,
        context_admitter=admit_write_context,
        clock=clock,
    )


_UNREADABLE = "提交的内容格式不正确，本次操作未生效。请刷新页面后重试。"
_BODY = BodyTexts(transport=_UNREADABLE, malformed=_UNREADABLE, incomplete=SHAPE_REJECTED)


@api_endpoint
def trial_adoption_read(scenario_ref):
    single_value_arguments((), message="采用记录查询不支持附加筛选参数，请刷新页面后重试。")
    as_of = current_snapshot_time()
    return query_success(read_trial_scenario_adoption(g.db, scenario_ref), unbound_snapshot(as_of))


@api_endpoint
def trial_adopt_preview(scenario_ref):
    if not keys_conform(read_json_body(_BODY), ()):
        rejecter(SHAPE_REJECTED)()
    as_of = current_snapshot_time()
    data = _service(lambda: as_of).preview(scenario_ref)
    return query_success(data, unbound_snapshot(as_of))


@api_endpoint
def trial_adopt(scenario_ref):
    value = command_body(_BODY, stale="本页数据已过期，试调方案尚未采用。请刷新页面后重新点「确认正式采用」。")
    return json_response(
        _service(wall_clock(current_app)).adopt(
            scenario_ref, value["write_token"], value["request_key"], value["input"]
        )
    )


@api_endpoint
def trial_save_and_adopt_preview(draft_ref):
    expected_revision = expected_revision_input(read_json_body(_BODY))
    as_of = current_snapshot_time()
    data = _save_and_adopt_service(lambda: as_of).preview_save_and_adopt(draft_ref, expected_revision=expected_revision)
    return query_success(data, unbound_snapshot(as_of))


@api_endpoint
def trial_save_and_adopt(draft_ref):
    value = command_body(_BODY, stale="本页数据已过期，试调方案尚未保存或采用。请刷新页面后重新点「确认保存并采用」。")
    return json_response(
        _save_and_adopt_service(wall_clock(current_app)).save_and_adopt(
            draft_ref, value["write_token"], value["request_key"], value["input"]
        )
    )


def register_trial_adoption_routes(bp):
    base = "/api/workbench/v1/trial/scenarios/<scenario_ref>"
    bp.add_url_rule(base + "/adoption", view_func=trial_adoption_read, methods=["GET"])
    bp.add_url_rule(base + "/adopt-preview", view_func=trial_adopt_preview, methods=["POST"])
    bp.add_url_rule(base + "/adopt", view_func=trial_adopt, methods=["POST"])
    draft_base = "/api/workbench/v1/trial/drafts/<draft_ref>"
    bp.add_url_rule(draft_base + "/save-and-adopt-preview", view_func=trial_save_and_adopt_preview, methods=["POST"])
    bp.add_url_rule(draft_base + "/save-and-adopt", view_func=trial_save_and_adopt, methods=["POST"])
