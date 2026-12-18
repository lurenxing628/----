"""A process file binds the closure of the parts it names and only the shared dictionaries it read."""

import re
import uuid

import pytest

from core.services.workbench.process.file_codec import decode_process_file, encode_process_file
from core.services.workbench.process.files import WorkbenchProcessFileService
from tests.workbench.process_file_api_support import file_api_fixture
from tests.workbench.process_stage_api_support import BASE, PART, rejected, success

_fixture = file_api_fixture
PARTS = [f"P{index:02d}" for index in range(80)]
UNRELATED_OP_TYPE = "INSERT INTO OpTypes(op_type_id,name,category) VALUES ('UNRELATED-T','铣削','internal')"
UNRELATED_MACHINE = "UPDATE Machines SET name='Renamed lathe' WHERE machine_id='M-UNRELATED'"


def seed_parts(api):
    """80 parts; P00 owns group G0 on its own operation 20; P01 has an ungrouped external op; one unused machine."""
    with api.database() as conn:
        conn.executemany("INSERT INTO Parts(part_no,part_name,route_raw,route_parsed,remark) VALUES (?,?,?,'yes','old')",
                         [(code, "Part " + code, "10车削20热处理" if code in ("P00", "P01") else "10车削") for code in PARTS])
        conn.execute("""INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id)
            VALUES ('G0','P00',20,20,'merged',259200000000,'PROC-S')""")
        conn.executemany("""INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us,
            ext_group_id,setup_us,unit_us,status) VALUES (?,?,?,?,?,?,?,?,?,?,'active')""",
                         [(code, 10, "PROC-IN", "车削", "internal", None, None, None, 0, 3600000000) for code in PARTS]
                         + [("P00", 20, "PROC-EX", "热处理", "external", "PROC-S", 259200000000, "G0", 0, 0),
                            ("P01", 20, "PROC-EX", "热处理", "external", "PROC-S", 259200000000, None, 0, 0)])
        conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M-UNRELATED','Lathe')")


def seed_turning_part(api, code):
    """One part whose route is a single internal turning operation: all a single-part route import reads."""
    with api.database() as conn:
        conn.execute("INSERT INTO Parts(part_no,part_name,route_raw,route_parsed,remark) VALUES (?,?,'10车削','yes','old')",
                     (code, "Part " + code))
        conn.execute("""INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us,status)
            VALUES (?,10,'PROC-IN','车削','internal',0,3600000000,'active')""", (code,))


@pytest.mark.parametrize("change,status", [
    ("UPDATE Parts SET remark='changed' WHERE part_no='P79'", 200),
    ("UPDATE Parts SET remark='changed' WHERE part_no='P01'", 200),
    ("UPDATE PartOperations SET ext_us=345600000000 WHERE part_no='P01' AND seq=20", 200),
    ("UPDATE Parts SET remark='changed' WHERE part_no='P00'", 409),
    ("UPDATE PartOperations SET ext_us=345600000000 WHERE part_no='P00' AND seq=20", 409),
    ("UPDATE ExternalGroups SET total_us=432000000000 WHERE group_id='G0'", 409),
    # A file that changes part text alone parses no route and reads no shared dictionary.
    (UNRELATED_MACHINE, 200),
    (UNRELATED_OP_TYPE, 200),
])
def test_collection_import_goes_stale_only_for_changes_inside_its_closure(file_api, change, status):
    seed_parts(file_api)
    preview = file_api.preview_rows("route", [{"business_code": "P00", "label": "New label", "remark": "new"}])
    assert preview["data"]["can_confirm"], preview
    file_api.execute(change)
    response = file_api.file_post("route", "confirm", file_api.file_body(preview))
    if status == 200:
        assert success(response)["result"] == "committed"
        assert file_api.rows("Parts", "part_no='P00'")[0]["remark"] == "new"
    else:
        rejected(response, "stale_write")


@pytest.mark.parametrize("use_target", [False, True], ids=["collection", "detail"])
@pytest.mark.parametrize("changes,status", [
    ((), 200),
    ((UNRELATED_OP_TYPE,), 200),
    ((
        "INSERT INTO OpTypes(op_type_id,name,category) VALUES ('UNRELATED-EX','镀锌','external')",
        "INSERT INTO Suppliers(supplier_id,name,default_ext_us,status) VALUES ('UNRELATED-S','无关外协厂',432000000000,'active')",
        "INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('UNRELATED-S','UNRELATED-EX')",
    ), 200),
    # Parsing reads op types and suppliers, never machines, operators or shifts.
    ((UNRELATED_MACHINE,), 200),
    ((
        "INSERT INTO Operators(operator_id,name) VALUES ('OP-SKILL','车工甲')",
        "INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('OP-SKILL','PROC-IN')",
    ), 200),
    (("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M-UNRELATED','PROC-IN')",), 200),
    (("UPDATE OpTypes SET remark='已修改' WHERE op_type_id='PROC-IN'",), 409),
    (("UPDATE OpTypes SET remark='外协说明' WHERE op_type_id='PROC-EX'",), 409),
    (("INSERT INTO WorkbenchOpTypePolicies(op_type_id,default_merge_mode) VALUES ('PROC-EX','merged')",), 409),
    (("UPDATE Suppliers SET remark='已修改' WHERE supplier_id='PROC-S'",), 409),
    ((
        "UPDATE Suppliers SET status='inactive' WHERE supplier_id='PROC-S'",
        "INSERT INTO WorkbenchSupplierProfiles(supplier_id,inactive_reason) VALUES ('PROC-S','pending_review')",
    ), 409),
    ((
        "INSERT INTO Suppliers(supplier_id,name,default_ext_us,status) VALUES ('PROC-S2','热处理二厂',172800000000,'active')",
        "INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('PROC-S2','PROC-EX')",
    ), 409),
])
def test_route_parsing_import_binds_the_shared_dictionaries_it_read(file_api, use_target, changes, status):
    seed_parts(file_api)
    target = file_api.ref("part", "P79") if use_target else None
    preview = file_api.preview_rows("route", [{"business_code": "P79", "route_raw": "10车削20热处理"}], target=target)
    assert preview["data"]["can_confirm"], preview
    before_op_rev = file_api.rows(
        "WorkbenchEntityRefs", "kind='op_type' AND entity_key='PROC-IN' AND active=1"
    )[0]["revision"]
    for sql in changes:
        file_api.execute(sql)
    if any("OperatorSkill" in sql or "MachineOpTypes" in sql for sql in changes):
        after_op_rev = file_api.rows(
            "WorkbenchEntityRefs", "kind='op_type' AND entity_key='PROC-IN' AND active=1"
        )[0]["revision"]
        assert after_op_rev > before_op_rev
    response = file_api.file_post("route", "confirm", file_api.file_body(preview))
    if status == 200:
        assert success(response)["result"] == "committed"
    else:
        rejected(response, "stale_write")


@pytest.mark.parametrize("use_target", [False, True], ids=["collection", "detail"])
@pytest.mark.parametrize("supplier_id", ["PROC-S", "A-S"])
@pytest.mark.parametrize("action", ["insert", "delete"])
def test_route_parsing_import_ignores_unrelated_op_type_bindings_on_selected_and_candidate_suppliers(
    file_api, use_target, supplier_id, action
):
    seed_turning_part(file_api, "P79")
    with file_api.database() as conn:
        conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('PZ-EX','镀锌','external')")
        conn.execute("INSERT INTO Suppliers(supplier_id,name,default_ext_us,status) VALUES ('A-S','候选外协厂',172800000000,'active')")
        conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('A-S','PROC-EX')")
        if action == "delete":
            conn.execute(
                "INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES (?,'PZ-EX')",
                (supplier_id,),
            )
    target = file_api.ref("part", "P79") if use_target else None
    preview = file_api.preview_rows("route", [{"business_code": "P79", "route_raw": "10车削20热处理"}], target=target)
    assert preview["data"]["can_confirm"], preview
    differences = preview["data"]["rows"][0]["route_summary"]["differences"]
    # PROC-S 与 A-S 两家都能承接热处理：路线预检留空供应商，仍绑定两家候选供应商的能力集。
    assert differences[1]["operation"]["supplier_label"] is None
    if action == "insert":
        file_api.execute(
            "INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES (?,'PZ-EX')",
            (supplier_id,),
        )
    else:
        file_api.execute(
            "DELETE FROM WorkbenchSupplierOpTypes WHERE supplier_id=? AND op_type_id='PZ-EX'",
            (supplier_id,),
        )
    response = file_api.file_post("route", "confirm", file_api.file_body(preview))
    assert success(response)["result"] == "committed"


@pytest.mark.parametrize("use_target", [False, True], ids=["collection", "detail"])
def test_route_parsing_import_ignores_inactive_supplier_reason_change_but_binds_reactivation(file_api, use_target):
    seed_turning_part(file_api, "P79")
    with file_api.database() as conn:
        conn.execute(
            "INSERT INTO Suppliers(supplier_id,name,default_ext_us,status) VALUES ('INACTIVE-S','停用外协厂',172800000000,'inactive')"
        )
        conn.execute(
            "INSERT INTO WorkbenchSupplierProfiles(supplier_id,inactive_reason) VALUES ('INACTIVE-S','disabled')"
        )
        conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('INACTIVE-S','PROC-EX')")
    target = file_api.ref("part", "P79") if use_target else None
    preview = file_api.preview_rows("route", [{"business_code": "P79", "route_raw": "10车削20热处理"}], target=target)
    assert preview["data"]["can_confirm"], preview
    # 停用供应商不在候选池内，修改停用原因不影响路线确认。
    file_api.execute(
        "UPDATE WorkbenchSupplierProfiles SET inactive_reason='pending_review' WHERE supplier_id='INACTIVE-S'"
    )
    assert success(file_api.file_post("route", "confirm", file_api.file_body(preview)))["result"] == "committed"

    # 若停用供应商重新启用进入候选池，路线确认精准返回 stale_write。
    seed_turning_part(file_api, "P80")
    target_reactivate = file_api.ref("part", "P80") if use_target else None
    preview_reactivate = file_api.preview_rows(
        "route", [{"business_code": "P80", "route_raw": "10车削20热处理"}], target=target_reactivate
    )
    assert preview_reactivate["data"]["can_confirm"], preview_reactivate
    with file_api.database() as conn:
        conn.execute("UPDATE Suppliers SET status='active' WHERE supplier_id='INACTIVE-S'")
        conn.execute("UPDATE WorkbenchSupplierProfiles SET inactive_reason=NULL WHERE supplier_id='INACTIVE-S'")
    rejected(file_api.file_post("route", "confirm", file_api.file_body(preview_reactivate)), "stale_write")


@pytest.mark.parametrize("use_target", [False, True], ids=["collection", "detail"])
def test_route_parsing_import_goes_stale_when_an_unknown_op_type_is_created(file_api, use_target):
    seed_turning_part(file_api, "P79")
    target = file_api.ref("part", "P79") if use_target else None
    preview = file_api.preview_rows("route", [{"business_code": "P79", "route_raw": "10车削20未登记工种"}], target=target)
    assert preview["data"]["can_confirm"], preview
    file_api.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('NEW-OP','未登记工种','internal')")
    rejected(file_api.file_post("route", "confirm", file_api.file_body(preview)), "stale_write")


def test_collection_import_of_a_missing_code_goes_stale_when_that_part_appears(file_api):
    seed_parts(file_api)
    preview = file_api.preview_rows("route", [{"business_code": "P-NEW", "label": "New part", "route_raw": "10车削"}])
    assert preview["data"]["can_confirm"], preview
    file_api.execute("INSERT INTO Parts(part_no,part_name,route_raw,route_parsed) VALUES ('P-NEW','Other','10车削','yes')")
    rejected(file_api.file_post("route", "confirm", file_api.file_body(preview)), "stale_write")


def test_hours_import_reads_no_shared_dictionary_and_ignores_their_changes(file_api, monkeypatch):
    from data.repositories.workbench_process_query_repo import WorkbenchProcessQueryRepository

    def unread(*args, **kwargs):
        raise AssertionError("an hours file reads its parts' closure and confirmations only")

    seed_parts(file_api)
    file_api.prepare()
    with monkeypatch.context() as patch:
        for name in ("op_type_catalog", "outsourcing_catalog"):
            patch.setattr(WorkbenchProcessQueryRepository, name, unread)
        preview = file_api.preview_rows("hours", [{"business_code": PART, "sequence": 10, "unit_hours": 2}])
        assert preview["data"]["can_confirm"], preview
        file_api.execute(UNRELATED_MACHINE)
        file_api.execute(UNRELATED_OP_TYPE)
        receipt = success(file_api.file_post("hours", "confirm", file_api.file_body(preview)))
    assert receipt["data"]["summary"]["update"] == 1
    assert file_api.rows("PartOperations", "part_no=? AND seq=10", (PART,))[0]["unit_us"] == 7200000000


def test_closure_state_is_a_fixed_length_digest_however_large_the_closure(file_api):
    seed_parts(file_api)
    count = 3000
    file_api.execute(f"""WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < {count})
        INSERT INTO PartOperations(part_no,seq,op_type_name,source,status,private_stage_note)
        SELECT 'P00', 1000 + i, '历史工序', 'internal', 'deleted', printf('%0200d', i) FROM n""")
    content = encode_process_file("route", [{"business_code": "P00", "label": "New label"}], "csv").content

    def preview():
        with file_api.database() as conn:
            result, _ = WorkbenchProcessFileService(conn).preview_import(
                "route", content, file_format="csv", mode="upsert", target_ref=None)
        return result

    first, again = preview(), preview()
    state = first.as_dict()["request"]["state"]
    assert re.fullmatch(r"[0-9a-f]{32}", state)
    # The retained preview holds the digest, never the closure's 3,000 deleted operations.
    assert len(first.document) < 4096
    assert again.as_dict()["request"]["state"] == state
    file_api.execute("UPDATE PartOperations SET private_stage_note='changed' WHERE part_no='P00' AND seq=1001")
    assert preview().as_dict()["request"]["state"] != state


def update_resource(api, kind, code, payload):
    """Update a shared dictionary row through the real resource update endpoint."""
    ref = api.ref(kind, code)
    token = success(api.client.get(f"{BASE}/entities/{kind}/{ref}"))["data"]["write_context"]["write_token"]
    success(api.client.post(f"{BASE}/entities/{kind}/{ref}/update", json={
        "request_key": "update-" + uuid.uuid4().hex, "write_token": token, "input": payload}))


def rename(api, kind, code, label):
    """Rename a shared dictionary row through the real resource update endpoint."""
    update_resource(api, kind, code, {"label": label})


@pytest.mark.parametrize("mutation,status", [
    ("grind_remark", 200),
    ("turning_remark", 409),
    ("part_b_remark", 409),
])
def test_mixed_route_csv_binds_dictionaries_only_for_rows_saving_a_new_route(file_api, mutation, status):
    with file_api.database() as conn:
        conn.execute("INSERT INTO OpTypes(op_type_id,name,category,remark) VALUES ('OP-GRIND','磨削','internal','原磨削备注')")
        conn.executemany(
            "INSERT INTO Parts(part_no,part_name,route_raw,route_parsed,remark) VALUES (?,?,?,'yes','原备注')",
            [("MIX-A", "甲件原名", "10车削"), ("MIX-B", "乙件原名", "10磨削")],
        )
        conn.executemany(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,setup_us,unit_us,status)"
            " VALUES (?,?,?,?,'internal',0,3600000000,'active')",
            [("MIX-A", 10, "PROC-IN", "车削"), ("MIX-B", 10, "OP-GRIND", "磨削")],
        )
    csv_rows = [
        {"business_code": "MIX-A", "label": "甲件原名", "route_raw": "10车削20检验", "remark": "原备注"},
        {"business_code": "MIX-B", "label": "乙件新名称", "route_raw": "10磨削", "remark": "原备注"},
    ]
    preview = file_api.preview_rows("route", csv_rows)
    assert preview["data"]["can_confirm"], preview

    if mutation == "grind_remark":
        update_resource(file_api, "op_type", "OP-GRIND", {"fields": {"remark": "磨削备注已改"}})
        repreview = file_api.preview_rows("route", csv_rows)
        assert repreview["data"]["rows"] == preview["data"]["rows"]
    elif mutation == "turning_remark":
        update_resource(file_api, "op_type", "PROC-IN", {"fields": {"remark": "车削备注已改"}})
    else:
        other = file_api.preview_rows("route", [{"business_code": "MIX-B", "remark": "乙件备注已改"}])
        assert success(file_api.file_post("route", "confirm", file_api.file_body(other)))["result"] == "committed"

    response = file_api.file_post("route", "confirm", file_api.file_body(preview))
    if status == 200:
        assert success(response)["result"] == "committed"
        assert file_api.rows("Parts", "part_no='MIX-A'")[0]["route_raw"] == "10车削20检验"
        assert [row["op_type_name"] for row in file_api.rows(
            "PartOperations", "part_no='MIX-A' AND status='active'"
        )] == ["车削", "检验"]
        part_b = file_api.rows("Parts", "part_no='MIX-B'")[0]
        assert (part_b["part_name"], part_b["route_raw"]) == ("乙件新名称", "10磨削")
    else:
        rejected(response, "stale_write")


@pytest.mark.parametrize("kind,row", [
    ("hours", {"business_code": PART, "sequence": 10, "unit_hours": 2}),
    ("route", {"business_code": PART, "label": "改过的名称", "remark": "改过的备注"}),
])
def test_supplier_rename_leaves_hours_and_text_route_imports_current(file_api, kind, row):
    # PROC-S 既是工序 20 的供应商，也是合并外协组 PROC-G 的组头供应商：模板行只存它的编号，改名不改模板行。
    file_api.prepare()
    preview = file_api.preview_rows(kind, [row])
    assert preview["data"]["can_confirm"], preview
    rename(file_api, "supplier", "PROC-S", "热处理二厂")
    assert success(file_api.file_post(kind, "confirm", file_api.file_body(preview)))["result"] == "committed"
    if kind == "hours":
        assert file_api.rows("PartOperations", "part_no=? AND seq=10", (PART,))[0]["unit_us"] == 7200000000
    else:
        part = file_api.rows("Parts", "part_no=?", (PART,))[0]
        assert (part["part_name"], part["remark"]) == ("改过的名称", "改过的备注")


def test_op_type_rename_keeps_stamps_and_quotas_and_leaves_route_and_hours_imports_current(file_api):
    route = file_api.preview_rows("route", [{"business_code": PART, "remark": "改过的备注"}])
    assert route["data"]["can_confirm"]
    rename(file_api, "op_type", "PROC-Q", "精检")
    assert success(file_api.file_post("route", "confirm", file_api.file_body(route)))["result"] == "committed"
    # 工种改名只是改名：用它的零件的确认章与定额原样保留，闭包模板行没变，工时导入票照常有效。
    file_api.prepare()
    hours = file_api.preview_rows("hours", [{"business_code": PART, "sequence": 10, "unit_hours": 2}])
    part_before = file_api.rows("Parts", "part_no=?", (PART,))
    operations_before = file_api.rows("PartOperations", "part_no=?", (PART,))
    assert part_before[0]["source_confirmed_at"] is not None
    rename(file_api, "op_type", "PROC-IN", "精车")
    assert file_api.rows("Parts", "part_no=?", (PART,)) == part_before
    assert file_api.rows("PartOperations", "part_no=?", (PART,)) == operations_before
    assert success(file_api.file_post("hours", "confirm", file_api.file_body(hours)))["result"] == "committed"
    assert file_api.rows("PartOperations", "part_no=? AND seq=10", (PART,))[0]["unit_us"] == 7200000000


@pytest.mark.parametrize("mixed", [False, True], ids=["text_only", "mixed_route"])
def test_exported_readable_equivalent_route_stays_current_when_its_exclusive_supplier_is_renamed(file_api, mixed):
    with file_api.database() as conn:
        conn.executemany(
            "INSERT INTO Parts(part_no,part_name,route_raw,route_parsed,remark) VALUES (?,?,?,'yes','原备注')",
            [("EXP-A", "甲件原名", "10车削"), ("EXP-B", "乙件原名", "10热处理")],
        )
        conn.executemany(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us,"
            "setup_us,unit_us,status) VALUES (?,?,?,?,?,?,?,?,?,'active')",
            [
                ("EXP-A", 10, "PROC-IN", "车削", "internal", None, None, 0, 3600000000),
                ("EXP-B", 10, "PROC-EX", "热处理", "external", "PROC-S", 280800000000, 0, 0),
            ],
        )
    refs = [file_api.ref("part", "EXP-A"), file_api.ref("part", "EXP-B")] if mixed else [file_api.ref("part", "EXP-B")]
    _, _, download = file_api.export("route", selection="explicit", refs=refs)
    decoded, _ = decode_process_file("route", download.data, "csv")
    exported = {row["values"]["business_code"]: dict(row["values"]) for row in decoded}
    assert exported["EXP-B"]["route_raw"] == "10: 热处理"

    exported["EXP-B"]["label"] = "乙件新名称"
    if mixed:
        exported["EXP-A"]["route_raw"] = "10: 车削\n20: 检验"
        csv_rows = [exported["EXP-A"], exported["EXP-B"]]
    else:
        csv_rows = [exported["EXP-B"]]

    preview = file_api.preview_rows("route", csv_rows)
    assert preview["data"]["can_confirm"], preview
    rows_by_code = {row["business_code"]: row for row in preview["data"]["rows"]}
    assert rows_by_code["EXP-B"]["result"] == "update"
    # 同义写法不写路线，逐道明细只供核对，不进写票：下面只给它独用的供应商改名，原票照样有效。
    [shown] = rows_by_code["EXP-B"]["route_summary"]["differences"]
    assert (shown["change"], shown["operation"]["supplier_label"]) == ("retained", "热处理厂")
    if mixed:
        assert rows_by_code["EXP-A"]["route_summary"]["can_confirm_route"] is True

    rename(file_api, "supplier", "PROC-S", "热处理二厂")
    response = file_api.file_post("route", "confirm", file_api.file_body(preview))
    assert success(response)["result"] == "committed"
    part_b = file_api.rows("Parts", "part_no='EXP-B'")[0]
    assert (part_b["part_name"], part_b["route_raw"]) == ("乙件新名称", "10热处理")
    if mixed:
        assert [row["op_type_name"] for row in file_api.rows(
            "PartOperations", "part_no='EXP-A' AND status='active'"
        )] == ["车削", "检验"]


@pytest.mark.parametrize(
    "next_route,expected_status",
    [
        ("10车削20检验", 200),
        ("10车削30热处理", 409),
    ],
    ids=["unrestored_deleted_seq", "restored_deleted_seq"],
)
def test_route_import_binds_deleted_operation_dictionaries_only_when_sequence_is_restored(
    file_api, next_route, expected_status
):
    first = file_api.preview_rows("route", [{"business_code": "DEL-30", "label": "历史删序件", "route_raw": "10车削30热处理"}])
    assert success(file_api.file_post("route", "confirm", file_api.file_body(first)))["result"] == "committed"
    removed = file_api.preview_rows("route", [{"business_code": "DEL-30", "route_raw": "10车削"}])
    assert success(file_api.file_post("route", "confirm", file_api.file_body(removed)))["result"] == "committed"
    deleted_op = file_api.rows("PartOperations", "part_no='DEL-30' AND seq=30")[0]
    assert (deleted_op["status"], deleted_op["op_type_id"], deleted_op["supplier_id"]) == (
        "deleted",
        "PROC-EX",
        "PROC-S",
    )

    preview = file_api.preview_rows("route", [{"business_code": "DEL-30", "route_raw": next_route}])
    assert preview["data"]["can_confirm"], preview

    rename(file_api, "supplier", "PROC-S", "热处理改名厂")
    update_resource(file_api, "op_type", "PROC-EX", {"fields": {"remark": "热处理备注已更新"}})

    response = file_api.file_post("route", "confirm", file_api.file_body(preview))
    if expected_status == 200:
        assert success(response)["result"] == "committed"
        assert [row["op_type_name"] for row in file_api.rows(
            "PartOperations", "part_no='DEL-30' AND status='active'"
        )] == ["车削", "检验"]
    else:
        rejected(response, "stale_write")


@pytest.mark.parametrize(
    "next_route,expected_active",
    [
        ("10车削", ["车削"]),
        ("10车削30检验", ["车削", "检验"]),
    ],
    ids=["remove_ungrouped_active_op", "replace_same_seq_op_type"],
)
def test_route_import_ignores_old_supplier_of_removed_or_replaced_ungrouped_operation(
    file_api, next_route, expected_active
):
    seeded = file_api.preview_rows("route", [{"business_code": "ACT-30", "label": "在用外协件", "route_raw": "10车削30热处理"}])
    assert success(file_api.file_post("route", "confirm", file_api.file_body(seeded)))["result"] == "committed"
    assert file_api.rows("ExternalGroups", "part_no='ACT-30'") == []

    preview = file_api.preview_rows("route", [{"business_code": "ACT-30", "route_raw": next_route}])
    assert preview["data"]["can_confirm"], preview
    if next_route == "10车削30检验":
        codes = {item["code"] for item in preview["data"]["rows"][0]["route_summary"]["diagnostics"]}
        assert "route_operation_rebound" in codes

    rename(file_api, "supplier", "PROC-S", "已替换旧供应商新名")
    update_resource(file_api, "op_type", "PROC-EX", {"fields": {"remark": "已替换外协备注"}})

    response = file_api.file_post("route", "confirm", file_api.file_body(preview))
    assert success(response)["result"] == "committed"
    assert [row["op_type_name"] for row in file_api.rows(
        "PartOperations", "part_no='ACT-30' AND status='active'"
    )] == expected_active


def seed_separate_group(api):
    """SEP-GRP owns separate group G-SEP(20..30) headed by OLD-HEAD (still capable of PROC-EX); ops 20,30 use PROC-S."""
    with api.database() as conn:
        conn.execute(
            "INSERT INTO Suppliers(supplier_id,name,default_ext_us,status)"
            " VALUES ('OLD-HEAD','旧组头外协厂',345600000000,'active')"
        )
        conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('OLD-HEAD','PROC-EX')")
        conn.execute(
            "INSERT INTO Parts(part_no,part_name,route_raw,route_parsed,remark)"
            " VALUES ('SEP-GRP','逐序外协件','10车削20热处理30热处理','yes','原备注')"
        )
        conn.execute(
            "INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id)"
            " VALUES ('G-SEP','SEP-GRP',20,30,'separate',NULL,'OLD-HEAD')"
        )
        conn.executemany(
            "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us,"
            "ext_group_id,setup_us,unit_us,status) VALUES (?,?,?,?,?,?,?,?,?,?,'active')",
            [
                ("SEP-GRP", 10, "PROC-IN", "车削", "internal", None, None, None, 0, 3600000000),
                ("SEP-GRP", 20, "PROC-EX", "热处理", "external", "PROC-S", 259200000000, "G-SEP", 0, 0),
                ("SEP-GRP", 30, "PROC-EX", "热处理", "external", "PROC-S", 259200000000, "G-SEP", 0, 0),
            ],
        )


def mutate_old_head(api, mutation):
    if mutation == "rename":
        rename(api, "supplier", "OLD-HEAD", "旧组头新名称")
    elif mutation == "deactivate":
        update_resource(api, "supplier", "OLD-HEAD", {"fields": {"status": "inactive"}})
        assert api.rows("Suppliers", "supplier_id='OLD-HEAD'")[0]["status"] == "inactive"
        assert api.rows("WorkbenchSupplierProfiles", "supplier_id='OLD-HEAD'")[0]["inactive_reason"] == "disabled"
    elif mutation in ("deactivate_with_reason", "change_inactive_reason"):
        update_resource(api, "supplier", "OLD-HEAD", {"fields": {"status": "pending_review"}})
        assert api.rows("Suppliers", "supplier_id='OLD-HEAD'")[0]["status"] == "inactive"
        assert api.rows("WorkbenchSupplierProfiles", "supplier_id='OLD-HEAD'")[0]["inactive_reason"] == "pending_review"
    else:
        assert mutation == "remove_capability"
        update_resource(api, "supplier", "OLD-HEAD", {"relationships": {"op_type_refs": []}})
        assert api.rows("WorkbenchSupplierOpTypes", "supplier_id='OLD-HEAD'") == []


@pytest.mark.parametrize("use_target", [False, True], ids=["collection", "detail"])
@pytest.mark.parametrize(
    "next_route,mutation,expected_status,expected_active,expected_groups",
    [
        ("10车削20热处理30热处理40检验", "rename", 200, [(10, "车削"), (20, "热处理"), (30, "热处理"), (40, "检验")], ["G-SEP"]),
        ("10车削20热处理30热处理40检验", "deactivate_with_reason", 200, [(10, "车削"), (20, "热处理"), (30, "热处理"), (40, "检验")], ["G-SEP"]),
        ("10车削20热处理30热处理40检验", "remove_capability", 200, [(10, "车削"), (20, "热处理"), (30, "热处理"), (40, "检验")], ["G-SEP"]),
        ("10车削20热处理30热处理40热处理", "rename", 409, None, None),
        ("10车削20热处理30热处理40热处理", "deactivate_with_reason", 409, None, None),
        ("10车削20热处理25检验30热处理", "rename", 409, None, None),
        ("10车削20热处理", "rename", 409, None, None),
        ("10车削20热处理25检验30热处理", "deactivate", 200, [(10, "车削"), (20, "热处理"), (25, "检验"), (30, "热处理")], []),
        ("10车削20热处理25检验30热处理", "change_inactive_reason", 200, [(10, "车削"), (20, "热处理"), (25, "检验"), (30, "热处理")], []),
    ],
    ids=[
        "unaffected_rename",
        "unaffected_deactivate_with_reason",
        "unaffected_remove_capability",
        "new_external_candidate_rename",
        "new_external_candidate_deactivate",
        "affected_group_rename",
        "removed_group_member_rename",
        "affected_group_deactivate",
        "affected_group_change_inactive_reason",
    ],
)
def test_route_import_binds_separate_group_header_supplier_by_candidate_and_display_roles(
    file_api, use_target, next_route, mutation, expected_status, expected_active, expected_groups
):
    seed_separate_group(file_api)
    assert file_api.rows("WorkbenchSupplierOpTypes", "supplier_id='OLD-HEAD' AND op_type_id='PROC-EX'") != []
    if mutation == "change_inactive_reason":
        update_resource(file_api, "supplier", "OLD-HEAD", {"fields": {"status": "inactive"}})
        assert file_api.rows("WorkbenchSupplierProfiles", "supplier_id='OLD-HEAD'")[0]["inactive_reason"] == "disabled"

    target = file_api.ref("part", "SEP-GRP") if use_target else None
    preview = file_api.preview_rows("route", [{"business_code": "SEP-GRP", "route_raw": next_route}], target=target)
    assert preview["data"]["can_confirm"], preview
    affected_groups = preview["data"]["affected_groups"]
    if next_route in ("10车削20热处理25检验30热处理", "10车削20热处理"):
        assert len(affected_groups) == 1
        assert affected_groups[0]["supplier_label"] == "旧组头外协厂"
        discard_refs = [affected_groups[0]["ref"]]
    else:
        assert affected_groups == []
        discard_refs = []

    mutate_old_head(file_api, mutation)
    response = file_api.file_post("route", "confirm", file_api.file_body(preview, groups=discard_refs))
    if expected_status == 200:
        assert success(response)["result"] == "committed"
        active_ops = sorted(
            file_api.rows("PartOperations", "part_no='SEP-GRP' AND status='active'"),
            key=lambda row: row["seq"],
        )
        assert [(row["seq"], row["op_type_name"]) for row in active_ops] == expected_active
        assert [row["group_id"] for row in file_api.rows("ExternalGroups", "part_no='SEP-GRP'")] == expected_groups
    else:
        rejected(response, "stale_write")


@pytest.mark.parametrize("use_target", [False, True], ids=["collection", "detail"])
@pytest.mark.parametrize(
    "mutation,expected_status",
    [
        ("rename_supplier", 200),
        ("deactivate_supplier", 200),
        ("remove_supplier_capability", 200),
        ("insert_policy", 200),
        ("update_policy", 200),
        ("change_category_to_external", 409),
    ],
)
def test_route_import_adding_both_category_op_type_ignores_unselected_outsourcing_catalogs(
    file_api, use_target, mutation, expected_status
):
    seed_turning_part(file_api, "P79")
    with file_api.database() as conn:
        conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('PROC-BOTH','激光切割','both')")
        conn.execute(
            "INSERT INTO Suppliers(supplier_id,name,default_ext_us,status)"
            " VALUES ('BOTH-S','激光外协厂',259200000000,'active')"
        )
        conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('BOTH-S','PROC-BOTH')")
        if mutation == "update_policy":
            conn.execute(
                "INSERT INTO WorkbenchOpTypePolicies(op_type_id,default_merge_mode) VALUES ('PROC-BOTH','separate')"
            )

    target = file_api.ref("part", "P79") if use_target else None
    preview = file_api.preview_rows("route", [{"business_code": "P79", "route_raw": "10车削20激光切割"}], target=target)
    assert preview["data"]["can_confirm"], preview
    added = preview["data"]["rows"][0]["route_summary"]["differences"][1]
    assert (added["after"], added["operation"]["source_suggestion"], added["operation"]["supplier_label"]) == (
        "激光切割",
        None,
        None,
    )

    if mutation == "rename_supplier":
        rename(file_api, "supplier", "BOTH-S", "激光外协二厂")
    elif mutation == "deactivate_supplier":
        update_resource(file_api, "supplier", "BOTH-S", {"fields": {"status": "inactive"}})
        assert file_api.rows("Suppliers", "supplier_id='BOTH-S'")[0]["status"] == "inactive"
    elif mutation == "remove_supplier_capability":
        update_resource(file_api, "supplier", "BOTH-S", {"relationships": {"op_type_refs": []}})
        assert file_api.rows("WorkbenchSupplierOpTypes", "supplier_id='BOTH-S'") == []
    elif mutation in ("insert_policy", "update_policy"):
        update_resource(file_api, "op_type", "PROC-BOTH", {"fields": {"default_merge_mode": "merged"}})
        assert (
            file_api.rows("WorkbenchOpTypePolicies", "op_type_id='PROC-BOTH'")[0]["default_merge_mode"] == "merged"
        )
    else:
        assert mutation == "change_category_to_external"
        both_ref = file_api.ref("op_type", "PROC-BOTH")
        update_resource(file_api, "supplier", "BOTH-S", {"relationships": {"op_type_refs": []}})
        update_resource(file_api, "op_type", "PROC-BOTH", {"fields": {"category": "external"}})
        update_resource(file_api, "supplier", "BOTH-S", {"relationships": {"op_type_refs": [both_ref]}})
        assert file_api.rows("OpTypes", "op_type_id='PROC-BOTH'")[0]["category"] == "external"

    response = file_api.file_post("route", "confirm", file_api.file_body(preview))
    if expected_status == 200:
        assert success(response)["result"] == "committed"
        persisted = file_api.rows("PartOperations", "part_no='P79' AND seq=20 AND status='active'")[0]
        assert (persisted["op_type_id"], persisted["source"], persisted["supplier_id"]) == (
            "PROC-BOTH",
            None,
            None,
        )
    else:
        rejected(response, "stale_write")
