"""Copy numbering keeps the nearest available suffix without rescanning occupied runs."""

import re

import pytest

from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.batch.bulk import WorkbenchBatchBulkService
from tests.workbench.batch_support import (
    BASE,
    assert_error,
    batch_database,
    confirm,
    detail,
    list_data,
    post,
    preview,
    ref_for,
)

_batch_fixture = batch_database


def _nearest(code, used):
    match = re.search(r"([0-9]+)$", code)
    prefix, width = (code[:match.start()], len(match[1])) if match else (code + "-copy-", 1)
    serial = (int(match[1]) if match else 0) + 1
    while True:
        candidate = prefix + str(serial).zfill(width)
        if len(candidate) > 200:
            break
        if candidate not in used:
            return candidate
        serial += 1
    raise WorkbenchCommandRejected("constraint_conflict", "编号已用完")


def test_copy_numbering_preserves_holes_order_and_colliding_padding_widths():
    sources = ["B099", "B99", "A", "A-copy-1", "B09", "B009", "B099", "B001"]
    initial = {"B100", "B102", "B010", "B10", "B002", *sources}
    used, expected, successors = set(initial), set(initial), {}
    for source in sources:
        actual = WorkbenchBatchBulkService._copy_code(source, used, successors, by_suffix=True)
        assert actual == _nearest(source, expected)
        used.add(actual)
        expected.add(actual)


def test_copy_numbering_checks_occupied_codes_linearly(record_property):
    class Occupied(set):
        checks = 0

        def __contains__(self, code):
            self.checks += 1
            return super().__contains__(code)

    count = 1000
    used = Occupied("B" + str(index).zfill(5) for index in range(1, count + 1))
    successors = {}
    for index in range(1, count + 1):
        actual = WorkbenchBatchBulkService._copy_code("B" + str(index).zfill(5), used, successors, by_suffix=True)
        assert actual == "B" + str(count + index).zfill(5)
        used.add(actual)
    assert used.checks < 3 * count
    record_property("copy_code_membership_checks", used.checks)


def test_copy_numbering_increments_long_numeric_suffix_and_enforces_length_limit(batch_client):
    client = batch_client
    fields = {"quantity": 5, "due_date": "2026-10-20", "priority": "normal", "ready_status": "yes", "ready_date": None, "remark": None}
    part_ref = ref_for(client, "part", "P1")

    created = post(client, "create", {"business_code": "WO-20261204083000001", "part_ref": part_ref, "fields": fields},
                   key="copy-long-suffix-create1")
    assert created.status_code == 200 and created.get_json()["result"] == "committed", created.get_json()
    source_ref = ref_for(client, key="WO-20261204083000001")
    plan = preview(client, "copy", [source_ref])
    assert plan["rows"][0]["after"]["business_code"] == "WO-20261204083000002"
    copied = confirm(client, plan, key="copy-long-suffix-confirm")
    assert copied.status_code == 200, copied.get_json()
    copied_ref = copied.get_json()["data"]["items"][0]["entity_ref"]
    assert detail(client, copied_ref)["data"]["business_code"] == "WO-20261204083000002"

    boundary_code = "B" + "9" * 199
    boundary = post(client, "create", {"business_code": boundary_code, "part_ref": part_ref, "fields": fields},
                    key="copy-length-boundary-001")
    assert boundary.status_code == 200 and boundary.get_json()["result"] == "committed", boundary.get_json()
    boundary_ref = ref_for(client, key=boundary_code)
    rejected = client.post(BASE + "/bulk-preview", json={
        "scope": {},
        "snapshot_ref": list_data(client)["meta"]["snapshot_ref"],
        "input": {"action": "copy", "refs": [boundary_ref], "patch": {}},
    })
    assert assert_error(rejected, "constraint_conflict", 409)["error"]["message"] == "无法为复制批次分配有效编号，请手工新增。"

    with pytest.raises(WorkbenchCommandRejected, match="无法为复制批次分配"):
        WorkbenchBatchBulkService._copy_code("A" * 200, set(), {}, by_suffix=True)
