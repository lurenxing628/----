"""Coordinator hook only; JSON trial commands never register or publish a plan."""

import re

from flask import current_app, g, request

from core.models.content import content_text
from core.models.workbench_command import SHAPE_REJECTED
from core.models.workbench_trial import reference, reject
from core.models.workbench_trial_catalog import TrialCatalogScope
from core.services.workbench import messages
from core.services.workbench.command_prefetch import run_with_stamp_retry
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.trial.catalog import WorkbenchTrialCatalogService
from core.services.workbench.trial.facts import trial_source_state
from core.services.workbench.trial.scenario_view import scenario_view
from core.shared.key_sets import keys_conform
from web.api_responses import json_response, query_success
from web.runtime_host import wall_clock

from .api_responses import api_endpoint
from .read_context import (
    bind_read_snapshot,
    current_snapshot_time,
    read_snapshot_time,
    rebind_read_snapshot,
    resolve_read_snapshot,
    unbound_snapshot,
)
from .request_json import BodyTexts, command_body, read_json_body, rejecter, single_value_arguments
from .write_context import admit_write_context, issue_write_context


def _service(clock):
    from core.services.workbench.trial.service import WorkbenchTrialService

    return WorkbenchTrialService(
        g.db,
        context_factory=issue_write_context,
        context_admitter=admit_write_context,
        clock=clock,
    )


def _service_at(as_of):
    return _service(lambda: as_of)


def _command_service():
    return _service(wall_clock(current_app))


_UNREADABLE = "提交的内容格式不正确，试调还没有保存。请刷新页面后重新填写。"
_BODY = BodyTexts(transport=_UNREADABLE, malformed=_UNREADABLE, incomplete=SHAPE_REJECTED)


def _command():
    return command_body(_BODY, stale="本页数据已过期，试调还没有保存。请刷新页面后重新填写。")


def _draft_state():
    # 试调草稿读票只绑生产输入与试调记录，不含 run_jobs：受理新排产不令读票失效。
    state = trial_source_state(g.db)
    return state, {"revisions": state}


def _scenario_state(header):
    return None, {
        "scenario_ref": header["scenario_ref"],
        "draft_ref": header["draft_ref"],
        "revision": header["revision"],
    }


def _query(scope, *, precheck, bind_state, load, project):
    """One short read transaction: ``precheck(service)`` (the entity header), ``bind_state(header)`` producing
    ``(state, fingerprint)`` bound or checked as the read snapshot before any heavy read, then ``load(service, header,
    state)`` reading the rest; ``project(service, loaded)`` builds the view after the transaction ends. A late read of
    the projection that finds the database moved past that transaction reads and projects once more
    (``run_with_stamp_retry``)."""
    allowed = {"snapshot_ref"}
    single_value_arguments(allowed, message=messages.STALE)
    token = request.args.get("snapshot_ref")
    as_of, binding = read_snapshot_time(token)
    service = _service_at(as_of)

    def read_once():
        with candidate_read_snapshot(g.db):
            checked = precheck(service)
            state, fingerprint = bind_state(checked)
            snapshot = bind_read_snapshot(scope, content_text(fingerprint), token, as_of=as_of, binding=binding)
            loaded = load(service, checked, state)
        return project(service, loaded), snapshot

    data, snapshot = run_with_stamp_retry(read_once)
    return query_success(data, snapshot)


@api_endpoint
def trial_create_preview():
    body = read_json_body(_BODY)
    as_of = current_snapshot_time()
    # 预检的读快照由 preview_create 自己持有；创建预检不续读，创建时由写令牌核对预检时的数据没变。
    data = _service_at(as_of).preview_create(body)
    return query_success(data, unbound_snapshot(as_of))


@api_endpoint
def trial_create():
    value = _command()
    return json_response(_command_service().create(value["input"], value["write_token"], value["request_key"]))


@api_endpoint
def trial_read(draft_ref):
    reference(draft_ref)
    return _query(
        {"kind": "trial_draft", "draft_ref": draft_ref},
        precheck=lambda service: service.require_draft_header(draft_ref),
        bind_state=lambda _header: _draft_state(),
        load=lambda service, header, state: service.load_draft(draft_ref, header=header, source_state=state),
        project=lambda service, loaded: service.draft(loaded),
    )


@api_endpoint
def trial_change(draft_ref):
    value = _command()
    return json_response(
        _command_service().change(draft_ref, value["input"], value["write_token"], value["request_key"])
    )


@api_endpoint
def trial_save(draft_ref):
    value = _command()
    return json_response(_command_service().save(draft_ref, value["input"], value["write_token"], value["request_key"]))


@api_endpoint
def trial_discard(draft_ref):
    value = _command()
    return json_response(
        _command_service().discard(draft_ref, value["input"], value["write_token"], value["request_key"])
    )


@api_endpoint
def trial_refresh_preview(draft_ref):
    if not keys_conform(read_json_body(_BODY), ()):
        rejecter(SHAPE_REJECTED)()
    as_of = current_snapshot_time()
    data = _service_at(as_of).preview_refresh(draft_ref)
    return query_success(data, unbound_snapshot(as_of))


@api_endpoint
def trial_refresh(draft_ref):
    value = _command()
    return json_response(
        _command_service().refresh(draft_ref, value["input"], value["write_token"], value["request_key"])
    )


@api_endpoint
def trial_scenario(scenario_ref):
    return _query(
        {"kind": "trial_scenario", "scenario_ref": scenario_ref},
        precheck=lambda service: service.require_scenario_scalar_header(scenario_ref),
        bind_state=lambda header: _scenario_state(header),
        load=lambda service, header, _state: service.load_scenario(header=header),
        project=lambda _service, loaded: scenario_view(loaded),
    )


def _catalog(collection):
    allowed = {"page", "size", "status", "base_kind", "base_ref", "snapshot_ref"}
    if collection == "scenarios":
        allowed.add("draft_ref")
    single_value_arguments(
        allowed, message="试调列表的筛选条件有重复或不支持的项，当前筛选没有变化。请刷新页面后重新选择。"
    )
    numbers = {}
    for key, default in (("page", "1"), ("size", "20")):
        raw = request.args.get(key, default)
        if re.fullmatch(r"[1-9][0-9]{0,5}", raw) is None:
            reject("invalid_input", "页码或每页数量填写不对，列表没有变化。请回到第 1 页重新查询。", 400)
        numbers[key] = int(raw)
    scope = TrialCatalogScope(
        collection,
        status=request.args.get("status", "all"),
        base_kind=request.args.get("base_kind"),
        base_ref=request.args.get("base_ref"),
        draft_ref=request.args.get("draft_ref"),
        **numbers,
    )
    token = request.args.get("snapshot_ref")
    service = WorkbenchTrialCatalogService(g.db)
    if token is not None:
        binding = resolve_read_snapshot(token)
        data, snapshot = service.catalog(
            scope,
            bind_snapshot=lambda read_scope, content: rebind_read_snapshot(read_scope, content, token, binding=binding),
            continuation=True,
        )
    else:
        as_of = current_snapshot_time()
        data, snapshot = service.catalog(
            scope,
            bind_snapshot=lambda read_scope, content: bind_read_snapshot(read_scope, content, None, as_of=as_of),
        )
    return query_success(data, snapshot)


@api_endpoint
def trial_drafts():
    return _catalog("drafts")


@api_endpoint
def trial_scenarios():
    return _catalog("scenarios")


def register_trial_routes(bp):
    base = "/api/workbench/v1/trial"
    for suffix, function, methods in (
        ("/drafts", trial_drafts, ["GET"]),
        ("/scenarios", trial_scenarios, ["GET"]),
        ("/drafts/preview", trial_create_preview, ["POST"]),
        ("/drafts", trial_create, ["POST"]),
        ("/drafts/<draft_ref>", trial_read, ["GET"]),
        ("/drafts/<draft_ref>/change", trial_change, ["POST"]),
        ("/drafts/<draft_ref>/save", trial_save, ["POST"]),
        ("/drafts/<draft_ref>/discard", trial_discard, ["POST"]),
        ("/drafts/<draft_ref>/refresh-preview", trial_refresh_preview, ["POST"]),
        ("/drafts/<draft_ref>/refresh", trial_refresh, ["POST"]),
        ("/scenarios/<scenario_ref>", trial_scenario, ["GET"]),
    ):
        bp.add_url_rule(base + suffix, view_func=function, methods=methods)
