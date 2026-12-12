"""阶段排产里等料暂缓的工序在候选工作区与候选导出里的读法。

- 工时与交付读同一份待料判定（``CandidateReadSource.material_deferred_reasons``）：待料工序在工时里记为待料，在交付
  里记为缺料暂缓，这一批按待料而不是漏排计。
- 导出的“保留原因”只属于已排的安排：每条安排写它记下的保留原因，未安排工序这一格为空。
- 候选采用复核按归档处置只算一次待料判定，范围证明、快照与持久化共用这一份；预检不生成快照，正式采用确认票据快照后
  才生成一次血缘与已排、待料任务快照。
"""

import csv
import io

from tests.workbench.run_candidate_support import BASE, api, compute
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.test_material_stage_release import add_requirement


def _staged(case):
    """B1 第 2 道工序登记了未到的物料，按阶段排产：第 1 道排上，第 2 道等料暂缓。"""
    second = case.operation(seq=2)
    add_requirement(case, second, [])
    _, refs = compute(case, case.settings(material_strategy="stage"))
    waiting_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(second),)).fetchone()[0]
    client, _ = api(case)
    return client, refs[0], waiting_ref


def test_workspace_effort_and_delivery_share_one_material_deferral(candidate_case):
    client, candidate_ref, waiting_ref = _staged(candidate_case)
    response = client.get(BASE + "/candidates/" + candidate_ref)
    assert response.status_code == 200, response.get_json()

    data = response.get_json()["data"]
    (waiting,) = data["unplanned_operations"]
    assert waiting["operation_ref"] == waiting_ref
    assert waiting["operation_effort"]["allocation_state"] == "deferred"
    (delivery,) = data["delivery_risks"]["items"]
    assert (delivery["operation_count"], delivery["scheduled_operation_count"], delivery["deferred_operation_count"],
            delivery["ordinary_unscheduled_operation_count"], delivery["completion_state"]) == (2, 1, 1, 0, "deferred")
    assert "material_deferred" in delivery["issues"] and "operations_unscheduled" not in delivery["issues"]


def test_export_retention_reason_belongs_to_arranged_tasks_only(candidate_case):
    client, candidate_ref, waiting_ref = _staged(candidate_case)
    workspace = client.get(BASE + "/candidates/" + candidate_ref)
    assert workspace.status_code == 200, workspace.get_json()
    (task,) = workspace.get_json()["data"]["tasks"]
    exported = client.get(BASE + "/candidates/" + candidate_ref + "/export", query_string={
        "format": "csv", "snapshot_ref": workspace.get_json()["meta"]["snapshot_ref"]})
    assert exported.status_code == 200, exported.get_json()
    rows = {row["记录类型"]: row for row in csv.DictReader(io.StringIO(exported.data.decode("utf-8-sig")))}
    assert set(rows) == {"'工序安排", "'未安排工序"}
    assert task["retention_reason"] == "none" and rows["'工序安排"]["保留原因"] == "'无"
    assert rows["'未安排工序"]["工序编号"] == "'" + waiting_ref
    assert rows["'未安排工序"]["保留原因"] == "'\\N"


def test_adoption_check_judges_the_material_deferral_once_from_the_archive(candidate_case, monkeypatch):
    """采用复核只按归档处置与受理设置算一次待料判定：范围证明读它的工序集；现场处置与归档逐行一致后，分件校验、快照与
    持久化用的就是这同一份判定，等料的第 2 道按物料未齐记为待料。"""
    from datetime import datetime

    from core.services.workbench.facts import candidate_archive
    from core.services.workbench.run.candidate_adoption_validation import (
        adoption_provenance_and_snapshots,
        validate_adoption,
    )

    _, candidate_ref, waiting_ref = _staged(candidate_case)
    waiting_id = int(candidate_case.conn.execute(
        "SELECT source_key FROM WorkbenchPlanSourceRefs WHERE ref=?", (waiting_ref,)).fetchone()[0])
    judged, judge = [], candidate_archive.material_deferred_reasons

    def judge_once(rows, settings):
        judged.append(judge(rows, settings))
        return judged[-1]

    monkeypatch.setattr(candidate_archive, "material_deferred_reasons", judge_once)
    evidence = validate_adoption(candidate_case.conn, candidate_ref, evaluated_at=datetime.now())
    assert judged == [{waiting_id: "material_not_ready"}]
    _, task_snapshots = adoption_provenance_and_snapshots(evidence)
    assert evidence.deferred_reasons is judged[0] and waiting_id in task_snapshots


def test_preview_leaves_provenance_and_snapshots_to_the_adoption(candidate_case, monkeypatch):
    """预检只交基线、核对结果与行数，不生成血缘与任务快照；正式采用确认票据快照后生成一次，待料工序也落下工作快照。"""
    from core.services.workbench.run import candidate_adoption
    from tests.workbench.run_candidate_adoption_support import INTENT, KEY, service

    _, candidate_ref, waiting_ref = _staged(candidate_case)
    built, build = [], candidate_adoption.adoption_provenance_and_snapshots

    def build_once(evidence):
        built.append(build(evidence))
        return built[-1]

    monkeypatch.setattr(candidate_adoption, "adoption_provenance_and_snapshots", build_once)
    adopter = service(candidate_case.conn)
    checked = adopter.preview(candidate_ref)
    assert checked["validation"]["can_adopt"] is True and built == [], checked
    adopted = adopter.adopt(candidate_ref, checked["write_context"]["write_token"], KEY, INTENT)
    assert adopted["ok"] and len(built) == 1, adopted
    waiting_id = int(candidate_case.conn.execute(
        "SELECT source_key FROM WorkbenchPlanSourceRefs WHERE ref=?", (waiting_ref,)).fetchone()[0])
    assert waiting_id in built[0][1]
