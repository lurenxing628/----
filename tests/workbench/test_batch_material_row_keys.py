"""Batch material row keys encode persistent requirement IDs and stay bound to their write snapshot."""

from datetime import date

import pytest

from core.models.workbench_batch_material import material_row_key
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.projection import BatchProjection
from core.services.workbench.batch.scope import BatchFactScope
from tests.workbench.batch_support import assert_error, batch_database, detail, post, ref_for

_batch_fixture = batch_database


def _seed_requirements(client):
    conn = client.batch_conn
    conn.execute("""INSERT INTO Materials(material_id,name,unit,status) VALUES
        ('MAT2','第二种物料','件','active'),('MAT3','第三种物料','件','active')""")
    conn.execute("""INSERT INTO BatchMaterials(id,batch_id,material_id,required_qty,available_qty,ready_status) VALUES
        (90002,'FREE-001','MAT1',10,2,'partial'),(90011,'FREE-001','MAT2',10,3,'partial')""")
    conn.commit()


def _requirements(conn):
    return [tuple(row) for row in conn.execute("""SELECT id,material_id,required_qty,available_qty
        FROM BatchMaterials WHERE batch_id='FREE-001' ORDER BY id""")]


def test_projection_and_proposal_share_persistent_row_keys_in_id_order(batch_client):
    client = batch_client
    _seed_requirements(client)
    ref = ref_for(client)
    reader = BatchFacts(client.batch_conn, material_day=date.today().isoformat())
    scope = BatchFactScope(reader)
    facts = scope.load()
    facts["BatchMaterials"] = list(reversed(facts["BatchMaterials"]))
    batch = next(row for row in facts["Batches"] if row["batch_id"] == "FREE-001")
    projected = BatchProjection(facts).materials(batch)["requirements"]
    old, final = WorkbenchBatchMaterialService(client.batch_conn)._proposed(
        scope, ref, {"rows": [], "removed_keys": []}, batch, facts,
    )
    expected = [material_row_key(ref, 90002), material_row_key(ref, 90011)]
    assert [row["row_key"] for row in projected] == list(old) == list(final) == expected
    assert [old[key]["id"] for key in expected] == [90002, 90011]
    assert [row["business_code"] for row in projected] == ["MAT1", "MAT2"]
    assert all(len(row["row_key"]) == 64 and "id" not in row for row in projected)
    assert _requirements(client.batch_conn) == [(90002, "MAT1", 10.0, 2.0), (90011, "MAT2", 10.0, 3.0)]


def test_deleting_first_row_preserves_surviving_row_key_and_rejects_old_snapshot(batch_client):
    client = batch_client
    _seed_requirements(client)
    ref = ref_for(client)
    original = detail(client)["data"]
    previous_second = original["materials"]["requirements"][1]
    assert previous_second["business_code"] == "MAT2"
    assert previous_second["row_key"] == material_row_key(ref, 90011)
    conn = client.batch_conn
    conn.execute("DELETE FROM BatchMaterials WHERE id=90002")
    conn.execute("""INSERT INTO BatchMaterials(id,batch_id,material_id,required_qty,available_qty,ready_status)
        VALUES (90019,'FREE-001','MAT3',10,4,'partial')""")
    conn.commit()
    before = _requirements(conn)
    response = post(client, "materials_update", {"removed_keys": [], "rows": [{
        "row_key": previous_second["row_key"], "material_ref": previous_second["material_ref"],
        "required_quantity": 10, "available_quantity": 9, "operation_ref": previous_second["operation_ref"],
    }]}, context=original["write_context"], key="material-old-snapshot-001")
    assert_error(response, "stale_write")
    assert _requirements(conn) == before

    current = detail(client)["data"]
    first, second = current["materials"]["requirements"]
    # 删除首行后，幸存第 2 行 MAT2 的 row_key 保持不变，不会被新行 MAT3 复用。
    assert first["business_code"] == "MAT2" and first["row_key"] == previous_second["row_key"] == material_row_key(ref, 90011)
    assert second["business_code"] == "MAT3" and second["row_key"] == material_row_key(ref, 90019)
    assert second["row_key"] != previous_second["row_key"]
    response = post(client, "materials_update", {"removed_keys": [], "rows": [{
        "row_key": first["row_key"], "material_ref": first["material_ref"],
        "required_quantity": 10, "available_quantity": 9, "operation_ref": first["operation_ref"],
    }]}, context=current["write_context"], key="material-fresh-key-update-001")
    assert response.status_code == 200, response.get_json()
    assert _requirements(conn) == [(90011, "MAT2", 10.0, 9.0), (90019, "MAT3", 10.0, 4.0)]
    response = post(client, "materials_update", {"rows": [], "removed_keys": [first["row_key"]]},
                    key="material-fresh-key-remove-001")
    assert response.status_code == 200, response.get_json()
    remaining = detail(client)["data"]["materials"]["requirements"]
    assert _requirements(conn) == [(90019, "MAT3", 10.0, 4.0)]
    assert len(remaining) == 1 and remaining[0]["business_code"] == "MAT3"
    assert remaining[0]["row_key"] == material_row_key(ref, 90019)


_NUMBER = "请输入有效的非负有限数字。"
_ARRIVAL = {"arrival_date": "2026-10-01", "quantity": 1}


@pytest.mark.parametrize(("patch", "path", "message"), [
    ({"required_quantity": 0}, "rows.1.required_quantity", _NUMBER),
    ({"available_quantity": -1}, "rows.1.available_quantity", _NUMBER),
    ({"arrivals": [_ARRIVAL, {"arrival_date": "2026-09-01", "quantity": 0}]}, "rows.1.arrivals.1.quantity", _NUMBER),
    ({"arrivals": [{"arrival_date": "2026-10-1", "quantity": 1}]}, "rows.1.arrivals.0.arrival_date", "排产日期范围必须填完整日期。"),
    ({"arrivals": [_ARRIVAL] * 201}, "rows.1.arrivals", "每条需求最多登记 200 次到料。"),
], ids=["required", "available", "arrival-quantity", "arrival-date", "arrival-count"])
def test_material_update_rejection_points_at_the_submitted_row_and_arrival(batch_client, patch, path, message):
    client = batch_client
    _seed_requirements(client)
    current = detail(client)["data"]
    kept = current["materials"]["requirements"][0]
    before = _requirements(client.batch_conn)
    response = post(client, "materials_update", {"removed_keys": [], "rows": [
        {"row_key": kept["row_key"], "material_ref": kept["material_ref"], "required_quantity": 10, "available_quantity": 2, "operation_ref": kept["operation_ref"]},
        {"row_key": None, "material_ref": ref_for(client, "material", "MAT3"), "required_quantity": 5,
         "available_quantity": 0, "operation_ref": None, **patch},
    ]}, context=current["write_context"], key="material-field-path-0001")
    error = assert_error(response, "invalid_input", 422)["error"]
    assert error["message"] == message and error["fields"] == [{"path": path, "message": message}]
    assert _requirements(client.batch_conn) == before


def test_material_update_requires_explicit_operation_ref_on_every_row(batch_client):
    """每条物料行都要写明用料工序（null 表示开工前用料）；漏写按输入形状不对拒绝，不再沿用原绑定。"""
    client = batch_client
    _seed_requirements(client)
    current = detail(client)["data"]
    kept = current["materials"]["requirements"][0]
    before = _requirements(client.batch_conn)
    response = post(client, "materials_update", {"removed_keys": [], "rows": [
        {"row_key": kept["row_key"], "material_ref": kept["material_ref"], "required_quantity": 10, "available_quantity": 2},
    ]}, context=current["write_context"], key="material-operation-ref-required-0001")
    assert_error(response, "invalid_input", 400)
    assert _requirements(client.batch_conn) == before


def test_existing_normal_row_still_rejects_more_than_200_arrivals(batch_client):
    """普通存量行（原有到料不超过 200 笔）提交 201 笔到料时仍返回 422 并指向 rows.0.arrivals。"""
    client = batch_client
    _seed_requirements(client)
    current = detail(client)["data"]
    kept = current["materials"]["requirements"][0]
    before = _requirements(client.batch_conn)
    response = post(client, "materials_update", {"removed_keys": [], "rows": [
        {"row_key": kept["row_key"], "material_ref": kept["material_ref"], "required_quantity": 10,
         "available_quantity": 2, "operation_ref": kept["operation_ref"], "arrivals": [_ARRIVAL] * 201},
    ]}, context=current["write_context"], key="material-existing-over200-001")
    error = assert_error(response, "invalid_input", 422)["error"]
    assert error["message"] == "每条需求最多登记 200 次到料。"
    assert error["fields"] == [{"path": "rows.0.arrivals", "message": "每条需求最多登记 200 次到料。"}]
    assert _requirements(client.batch_conn) == before
