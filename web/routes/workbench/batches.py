"""Independent batch route registration. Global mounting belongs to the host."""

import getpass
from typing import Any, Dict, Tuple

from flask import current_app, g

from core.models.workbench_batch import (
    SORTS,
    normalize_batch_input,
    normalize_operation_input,
    object_fields,
    public_ref,
)
from core.models.workbench_batch_material import normalize_material_changes
from core.models.workbench_batch_query import batch_scope
from core.models.workbench_command import WorkbenchCommandRejected, validate_request_key
from core.services.workbench.batch.bulk import WorkbenchBatchBulkService, normalize_bulk
from core.services.workbench.batch.facts import split_parent_id
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.operations import WorkbenchBatchOperationService
from core.services.workbench.batch.pinning import WorkbenchBatchPinService
from core.services.workbench.batch.quantity_split import WorkbenchQuantitySplitService, normalize_split
from core.services.workbench.batch.quantity_unsplit import WorkbenchQuantityUnsplitService, normalize_unsplit
from core.services.workbench.batch.queries import WorkbenchBatchQueryService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.batch.service import WorkbenchBatchService
from core.services.workbench.batch.template_generation import create_batches
from core.services.workbench.batch.withdraw import (
    WorkbenchBatchWithdrawService,
    locate_withdrawal,
    normalize_withdraw_input,
)
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.facts.source_revisions import batch_list_source_keys
from web.api_responses import json_response, query_success
from web.public_token_registry import preview_digest
from web.runtime_host import wall_clock

from .api_responses import api_endpoint
from .batch_context import BODY, STALE, load_preview, read_scope, retry_message, save_preview
from .batch_files import register_batch_file_routes
from .request_json import command_body, read_json_body, rejecter, single_value_arguments
from .request_params import current_snapshot_time, format_source_stamp, parse_source_stamp, verify_source_stamp
from .resource_action_context import extract_expected_revision

_SELECTION_STALE = "列表数据已更新，还没有全选。请点「刷新」后重新点「全选当前筛选」。"


def _list(query):
    reader = WorkbenchBatchQueryService(g.db, current_app.logger, as_of=current_snapshot_time())
    data, revisions = reader.read_page(query)
    stamp = format_source_stamp(revisions, batch_list_source_keys(query), material_day=reader.facts.material_day)
    return query_success(data, reader.as_of, source_stamp=stamp)


@api_endpoint
def batch_list():
    return _list(read_scope())


@api_endpoint
def batch_query():
    return _list(batch_scope(read_json_body(BODY)))


@api_endpoint
def batch_selection():
    query = batch_scope(read_json_body(BODY))
    raw_stamp = query["source_stamp"]
    expected = None if raw_stamp is None else parse_source_stamp(raw_stamp, missing_message=_SELECTION_STALE)
    keys = batch_list_source_keys(query)
    reader = WorkbenchBatchQueryService(g.db, current_app.logger, as_of=current_snapshot_time())
    day = reader.facts.material_day
    on_revisions = (
        None
        if expected is None
        else lambda revisions: verify_source_stamp(
            revisions, keys, expected, material_day=day, stale_message=_SELECTION_STALE
        )
    )
    data, revisions = reader.read_selection(query, on_revisions=on_revisions)
    stamp = format_source_stamp(revisions, keys, material_day=day)
    return query_success(data, reader.as_of, source_stamp=stamp)


@api_endpoint
def batch_detail(ref):
    single_value_arguments((), message="详情的查询条件不对，详情没有打开。请刷新页面后重新点开这一行。")
    ref = public_ref(ref)
    reader = WorkbenchBatchQueryService(g.db, current_app.logger, as_of=current_snapshot_time())
    with reader.facts.detached_read_snapshot(mode="single_template", target_ref=ref) as scope:
        data = reader.detail(scope, ref)
    return query_success(data, reader.as_of)


@api_endpoint
def batch_choices():
    """No argument reads the batch-creation catalog; any argument names one operation, by both its batch's and
    its own permanent refs."""
    incomplete = "请选择完整的批次及工序后再读取候选资源。"
    args = single_value_arguments({"batch_ref", "operation_ref"}, message=incomplete)
    if args and set(args) != {"batch_ref", "operation_ref"}:
        raise WorkbenchCommandRejected("invalid_input", incomplete, 400)
    reader = WorkbenchBatchQueryService(g.db, current_app.logger, as_of=current_snapshot_time())
    if not args:
        data = reader.choices_catalog()
    else:
        # Both refs are admitted before anything is read; the operation's membership is then looked up once.
        data = reader.operation_choices(public_ref(args["batch_ref"]), public_ref(args["operation_ref"]))
    return query_success(data, reader.as_of)


@api_endpoint
def batch_command(action, ref=None):
    body = command_body(BODY)
    reader = WorkbenchBatchQueryService(g.db, current_app.logger, as_of=current_snapshot_time())
    domain = WorkbenchBatchService(g.db, current_app.logger)
    expected_batch_revision = None
    expected_plan_version = None
    raw_input = body["input"]
    if action != "create":
        expected_batch_revision, raw_input = extract_expected_revision(
            raw_input,
            "expected_batch_revision",
            message="批次保存缺少有效的版本信息，还没有保存。请刷新页面后重新填写。",
        )
    if action == "withdraw":
        expected_plan_version, raw_input = extract_expected_revision(
            raw_input,
            "expected_plan_version",
            message="批次撤出缺少有效的计划版本信息，还没有保存。请刷新页面后重新填写。",
        )
    extra_refs = ()
    if action == "materials_update":
        normalized = normalize_material_changes(raw_input)
        extra_refs = tuple(item["material_ref"] for item in normalized["rows"])
    elif action == "withdraw":
        normalized = normalize_withdraw_input(raw_input)
    elif action == "operation_update":
        op_input = normalize_operation_input(raw_input)
        extra_refs = tuple(
            value for key, value in op_input["fields"].items() if key.endswith("_ref") and value is not None
        )
        normalized = op_input
    else:
        normalized = normalize_batch_input(action, raw_input)
    ref = None if action == "create" else public_ref(ref)
    mode = "single_create" if ref is None else "single_materials" if action == "materials_update" else "single_instance"

    def guard():
        scope = BatchFactScope(reader.facts, command=True, mode=mode, target_ref=ref, extra_refs=extra_refs)
        try:
            located = None
            if ref is not None:
                if action == "operation_update":
                    located = WorkbenchBatchOperationService(g.db).locate_update_target(
                        scope, ref, normalized["operation_ref"]
                    )
                    identity = scope.resolve(ref)
                    if identity.revision != expected_batch_revision:
                        raise WorkbenchCommandRejected("stale_write", STALE)
                elif action == "update":
                    located = domain.locate_write_target(scope, normalized, ref)
                    identity = scope.resolve(ref)
                    if identity.revision != expected_batch_revision:
                        raise WorkbenchCommandRejected("stale_write", STALE)
                elif action == "withdraw":
                    located = locate_withdrawal(scope, ref)
                    if located.batch_revision != expected_batch_revision or located.version != expected_plan_version:
                        raise WorkbenchCommandRejected("stale_write", STALE)
                else:
                    identity, _row = scope.batch_with_identity(ref)
                    if identity.revision != expected_batch_revision:
                        raise WorkbenchCommandRejected("stale_write", STALE)
            return scope, located
        except BaseException:
            scope.clear()
            raise

    def mutate(checked):
        scope, located = checked
        try:
            if action == "materials_update":
                return WorkbenchBatchMaterialService(g.db, current_app.logger).apply_normalized(scope, ref, normalized)
            if action == "withdraw":
                withdrawal = WorkbenchBatchWithdrawService(
                    g.db, clock=wall_clock(current_app), actor_provider=getpass.getuser
                )
                return withdrawal.apply(located, normalized, request_key=body["request_key"])
            if action == "operation_update":
                operations = WorkbenchBatchOperationService(g.db)
                return operations.apply_update(operations.prepare_update(scope, ref, normalized, located))
            if action == "create":
                return create_batches(domain, [domain.preparation(scope).prepare_create(normalized)])[0]
            change = domain.preparation(scope).prepare(action, normalized, ref, located=located)
            return domain.apply_prepared(change)
        finally:
            scope.clear()

    return json_response(
        WorkbenchCommandService(g.db, current_app.logger).execute(
            action="batch." + action,
            guard=guard,
            mutate=mutate,
        )
    )


def _preview_scope_mode(action, payload):
    if action == "sync_confirm":
        return "single_sync", None
    if action == "split_confirm":
        return "single_split", None
    if action == "unsplit_confirm":
        return "single_unsplit", None
    if payload["action"] == "copy":
        return "batch_copy", tuple(payload["refs"])
    if payload["action"] == "generate_operations":
        return "batch_generate", tuple(payload["refs"])
    return "batch_closure", tuple(payload["refs"])


def _batch_target_identity(scope, action, ref, payload):
    if action == "split_confirm":
        return ("batch", ref, scope.resolve(ref).revision)
    if action == "unsplit_confirm":
        facts = scope.load()
        child = scope.resolve(ref)
        parent_code = split_parent_id(child.entity_key, facts["BatchQuantitySplits"])
        parent_entry = (
            None
            if parent_code is None
            else next(
                (
                    item
                    for item in facts["WorkbenchEntityRefs"]
                    if item["active"] and item["kind"] == "batch" and item["entity_key"] == parent_code
                ),
                None,
            )
        )
        if parent_entry is None:
            raise WorkbenchCommandRejected("stale_write", retry_message(action, "预检之后资料有变化", payload))
        return ("unsplit", ref, child.revision, parent_entry["ref"], parent_entry["revision"])
    if action == "sync_confirm":
        facts = scope.load()
        identity, row = scope.batch_with_identity(ref)
        part_entry = next(
            (
                item
                for item in facts["WorkbenchEntityRefs"]
                if item["active"] and item["kind"] == "part" and item["entity_key"] == row["part_no"]
            ),
            None,
        )
        part_ref = None if part_entry is None else part_entry["ref"]
        part_rev = None if part_entry is None else part_entry["revision"]
        return ("batch_sync", ref, identity.revision, part_ref, part_rev)
    facts = scope.load()
    active_revs = {
        item["ref"]: item["revision"]
        for item in facts["WorkbenchEntityRefs"]
        if item["active"] and item["kind"] == "batch"
    }
    return ("batch_bulk", tuple(sorted((r, active_revs.get(r)) for r in payload["refs"])))


def _prepare_batch_preview(scope, action, ref, payload) -> Tuple[Dict[str, Any], Any]:
    if action == "split_confirm":
        split, preview_data = WorkbenchQuantitySplitService(g.db, current_app.logger).prepare_split(scope, ref, payload)
        return preview_data, split
    if action == "unsplit_confirm":
        unsplit, preview_data = WorkbenchQuantityUnsplitService(g.db, current_app.logger).prepare_unsplit(scope, ref)
        return preview_data, unsplit
    if action == "sync_confirm":
        return WorkbenchBatchOperationService(g.db).sync_preview_normalized(scope, ref, payload), None
    return WorkbenchBatchBulkService(g.db, current_app.logger).plan_normalized(scope, payload), None


@api_endpoint
def batch_preview(action, ref=None):
    if ref is not None:
        ref = public_ref(ref)
    body = read_json_body(BODY)
    object_fields(body, ("input",), ("input",))
    raw_input = body["input"]
    expected_revision = None
    if ref is not None:
        expected_revision, raw_input = extract_expected_revision(
            raw_input,
            "expected_batch_revision",
            message="批次预检缺少有效的版本信息，请刷新页面后重试。",
        )
    payload = (
        normalize_bulk(raw_input)
        if action == "bulk_confirm"
        else normalize_split(raw_input)
        if action == "split_confirm"
        else normalize_unsplit(raw_input)
        if action == "unsplit_confirm"
        else WorkbenchBatchOperationService.normalize_sync(raw_input)
    )
    mode, target_refs = _preview_scope_mode(action, payload)
    reader = WorkbenchBatchQueryService(g.db, current_app.logger, as_of=current_snapshot_time())

    with reader.facts.detached_read_snapshot(mode=mode, target_ref=ref, target_refs=target_refs) as scope:
        if ref is not None and scope.resolve(ref).revision != expected_revision:
            raise WorkbenchCommandRejected("stale_write", STALE)
        data, _ = _prepare_batch_preview(scope, action, ref, payload)
        # 只有能确认的预检才登记执行资格：不能确认的照常给出明细与原因，没有预检编号。
        preview_ref = None
        if data["can_confirm"]:
            target_identity = _batch_target_identity(scope, action, ref, payload)
            preview_ref = save_preview(action, ref, payload, target_identity=target_identity, preview_output=data)
        data.update(
            preview_ref=preview_ref,
            capabilities={"batch." + action: bool(data["can_confirm"])},
            blocked_reasons=[],
        )
    return query_success(data, reader.as_of)


@api_endpoint
def batch_facets():
    body = object_fields(read_json_body(BODY), ("scope", "field"), ("scope", "field"))
    query = batch_scope(body["scope"])
    if body["field"] not in SORTS:
        raise WorkbenchCommandRejected(
            "invalid_input", "要筛选的列不对，筛选没有变化。请点「刷新」后重新打开列筛选。", 400
        )
    filters = {key: values for key, values in query["column_filters"].items() if key != body["field"]}
    facet_query = {**query, "column_filters": filters}
    reader = WorkbenchBatchQueryService(g.db, current_app.logger, as_of=current_snapshot_time())
    data = reader.read_facets(facet_query, body["field"])
    return query_success(data, reader.as_of)


@api_endpoint
def batch_confirm(action, ref=None):
    if ref is not None:
        ref = public_ref(ref)
    body = command_body(BODY)
    normalized = object_fields(body["input"], ("preview_ref",), ("preview_ref",))
    token = normalized["preview_ref"]
    if not isinstance(token, str) or not token:
        raise WorkbenchCommandRejected("invalid_input", retry_message(action, "预检结果编号缺失"), 400)
    record = load_preview(token, action, ref)
    payload = record.normalized_input["input"]
    reader = WorkbenchBatchQueryService(g.db, current_app.logger, as_of=current_snapshot_time())

    def guard():
        mode, target_refs = _preview_scope_mode(action, payload)
        scope = BatchFactScope(
            reader.facts,
            command=True,
            mode=mode,
            target_ref=ref,
            target_refs=target_refs,
        )
        try:
            current_identity = _batch_target_identity(scope, action, ref, payload)
            if current_identity != record.target_identity:
                raise WorkbenchCommandRejected("stale_write", retry_message(action, "预检之后资料有变化", payload))
            current_data, prepared = _prepare_batch_preview(scope, action, ref, payload)
            if not current_data["can_confirm"] or preview_digest(current_data) != record.preview_output_digest:
                raise WorkbenchCommandRejected("stale_write", retry_message(action, "预检之后资料有变化", payload))
            return payload, scope, prepared
        except WorkbenchCommandRejected as exc:
            scope.clear()
            if exc.code == "entity_not_found":
                raise WorkbenchCommandRejected(
                    "stale_write", retry_message(action, "预检之后资料有变化", payload)
                ) from exc
            raise
        except BaseException:
            scope.clear()
            raise

    def mutate(checked):
        checked_payload, scope, prepared = checked
        try:
            if action == "split_confirm":
                return WorkbenchQuantitySplitService(g.db, current_app.logger).apply_split(ref, prepared)
            if action == "unsplit_confirm":
                return WorkbenchQuantityUnsplitService(g.db, current_app.logger).apply_unsplit(ref, prepared)
            if action == "bulk_confirm":
                return WorkbenchBatchBulkService(g.db, current_app.logger).apply_normalized(scope, checked_payload)
            return WorkbenchBatchOperationService(g.db).sync_normalized(scope, ref, checked_payload)
        finally:
            scope.clear()

    return json_response(
        WorkbenchCommandService(g.db, current_app.logger).execute(
            action="batch." + action,
            guard=guard,
            mutate=mutate,
        )
    )


def _pin_command_body():
    body = object_fields(read_json_body(BODY), ("request_key", "input"), ("request_key", "input"))
    if type(body["input"]) is not dict:
        rejecter(BODY.incomplete)()
    validate_request_key(body["request_key"])
    return body


@api_endpoint
def batch_pin(ref):
    body = _pin_command_body()
    service = WorkbenchBatchPinService(g.db, current_app.logger)
    return json_response(service.set_pin(ref, body["input"]))


@api_endpoint
def batch_bulk_pin():
    body = _pin_command_body()
    service = WorkbenchBatchPinService(g.db, current_app.logger)
    return json_response(service.bulk_set_pin(body["input"]))


@api_endpoint
def batch_pin_actions():
    body = read_json_body(BODY)
    service = WorkbenchBatchPinService(g.db, current_app.logger)
    return query_success(service.read_pin_actions(body), current_snapshot_time())


def register_batch_routes(bp):
    base = "/api/workbench/v1/entities/batch"
    for path, endpoint, method in (
        ("", batch_list, "GET"),
        ("/query", batch_query, "POST"),
        ("/selection", batch_selection, "POST"),
        ("/facets", batch_facets, "POST"),
        ("/choices", batch_choices, "GET"),
        ("/<ref>", batch_detail, "GET"),
    ):
        bp.add_url_rule(base + path, view_func=endpoint, methods=[method])
    bp.add_url_rule(
        base + "/create",
        endpoint="batch_create",
        view_func=batch_command,
        defaults={"action": "create"},
        methods=["POST"],
    )
    for action in ("update", "withdraw", "operation_update", "materials_update"):
        bp.add_url_rule(
            base + "/<ref>/" + action,
            endpoint="batch_" + action,
            view_func=batch_command,
            defaults={"action": action},
            methods=["POST"],
        )
    bp.add_url_rule(base + "/<ref>/pin", endpoint="batch_pin", view_func=batch_pin, methods=["POST"])
    bp.add_url_rule(base + "/bulk-pin", endpoint="batch_bulk_pin", view_func=batch_bulk_pin, methods=["POST"])
    bp.add_url_rule(base + "/pin-actions", endpoint="batch_pin_actions", view_func=batch_pin_actions, methods=["POST"])
    for name, path in (("bulk", ""), ("sync", "/<ref>"), ("split", "/<ref>"), ("unsplit", "/<ref>")):
        for suffix, func in (("preview", batch_preview), ("confirm", batch_confirm)):
            bp.add_url_rule(
                base + path + "/" + name + "-" + suffix,
                endpoint="batch_" + name + "_" + suffix,
                view_func=func,
                defaults={"action": name + "_confirm"},
                methods=["POST"],
            )
    register_batch_file_routes(bp)
