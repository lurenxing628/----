"""Complete paginated cohorts use bounded ledger reads in one snapshot."""

from core.models.content import content_text
from core.services.workbench.execution.field_workspace import FieldWorkspaceService
from core.services.workbench.execution.field_workspace_scope import normalize_scope
from tests.workbench.execution_ledger_support import ledger_case as ledger_fixture  # noqa: F401
from tests.workbench.plan_catalog_support import update_schedule_rows


def three_operations(case):
    second, third = case.op("OP2", seq=2), case.op("OP3", seq=3)
    case.plan(2, [case.op_id, second, third])
    return case.op_id, second, third


def test_bounded_cohort_matches_single_load_with_revisions_voids_and_legacy(ledger_case, monkeypatch):
    from core.services.execution import ledger_reader
    from core.services.execution.ledger_reader import ReportEventLimit, project_loaded_fact_map
    from core.services.execution.projection import correction_view, history_view
    from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository

    case = ledger_case
    ids = three_operations(case)
    case.command("create", case.task(2, ids[0]), case.values(3))
    second = case.command("create", case.task(2, ids[1]), case.values(1))["data"]["rows"][0]
    case.command("correct", second["report_ref"], {"original_revision_ref": second["revision_ref"],
                 "reason": "Checked operation counter", "remark": "Corrected evidence"})
    third = case.command("create", case.task(2, ids[2]), case.values(0))["data"]["rows"][0]
    case.command("report_void", third["report_ref"], {"original_revision_ref": third["revision_ref"],
                 "reason": "Duplicate empty report", "declared_operator": "Foreman"})
    tasks = [case.task(2, op) for op in ids]
    headers = case.ledger.repo.task_headers(tasks)
    refs = [headers[task]["operation_ref"] for task in tasks]
    reads, clocks = [], []
    original_read, original_clock = WorkbenchExecutionRepository.reports, case.ledger.current_plan_provider

    def reports(repo, selected, limit):
        reads.append(list(selected))
        return original_read(repo, selected, limit)

    def current(conn):
        clocks.append(True)
        return original_clock(conn)

    monkeypatch.setattr(WorkbenchExecutionRepository, "reports", reports)
    monkeypatch.setattr(case.ledger, "current_plan_provider", current)
    monkeypatch.setattr(ledger_reader, "MAX_OPERATIONS", 2)
    comparison_refs = {headers[task]["operation_ref"]: task for task in tasks}
    with case.ledger.read_snapshot() as scope:
        facts = case.ledger.load(scope, refs + refs[:1], comparison_task_refs=comparison_refs)
        projected = list(project_loaded_fact_map(facts).by_ref.values())
        assert list(facts["operations"]) == refs
        assert [len(group) for group in reads] == [2, 1]
        assert len(clocks) == 1
    with case.ledger.read_snapshot() as scope:
        window = case.ledger.workspace_window(scope, refs, comparison_task_refs=comparison_refs, include_history=True,
                                              event_limit=ReportEventLimit(100, "too many", effective_reports=False))
    # 读快照里只装事实和资源身份；投影在快照外做，只投有效报工和它们的更正链，不构造已撤销报工。
    workspace = window.project()
    assert workspace["projections"] == {row.operation_ref: correction_view(row, facts["reports"].get(row.operation_ref, {}))
                                        for row in projected}
    assert all("voided_reports" not in row for row in workspace["projections"].values())
    assert [len(group) for group in reads[2:]] == [2, 1]
    monkeypatch.setattr(ledger_reader, "MAX_OPERATIONS", 10000)
    with case.ledger.read_snapshot() as scope:
        single = case.ledger.load(scope, refs, comparison_task_refs=comparison_refs)
        expected = list(project_loaded_fact_map(single).by_ref.values())
    # 带历史的装载与只读有效报工的装载同形：全量装载的 active_loaded 是空集、active_reports 是空表。
    assert facts["active_loaded"] == single["active_loaded"] == set() and facts["active_reports"] == {}
    assert facts["effective_paused"] == single["effective_paused"] == set()
    assert (
        content_text({**facts, "active_loaded": None, "effective_paused": None})
        == content_text({**single, "active_loaded": None, "effective_paused": None})
    )
    assert [row.to_dict() for row in projected] == [row.to_dict() for row in expected]
    assert len(workspace["projections"][refs[1]]["reports"][0]["correction_history"]) == 2
    assert len(history_view(projected[2], facts["reports"][refs[2]], facts["voids"])["voided_reports"]) == 1


def _voided_and_corrected(case):
    ids = three_operations(case)
    case.command("create", case.task(2, ids[0]), case.values(3))
    second = case.command("create", case.task(2, ids[1]), case.values(1))["data"]["rows"][0]
    case.command("correct", second["report_ref"], {"original_revision_ref": second["revision_ref"],
                 "reason": "核对计数", "remark": "已核对"})
    third = case.command("create", case.task(2, ids[2]), case.values(0))["data"]["rows"][0]
    case.command("report_void", third["report_ref"], {"original_revision_ref": third["revision_ref"],
                 "reason": "重复的空报工", "declared_operator": "班组长"})
    headers = case.ledger.repo.task_headers([case.task(2, op) for op in ids])
    return [headers[case.task(2, op)]["operation_ref"] for op in ids]


_TOO_MANY = "这个范围里的报工和更正记录太多，一次读不完，没有生成结果。请缩小计划完工日期范围后重试。"


def test_window_event_budget_counts_revisions_and_void_events_before_projecting(ledger_case, monkeypatch):
    import pytest

    from core.models.workbench_command import WorkbenchCommandRejected
    from core.services.execution.ledger_reader import ReportEventLimit
    from core.services.workbench.execution import ledger as ledger_module

    case = ledger_case
    refs = _voided_and_corrected(case)

    def window(include_history, limit, *, effective_reports=False):
        with case.ledger.read_snapshot() as scope:
            loaded = case.ledger.workspace_window(
                scope, refs, include_history=include_history,
                event_limit=ReportEventLimit(limit, _TOO_MANY, effective_reports=effective_reports))
        return loaded.project()

    # 带历史读入的事件：有效报工的 1 + 2 条修订、已撤销报工的 1 条修订，再加它独立的 1 条撤销记录；
    # 只读有效报工时按存下的修订数计 3 条；按有效报工条数计 2 条。
    assert (len(window(True, 5)["projections"]) == len(window(False, 3)["projections"])
            == len(window(False, 2, effective_reports=True)["projections"]) == 3)
    monkeypatch.setattr(ledger_module, "project_loaded_operation",
                        lambda *_, **__: pytest.fail("超出上限要在投影之前拒绝"))
    # 带历史时上限 4 只差那条撤销记录：撤销事件也算进上限。按有效报工计数只用于不带历史的装载（实际甘特）。
    for include_history, limit, effective in ((True, 4, False), (False, 2, False), (False, 1, True)):
        with pytest.raises(WorkbenchCommandRejected) as error:
            window(include_history, limit, effective_reports=effective)
        assert (error.value.code, error.value.status, str(error.value)) == ("query_too_large", 413, _TOO_MANY)


def test_chunked_cohort_stops_at_the_chunk_that_passes_the_event_limit(ledger_case, monkeypatch):
    import pytest

    from core.models.workbench_command import WorkbenchCommandRejected
    from core.services.execution import ledger_reader
    from core.services.execution.ledger_reader import ReportEventLimit
    from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository

    case = ledger_case
    refs = _voided_and_corrected(case)
    reads, limits, original = [], [], WorkbenchExecutionRepository.reports

    def reports(repo, selected, limit):
        reads.append(list(selected))
        limits.append(limit)
        return original(repo, selected, limit)

    monkeypatch.setattr(WorkbenchExecutionRepository, "reports", reports)
    monkeypatch.setattr(ledger_reader, "MAX_OPERATIONS", 1)
    # 每块一道工序：第一块 1 条修订，第二块只剩 1 条额度，读到第 2 条修订就停下拒绝，第三块（含撤销）不再读。
    with case.ledger.read_snapshot() as scope:
        with pytest.raises(WorkbenchCommandRejected) as error:
            case.ledger.load(scope, refs,
                             event_limit=ReportEventLimit(2, _TOO_MANY, effective_reports=False))
    assert (error.value.code, error.value.status, str(error.value)) == ("query_too_large", 413, _TOO_MANY)
    assert reads == [refs[:1], refs[1:2]]
    # 每块的读取上限是前面各块用剩的额度，不是整块的 50000 行。
    assert limits == [2, 1]
    # 只差最后一块的独立撤销记录也拦：三块累计 4 条修订加 1 条撤销记录，上限 4 在第三块读完时拒绝。
    reads.clear()
    limits.clear()
    with case.ledger.read_snapshot() as scope:
        with pytest.raises(WorkbenchCommandRejected):
            case.ledger.load(scope, refs, event_limit=ReportEventLimit(4, _TOO_MANY, effective_reports=False))
    assert reads == [refs[:1], refs[1:2], refs[2:]]
    assert limits == [4, 3, 1]
    with case.ledger.read_snapshot() as scope:
        loaded = case.ledger.load(scope, refs, event_limit=ReportEventLimit(5, _TOO_MANY, effective_reports=False))
    assert list(loaded["operations"]) == refs


def test_chunked_active_cohort_reads_each_chunk_within_the_remaining_report_budget(ledger_case, monkeypatch):
    import pytest

    from core.models.workbench_command import WorkbenchCommandRejected
    from core.models.workbench_execution_input import MAX_FACT_ROWS
    from core.services.execution import ledger_reader
    from core.services.execution.ledger_reader import ReportEventLimit
    from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository

    case = ledger_case
    refs = _voided_and_corrected(case)
    calls, original = [], WorkbenchExecutionRepository.active_reports

    def active_reports(repo, selected, limit):
        result, count = original(repo, selected, limit)
        calls.append((limit, count))
        return result, count

    monkeypatch.setattr(WorkbenchExecutionRepository, "active_reports", active_reports)
    monkeypatch.setattr(ledger_reader, "MAX_OPERATIONS", 1)
    # 实际甘特按有效报工计数：前两道各 1 条有效报工，第三道的报工已撤销。上限 1 时第二块只剩 0 条额度，
    # 读到它那 1 条就拒绝，不再读第三块。
    with case.ledger.read_snapshot() as scope:
        with pytest.raises(WorkbenchCommandRejected) as error:
            case.ledger.load(scope, refs, include_history=False,
                                  event_limit=ReportEventLimit(1, _TOO_MANY, effective_reports=True))
    assert str(error.value) == _TOO_MANY
    assert calls == [(1, 1), (0, 1)]
    # 没有报工上限的读取（现场分页、看板等）每块照旧按单次读取上限读。
    calls.clear()
    with case.ledger.read_snapshot() as scope:
        loaded = case.ledger.load(scope, refs, include_history=False)
    assert [limit for limit, _ in calls] == [MAX_FACT_ROWS] * 3
    assert sum(len(rows) for rows in loaded["active_reports"].values()) == 2


def test_large_cohort_plan_task_map_reads_do_not_grow_with_chunks(ledger_case, monkeypatch):
    from core.services.execution import ledger_reader
    from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository
    from tests.workbench.execution_ledger_support import publish_official_plan

    case = ledger_case
    selected = list(three_operations(case)) + [case.op(f"OP{seq}", seq=seq) for seq in range(4, 8)]
    other = case.op("UNSELECTED", seq=8)
    all_ops = selected + [other]
    publish_official_plan(
        case.conn,
        3,
        [
            {
                "op_id": op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": f"2026-09-09T{8 + idx:02d}:00:00",
                "end_time": f"2026-09-09T{9 + idx:02d}:00:00",
            }
            for idx, op_id in enumerate(all_ops)
        ],
    )
    case.conn.commit()
    tasks = [case.task(3, op) for op in all_ops]
    headers = case.ledger.repo.task_headers(tasks)
    refs = [headers[task]["operation_ref"] for task in tasks[:-1]]
    monkeypatch.setattr(ledger_reader, "MAX_OPERATIONS", 2)

    comparison_map = {headers[task]["operation_ref"]: task for task in tasks[:-1]}
    orig_in_use = WorkbenchExecutionRepository.in_use_task_rows
    in_use_calls = []

    def tracked_in_use(repo, missing_refs, plan_ref):
        rows = orig_in_use(repo, missing_refs, plan_ref)
        in_use_calls.append((list(missing_refs), [row["operation_ref"] for row in rows]))
        return rows

    monkeypatch.setattr(WorkbenchExecutionRepository, "in_use_task_rows", tracked_in_use)

    def read_cohort(cohort, *, comparison=None):
        in_use_calls.clear()
        with case.ledger.read_snapshot() as scope:
            loaded = case.ledger.load(scope, cohort, comparison_task_refs=comparison)
        return loaded, list(in_use_calls)

    # 3 道工序分 2 块、7 道工序分 4 块：整组预取只查 1 次仓储，且仓储精确只返回本次未命中工序（不混入第 8 道未选工序）。
    small_loaded, small_calls = read_cohort(refs[:3], comparison=comparison_map)
    assert set(small_loaded["current_tasks"]) == set(small_loaded["comparison_tasks"]) == set(refs[:3])
    assert len(small_calls) == 1
    assert set(small_calls[0][0]) == set(small_calls[0][1]) == set(refs[:3]) and len(small_calls[0][1]) == 3

    large_loaded, large_calls = read_cohort(refs, comparison=comparison_map)
    assert set(large_loaded["current_tasks"]) == set(large_loaded["comparison_tasks"]) == set(refs)
    assert len(large_calls) == 1
    assert set(large_calls[0][0]) == set(large_calls[0][1]) == set(refs) and len(large_calls[0][1]) == 7

    # 不传对照计划时没有对照任务，同样只返回所请求的 2 道工序。
    fresh_loaded, fresh_calls = read_cohort(refs[:2])
    assert set(fresh_loaded["current_tasks"]) == set(refs[:2]) and fresh_loaded["comparison_tasks"] == {}
    assert len(fresh_calls) == 1
    assert set(fresh_calls[0][0]) == set(fresh_calls[0][1]) == set(refs[:2]) and len(fresh_calls[0][1]) == 2


def test_field_visible_finish_dates_narrow_before_ledger_and_keep_inclusive_days(ledger_case, monkeypatch):
    import pytest

    from core.services.execution import ledger_reader
    from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository

    case = ledger_case
    ids = three_operations(case)
    for op, day in zip(ids, (1, 2, 3)):
        update_schedule_rows(
            case.conn, 2, where="op_id = ?", params=(op,),
            start_time=f"2026-01-{day:02d}T08:00:00", end_time=f"2026-01-{day:02d}T10:00:00",
        )
    reads, original = [], WorkbenchExecutionRepository.active_reports

    def active_reports(repo, refs, limit):
        reads.append(list(refs))
        return original(repo, refs, limit)

    monkeypatch.setattr(WorkbenchExecutionRepository, "active_reports", active_reports)
    monkeypatch.setattr(
        WorkbenchExecutionRepository,
        "reports",
        lambda *_: pytest.fail("cohort must read active_reports without scanning Revisions"),
    )
    from core.models.workbench_field_report_file import ROW_LIMIT

    monkeypatch.setattr(ledger_reader, "MAX_OPERATIONS", 2)
    reader = FieldWorkspaceService(case.conn)
    with reader.read_snapshot() as ws_scope:
        full = reader.export_cohort(
            ws_scope, reader.prepare_read(ws_scope, normalize_scope({})), template=False, row_limit=ROW_LIMIT
        )
    assert "summary" not in full and len(full["tasks"]) == 3 and [len(group) for group in reads] == [2, 1]
    reads.clear()
    scope = {"plan_finish_date_from": "2026-01-01", "plan_finish_date_to": "2026-01-02", "state": "unreported"}
    with reader.read_snapshot() as ws_scope:
        selected = reader.export_cohort(
            ws_scope, reader.prepare_read(ws_scope, normalize_scope(scope)), template=False, row_limit=ROW_LIMIT
        )
    assert "summary" not in selected
    assert [task["task_ref"] for task in selected["tasks"]] == [case.task(2, op) for op in ids[:2]]
    assert len(selected["tasks"]) == 2
    assert [len(group) for group in reads] == [2]


def test_field_page_constructs_report_dicts_only_for_sliced_page_tasks(ledger_case, monkeypatch):
    from core.models.workbench_execution import ExecutionProjection
    from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository

    case = ledger_case
    op_ids = [case.op_id] + [case.op(f"OP-BULK-{idx:02d}", seq=idx + 1) for idx in range(1, 30)]
    case.plan(2, op_ids)
    for op_id in op_ids:
        case.command("create", case.task(2, op_id), case.values(1))

    to_dict_calls = []
    resource_read_batches = []
    history_read_batches = []
    orig_to_dict = ExecutionProjection.to_dict
    orig_resources = WorkbenchExecutionRepository.resources
    orig_reports = WorkbenchExecutionRepository.reports

    monkeypatch.setattr(
        ExecutionProjection,
        "to_dict",
        lambda self: (to_dict_calls.append(self.operation_ref), orig_to_dict(self))[1],
    )
    monkeypatch.setattr(
        WorkbenchExecutionRepository,
        "resources",
        lambda repo, refs: (resource_read_batches.append(list(refs)), orig_resources(repo, refs))[1],
    )
    monkeypatch.setattr(
        WorkbenchExecutionRepository,
        "reports",
        lambda repo, refs, limit: (history_read_batches.append(list(refs)), orig_reports(repo, refs, limit))[1],
    )

    from core.models.workbench_field_report_file import ROW_LIMIT

    reader = FieldWorkspaceService(case.conn)
    with reader.read_snapshot() as ws_scope:
        read_state = reader.prepare_read(ws_scope, normalize_scope({}))
        cohort = reader.export_cohort(ws_scope, read_state, template=False, row_limit=ROW_LIMIT)
        assert "summary" not in cohort and len(cohort["tasks"]) == 30
        assert all(isinstance(task["execution"], ExecutionProjection) for task in cohort["tasks"])
        assert to_dict_calls == [] and resource_read_batches == [] and history_read_batches == []

        paged = reader.page(ws_scope, read_state, 1, 1)
        exported = reader.export_cohort(ws_scope, read_state, template=False, row_limit=ROW_LIMIT)
        codes = reader.file_resource_codes(ws_scope, exported)
    assert paged["summary"]["tasks"] == 30 and paged["summary"]["reports"] == 30
    assert len(paged["tasks"]) == 1
    assert len(to_dict_calls) == 1
    assert len(resource_read_batches) == 1
    assert codes[case.ref("machine", "M1")] == "M1" and len(exported["tasks"]) == 30
    # 列表页只投影当页的有效报工，不读更正历史与撤销；报工所需的历史和写令牌在任务详情里取。
    assert history_read_batches == []


class _RecordedContexts:
    """Records every write context a detail signs, without issuing real tokens."""

    def __init__(self):
        self.issued = []

    def __call__(self, subject_ref, actions, snapshot):
        return self.for_snapshot(snapshot)(subject_ref, actions)

    def for_snapshot(self, _snapshot):
        def issue(subject_ref, actions):
            self.issued.append((subject_ref, tuple(actions)))
            return {"write_token": "token-" + subject_ref, "expires_at": None,
                    "capabilities": {action: True for action in actions}, "blocked_reasons": []}
        return issue


def test_old_plan_task_detail_blocks_create_without_signing_it(ledger_case):
    case = ledger_case
    old_task = case.task(1, case.op_id)
    report = case.command("create", old_task, case.values(1))["data"]["rows"][0]
    case.plan(2, [case.op_id])
    current_task = case.task(2, case.op_id)
    reader = FieldWorkspaceService(case.conn)

    def detail(plan_ref, task_ref):
        contexts = _RecordedContexts()
        with reader.read_snapshot() as ws_scope:
            read = reader.prepare_read(ws_scope, normalize_scope({"plan_ref": plan_ref}))
            task = reader.detail(ws_scope, read, task_ref, context_factory=contexts)["task"]
        return task["execution"], contexts.issued

    old, old_issued = detail(case.plan_ref(1), old_task)
    # 旧计划的任务：报工照常可补齐、更正、撤销，新增报工直接是阻塞上下文，不先签一张新增令牌再丢掉。
    assert old_issued == [(report["report_ref"], ("supplement", "correct", "report_void"))]
    assert old["write_context"]["write_token"] is None and old["write_context"]["capabilities"] == {"create": False}
    assert [reason["code"] for reason in old["write_context"]["blocked_reasons"]] == ["plan_not_writable"]
    assert old["reports"][0]["write_context"]["write_token"] == "token-" + report["report_ref"]
    current, current_issued = detail(case.plan_ref(2), current_task)
    assert (current_task, ("create",)) in current_issued
    assert current["write_context"]["write_token"] == "token-" + current_task
