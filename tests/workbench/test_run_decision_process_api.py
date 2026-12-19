"""Shared-run HTTP processes and public search summaries preserve saved evidence."""

import csv
import io
import json
import re
from contextlib import nullcontext
from datetime import datetime
from itertools import islice

import pytest
from openpyxl import load_workbook

from core.infrastructure import wire_codec
from core.models.duration import HOUR_US
from core.models.objective import OBJECTIVE_SPECS
from core.models.workbench_run_artifact import UNIFIED_PROCESS_VERSION
from core.models.workbench_terms import (
    PROCESS_SCOPE_LABELS,
    PROCESS_STOP_REASON_LABELS,
    SEARCH_DEPTH_TIER_LABELS,
    SEARCH_STAGE_LABELS,
)
from core.services.workbench.facts.decision_selection_explanation import objective_winner_reason_text
from core.services.workbench.run import decision_process, decision_process_export
from core.services.workbench.run.decision_process_export import UNIFIED_PROCESS_CSV_HEADERS
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.decision_export_oracle_support import (
    check_process_export_sheet,
    collect_process_export_sources,
    process_export_expected,
)
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.run_candidate_adoption_support import service as adoption_service
from tests.workbench.run_candidate_support import BASE, api, compute, compute_two_objectives, retained, traced_api
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.test_run_decision_api import decision_summary
from tests.workbench.test_run_decision_impact_api import detail
from web.read_cache import get_read_cache

PROCESS_SHEETS = ("共同计算", "目标预算", "进步事件", "搜索阶段", "评价范围", "范围成员")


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
    """一次真实共同优化保存两个不同的业务代表候选：过程页按所选候选切换锚点，各方向、各页与导出都读同一份保存过程。"""
    case = candidate_case
    run_ref, refs = compute_two_objectives(case)
    assert len(set(refs)) == 2
    raw = json.loads(case.conn.execute("SELECT process_json FROM WorkbenchRunDecisionReadModels WHERE run_ref=?", (run_ref,)).fetchone()[0])
    artifacts = {row[0]: json.loads(row[1]) for row in case.conn.execute(
        "SELECT candidate_ref,artifact_json FROM WorkbenchRunCandidates WHERE run_ref=? ORDER BY sequence", (run_ref,))}
    assert raw["version"] == UNIFIED_PROCESS_VERSION
    assert raw["primary_objective"] == "min_overdue" and raw["target_objectives"] == ["min_overdue", "min_tardiness", "min_changeover"]
    assert raw["search_depth_tier"] == "fast"
    client, statements = traced_api(case)
    query = {"selected_candidate_ref": refs[-1], "reference_candidate_ref": refs[0]}
    path = BASE + "/runs/" + run_ref + "/decision/process"
    units = {"min_overdue": ("overdue_count", "批次"), "min_tardiness": ("total_tardiness_hours", "小时"),
             "min_changeover": ("changeover_count", "次")}
    known_scopes = {ref for ref, scope in raw["scopes"].items() if scope["components_known"]}
    with retained(case.conn):
        overview = decision_summary(client, run_ref, **query)
        initial = detail(client, run_ref, "process", **query)
        data = initial["data"]
        assert data["process_version"] == UNIFIED_PROCESS_VERSION and data["stop_reason"] == raw["stop_reason"]
        assert data["scope"]["selected_candidate_ref"] == refs[-1] and data["scope"]["reference"]["candidate_ref"] == refs[0]
        assert data["candidate"]["candidate_ref"] == data["filters"]["process_candidate_ref"] == refs[-1]
        assert data["filters"]["objective"] == data["selected_objective"]["name"] == raw["primary_objective"]
        assert (data["filters"]["sort"], data["filters"]["order"]) == ("seq", "asc")
        primary = raw["targets"][raw["primary_objective"]]
        assert data["summary"] == {"elapsed_ms": raw["elapsed_ms"], "first_complete_seq": raw["first_complete_seq"],
                                   "first_improvement_seq": primary["first_improvement_seq"],
                                   "last_improvement_seq": primary["last_improvement_seq"]}
        assert data["budget"] == {"search_depth_tier": raw["search_depth_tier"],
                                  **{key: raw[key] for key in ("budget_decodes", "consumed_decodes", "reused_decodes")},
                                  "objectives": {name: {key: raw["targets"][name][key]
                                                        for key in ("objective_status", "allotted_decodes", "consumed_decodes")}
                                                 for name in raw["target_objectives"]}}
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
        assert data["scopes"] == expected_scopes
        explicit = detail(client, run_ref, "process", **dict(query, objective=raw["primary_objective"], snapshot_ref=initial["meta"]["snapshot_ref"]))
        assert all(explicit["meta"][key] == initial["meta"][key] for key in ("snapshot_ref", "as_of"))
        assert explicit["data"] == data
        assert {candidate["candidate_ref"] for candidate in data["candidates"]} == set(refs)
        anchors = {}
        for ref in refs:
            anchored = detail(client, run_ref, "process", **dict(query, process_candidate_ref=ref))["data"]
            assert anchored["scope"] == data["scope"] and anchored["baseline"] == data["baseline"]
            assert anchored["summary"] == data["summary"] and anchored["budget"] == data["budget"]
            assert anchored["candidate"]["candidate_ref"] == ref
            for field in ("representative_objectives", "origin", "first_found_seq"):
                assert anchored["candidate"][field] == artifacts[ref][field]
            anchors[ref] = anchored["candidate"]["first_found_seq"]
            # 候选代表的每个方向里，都保存着首次找到它的那次排法计算：切到这个候选，过程页的锚点落在这个点上。
            represented = artifacts[ref]["representative_objectives"]
            assert represented
            for objective in represented:
                view = detail(client, run_ref, "process", **dict(query, process_candidate_ref=ref, objective=objective,
                                                                 size=50))["data"]
                assert view["candidate"]["candidate_ref"] == ref
                assert [point["seq"] for point in view["progress"]["points"]].count(anchors[ref]) >= 1
        assert len(set(anchors.values())) == 2
        for objective in raw["target_objectives"]:
            target = raw["targets"][objective]
            current = detail(client, run_ref, "process", **dict(query, objective=objective, size=50))["data"]
            descriptor = current["selected_objective"]
            metric, unit = units[objective]
            assert (descriptor["primary_metric_key"], descriptor["unit"]) == (metric, unit)
            assert [field["key"] for field in descriptor["score_fields"]] == target["field_order"]
            assert current["scope"] == data["scope"] and current["stages"] == target["stages"]
            assert current["summary"] == {**data["summary"], "first_improvement_seq": target["first_improvement_seq"],
                                          "last_improvement_seq": target["last_improvement_seq"]}
            assert current["progress"]["event_total_count"] == target["event_total_count"]
            assert current["progress"]["winner_reason_code"] is current["progress"]["winner_reason_text"] is None
            points = current["progress"]["points"]
            assert 1 <= len(points) <= 200 and "final" in points[-1]["flags"]
            assert [{key: value for key, value in point.items() if key != "primary_value"} for point in points] == target["points"]
            for point in points:
                assert point["primary_value"] == (point["score"][target["field_order"].index(metric)]
                                                  if point["scope_ref"] in known_scopes else None)
            assert current["items"] == sorted(points, key=lambda point: point["seq"])[:50]
            ranked = detail(client, run_ref, "process", **dict(query, objective=objective, sort="primary_value", size=50))["data"]
            in_seq = sorted(points, key=lambda point: point["seq"])
            expected = (sorted((point for point in in_seq if point["primary_value"] is not None), key=lambda point: point["primary_value"])
                        + [point for point in in_seq if point["primary_value"] is None])
            assert ranked["items"] == expected[:50]
        progress_query = dict(query, process_candidate_ref=refs[0], objective="min_tardiness", sort="seq", order="desc")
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
        for changed in ({"objective": "min_overdue"}, {"order": "asc"}, {"sort": "primary_value"}):
            expect_error(client, path, dict(progress_query, snapshot_ref=token, **changed), 409, "snapshot_stale")
            for section, fmt in (("process", "csv"), ("process", "xlsx"), ("all", "xlsx")):
                expect_error(client, export_path, dict(progress_query, snapshot_ref=token, section=section, format=fmt,
                                                       filter_section="process", **changed), 409, "snapshot_stale")
        # A stale binding is rejected from the resolved candidate and direction before the saved process is read or projected.
        assert projections == [] and not any("PROCESS_JSON" in sql.upper() for sql in statements)
        get_read_cache(case.app).clear()
        statements.clear()
        assert detail(client, run_ref, "process", **dict(progress_query, snapshot_ref=token))["data"]["items"] == first["data"]["items"]
        # 同一绑定照常读出时读到保存过程，前后拒绝段的零读断言因此不是空跑。
        assert projections == ["min_tardiness"] and any("PROCESS_JSON" in sql.upper() for sql in statements)
        statements.clear()
        for invalid in ({"objective": "min_weighted_tardiness"}, {"record_kind": "progress"}, {"sort": "event_index"},
                        {"sort": "elapsed_ms"}, {"page": 0}, {"size": 27}, {"order": "random"}):
            expect_error(client, path, dict(query, **invalid), 422, "invalid_input")
        assert not any("PROCESS_JSON" in sql.upper() for sql in statements)
        for name in ("process_candidate_ref", "selected_candidate_ref", "reference_candidate_ref"):
            for bad_value in ("bad", ""):
                expect_error(client, path, dict(query, **{name: bad_value}), 400, "invalid_input")
        expect_error(client, path, dict(query, process_candidate_ref="f" * 48), 404, "entity_not_found")
        expect_error(client, BASE + "/runs/" + "e" * 48 + "/decision/process", {}, 404, "entity_not_found")
        progress = first["data"]
        expected_points = sorted(progress["progress"]["points"], key=lambda point: point["seq"], reverse=True)
        fields = progress["selected_objective"]["score_fields"]
        for fmt in ("csv", "xlsx"):
            rows = process_download(client, run_ref, progress_query, token, fmt=fmt)
            summary = [row for row in rows if row["record_kind"] == "run_process_summary"]
            assert len(summary) == 1
            for label, value in (("过程版本", UNIFIED_PROCESS_VERSION), ("共同总耗时（毫秒）", raw["elapsed_ms"]),
                                 ("首个完整解序号", raw["first_complete_seq"]),
                                 ("搜索深度", SEARCH_DEPTH_TIER_LABELS[raw["search_depth_tier"]]),
                                 ("排法计算预算次数", raw["budget_decodes"]), ("已用排法计算次数", raw["consumed_decodes"]),
                                 ("复用排法计算次数", raw["reused_decodes"]),
                                 ("查看过程候选编号", progress["candidate"]["candidate_ref"]),
                                 ("查看过程候选首次发现序号", progress["candidate"]["first_found_seq"]),
                                 ("停止原因", PROCESS_STOP_REASON_LABELS[raw["stop_reason"]]),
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
            exported_value(budgets[0], "首次评分改善序号", progress["summary"]["first_improvement_seq"], fmt)
            exported_value(budgets[0], "最后评分改善序号", progress["summary"]["last_improvement_seq"], fmt)
            exported_value(budgets[0], "进展事件总数", progress["progress"]["event_total_count"], fmt)
            exported_value(budgets[0], "方向无赢家原因码", None, fmt)
            exported_value(budgets[0], "方向无赢家原因", None, fmt)
            points = [row for row in rows if row["record_kind"] == "progress_point"]
            assert len(points) == len(expected_points)
            for row, point in zip(points, expected_points):
                for label, value in (("排法计算序号", point["seq"]), ("评价范围编号", point["scope_ref"]),
                                     ("业务主值", point["primary_value"]), ("主指标单位", "小时"),
                                     ("阶段", SEARCH_STAGE_LABELS[point["phase"]]),
                                     ("实际搜索方向", OBJECTIVE_SPECS[point["search_objective"]].process_label)):
                    exported_value(row, label, value, fmt)
                for index, field in enumerate(fields):
                    exported_value(row, "评分分量" + str(index), point["score"][index] if index < len(point["score"]) else None, fmt)
                    exported_value(row, "评分分量" + str(index) + "指标key", field["key"], fmt)
                    exported_value(row, "评分分量" + str(index) + "单位", field["unit"], fmt)
            check_scope_exports(rows, raw["scopes"], fmt)
        all_rows = process_download(client, run_ref, {**progress_query, "filter_section": "process"}, token, fmt="xlsx", section="all")
        all_summary = [row for row in all_rows if row["record_kind"] == "run_process_summary"]
        assert len(all_summary) == 1
        assert all_summary[0]["查看过程候选编号"] == progress["candidate"]["candidate_ref"]
        assert all_summary[0]["查看过程候选首次发现序号"] == progress["candidate"]["first_found_seq"]
        assert all(row["读取编号"] == token and row["当前查看候选编号"] == query["selected_candidate_ref"]
                   and row["查看基准编号"] == query["reference_candidate_ref"] for row in all_rows)
        current_points = [row for row in all_rows if row["record_kind"] == "progress_point" and row["优化方向"] == "min_tardiness"]
        assert [row["排法计算序号"] for row in current_points] == [point["seq"] for point in expected_points]
        assert [row["优化方向"] for row in all_rows if row["record_kind"] == "objective_budget"] == raw["target_objectives"]
        for row in all_rows:
            if row["record_kind"] == "objective_budget":
                target = raw["targets"][row["优化方向"]]
                exported_value(row, "首次评分改善序号", target["first_improvement_seq"], "xlsx")
                exported_value(row, "最后评分改善序号", target["last_improvement_seq"], "xlsx")
                exported_value(row, "方向无赢家原因码", None, "xlsx")
                exported_value(row, "方向无赢家原因", None, "xlsx")
        assert sum(row["record_kind"] == "stage" for row in all_rows) == sum(
            len(raw["targets"][name]["stages"]) for name in raw["target_objectives"])
        check_scope_exports(all_rows, raw["scopes"], "xlsx")
        sources = collect_process_export_sources(client, run_ref, query, overview, scope_members=raw["scopes"])
        assert [sources["objectives"][objective]["progress"]["points"] for objective in raw["target_objectives"]] == [
            sorted(detail(client, run_ref, "process", **dict(query, objective=objective, size=50))["data"]["progress"]["points"],
                   key=lambda point: point["seq"])
            for objective in raw["target_objectives"]
        ]
        expected_export = process_export_expected(overview, sources)
        # The complete export of the default process view, bound to the screen snapshot, equals the oracle in all six tables.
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
    """A9：三卡部分解不可比时，过程 API、单方向 CSV/XLSX 与整册六表导出均输出精确无赢家原因码与中文文案，且无伪 final。
    待 B2 合并后实跑（依赖 Go 求解切流与 v2 保存过程）。"""
    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=4, due_date='2026-09-09', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.conn.commit()
    _, v1_refs = compute(case, case.settings("B1", start_date="2026-09-09", end_date="2026-09-09"))
    adopter = adoption_service(case.conn)
    checked = adopter.preview(v1_refs[0])
    assert checked["validation"]["can_adopt"] is True
    assert adopter.adopt(v1_refs[0], checked["write_context"]["write_token"], "a9-process-adopt-v1", INTENT)["result"] == "committed"

    case.batch("R1", quantity=8, due_date="2026-09-09", priority="critical")
    case.operation("R1", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    accepted = case.accept(key="a9-process-run-v2-key", settings=case.settings("R1", start_date="2026-09-09", end_date="2026-09-09"))
    executed = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert executed is not None
    run_ref, refs = executed["run_ref"], [row["candidate_ref"] for row in executed["candidates"]]
    raw = json.loads(case.conn.execute(
        "SELECT process_json FROM WorkbenchRunDecisionReadModels WHERE run_ref=?", (run_ref,)
    ).fetchone()[0])
    expected_code = "partial_scopes_incomparable"
    expected_text = objective_winner_reason_text(expected_code)
    client = api(case)
    query = {"selected_candidate_ref": refs[0], "reference_candidate_ref": refs[-1]}
    with retained(case.conn):
        overview = decision_summary(client, run_ref, **query)
        basis = overview["data"]["selection_basis"]
        assert raw["target_objectives"]
        assert basis["objective_winner_reasons"] == {obj: expected_code for obj in raw["target_objectives"]}
        for objective in raw["target_objectives"]:
            resp = detail(client, run_ref, "process", **dict(query, objective=objective, size=50))
            progress = resp["data"]["progress"]
            assert progress["winner_reason_code"] == expected_code
            assert progress["winner_reason_text"] == expected_text
            assert progress["points"] and all("final" not in pt["flags"] for pt in progress["points"])
            token = resp["meta"]["snapshot_ref"]
            for fmt in ("csv", "xlsx"):
                rows = process_download(
                    client, run_ref, dict(query, objective=objective), token, fmt=fmt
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


class _MultiPageProcessHost:
    """在真实 Go 求解回包的线协议层将主方向过程点扩充到 ``point_count``（>20）条，走完整解码与不可变落库，
    把多页分页与导出契约同求解器收敛步数彻底解耦。"""

    def __init__(self, point_count=25):
        self._point_count = point_count

    def run(self, run_ref, request):
        response, elapsed_us = SHARED_SOLVE_HOST.run(run_ref, request)
        points_iter = iter(response.proc_points)
        scores_iter = iter(response.proc_point_scores)
        new_directions, new_points, new_scores = [], [], []
        for row in response.proc_directions:
            dir_points = list(islice(points_iter, row.point_count))
            dir_scores = [list(islice(scores_iter, pt.score_count)) for pt in dir_points]
            if row.objective == wire_codec.SOLVE_OBJ_MIN_CHANGEOVER:
                base_pt, base_sc = dir_points[0], dir_scores[0]
                expanded_pts, expanded_sc = [], []
                for idx in range(self._point_count):
                    if idx == 0:
                        flags = wire_codec.PROC_POINT_FIRST_VALID | wire_codec.PROC_POINT_FIRST_COMPLETE
                        stage = base_pt.stage
                    elif idx == self._point_count - 1:
                        flags = wire_codec.PROC_POINT_FINAL
                        stage = wire_codec.SOLVE_STAGE_ITERATED_GREEDY
                    else:
                        flags = wire_codec.PROC_POINT_STRICT_IMPROVEMENT
                        stage = wire_codec.SOLVE_STAGE_ITERATED_GREEDY
                    expanded_pts.append(base_pt._replace(
                        seq=idx + 1,
                        stage=stage,
                        origin_objective=row.objective,
                        flags=flags,
                    ))
                    sc = list(base_sc)
                    # min_changeover 计分顺序：[failed_ops, changeover_count, ...]
                    sc[1] = sc[1]._replace(hi=0, lo=self._point_count - 1 - idx)
                    expanded_sc.extend(sc)
                consumed = max(row.consumed_decodes, self._point_count)
                new_directions.append(row._replace(
                    point_count=self._point_count,
                    event_total_count=self._point_count,
                    has_improvement=True,
                    first_improvement_seq=2,
                    last_improvement_seq=self._point_count - 1,
                    consumed_decodes=consumed,
                    allotted_decodes=max(row.allotted_decodes, consumed),
                ))
                new_points.extend(expanded_pts)
                new_scores.extend(expanded_sc)
            else:
                new_directions.append(row)
                new_points.extend(dir_points)
                for sc in dir_scores:
                    new_scores.extend(sc)
        total_consumed = max(response.proc_consumed_decodes, self._point_count)
        return response._replace(
            proc_directions=tuple(new_directions),
            proc_points=tuple(new_points),
            proc_point_scores=tuple(new_scores),
            proc_consumed_decodes=total_consumed,
            proc_budget_decodes=max(response.proc_budget_decodes, total_consumed),
        ), elapsed_us


def _run_with_multi_page_process(case, *, point_count=25):
    """经完整 Worker 解码与永久读模型落库，产生主方向恰含 ``point_count`` 条过程点的运行档案。"""
    case.config(algo_mode="improve", search_depth_tier="standard", objective="min_changeover")
    accepted = case.accept(key="multi-page-process-key", settings=case.settings("B1"))
    executed = WorkbenchRunWorker(
        case.conn, clock=datetime.now, solve_host=_MultiPageProcessHost(point_count)
    ).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert executed is not None
    run_ref = executed["run_ref"]
    raw = json.loads(case.conn.execute(
        "SELECT process_json FROM WorkbenchRunDecisionReadModels WHERE run_ref=?",
        (run_ref,),
    ).fetchone()[0])
    return run_ref, raw


def _all_pages(client, run_ref, query):
    """按 ``query`` 从第 1 页读到最后一页（每页 20 条，同一读取编号）：返回读取编号、每页的分页信息与各页拼接的过程点。"""
    first = detail(client, run_ref, "process", **query)
    token, pages, items = first["meta"]["snapshot_ref"], [first["data"]["page"]], list(first["data"]["items"])
    while pages[-1]["has_more"]:
        current = detail(client, run_ref, "process", **dict(query, page=len(pages) + 1, snapshot_ref=token))
        assert current["meta"]["snapshot_ref"] == token and current["data"]["items"]
        pages.append(current["data"]["page"])
        items += current["data"]["items"]
    return token, pages, items, first["data"]["progress"]["points"]


def test_process_pages_through_more_than_one_page_of_saved_events_and_export_keeps_them_all(candidate_case):
    """主方向保存多于 20 个过程点时：总数大于一页、第 1 页说还有下一页、第 2 页不空；各页按排法计算序号
    （升序与稳定降序）拼起来恰是这个方向保存的全部过程点，同一读取编号的过程导出逐行对得上。"""
    case = candidate_case
    run_ref, raw = _run_with_multi_page_process(case, point_count=25)
    saved = raw["targets"]["min_changeover"]["points"]
    assert raw["primary_objective"] == "min_changeover" and len(saved) == 25
    client = api(case)
    with retained(case.conn):
        for order in ("asc", "desc"):
            query = {"objective": "min_changeover", "sort": "seq", "order": order}
            token, pages, items, points = _all_pages(client, run_ref, query)
            assert [{key: value for key, value in point.items() if key != "primary_value"} for point in points] == saved
            assert len(pages) >= 2 and all(page["total"] == len(saved) and page["size"] == 20 for page in pages)
            assert pages[0]["has_more"] is True and pages[-1]["has_more"] is False
            assert items == sorted(points, key=lambda point: point["seq"], reverse=order == "desc")
            response = client.get(BASE + "/runs/" + run_ref + "/decision/export", query_string=dict(
                query, snapshot_ref=token, section="process", format="csv"))
            assert response.status_code == 200, response.get_json()
            exported = [row for row in csv.DictReader(io.StringIO(response.data.decode("utf-8-sig")))
                        if row["record_kind"] == "progress_point"]
            assert len(exported) == len(items)
            for row, point in zip(exported, items):
                for label, value in (("排法计算序号", point["seq"]), ("评价范围编号", point["scope_ref"]),
                                     ("业务主值", point["primary_value"])):
                    exported_value(row, label, value, "csv")


def test_greedy_process_keeps_one_decodes_events_in_saved_order_when_sorted_by_sequence(candidate_case):
    """快速计算只做一次构造：每个方向在同一个排法计算序号上先后保存“首次有效结果”与“最终记录”两个事件。按序号升序或
    降序排都是稳定排序，这两个事件保持保存顺序，不被倒过来。"""
    case = candidate_case
    run_ref, _refs = compute(case)
    raw = json.loads(case.conn.execute("SELECT process_json FROM WorkbenchRunDecisionReadModels WHERE run_ref=?",
                                       (run_ref,)).fetchone()[0])
    assert raw["stop_reason"] == "greedy_single_construction"
    assert PROCESS_STOP_REASON_LABELS[raw["stop_reason"]] == "快速计算完成，未继续迭代改进"
    primary = raw["targets"][raw["primary_objective"]]["points"]
    assert [(point["seq"], point["flags"]) for point in primary] == [(1, ["first_valid", "first_complete"]), (1, ["final"])]
    client = api(case)
    with retained(case.conn):
        for order in ("asc", "desc"):
            items = detail(client, run_ref, "process", sort="seq", order=order)["data"]["items"]
            assert [{key: value for key, value in point.items() if key != "primary_value"} for point in items] == primary


def test_known_wrong_scope_continuations_stop_after_the_run_lookup(candidate_case):
    """A7：真实过程票换目标、资源票换压力筛选、逐日票换粒度，或明细票读总览、摘要、联合工作区与总览导出，
    点查作业后即 409，不读决策头、成员、候选摘要和过程；同票翻页照常复用，作业不存在仍先报 404。"""
    case = candidate_case
    case.config(algo_mode="improve", dispatch_mode="sgs", dispatch_rule="slack", search_depth_tier="fast", objective="min_overdue")
    run_ref, refs = compute(case)
    client, statements = traced_api(case)
    query = {"selected_candidate_ref": refs[-1], "reference_candidate_ref": refs[0]}
    path = BASE + "/runs/" + run_ref + "/decision"
    # 决策头、成员、过程与候选摘要所在的两张读模型表。
    read_models = ("WORKBENCHRUNDECISIONREADMODELS", "WORKBENCHRUNCANDIDATEREADMODELS")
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
            reads = [" ".join(sql.upper().split()) for sql in statements if sql.lstrip().upper().startswith("SELECT")]
            assert any("FROM WORKBENCHRUNJOBS WHERE RUN_REF=" in sql for sql in reads), (leaf, reads)
            assert not any(table in sql for sql in reads for table in read_models), (leaf, reads)
        missing = BASE + "/runs/" + "e" * 48 + "/decision"
        for leaf, params in (("/process", changed_process), ("/export", dict(query, snapshot_ref=resource_token, format="csv"))):
            expect_error(client, missing + leaf, params, 404, "entity_not_found")
