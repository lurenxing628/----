"""铁律①回归：回看已发布正式版本只读这一版自有的排程行、版本批头与待料工序。

经真实排产与采用发布 V1（B1 未开工、B2 正常）后，按批次真实依赖顺序删除 B1、改 B1 的交期与零件名，或删除后
用同一批次号重建新的 B1（新身份）：回看 V1 的工作区、续页、产能日历、窄窗甘特计数、导出与交付率都照常读出，
交期、零件名与批次永久编号仍是发布时的值，不串到活表的新批次。
"""

import csv
from io import StringIO

import pytest

from core.models.duration import HOUR_US
from tests.workbench.batch_support import delete_batch, withdraw_batch
from tests.workbench.plan_read_support import make_api
from tests.workbench.run_candidate_adoption_support import INTENT, service
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_candidate_support import compute

DAY = "2026-09-09"
# 导出里随读快照变化的两列（数据版本、读取时间）之外，每一格都应与发布后的首读一致。
_SNAPSHOT_COLUMNS = ("数据版本", "读取时间")


def _publish_v1(case):
    case.conn.execute("UPDATE Batches SET due_date='2026-09-20', part_name='发布时零件一' WHERE batch_id='B1'")
    case.batch("B2", due_date="2026-09-21", part_name="零件二")
    case.operation("B2", unit_us=HOUR_US)
    case.conn.commit()
    _, refs = compute(case, case.settings("B1", "B2", start_date=DAY))
    adopter = service(case.conn)
    preview = adopter.preview(refs[0])
    assert preview["validation"]["can_adopt"] is True, preview
    return adopter.adopt(refs[0], preview["write_context"]["write_token"], "archive-plan-reads-v1", INTENT)[
        "data"
    ]["official_plan"]


def _delete_b1(case):
    """B1 在已发布的正式计划里：先经公开撤出命令撤出，再经公开批量删除删掉，两条命令各自开事务并提交。"""
    withdraw_batch(case.conn, "B1")
    delete_batch(case.conn, "B1")


def _mutate(case, change):
    if change == "deleted":
        _delete_b1(case)
    elif change == "due_changed":
        case.conn.execute("UPDATE Batches SET due_date='2026-12-31', part_name='改后零件一' WHERE batch_id='B1'")
    else:
        _delete_b1(case)
        case.batch("B1", due_date="2026-12-31", part_name="重建零件一")
        case.operation("B1", unit_us=2 * HOUR_US)
    case.conn.commit()


def _export_rows(response):
    assert response.status_code == 200, response.get_data(as_text=True)
    rows = list(csv.DictReader(StringIO(response.get_data().decode("utf-8-sig"))))
    return [{key: value for key, value in row.items() if key not in _SNAPSHOT_COLUMNS} for row in rows]


def _read_version(api, plan_ref, window):
    path = "/" + plan_ref
    whole = api.read(path + "/workspace")
    token = whole["meta"]["snapshot_ref"]
    data = whole["data"]
    pages = [
        api.read(path + "/tasks", snapshot_ref=token, page=page, size=1)["data"]["tasks"]
        for page in range(1, data["task_count"] + 1)
    ]
    capacity = api.read(path + "/capacity", snapshot_ref=token)["data"]
    narrow = api.read(path + "/workspace", **window)
    narrow_graph = api.read(
        path + "/gantt-graph", snapshot_ref=narrow["meta"]["snapshot_ref"], **window
    )["data"]["gantt_graph"]
    return {
        "tasks": data["tasks"],
        "pages": pages,
        "delivery": data["projections"]["delivery_risks"],
        "calendar": data["projections"]["calendar"],
        "occupancy": data["projections"]["occupancy"],
        "capacity": capacity,
        "narrow_node_count": narrow["data"]["gantt_graph"]["node_count"],
        "narrow_graph_nodes": len(narrow_graph["nodes"]),
        "narrow_delivery": narrow["data"]["projections"]["delivery_risks"],
        "export": _export_rows(api.get(path + "/export", snapshot_ref=token, format="csv")),
    }


@pytest.mark.parametrize("change", ["deleted", "due_changed", "recreated"])
def test_published_version_reads_only_its_own_archive_after_batch_changes(candidate_case, change):
    case = candidate_case
    v1 = _publish_v1(case)
    old_b1_ref = case.ref("batch", "B1")
    b1_start = case.conn.execute(
        "SELECT start_time FROM Schedule WHERE version=? AND batch_id='B1' ORDER BY start_us LIMIT 1", (v1["version"],)
    ).fetchone()[0]
    window = {"range_start": b1_start, "range_end": b1_start[:-2] + "59"}
    api = make_api(case.path)
    published = _read_version(api, v1["plan_ref"], window)

    by_batch = {row["batch_id"]: row for row in published["delivery"]["items"]}
    assert set(by_batch) == {"B1", "B2"}
    assert (by_batch["B1"]["batch_ref"], by_batch["B1"]["due_date"], by_batch["B1"]["part_label"]) == (
        old_b1_ref, "2026-09-20", "发布时零件一",
    )
    assert by_batch["B1"]["schedule_complete"] and by_batch["B2"]["schedule_complete"]
    assert published["delivery"]["basis"]["operation_scope"] == "published_version_operations"
    assert published["calendar"]["state"] != "unavailable" and published["occupancy"]["state"] != "unavailable"
    assert published["narrow_node_count"] == published["narrow_graph_nodes"] > 0
    assert {row["批次编号"] for row in published["export"]} == {"'B1", "'B2"}

    _mutate(case, change)
    if change == "recreated":
        assert case.ref("batch", "B1") != old_b1_ref
    assert _read_version(api, v1["plan_ref"], window) == published
