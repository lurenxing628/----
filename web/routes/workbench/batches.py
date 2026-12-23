"""Independent batch route registration. Global mounting belongs to the host."""

import getpass

from flask import current_app, g

from core.models.workbench_batch import (
    SORTS,
    normalize_batch_input,
    normalize_operation_input,
    object_fields,
    public_ref,
)
from core.models.workbench_batch_material import normalize_material_changes
from core.models.workbench_batch_query import batch_scope, snapshot_scope
from core.models.workbench_command import WorkbenchCommandRejected, validate_request_key
from core.services.workbench.batch.bulk import WorkbenchBatchBulkService, normalize_bulk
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
from web.api_responses import json_response, query_success
from web.runtime_host import wall_clock

from .api_responses import api_endpoint
from .batch_context import BODY, STALE, admit_preview, read_scope, retry_hint, retry_message, save_preview
from .batch_files import register_batch_file_routes
from .read_context import bind_read_snapshot, current_snapshot_time, rebind_read_snapshot, unbound_snapshot
from .request_json import command_body, read_json_body, rejecter, single_value_arguments
from .write_context import admit_write_context, issue_write_context, preview_write_context

COLLECTION = "batch:create"


def entity_context(entity, state):
    """详情的写票：读取侧已按批次门禁给出能力与阻断原因，这里只为可用的动作签票。"""
    policy = entity["write_context"]
    allowed = [action for action, available in policy["capabilities"].items() if available]
    context = issue_write_context(entity["ref"], allowed, state)
    context.update(policy)
    entity["write_context"] = context
    return entity


def _list(query):
    reader = WorkbenchBatchQueryService(g.db, current_app.logger, as_of=current_snapshot_time())
    snapshot = None

    def bind(fingerprint):
        nonlocal snapshot
        snapshot = bind_read_snapshot(snapshot_scope(query), fingerprint, query.get("snapshot_ref"), as_of=reader.as_of)

    data, fingerprint = reader.read_page(query, bind=bind)
    data["create_context"] = issue_write_context(COLLECTION, ["batch.create"], fingerprint)
    return query_success(data, snapshot)


@api_endpoint
def batch_list():
    return _list(read_scope())


@api_endpoint
def batch_query():
    return _list(batch_scope(read_json_body(BODY)))


@api_endpoint
def batch_selection():
    query = batch_scope(read_json_body(BODY))
    if not query.get("snapshot_ref"):
        raise WorkbenchCommandRejected(
            "invalid_input", "数据已更新，还没有全选。请点「刷新」后重新点「全选当前筛选」。", 400
        )
    reader = WorkbenchBatchQueryService(g.db, current_app.logger, as_of=current_snapshot_time())
    snapshot = None

    def bind(fingerprint):
        nonlocal snapshot
        snapshot = bind_read_snapshot(snapshot_scope(query), fingerprint, query["snapshot_ref"], as_of=reader.as_of)

    data, _ = reader.read_selection(query, bind=bind)
    return query_success(data, snapshot)


@api_endpoint
def batch_detail(ref):
    args = single_value_arguments(
        {"snapshot_ref"}, message="详情的查询条件不对，详情没有打开。请刷新页面后重新点开这一行。"
    )
    ref = public_ref(ref)
    token = args.get("snapshot_ref")
    reader = WorkbenchBatchQueryService(g.db, current_app.logger, as_of=current_snapshot_time())
    snapshot = None

    def rebind(fingerprint):
        nonlocal snapshot
        snapshot = rebind_read_snapshot({"kind": "batch", "ref": ref}, fingerprint, token)

    with reader.facts.detached_read_snapshot(
        bind=rebind if token is not None else None,
        mode="single_template",
        target_ref=ref,
    ) as scope:
        detail_entity = reader.detail(scope, ref)
        fingerprint = scope.fingerprint()
        if snapshot is None:
            snapshot = bind_read_snapshot({"kind": "batch", "ref": ref}, fingerprint, as_of=reader.as_of)
        data = entity_context(detail_entity, fingerprint)
    return query_success(data, snapshot)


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
    # 候选资源只供填表选择，不续读；保存时由写令牌核对批次与资源。
    return query_success(data, unbound_snapshot(reader.as_of))


@api_endpoint
def batch_command(action, ref=None):
    body = command_body(BODY, stale=STALE)
    reader = WorkbenchBatchQueryService(g.db, current_app.logger, as_of=current_snapshot_time())
    domain = WorkbenchBatchService(g.db, current_app.logger)
    extra_refs = ()
    if action == "materials_update":
        normalized = normalize_material_changes(body["input"])
    elif action == "withdraw":
        normalized = normalize_withdraw_input(body["input"])
    elif action == "operation_update":
        op_input = normalize_operation_input(body["input"])
        extra_refs = tuple(
            value for key, value in op_input["fields"].items() if key.endswith("_ref") and value is not None
        )
        normalized = op_input
    else:
        normalized = normalize_batch_input(action, body["input"])
    ref = None if action == "create" else public_ref(ref)
    subject = COLLECTION if ref is None else ref
    mode = "single_create" if ref is None else "single_instance"

    def guard(ticket):
        scope = BatchFactScope(reader.facts, command=True, mode=mode, target_ref=ref, extra_refs=extra_refs)
        try:
            located = None
            if ref is not None:
                if action == "operation_update":
                    located = WorkbenchBatchOperationService(g.db).locate_update_target(
                        scope, ref, normalized["operation_ref"]
                    )
                elif action == "update":
                    located = domain.locate_write_target(scope, normalized, ref)
                elif action == "withdraw":
                    located = locate_withdrawal(scope, ref)
                else:
                    scope.resolve(ref)
            ticket.confirm(scope.fingerprint())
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
            request_key=body["request_key"],
            action="batch." + action,
            context_ref=subject,
            normalized_input=normalized,
            admit_ticket=lambda: admit_write_context(body["write_token"], subject, "batch." + action),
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


@api_endpoint
def batch_preview(action, ref=None):
    if ref is not None:
        ref = public_ref(ref)
    body = read_json_body(BODY)
    required = ("input", "snapshot_ref", "scope") if action == "bulk_confirm" else ("input", "snapshot_ref")
    object_fields(body, required, required)
    if not isinstance(body["snapshot_ref"], str) or not body["snapshot_ref"]:
        raise WorkbenchCommandRejected(
            "invalid_input", "数据已更新，还没有保存。请刷新页面后" + retry_hint(action, body["input"]) + "。", 400
        )
    payload = (
        normalize_bulk(body["input"])
        if action == "bulk_confirm"
        else normalize_split(body["input"])
        if action == "split_confirm"
        else normalize_unsplit(body["input"])
        if action == "unsplit_confirm"
        else WorkbenchBatchOperationService.normalize_sync(body["input"])
    )
    query = batch_scope(body["scope"]) if action == "bulk_confirm" else None
    mode, target_refs = _preview_scope_mode(action, payload)
    reader = WorkbenchBatchQueryService(g.db, current_app.logger, as_of=current_snapshot_time())

    def bind(fingerprint):
        if action in ("sync_confirm", "split_confirm", "unsplit_confirm"):
            bind_read_snapshot({"kind": "batch", "ref": ref}, fingerprint, body["snapshot_ref"], as_of=reader.as_of)
        else:
            bind_read_snapshot(snapshot_scope(query), fingerprint, body["snapshot_ref"], as_of=reader.as_of)

    with reader.facts.detached_read_snapshot(bind=bind, mode=mode, target_ref=ref, target_refs=target_refs) as scope:
        if action == "split_confirm":
            data = WorkbenchQuantitySplitService(g.db, current_app.logger).plan_normalized(scope, ref, payload)
        elif action == "unsplit_confirm":
            data = WorkbenchQuantityUnsplitService(g.db, current_app.logger).plan(scope, ref)
        elif action == "sync_confirm":
            data = WorkbenchBatchOperationService(g.db).sync_preview_normalized(scope, ref, payload)
        else:
            data = WorkbenchBatchBulkService(g.db, current_app.logger).plan_normalized(scope, payload)
        # 只有能确认的预检才登记执行资格：不能确认的照常给出明细与原因，没有预检编号、有效期与写票。
        data.update(preview_ref=None, expires_at=None, write_context=None)
        if data["can_confirm"]:
            preview, expires_at = save_preview(action, ref, payload, scope.fingerprint(), with_expiry=True)
            data.update(
                preview_ref=preview,
                expires_at=expires_at,
                write_context=preview_write_context(preview, expires_at, ["batch." + action]),
            )
    return query_success(data, unbound_snapshot(reader.as_of))


@api_endpoint
def batch_facets():
    body = object_fields(read_json_body(BODY), ("scope", "field"), ("scope", "field"))
    query = batch_scope(body["scope"])
    if body["field"] not in SORTS or not query.get("snapshot_ref"):
        raise WorkbenchCommandRejected(
            "invalid_input", "要筛选的列不对或数据已更新，筛选没有变化。请点「刷新」后重新打开列筛选。", 400
        )
    filters = {key: values for key, values in query["column_filters"].items() if key != body["field"]}
    facet_query = {**query, "column_filters": filters}
    reader = WorkbenchBatchQueryService(g.db, current_app.logger, as_of=current_snapshot_time())
    snapshot = None

    def bind(fingerprint):
        nonlocal snapshot
        snapshot = bind_read_snapshot(snapshot_scope(query), fingerprint, query["snapshot_ref"], as_of=reader.as_of)

    data, _ = reader.read_facets(facet_query, body["field"], bind=bind)
    return query_success(data, snapshot)


@api_endpoint
def batch_confirm(action, ref=None):
    body = command_body(BODY, stale=STALE)
    normalized = object_fields(body["input"], ("preview_ref",), ("preview_ref",))
    token = normalized["preview_ref"]
    if not isinstance(token, str) or not token:
        raise WorkbenchCommandRejected("invalid_input", retry_message(action, "预检结果编号缺失"), 400)
    reader = WorkbenchBatchQueryService(g.db, current_app.logger, as_of=current_snapshot_time())

    def guard(ticket):
        binding = ticket.confirm_live()
        payload = binding["input"]
        mode, target_refs = _preview_scope_mode(action, payload)
        scope = BatchFactScope(
            reader.facts,
            command=True,
            mode=mode,
            target_ref=ref,
            target_refs=target_refs,
        )
        try:
            if binding["fingerprint"] != scope.fingerprint():
                raise WorkbenchCommandRejected("stale_write", retry_message(action, "预检之后资料有变化", payload))
            return payload, scope
        except BaseException:
            scope.clear()
            raise

    def mutate(checked):
        payload, scope = checked
        try:
            if action == "split_confirm":
                return WorkbenchQuantitySplitService(g.db, current_app.logger).apply_normalized(scope, ref, payload)
            if action == "unsplit_confirm":
                return WorkbenchQuantityUnsplitService(g.db, current_app.logger).apply(scope, ref)
            if action == "bulk_confirm":
                return WorkbenchBatchBulkService(g.db, current_app.logger).apply_normalized(scope, payload)
            return WorkbenchBatchOperationService(g.db).sync_normalized(scope, ref, payload)
        finally:
            scope.clear()

    return json_response(
        WorkbenchCommandService(g.db, current_app.logger).execute(
            request_key=body["request_key"],
            action="batch." + action,
            context_ref=ref or token,
            normalized_input=normalized,
            admit_ticket=lambda: admit_preview(token, action, ref, body["write_token"]),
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
    return json_response(service.set_pin(ref, body["input"], request_key=body["request_key"]))


@api_endpoint
def batch_bulk_pin():
    body = _pin_command_body()
    service = WorkbenchBatchPinService(g.db, current_app.logger)
    return json_response(service.bulk_set_pin(body["input"], request_key=body["request_key"]))


@api_endpoint
def batch_pin_actions():
    body = read_json_body(BODY)
    service = WorkbenchBatchPinService(g.db, current_app.logger)
    return query_success(service.read_pin_actions(body), unbound_snapshot(current_snapshot_time()))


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
