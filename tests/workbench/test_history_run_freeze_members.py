"""运行历史只认真实读到的保存来源。

不重排时段成员只认按时段原样保留的安排（``hold_window``）：合并外协组按实际周期推出的成员（``group_derived``）也来自
冻结种子，但留住它的是同组实绩，不是不重排时段，历史条件里的时段成员不含它。工种切换的出处是这次扫描实际读到的段：读到
实绩（有安排行的报工段或没有安排行的历史实绩）时是执行记录，只读到安排时是安排本身。
"""

import csv
import io
from contextlib import nullcontext
from datetime import date, datetime

from openpyxl import load_workbook

from core.infrastructure.transaction import TransactionManager
from core.services.scheduler.template_lineage import TemplateCopyTarget, TemplateLineageWriter
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.history_entries.conditions import production_conditions
from core.services.workbench.history_entries.conditions_source import ConditionSource
from core.services.workbench.history_entries.packets import RunPacket
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.decision_history_support import BASE as HISTORY_BASE
from tests.workbench.decision_history_support import api as history_api
from tests.workbench.decision_history_support import read as history_read
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.run_candidate_adoption_support import adopt_public
from tests.workbench.run_candidate_support import candidate_case as candidate_case
from tests.workbench.run_candidate_support import retained
from tests.workbench.run_jobs_support import run_public
from tests.workbench.trial_adoption_support import INTENT as TRIAL_INTENT
from tests.workbench.trial_adoption_support import op_ref
from tests.workbench.trial_adoption_support import service as trial_adoption
from tests.workbench.trial_support import batch_command, create, report_internal, save_scenario
from tests.workbench.trial_support import trial_case as trial_case


def _merged_external_batch(case):
    """零件 P_EXT 的第 10、20 道是同一合并外协组（整组 2 天），按模板复制成批次 EXT；返回两道工序编号。"""
    conn = case.conn
    conn.executescript("""
        INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','External','external');
        INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier');
        INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT');
        INSERT INTO Parts(part_no,part_name,route_parsed) VALUES ('P_EXT','External Part','yes');
        INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id)
        VALUES ('G1','P_EXT',10,20,'merged',172800000000,'S1');
    """)
    for seq in (10, 20):
        conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us,"
                     "ext_group_id) VALUES ('P_EXT',?,'EXT','External','external','S1',86400000000,'G1')", (seq,))
    conn.commit()
    with TransactionManager(conn).transaction():
        conn.execute("INSERT INTO Batches(batch_id,part_no,quantity,due_date,ready_status) "
                     "VALUES ('EXT','P_EXT',1,'2026-09-25','yes')")
        writer = TemplateLineageWriter(conn)
        facts = BatchFactScope(BatchFacts(conn, material_day=date.today().isoformat())).load()
        rows = [row for row in facts["PartOperations"] if row["part_no"] == "P_EXT" and row["status"] == "active"]
        groups = {row["group_id"]: row for row in facts["ExternalGroups"] if row["part_no"] == "P_EXT"}
        writer.copy_prepared_templates([TemplateCopyTarget("EXT", writer.prepare_templates(rows, facts=facts, groups=groups))])
    return [row[0] for row in conn.execute("SELECT id FROM BatchOperations WHERE batch_id='EXT' ORDER BY seq")]


def _operation_ref(case, op_id):
    return case.conn.execute("SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1",
                             (str(op_id),)).fetchone()[0]


def test_run_freeze_members_are_hold_window_arrangements_not_group_derived_members(candidate_case):
    """第 1 版排了合并外协组两道与 B1；组第 1 道已报完工，09-11 起开 3 天不重排时段排产：B1 按时段原样保留（hold_window），
    组第 2 道按整组实际周期推出（group_derived）。这次运行的历史条件里，不重排时段成员只有 B1。"""
    case = candidate_case
    first, second = _merged_external_batch(case)
    publish_official_plan(case.conn, 1, [
        {"op_id": first, "machine_id": None, "operator_id": None,
         "start_time": "2026-09-09T00:00:00", "end_time": "2026-09-11T00:00:00"},
        {"op_id": second, "machine_id": None, "operator_id": None,
         "start_time": "2026-09-09T00:00:00", "end_time": "2026-09-11T00:00:00"},
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-11T08:00:00", "end_time": "2026-09-11T08:45:00"},
    ])
    case.conn.commit()
    reported = case.command("create", case.task(1, first), case.external_values(
        1, actual_start="2026-09-08T00:00:00", actual_end="2026-09-10T00:00:00"))
    assert reported["result"] == "committed", reported
    case.config(freeze_window_enabled="yes", freeze_window_days=3)

    accepted = case.accept(key="history-freeze-members-run", settings=case.settings("B1", "EXT", start_date="2026-09-11"))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run["state"] == "complete", run
    run_ref, candidate_ref = accepted["run_ref"], run["candidates"][0]["candidate_ref"]
    store = CandidateStore(case.conn)
    with candidate_read_snapshot(case.conn):
        capture = store.capture(run_ref)
        packet = RunPacket(run_ref, capture, store.generation_facts(capture),
                           store.receipt(store.run(run_ref)), store.candidate(candidate_ref), store.tasks(candidate_ref))
    b1_ref, second_ref = _operation_ref(case, case.op_id), _operation_ref(case, second)
    retention = {row["operation_ref"]: row["retention_reason"] for row in packet.raw_tasks}
    assert (retention[b1_ref], retention[second_ref]) == ("hold_window", "group_derived")

    projection = production_conditions(ConditionSource(packet))[0]
    members = {entity for category, entity, field in projection.rows if category == "freeze" and field == "frozen_member"}
    assert members == {b1_ref}


_CHANGEOVER = "type_changeover_count"


def _history_changeovers(case, client, query, entry_ref):
    """One entry's changeover ``(value, source path)`` everywhere a reader sees it: the listed entry, the selected
    entry and its trend point of one GET, then its metric row in the CSV and in the XLSX export of that reading."""
    query = dict(query, metric_keys=_CHANGEOVER, selected_entry_ref=entry_ref)
    with retained(case.conn):
        document = history_read(client, **query)
        exports = [client.get(HISTORY_BASE + "/export", query_string=dict(
            query, snapshot_ref=document["meta"]["snapshot_ref"], format=fmt, section="entries")) for fmt in ("csv", "xlsx")]
    data = document["data"]
    metrics = ({row["entry_ref"]: row for row in data["entries"]}[entry_ref]["metrics"][_CHANGEOVER],
               data["selection"]["entry"]["metrics"][_CHANGEOVER],
               {point["entry_ref"]: point for point in data["trend"]["points"]}[entry_ref]["metrics"][_CHANGEOVER])
    seen = [(item["value"], item["source"]["path"]) for item in metrics]
    assert [response.status_code for response in exports] == [200, 200]
    workbook = load_workbook(io.BytesIO(exports[1].data), read_only=True, data_only=True)
    try:
        sheets = [list(csv.reader(io.StringIO(exports[0].data.decode("utf-8-sig")))),
                  list(workbook["历史条目"].iter_rows(values_only=True))]
    finally:
        workbook.close()
    for header, *body in sheets:
        kind, entry, key = (header.index(label) for label in ("记录类型", "历史条目编号", "指标键"))
        [row] = [row for row in body if (row[kind], row[entry], row[key]) == ("指标值", entry_ref, _CHANGEOVER)]
        seen.append((int(row[header.index("数值")]), row[header.index("指标来源字段")]))
    return seen


def test_paused_report_preceding_a_switch_reads_its_execution_in_every_history_entry(trial_case):
    """正式版采用后公开报工：B1 车削 09-10 08–10 在 M2/O2 做两件后公开暂停，重排把 B1 余段排在 M1，只有 M2 能做的 B2 铣削
    接在这段实绩之后：M2 上车削实绩→铣削是唯一一次切换。这次运行、采用它的候选、从这份候选建稿保存再采用的试调，三类历史
    条目的列表、所选详情、趋势点、CSV 与 XLSX 都算出 1 次：运行与候选采用在默认窗和自定义窗都切候选保存的同一份换型序列
    （它已含这段实绩），试调读方案行自己的执行快照。"""
    case = trial_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Milling')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T2')")
    case.batch("B2")
    b2_id = case.operation("B2", op_type_id="T2", op_type_name="Milling", unit_us=1_200_000_000, machine_id="M2",
                           operator_id="O2")
    case.conn.commit()
    batch_command(case, "B1", quantity=6)
    t_adopt, t_pause = datetime(2026, 9, 10, 7, 0), datetime(2026, 9, 10, 10, 0)
    _, v1_cand = run_public(case, case.settings("B1", start_date="2026-09-10", end_date="2026-09-20"), now=t_adopt,
                             run_key="history-a6-v1-run-000001")
    v1 = adopt_public(case, v1_cand, now=t_adopt, adopt_key="history-a6-v1-adopt-00001")
    report_internal(case, v1["version"], case.op_id, 2, start="2026-09-10T08:00:00", end="2026-09-10T10:00:00", hours=2.0,
                    machine="M2", operator="O2")
    paused = WorkbenchExecutionProgressService(case.conn, clock=lambda: t_pause).register_pause(
        op_ref(case.conn, case.op_id), {"reason": "让机转产", "declared_operator": "班长"},
        request_key="history-a6-pause-0000001")
    assert paused["result"] == "committed", paused
    run_ref, cand_ref = run_public(case, case.settings("B1", "B2", start_date="2026-09-10", end_date="2026-09-20"),
                                    now=t_pause, run_key="history-a6-v2-run-000001")
    assert {task["op_id"]: (task["machine_id"], task["start_time"]) for task in CandidateStore(case.conn).tasks(cand_ref)} == {
        case.op_id: ("M1", datetime(2026, 9, 10, 10)), b2_id: ("M2", datetime(2026, 9, 10, 10))}
    adopt_public(case, cand_ref, now=t_pause, adopt_key="history-a6-v2-adopt-00001")
    candidate_entry = "adoption:" + case.conn.execute(
        "SELECT receipt_ref FROM WorkbenchCommandReceipts WHERE request_key='history-a6-v2-adopt-00001'").fetchone()[0]
    draft = create(case, {"base": {"candidate_ref": cand_ref}}, key="history-a6-trial-create-01")
    assert draft["comparison"]["changeovers"] == 1, draft["comparison"]["changeover_common"]["after"]
    saved = save_scenario(case.conn, draft, "A6 provenance", "history-a6-trial-save-0001")
    adopter = trial_adoption(case.conn)
    checked = adopter.preview(saved["scenario_ref"])
    assert checked["validation"]["can_adopt"] is True, checked["validation"]
    trial = adopter.adopt(saved["scenario_ref"], checked["write_context"]["write_token"], "history-a6-trial-adopt-01",
                          TRIAL_INTENT)
    assert trial["result"] == "committed", trial

    custom = {"range_start": "2026-09-10T00:00:00", "range_end": "2026-09-12T00:00:00"}
    # 排产日期 09-10 至 09-20：从来源起点数 11 天正是这次运行的默认决策窗。
    default = {"resource_window_days": 11}
    trial_path, saved_path = "WorkbenchTrialScenarioRows.payload_json.execution", "occupancy_json"
    client = history_api(case)
    for timeline, entry_ref, window, path in (
        ("run", "run:" + run_ref, custom, saved_path),
        ("official", candidate_entry, custom, saved_path),
        ("official", "adoption:" + trial["receipt_ref"], custom, trial_path),
        ("run", "run:" + run_ref, default, saved_path),
        ("official", candidate_entry, default, saved_path),
        ("official", "adoption:" + trial["receipt_ref"], default, trial_path),
    ):
        seen = _history_changeovers(case, client, dict(window, timeline=timeline), entry_ref)
        assert seen == [(1, path)] * 5, (entry_ref, window)
