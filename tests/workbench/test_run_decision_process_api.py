"""Shared-run HTTP processes and public search summaries preserve saved evidence."""

import csv
import io
import json
import re
from contextlib import nullcontext
from datetime import datetime

import pytest
from openpyxl import load_workbook

from core.models.objective import OBJECTIVE_SPECS
from core.models.workbench_terms import (
    PROCESS_REASON_LABELS,
    PROCESS_SCOPE_LABELS,
    SEARCH_STAGE_LABELS,
)
from core.services.scheduler.run.optimizer.shared_process import UNIFIED_PROCESS_VERSION
from core.services.workbench.facts.decision_selection_explanation import objective_winner_reason_text
from core.services.workbench.run import decision_process, decision_process_export
from core.services.workbench.run.decision_process_export import UNIFIED_PROCESS_CSV_HEADERS
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests.workbench.decision_export_oracle_support import (
    check_process_export_sheet,
    collect_process_export_sources,
    process_export_expected,
)
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.run_candidate_adoption_support import service as adoption_service
from tests.workbench.run_candidate_support import BASE, api, compute, retained
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.test_run_decision_api import decision_summary
from tests.workbench.test_run_decision_impact_api import detail

PROCESS_SHEETS = ("共同计算", "目标预算", "进步事件", "搜索动作", "搜索阶段", "评价范围", "范围成员", "真实桥接")


def expect_error(client, path, query, status, code):
    response = client.get(path, query_string=query)
    assert response.status_code == status, response.get_json()
    assert response.get_json()["error"]["code"] == code


def process_download(client, run_ref, query, token, *, fmt, section="process"):
    response = client.get(BASE + "/runs/" + run_ref + "/decision/export", query_string={
        **query, "snapshot_ref": token, "section": section, "format": fmt})
    assert response.status_code == 200, response.get_json()
    assert response.headers["X-Workbench-Snapshot-Ref"] == token
    assert response.headers["X-Workbench-Run-Ref"] == run_ref
    if fmt == "csv":
        reader = csv.DictReader(io.StringIO(response.data.decode("utf-8-sig")))
        rows = list(reader)
        assert reader.fieldnames == list(UNIFIED_PROCESS_CSV_HEADERS)
    else:
        book = load_workbook(io.BytesIO(response.data), read_only=True, data_only=False)
        try:
            if section == "process":
                assert book.sheetnames == list(PROCESS_SHEETS) + ["指标计算方式", "比较范围"]
            assert all(book.sheetnames.count(title) == 1 for title in PROCESS_SHEETS)
            rows = []
            for title in PROCESS_SHEETS:
                sheet = book[title]
                headers = [cell.value for cell in next(sheet.iter_rows(max_row=1))]
                for cells_row in sheet.iter_rows(min_row=2, max_col=len(headers)):
                    for cell in cells_row:
                        # 是否格写“是 / 否”文本，过程各表不留原生布尔格。
                        assert type(cell.value) is not bool, (title, cell.value)
                        if type(cell.value) is str:
                            assert cell.data_type == "s" and cell.number_format == "@"
                        elif type(cell.value) in (int, float):
                            assert cell.data_type == "n"
                    rows.append(dict(zip(headers, [cell.value for cell in cells_row])))
            # 「比较范围」附页每行是“项目、内容”两格；只读模式不回读行尾的空格子，按两列补齐。
            scope = {row[0]: row[1] for row in book["比较范围"].iter_rows(max_col=2, values_only=True)}
        finally:
            book.close()
        # 过程范围写本次实际导出的优化方向，与“目标预算”逐行同序；筛选条件仍是入口所选的那一个方向。
        directions = "、".join(row["优化方向名称"] for row in rows if row["record_kind"] == "objective_budget")
        assert scope["过程范围"] == "本轮共同计算；本次导出的优化方向：" + directions
        entry_filters = scope["筛选条件"]
        assert type(entry_filters) is str
        assert "优化方向：" + OBJECTIVE_SPECS[query["objective"]].process_label in entry_filters.split(" · ")
    if section == "process":
        assert int(response.headers["X-Workbench-Row-Count"]) == len(rows)
    return rows


YES_NO = {True: "是", False: "否"}
# 行里是文本的格按文本写：数字样式或公式前缀的文本在 CSV 里加一撇，与表头叫什么无关。
_NUMBER_LIKE = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")


def exported_value(row, label, value, fmt):
    actual = row[label]
    if type(value) in (int, float):
        assert float(actual) == pytest.approx(value, rel=1e-12, abs=1e-9), label
    elif fmt == "csv":
        expected = "" if value is None else value
        if type(value) is str and (value.lstrip().startswith(("=", "+", "-", "@")) or _NUMBER_LIKE.fullmatch(value)):
            expected = "'" + value
        assert actual == expected, (label, actual, expected)
    else:
        assert actual == (None if value == "" else value), label


def check_scope_exports(rows, scopes, fmt):
    groups = [row for row in rows if row["record_kind"] == "score_scope"]
    members = [row for row in rows if row["record_kind"] == "scope_member"]
    assert len(groups) == len(scopes)
    expected_members = [(ref, kind, index, member) for ref, scope in scopes.items()
                        for kind, field in (("已安排工序", "scheduled_operation_refs"),
                                            ("已排齐批次", "complete_batch_refs"))
                        for index, member in enumerate(scope[field], 1)]
    assert len(members) == len(expected_members)
    for row, (ref, kind, index, member) in zip(members, expected_members):
        for label, value in (("评价范围编号", ref), ("成员类型", kind), ("成员顺序", index),
                             ("成员永久编号", member)):
            exported_value(row, label, value, fmt)
    for row, (ref, scope) in zip(groups, scopes.items()):
        for label, value in (("评价范围编号", ref), ("目标评价范围", PROCESS_SCOPE_LABELS[scope["objective_scope"]]),
                             ("评分分量已知", YES_NO[scope["components_known"]]), ("本次工序已排齐", YES_NO[scope["is_complete"]]),
                             ("已排工序成员数", len(scope["scheduled_operation_refs"])),
                             ("排齐批次成员数", len(scope["complete_batch_refs"]))):
            exported_value(row, label, value, fmt)


def test_real_shared_process_queries_and_exports_preserve_one_snapshot(candidate_case, monkeypatch):
    case = candidate_case
    case.config(algo_mode="improve", dispatch_mode="sgs", dispatch_rule="slack", time_budget_seconds=1, objective="min_overdue")
    run_ref, refs = compute(case)
    assert 1 <= len(refs) <= 3
    raw = json.loads(case.conn.execute("SELECT process_json FROM WorkbenchRunDecisionReadModels WHERE run_ref=?", (run_ref,)).fetchone()[0])
    artifacts = {row[0]: json.loads(row[1]) for row in case.conn.execute(
        "SELECT candidate_ref,artifact_json FROM WorkbenchRunCandidates WHERE run_ref=? ORDER BY sequence", (run_ref,))}
    assert raw["version"] == UNIFIED_PROCESS_VERSION
    assert raw["primary_objective"] == "min_overdue" and raw["target_objectives"] == ["min_overdue", "min_tardiness", "min_changeover"]
    assert raw["budget"]["configured_seconds"] == 1
    events = {row["event_id"]: row for row in raw["events"]}
    client, statements = api(case)
    query = {"selected_candidate_ref": refs[-1], "reference_candidate_ref": refs[0]}
    path = BASE + "/runs/" + run_ref + "/decision/process"
    units = {"min_overdue": ("overdue_count", "批次"), "min_tardiness": ("total_tardiness_hours", "小时"),
             "min_changeover": ("changeover_count", "次")}
    with retained(case.conn):
        overview = decision_summary(client, run_ref, **query)
        statements.clear()
        initial = detail(client, run_ref, "process", **query)
        data = initial["data"]
        reads = [sql.upper() for sql in statements if sql.lstrip().upper().startswith("SELECT")]
        assert not any(any(column in sql for column in ("FACTS_JSON", "EXECUTION_JSON", "RECEIPT_JSON", "ARTIFACT_JSON", "PAYLOAD_JSON")) for sql in reads)
        assert data["process_version"] == UNIFIED_PROCESS_VERSION
        assert data["scope"]["selected_candidate_ref"] == refs[-1] and data["scope"]["reference"]["candidate_ref"] == refs[0]
        assert data["candidate"]["candidate_ref"] == data["filters"]["process_candidate_ref"] == refs[-1]
        assert data["filters"]["objective"] == data["selected_objective"]["name"] == raw["primary_objective"]
        assert data["counts"] == raw["counts"] and data["budget"] == raw["budget"]
        assert data["summary"]["elapsed_ms"] == raw["elapsed_ms"] and data["stop_reason"] == raw["stop_reason"]
        assert set(data["summary"]) == {"elapsed_ms", "first_complete_elapsed_ms", "first_improvement_elapsed_ms", "last_improvement_elapsed_ms"}
        for field in ("first_improvement_elapsed_ms", "last_improvement_elapsed_ms"):
            assert data["summary"][field] == raw["targets"][raw["primary_objective"]][field]
        complete_times = [event["elapsed_ms"] for event in raw["events"] if event["event_type"] == "archive_observation"
                          and event["verified"] is True and raw["scopes"][event["scope_ref"]]["is_complete"] is True]
        assert data["summary"]["first_complete_elapsed_ms"] == min(complete_times)
        expected_scopes = {
            k: {
                "scheduled_operation_count": len(v["scheduled_operation_refs"]),
                "complete_batch_count": len(v["complete_batch_refs"]),
                "objective_scope": v["objective_scope"],
                "components_known": v["components_known"],
                "is_complete": v["is_complete"],
            }
            for k, v in raw["scopes"].items()
        }
        assert data["scopes"] == expected_scopes and data["bridges"] == raw["bridges"]
        explicit = detail(client, run_ref, "process", **dict(query, objective=raw["primary_objective"], snapshot_ref=initial["meta"]["snapshot_ref"]))
        assert all(explicit["meta"][key] == initial["meta"][key] for key in ("snapshot_ref", "as_of"))
        assert explicit["data"] == data
        assert {candidate["candidate_ref"] for candidate in data["candidates"]} == set(refs)
        for ref in refs:
            anchored = detail(client, run_ref, "process", **dict(query, process_candidate_ref=ref))["data"]
            assert anchored["scope"] == data["scope"] and anchored["baseline"] == data["baseline"]
            assert anchored["summary"] == data["summary"] and anchored["counts"] == data["counts"]
            assert anchored["candidate"]["candidate_ref"] == ref
            for field in ("representative_objectives", "origin", "first_found_elapsed_ms", "search_evidence_ref"):
                assert anchored["candidate"][field] == artifacts[ref][field]
            evidence = anchored["candidate"]["search_evidence_ref"]
            assert evidence["run_ref"] == run_ref and anchored["source_event"] == events[evidence["source_event_id"]]
        for objective in raw["target_objectives"]:
            current = detail(client, run_ref, "process", **dict(query, objective=objective, record_kind="progress", size=50))["data"]
            descriptor = current["selected_objective"]
            metric, unit = units[objective]
            assert (descriptor["primary_metric_key"], descriptor["unit"]) == (metric, unit)
            assert current["scope"] == data["scope"]
            assert current["summary"] == {**data["summary"], **{field: raw["targets"][objective][field]
                for field in ("first_improvement_elapsed_ms", "last_improvement_elapsed_ms")}}
            expected_objective_actions = [action for action in raw["actions"] if action["search_objective"] == objective]
            assert "actions" not in current and current["budget"]["objectives"][objective]["action_count"] == len(expected_objective_actions)
            assert current["progress"]["sampling"] == raw["targets"][objective]["sampling"]
            assert current["progress"]["winner_reason_code"] is None
            assert current["progress"]["winner_reason_text"] is None
            assert "final" in current["progress"]["points"][-1]["flags"]
            assert 1 <= len(current["progress"]["points"]) <= 200
            for point, saved in zip(current["progress"]["points"], raw["targets"][objective]["points"]):
                assert all(point[key] == value for key, value in saved.items())
                assert point["phase"] == events[point["source_event_id"]]["phase"]
                assert point["verified"] == events[point["source_event_id"]]["verified"]
                assert point["primary_value"] == point["score"][point["field_order"].index(metric)]
            event_order = detail(client, run_ref, "process", **dict(query, objective=objective, record_kind="progress", sort="event_index", size=50))["data"]
            assert [point["source_event_id"] for point in event_order["items"]] == sorted(point["source_event_id"] for point in current["progress"]["points"])[:50]
        primary_actions = [action for action in raw["actions"] if action["search_objective"] == raw["primary_objective"]]
        actions = detail(client, run_ref, "process", **dict(query, record_kind="attempts", sort="rank", order="desc", size=50))["data"]
        assert "actions" not in data and "actions" not in actions and data["items"] == primary_actions[:20]
        assert [action["action_id"] for action in actions["items"]] == sorted((action["action_id"] for action in primary_actions), reverse=True)[:50]
        assert all("rank" not in action and "primary_value" not in action for action in actions["items"])
        progress_query = dict(query, process_candidate_ref=refs[0], objective="min_tardiness", record_kind="progress", sort="elapsed_ms", order="desc")
        first = detail(client, run_ref, "process", **progress_query)
        token = first["meta"]["snapshot_ref"]
        assert first["data"]["scope"] == data["scope"]
        second = detail(client, run_ref, "process", **dict(progress_query, page=2, snapshot_ref=token))
        wide = detail(client, run_ref, "process", **dict(progress_query, size=50, snapshot_ref=token))
        assert all(second["meta"][key] == wide["meta"][key] == first["meta"][key] for key in ("snapshot_ref", "as_of"))
        assert first["data"]["items"] + second["data"]["items"] == wide["data"]["items"][:40]
        total = first["data"]["page"]["total"]
        empty = detail(client, run_ref, "process", **dict(progress_query, page=(total + 19) // 20 + 1, snapshot_ref=token))["data"]
        assert empty["items"] == [] and empty["page"]["total"] == total and empty["page"]["has_more"] is False
        assert first["data"]["page"]["size"] == 20 and wide["data"]["page"]["size"] == 50
        projections = []
        for module, attr in (
            (decision_process, "project_unified_process"),
            (decision_process_export, "project_objective_process"),
        ):
            monkeypatch.setattr(module, attr, lambda *args, _project=getattr(module, attr), **kwargs:
                                projections.append(kwargs["objective"]) or _project(*args, **kwargs))
        export_path = BASE + "/runs/" + run_ref + "/decision/export"
        statements.clear()
        for changed in ({"objective": "min_overdue"}, {"order": "asc"}, {"sort": "event_index"}):
            expect_error(client, path, dict(progress_query, snapshot_ref=token, **changed), 409, "snapshot_stale")
            for section, fmt in (("process", "csv"), ("process", "xlsx"), ("all", "xlsx")):
                expect_error(client, export_path, dict(progress_query, snapshot_ref=token, section=section, format=fmt,
                                                       filter_section="process", **changed), 409, "snapshot_stale")
        # A stale binding is rejected from the resolved candidate and direction before the saved process is read or projected.
        assert projections == [] and not any("PROCESS_JSON" in sql.upper() for sql in statements)
        from web.read_cache import get_read_cache

        get_read_cache(case.app).clear()
        statements.clear()
        assert detail(client, run_ref, "process", **dict(progress_query, snapshot_ref=token))["data"]["items"] == first["data"]["items"]
        assert projections == ["min_tardiness"] and sum("PROCESS_JSON" in sql.upper() for sql in statements) == 1
        statements.clear()
        for invalid in ({"objective": "min_weighted_tardiness"}, {"record_kind": "raw"}, {"record_kind": "attempts", "sort": "event_index"},
                        {"record_kind": "attempts", "sort": "primary_value"}, {"page": 0}, {"size": 27}, {"order": "random"}):
            expect_error(client, path, dict(query, **invalid), 422, "invalid_input")
        assert not any("PROCESS_JSON" in sql.upper() for sql in statements)
        for name in ("process_candidate_ref", "selected_candidate_ref", "reference_candidate_ref"):
            for bad_value in ("bad", ""):
                expect_error(client, path, dict(query, **{name: bad_value}), 400, "invalid_input")
        expect_error(client, path, dict(query, process_candidate_ref="f" * 48), 404, "entity_not_found")
        expect_error(client, BASE + "/runs/" + "e" * 48 + "/decision/process", {}, 404, "entity_not_found")
        progress = first["data"]
        expected_points = sorted(sorted(progress["progress"]["points"], key=lambda point: point["source_event_id"]), key=lambda point: point["elapsed_ms"], reverse=True)
        expected_actions = sorted((action for action in raw["actions"] if action["search_objective"] == "min_tardiness"), key=lambda action: action["action_id"], reverse=True)
        for fmt in ("csv", "xlsx"):
            rows = process_download(client, run_ref, progress_query, token, fmt=fmt)
            summary = [row for row in rows if row["record_kind"] == "run_process_summary"]
            assert len(summary) == 1
            for label, value in (("过程版本", UNIFIED_PROCESS_VERSION), ("共同总耗时（毫秒）", raw["elapsed_ms"]),
                                 ("首次完整解（毫秒）", data["summary"]["first_complete_elapsed_ms"]),
                                 ("共同实际排程调用数", raw["counts"]["actual_decoder_calls"]),
                                 ("查看过程候选编号", progress["candidate"]["candidate_ref"]), ("查看过程来源事件编号", progress["source_event"]["event_id"]),
                                 ("共同计时来源", "共同计算计时"),
                                 ("停止原因", PROCESS_REASON_LABELS[raw["stop_reason"]]),
                                 ("主目标", OBJECTIVE_SPECS[raw["primary_objective"]].process_label)):
                exported_value(summary[0], label, value, fmt)
            assert "T" in first["meta"]["as_of"]
            for row in rows:
                for label, value in (("读取编号", token), ("读取时间", first["meta"]["as_of"].replace("T", " ")),
                                     ("排产编号", run_ref), ("归档编号", run_ref),
                                     ("保存推荐候选编号", overview["data"]["recommendation"]["candidate_ref"]),
                                     ("当前查看候选编号", refs[-1]), ("查看基准编号", refs[0])):
                    exported_value(row, label, value, fmt)
            budgets = [row for row in rows if row["record_kind"] == "objective_budget"]
            assert len(budgets) == 1 and budgets[0]["优化方向"] == "min_tardiness"
            exported_value(budgets[0], "首次真实评分改善（毫秒）", progress["summary"]["first_improvement_elapsed_ms"], fmt)
            exported_value(budgets[0], "最后真实评分改善（毫秒）", progress["summary"]["last_improvement_elapsed_ms"], fmt)
            exported_value(budgets[0], "方向无赢家原因码", None, fmt)
            exported_value(budgets[0], "方向无赢家原因", None, fmt)
            points = [row for row in rows if row["record_kind"] == "progress_point"]
            assert len(points) == len(expected_points)
            for row, point in zip(points, expected_points):
                for label, value in (("累计共同耗时（毫秒）", point["elapsed_ms"]), ("来源事件编号", point["source_event_id"]),
                                     ("评价范围编号", point["scope_ref"]), ("连续段", point["segment"]), ("业务主值", point["primary_value"]),
                                     ("已验证", YES_NO[point["verified"]]), ("主指标单位", "小时"),
                                     ("阶段", SEARCH_STAGE_LABELS[point["phase"]]), ("实际来源", SEARCH_STAGE_LABELS[point["origin"]])):
                    exported_value(row, label, value, fmt)
                fields = {field["key"]: field for field in progress["selected_objective"]["score_fields"]}
                for index, (key, value) in enumerate(zip(point["field_order"], point["score"])):
                    exported_value(row, "评分分量" + str(index), value, fmt)
                    exported_value(row, "评分分量" + str(index) + "指标key", key, fmt)
                    exported_value(row, "评分分量" + str(index) + "单位", fields[key]["unit"], fmt)
            exported_actions = [row for row in rows if row["record_kind"] == "search_action"]
            assert len(exported_actions) == len(expected_actions)
            for row, action in zip(exported_actions, expected_actions):
                for label, value in (("动作编号", action["action_id"]), ("动作实际耗时（毫秒）", action["elapsed_ms"]),
                                     ("动作新增决策数", action["new_decisions"]), ("动作复用决策数", action["reused_decisions"])):
                    exported_value(row, label, value, fmt)
            check_scope_exports(rows, raw["scopes"], fmt)
        all_rows = process_download(client, run_ref, {**progress_query, "filter_section": "process"}, token, fmt="xlsx", section="all")
        all_summary = [row for row in all_rows if row["record_kind"] == "run_process_summary"]
        assert len(all_summary) == 1
        assert all_summary[0]["查看过程候选编号"] == progress["candidate"]["candidate_ref"]
        assert all_summary[0]["查看过程来源事件编号"] == progress["source_event"]["event_id"]
        assert all(row["读取编号"] == token and row["当前查看候选编号"] == query["selected_candidate_ref"]
                   and row["查看基准编号"] == query["reference_candidate_ref"] for row in all_rows)
        current_points = [row for row in all_rows if row["record_kind"] == "progress_point" and row["优化方向"] == "min_tardiness"]
        assert [row["累计共同耗时（毫秒）"] for row in current_points] == [point["elapsed_ms"] for point in expected_points]
        assert [row["优化方向"] for row in all_rows if row["record_kind"] == "objective_budget"] == raw["target_objectives"]
        for row in all_rows:
            if row["record_kind"] == "objective_budget":
                target = raw["targets"][row["优化方向"]]
                exported_value(row, "首次真实评分改善（毫秒）", target["first_improvement_elapsed_ms"], "xlsx")
                exported_value(row, "最后真实评分改善（毫秒）", target["last_improvement_elapsed_ms"], "xlsx")
                exported_value(row, "方向无赢家原因码", None, "xlsx")
                exported_value(row, "方向无赢家原因", None, "xlsx")
        assert sum(row["record_kind"] == "search_action" for row in all_rows) == len(raw["actions"])
        check_scope_exports(all_rows, raw["scopes"], "xlsx")
        sources = collect_process_export_sources(client, run_ref, query, overview, scope_members=raw["scopes"])
        assert [sources["objectives"][objective]["actions"] for objective in raw["target_objectives"]] == [
            [action for action in raw["actions"] if action["search_objective"] == objective]
            for objective in raw["target_objectives"]
        ]
        expected_export = process_export_expected(overview, sources)
        assert [row["动作编号"] for row in expected_export["搜索动作"]] == [
            action["action_id"]
            for objective in raw["target_objectives"]
            for action in raw["actions"]
            if action["search_objective"] == objective
        ]
        # The complete export of the default process view, bound to the screen snapshot, equals the oracle in all eight tables.
        response = client.get(BASE + "/runs/" + run_ref + "/decision/export", query_string={
            **query, "snapshot_ref": overview["meta"]["snapshot_ref"], "section": "all", "format": "xlsx"})
        assert response.status_code == 200, response.get_json()
        book = load_workbook(io.BytesIO(response.data), read_only=True, data_only=False)
        try:
            for title, rows in expected_export.items():
                check_process_export_sheet(book[title], rows, title)
        finally:
            book.close()
        assert decision_summary(client, run_ref, **query)["data"]["selection_basis"] == overview["data"]["selection_basis"]


def test_strategy_cards_incomparable_winner_reason_aligns_across_process_api_csv_and_xlsx(candidate_case):
    """A9：三卡部分解不可比时，过程 API、单方向 CSV/XLSX 与整册八表导出均输出精确无赢家原因码与中文文案，且无伪 final。"""
    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=4, due_date='2026-09-09', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=1.0 WHERE id=?", (case.op_id,))
    case.conn.commit()
    _, v1_refs = compute(case, case.settings("B1", start_date="2026-09-09", end_date="2026-09-09"))
    adopter = adoption_service(case.conn)
    checked = adopter.preview(v1_refs[0])
    assert checked["validation"]["can_adopt"] is True
    assert adopter.adopt(v1_refs[0], checked["write_context"]["write_token"], "a9-process-adopt-v1", INTENT)["result"] == "committed"

    case.batch("R1", quantity=8, due_date="2026-09-09", priority="critical")
    case.operation("R1", setup_hours=0, unit_hours=1.0)
    case.conn.commit()
    accepted = case.accept(key="a9-process-run-v2-key", settings=case.settings("R1", start_date="2026-09-09", end_date="2026-09-09"))
    executed = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert executed is not None
    run_ref, refs = executed["run_ref"], [row["candidate_ref"] for row in executed["candidates"]]
    raw = json.loads(case.conn.execute(
        "SELECT process_json FROM WorkbenchRunDecisionReadModels WHERE run_ref=?", (run_ref,)
    ).fetchone()[0])
    expected_code = "partial_scopes_incomparable"
    expected_text = objective_winner_reason_text(expected_code)
    client, _ = api(case)
    query = {"selected_candidate_ref": refs[0], "reference_candidate_ref": refs[-1]}
    with retained(case.conn):
        overview = decision_summary(client, run_ref, **query)
        basis = overview["data"]["selection_basis"]
        assert basis["objective_winner_reasons"] == {obj: expected_code for obj in raw["target_objectives"]}
        for objective in raw["target_objectives"]:
            resp = detail(client, run_ref, "process", **dict(query, objective=objective, record_kind="progress", size=50))
            progress = resp["data"]["progress"]
            assert progress["winner_reason_code"] == expected_code
            assert progress["winner_reason_text"] == expected_text
            assert all("final" not in pt["flags"] for pt in progress["points"])
            token = resp["meta"]["snapshot_ref"]
            for fmt in ("csv", "xlsx"):
                rows = process_download(
                    client, run_ref, dict(query, objective=objective, record_kind="progress"), token, fmt=fmt
                )
                budget, = [r for r in rows if r["record_kind"] == "objective_budget"]
                exported_value(budget, "方向无赢家原因码", expected_code, fmt)
                exported_value(budget, "方向无赢家原因", expected_text, fmt)
        sources = collect_process_export_sources(client, run_ref, query, overview, scope_members=raw["scopes"])
        expected_export = process_export_expected(overview, sources)
        assert [(r["优化方向"], r["方向无赢家原因码"], r["方向无赢家原因"]) for r in expected_export["目标预算"]] == [
            (obj, expected_code, expected_text) for obj in raw["target_objectives"]
        ]
        response = client.get(BASE + "/runs/" + run_ref + "/decision/export", query_string={
            **query, "snapshot_ref": overview["meta"]["snapshot_ref"], "section": "all", "format": "xlsx"})
        assert response.status_code == 200, response.get_json()
        book = load_workbook(io.BytesIO(response.data), read_only=True, data_only=False)
        try:
            for title, rows in expected_export.items():
                check_process_export_sheet(book[title], rows, title)
        finally:
            book.close()


def test_known_wrong_scope_continuations_stop_after_the_run_lookup(candidate_case):
    """A7：真实过程票换目标、资源票换压力筛选、逐日票换粒度，或明细票读总览、摘要、联合工作区与总览导出，
    只点查一次作业即 409，不读决策头、成员、候选摘要和过程；同票翻页照常复用，作业不存在仍先报 404。"""
    case = candidate_case
    case.config(algo_mode="improve", dispatch_mode="sgs", dispatch_rule="slack", time_budget_seconds=1, objective="min_overdue")
    run_ref, refs = compute(case)
    client, statements = api(case)
    query = {"selected_candidate_ref": refs[-1], "reference_candidate_ref": refs[0]}
    path = BASE + "/runs/" + run_ref + "/decision"
    with retained(case.conn):
        process = detail(client, run_ref, "process", **dict(query, objective="min_tardiness"))
        resources = detail(client, run_ref, "resources", **query)
        resource_ref = resources["data"]["items"][0]["resource_ref"]
        days = detail(client, run_ref, "resource-days", **dict(query, resource_ref=resource_ref))
        process_token, resource_token = process["meta"]["snapshot_ref"], resources["meta"]["snapshot_ref"]
        for section, params, issued in (("process", dict(query, objective="min_tardiness", page=2), process),
                                        ("resources", dict(query, size=50), resources),
                                        ("resource-days", dict(query, resource_ref=resource_ref, page=2), days)):
            reused = detail(client, run_ref, section, **dict(params, snapshot_ref=issued["meta"]["snapshot_ref"]))
            assert all(reused["meta"][key] == issued["meta"][key] for key in ("snapshot_ref", "as_of"))
        changed_process = dict(query, objective="min_overdue", snapshot_ref=process_token)
        stale = [("/process", changed_process),
                 ("/resources", dict(query, pressure_filter="high_pressure", snapshot_ref=resource_token)),
                 ("/resource-days", dict(query, resource_ref=resource_ref, grain="week", snapshot_ref=days["meta"]["snapshot_ref"]))]
        stale += [("/export", dict(changed_process, section=section, format=fmt, filter_section="process"))
                  for section, fmt in (("process", "csv"), ("process", "xlsx"), ("all", "xlsx"))]
        for token in (process_token, resource_token):
            stale += [(leaf, dict(query, snapshot_ref=token)) for leaf in ("", "/summary", "/resource-workspace")]
            stale += [("/export", dict(query, snapshot_ref=token, section=section, format=fmt))
                      for section, fmt in (("overview", "csv"), ("all", "xlsx"))]
        for leaf, params in stale:
            statements.clear()
            response = client.get(path + leaf, query_string=params)
            assert response.status_code == 409 and response.get_json()["error"]["code"] == "snapshot_stale", (leaf, params)
            reads = [sql for sql in statements if sql.lstrip().upper().startswith("SELECT")]
            assert len(reads) == 1 and "FROM WORKBENCHRUNJOBS WHERE RUN_REF=" in " ".join(reads[0].upper().split()), (leaf, reads)
        missing = BASE + "/runs/" + "e" * 48 + "/decision"
        for leaf, params in (("/process", changed_process), ("/export", dict(query, snapshot_ref=resource_token, format="csv"))):
            expect_error(client, missing + leaf, params, 404, "entity_not_found")
