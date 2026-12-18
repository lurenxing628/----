"""Shared decision-workspace fixtures: operation refs, a spare machine/operator pair, real reruns on an official plan."""

import logging
from contextlib import contextmanager, nullcontext
from datetime import datetime

from core.models.calendar_periods import admit_periods
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.resource.calendar_admin import CalendarAdmin
from core.services.workbench.run.decision_session import decision_source
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.calendar_normalization import work_calendar_normalization_context
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.run_candidate_adoption_support import INTENT, preview, service


def read_view(load, conn, *args, **kwargs):
    """``(data, loaded)`` of one decision view read as the route reads it past the cache: ``load(conn, ...)`` under a
    read snapshot, projected once the snapshot closes."""
    with candidate_read_snapshot(conn):
        loaded = load(conn, *args, **kwargs)
    return loaded.project(), loaded


@contextmanager
def snapshot_source(conn, run_ref, *, admitted_query):
    """A decision source read directly under its own read snapshot, unsealed, for tests driving the engines."""
    with candidate_read_snapshot(conn):
        yield decision_source(conn, run_ref, admitted_query=admitted_query)

#: 无票首读直调读服务：没有续读票可核范围，绑定只交回事实。
FIRST_READ = {"bind_snapshot": lambda scope, state: state, "require_scope": lambda *_args, **_kwargs: None}


def operation_ref(case, op_id):
    return case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1",
        (str(op_id),),
    ).fetchone()[0]


def add_pair(case, machine="M2", operator="O2", label=r"备用'甲\N"):
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES (?,?)", (machine, label))
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES (?,'T1')", (machine,))
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES (?,?)", (operator, label))
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES (?,?)", (operator, machine))


def operator_shift(case, operator, day, start, end, *, allow="yes"):
    """经日历维护给 ``operator`` 的 ``day`` 记一天个人班（``start``–``end``；``allow`` 为 no 是当天不许排）。"""
    calendar = CalendarAdmin(case.conn, logging.getLogger(__name__))
    calendar.operator_calendar_repo.upsert_many([calendar.build_operator_calendar_from_payload(
        {"operator_id": operator, "date": day, "day_type": "workday",
         "periods_json": admit_periods([{"start": start, "end": end, "day_offset": 0}]).periods_json,
         "allow_normal": allow, "allow_urgent": allow},
        context=work_calendar_normalization_context(case.conn))])


def rerun(case, key, settings=None):
    """经受理与真实 worker 再排一次，返回这次排产与它的候选。"""
    accepted = case.accept(key=key, settings=settings)
    result = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True))
    assert result is not None and result["state"] == "complete", result
    return result["run_ref"], [row["candidate_ref"] for row in result["candidates"]]


def placements(case, refs, op_id):
    """``refs`` 各候选的（策略角色，``op_id`` 那道工序的设备、人员、开工）；首次无正式计划的候选不填角色。"""
    store = CandidateStore(case.conn)
    with store.snapshot():
        return [(store.candidate(ref)["strategy_role"],) + next(
            (task["machine_id"], task["operator_id"], task["start_time"].isoformat())
            for task in store.tasks(ref) if task["op_id"] == op_id) for ref in refs]


def reassigned_cards(case, key):
    """有正式底盘时 B1 那道工序在策略卡间真实换派。它交期 09-08 已过、未指定设备人员由自动派工选，O2 是 M2 的熟练工。首版时
    O1 09-09 只上 10:00–16:00、O2 这天不许排：B1 派到 M1/O1 10:00 开工，正式采用。采用后只经日历维护把两人这天的个人班
    都改成 08:00–16:00 可排再重排：原计划不动的 A 卡与沿用它的 B 卡仍是 M1/O1 10:00 开工；从空底盘重排的 C 卡 08:00 开工、
    更早完工而严格更优，两对设备人员同样早完工时自动派工选熟练的 M2/O2，独立出卡。调用方已备好 M2/O2（``add_pair``）。
    返回这次排产与它的 A、B、C 三个候选。"""
    case.config(auto_assign_enabled="yes")
    case.conn.execute("UPDATE Batches SET due_date='2026-09-08' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET machine_id=NULL, operator_id=NULL WHERE id=?", (case.op_id,))
    case.conn.execute("UPDATE OperatorMachine SET skill_level='expert' WHERE operator_id='O2' AND machine_id='M2'")
    operator_shift(case, "O1", "2026-09-09", "10:00", "16:00")
    operator_shift(case, "O2", "2026-09-09", "08:00", "16:00", allow="no")
    case.conn.commit()
    _, (official,) = rerun(case, key + "-official-run")
    assert placements(case, [official], case.op_id) == [(None, "M1", "O1", "2026-09-09T10:00:00")]
    service(case.conn).adopt(official, preview(case, official), key + "-adopt-official", INTENT)
    for operator in ("O1", "O2"):
        operator_shift(case, operator, "2026-09-09", "08:00", "16:00")
    case.conn.commit()
    run_ref, refs = rerun(case, key + "-rerun-cards")
    assert placements(case, refs, case.op_id) == [
        ("insert_only", "M1", "O1", "2026-09-09T10:00:00"),
        ("rush_minimal_shift", "M1", "O1", "2026-09-09T10:00:00"),
        ("global_reoptimize", "M2", "O2", "2026-09-09T08:00:00"),
    ]
    return run_ref, refs
