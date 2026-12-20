"""CD-only real temporary SQLite, calendar, ledger, engine and API fixtures."""

import logging
import re
import sqlite3
from contextlib import nullcontext
from datetime import date, datetime
from pathlib import Path

import pytest
from flask import Blueprint, Flask, g

from core.infrastructure.database import ensure_schema
from core.infrastructure.transaction import TransactionManager
from core.infrastructure.workbench_trial_schema import TRIAL_TABLES
from core.models.content import same
from core.models.duration import HOUR_US
from core.models.workbench_process_commands import normalize_process_input
from core.services.process.workflow_settlement import settle_part_workflows
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.batch.service import WorkbenchBatchService
from core.services.workbench.command_prefetch import run_with_stamp_retry
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.facts.system_journal import system_journal_directory
from core.services.workbench.facts.trial_scenario_archive import load_verified_scenario_for_store
from core.services.workbench.process.mutations import WorkbenchProcessMutationService
from core.services.workbench.process.queries import WorkbenchProcessQueryService
from core.services.workbench.run.candidate_adoption import WorkbenchRunCandidateAdoptionService
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.services.workbench.trial.facts import trial_source_state
from core.services.workbench.trial.scenario_view import scenario_view as project_scenario
from core.services.workbench.trial.service import WorkbenchTrialService
from data.repositories.workbench_identity_repo import WorkbenchIdentityRepository
from data.repositories.workbench_plan_identity_repo import WorkbenchPlanIdentityRepository
from data.repositories.workbench_template_lineage_repo import WorkbenchTemplateLineageRepository
from tests._support.runtime_config_defaults import default_snapshot_values
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests._support.sqlite_connection import open_test_connection
from tests.workbench.process_commands_support import hours_input, op_ref
from tests.workbench.process_query_support import ref_for
from tests.workbench.run_jobs_support import JobCase
from web.routes.workbench.batches import register_batch_routes
from web.routes.workbench.trial import register_trial_routes
from web.routes.workbench.write_context import admit_write_context, issue_write_context
from web.runtime_host import install_wall_clock

NOW = datetime(2026, 9, 10, 12)
BASE = "/api/workbench/v1/trial"


def connect(path, factory=sqlite3.Connection):
    return open_test_connection(path, timeout=20, factory=factory)


def service(conn):
    return WorkbenchTrialService(conn, context_factory=issue_write_context,
        context_admitter=admit_write_context, clock=lambda: NOW,
        actor_provider=lambda: "trial-local-user")


def draft_view(trial, draft_ref):
    """One draft read by the trial service ``trial`` as the draft route makes it: in one read transaction the draft
    header, the trial source state and the draft's facts, then the projection after that transaction ends, read and
    projected once more when its late read finds the database moved (``run_with_stamp_retry``)."""

    def read_once():
        with candidate_read_snapshot(trial.conn):
            header = trial.require_draft_header(draft_ref)
            loaded = trial.load_draft(draft_ref, header=header, source_state=trial_source_state(trial.conn))
        return trial.draft(loaded)

    return run_with_stamp_retry(read_once)


def scenario_view(trial, scenario_ref):
    """One saved scenario read by the trial service ``trial`` as the scenario route makes it: in one read transaction
    the scalar header and the scenario, then the projection after that transaction ends, read and projected once more
    when a late read finds the database moved (``run_with_stamp_retry``)."""

    def read_once():
        with candidate_read_snapshot(trial.conn):
            loaded = trial.load_scenario(header=trial.require_scenario_scalar_header(scenario_ref))
        return project_scenario(loaded)

    return run_with_stamp_retry(read_once)


def written_draft(trial, outcome):
    """The draft a create, refresh or change ``outcome`` (its receipt) names, read again by ``trial`` as the page does
    after the receipt."""
    assert outcome["ok"] is True, outcome
    return draft_view(trial, outcome["data"]["draft_ref"])


def written_scenario(trial, outcome):
    """The scenario a save ``outcome`` (its receipt) names, read by ``trial`` as the page does after the receipt."""
    assert outcome["ok"] is True, outcome
    return scenario_view(trial, outcome["data"]["scenario_ref"])


def read_draft(conn, draft_ref):
    return draft_view(service(conn), draft_ref)


def read_scenario(conn, scenario_ref):
    return scenario_view(service(conn), scenario_ref)


def load_verified_scenario(conn, scenario_ref):
    """The saved scenario ``scenario_ref`` as the decision history reads it (``load_verified_scenario_for_store``), on
    ``conn`` with a store of its own."""
    return load_verified_scenario_for_store(CandidateStore(conn), scenario_ref)


def whole_column_reads(statements, column):
    """读试调草稿或方案表、却把 ``column`` 整列选回或 ``SELECT *`` 的 SELECT；只在 SQL 里定点取值、丈量字节的不算。"""
    in_sql = re.compile(rf"\b(?:json_extract|json_valid|octet_length|length)\((?:cast\()?{column}\b")
    whole = re.compile(rf'\b{column}\b|(?:\bselect|,)\s*(?:(?:"\w+"|\w+)\.)?\*')
    texts = ((sql, in_sql.sub("", " ".join(sql.lower().split()))) for sql in statements)
    return [sql for sql, text in texts
            if text.startswith(("select", "with")) and re.search(r"\bworkbenchtrial(?:drafts|scenarios)\b", text) and whole.search(text)]


@pytest.fixture
def trial_case(tmp_path):
    path = tmp_path / "trial.sqlite"
    ensure_schema(str(path), logging.getLogger(__name__), schema_path=str(Path(__file__).resolve().parents[2] / "schema.sql"))
    conn = connect(path)
    # The saved plans in this fixture explicitly use the historical eight-hour shift.
    conn.execute("INSERT INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
                 ('[{"start":"08:00","end":"16:00","day_offset":0}]',))
    conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T1','Turning')")
    conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('P1','Original part')")
    for i in (1, 2, 3):
        conn.execute("INSERT INTO Machines(machine_id,name) VALUES (?,?)", ("M" + str(i), "Lathe " + str(i)))
        conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES (?,'T1')", ("M" + str(i),))
        conn.execute("INSERT INTO Operators(operator_id,name) VALUES (?,?)", ("O" + str(i), "Operator " + str(i)))
        conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES (?,?)", ("O" + str(i), "M" + str(i)))
    for key, value in default_snapshot_values().items():
        conn.execute("INSERT OR REPLACE INTO ScheduleConfig(config_key,config_value) VALUES (?,?)", (key, str(value)))
    case = JobCase(conn)
    case.path = path
    case.batch("B1")
    case.op_id = case.operation(setup_us=0, unit_us=HOUR_US)
    case.config(algo_mode="greedy", search_depth_tier="deep", freeze_window_enabled="no")
    case.app = Flask("trial-tests")
    install_wall_clock(case.app, datetime.now)
    case.app.config["DATABASE_PATH"] = str(path)
    case.app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"] = system_journal_directory(str(path))
    with case.app.app_context():
        yield case
    conn.close()


def official(case, *, ids=None, start="2026-09-09T08:00:00", end="2026-09-09T11:00:00"):
    case.plan(1, ids or [case.op_id], start=start, end=end)
    return {"base": {"plan_ref": case.plan_ref(1)}}


def candidate(case):
    accepted = case.accept()
    result = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert result["state"] == "complete", result
    return {"base": {"candidate_ref": result["candidates"][0]["candidate_ref"]}}


def create(case, value=None, key="trial-create-00000001", *, scenario_ref=None):
    """Create a draft through the public create command, then read it as the page does: the command answers only its
    receipt (``draft_ref``, ``revision``, ``status``)."""
    intent = {"base": {"scenario_ref": scenario_ref}} if scenario_ref is not None else (value or official(case))
    svc = service(case.conn)
    preview = svc.preview_create(intent)
    result = svc.create(intent, preview["write_context"]["write_token"], key)
    assert result["ok"] is True
    return draft_view(svc, result["data"]["draft_ref"])


def change(case, draft, *, start="2026-09-09T13:00:00", machine="M2", operator="O2", task=0, key="trial-change-00000001"):
    """The change command's own outcome (its receipt) for the ``task``-th task of the draft view ``draft``."""
    value = {"task_ref": draft["tasks"][task]["task_ref"], "machine_ref": case.ref("machine", machine) if machine else None,
             "operator_ref": case.ref("operator", operator) if operator else None, "start": start,
             "cascade_downstream": False}
    return service(case.conn).change(draft["draft_ref"], value, draft["write_context"]["write_token"], key)


def changed(case, draft, **kwargs):
    """``change`` the draft view ``draft``, then read the draft again as the page does after the receipt."""
    outcome = change(case, draft, **kwargs)
    assert outcome["ok"] is True, outcome
    return read_draft(case.conn, draft["draft_ref"])


def save_scenario(conn, draft, name: str, key: str):
    """Save the draft view ``draft`` as a scenario, then read the saved scenario as the page does after the receipt."""
    outcome = service(conn).save(draft["draft_ref"], {"name": name}, draft["write_context"]["write_token"], key)
    assert outcome["result"] == "committed", outcome
    return read_scenario(conn, outcome["data"]["scenario_ref"])


def task_by_op(data, op_ref: str):
    return next(task for task in data["tasks"] if task["operation_ref"] == op_ref)


def change_summary(data):
    """各批次（每批一道工序）任务的 ``(changed, change_kind, machine_change_pending)``、批次影响行的
    ``(op_changed, machine_change_count)`` 与对比汇总的 ``(changed_operations, moved_operations)``。"""
    return (
        {task["batch_id"]: (task["changed"], task["change_kind"], task["machine_change_pending"]) for task in data["tasks"]},
        {row["batch_id"]: (row["op_changed"], row["machine_change_count"]) for row in data["impacts"]},
        (data["comparison"]["changed_operations"], data["comparison"]["moved_operations"]),
    )


def move(case, draft, op_ref: str, *, machine, operator, start: str, key: str):
    """Change the draft task of ``op_ref`` (found by its operation, not its row position) and return the draft read
    again."""
    idx = next(i for i, task in enumerate(draft["tasks"]) if task["operation_ref"] == op_ref)
    return changed(case, draft, task=idx, machine=machine, operator=operator, start=start, key=key)


def report_internal(case, version: int, op_id: int, qty: int, *, start: str, end: str, hours: float, machine: str,
                    operator: str):
    res = case.command(
        "create", case.task(version, op_id),
        case.values(qty, actual_start=start, actual_end=end, effective_processing_hours=hours,
                    actual_machine_ref=case.ref("machine", machine), actual_operator_ref=case.ref("operator", operator)),
    )
    assert res["result"] == "committed", res


def run_and_adopt(case, key: str, *batch_ids: str, start_date: str, evaluated_at: datetime = NOW):
    """Run the batches through the real worker and adopt the first candidate as the next official plan."""
    settings = case.settings(*batch_ids, start_date=start_date, end_date="2026-09-20")
    accepted = case.accept(key=f"derive-run-{key}-0001", settings=settings)
    run = WorkbenchRunWorker(case.conn, clock=lambda: evaluated_at, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run["state"] == "complete", run
    cand_ref = run["candidates"][0]["candidate_ref"]
    adopter = WorkbenchRunCandidateAdoptionService(
        case.conn, integration_enabled=True, context_factory=issue_write_context,
        context_admitter=admit_write_context, clock=lambda: evaluated_at,
    )
    preview = adopter.preview(cand_ref)
    assert preview["validation"]["can_adopt"], preview["validation"]
    adopted = adopter.adopt(cand_ref, preview["write_context"]["write_token"], f"derive-adopt-{key}-0001",
                            {"reason": "采用排产候选", "declared_operator": "计划员"})
    assert adopted["result"] == "committed", adopted
    return cand_ref, adopted["data"]["official_plan"]


def snapshot(conn):
    return {name: [tuple((type(value).__name__, value) for value in row) for row in conn.execute('SELECT rowid,* FROM "' + name + '" ORDER BY rowid')]
            for name, in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")}


def assert_legacy_retained(before, after):
    for name in before:
        if name not in set(TRIAL_TABLES) | {"WorkbenchCommandReceipts", "WorkbenchSourceRevisions"}:
            assert same(before[name], after[name]), name


def api(case, factory=sqlite3.Connection):
    bp = Blueprint("trial_tests", __name__)
    register_trial_routes(bp)
    case.app.register_blueprint(bp)

    def ensure_db():
        if "db" not in g:
            g.db = connect(case.path, factory)
        return g.db

    case.app.extensions["aps.ensure_request_db"] = ensure_db

    @case.app.before_request
    def bind():
        ensure_db()

    @case.app.teardown_request
    def close(error):
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    return case.app.test_client()


def batch_command(case, code, **fields):
    """经公开批次服务（batch.update 的同一准备与写入）改一个批次的字段：``fields`` 是已规范化的字段。删除批次走
    ``batch_support.delete_batch`` 的公开批量删除。"""
    ref = case.ref("batch", code)
    with TransactionManager(case.conn).transaction():
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True,
                               mode="single_instance", target_ref=ref)
        batch_service = WorkbenchBatchService(case.conn)
        batch_service.apply_prepared(batch_service.preparation(scope).prepare("update", {"fields": fields}, ref))


def sync_operations(case, batch_id, key):
    """经公开的批次工序同步（sync-preview → sync-confirm，即 batch.sync_confirm）按工艺模板差异更新批次工序：模板改了
    而批次没改过的工序按模板替换（旧工序连同永久编号退役），没变的保留，模板新增的按模板新建；不带选择（夹具里没有
    待人选的工序与要改绑的用料）。返回按工序号排列的工序编号。"""
    app = Flask("trial-batch-sync")
    install_wall_clock(app, datetime.now)
    app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"] = case.app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"]
    blueprint = Blueprint("workbench", __name__)
    register_batch_routes(blueprint)
    app.register_blueprint(blueprint)

    @app.before_request
    def bind():
        g.db = case.conn

    client = app.test_client()
    path = "/api/workbench/v1/entities/batch/" + case.ref("batch", batch_id)
    snapshot_ref = client.get(path).get_json()["meta"]["snapshot_ref"]
    preview = client.post(path + "/sync-preview", json={"input": {}, "snapshot_ref": snapshot_ref})
    assert preview.status_code == 200, preview.get_json()
    data = preview.get_json()["data"]
    confirmed = client.post(path + "/sync-confirm", json={"request_key": key, "write_token": data["write_context"]["write_token"],
                                                           "input": {"preview_ref": data["preview_ref"]}})
    assert confirmed.status_code == 200 and confirmed.get_json()["result"] == "committed", confirmed.get_json()
    return [row[0] for row in case.conn.execute("SELECT id FROM BatchOperations WHERE batch_id=? ORDER BY seq", (batch_id,))]


def settle_part_template(conn, part_no="P1"):
    """零件 ``part_no`` 的工艺模板已按真实工种、工序（及外协供应商与外协组）写好：把路线标为已解析，再像生产写入那样
    结算它的确认章；资料齐全时三枚章都盖上，之后它的批次可以经公开同步按模板更新工序。"""
    with TransactionManager(conn).transaction(begin_immediate=True):
        conn.execute("UPDATE Parts SET route_parsed='yes' WHERE part_no=?", (part_no,))
        settle_part_workflows(conn, [part_no], now=NOW)


def record_template_births(conn, batch_id):
    """夹具直插的批次工序补上出生血缘并提交：生产里每道批次工序都生于按模板或按实例的复制，这里记为由零件同工序号的
    现用模板工序在它当前修订按模板复制出生（工序永久编号取插入触发器生成的那个）。之后模板再改、批次没改过的工序，
    经公开同步就按模板替换。"""
    rows = conn.execute("""SELECT o.id, r.ref, r.revision FROM BatchOperations o
        JOIN Batches b ON b.batch_id = o.batch_id
        JOIN PartOperations t ON t.part_no = b.part_no AND t.seq = o.seq AND t.status = 'active'
        JOIN WorkbenchEntityRefs r ON r.kind = 'template_operation' AND r.active = 1 AND r.entity_key = CAST(t.id AS TEXT)
        WHERE o.batch_id = ? ORDER BY o.seq""", (batch_id,)).fetchall()
    refs = WorkbenchPlanIdentityRepository(conn).operation_refs_by_ids([row["id"] for row in rows])
    lineage = WorkbenchTemplateLineageRepository(conn)
    for row in rows:
        lineage.append_origin(refs[row["id"]], row["ref"], row["revision"], source_eligible=True)
    conn.commit()


def process_command(conn, part_no, action, payload, key):
    """经工艺的公开写入（``process.<action>`` 的同一准备与写入，写后由唯一结算器重结确认章）改零件 ``part_no`` 的模板；
    ``payload`` 是这一阶段的完整提交。命令自己开事务并提交。"""
    identity = WorkbenchIdentityRepository(conn).active_map("part", [part_no])[part_no]
    mutations = WorkbenchProcessMutationService(conn)
    normalized = normalize_process_input(action, payload)
    reader = WorkbenchProcessQueryService(conn, part_ref=identity.ref)

    def guard(_ticket):
        with reader.read_snapshot() as scope:
            return mutations.prepare_checked(action, normalized, scope.resolve(identity.ref), scope)

    outcome = WorkbenchCommandService(conn).execute(
        request_key=key, action="process." + action, context_ref=identity.ref, normalized_input=normalized,
        admit_ticket=lambda: None, guard=guard, mutate=lambda prepared: mutations.apply_prepared(prepared, now=NOW))
    assert outcome["result"] == "committed", outcome


def revise_template_hours(conn, key, operations, groups=(), part_no="P1"):
    """经工艺的工时确认（process.hours_confirm）改零件 ``part_no`` 的现用模板：``operations`` 按工序号给要改的工时项
    （自制 ``setup_hours``、``unit_hours``，外协 ``external_days``），``groups`` 按外协组号给合并组新的整段周期；
    没列出的工序与外协组按原值提交。"""
    changed = {op_ref(conn, seq, part_no): fields for seq, fields in dict(operations).items()}
    days = {ref_for(conn, "template_external_group", group_id): total for group_id, total in dict(groups).items()}
    current = hours_input(conn, part_no)
    process_command(conn, part_no, "hours_confirm", {
        "operations": [{**row, **changed.get(row["ref"], {})} for row in current["operations"]],
        "groups": [{**row, "total_days": days.get(row["ref"], row["total_days"])} for row in current["groups"]],
    }, key)
