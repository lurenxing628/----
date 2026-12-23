"""Copy the explicit complete base."""

from dataclasses import replace
from datetime import datetime
from typing import Any, Dict, Mapping

from core.models.enums import OperationEffortBasis, RetentionReason, ScheduleBasisKind
from core.models.target_quantity import target_quantity
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_load_limits import MAX_WINDOW_OPERATIONS
from core.models.workbench_plan_reference import WorkbenchPlanReferenceError
from core.models.workbench_trial import issue, reject
from core.services.workbench.facts.candidate_projection import candidate_completeness
from core.services.workbench.facts.candidate_read_source import read_candidate_source
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.history_documents import frozen_segment_dicts
from core.services.workbench.facts.production_capture import official_baseline, scope_at_version
from core.services.workbench.facts.trial_origin import TrialOrigin, TrialSource
from core.services.workbench.facts.trial_source_candidate import CandidateTrialSource
from core.services.workbench.facts.trial_source_official import OfficialTrialSource, PublishedVersion
from core.services.workbench.plan.projection import project_official_plan
from core.services.workbench.run.preflight_facts import LivePreflightFacts
from core.shared.local_datetime import row_interval, us_to_datetime
from core.shared.refs import new_ref
from core.shared.stored_dates import stored_day
from data.repositories.schedule_version_archive_repo import VERSION_HEAD_FIELDS
from data.repositories.workbench_plan_identity_repo import WorkbenchPlanIdentityRepository

from .effort import preparation_dispositions, slot_operation_types
from .execution_anchors import attach_execution_anchors, resolve_execution_anchors
from .facts import project_live, read_live_context
from .materials import parse_trial_batch_ready_dates
from .source_publication import archived_external_judge, external_group, version_publication
from .topology import source_predecessors


def _published_resource_refs(raw_row) -> Dict[str, Any]:
    """An official plan row's machine and operator permanent refs as the version froze them (``Schedule.machine_ref`` /
    ``operator_ref``): an adopted task records each resource's id and ref together (``recorded_resource``), so the
    original arrangement keeps the resource it published, never one rebuilt under its code since."""
    return {kind: raw_row[kind + "_ref"] for kind in ("machine", "operator")}


def _archived_resource_refs(task, facts) -> Dict[str, Any]:
    """A candidate task's machine and operator permanent refs in its run archive (``GenerationFacts.entity_ref``): the
    task row names them by business key only."""
    return {
        kind: None if task[kind + "_id"] is None else facts.entity_ref(kind, task[kind + "_id"])
        for kind in ("machine", "operator")
    }


def _arrangement(arrangement, resource_refs, interval):
    start_dt, end_dt = interval
    start = start_dt.isoformat()
    result = {
        "start": start,
        "end": start if start_dt == end_dt else end_dt.isoformat(),
    }
    for kind in ("machine", "operator"):
        result[kind + "_id"] = arrangement[kind + "_id"]
        result[kind + "_ref"] = resource_refs[kind]
    return result


def _row(arrangement, op, batch, batch_ref, resource_refs, *, source_task_ref, source_row_ref, operation_ref, interval):
    current = _arrangement(arrangement, resource_refs, interval)
    return {
        "row_ref": new_ref(),
        "task_ref": new_ref(),
        "operation_ref": operation_ref,
        "source_task_ref": source_task_ref,
        "source_row_ref": source_row_ref,
        "current": current,
        "original": {
            "arrangement": current,
            "operation": op,
            "batch": batch,
            "batch_ref": batch_ref,
            "predecessor_operation_refs": [],
        },
    }


def _uncovered_issues(origin):
    """基础方案没覆盖的参与成员（``TrialOrigin.uncovered_refs``：参与本次试调、没有试调行也不留待料）所在的批次，各报
    一次：只挡这些批次的交付与采用，建稿前已退出本次试调的成员不算。"""
    batch_ids = sorted({origin.unarranged[ref]["batch"]["batch_id"] for ref in origin.uncovered_refs})
    return [
        dict(
            issue("trial_base_incomplete", "候选方案没有覆盖排产时的全部工序，没排上的工序也照样列出。"),
            batch_id=batch_id,
        )
        for batch_id in batch_ids
    ]


def _plan(facts: LivePreflightFacts, ref, latest):
    try:
        return _plan_capture(facts, ref, latest)
    except WorkbenchPlanReferenceError as exc:
        raise WorkbenchCommandRejected("entity_not_found", str(exc), 404) from exc


def _official_point_work(raw_row):
    """The point work of an official plan row the plan stored as a point event (``Schedule.is_point_event``)."""
    target_basis, _ = target_quantity(raw_row["piece_id"], raw_row["batch_quantity"])
    return {
        "operation": {
            "id": raw_row["op_id"],
            "piece_id": raw_row["piece_id"],
            "source": raw_row["source"],
            "setup_us": raw_row["setup_us"],
            "unit_us": raw_row["unit_us"],
        },
        "batch": {"quantity": raw_row["batch_quantity"]},
        "execution": {"target_quantity": raw_row["quantity"], "target_basis": target_basis},
    }


def _candidate_point_work(op, batch, execution):
    """The point work of a zero-length candidate task: the run proved it a point event when it published the
    candidate (``schedule_payload_contract``), so its operation, batch quantity and execution target are taken as
    the run archived them."""
    return {
        "operation": {key: op[key] for key in ("id", "piece_id", "source", "setup_us", "unit_us")},
        "batch": {"quantity": batch["quantity"]},
        "execution": {key: execution[key] for key in ("target_quantity", "target_basis")},
    }


def _formal_effort_source(efforts, schedule_rows):
    """The official version's admitted requirement ledger, kept in the trial source as it was saved."""
    types = {row["operation_ref"]: {"ref": row["op_type_ref"], "label": row["op_type_label"]} for row in schedule_rows}
    return {
        "operation_effort": (
            None
            if efforts is None
            else {"effort_basis": OperationEffortBasis.RUNTIME_REQUIREMENT_V1.value, "items": list(efforts.values())}
        ),
        "operation_types": types,
    }


def _version_batches(archive, retired, refs, live_batches, parts):
    """``(batch_ref, batch, part)`` by batch id of every batch of the version ``archive``, judged here once: a batch
    still under its permanent ref as the live tables hold it (a due date changed since counts), one deleted since as
    published: its frozen head (``VERSION_HEAD_FIELDS``) over its source archive's row, which keeps the other columns.
    The official trial source carries each retired deferred operation's batch as judged here (``retired_deferred``),
    so ``TrialOrigin`` takes it as is.

    未开工的批次撤出当前正式计划或已不在当前正式计划后，可以删除、改数量或重建工序；这些已退出成员如何读取见
    Batch 6 T1～T3。"""
    result = {}
    for batch_id, head in archive.batches.items():
        if refs.get(("batch", batch_id)) == head["batch_ref"]:
            batch = live_batches[batch_id]
            result[batch_id] = (head["batch_ref"], batch, parts[batch["part_no"]])
    for op, batch, part in retired.values():
        if op["batch_id"] not in result:
            head = archive.batches[op["batch_id"]]
            published = {**batch, **{key: head[key] for key in VERSION_HEAD_FIELDS}}
            result[op["batch_id"]] = (head["batch_ref"], published, part)
    return result


def _plan_capture(facts: LivePreflightFacts, ref, latest: Mapping[str, Any]):
    conn, capture = facts.conn, facts.capture
    # 所选计划就是这次已读出的最新正式计划（``latest``）时直接用它的版本；历史正式计划按计划编号定点取版本号，
    # 不再另查最新正式版本。
    if ref == latest["plan_ref"]:
        version = latest["version"]
    else:
        version = WorkbenchPlanIdentityRepository(conn).fetch_plan_version(ref)
    # 只读这一版与当前正式版本的活跃闭包。先按两个版本绑定，读这一版自己的归档（版本表只按版本读）；闭包按
    # extra_versions 已并入这一版批次头里身份仍有效的批次，再按读到的批次头的批次号并入已删除批次的编号，让同号重建
    # 的新批次也进闭包：回读（stored_trial_scope）与归档（scoped_archive）都按来源批次的批次号并入它，建稿、归档与
    # 回读读同一份活库批次闭包。批次相关的表都在第二次绑定之后才读。第一次只是为窄读先行的中间绑定（只绑捕获），
    # 第二次是最终闭包（``LivePreflightFacts.bind_scope``，同时按最新正式头注入台账的当前正式计划）。
    versions = scope_at_version(conn, latest, extra_versions=(version,))
    capture.bind_scope(versions)
    # 这一版的计划头行取捕获自己读的那一行：头行文档按版本惰性解码缓存一次，冻结分段与排程归档读自
    # version_archive_scope；同版建稿时与随后的正式基准（official_baseline）共用同一份，发布来源也读这一行。
    history = next(row for row in capture.table("ScheduleHistory") if row["version"] == version)
    documents = capture.history_documents(history)
    # 原安排、批次与待料工序都按这一版自己的归档（铁律①）：仍是现场同一永久身份的取现场原样，之后已删除或被替换
    # 的取来源存档的原样，只读不能改，不参与本次试调（TrialOrigin.bind_admission）。
    archive = capture.version_archive_scope(version)
    facts.bind_scope(replace(versions, batch_ids=versions.batch_ids | frozenset(archive.batches)))
    operations = capture.index("BatchOperations", "id")
    refs = capture.entity_refs
    live_op_ids = capture.operation_ids_by_ref
    schedule_rows = sorted(archive.rows, key=lambda row: (row["start_us"], row["id"]))
    deferred_refs = sorted(archive.deferred)
    published = version_publication(conn, history)
    retired = published.members(
        [
            op_ref
            for op_ref in [*(row["operation_ref"] for row in schedule_rows), *deferred_refs]
            if op_ref not in live_op_ids
        ]
    )
    batches = _version_batches(
        archive, retired, refs, capture.index("Batches", "batch_id"), capture.index("Parts", "part_no")
    )
    result = []
    frozen_segments = frozen_segment_dicts(archive.frozen_segments)
    for raw_row in schedule_rows:
        op_ref = raw_row["operation_ref"]
        op = operations[live_op_ids[op_ref]] if op_ref in live_op_ids else retired[op_ref][0]
        batch_ref, batch, part = batches[raw_row["batch_id"]]
        result.append(
            _row(
                raw_row,
                op,
                batch,
                batch_ref,
                _published_resource_refs(raw_row),
                source_task_ref=raw_row["task_ref"],
                source_row_ref=raw_row["task_ref"],
                operation_ref=op_ref,
                interval=row_interval(raw_row),
            )
        )
        orig = result[-1]["original"]
        orig["part"] = part
        orig["quantity"] = raw_row["quantity"]
        orig["source_basis_kind"] = raw_row["basis_kind"]
        orig["source_retention_reason"] = raw_row["retention_reason"]
        if raw_row["basis_kind"] != ScheduleBasisKind.EXECUTION_SEED.value and op_ref in frozen_segments:
            orig["source_frozen_segments"] = frozen_segments[op_ref]
        if raw_row["pause_ref"] is not None:
            orig["source_pause_ref"] = raw_row["pause_ref"]
        if raw_row["first_actual_start_us"] is not None:
            orig["source_first_actual_start"] = us_to_datetime(raw_row["first_actual_start_us"]).isoformat()
        if raw_row["exit_report_ref"] is not None:
            orig["source_exit_report_ref"] = raw_row["exit_report_ref"]
        if raw_row["is_point_event"] == 1:
            orig["point_work"] = _official_point_work(raw_row)
    # 仍有效的待料工序按准入闭包读；之后已删除或被替换的留来源存档的原样与所在批次。
    retired_deferred = []
    for op_ref in deferred_refs:
        if op_ref in retired:
            operation = retired[op_ref][0]
            batch_ref, batch, _part = batches[operation["batch_id"]]
            retired_deferred.append(
                {"operation_ref": op_ref, "operation": operation, "batch_ref": batch_ref, "batch": batch}
            )
    runtime = _formal_effort_source(documents.operation_effort, schedule_rows)
    suppliers = {
        raw_row["operation_ref"]: {"ref": raw_row["supplier_ref"], "label": raw_row["supplier_label"]}
        for raw_row in schedule_rows
    }
    return (
        result,
        OfficialTrialSource.of(
            {
                "identity": project_official_plan(ref, version, is_current_official=version == latest["version"]),
                **runtime,
                "suppliers": suppliers,
                "material_policy": documents.material_policy,
                "batch_heads": {
                    head["batch_ref"]: {key: head[key] for key in ("batch_id", *VERSION_HEAD_FIELDS)}
                    for head in archive.batches.values()
                },
                "deferred_operation_refs": deferred_refs,
                "deferred_reasons": {op_ref: archive.deferred[op_ref]["reason"] for op_ref in deferred_refs},
                "retired_deferred": retired_deferred,
            },
            PublishedVersion(schedule_rows, lambda: frozen_segments),
        ),
        published,
    )


def _date_issues(rows, delivery_batches, batch_ready_dates):
    """各行批次的交期按它显示的批次头（``TrialOrigin.delivery_batches``）判，可开工日期按原工作判。"""
    due_invalid: Dict[str, bool] = {}
    issues = []
    for row in rows:
        batch_ref, batch_id = row["original"]["batch_ref"], row["original"]["batch"]["batch_id"]
        if batch_ref not in due_invalid:
            due_value = delivery_batches[batch_ref]["due_date"]
            due_invalid[batch_ref] = due_value is not None and stored_day(due_value) is None
        if due_invalid[batch_ref]:
            issues.append(
                dict(
                    issue(
                        "trial_base_date_invalid",
                        "原批次交期或可开工日期无效；保留原值，不能正式采用。",
                        row["task_ref"],
                    ),
                    field="due_date",
                )
            )
        if batch_ready_dates[batch_id].invalid:
            issues.append(
                dict(
                    issue(
                        "trial_base_date_invalid",
                        "原批次交期或可开工日期无效；保留原值，不能正式采用。",
                        row["task_ref"],
                    ),
                    field="ready_date",
                )
            )
    return issues


#: 候选任务行已保存的保留原因（``facts/retention``）里由区间来源决定的两种，各对应它的区间来源；其余都是计划行。
_SOURCE_BASIS_KINDS = {
    RetentionReason.REPORT_PROTECTED.value: ScheduleBasisKind.EXECUTION_SEED.value,
    RetentionReason.GROUP_DERIVED.value: ScheduleBasisKind.GROUP_ACTUAL_DERIVED.value,
}


def _candidate(conn, ref):
    store = CandidateStore(conn)
    with store.snapshot():
        source = read_candidate_source(store, ref)
        run, candidate, facts = source.run, source.candidate, source.facts
        candidate_effort = source.receipt.operation_effort_for(ref)
        result = []
        for item in source.raw_tasks:
            op = source.prepared_tasks[item["row_ref"]]
            batch = facts.related("Batches", op["batch_id"])
            interval = source.task_intervals[item["row_ref"]]
            op_ref = item["operation_ref"]
            result.append(
                _row(
                    item,
                    op,
                    batch,
                    facts.entity_ref("batch", op["batch_id"]),
                    _archived_resource_refs(item, facts),
                    source_task_ref=None,
                    source_row_ref=item["row_ref"],
                    operation_ref=op_ref,
                    interval=interval,
                )
            )
            orig = result[-1]["original"]
            if interval[0] == interval[1]:
                orig["point_work"] = _candidate_point_work(op, batch, facts.execution[op_ref])
            orig["part"] = facts.related("Parts", batch["part_no"])
            orig["source_basis_kind"] = _SOURCE_BASIS_KINDS.get(
                item["retention_reason"], ScheduleBasisKind.PLANNED.value
            )
            orig["source_retention_reason"] = item["retention_reason"]
        scope = source.disposition
        completeness = candidate_completeness(
            candidate, scope, scheduled_op_ids=source.scheduled_op_ids, closed_out_ids=source.closed_out_op_ids
        )
        display_name = candidate["artifact"]["label"]
        # A candidate's tasks carry their operations' own types: what the run recorded is what each slot holds.
        types = slot_operation_types(result, facts.entity_refs, facts.tables["OpTypes"])
        document = {
            "run_ref": run["run_ref"],
            "identity": {
                "candidate_ref": ref,
                "kind": "candidate",
                "display_name": display_name,
                "completeness": completeness,
            },
            "operation_effort": candidate_effort,
            "operation_types": types,
        }
        return result, CandidateTrialSource(document, source.saved_run)


def prepare_base(facts: LivePreflightFacts, intent, *, root, latest: Mapping[str, Any], evaluated_at: datetime):
    """Read a new draft's base in ``facts``, the caller's managed live read (``LivePreflightFacts.open``) over this
    transaction's capture for it (``new_draft_capture``): a rejection here (an empty or oversized base) leaves that
    read sealed with no write stamp. ``latest`` is the newest official plan head
    (``WorkbenchActiveScopeRepository.latest_official_head``) the caller already read in this transaction; the base's
    live closure and identity read it instead of querying it again."""
    conn, capture = facts.conn, facts.capture
    key, ref = next(iter(root.items()))
    # 两种来源都先给捕获绑定最终活跃闭包（每个读快照只绑一次，台账的当前正式计划随它注入）；之后有效工序身份都读捕获的
    # 同一份索引（``operation_ids_by_ref``）。
    if key == "plan_ref":
        rows, source, published = _plan(facts, ref, latest)
    else:
        rows, source = _candidate(conn, ref)
        # 候选来源的外协原分组都按它自己的运行归档核对，不另读发布来源。
        published = None
        # 建稿、归档（scoped_archive）与回读（stored_trial_scope）读同一份活库批次闭包：所选批次按归档里的业务编号
        # 并入（仍有效的批次就是这个编号），旧批次删除后同码重建时照样读到它；身份、结案成员与采用准入仍按永久编号核对。
        facts.bind_scope(
            scope_at_version(
                conn,
                latest,
                extra_batch_ids=(source.facts.batch_id(batch_ref) for batch_ref in source.settings["batch_refs"]),
            )
        )
    if not rows:
        reject("trial_base_empty", "基础方案没有真实任务行，未从摘要重造任务。")
    if len(rows) > MAX_WINDOW_OPERATIONS:
        reject("query_too_large", f"完整基础范围超过{MAX_WINDOW_OPERATIONS}条，未按可见范围截断。", 413)
    origin = TrialOrigin(rows, capture=capture, source=source)
    live = project_live(
        read_live_context(facts, origin, baseline=official_baseline(capture), evaluated_at=evaluated_at)
    )
    # 建稿当次的结案判定随准入冻结：之后给批次补的工序、改的报工不改写这份草稿的结案成员。准入的执行范围连同这次台账
    # 读到的工序行一起绑定：捕获只绑了试调闭包，范围外报工的工序行只在台账读里。
    # 准入输入只保留来源与显示范围（不含草稿显示名 name），确保自动预检后填写草稿名不令写票失效。
    admission = {
        "input": {"base": intent["base"], "scope": intent["scope"]},
        "source": source.document,
        "baseline": live["baseline"],
        "execution": live["execution"],
        "closed_out_batch_ids": sorted(live["closed_out_trial_batch_ids"]),
        "derivation": None,
    }
    # 哪些来源成员参与本次试调在这里一次判定；之后的基础问题不看已退出的成员，它们只作只读背景、不阻断其余工序。
    # 准入执行范围的实绩分段本事务已从台账投影解析过（``execution_reported``），建稿当次的投影直接按编号读 ``.segments``。
    origin.bind_admission(
        admission,
        execution_operation=live["execution_operations"].__getitem__,
        execution_reported=live["execution_reported"],
    )
    # 参与批次随准入落盘：采用早门只定点读它与这一版撤出表求交，同版撤批不必先读草稿行与整份准入。
    admission["participating_batch_refs"] = sorted(origin.participating_batch_refs)
    source.record_slot_operation_types(
        lambda: slot_operation_types(
            (row for row in rows if row["operation_ref"] in origin.participating_refs),
            capture.entity_refs,
            capture.index("OpTypes", "op_type_id"),
        )
    )
    batch_ready_dates = parse_trial_batch_ready_dates(rows)
    issues = _uncovered_issues(origin) + _date_issues(
        (row for row in rows if row["operation_ref"] not in origin.exited_refs),
        origin.delivery_batches,
        batch_ready_dates,
    )
    # 原前后关系只在来源的全部成员里找（正式计划来源是这一版归档里的成员）。
    source_preds = _predecessors(rows, origin, issues)
    admission["base_issues"] = issues
    _attach_original_context(rows, origin, live, published)
    resolved_anchors = resolve_execution_anchors(rows, live)
    attach_execution_anchors(rows, resolved_anchors.anchors)
    # 重放前底稿的准备处置随准入落盘：行之后退出本次有效范围时冻结在这份底稿，暂停余段的槽数量只在建稿这次核对里有。
    admission["preparation_dispositions"] = preparation_dispositions(rows, resolved_anchors.dispositions)
    return admission, rows, live, resolved_anchors, batch_ready_dates, source_preds


def _original_external_judge(source: TrialSource, live):
    """试调基准外协工序的冻结周期记录核对（含合并外协段的供应商），成立返回 ``(已核对的记录行, None)``，
    不成立返回 ``(None, 问题)``。候选基准按它保存的工作关系核对（``archived_external_judge``）；正式基准取这次事务
    排产检查的同一份结论（``PreflightChecks.external_context``）。"""
    if isinstance(source, CandidateTrialSource):
        return archived_external_judge(source.facts)
    return live["preflight_facts"].checks().external_context


def _attach_original_context(rows, origin, live, published):
    """每行的建稿时执行快照、任务展示目标量/整批量与原外协分组。正式计划来源里建稿前已退出本次试调（已删除、被替换或
    已撤出）的行保留该版发布目标量（``Schedule.quantity``）与发布批次头整批量（``batch_heads``），外协原分组取这一版
    发布来源归档里的（``published.external_groups``），不按当前活表核对；其余行取 ``original["execution"]["target_quantity"]``
    与 ``original["batch"]["quantity"]``，外协工序照常按 ``_original_external_judge`` 核对。"""
    original_execution = origin.source_execution
    exited_refs = origin.exited_refs
    batch_heads = origin.source.document["batch_heads"] if isinstance(origin.source, OfficialTrialSource) else None
    external = []
    for row in rows:
        op_ref = row["operation_ref"]
        original = row["original"]
        original["execution"] = original_execution[op_ref]
        if batch_heads is not None and op_ref in exited_refs:
            original["batch_quantity"] = batch_heads[original["batch_ref"]]["quantity"]
        else:
            original["quantity"] = original["execution"]["target_quantity"]
            original["batch_quantity"] = original["batch"]["quantity"]
        original["external_group"] = None
        if original["operation"]["source"] == "external":
            external.append(row)
    archived = (
        {}
        if published is None
        else published.external_groups(
            [row["operation_ref"] for row in external if row["operation_ref"] in origin.exit_reasons]
        )
    )
    checked = []
    for row in external:
        if row["operation_ref"] in archived:
            row["original"]["external_group"] = archived[row["operation_ref"]]
        else:
            checked.append(row)
    # 判定器要读排产检查或运行归档的外协记录，还有外协行要核对时才构造。
    if checked:
        judge = _original_external_judge(origin.source, live)
        for row in checked:
            original = row["original"]
            original["external_group"] = external_group(judge, original["operation"], original["batch"]["part_no"])


def _predecessors(rows, origin, issues):
    """Fill each row's original predecessors from ``topology.source_predecessors`` and append split-batch problems."""
    previous, problems = source_predecessors(origin)
    issues.extend(problems)
    for row in rows:
        key = row["original"]["operation"]["id"]
        if key in previous:
            row["original"]["predecessor_operation_refs"] = previous[key]
    return previous
